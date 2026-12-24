"""Torrent streaming engine backed by libtorrent."""

import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import libtorrent as lt

from nab import SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS
from nab.resolver.source import is_http_url, is_magnet_uri, magnet_info_hash
from nab.series import detect_series
from nab.torrent.config import TorrentConfig
from nab.torrent.health import check_storage, download_error, metadata_hint
from nab.torrent.http_server import ByteRangeServer
from nab.torrent.model import DownloadStatus, TorrentFile, TorrentInfo

log = logging.getLogger(__name__)

_INITIAL_PIECE_STALL_TIMEOUT = 60
# Bound startup requests by bytes: 32 pieces can mean half a gigabyte.
_START_BUFFER_BYTES = 8 << 20
_TAIL_BUFFER_BYTES = 1 << 20
_PIECE_WAIT_TIMEOUT = 30
_RESUME_SAVE_TIMEOUT = 5
_DISCOVERY_WARNING_AFTER = 30
# Bytes/s every other torrent is held to while a stream is short of data. A
# trickle rather than a pause: peers stay connected and the stall detector
# keeps seeing data, so a queue picks straight back up afterwards.
_YIELD_RATE_LIMIT = 64 << 10
# Seconds the others stay slowed after the stream last had to wait, so one
# that only just keeps up isn't starved again between pieces.
_YIELD_HOLD = 5.0

# libtorrent file priorities. The streaming file dominates; prefetched
# episodes queue up behind it on a low (but non-zero) priority so they
# don't compete with playback for bandwidth. 0 means "don't download".
_STREAM_PRIORITY = 4
_PREFETCH_PRIORITY = 1
# Bundled sidecars are a few hundred KB, so they ride at the top priority
# without meaningfully competing with the stream — and a release's own subs
# are usually better synced than anything we can scrape.
_SUBTITLE_PRIORITY = 7

# Sidecar formats we're willing to pull alongside the stream. Image-based
# tracks (VobSub .sub/.idx, PGS .sup) run to tens of megabytes, so they're
# excluded by extension; the size cap catches anything else oversized.
_BUNDLED_SUBTITLE_EXTENSIONS = SUBTITLE_EXTENSIONS - {".sub", ".idx", ".sup"}
_MAX_BUNDLED_SUBTITLE_SIZE = 4 << 20
# Milliseconds, relative to now — set after the initial video pieces so
# buffering the stream still wins the race.
_SUBTITLE_PIECE_DEADLINE_MS = 2000

_EPISODE_TOKEN_RE = re.compile(r"s\d{1,2}e\d{1,3}", re.IGNORECASE)

ProgressCallback = Callable[[str], None]


def _noop_progress(_msg: str) -> None:
    pass


def _format_size(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    return f"{n / (1 << 10):.0f} KB"


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _metadata_progress(s: lt.torrent_status, elapsed: float) -> str:
    """Build the status line shown while waiting for a magnet's metadata.

    The lead phrase tracks the actual phase, and distinguishes *discovered*
    peers (found via DHT/trackers) from *connected* ones: that gap is the
    difference between "the swarm is dead" and "we found it but can't connect",
    which a bare connected-count hides.
    """
    connected, discovered = s.num_peers, s.list_peers
    hint = (
        " " + metadata_hint(connected, discovered)
        if elapsed >= _DISCOVERY_WARNING_AFTER else ""
    )
    secs = f"{int(elapsed)}s"
    if connected == 0:
        if discovered:
            return f"Found {_plural(discovered, 'peer')}, connecting… · {secs}{hint}"
        return f"Searching for peers… · {secs}{hint}"
    peers = (
        f"{connected} of {discovered} peers"
        if discovered > connected
        else _plural(connected, "peer")
    )
    if s.num_seeds:
        peers += f", {_plural(s.num_seeds, 'seed')}"
    return f"Fetching metadata… {peers} · {secs}{hint}"


def _cache_dir() -> Path:
    d = TorrentConfig.load().effective_cache_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def _resume_path(info_hash: str) -> Path:
    return _cache_dir() / f"{info_hash}.resume"


def _metainfo_path(uri: str) -> str:
    """The .torrent file `uri` names: itself, or its cached download.

    Lets every entry point below take any torrent source uniformly — a URL
    resolves to the copy ``nab.resolver.metainfo`` pulled down for it, which
    the resolver has already made sure is there.
    """
    if not is_http_url(uri):
        return uri
    from nab.resolver.metainfo import cache_path

    return str(cache_path(uri))


def _read_torrent_file(uri: str) -> lt.torrent_info:
    """Parse the .torrent file `uri` names into libtorrent's metadata object.

    Raises ValueError (rather than libtorrent's RuntimeError) so a bad file
    surfaces to the user the same way any other unusable input does — naming
    the source they gave us, not the cache path we read it from.
    """
    try:
        return lt.torrent_info(_metainfo_path(uri))
    except Exception as exc:
        raise ValueError(f"Not a readable .torrent file: {uri}") from exc


def _hash_string(hashes: lt.info_hash_t) -> str:
    """Hex identity for a torrent, preferring its v1 info-hash.

    Magnets carry the v1 hash in ``urn:btih:``, so preferring v1 means a
    hybrid torrent opened as a file and as a magnet share one identity — and
    with it one resume file and one subtitle cache directory.
    """
    return str(hashes.v1 if hashes.has_v1() else hashes.v2)


def torrent_identity(uri: str) -> str | None:
    """The info-hash the torrent source `uri` names, read without the swarm.

    Every form carries its identity locally: a magnet in its ``urn:btih:``
    parameter, a .torrent file — downloaded or on disk — in its info-dict.
    Returns None when none of them yields one (a magnet with no info-hash, an
    unreadable or not-yet-fetched file).
    """
    if is_magnet_uri(uri):
        return magnet_info_hash(uri)
    try:
        return _hash_string(_read_torrent_file(uri).info_hashes())
    except Exception as exc:  # noqa: BLE001 - libtorrent raises many types
        log.warning("couldn't read an info-hash out of %s: %s", uri, exc)
        return None


def _build_info(ti: lt.torrent_info, info_hash: str | None) -> TorrentInfo:
    """Sort a torrent's files into the videos and bundled sidecars we care about."""
    fs = ti.files()
    videos: list[TorrentFile] = []
    subtitles: list[TorrentFile] = []
    for i in range(fs.num_files()):
        sub_path = fs.file_path(i)
        size = fs.file_size(i)
        suffix = Path(sub_path).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            videos.append(TorrentFile(index=i, sub_path=sub_path, size=size))
        elif (
            suffix in _BUNDLED_SUBTITLE_EXTENSIONS
            and size <= _MAX_BUNDLED_SUBTITLE_SIZE
        ):
            subtitles.append(TorrentFile(index=i, sub_path=sub_path, size=size))

    videos.sort(key=lambda f: f.sub_path)
    subtitles.sort(key=lambda f: f.sub_path)
    return TorrentInfo(
        info_hash=info_hash,
        video_files=tuple(videos),
        subtitle_files=tuple(subtitles),
        name=ti.name(),
    )


def read_cached_info(uri: str) -> TorrentInfo | None:
    """Metadata for the torrent source `uri` from what's already on disk.

    Tries the resume data a previous session saved (it carries the info-dict,
    so this covers magnets too), then the .torrent file itself. Never touches
    the swarm, so it's cheap enough to run over a whole history; returns None
    when nothing local describes the torrent. Safe to call from any thread.
    """
    info_hash = torrent_identity(uri)
    ti: lt.torrent_info | None = None
    if info_hash is not None and (path := _resume_path(info_hash)).is_file():
        try:
            ti = lt.read_resume_data(path.read_bytes()).ti
        except Exception:  # noqa: BLE001 - libtorrent raises many types
            log.warning("unreadable resume data %s", path)
    if ti is None and not is_magnet_uri(uri):
        try:
            ti = _read_torrent_file(uri)
        except ValueError:
            return None
    return _build_info(ti, info_hash) if ti is not None else None


@dataclass(slots=True, frozen=True)
class TorrentStatus:
    """Live transfer stats for the open torrent, polled while streaming."""
    download_rate: int  # bytes/s
    upload_rate: int    # bytes/s
    num_peers: int      # connected peers
    num_seeds: int      # connected seeds
    total_done: int     # selected-file bytes downloaded so far
    total_wanted: int   # selected-file size in bytes
    problem: str = ""


@dataclass(slots=True, frozen=True)
class BackgroundStatus:
    """Progress of a torrent finishing its queue with nothing streaming."""
    source: str                     # the torrent source it was opened from
    name: str                       # the torrent's own name
    pending: tuple[TorrentFile, ...]  # unfinished videos, next to download first
    download_rate: int  # bytes/s
    upload_rate: int    # bytes/s
    num_peers: int      # connected peers
    total_done: int     # queued-file bytes downloaded so far
    total_wanted: int   # queued-file size in bytes
    finished: bool      # the whole queue is in
    problem: str = ""
    yielding: bool = False  # slowed to leave the line to a stream


def match_subtitle_files(
    video: TorrentFile,
    subtitles: tuple[TorrentFile, ...],
    *,
    sole_video: bool,
) -> list[TorrentFile]:
    """Pick the sidecars in `subtitles` that belong to `video`.

    Releases label their subs in one of three ways, tried in order of how
    specific they are:

    1. Sidecar naming — ``Movie.mkv`` next to ``Movie.en.srt``.
    2. A shared ``Subs/`` directory keyed by episode, where only the SxxEyy
       token ties a sub back to its episode (``Subs/S01E03/2_English.srt``).
    3. A single-video torrent, where whatever subs it ships are necessarily
       for that video.

    Returns [] when none of those apply — better no subtitles than the wrong
    episode's.
    """
    if not subtitles:
        return []

    stem = Path(video.sub_path).stem.lower()
    same_stem = [
        s
        for s in subtitles
        if (sub_stem := Path(s.sub_path).stem.lower()) == stem
        or sub_stem.startswith(f"{stem}.")
    ]
    if same_stem:
        return same_stem

    token = _EPISODE_TOKEN_RE.search(video.name)
    if token is not None:
        needle = token.group(0).lower()
        tagged = [s for s in subtitles if needle in s.sub_path.lower()]
        if tagged:
            return tagged

    return list(subtitles) if sole_video else []


class TorrentEngine:
    """Manages a single libtorrent session for streaming torrents.

    Lifecycle: ``open_torrent`` adds a torrent — named by a magnet link or a
    .torrent file — and returns its file list; ``select_file`` switches the
    active file inside the open torrent and starts (or restarts) the HTTP
    server. Re-opening the torrent that's already open returns the cached file
    list without re-adding it. ``release_stream`` ends the stream but keeps the
    torrent loaded until its queued files are in — ``select_file`` picks it back
    up from there. The module's registry retains one engine per torrent, so
    another torrent can stream while this one finishes its queue.
    """

    def __init__(self):
        self._session: lt.session | None = None
        self._handle: lt.torrent_handle | None = None
        self._info: TorrentInfo | None = None
        self._info_hash: str | None = None
        self._uri: str | None = None
        self._background: bool = False
        self._server: ByteRangeServer | None = None
        self._file_index: int = -1
        self._piece_length: int = 0
        self._file_offset: int = 0
        self._file_size: int = 0
        self._file_path: str = ""
        self._subtitle_files: tuple[TorrentFile, ...] = ()
        self._requested_indices: set[int] = set()
        self._priorities: list[int] = []
        self._last_transfer_at: float | None = None
        self._last_received = 0
        self._download_limit = 0

    def _ensure_session(self) -> lt.session:
        if self._session is not None:
            return self._session
        self._session = lt.session({
            "enable_dht": True,
            "enable_lsd": True,
            "enable_natpmp": True,
            "enable_upnp": True,
            "user_agent": "nab/0.1",
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
        })
        return self._session

    def _add_torrent_params(
        self, uri: str, info_hash: str | None
    ) -> lt.add_torrent_params:
        """Build the params to hand ``add_torrent``.

        Prefers resume data saved on a previous run: it carries the info-dict
        (the torrent metadata), so re-opening skips the swarm metadata fetch
        entirely and rechecks the already-cached files locally. Falls back to
        the source itself — a bare magnet parse, or the .torrent file's own
        info-dict — if there's no resume file or it's unreadable (wrong
        version, truncated write, …). `uri` is any torrent source: a magnet, a
        path, or the URL a metainfo file was fetched from.
        """
        if info_hash is not None:
            path = _resume_path(info_hash)
            if path.is_file():
                try:
                    params = lt.read_resume_data(path.read_bytes())
                    params.save_path = str(_cache_dir())
                    log.info("loaded resume data for %s", info_hash)
                    return params
                except Exception:
                    log.exception("unreadable resume data %s; refetching", path)
        if is_magnet_uri(uri):
            params = lt.parse_magnet_uri(uri)
        else:
            params = lt.add_torrent_params()
            params.ti = _read_torrent_file(uri)
        params.save_path = str(_cache_dir())
        return params

    def open_torrent(
        self,
        uri: str,
        on_progress: ProgressCallback | None = None,
    ) -> TorrentInfo:
        """Add the torrent to the session (if new) and return its video file list.

        `uri` is a magnet link, a path to a .torrent file, or the URL one was
        fetched from. Blocks until metadata arrives — immediately for a
        .torrent file, which ships its own info-dict; from the swarm for a
        bare magnet. Re-opening the torrent that's already open returns the
        in-memory file list for free. Across runs (or after switching
        torrents), resume data saved on ``cleanup`` carries the metadata back,
        so the metadata fetch is skipped rather than re-run against a
        possibly-dead swarm.
        """
        progress = on_progress or _noop_progress

        new_hash = torrent_identity(uri)
        if (
            self._handle is not None
            and self._info is not None
            and new_hash is not None
            and self._info_hash == new_hash
        ):
            log.info("reusing open torrent %s", new_hash)
            return self._info

        # Build the params first: an unusable source (corrupt .torrent file,
        # unparseable magnet) raises here, before we've torn down whatever is
        # currently streaming.
        params = self._add_torrent_params(uri, new_hash)
        if params.ti is None:
            check_storage(Path(params.save_path))
        # Metadata discovery must not start fetching every video in a season.
        params.flags |= lt.torrent_flags.upload_mode

        # Different torrent (or never opened) — drop the old one.
        self.cleanup()
        ses = self._ensure_session()
        self._handle = ses.add_torrent(params)
        self._info_hash = new_hash
        h = self._handle

        # A .torrent file (or recovered resume data) hands us the metadata up
        # front, so skip straight past the swarm wait and its progress chatter.
        if not h.status().has_metadata:
            timeout = TorrentConfig.load().effective_metadata_timeout
            progress("Connecting to swarm…")
            log.info("waiting for torrent metadata...")
            start = time.monotonic()
            deadline = start + timeout
            while not h.status().has_metadata:
                status = h.status()
                if problem := download_error(status.errc, Path(params.save_path)):
                    self.cleanup()
                    raise RuntimeError(problem)
                now = time.monotonic()
                if now > deadline:
                    self.cleanup()
                    raise TimeoutError(
                        f"Timed out waiting for torrent metadata ({timeout}s). "
                        + metadata_hint(status.num_peers, status.list_peers)
                    )
                progress(_metadata_progress(status, now - start))
                time.sleep(0.5)
            log.info("metadata received")

        ti = h.torrent_file()
        info = _build_info(ti, new_hash)
        if not info.video_files:
            fs = ti.files()
            names = [fs.file_path(i) for i in range(fs.num_files())]
            self.cleanup()
            raise ValueError(
                f"No video file found in torrent. Files: {', '.join(names)}"
            )

        self._info = info
        self._uri = uri
        h.prioritize_files([0] * ti.files().num_files())
        self._priorities = [0] * ti.files().num_files()
        h.unset_flags(lt.torrent_flags.upload_mode)
        log.info(
            "torrent has %d video file(s), %d bundled subtitle(s)",
            len(info.video_files), len(info.subtitle_files),
        )
        return info

    def select_file(
        self,
        file_index: int,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[str, str]:
        """Switch the active file in the open torrent. Returns ``(http_url, title)``.

        Reprioritises pieces, restarts the HTTP server on the new file, and
        blocks until enough initial data is buffered for playback. Calling
        with the currently-selected ``file_index`` is a no-op that returns
        the existing URL.
        """
        if self._handle is None or self._info is None:
            raise RuntimeError("No torrent open; call open_torrent first.")

        progress = on_progress or _noop_progress

        if self._file_index == file_index and self._server is not None:
            return self._server.url, Path(self._file_path).name

        h = self._handle
        ti = h.torrent_file()
        fs = ti.files()
        if file_index < 0 or file_index >= fs.num_files():
            raise IndexError(f"File index {file_index} out of range")

        # Stop the old server before reprioritising. A late HTTP range
        # request reading from the old file after we've zeroed its pieces
        # would block forever in wait_for_piece.
        self._stop_server()

        self._file_index = file_index
        self._piece_length = ti.piece_length()
        self._file_offset = fs.file_offset(file_index)
        self._file_size = fs.file_size(file_index)
        self._file_path = str(_cache_dir() / fs.file_path(file_index))
        title = fs.file_name(file_index)
        if self._selected_file_done(h) < self._file_size:
            check_storage(_cache_dir())

        log.info(
            "selected file %d: %s (%d bytes, piece_length=%d)",
            file_index, title, self._file_size, self._piece_length,
        )
        progress(f"Selecting: {title} ({_format_size(self._file_size)})")

        priorities = [0] * fs.num_files()
        for idx in self._requested_indices:
            priorities[idx] = _PREFETCH_PRIORITY
            for sub in self._bundled_subtitles_for(idx):
                priorities[sub.index] = _PREFETCH_PRIORITY
        priorities[file_index] = _STREAM_PRIORITY
        ahead = TorrentConfig.load().effective_download_ahead
        prefetch = self._prefetch_indices(file_index, ahead)
        for idx in prefetch:
            priorities[idx] = _PREFETCH_PRIORITY
        if prefetch:
            log.info("prefetching %d upcoming file(s): %s", len(prefetch), prefetch)

        self._subtitle_files = tuple(self._bundled_subtitles_for(file_index))
        for sub in self._subtitle_files:
            priorities[sub.index] = _SUBTITLE_PRIORITY
        if self._subtitle_files:
            log.info(
                "fetching %d bundled subtitle(s): %s",
                len(self._subtitle_files),
                [s.sub_path for s in self._subtitle_files],
            )

        # Finish the first piece before competing with subtitles or prefetch.
        startup_priorities = [0] * fs.num_files()
        startup_priorities[file_index] = _STREAM_PRIORITY
        h.clear_piece_deadlines()
        h.prioritize_files(startup_priorities)
        h.set_sequential_download(True)

        first_piece = self._file_offset // self._piece_length
        last_piece = (self._file_offset + self._file_size - 1) // self._piece_length

        h.set_piece_deadline(first_piece, 0)
        # A stream from here on, not a queue being finished: the wait below is
        # for this file, and the other torrents make way for it.
        was_background, self._background = self._background, False
        try:
            with _stream_priority.waiting(self):
                self._wait_for_initial_piece(
                    first_piece, ti.piece_size(first_piece), title, progress
                )
        except BaseException:
            self._background = was_background
            raise

        h.prioritize_files(priorities)
        self._priorities = priorities
        buffer_end = min(
            last_piece,
            (self._file_offset + min(self._file_size, _START_BUFFER_BYTES) - 1)
            // self._piece_length,
        )
        for p in range(first_piece, buffer_end + 1):
            h.set_piece_deadline(p, (p - first_piece) * 50)
        tail_start = max(
            first_piece,
            (self._file_offset + self._file_size - min(self._file_size, _TAIL_BUFFER_BYTES))
            // self._piece_length,
        )
        for p in range(last_piece, max(tail_start, buffer_end + 1) - 1, -1):
            h.set_piece_deadline(p, 500 + (last_piece - p) * 50)

        # Sequential download would leave a sidecar stored after the video
        # until the whole video is in. Deadline them just behind the play
        # buffer instead, so they land seconds into playback.
        for sub in self._subtitle_files:
            sub_start = fs.file_offset(sub.index)
            sub_end = sub_start + max(sub.size, 1) - 1
            for p in range(
                sub_start // self._piece_length, sub_end // self._piece_length + 1
            ):
                if 0 <= p < ti.num_pieces():
                    h.set_piece_deadline(p, _SUBTITLE_PIECE_DEADLINE_MS)

        log.info("first piece ready, starting HTTP server")
        progress("Starting stream…")
        self._server = ByteRangeServer(self._file_path, self._file_size, self)
        url = self._server.start()
        return url, title

    def _wait_for_initial_piece(
        self, piece: int, size: int, title: str, progress: ProgressCallback,
    ) -> None:
        """Allow slow first pieces, but fail after a minute without progress."""
        h = self._handle
        log.info("waiting for first piece...")
        last_progress = time.monotonic()
        most_received = 0
        while not h.have_piece(piece):
            s = h.status()
            if problem := download_error(s.errc, _cache_dir()):
                raise RuntimeError(problem)
            received = 0
            for partial in h.get_download_queue():
                if partial["piece_index"] == piece:
                    received = sum(
                        block["block_size"] if block["state"] in (2, 3)
                        else block["bytes_progress"]
                        for block in partial["blocks"]
                    )
                    break
            now = time.monotonic()
            if received > most_received:
                most_received = received
                last_progress = now
            if now - last_progress >= _INITIAL_PIECE_STALL_TIMEOUT:
                raise TimeoutError(
                    "Timed out waiting for initial torrent data "
                    f"(no buffering progress for {_INITIAL_PIECE_STALL_TIMEOUT}s). "
                    "Peers are not supplying the pieces needed to start playback. "
                    "Check your network or VPN, or try another source."
                )
            # A percentage, not bytes: `size` is one piece, and "15.9 MB of
            # 16.0 MB" reads like a buffer that has stopped filling.
            progress(
                f"Buffering… {received * 100 // max(size, 1)}% · "
                f"↓ {_format_size(s.download_rate)}/s · {title}"
            )
            time.sleep(0.3)

    def _prefetch_indices(self, current_index: int, count: int) -> list[int]:
        """File indices of the next ``count`` videos to download ahead.

        Ordered the way the series navigator orders episodes — by the detected
        numeric axis (S01E01, S01E02, …) when there is one, else by the
        torrent's sub-path order — so "download ahead" lines up with "what
        plays next". Returns fewer than ``count`` near the end of the series,
        and an empty list when prefetch is off or the open torrent doesn't
        recognise the current file.
        """
        info = self._info
        if info is None or count <= 0:
            return []
        files = info.video_files
        current = info.by_index(current_index)
        if current is None:
            return []

        names = [f.name for f in files]
        view = detect_series(current.name, [n for n in names if n != current.name])
        if view is not None:
            upcoming = []
            for item in view.items[view.current_index + 1 : view.current_index + 1 + count]:
                f = info.by_name(item.name)
                if f is not None and f.index != current_index:
                    upcoming.append(f.index)
            return upcoming

        pos = files.index(current)
        return [f.index for f in files[pos + 1 : pos + 1 + count]]

    def default_file_index(self, info: TorrentInfo) -> int:
        """Pick a sensible file to play when the user didn't name a file.

        If the videos look like a series (S01E01, S01E02, …), pick the
        lowest-numbered episode. Otherwise pick the largest video (which is
        the right call for "movie + bonus features" torrents).
        """
        if not info.video_files:
            raise ValueError("No video files")
        if len(info.video_files) == 1:
            return info.video_files[0].index

        # Try every video as the detection anchor and keep the biggest series
        # found. Anchoring on a fixed file (e.g. the alphabetically first) is
        # fragile: a sample or bonus track that sorts before the episodes
        # misses the pattern and we end up falling through to "largest."
        names = [f.name for f in info.video_files]
        best_view = None
        for i, candidate in enumerate(names):
            siblings = names[:i] + names[i + 1:]
            view = detect_series(candidate, siblings)
            if view is None:
                continue
            if best_view is None or len(view.items) > len(best_view.items):
                best_view = view

        if best_view is not None:
            match = info.by_name(best_view.items[0].name)
            if match is not None:
                return match.index

        return max(info.video_files, key=lambda f: f.size).index

    def _bundled_subtitles_for(self, file_index: int) -> list[TorrentFile]:
        """Sidecars in the torrent belonging to the file at `file_index`."""
        info = self._info
        if info is None:
            return []
        video = info.by_index(file_index)
        if video is None:
            return []
        return match_subtitle_files(
            video,
            info.subtitle_files,
            sole_video=len(info.video_files) == 1,
        )

    def bundled_subtitles(self) -> tuple[TorrentFile, ...]:
        """Sidecars being fetched for the active file (empty if none apply)."""
        return self._subtitle_files

    def completed_bundled_subtitles(self) -> list[Path]:
        """On-disk paths of the active file's sidecars that finished downloading.

        A partially-written subtitle would hand mpv a truncated file, so a
        sidecar has to be both fully downloaded *and* fully on disk — piece
        completion runs slightly ahead of libtorrent's disk thread. Safe to
        call from any thread.
        """
        h = self._handle
        if h is None or not self._subtitle_files:
            return []
        try:
            progress = h.file_progress()
        except RuntimeError:
            return []  # handle removed under us (raced with cleanup)

        cache = _cache_dir()
        done: list[Path] = []
        for sub in self._subtitle_files:
            if sub.index >= len(progress) or progress[sub.index] < sub.size:
                continue
            path = cache / sub.sub_path
            try:
                if path.stat().st_size >= sub.size:
                    done.append(path)
            except OSError:
                continue  # not written out yet
        return done

    def current_info(self) -> TorrentInfo | None:
        """Return the open torrent's info, or None if nothing is open."""
        return self._info

    def current_file_index(self) -> int:
        """Return the active file's index in the open torrent, or -1."""
        return self._file_index

    def current_file_path(self) -> Path | None:
        """Return the active file's path in the torrent cache, or None.

        The file is sparse while the torrent streams, so this is only good for
        reads that stay inside what has already landed.
        """
        return Path(self._file_path) if self._file_path else None

    def live_status(self) -> TorrentStatus | None:
        """Snapshot the open torrent's transfer stats, or None if nothing's open.

        Safe to call from any thread (libtorrent's ``status()`` is). Returns
        None if the handle was removed under us (raced with ``cleanup()``).
        """
        h = self._handle
        if h is None:
            return None
        try:
            s = h.status()
            total_done = self._selected_file_done(h)
        except RuntimeError:
            return None
        return TorrentStatus(
            download_rate=s.download_rate,
            upload_rate=s.upload_rate,
            num_peers=s.num_peers,
            num_seeds=s.num_seeds,
            total_done=total_done,
            total_wanted=self._file_size,
            problem=self._download_problem(s),
        )

    def _download_problem(self, status) -> str:
        """Explain transfer failures and prolonged stalls without guessing a dead swarm."""
        if problem := download_error(status.errc, _cache_dir()):
            return problem
        now = time.monotonic()
        received = status.total_payload_download
        if (
            self._last_transfer_at is None or received != self._last_received
            or status.is_finished
        ):
            self._last_transfer_at = now
            self._last_received = received
        if status.is_finished or now - self._last_transfer_at < 60:
            return ""
        if status.num_peers == 0:
            return (
                "Download stalled: no data received for at least a minute and "
                "no peers are connected. Check your network or VPN, "
                "or try another source."
            )
        return (
            "Download stalled: connected peers have supplied no data for at least "
            "a minute. Keep waiting or try another source."
        )

    def _selected_file_done(self, h: lt.torrent_handle) -> int:
        """Return downloaded bytes for the currently selected file."""
        if (
            self._file_index < 0
            or self._file_size <= 0
            or self._piece_length <= 0
        ):
            return 0

        first_piece = self._file_offset // self._piece_length
        last_piece = (self._file_offset + self._file_size - 1) // self._piece_length
        file_start = self._file_offset
        file_end = self._file_offset + self._file_size
        done = 0

        for piece in range(first_piece, last_piece + 1):
            if not h.have_piece(piece):
                continue
            piece_start = piece * self._piece_length
            piece_end = piece_start + self._piece_length
            overlap_start = max(file_start, piece_start)
            overlap_end = min(file_end, piece_end)
            done += max(0, overlap_end - overlap_start)

        return min(done, self._file_size)

    def pieces_for_range(self, file_offset: int, length: int) -> range:
        """Return piece indices covering a byte range within the video file.

        Returns an empty range once the engine has been cleaned up so a late
        HTTP handler reads straight from whatever's on disk without waiting.
        """
        if self._piece_length == 0 or self._handle is None:
            return range(0)
        abs_start = self._file_offset + file_offset
        abs_end = self._file_offset + file_offset + length - 1
        first = abs_start // self._piece_length
        last = abs_end // self._piece_length
        return range(first, last + 1)

    def has_landed(self, path: Path, start: int, end: int) -> bool:
        """Whether bytes `start` to `end` of the file at `path` are downloaded.

        False once some other file is the active one. Asks for nothing, so
        the download carries on in its own order.
        """
        if self.current_file_path() != path or self._handle is None:
            return False
        length = min(end, self._file_size) - start
        return all(
            self.wait_for_piece(piece, timeout=0)
            for piece in self.pieces_for_range(start, max(1, length))
        )

    def wait_for_piece(self, piece_index: int, timeout: float = _PIECE_WAIT_TIMEOUT) -> bool:
        """Block until a piece is downloaded. Returns False on timeout or once
        the engine has been cleaned up (handle gone, race with `cleanup()`)."""
        h = self._handle
        if h is None:
            return False
        try:
            # Keep the urgent buffer moving even while serving cached pieces.
            # Otherwise only startup has read-ahead deadlines; later playback
            # requests one missing piece at a time, after the player needs it.
            if timeout > 0 and self._piece_length > 0 and self._file_size > 0:
                first = self._file_offset // self._piece_length
                last = (self._file_offset + self._file_size - 1) // self._piece_length
                if first <= piece_index <= last:
                    end = min(last, piece_index + max(
                        1, (_START_BUFFER_BYTES + self._piece_length - 1)
                        // self._piece_length,
                    ))
                    for piece in range(piece_index, end + 1):
                        if not h.have_piece(piece):
                            h.set_piece_deadline(piece, (piece - piece_index) * 50)
            if h.have_piece(piece_index):
                return True
            if timeout <= 0:
                return False  # cache probe, without requesting data or waiting
            h.set_piece_deadline(piece_index, 0)
            deadline = time.monotonic() + timeout
            with _stream_priority.waiting(self):
                while not h.have_piece(piece_index):
                    if self._handle is None:
                        return False
                    if time.monotonic() > deadline:
                        log.warning("timed out waiting for piece %d", piece_index)
                        return False
                    time.sleep(0.1)
            return True
        except RuntimeError as exc:
            # libtorrent raises "invalid torrent handle used" if the handle is
            # removed under us (typically: cleanup() ran between our None check
            # and the next have_piece call).
            log.info("torrent handle gone during wait_for_piece: %s", exc)
            return False

    def _save_resume_data(self) -> None:
        """Persist resume data (including the info-dict) for the open torrent.

        Best-effort: keyed by info-hash in the cache dir, this lets the next
        ``open_torrent`` skip the metadata fetch and the full piece re-hash.
        Blocks briefly waiting for libtorrent's alert; never raises.
        """
        h, ses = self._handle, self._session
        if h is None or ses is None or not self._info_hash:
            return
        try:
            if not h.status().has_metadata:
                return  # nothing worth saving yet
            h.save_resume_data(lt.torrent_handle.save_info_dict)
            deadline = time.monotonic() + _RESUME_SAVE_TIMEOUT
            while time.monotonic() < deadline:
                ses.wait_for_alert(200)
                for a in ses.pop_alerts():
                    if isinstance(a, lt.save_resume_data_alert):
                        path = _resume_path(self._info_hash)
                        path.write_bytes(lt.write_resume_data_buf(a.params))
                        log.info("saved resume data: %s", path)
                        return
                    if isinstance(a, lt.save_resume_data_failed_alert):
                        log.info("resume data save skipped: %s", a.message())
                        return
            log.info("timed out saving resume data for %s", self._info_hash)
        except Exception:
            log.exception("failed to save resume data")

    def queue_file(self, file_index: int) -> None:
        """Request a video without starting a server or disturbing playback."""
        if self._handle is None or self._info is None:
            raise RuntimeError("No torrent open")
        if self._info.by_index(file_index) is None:
            raise ValueError("Video not found in torrent")
        if self._handle.file_progress()[file_index] < self._info.by_index(file_index).size:
            check_storage(_cache_dir())
        self._last_transfer_at = None
        self._requested_indices.add(file_index)
        priorities = list(self._priorities or self._handle.get_file_priorities())
        priorities[file_index] = max(priorities[file_index], _PREFETCH_PRIORITY)
        for sub in self._bundled_subtitles_for(file_index):
            priorities[sub.index] = max(priorities[sub.index], _PREFETCH_PRIORITY)
        self._handle.prioritize_files(priorities)
        self._priorities = priorities
        if self._server is None:
            self._background = True
            self._handle.set_sequential_download(True)

    def file_downloads(self) -> dict[tuple[str, str], DownloadStatus]:
        h, info = self._handle, self._info
        if h is None or info is None or not info.info_hash:
            return {}
        try:
            progress = h.file_progress(lt.torrent_handle.piece_granularity)
            priorities = self._priorities or h.get_file_priorities()
            error = h.status().errc
            return {
                (info.info_hash, f.sub_path): DownloadStatus(
                    done=progress[f.index], size=f.size,
                    wanted=priorities[f.index] > 0,
                    error=download_error(error, _cache_dir()),
                ) for f in info.video_files
            }
        except RuntimeError:
            return {}

    def release_stream(self) -> None:
        """End the stream, leaving the torrent to finish what it has queued.

        The active file and the episodes prefetched behind it keep the
        priorities ``select_file`` gave them, so they carry on downloading with
        nothing playing. A torrent still being opened has no queue yet — every
        file is wanted by default — so it's dropped instead of fetched whole.
        """
        h = self._handle
        if h is None or self._background:
            return
        if self._file_index < 0:
            self.cleanup()
            return
        self._stop_server()
        self._forget_stream()
        self._background = True
        try:
            h.clear_piece_deadlines()  # nobody's waiting on those pieces now
        except RuntimeError as exc:
            log.info("torrent handle gone during release_stream: %s", exc)
        log.info("stream released; finishing %s in the background", self._info_hash)

    def background_status(self) -> BackgroundStatus | None:
        """Snapshot the queue being finished, or None if that isn't happening.

        Safe to call from any thread. Returns None if the handle was removed
        under us (raced with ``cleanup()``).
        """
        h, info, uri = self._handle, self._info, self._uri
        if not self._background or h is None or info is None or uri is None:
            return None
        try:
            s = h.status()
            priorities = self._priorities or h.get_file_priorities()
            progress = h.file_progress(lt.torrent_handle.piece_granularity)
            fs = h.torrent_file().files()
            sizes = [fs.file_size(i) for i in range(fs.num_files())]
        except RuntimeError:
            return None
        pending = [
            f
            for f in info.video_files
            if priorities[f.index] > 0 and progress[f.index] < f.size
        ]
        pending.sort(key=lambda f: priorities[f.index], reverse=True)
        return BackgroundStatus(
            source=uri,
            name=info.name,
            pending=tuple(pending),
            download_rate=s.download_rate,
            upload_rate=s.upload_rate,
            num_peers=s.num_peers,
            total_done=sum(progress[i] for i, p in enumerate(priorities) if p > 0),
            total_wanted=sum(sizes[i] for i, p in enumerate(priorities) if p > 0),
            finished=all(progress[i] >= sizes[i] for i, p in enumerate(priorities) if p > 0),
            problem=self._download_problem(s),
            yielding=self.yielding,
        )

    def limit_download(self, limit: int) -> None:
        """Cap this torrent's download rate at `limit` bytes/s; 0 lifts the cap."""
        session = self._session
        if session is None or limit == self._download_limit:
            return
        session.apply_settings({"download_rate_limit": limit})
        self._download_limit = limit

    @property
    def yielding(self) -> bool:
        """Whether the download is being held back for a stream."""
        return self._download_limit > 0

    def drop_background(self) -> None:
        """Remove the torrent if it's only finishing its queue (files stay cached)."""
        if self._background:
            self.cleanup()

    def _stop_server(self) -> None:
        if self._server is not None:
            self._server.stop()
            self._server = None

    def _forget_stream(self) -> None:
        """Clear everything describing the file being streamed."""
        self._file_index = -1
        self._piece_length = 0
        self._file_offset = 0
        self._file_size = 0
        self._file_path = ""
        self._subtitle_files = ()

    def cleanup(self) -> None:
        """Stop serving and remove the torrent from the session (files stay cached)."""
        self._stop_server()
        self._save_resume_data()
        if self._handle is not None and self._session is not None:
            try:
                self._session.remove_torrent(self._handle)
            except Exception:
                log.exception("failed to remove torrent")
            self._handle = None
        self._info = None
        self._info_hash = None
        self._uri = None
        self._background = False
        self._requested_indices.clear()
        self._priorities = []
        self._last_transfer_at = None
        self._last_received = 0
        self._forget_stream()

    def shutdown(self) -> None:
        """Tear down the engine completely (call on app exit)."""
        self.cleanup()
        self._session = None
        self._download_limit = 0


_engine: TorrentEngine | None = None
_engines: dict[str, TorrentEngine] = {}
# Serialise mutations from resolver/download workers. Polling snapshots never
# takes this lock, so slow metadata discovery cannot freeze the GTK thread.
torrent_operation = threading.RLock()


class _StreamPriority:
    """Holds the other torrents back while a stream is short of data.

    Every torrent runs in a session of its own, so libtorrent can't weigh one
    against another: a queue finishing in the background takes as much of the
    line as the stream someone is waiting to watch. Whenever the stream has to
    wait for a piece, the rest are cut to a trickle, and let go again a moment
    after it last had to.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting = 0
        self._lift: threading.Timer | None = None

    @contextmanager
    def waiting(self, stream: TorrentEngine) -> Iterator[None]:
        """Slow every torrent but `stream` for as long as the block runs."""
        if stream._background:
            # A read still draining from a stream that has since been released.
            yield
            return
        with self._lock:
            self._waiting += 1
            if self._lift is not None:
                self._lift.cancel()
                self._lift = None
            for engine in list(_engines.values()):
                engine.limit_download(0 if engine is stream else _YIELD_RATE_LIMIT)
        try:
            yield
        finally:
            with self._lock:
                self._waiting -= 1
                if not self._waiting and any(e.yielding for e in list(_engines.values())):
                    timer = threading.Timer(_YIELD_HOLD, lambda: self._resume(timer))
                    timer.daemon = True
                    timer.start()
                    self._lift = timer

    def _resume(self, timer: threading.Timer) -> None:
        with self._lock:
            # Cancelling can't stop a timer that has already fired: a stream
            # that started waiting since then has taken this one's place.
            if self._lift is not timer:
                return
            self._lift = None
            for engine in list(_engines.values()):
                engine.limit_download(0)


_stream_priority = _StreamPriority()


def get_engine() -> TorrentEngine:
    global _engine
    if _engine is None:
        _engine = TorrentEngine()
    return _engine


def open_engine(uri: str, on_progress=None) -> TorrentEngine:
    """Make a torrent active, retaining other torrents and their queues."""
    global _engine
    identity = torrent_identity(uri) or uri
    candidate = _engines.get(identity)
    if candidate is None:
        candidate = TorrentEngine()
        try:
            candidate.open_torrent(uri, on_progress)
        except Exception:
            candidate.shutdown()
            raise
        _engines[identity] = candidate
    if _engine is not None and _engine is not candidate:
        _engine.release_stream()
    _engine = candidate
    return candidate


def queue_download(input_str: str) -> tuple[str, TorrentInfo]:
    """Open and queue a torrent video while the active stream keeps running."""
    from nab.resolver.source import (
        _prepare_torrent_source,
        classify,
        split_torrent_fragment,
    )
    base, sub_path = split_torrent_fragment(input_str)
    kind = classify(base)
    if not kind.is_torrent:
        raise ValueError("Background downloads require a magnet or .torrent source")
    base = _prepare_torrent_source(base, kind, None)
    with torrent_operation:
        identity = torrent_identity(base) or base
        engine = _engines.get(identity)
        new = engine is None
        if new:
            engine = TorrentEngine()
        try:
            info = engine.open_torrent(base)
            file = info.by_sub_path(sub_path) if sub_path is not None else None
            if sub_path is not None and file is None:
                raise ValueError("Requested video is no longer in the torrent")
            index = file.index if file else engine.default_file_index(info)
            engine.queue_file(index)
        except Exception:
            if new:
                engine.shutdown()
            raise
        _engines[identity] = engine
        return base, info


def fetch_info(uri: str) -> TorrentInfo:
    """What the torrent `uri` holds, asking the swarm only if nothing here knows.

    Downloads no files. What the swarm says is saved as resume data, so
    opening the torrent later doesn't have to ask again. The wait happens
    outside `torrent_operation`: it can take minutes, and playback shouldn't
    have to sit it out.
    """
    engine = _engines.get(torrent_identity(uri) or uri)
    if engine is not None and (info := engine.current_info()) is not None:
        return info
    if (info := read_cached_info(uri)) is not None and info.video_files:
        return info
    engine = TorrentEngine()
    try:
        return engine.open_torrent(uri)
    finally:
        engine.shutdown()


def download_ahead(input_str: str, still_wanted: Callable[[], bool]) -> bool:
    """Queue an upcoming episode from a torrent other than the one streaming.

    Returns whether it was queued: not when it's already on disk, or when
    `still_wanted` says playback has moved on while its metadata was fetched.
    """
    from nab.resolver.source import (
        _prepare_torrent_source,
        classify,
        split_torrent_fragment,
    )
    base, sub_path = split_torrent_fragment(input_str)
    base = _prepare_torrent_source(base, classify(base), None)
    # Asked outside `torrent_operation`, which playback may be waiting for.
    info = fetch_info(base)
    saved = cached_downloads(info.info_hash) if info.info_hash else {}
    status = saved.get((info.info_hash, sub_path))
    if (status is not None and status.ready) or not still_wanted():
        return False
    queue_download(input_str)
    return True


def live_downloads() -> dict[tuple[str, str], DownloadStatus]:
    result = {}
    for engine in list(_engines.values()):
        result.update(engine.file_downloads())
    return result


def delete_downloads(torrents: list[tuple[str, str]]) -> None:
    """Delete a title's torrent payloads, retaining metadata for later replay.

    Run on a worker. Libtorrent removes its own files and empty directories;
    unrelated files in the same directory are left alone. Wait for its disk
    operation to finish before reporting success. Never fetch missing metadata.
    """
    global _engine
    with torrent_operation:
        plans = []
        for info_hash, source in dict(torrents).items():
            if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", info_hash):
                raise ValueError("Invalid torrent identity")
            live = next((e for e in _engines.values() if e._info_hash == info_hash), None)
            if live is not None and live._file_index >= 0 and not live._background:
                raise ValueError("Stop playback of this title before deleting its downloads.")
            ti = live._handle.torrent_file() if live is not None else None
            path = _resume_path(info_hash)
            if ti is None and path.is_file():
                ti = lt.read_resume_data(path.read_bytes()).ti
            if ti is None and not is_magnet_uri(source):
                ti = _read_torrent_file(source)
            if ti is None:
                raise ValueError(
                    "Torrent metadata is missing. Nab cannot safely identify all "
                    "downloaded files. Remove them manually from the cache directory."
                )
            if _hash_string(ti.info_hashes()) != info_hash:
                raise ValueError("Torrent metadata has changed; no files were deleted.")
            plans.append((info_hash, ti, live))

        # A paused, offline session handles torrents no longer open in Nab.
        disk_session = None
        for info_hash, ti, live in plans:
            params = lt.add_torrent_params()
            params.ti = ti
            params.save_path = str(_cache_dir())
            params.flags |= lt.torrent_flags.paused
            params.flags &= ~lt.torrent_flags.auto_managed
            if live is not None:
                params.save_path = live._handle.status().save_path
                session, handle = live._session, live._handle
            else:
                if disk_session is None:
                    disk_session = lt.session({
                        "listen_interfaces": "",
                        "enable_dht": False,
                        "enable_lsd": False,
                        "enable_upnp": False,
                        "enable_natpmp": False,
                    })
                session = disk_session
                handle = session.add_torrent(params)

            # Keep the info-dict (especially for magnets), but discard verified
            # pieces and priorities so deleted data cannot still appear Ready.
            _resume_path(info_hash).write_bytes(lt.write_resume_data_buf(params))
            session.remove_torrent(handle, lt.session.delete_files)
            if live is not None:
                live._handle = None
                live.cleanup()
                for identity, engine in list(_engines.items()):
                    if engine is live:
                        _engines.pop(identity)
                if _engine is live:
                    _engine = None

            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                session.wait_for_alert(200)
                for alert in session.pop_alerts():
                    if isinstance(alert, lt.torrent_delete_failed_alert):
                        # Libtorrent also reports failure when a directory
                        # contains unrelated files. Success means every payload
                        # file is gone; we deliberately keep those directories.
                        fs = ti.files()
                        remaining = [
                            Path(params.save_path) / fs.file_path(i)
                            for i in range(fs.num_files())
                        ]
                        if any(p.exists() or p.is_symlink() for p in remaining):
                            raise OSError(f"Could not delete downloaded files: {alert.message()}")
                        break
                    if isinstance(alert, lt.torrent_deleted_alert):
                        break
                else:
                    continue
                break
            else:
                raise TimeoutError("Timed out waiting for downloaded files to be deleted.")


@lru_cache(maxsize=256)
def _cached_downloads(path: str, mtime: int, size: int) -> dict[str, DownloadStatus]:
    params = lt.read_resume_data(Path(path).read_bytes())
    ti = params.ti
    if ti is None:
        return {}
    pieces = params.have_pieces
    fs = ti.files()
    length = ti.piece_length()
    result = {}
    for i in range(fs.num_files()):
        start, size = fs.file_offset(i), fs.file_size(i)
        end = start + size
        done = sum(
            max(0, min(end, (p + 1) * length) - max(start, p * length))
            for p in range(start // length, (end + length - 1) // length)
            if p < len(pieces) and pieces[p]
        )
        result[fs.file_path(i)] = DownloadStatus(done=done, size=size)
    return result


def cached_downloads(info_hash: str) -> dict[tuple[str, str], DownloadStatus]:
    """Use saved verified pieces, never the apparent size of a sparse file."""
    path = _resume_path(info_hash)
    try:
        stat = path.stat()
        saved = _cached_downloads(str(path), stat.st_mtime_ns, stat.st_size)
        result = {}
        for sub_path, status in saved.items():
            target = _cache_dir() / sub_path
            # Clearing/changing the cache invalidates previously ready files.
            if target.is_file() and target.stat().st_size >= status.size:
                result[(info_hash, sub_path)] = status
        return result
    except (OSError, RuntimeError, ValueError):
        return {}


def stream_releaser() -> Callable[[], None]:
    """Capture the stream that is live now; the result ends it, and only it.

    Releasing waits on the HTTP server and possibly on libtorrent, so the
    returned callable is meant for a worker. If a newer stream has started by
    the time it runs, that one is left alone.
    """
    engine = _engine
    server = engine._server if engine is not None else None

    def release() -> None:
        with torrent_operation:
            if engine is not None and engine._server is server:
                engine.release_stream()

    return release


def drop_engine_background() -> None:
    # The caller schedules this on a worker: saving resume data can block.
    with torrent_operation:
        for identity, engine in list(_engines.items()):
            if engine._background:
                engine.shutdown()
                _engines.pop(identity, None)


def stop_downloads(info_hashes: Iterable[str]) -> None:
    """Stop these torrents' background queues, keeping what they downloaded.

    Run on a worker: saving resume data can block. A torrent that is being
    streamed is left alone.
    """
    stopping = set(info_hashes)
    with torrent_operation:
        for identity, engine in list(_engines.items()):
            if engine._background and engine._info_hash in stopping:
                engine.shutdown()
                _engines.pop(identity, None)


def engine_status() -> TorrentStatus | None:
    """Live transfer stats for the engine's open torrent, or None."""
    if _engine is None:
        return None
    return _engine.live_status()


def engine_background_status() -> BackgroundStatus | None:
    """Combined transfer progress of every background torrent."""
    states = [s for e in list(_engines.values()) if (s := e.background_status())]
    if not states:
        return None
    first = states[0]
    return BackgroundStatus(
        source=first.source,
        name=first.name if len(states) == 1 else f"{len(states)} torrents",
        pending=first.pending if len(states) == 1 else (),
        download_rate=sum(s.download_rate for s in states),
        upload_rate=sum(s.upload_rate for s in states),
        num_peers=sum(s.num_peers for s in states),
        total_done=sum(s.total_done for s in states),
        total_wanted=sum(s.total_wanted for s in states),
        finished=all(s.finished for s in states),
        problem="\n".join(f"{s.name}: {s.problem}" for s in states if s.problem),
        yielding=any(s.yielding for s in states),
    )


def reap_background() -> None:
    """Save and stop completed queues, so they don't seed indefinitely."""
    with torrent_operation:
        for identity, engine in list(_engines.items()):
            status = engine.background_status()
            if status is not None and status.finished:
                engine.shutdown()
                _engines.pop(identity, None)


def shutdown_engine() -> None:
    global _engine
    with torrent_operation:
        engines = set(_engines.values())
        if _engine is not None:
            engines.add(_engine)
        for engine in engines:
            engine.shutdown()
        _engines.clear()
        _engine = None

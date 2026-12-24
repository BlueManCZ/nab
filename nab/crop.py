"""Crops away black bars that are part of the video itself.

Films and shows shaped differently from their file carry the difference as
black bars in every frame. mpv takes those for picture, so on a screen that
isn't 16:9 they end up boxed in on all four sides.

FFmpeg looks at single frames spread over the whole file, and the crop is the
smallest area that holds the picture of every one of them. That way a scene
too dark to show its edges can't narrow it, and a film that switches to a
taller picture for some scenes keeps the taller shape throughout. A torrent is
looked at as it lands, widening the crop if what arrives needs more room.

Reading the file separately, rather than asking mpv for what it shows, is what
makes that possible: once mpv crops, everything it can hand out is cropped.
"""

import json
import logging
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from nab.player import Player, PlayerError
from nab.playlist import source_entry
from nab.resolver import ResolvedSource
from nab.resolver.source import video_path

log = logging.getLogger(__name__)

# Seconds between the frames looked at, and the most of them for one file.
_SPACING = 60.0
_MAX_SAMPLES = 120
# The part of the file worth looking at. Studio logos and credits often have
# a shape of their own.
_SPAN = (0.03, 0.93)
# Samples wanted before cropping, or as many as can be read so far.
_FIRST_PASS = 24
# This many have to show the same picture area.
_MIN_AGREEING = 3
# How far apart two areas may be and still count as the same, in pixels.
_TOLERANCE = 8
# Bars thinner than this share of the frame aren't worth a crop, and a picture
# smaller than that share of it is more likely a misreading.
_MIN_BARS = 0.02
_MIN_PICTURE = 0.5
# A line of pixels brighter than this on average is picture. Video black is
# 16/255; the margin above it covers compression noise.
_BLACK_LEVEL = 0.08

_TIMEOUT = 10.0
# How often to look for more of a file that is still downloading.
_RETRY_DELAY = 10.0
# Reads of one frame that may fail before it is given up on.
_MAX_ATTEMPTS = 3
# How far a moment may lie from where the file's average bitrate puts it, as a
# share of the file.
_BITRATE_SLACK = 0.02

_EDGES = re.compile(r"x1:(-?\d+) x2:(-?\d+) y1:(-?\d+) y2:(-?\d+)")

# Whether a file has the bytes from the first offset up to the second.
type Landed = Callable[[int, int], bool]


@dataclass(frozen=True, slots=True)
class Area:
    """A rectangle of the frame; `right` and `bottom` lie just outside it."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def __or__(self, other: Self) -> Self:
        return type(self)(
            min(self.left, other.left), min(self.top, other.top),
            max(self.right, other.right), max(self.bottom, other.bottom),
        )

    def matches(self, other: Self) -> bool:
        return max(
            abs(self.left - other.left), abs(self.top - other.top),
            abs(self.right - other.right), abs(self.bottom - other.bottom),
        ) <= _TOLERANCE

    def __str__(self) -> str:
        """The way mpv's ``video-crop`` takes it."""
        return f"{self.width}x{self.height}+{self.left}+{self.top}"


@dataclass(frozen=True, slots=True)
class Video:
    path: Path
    width: int
    height: int
    duration: float


def choose_crop(video: Video, samples: Iterable[Area]) -> Area | None:
    """The area to crop to so no sample loses any picture, or None for no crop."""
    samples = list(samples)
    if not samples:
        return None
    picture = samples[0]
    for area in samples[1:]:
        picture |= area
    # Dark scenes each look like a different shape; the real one keeps coming up.
    if not any(
        sum(area.matches(other) for other in samples) >= _MIN_AGREEING for area in samples
    ):
        return None
    # Chroma is stored at half the resolution, so keep to even pixels.
    left, top = picture.left & ~1, picture.top & ~1
    right = min(picture.right + (picture.right & 1), video.width)
    bottom = min(picture.bottom + (picture.bottom & 1), video.height)
    if right - left > video.width * (1 - _MIN_BARS):
        left, right = 0, video.width
    if bottom - top > video.height * (1 - _MIN_BARS):
        top, bottom = 0, video.height
    crop = Area(left, top, right, bottom)
    if crop == Area(0, 0, video.width, video.height):
        return None
    if crop.width < video.width * _MIN_PICTURE or crop.height < video.height * _MIN_PICTURE:
        return None
    return crop


def sample_times(duration: float) -> list[float]:
    """When to look, ordered so that any first few are spread over the file."""
    start, end = (duration * share for share in _SPAN)
    count = min(_MAX_SAMPLES, max(_MIN_AGREEING * 2, round((end - start) / _SPACING)))
    times = [start + (end - start) * (n + 0.5) / count for n in range(count)]
    stride = max(1, count // 8)
    return [time for offset in range(stride) for time in times[offset::stride]]


# -------------------------------------------------------------------- FFmpeg


def _run(tool: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        proc = subprocess.run(
            [tool, *args], check=False, capture_output=True, text=True, errors="replace",
            stdin=subprocess.DEVNULL, timeout=_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("%s failed: %s", tool, exc)
        return None
    return proc if proc.returncode == 0 else None


def probe(path: Path) -> Video | None:
    """The frame size and length of the video at `path`, if they can be read."""
    proc = _run(
        "ffprobe", "-v", "error", "-select_streams", "V:0",
        "-show_entries", "stream=width,height:format=duration", "-of", "json", f"file:{path}",
    )
    if proc is None:
        return None
    try:
        data = json.loads(proc.stdout)
        stream = data["streams"][0]
        video = Video(
            path, int(stream["width"]), int(stream["height"]), float(data["format"]["duration"])
        )
    except (ValueError, KeyError, IndexError):
        return None
    return video if min(video.width, video.height, video.duration) > 0 else None


def picture_area(video: Video, time: float) -> Area | None:
    """Where the picture is in the frame near `time`, or None if it's unreadable.

    An all black frame has an empty area, at the middle of the frame.
    """
    proc = _run(
        "ffmpeg", "-hide_banner", "-nostats",
        # Better no answer than one from a frame that is partly missing.
        "-xerror", "-err_detect", "explode",
        # The nearest keyframe will do, and is the cheapest frame to decode.
        "-threads", "1", "-noautorotate", "-noaccurate_seek", "-skip_frame", "nokey",
        "-ss", f"{time:.3f}", "-i", f"file:{video.path}",
        "-map", "0:V:0", "-frames:v", "1",
        "-vf", f"cropdetect=limit={_BLACK_LEVEL}:round=2:skip=0:reset=1", "-f", "null", "-",
    )
    if proc is None or not (found := _EDGES.findall(proc.stderr)):
        return None
    left, right, top, bottom = map(int, found[-1])
    if left >= right or top >= bottom:
        x, y = video.width // 2, video.height // 2
        return Area(x, y, x, y)
    return Area(left, top, right + 1, bottom + 1)


# ------------------------------------------------------------------ watching


def _everything_landed(_start: int, _end: int) -> bool:
    return True


def _landed(source: ResolvedSource, path: Path) -> Landed:
    if not source.source_type.is_torrent:
        return _everything_landed
    from nab.torrent.engine import get_engine

    engine = get_engine()
    return lambda start, end: engine.has_landed(path, start, end)


class _Watch:
    """Works out the crop for one file and keeps mpv to it while it plays."""

    def __init__(self, player: Player, source: ResolvedSource) -> None:
        self._player = player
        self._source = source
        self._entry = source_entry(source)
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._crop = ""
        # What mpv was last told, for as long as it has the file open.
        self._applied = ""

    def start(self) -> None:
        threading.Thread(target=self._work, name="black-bars", daemon=True).start()

    def stop(self) -> None:
        """Change nothing from now on. mpv drops the crop along with the file."""
        self._stopped.set()

    def undo(self) -> None:
        """Take the crop off the file while it plays."""
        self.stop()
        with self._lock:
            self._crop = ""
            self._apply()

    def reopened(self) -> None:
        """mpv has loaded a file, and with that dropped the crop of the last."""
        with self._lock:
            if self._stopped.is_set():
                return
            # Unless it was set while this one was loading, which counts.
            if self._applied and self._read_crop() != self._applied:
                self._applied = ""
            self._apply()

    def _work(self) -> None:
        try:
            self._sample()
        except Exception:
            log.exception("looking for black bars failed")

    def _sample(self) -> None:
        path = video_path(self._source)
        if path is None:
            return
        landed = _landed(self._source, path)
        while (video := probe(path)) is None:
            # A torrent may not have the part that describes the file yet.
            if landed is _everything_landed or self._stopped.wait(_RETRY_DELAY):
                return
        size = path.stat().st_size

        def readable(time: float) -> bool:
            share = time / video.duration
            return landed(
                int(size * max(0.0, share - _BITRATE_SLACK)),
                int(size * min(1.0, share + _BITRATE_SLACK)),
            )

        areas: list[Area] = []
        attempts = dict.fromkeys(sample_times(video.duration), 0)
        while attempts:
            for time in list(attempts):
                if self._stopped.is_set():
                    return
                if not readable(time):
                    continue
                area = picture_area(video, time)
                if area is not None:
                    del attempts[time]
                    if area.width:
                        areas.append(area)
                        if len(areas) >= _FIRST_PASS:
                            self._decide(video, areas)
                else:
                    attempts[time] += 1
                    if attempts[time] >= _MAX_ATTEMPTS:
                        del attempts[time]
            self._decide(video, areas)
            if attempts and self._stopped.wait(_RETRY_DELAY):
                return

    def _decide(self, video: Video, areas: list[Area]) -> None:
        crop = str(choose_crop(video, areas) or "")
        with self._lock:
            if self._stopped.is_set() or crop == self._crop:
                return
            log.info("black bars: cropping %s to %s", video.path.name, crop or "nothing")
            self._crop = crop
            self._apply()

    def _read_crop(self) -> str:
        try:
            return self._player.command("get_property", "video-crop") or ""
        except PlayerError:
            return ""

    def _apply(self) -> None:
        """Bring mpv in line. Call with the lock held."""
        if self._crop == self._applied:
            return
        try:
            if self._player.command("get_property", "path") != self._entry:
                return
            if self._read_crop() != self._applied:
                # Set in mpv.conf or by hand, which is the user's to decide.
                return
            # Local to the file, so mpv forgets it by the next one.
            self._player.set_property("file-local-options/video-crop", self._crop)
        except PlayerError as exc:
            # Not loaded yet, in which case `reopened` follows, or gone.
            log.debug("couldn't set the crop: %s", exc)
            return
        self._applied = self._crop


class BarCropper:
    """Crops the black bars off whatever mpv is playing, while it's turned on."""

    def __init__(self, enabled: bool) -> None:
        self._enabled = enabled
        self._playing: tuple[Player, ResolvedSource] | None = None
        self._watch: _Watch | None = None

    def follow(self, player: Player, source: ResolvedSource) -> None:
        """Take on `source`, which `player` was just told to open."""
        self.stop()
        self._playing = player, source
        self._start()

    def on_file_loaded(self) -> None:
        """mpv has opened a file. Any thread."""
        if (watch := self._watch) is not None:
            watch.reopened()

    def stop(self) -> None:
        self._playing = None
        if self._watch is not None:
            self._watch.stop()
            self._watch = None

    def configure(self, enabled: bool) -> None:
        """Take on the preference, live."""
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if self._watch is not None:
            self._watch.undo()
            self._watch = None
        self._start()

    def _start(self) -> None:
        if not self._enabled or self._playing is None:
            return
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            log.info("FFmpeg not on PATH; black bars stay")
            return
        self._watch = _Watch(*self._playing)
        self._watch.start()

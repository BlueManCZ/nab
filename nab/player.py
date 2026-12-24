"""mpv controller built on `python-mpv-jsonipc`.

Spawns mpv in its own window with HDR-friendly flags (`--vo=gpu-next`,
`--hwdec=auto-safe`) and exposes a slim, nab-shaped surface for commands,
properties, events, and disconnect notification. The rest of the app doesn't
need to know about attribute-style property access or the underlying library's
command shape.
"""

import logging
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import python_mpv_jsonipc
from python_mpv_jsonipc import MPV, MPVError

from nab.paths import config_home, runtime_dir

log = logging.getLogger(__name__)

_DISCONNECTED = "mpv disconnected"
_COMMAND_TIMEOUT = 10

# Commands are issued from the GTK thread, so a stuck mpv must not hold one
# for the library's default two minutes. The library reads this at call time.
python_mpv_jsonipc.TIMEOUT = _COMMAND_TIMEOUT


class PlayerError(RuntimeError):
    pass


def _mpv_config_dir() -> Path:
    p = config_home() / "mpv"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ytdl_options() -> dict[str, str]:
    """Point mpv at the yt-dlp installed with Nab.

    mpv looks for one on PATH, which leaves out Nab's environment when it is
    started from the app launcher. Without a copy beside the interpreter,
    mpv's own lookup stands.
    """
    ytdlp = Path(sys.executable).with_name("yt-dlp")
    if not ytdlp.is_file():
        return {}
    # -append takes one option as is, so a comma in the path is harmless.
    return {"script_opts_append": f"ytdl_hook-ytdl_path={ytdlp}"}


def file_options(*, start: float | None = None, torrent: bool = False) -> dict[str, str]:
    """The options mpv should open one file with.

    If `start` is given (>0), mpv begins playback at that offset once the
    file opens. Having it applied as the file opens is more reliable than a
    follow-up ``set_property("time-pos", ...)`` — a separate seek issued
    before mpv has the file open is silently dropped as "property
    unavailable".

    Torrent buffering is handled by Nab, so automatic HTTP reconnects are
    disabled for that file to allow unavailable metadata to be skipped.
    """
    options: dict[str, str] = {}
    if start is not None and start > 0:
        options["start"] = str(start)
    if torrent:
        # Nab's HTTP server waits for video pieces itself. If it ends an
        # unavailable optional metadata read, let the demuxer skip it;
        # FFmpeg's automatic reconnect would keep retrying the same hole.
        options["stream-lavf-o"] = "reconnect=0"
    return options


class Player:
    """Owns an mpv subprocess + its JSON IPC connection.

    Construction blocks until mpv is up and answering on the IPC socket
    (the library spawns mpv and queries its property/command lists before
    returning). All commands are synchronous; mpv replies over a Unix
    socket are sub-millisecond in practice.
    """

    def __init__(self, *, socket_path: Path | None = None) -> None:
        self.socket_path = socket_path or (runtime_dir() / f"nab-mpv-{os.getpid()}.sock")
        self._disconnect_cb: Callable[[], None] | None = None
        self._disconnected = threading.Event()
        self._mpv: MPV | None = None
        try:
            self._mpv = MPV(
                start_mpv=True,
                ipc_socket=str(self.socket_path),
                quit_callback=self._on_quit,
                force_window=True,
                # Park at the end of every file, not just the playlist's last:
                # a stream that gives out ends a file too, and whether the
                # next entry should follow is for Nab to say.
                keep_open="always",
                cache=True,
                cache_secs=30,
                vo="gpu-next",
                hwdec="auto-safe",
                config_dir=str(_mpv_config_dir()),
                title="Nab",
                **_ytdl_options(),
            )
        except MPVError as exc:
            raise PlayerError(str(exc)) from exc
        log.info("mpv up on ipc socket %s", self.socket_path)

    @property
    def running(self) -> bool:
        if self._mpv is None or self._mpv.mpv_process is None:
            return False
        return self._mpv.mpv_process.process.poll() is None

    def close(self) -> None:
        """Terminate mpv and tear down the IPC threads. Idempotent."""
        mpv = self._mpv
        if mpv is None:
            return
        self._mpv = None
        try:
            mpv.terminate()
        except Exception:
            log.exception("mpv terminate failed")

    # ------------------------------------------------------------------ events

    def on_disconnect(self, cb: Callable[[], None]) -> None:
        """Register a callback fired when the socket dies (user closed mpv,
        crash, our own quit). The library auto-terminates internals when the
        socket drops, so this callback observes that — it does not need to
        clean up the underlying connection itself.
        """
        self._disconnect_cb = cb

    def observe_property(self, name: str, cb: Callable[[Any], None]) -> None:
        if self._mpv is None:
            return
        # Library callbacks receive (name, data); nab only cares about data.
        self._mpv.bind_property_observer(name, lambda _name, data: cb(data))

    def on_event(self, name: str, cb: Callable[[dict], None]) -> None:
        if self._mpv is None:
            return
        self._mpv.bind_event(name, cb)

    # --------------------------------------------------------------- commands

    def command(self, *args: Any) -> Any:
        mpv = self._mpv
        if mpv is None or self._disconnected.is_set():
            raise PlayerError("mpv not running")
        try:
            return mpv.command(*args)
        except (MPVError, OSError, TimeoutError) as exc:
            # OSError: the socket closed under us. TimeoutError: mpv is up
            # but not answering.
            raise PlayerError(str(exc) or type(exc).__name__) from exc

    def loadfile(
        self, url: str, mode: str = "replace", *,
        index: int = -1, start: float | None = None, torrent: bool = False,
    ) -> None:
        """Tell mpv to load `url`: in place of its playlist, or into it.

        `mode` is mpv's own: ``replace`` plays `url` now, ``append`` queues it
        last and ``insert-at`` queues it at `index`. `start` and `torrent` are
        as `file_options` takes them.
        """
        options = file_options(start=start, torrent=torrent)
        if options:
            # mpv requires the index slot to reach the options field, even
            # for the modes that ignore it.
            self.command("loadfile", url, mode, index, options)
        elif index >= 0:
            self.command("loadfile", url, mode, index)
        else:
            self.command("loadfile", url, mode)

    def add_subtitle(self, path: str, *, select: bool = False) -> None:
        flags = "select" if select else "auto"
        self.command("sub-add", path, flags)

    def set_property(self, name: str, value: Any) -> None:
        self.command("set_property", name, value)

    def quit(self) -> None:
        try:
            self.command("quit")
        except Exception:
            log.debug("mpv didn't take the quit command", exc_info=True)

    # ---------------------------------------------------------------- internal

    def _on_quit(self) -> None:
        self._disconnected.set()
        self._fail_pending_commands()
        cb = self._disconnect_cb
        if cb is None:
            return
        try:
            cb()
        except Exception:
            log.exception("disconnect callback raised")

    def _fail_pending_commands(self) -> None:
        """Wake every caller still waiting on a reply mpv will never send.

        The library only releases a command when its reply arrives, so one
        sent just as mpv exits would otherwise sit out the whole timeout.
        Answering it with an error makes it raise straight away instead.
        """
        mpv = self._mpv
        inter = mpv.mpv_inter if mpv is not None else None
        if inter is None:
            return
        for request_id, waiter in list(inter.cid_wait.items()):
            inter.cid_result.setdefault(request_id, {"error": _DISCONNECTED})
            waiter.set()


__all__ = ["Player", "PlayerError", "file_options"]

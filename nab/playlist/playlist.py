"""mpv's playlist, kept in step with what Nab is playing.

The episodes around the one playing go on mpv's own playlist, so its keys and
on-screen buttons step through them and the next one can follow without a
trip back to Nab's window. mpv never opens an entry unasked, though: a script
loaded into it (`hook.lua`) holds each one back and asks Nab what it opens.
That question is how Nab learns mpv has moved to another entry, and answering
it is how an episode gets resolved only once it's wanted — a torrent's file
has no address until the engine streams it.

Everything here but `attach` belongs to the GTK thread.
"""

import json
import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from nab.player import Player, PlayerError, file_options
from nab.resolver import ResolvedSource
from nab.resolver.source import SourceType, classify, local_path, split_torrent_fragment

log = logging.getLogger(__name__)

_HOOK = Path(__file__).with_name("hook.lua")
# The script messages hook.lua and Nab exchange.
_READY = "nab-playlist-ready"
_ASK = "nab-open"
_ANSWER = "nab-opened"
_READY_TIMEOUT = 5.0

_TORRENT_ENTRY = "nab://torrent/"


def input_entry(input: str) -> str:
    """What mpv's playlist calls `input`, known before anything resolves it.

    A file on disk goes by its path. A torrent's file goes by its place in the
    torrent instead: the address it streams from changes every time the engine
    turns to it, and an entry has to outlast that. mpv shows the last part of
    either as the file's name.
    """
    kind = classify(input)
    if kind.is_torrent:
        _, sub_path = split_torrent_fragment(input)
        return _TORRENT_ENTRY + quote(sub_path or "")
    if kind is SourceType.LOCAL_FILE:
        return str(local_path(input))
    return input


def source_entry(source: ResolvedSource) -> str:
    """What mpv's playlist calls `source`, and reports as its ``path``."""
    if source.source_type.is_torrent:
        return input_entry(source.original_input)
    return source.playable_url


@dataclass(eq=False, frozen=True, slots=True)
class OpenRequest:
    """mpv, holding an entry back until it's told what the entry opens."""

    player: Player
    entry: str
    # What to resolve to find out.
    input: str


class Playlist:
    """Arranges the attached mpv's playlist and answers what its entries open."""

    def __init__(self) -> None:
        self._player: Player | None = None
        # The input behind every entry put on the playlist.
        self._inputs: dict[str, str] = {}
        # The playlist as last arranged, and the entry mpv is on.
        self._entries: list[str] = []
        self._current: str | None = None
        # An entry mpv was told to load and hasn't asked about yet.
        self._loading: str | None = None
        # The request mpv is still waiting on.
        self._asked: OpenRequest | None = None

    def attach(self, player: Player, ask: Callable[[str], None]) -> None:
        """Take over `player`'s playlist; `ask` hears of each entry it opens.

        `ask` is called on mpv's IPC thread and should hand the entry to
        `request` on the GTK thread. Any thread; waits for the script to
        load, since a file opened before then would go unasked about.
        """
        ready = threading.Event()

        def on_message(data: dict) -> None:
            match data.get("args"):
                case [message] if message == _READY:
                    ready.set()
                case [message, entry] if message == _ASK:
                    ask(entry)

        player.on_event("client-message", on_message)
        player.command("load-script", str(_HOOK))
        if not ready.wait(_READY_TIMEOUT):
            raise PlayerError("mpv didn't load Nab's playlist script")
        self._player = player
        self._forget()

    def detach(self) -> None:
        self._player = None
        self._forget()

    def _forget(self) -> None:
        self._inputs = {}
        self._entries = []
        self._current = None
        self._loading = None
        self._asked = None

    @property
    def loading(self) -> bool:
        """Whether mpv has yet to turn to the file `load` gave it.

        Until it does, what it reports is still about the file before.
        """
        return self._loading is not None

    def load(self, source: ResolvedSource) -> None:
        """Play `source` now, in place of the whole playlist."""
        player = self._player
        if player is None:
            return
        entry = source_entry(source)
        self._inputs = {entry: source.original_input}
        self._entries = [entry]
        self._current = entry
        self._loading = entry
        # Whatever mpv was waiting to open, this takes its place.
        self._asked = None
        player.loadfile(entry)

    def arrange(self, inputs: Sequence[str], current: int) -> None:
        """Line `inputs` up on the playlist around `inputs[current]`, the one playing.

        Does nothing while mpv is on some other entry, or when the playlist
        already reads that way.
        """
        player = self._player
        entries = [input_entry(input) for input in inputs]
        if player is None or entries[current] != self._current or entries == self._entries:
            return
        self._inputs.update(zip(entries, inputs))
        self._entries = entries
        try:
            # Leaves the entry being played, alone.
            player.command("playlist-clear")
            for entry in entries[current + 1:]:
                player.loadfile(entry, "append")
        except PlayerError as exc:
            log.warning("couldn't queue what follows on mpv's playlist: %s", exc)
            return
        try:
            for index, entry in enumerate(entries[:current]):
                player.loadfile(entry, "insert-at", index=index)
        except PlayerError as exc:
            # mpv before 0.38 can only add to the end; going back is then
            # left to Nab's own buttons.
            log.info("couldn't queue what came before on mpv's playlist: %s", exc)

    def advance(self) -> None:
        """Move on to the entry after the one playing, if there is one."""
        player = self._player
        if player is None or self._current not in self._entries[:-1]:
            return
        try:
            player.command("playlist-next")
        except PlayerError as exc:
            log.warning("couldn't move on to the next playlist entry: %s", exc)

    def request(self, player: Player, entry: str) -> OpenRequest | None:
        """Take in `player` asking what `entry` opens.

        None when the question comes from an mpv that has since gone. A new
        question means mpv has given up on the one before, if that was never
        answered.
        """
        if player is not self._player:
            return None
        if entry == self._loading:
            self._loading = None
        self._asked = OpenRequest(player, entry, self._inputs.get(entry, entry))
        return self._asked

    def wants(self, request: OpenRequest) -> bool:
        """Whether mpv is still waiting on `request`."""
        return request is self._asked and request.player is self._player

    def open(
        self, request: OpenRequest, source: ResolvedSource, *, start: float | None = None
    ) -> None:
        """Answer `request`: its entry opens `source`, from `start` seconds in."""
        if not self.wants(request):
            return
        self._asked = None
        self._current = request.entry
        options = file_options(start=start, torrent=source.source_type.is_torrent)
        try:
            request.player.command(
                "script-message", _ANSWER, request.entry, source.playable_url,
                json.dumps(options),
            )
        except PlayerError as exc:
            log.warning("couldn't tell mpv what to open: %s", exc)

    def refuse(self, request: OpenRequest) -> None:
        """Answer `request` with nothing to open, which leaves mpv idle.

        mpv would otherwise try the entry as it stands, and then every entry
        after it.
        """
        if not self.wants(request):
            return
        self._forget()
        try:
            # Empties the playlist too. The script lets go of the entry once
            # mpv has given up on it.
            request.player.command("stop")
        except PlayerError as exc:
            log.warning("couldn't stop mpv: %s", exc)

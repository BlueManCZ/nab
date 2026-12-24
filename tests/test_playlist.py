"""The episodes around the one playing sit on mpv's playlist, and mpv asks before opening any."""

import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw

from nab.history.model import HistoryEntry
from nab.history.progress import PlaybackProgress
from nab.playback import PlaybackConfig
from nab.player import Player, PlayerError
from nab.playlist import OpenRequest, Playlist, input_entry, source_entry
from nab.playlist import playlist as playlist_module
from nab.resolver.source import (
    ResolvedSource,
    SourceType,
    join_torrent_fragment,
)
from nab.series import SeriesItem, SeriesView
from nab.series.nav import SeriesNavigator
from nab.torrent.model import TorrentFile, TorrentInfo
from nab.window import NabWindow

MAGNET = f"magnet:?xt=urn:btih:{'a' * 40}"
SHOW = "/media/shows/Probe"


def local(episode: int) -> ResolvedSource:
    path = f"{SHOW}/Probe.S01E{episode:02d}.mkv"
    return ResolvedSource(SourceType.LOCAL_FILE, path, Path(path).name, None, path)


def torrent_input(episode: int) -> str:
    return join_torrent_fragment(MAGNET, f"Probe S01/Probe.S01E{episode:02d}.mkv")


def torrent(episode: int, url: str = "http://127.0.0.1:4000/stream.mkv") -> ResolvedSource:
    return ResolvedSource(
        SourceType.MAGNET, url, f"Probe.S01E{episode:02d}.mkv", None, torrent_input(episode)
    )


class FakePlayer:
    """Records what mpv is told; `refuses` names commands that fail."""

    def __init__(self, refuses: tuple[str, ...] = ()):
        self.commands: list[tuple] = []
        self.refuses = refuses
        self.handlers: dict[str, object] = {}

    def on_event(self, name, handler):
        self.handlers[name] = handler

    def command(self, *args):
        if any(word in args for word in self.refuses):
            raise PlayerError("unsupported")
        self.commands.append(args)
        if args == ("load-script", str(playlist_module._HOOK)):
            self.handlers["client-message"]({"args": ["nab-playlist-ready"]})

    def loadfile(self, url, mode="replace", *, index=-1):
        Player.loadfile(self, url, mode, index=index)

    def set_property(self, name, value):
        self.command("set_property", name, value)

    def loads(self) -> list[tuple]:
        """The playlist commands sent since this was last asked."""
        sent, self.commands = self.commands, []
        return [command for command in sent if command[0] != "load-script"]


def attached(player: FakePlayer | None = None) -> tuple[Playlist, FakePlayer, list[str]]:
    player = player or FakePlayer()
    asked: list[str] = []
    playlist = Playlist()
    playlist.attach(player, asked.append)
    return playlist, player, asked


class EntryTests(unittest.TestCase):
    def test_a_file_on_disk_goes_by_its_path(self):
        self.assertEqual(input_entry(f"file://{SHOW}/Probe.S01E01.mkv"), f"{SHOW}/Probe.S01E01.mkv")
        self.assertEqual(source_entry(local(1)), local(1).playable_url)

    def test_a_torrent_file_goes_by_its_place_in_the_torrent(self):
        entry = input_entry(torrent_input(2))
        self.assertEqual(entry, "nab://torrent/Probe%20S01/Probe.S01E02.mkv")
        # Not by the address it streams from, which the next stream changes.
        self.assertEqual(source_entry(torrent(2, "http://127.0.0.1:1/a.mkv")), entry)
        self.assertEqual(source_entry(torrent(2, "http://127.0.0.1:2/a.mkv")), entry)

    def test_a_web_source_goes_by_what_mpv_is_given(self):
        source = ResolvedSource(
            SourceType.WEB_URL, "https://example.com/watch?v=1", "Clip", None,
            "https://example.com/watch?v=1",
        )
        self.assertEqual(source_entry(source), source.playable_url)


class ArrangeTests(unittest.TestCase):
    def test_the_series_is_lined_up_around_the_episode_playing(self):
        playlist, player, _ = attached()
        playlist.load(local(2))
        self.assertEqual(player.loads(), [("loadfile", local(2).playable_url, "replace")])

        playlist.arrange([local(n).original_input for n in (1, 2, 3, 4)], 1)
        self.assertEqual(player.loads(), [
            ("playlist-clear",),
            ("loadfile", local(3).playable_url, "append"),
            ("loadfile", local(4).playable_url, "append"),
            ("loadfile", local(1).playable_url, "insert-at", 0),
        ])

    def test_a_playlist_that_already_reads_right_is_left_alone(self):
        playlist, player, _ = attached()
        playlist.load(local(1))
        inputs = [local(n).original_input for n in (1, 2)]
        playlist.arrange(inputs, 0)
        player.loads()
        playlist.arrange(inputs, 0)
        self.assertEqual(player.loads(), [])

    def test_nothing_is_queued_around_an_episode_mpv_isnt_on(self):
        playlist, player, _ = attached()
        playlist.load(local(1))
        player.loads()
        playlist.arrange([local(n).original_input for n in (1, 2, 3)], 1)
        self.assertEqual(player.loads(), [])

    def test_a_file_on_its_own_empties_what_was_queued(self):
        playlist, player, _ = attached()
        playlist.load(local(1))
        playlist.arrange([local(n).original_input for n in (1, 2)], 0)
        player.loads()
        playlist.arrange([local(1).original_input], 0)
        self.assertEqual(player.loads(), [("playlist-clear",)])

    def test_what_follows_is_still_queued_when_mpv_cant_insert(self):
        playlist, player, _ = attached(FakePlayer(refuses=("insert-at",)))
        playlist.load(local(2))
        player.loads()
        playlist.arrange([local(n).original_input for n in (1, 2, 3)], 1)
        self.assertEqual(player.loads(), [
            ("playlist-clear",), ("loadfile", local(3).playable_url, "append"),
        ])

    def test_moving_on_needs_an_entry_to_move_on_to(self):
        playlist, player, _ = attached()
        playlist.load(local(1))
        player.loads()
        playlist.advance()
        self.assertEqual(player.loads(), [])
        playlist.arrange([local(n).original_input for n in (1, 2)], 0)
        player.loads()
        playlist.advance()
        self.assertEqual(player.loads(), [("playlist-next",)])


class RequestTests(unittest.TestCase):
    def test_mpv_is_heard_once_the_script_is_in(self):
        _, player, asked = attached()
        player.handlers["client-message"]({"args": ["nab-open", "/a.mkv"]})
        player.handlers["client-message"]({"args": ["some-other-script", "x"]})
        self.assertEqual(asked, ["/a.mkv"])

    def test_a_script_that_never_loads_is_an_error(self):
        player = FakePlayer()
        player.command = Mock()
        with patch.object(playlist_module, "_READY_TIMEOUT", 0.01), \
                self.assertRaises(PlayerError):
            Playlist().attach(player, lambda _entry: None)

    def test_a_queued_entry_is_resolved_as_the_input_it_stands_for(self):
        playlist, player, _ = attached()
        playlist.load(torrent(1))
        playlist.arrange([torrent_input(1), torrent_input(2)], 0)
        request = playlist.request(player, input_entry(torrent_input(2)))
        self.assertEqual(request.input, torrent_input(2))

    def test_an_entry_mpv_came_by_itself_stands_for_itself(self):
        playlist, player, _ = attached()
        self.assertEqual(playlist.request(player, "/dropped/on/mpv.mkv").input, "/dropped/on/mpv.mkv")

    def test_a_question_from_an_mpv_that_has_gone_is_dropped(self):
        playlist, _, _ = attached()
        self.assertIsNone(playlist.request(FakePlayer(), "/a.mkv"))

    def test_the_answer_carries_the_address_and_where_to_resume(self):
        playlist, player, _ = attached()
        playlist.load(torrent(1))
        player.loads()
        request = playlist.request(player, source_entry(torrent(1)))
        playlist.open(request, torrent(1), start=62.5)
        self.assertEqual(player.loads(), [(
            "script-message", "nab-opened", source_entry(torrent(1)), torrent(1).playable_url,
            '{"start": "62.5", "stream-lavf-o": "reconnect=0"}',
        )])

    def test_only_the_latest_question_is_still_wanted(self):
        playlist, player, _ = attached()
        first = playlist.request(player, "/a.mkv")
        second = playlist.request(player, "/b.mkv")
        self.assertFalse(playlist.wants(first))
        self.assertTrue(playlist.wants(second))
        player.loads()
        playlist.open(first, local(1))
        self.assertEqual(player.loads(), [])

    def test_a_load_takes_the_place_of_what_mpv_was_waiting_on(self):
        playlist, player, _ = attached()
        request = playlist.request(player, "/a.mkv")
        playlist.load(local(1))
        self.assertFalse(playlist.wants(request))

    def test_nothing_is_wanted_once_mpv_is_gone(self):
        playlist, player, _ = attached()
        request = playlist.request(player, "/a.mkv")
        playlist.detach()
        self.assertFalse(playlist.wants(request))

    def test_mpv_is_loading_until_it_asks_about_the_file_it_was_given(self):
        playlist, player, _ = attached()
        playlist.load(local(2))
        self.assertTrue(playlist.loading)
        playlist.request(player, local(1).playable_url)  # the file before, still
        self.assertTrue(playlist.loading)
        playlist.request(player, local(2).playable_url)
        self.assertFalse(playlist.loading)

    def test_refusing_stops_mpv_and_starts_the_playlist_over(self):
        playlist, player, _ = attached()
        playlist.load(local(1))
        playlist.arrange([local(n).original_input for n in (1, 2)], 0)
        player.loads()
        playlist.refuse(playlist.request(player, local(2).playable_url))
        self.assertEqual(player.loads(), [("stop",)])
        playlist.advance()
        self.assertEqual(player.loads(), [])


class LineupTests(unittest.TestCase):
    def navigator(self, source: ResolvedSource, view: SeriesView | None) -> SeriesNavigator:
        self.changes = 0

        def changed():
            self.changes += 1

        navigator = SeriesNavigator(
            play_input=Mock(), save_position=Mock(), on_change=changed
        )
        navigator._current_source = source
        navigator._settled = False
        navigator._token += 1
        self.assertIsNone(navigator.lineup())
        navigator._apply(view, navigator._token)
        return navigator

    def view(self, current: int, *, ordered: bool = True) -> SeriesView:
        items = tuple(SeriesItem(f"Probe.S01E{n:02d}.mkv", n) for n in (1, 2, 3))
        return SeriesView(items, current, ordered=ordered)

    def test_local_episodes_are_the_files_next_door(self):
        source = ResolvedSource(
            SourceType.LOCAL_FILE, f"{SHOW}/Probe.S01E02.mkv", "Probe.S01E02.mkv", None,
            f"file://{SHOW}/Probe.S01E02.mkv",
        )
        navigator = self.navigator(source, self.view(1))
        self.assertTrue(navigator.settled)
        self.assertEqual(self.changes, 1)
        self.assertEqual(navigator.lineup(), (
            # The one playing as history knows it; the rest by path.
            [local(1).original_input, source.original_input, local(3).original_input], 1,
        ))

    def test_torrent_episodes_name_their_file_in_the_same_torrent(self):
        files = tuple(
            TorrentFile(index, f"Probe S01/Probe.S01E{index + 1:02d}.mkv", 1000)
            for index in (0, 2)  # the second episode has since gone missing
        )
        engine = SimpleNamespace(current_info=lambda: TorrentInfo("a" * 40, files))
        navigator = self.navigator(torrent(1), self.view(0))
        with patch("nab.series.nav._torrent_engine", lambda: engine):
            self.assertEqual(navigator.lineup(), ([torrent_input(1), torrent_input(3)], 0))

    def test_files_that_are_only_listed_together_arent_a_lineup(self):
        self.assertIsNone(self.navigator(torrent(1), self.view(0, ordered=False)).lineup())
        self.assertIsNone(self.navigator(local(1), None).lineup())
        self.assertEqual(self.changes, 1)


def window(**attributes) -> Mock:
    """A stand-in window running the real methods named in `real`."""
    real = (
        "_answer", "_on_open_request", "_open_current", "_resume_position", "_given_up",
        "_on_resolved", "_abandon_resolve", "_on_resolve_failed", "_apply_eof_reached",
        "_on_file_left", "_arrange_playlist", "_streams_torrent", "_begin_playback",
    )
    stand_in = Mock(**attributes)
    for name in real:
        method = getattr(NabWindow, name)
        setattr(stand_in, name, lambda *args, m=method: m(stand_in, *args))
    return stand_in


class FollowingTests(unittest.TestCase):
    def setUp(self):
        self.playlist, self.player, _ = attached()
        self.player.running = True

    def window(self, source: ResolvedSource | None, **attributes) -> Mock:
        return window(**{
            "playlist": self.playlist, "player": self.player, "_current_source": source,
            "_nabbing": False, **attributes,
        })

    def test_the_file_just_loaded_opens_where_history_left_it(self):
        window = self.window(local(1), _current_entry_id=7)
        window.history.get.return_value = HistoryEntry(
            7, None, local(1).original_input, "local_file", 3000.0, 912.5, False, "", "", 1
        )
        self.playlist.load(local(1))
        self.player.loads()
        window._on_open_request(self.player, local(1).playable_url)
        self.assertEqual(self.player.loads(), [(
            "script-message", "nab-opened", local(1).playable_url, local(1).playable_url,
            '{"start": "912.5"}',
        )])
        self.assertEqual(window._progress.start, 912.5)
        window._resolve_async.assert_not_called()

    def test_an_entry_mpv_turned_to_is_resolved_for_it(self):
        window = self.window(local(1))
        self.playlist.load(local(1))
        self.playlist.arrange([local(1).original_input, local(2).original_input], 0)
        window._on_open_request(self.player, local(2).playable_url)
        (text,), options = window._resolve_async.call_args
        self.assertEqual(text, local(2).original_input)
        self.assertTrue(self.playlist.wants(options["opening"]))

    def test_mpv_is_stopped_rather_than_race_a_nab_in_flight(self):
        window = self.window(local(1), _nabbing=True)
        self.playlist.load(local(1))
        self.player.loads()
        window._on_open_request(self.player, local(2).playable_url)
        window._resolve_async.assert_not_called()
        self.assertEqual(self.player.loads(), [("stop",)])

    def test_mpv_is_never_left_waiting_by_an_error(self):
        window = self.window(local(1))
        window._resolve_async.side_effect = RuntimeError("boom")
        with self.assertLogs("nab.window", "ERROR"):
            window._on_open_request(self.player, local(2).playable_url)
        self.assertEqual(self.player.loads(), [("stop",)])

    def test_a_resolved_entry_answers_mpv_instead_of_loading_over_it(self):
        window = self.window(local(1))
        window.history.get.return_value = None  # never played before
        window.series_nav.lineup.return_value = None
        self.playlist.load(local(1))
        request = self.playlist.request(self.player, local(2).playable_url)
        self.player.loads()
        window._loadfile_now = lambda *args: NabWindow._loadfile_now(window, *args)
        window._on_resolved(local(2), request)
        sent = self.player.loads()
        self.assertEqual(sent[0][:3], ("script-message", "nab-opened", local(2).playable_url))
        self.assertIn(("set_property", "pause", False), sent)
        self.assertNotIn("loadfile", [command[0] for command in sent])
        # The input bar is the user's: an episode following on leaves it be.
        window._set_resolving.assert_not_called()
        window.input_entry.set_text.assert_not_called()

    def test_a_result_mpv_stopped_waiting_for_changes_nothing(self):
        window = self.window(local(1))
        request = self.playlist.request(self.player, input_entry(torrent_input(2)))
        self.playlist.load(local(1))  # the user played something else meanwhile
        window._on_resolved(torrent(2), request)
        window.history.upsert_play.assert_not_called()
        # But the engine isn't left streaming an episode nobody will watch.
        window._release_torrent.assert_called_once()

    def test_a_late_result_leaves_the_stream_of_what_is_playing(self):
        window = self.window(torrent(3))
        request = self.playlist.request(self.player, input_entry(torrent_input(2)))
        self.playlist.request(self.player, input_entry(torrent_input(3)))
        window._on_resolved(torrent(2), request)
        window._release_torrent.assert_not_called()

    def test_an_entry_that_cant_be_opened_stops_playback(self):
        window = self.window(local(1))
        request = self.playlist.request(self.player, local(2).playable_url)
        self.player.loads()
        window._on_resolve_failed("No peers", request)
        self.assertEqual(self.player.loads(), [("stop",)])
        window._enter_stopped_state.assert_called_once()
        window._show_failure.assert_called_once()

    def test_a_failure_mpv_stopped_waiting_for_goes_unreported(self):
        window = self.window(local(1))
        request = self.playlist.request(self.player, local(2).playable_url)
        self.playlist.detach()
        window._on_resolve_failed("No peers", request)
        window._show_failure.assert_not_called()
        window._enter_stopped_state.assert_not_called()

    def test_no_new_mpv_is_opened_for_one_that_went_away(self):
        window = self.window(local(1))
        request = self.playlist.request(self.player, local(2).playable_url)
        self.player.running = False
        window._begin_playback(local(2), request)
        window._start_mpv_async.assert_not_called()
        window._loadfile_now.assert_not_called()


def find(widget, kind):
    """The first widget of `kind` at or below `widget`."""
    if isinstance(widget, kind):
        return widget
    child = widget.get_first_child()
    while child is not None:
        if (found := find(child, kind)) is not None:
            return found
        child = child.get_next_sibling()
    return None


class SavedConfig(unittest.TestCase):
    """Keeps config.toml in a directory of the test's own."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = patch(
            "nab.config.config_path", return_value=Path(directory.name) / "config.toml"
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class AutoplaySettingTests(SavedConfig):
    def test_the_next_episode_follows_on_until_told_otherwise(self):
        self.assertTrue(PlaybackConfig.load().effective_autoplay_next)
        PlaybackConfig.update(autoplay_next=False)
        self.assertFalse(PlaybackConfig.load().effective_autoplay_next)

    def test_one_writer_doesnt_undo_another(self):
        # The window saving the volume, with the preferences dialog open.
        PlaybackConfig.update(volume=40.0)
        PlaybackConfig.update(autoplay_next=False)
        PlaybackConfig.update(crop_black_bars=False)
        PlaybackConfig.update(volume=55.0)
        self.assertEqual(PlaybackConfig.load(), PlaybackConfig(55.0, False, False))

    def test_the_switch_in_preferences_saves_only_a_change_from_the_default(self):
        from nab.preferences import NabPreferencesWindow

        Adw.init()
        stand_in = Mock()
        NabPreferencesWindow._build_playback_page(stand_in)
        row = find(stand_in.add.call_args.args[0], Adw.SwitchRow)
        self.assertEqual(row.get_title(), "Play next episode automatically")
        self.assertTrue(row.get_active())

        handler = stand_in._on_autoplay_next_toggled
        handler.side_effect = lambda *args: NabPreferencesWindow._on_autoplay_next_toggled(
            stand_in, *args
        )
        row.set_active(False)
        handler.assert_called_once()
        self.assertIs(PlaybackConfig.load().autoplay_next, False)
        row.set_active(True)
        self.assertIsNone(PlaybackConfig.load().autoplay_next)

    def test_the_black_bar_preference_is_saved_and_announced(self):
        from nab.preferences import NabPreferencesWindow

        self.assertTrue(PlaybackConfig.load().effective_crop_black_bars)
        stand_in = Mock()
        row = Mock()
        row.get_active.return_value = False
        NabPreferencesWindow._on_crop_toggled(stand_in, row, None)
        self.assertFalse(PlaybackConfig.load().effective_crop_black_bars)
        stand_in._crop_changed.assert_called_once()
        row.get_active.return_value = True
        NabPreferencesWindow._on_crop_toggled(stand_in, row, None)
        self.assertIsNone(PlaybackConfig.load().crop_black_bars)


class EndOfFileTests(SavedConfig):
    DURATION = 3000.0

    def window(self, *positions: float, nabbing: bool = False) -> Mock:
        progress = PlaybackProgress()
        for position in positions:
            progress.report(position)
            progress.duration = self.DURATION
        return window(_progress=progress, _nabbing=nabbing)

    def played_to_the_end(self) -> list[float]:
        return [self.DURATION - 3 + step * 0.5 for step in range(6)]

    def test_an_episode_that_played_out_brings_on_the_next(self):
        window = self.window(*self.played_to_the_end())
        window._apply_eof_reached(True)
        window._on_finished.assert_called_once()
        window.playlist.advance.assert_called_once()

    def test_a_stream_that_gave_out_parks_where_it_is(self):
        # mpv says the file is over before it reports the leap to the end...
        window = self.window(900.0, 900.5)
        window._apply_eof_reached(True)
        window.playlist.advance.assert_not_called()
        # ...or after.
        window = self.window(900.0, 900.5, self.DURATION)
        window._apply_eof_reached(True)
        window.playlist.advance.assert_not_called()

    def test_nothing_follows_on_with_the_setting_switched_off(self):
        PlaybackConfig.update(autoplay_next=False)
        window = self.window(*self.played_to_the_end())
        window._apply_eof_reached(True)
        window._on_finished.assert_called_once()
        window.playlist.advance.assert_not_called()

    def test_nothing_follows_on_while_the_user_is_nabbing_something_else(self):
        window = self.window(*self.played_to_the_end(), nabbing=True)
        window._apply_eof_reached(True)
        window.playlist.advance.assert_not_called()

    def test_leaving_the_end_is_not_a_second_ending(self):
        window = self.window(*self.played_to_the_end())
        window._apply_eof_reached(False)
        window._on_finished.assert_not_called()

    def test_a_file_mpv_put_down_has_its_position_saved(self):
        stand_in = window()
        stand_in.playlist.loading = False
        stand_in._on_file_left()
        stand_in._save_position_now.assert_called_once()

    def test_unless_nab_made_it_put_the_file_down_for_another(self):
        stand_in = window()
        stand_in.playlist.loading = True
        stand_in._on_file_left()
        stand_in._save_position_now.assert_not_called()


@unittest.skipUnless(shutil.which("mpv") and shutil.which("ffmpeg"),
                     "mpv and ffmpeg are needed to play a playlist")
class MpvPlaylistTests(unittest.TestCase):
    """The script, against a real mpv with no window or sound."""

    LENGTH = 2.0

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.episodes = [self.encode(f"Probe.S01E{n:02d}.mkv") for n in (1, 2, 3)]

        from python_mpv_jsonipc import MPV

        self.player = Player.__new__(Player)
        self.player._disconnect_cb = None
        self.player._disconnected = threading.Event()
        self.socket = self.directory / "mpv.sock"
        self.player._mpv = MPV(
            start_mpv=True, ipc_socket=str(self.socket),
            quit_callback=self.player._on_quit,
            config=False, vo="null", ao="null", keep_open="always",
        )
        self.addCleanup(self.player.close)

        self.asked: Queue[str] = Queue()
        self.playlist = Playlist()
        self.playlist.attach(self.player, self.asked.put)

    def encode(self, name: str) -> ResolvedSource:
        path = self.directory / name
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            f"testsrc2=size=160x90:rate=10:duration={self.LENGTH}", str(path),
        ], check=True, capture_output=True, timeout=15)
        return ResolvedSource(SourceType.LOCAL_FILE, str(path), name, None, str(path))

    def torrent(self, episode: int) -> ResolvedSource:
        """An episode as a torrent would have it: no address until it's asked for."""
        return ResolvedSource(
            SourceType.MAGNET, self.episodes[episode - 1].playable_url,
            f"Probe.S01E{episode:02d}.mkv", None, torrent_input(episode),
        )

    def next_request(self) -> OpenRequest:
        try:
            entry = self.asked.get(timeout=5)
        except Empty:
            self.fail("mpv never asked what to open")
        return self.playlist.request(self.player, entry)

    def read(self, name: str):
        return self.player.command("get_property", name)

    def wait_for(self, name: str, wanted) -> None:
        deadline = time.monotonic() + 5
        while self.read(name) != wanted:
            if time.monotonic() > deadline:
                self.fail(f"{name} stayed {self.read(name)!r}, not {wanted!r}")
            time.sleep(0.02)

    def test_queued_episodes_open_only_once_mpv_is_told_what_they_are(self):
        self.playlist.load(self.torrent(2))
        request = self.next_request()
        self.assertEqual(request.input, torrent_input(2))
        self.playlist.arrange([torrent_input(n) for n in (1, 2, 3)], 1)
        self.assertEqual(
            [item["filename"] for item in self.read("playlist")],
            [input_entry(torrent_input(n)) for n in (1, 2, 3)],
        )
        # mpv is holding the file back, however long the answer takes.
        time.sleep(0.3)
        self.assertIsNone(self.read("duration"))

        self.playlist.open(request, self.torrent(2), start=1.5)
        self.wait_for("eof-reached", True)
        self.assertEqual(self.read("stream-open-filename"), self.torrent(2).playable_url)
        # What mpv shows for the entry is the episode's own name.
        self.assertEqual(self.read("filename"), "Probe.S01E02.mkv")
        # It parks at the end instead of running on into the next entry.
        time.sleep(0.3)
        self.assertEqual(self.read("playlist-pos"), 1)

        self.playlist.advance()
        request = self.next_request()
        self.assertEqual(request.input, torrent_input(3))
        self.playlist.open(request, self.torrent(3))
        # Parking paused it, and mpv keeps that across files.
        self.player.set_property("pause", False)
        self.wait_for("playlist-pos", 2)
        self.wait_for("eof-reached", True)

    def test_a_file_on_disk_plays_from_its_own_path(self):
        first, second = self.episodes[:2]
        self.playlist.load(first)
        request = self.next_request()
        self.assertEqual(request.entry, first.playable_url)
        self.playlist.open(request, first, start=1.5)
        self.playlist.arrange([first.original_input, second.original_input], 0)
        self.wait_for("eof-reached", True)
        self.assertEqual(self.read("path"), first.playable_url)

    def test_mpv_moves_on_without_waiting_for_an_answer_it_gave_up_on(self):
        self.playlist.load(self.torrent(1))
        self.playlist.arrange([torrent_input(n) for n in (1, 2, 3)], 0)
        first = self.next_request()
        self.player.command("playlist-next")
        second = self.next_request()
        self.assertEqual(second.input, torrent_input(2))
        self.assertFalse(self.playlist.wants(first))

        self.playlist.open(first, self.torrent(1))  # late, and ignored
        self.playlist.open(second, self.torrent(2), start=1.5)
        self.wait_for("eof-reached", True)
        self.assertEqual(self.read("playlist-pos"), 1)

    def test_refusing_leaves_mpv_idle_instead_of_trying_every_entry(self):
        self.playlist.load(self.torrent(1))
        self.playlist.arrange([torrent_input(n) for n in (1, 2, 3)], 0)
        self.playlist.refuse(self.next_request())
        self.wait_for("idle-active", True)
        self.assertEqual(self.read("playlist"), [])
        self.assertTrue(self.asked.empty())

    def test_mpv_can_quit_while_it_waits(self):
        quit = threading.Event()
        self.player.on_disconnect(quit.set)
        self.playlist.load(self.torrent(1))
        self.next_request()
        self.player.quit()
        self.assertTrue(quit.wait(timeout=3))
        # mpv took its socket with it; closing the player expects to find one.
        self.socket.touch()


if __name__ == "__main__":
    unittest.main()

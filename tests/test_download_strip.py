"""The background-download strip says what it's fetching, and why that isn't the dock's."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from nab import artwork  # noqa: E402
from nab.history import HistoryDatabase  # noqa: E402
from nab.library.store import LibraryStore  # noqa: E402
from nab.library.view import LibraryView  # noqa: E402
from nab.nowplaying import background_summary  # noqa: E402
from nab.resolver.source import join_torrent_fragment  # noqa: E402
from nab.torrent.model import TorrentFile, TorrentInfo  # noqa: E402
from nab.window import NabWindow  # noqa: E402

RELEASES = {
    "a": "Probe.S01.1080p.WEB-DL-AAA",
    "b": "Probe (2026) Season 1 S01 (2160p WEB-DL BBB)",
    "c": "Other.Show.S01.1080p-CCC",
}


def _source(digit: str) -> str:
    return f"magnet:?xt=urn:btih:{digit * 40}"


def _file(digit: str, episode: int = 1) -> TorrentFile:
    name = RELEASES[digit]
    show = "Other.Show" if digit == "c" else "Probe"
    return TorrentFile(
        index=episode - 1, size=1000,
        sub_path=f"{name}/{show}.S01E{episode:02d}.{digit}.mkv",
    )


def _input(digit: str, episode: int = 1) -> str:
    return join_torrent_fragment(_source(digit), _file(digit, episode).sub_path)


def _status(digit: str = "a", **changes) -> SimpleNamespace:
    values = dict(
        source=_source(digit), name=RELEASES[digit],
        pending=(_file(digit, 1), _file(digit, 2)),
        download_rate=3 << 20, upload_rate=1 << 10, num_peers=7,
        total_done=1 << 30, total_wanted=4 << 30,
        finished=False, problem="", yielding=False,
    )
    return SimpleNamespace(**values | changes)


class SummaryTests(unittest.TestCase):
    def test_the_figures_alone_when_nothing_else_needs_saying(self):
        self.assertEqual(
            background_summary(_status()),
            "25% of 4.0 GB · ↓ 3.0 MB/s · ↑ 1 KB/s · 7 peers",
        )

    def test_a_download_making_way_for_playback_says_so(self):
        self.assertEqual(
            background_summary(_status(yielding=True, download_rate=60 << 10, num_peers=1)),
            "25% of 4.0 GB · slowed for playback · ↓ 60 KB/s · ↑ 1 KB/s · 1 peer",
        )

    def test_the_release_trails_the_figures(self):
        self.assertTrue(
            background_summary(_status(), release=RELEASES["a"])
            .endswith(f"7 peers · from {RELEASES['a']}")
        )


class ReleaseTests(unittest.TestCase):
    """Which copy is downloading only needs saying when the dock holds another."""

    @classmethod
    def setUpClass(cls):
        Adw.init()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for target, name, value in (
            (artwork, "request", Mock()),
            (artwork, "status", Mock(return_value="")),
            ("nab.torrent.is_available", None, Mock(return_value=False)),
        ):
            patcher = patch(target, value) if name is None else patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.store = LibraryStore(root / "library.db")
        self.library = LibraryView(
            HistoryDatabase(root / "history.db"), self.store,
            header=Gtk.Box(), play=Mock(), add_toast=Mock(),
            cache_dir=lambda: root, download=Mock(),
        )
        self.shelve("a")
        self.window = Mock(library=self.library, _docked=None)

    def shelve(self, *digits: str) -> None:
        for digit in digits:
            self.store.add(_source(digit), TorrentInfo(
                info_hash=digit * 40, name=RELEASES[digit],
                video_files=(_file(digit, 1), _file(digit, 2)),
            ))
        self.library.refresh()

    def release(self, **changes) -> str:
        return NabWindow._background_release(self.window, _status(**changes))

    def test_nothing_in_the_dock(self):
        self.assertEqual(self.release(), "")

    def test_another_copy_of_the_episode_is_playing(self):
        self.shelve("b")
        self.assertTrue(self.library.same_episode(_input("a"), _input("b")))
        self.window._docked = (_input("b"), "Probe.S01E01.b.mkv")
        self.assertEqual(self.release(), RELEASES["a"])

    def test_another_copy_of_a_queued_episode_is_playing(self):
        self.shelve("b")
        self.window._docked = (_input("b", 2), "")
        self.assertEqual(self.release(), RELEASES["a"])

    def test_a_different_episode_of_the_show_is_playing(self):
        self.shelve("b")
        self.window._docked = (_input("b", 2), "")
        self.assertEqual(self.release(pending=(_file("a", 1),)), "")

    def test_something_else_is_playing(self):
        self.shelve("c")
        self.window._docked = (_input("c"), "")
        self.assertEqual(self.release(), "")

    def test_another_release_of_the_title_is_still_being_nabbed(self):
        # Not in the library until it resolves: its name is all there is.
        self.window._docked = (_source("b"), RELEASES["b"])
        self.assertEqual(self.release(), RELEASES["a"])

    def test_an_unrelated_torrent_is_still_being_nabbed(self):
        self.window._docked = (_source("c"), RELEASES["c"])
        self.assertEqual(self.release(), "")
        self.window._docked = (_source("c"), "")
        self.assertEqual(self.release(), "")

    def test_several_torrents_at_once_have_no_one_release(self):
        self.window._docked = (_source("b"), RELEASES["b"])
        self.assertEqual(self.release(pending=(), name="2 torrents"), "")


if __name__ == "__main__":
    unittest.main()

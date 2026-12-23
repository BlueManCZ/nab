"""A season is put together from single episodes, and plays on across their torrents."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk  # noqa: E402

from nab import window as windows  # noqa: E402
from nab.library.catalog import build_catalog  # noqa: E402
from nab.library.store import LibraryStore, StoredTorrent  # noqa: E402
from nab.resolver.source import ResolvedSource, SourceType, join_torrent_fragment  # noqa: E402
from nab.search import SearchResult, assemble_seasons  # noqa: E402
from nab.search.scope import read_scope  # noqa: E402
from nab.series.nav import SeriesNavigator  # noqa: E402
from nab.torrent import engine as engines  # noqa: E402
from nab.torrent.model import DownloadStatus, TorrentFile, TorrentInfo  # noqa: E402
from nab.window import NabWindow  # noqa: E402

# As The Pirate Bay lists them, cut-off and trailing-dots titles included.
LISTED = (
    ("Ozark S01E10 The Toll REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 17),
    ("Ozark S01E05 Ruling Days REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 17),
    ("Ozark S01E02 Blue Cat 2160p NF WEB-DL DDP5 1 DV H 265-Kitsune", 16),
    ("Ozark S01E04 Tonight We Improvise REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsu", 15),
    ("Ozark S01E06 Book of Ruth REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 14),
    ("Ozark S01E07 Nest Box REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 12),
    ("Ozark S01E02 Blue Cat REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 10),
    ("Ozark S01E08 Kaleidoscope REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 9),
    ("Ozark S01E03 My Dripping Sleep REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 9),
    ("Ozark S01E01 Sugarwood 2160p NF WEB-DL DDP5 1 DV H 265-Kitsune", 9),
    ("Ozark S01E09 Coffee Black REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 8),
    ("Ozark S01E01 Sugarwood REPACK 2160p NF WEB-DL DDP5 1 H 265-Kitsune", 7),
    ("Ozark S01E05 Ruling Days 2160p NF WEB-DL DDP5 1 DV H 265-Kitsune ...", 6),
    ("Ozark S01E09 Coffee Black 2160p NF WEB-DL DDP5 1 H 265-XEBEC", 6),
    ("Ozark S01E04 Tonight We Improvise 2160p Netflix WEB-DL DDP 5 1 DV H 265-HHWEB", 5),
    ("Ozark S01E07 Nest Box 2160p NF WEB-DL DDP5 1 HEVC-HHWEB", 5),
)


def listing(title: str, seeders: int = 5, size: int | None = 1 << 30) -> SearchResult:
    return SearchResult(title, f"{abs(hash(title)):040x}"[:40], seeders, 0, "x", size)


def assemble(*titles: str | tuple[str, int]):
    return assemble_seasons(
        listing(*t) if isinstance(t, tuple) else listing(t) for t in titles
    )


class AssemblyTests(unittest.TestCase):
    def test_a_real_listing_makes_one_consistent_season(self):
        (pick,) = assemble(*LISTED)
        self.assertEqual((pick.show, pick.season, pick.quality), ("Ozark", 1, "4K"))
        self.assertEqual([n for n, _ in pick.episodes], list(range(1, 11)))
        self.assertEqual(pick.missing, ())
        for result in pick.results:
            # Never the Dolby Vision copy, though episode 2's is better seeded.
            self.assertIn("REPACK", result.title)
        self.assertEqual((pick.seeders, pick.size), (7, 10 << 30))

    def test_other_releases_fill_in_what_the_main_one_lacks(self):
        (pick,) = assemble(
            "Probe S01E01 1080p WEB-A", "Probe S01E02 1080p WEB-A",
            ("Probe S01E03 1080p WEB-A", 0), ("Probe S01E03 1080p WEB-B", 2),
            ("Probe S01E01 1080p WEB-B", 90), "Probe S01E04 1080p WEB-A",
        )
        self.assertEqual([r.title[-1] for r in pick.results], ["A", "A", "B", "A"])

    def test_qualities_are_never_mixed_and_gaps_are_admitted(self):
        full, partial = assemble(
            *(f"Probe S02E{n:02d} 1080p" for n in (1, 2, 3, 4)),
            *(f"Probe S02E{n:02d} 2160p HDR" for n in (1, 3)),
            "Probe S02E01 720p",
        )
        self.assertEqual((full.quality, full.missing), ("1080p", ()))
        self.assertEqual((partial.quality, partial.missing), ("4K", (2, 4)))

    def test_what_is_not_one_episode_is_left_out(self):
        for title in (
            "Probe S01 1080p", "Probe S01E01-E10 1080p", "Probe S01E01-10 1080p",
            "Probe S01E01E02 1080p", "Probe S01E01 E02 1080p", "Probe 2026 1080p",
        ):
            with self.subTest(title=title):
                self.assertEqual(assemble(title, "Probe S01E03 1080p"), ())
        # These only look like ranges.
        (pick,) = assemble("Probe S01E01 - 24 Hours 1080p", "Probe S01E02 - Exit 1080p")
        self.assertEqual(len(pick.episodes), 2)

    def test_shows_and_seasons_are_kept_apart(self):
        picks = assemble(*(
            f"{show} S0{season}E0{n} 1080p"
            for show in ("Probe", "Probe Origins") for season in (2, 1) for n in (1, 2)
        ))
        self.assertEqual(
            [(p.show, p.season) for p in picks],
            [("Probe", 1), ("Probe", 2), ("Probe Origins", 1), ("Probe Origins", 2)],
        )

    def test_a_year_matters_only_for_a_remake(self):
        (pick,) = assemble("Probe 2017 S01E01 1080p", "Probe S01E02 1080p")
        self.assertEqual(len(pick.episodes), 2)
        picks = assemble(
            "Probe 1978 S01E01 1080p", "Probe 1978 S01E02 1080p", "Probe S01E03 1080p",
            "Probe 2004 S01E01 1080p", "Probe 2004 S01E02 1080p",
        )
        self.assertEqual(len(picks), 2)
        for pick in picks:
            self.assertEqual(len({r.title.split()[1] for r in pick.results}), 1)


class ScopeTests(unittest.TestCase):
    def test_whole_seasons(self):
        for title, label in {
            "Ozark.S02.2160p.NF.WEB-DL.x265.10bit.SDR.DDP5.1-DONUTS": "Season 2",
            "Westworld (2016) Season 4 S04 (1080p BluRay x265)": "Season 4",
            "Probe Season 1 - 10bit 1080p": "Season 1",
            "Probe S01-1080p": "Season 1",
            "Probe S01-S04 1080p": "Seasons 1–4",
            "Probe.S01-04.1080p": "Seasons 1–4",
            "Probe S01 S02 S03 1080p": "Seasons 1–3",
            "Probe Seasons 1 to 4 Complete": "Seasons 1–4",
            "Probe The Complete Series 720p": "Whole series",
        }.items():
            with self.subTest(title=title):
                scope = read_scope(title)
                self.assertEqual((scope.label, scope.whole), (label, True))

    def test_less_than_a_season(self):
        for title, label in {
            "Ozark S02E09 The Badger REPACK 2160p NF WEB-DL": "Episode 9",
            "Probe 1x05 720p": "Episode 5",
            "Probe S01E01-E05 1080p": "Episodes 1–5",
            "Probe S01E01E02 1080p": "Episodes 1–2",
            "[Grp] Probe S2 - 05 [1080p]": "Episode 5",
            "Probe S04 Part 1 1080p": "Season 4, part 1",
        }.items():
            with self.subTest(title=title):
                scope = read_scope(title)
                self.assertEqual((scope.label, scope.whole), (label, False))

    def test_films_do_not_say(self):
        for title in ("Probe 2026 2160p HDR", "Apollo 13 1995 1080p", "Four Seasons 2025 1080p"):
            with self.subTest(title=title):
                self.assertIsNone(read_scope(title))


def magnet(n: int) -> str:
    return f"magnet:?xt=urn:btih:{n:040x}"


def info(n: int) -> TorrentInfo:
    return TorrentInfo(
        f"{n:040x}", (TorrentFile(0, f"Probe.S01E{n:02d}.mkv", 1000),), name=f"Probe.S01E{n:02d}"
    )


def playing(n: int) -> ResolvedSource:
    source = join_torrent_fragment(magnet(n), f"Probe.S01E{n:02d}.mkv")
    return ResolvedSource(SourceType.MAGNET, "http://127.0.0.1/x", None, None, source)


class FollowingAcrossTorrentsTests(unittest.TestCase):
    def setUp(self):
        Gtk.init()
        self.shelved = [1, 2, 4]
        self.changes = Mock()
        self.plays = Mock()
        self.navigator = SeriesNavigator(
            play_input=self.plays, save_position=Mock(), on_change=self.changes,
            run_around=self.run_around,
        )
        engine = SimpleNamespace(current_info=lambda: info(1), current_file_index=lambda: 0)
        patcher = patch("nab.series.nav._torrent_engine", lambda: engine)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_around(self, input: str):
        (title,) = build_catalog(
            [StoredTorrent(f"{n:040x}", magnet(n), f"Probe.S01E{n:02d}", f"2026-01-0{n}",
                           info(n).video_files) for n in self.shelved], {},
        )
        episode = title.episode_for(input)
        return title.run_around(episode) if episode else None

    def test_the_next_torrent_follows_but_never_past_a_gap(self):
        self.navigator.update(playing(1))
        self.assertEqual(
            self.navigator.lineup(), ([playing(n).original_input for n in (1, 2)], 0)
        )
        self.navigator.next_button.emit("clicked")
        self.plays.assert_called_once_with(playing(2).original_input)

    def test_episodes_join_as_they_are_found(self):
        self.navigator.update(playing(1))
        self.changes.reset_mock()
        self.navigator.library_changed()
        self.changes.assert_not_called()  # nothing new
        self.shelved = [1, 2, 3, 4]
        self.navigator.library_changed()
        self.changes.assert_called_once()
        self.assertEqual(
            self.navigator.lineup(), ([playing(n).original_input for n in (1, 2, 3, 4)], 0)
        )

    def test_an_episode_on_its_own_has_no_lineup(self):
        self.shelved = [1, 3]
        self.navigator.update(playing(1))
        self.assertIsNone(self.navigator.lineup())


    def test_only_what_is_in_other_torrents_is_upcoming(self):
        self.shelved = [1, 2, 3, 5]
        self.navigator.update(playing(1))
        self.assertEqual(self.navigator.upcoming_torrents(0), [])
        self.assertEqual(self.navigator.upcoming_torrents(1), [playing(2).original_input])
        self.assertEqual(
            self.navigator.upcoming_torrents(9), [playing(n).original_input for n in (2, 3)]
        )
        pack = TorrentInfo("f" * 40, info(1).video_files + (
            TorrentFile(1, "Probe.S01E02.mkv", 1000),), name="Probe.S01")
        engine = SimpleNamespace(current_info=lambda: pack, current_file_index=lambda: 0)
        with patch("nab.series.nav._torrent_engine", lambda: engine):
            self.navigator.update(playing(1))
            self.assertIsNotNone(self.navigator.lineup())
            self.assertEqual(self.navigator.upcoming_torrents(1), [])


class DownloadAheadTests(unittest.TestCase):
    """The next episode is fetched while one plays, though it's another torrent."""

    def setUp(self):
        self.window = Mock(
            _current_source=playing(1), _downloads_closing=False, _asked_ahead=set()
        )
        self.upcoming = [playing(n).original_input for n in (2, 3)]
        self.window.series_nav.upcoming_torrents = lambda count: self.upcoming[:count]
        self.saved: dict = {}
        self.queue = Mock()
        self.fetch = Mock(side_effect=lambda uri: next(
            info(n) for n in (2, 3) if magnet(n) == uri))
        self.ahead = 1
        config = Mock()
        config.load.side_effect = lambda: SimpleNamespace(effective_download_ahead=self.ahead)
        for target, name, value in (
            (engines, "fetch_info", self.fetch),
            (engines, "queue_download", self.queue),
            (engines, "cached_downloads", lambda _hash: self.saved),
            (windows, "TorrentConfig", config),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_ahead(self) -> list[str]:
        NabWindow._download_ahead(self.window)
        for thread in threading.enumerate():
            if thread.name == "download-ahead":
                thread.join(5)
        while GLib.MainContext.default().pending():
            GLib.MainContext.default().iteration(False)
        return [call.args[0] for call in self.queue.call_args_list]

    def test_the_next_is_queued_once_however_often_the_series_changes(self):
        self.assertEqual(self.run_ahead(), self.upcoming[:1])
        self.window._sync_background_download.assert_called_once()
        self.assertEqual(self.run_ahead(), self.upcoming[:1])

    def test_the_setting_says_how_many(self):
        self.ahead = 0
        self.assertEqual(self.run_ahead(), [])
        self.ahead = 2
        self.assertEqual(self.run_ahead(), self.upcoming)

    def test_what_is_already_downloaded_is_left_alone(self):
        self.saved = {(f"{2:040x}", "Probe.S01E02.mkv"): DownloadStatus(1000, 1000)}
        self.assertEqual(self.run_ahead(), [])
        self.assertEqual(self.fetch.call_count, 1)

    def test_moving_on_while_the_swarm_is_asked_queues_nothing(self):
        def move_on(_uri):
            self.window._current_source = playing(7)
            return info(2)

        self.ahead = 2
        self.fetch.side_effect = move_on
        self.assertEqual(self.run_ahead(), [])
        self.assertEqual(self.fetch.call_count, 1)

    def test_one_that_cannot_be_found_does_not_stop_the_one_after(self):
        self.ahead = 2
        self.fetch.side_effect = [TimeoutError("no peers"), info(3)]
        with self.assertLogs("nab.window", "WARNING"):
            self.assertEqual(self.run_ahead(), self.upcoming[1:])


class GatheringTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = LibraryStore(Path(temporary.name) / "history.db")
        self.addCleanup(self.store._conn.close)
        self.window = Mock(library_store=self.store, _downloads_closing=False)
        for name in (
            "_search_result_source", "_gather_season", "_on_season_gathered", "_shelve",
            "_play_search_result",
        ):
            method = getattr(NabWindow, name)
            setattr(self.window, name, lambda *a, m=method, **k: m(self.window, *a, **k))
        (self.pick,) = assemble(*(f"Probe S01E{n:02d} 1080p" for n in (1, 2, 3)))
        self.numbers = {r.info_hash: n for n, r in self.pick.episodes}
        self.queued: list[int] = []
        self.dead: set[int] = set()
        for name, stand_in in (("fetch_info", self.fetch), ("queue_download", self.queue)):
            patcher = patch.object(engines, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)

    def describe(self, source: str) -> TorrentInfo:
        info_hash, n = next((h, n) for h, n in self.numbers.items() if h in source)
        return TorrentInfo(info_hash, info(n).video_files, name=f"Probe.S01E{n:02d}")

    def fetch(self, source: str) -> TorrentInfo:
        found = self.describe(source)
        if self.numbers[found.info_hash] in self.dead:
            raise TimeoutError("no peers")
        return found

    def queue(self, source: str):
        found = self.describe(source)
        self.queued.append(self.numbers[found.info_hash])
        return source, found

    def settle(self) -> None:
        deadline = time.monotonic() + 5
        context = GLib.MainContext.default()
        while any(t.name == "season-gather" for t in threading.enumerate()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        while context.pending():
            context.iteration(False)

    def shelved(self) -> set[int]:
        return {self.numbers[t.info_hash] for t in self.store.torrents()}

    def test_playing_starts_the_first_and_only_shelves_the_rest(self):
        NabWindow._play_season(self.window, self.pick)
        first = self.pick.results[0]
        self.window.play_input.assert_called_once_with(first.magnet, title=first.title)
        self.settle()
        self.assertEqual(self.shelved(), {2, 3})
        self.assertEqual(self.queued, [])
        self.assertEqual(self.window.series_nav.library_changed.call_count, 2)
        self.window._show_toast.assert_not_called()

    def test_downloading_queues_every_episode_and_names_the_ones_it_cant(self):
        self.dead = {2}
        with self.assertLogs("nab.window", "WARNING"):
            NabWindow._download_season(self.window, self.pick)
            self.settle()
        self.assertEqual(set(self.queued), {1, 3})
        self.assertEqual(self.shelved(), {1, 3})
        self.assertEqual(
            self.window._show_toast.call_args.args[0], "Probe season 1: couldn't get episode 2"
        )
        self.window.play_input.assert_not_called()


class FetchInfoTests(unittest.TestCase):
    """Learning what a torrent holds asks the swarm at most once."""

    def setUp(self):
        for target, value in (("_engines", {}), ("TorrentEngine", Mock())):
            patcher = patch.object(engines, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_what_is_open_or_saved_is_not_asked_for(self):
        live = Mock()
        live.current_info.return_value = info(1)
        engines._engines[f"{1:040x}"] = live
        self.assertEqual(engines.fetch_info(magnet(1)), info(1))
        with patch.object(engines, "read_cached_info", return_value=info(2)):
            self.assertEqual(engines.fetch_info(magnet(2)), info(2))
        engines.TorrentEngine.assert_not_called()

    def test_a_swarm_is_left_again_whether_or_not_it_answered(self):
        asked = engines.TorrentEngine.return_value
        with patch.object(engines, "read_cached_info", return_value=None):
            asked.open_torrent.return_value = info(3)
            self.assertEqual(engines.fetch_info(magnet(3)), info(3))
            asked.shutdown.assert_called_once()
            asked.open_torrent.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                engines.fetch_info(magnet(3))
        self.assertEqual(asked.shutdown.call_count, 2)
        self.assertEqual(engines._engines, {})


if __name__ == "__main__":
    unittest.main()

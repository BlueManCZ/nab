"""The search page lists what the indexers return and hands a choice back."""

import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from nab.library.store import LibraryStore  # noqa: E402
from nab.search import Failure, SearchOutcome, SearchResult, SeasonPick  # noqa: E402
from nab.search.providers import PROVIDERS  # noqa: E402
from nab.search.view import SearchView, describe, format_age, summarise  # noqa: E402
from nab.torrent.model import TorrentFile, TorrentInfo  # noqa: E402
from nab.window import NabWindow  # noqa: E402

NOW = datetime(2026, 12, 12, tzinfo=UTC)
BUSY = SearchResult(
    title="Probe.2026.2160p.HDR.x265-GRP", info_hash="a" * 40, seeders=120,
    leechers=14, origin="1337x", size=4 << 30, added=NOW - timedelta(days=40),
)
DEAD = SearchResult(
    title="Probe <2026> & Friends 720p", info_hash="b" * 40, seeders=0,
    leechers=0, origin="The Pirate Bay",
)


def pump() -> None:
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


class DescriptionTests(unittest.TestCase):
    def test_age_uses_its_largest_whole_unit(self):
        ages = {0: "today", 1: "1 day ago", 6: "6 days ago", 7: "1 week ago",
                29: "4 weeks ago", 30: "1 month ago", 364: "12 months ago",
                365: "1 year ago", 800: "2 years ago"}
        for days, text in ages.items():
            with self.subTest(days=days):
                self.assertEqual(format_age(NOW - timedelta(days=days), NOW), text)

    def test_a_result_says_only_what_its_listing_knew(self):
        self.assertEqual(describe(BUSY, NOW), "4.0 GB · 1337x · 1 month ago")
        self.assertEqual(describe(DEAD, NOW), "The Pirate Bay")

    def test_summary_owns_up_to_what_is_missing(self):
        outcome = SearchOutcome(
            results=(BUSY,), pending=("Knaben",),
            failures=(Failure("The Pirate Bay", "couldn't be reached"),),
        )
        self.assertEqual(
            summarise(outcome),
            "1 release, most seeded first · still asking Knaben… · "
            "The Pirate Bay couldn't be reached",
        )
        self.assertEqual(
            summarise(SearchOutcome(results=(BUSY, DEAD))),
            "2 releases, most seeded first",
        )


class SearchViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Gtk.init()

    def setUp(self):
        self.played: list[SearchResult] = []
        self.downloaded: list[SearchResult] = []
        self.submitted: list[str] = []
        self.seasons_played: list[SeasonPick] = []
        self.seasons_downloaded: list[SeasonPick] = []
        self.asked: list[tuple[str, tuple]] = []
        self.providers = list(PROVIDERS)
        self.settled = threading.Event()
        self.script: list[SearchOutcome] = []
        self.view = SearchView(
            play=self.played.append,
            download=self.downloaded.append,
            play_season=self.seasons_played.append,
            download_season=self.seasons_downloaded.append,
            submit=self.submitted.append,
            providers=lambda: self.providers,
            run=self.run_search,
        )

    def run_search(self, query, providers, on_update):
        self.asked.append((query, providers))
        for outcome in self.script:
            on_update(outcome)
        self.settled.set()

    def search(self, query: str, *outcomes: SearchOutcome) -> None:
        self.script = list(outcomes)
        self.settled.clear()
        self.view.search(query)
        self.assertTrue(self.settled.wait(2))
        pump()

    def rows(self) -> list[Adw.ActionRow]:
        rows, index = [], 0
        while (row := self.view._list.get_row_at_index(index)) is not None:
            rows.append(row)
            index += 1
        return rows

    def shown(self) -> str:
        return self.view._stack.get_visible_child_name()

    def test_results_are_listed_and_a_row_plays_its_release(self):
        self.search("probe 2026", SearchOutcome(results=(BUSY, DEAD)))
        self.assertEqual(self.asked, [("probe 2026", tuple(PROVIDERS))])
        self.assertEqual(self.shown(), "results")
        busy, dead = self.rows()
        # Release names are text, not markup: "<2026> &" must survive as typed.
        self.assertEqual(dead.get_title(), DEAD.title)
        self.assertFalse(dead.get_use_markup())
        self.assertTrue(dead.has_css_class("nab-unseeded"))
        self.assertFalse(busy.has_css_class("nab-unseeded"))
        self.assertEqual(self.view.page.get_title(), "Search — probe 2026")

        busy.emit("activated")
        self.assertEqual(self.played, [BUSY])
        self.assertEqual(self.downloaded, [])

    def test_a_row_can_download_without_playing(self):
        self.search("probe", SearchOutcome(results=(BUSY,)))
        (row,) = self.rows()
        button = next(
            w for w in self.descendants(row)
            if isinstance(w, Gtk.Button) and w.get_icon_name() == "folder-download-symbolic"
        )
        button.emit("clicked")
        self.assertEqual((self.downloaded, self.played), ([BUSY], []))

    def scopes(self, row) -> list[tuple[str, bool]]:
        return [
            (w.get_label(), w.has_css_class("whole")) for w in self.descendants(row)
            if w.has_css_class("nab-result-scope")
        ]

    def test_whole_seasons_are_told_from_episodes(self):
        pack = SearchResult("Probe S02 1080p", "c" * 40, 9, 0, "x")
        episode = SearchResult("Probe S02E03 1080p", "d" * 40, 5, 0, "x")
        self.search("probe", SearchOutcome(results=(pack, episode, BUSY)))
        self.assertEqual(
            [self.scopes(row) for row in self.rows()],
            [[("Season 2", True)], [("Episode 3", False)], [("", False)]],
        )
        # Films alone don't get an empty column.
        self.search("probe 2026", SearchOutcome(results=(BUSY, DEAD)))
        self.assertEqual([self.scopes(row) for row in self.rows()], [[], []])

    def test_a_season_is_offered_over_the_releases_it_is_made_of(self):
        episodes = tuple(
            SearchResult(f"Probe S01E{n:02d} 2160p WEB-DL-GRP", f"{n:040x}", 9 - n, 0, "x", 1 << 30)
            for n in (1, 2, 4)
        )
        self.search("probe s01", SearchOutcome(results=episodes))
        self.assertTrue(self.view._seasons.get_visible())
        row = self.view._season_list.get_row_at_index(0)
        self.assertEqual(row.get_title(), "Probe · Season 1")
        self.assertEqual(row.get_subtitle(), "Episodes 1–2, 4 · 3.0 GB · missing 3")
        self.assertEqual(len(self.rows()), 3)

        row.emit("activated")
        next(w for w in self.descendants(row) if isinstance(w, Gtk.Button)).emit("clicked")
        (pick,) = self.seasons_played
        self.assertEqual(pick.results, episodes)
        self.assertEqual(self.seasons_downloaded, [pick])
        self.assertEqual((self.played, self.downloaded), ([], []))

        self.search("probe", SearchOutcome(results=(BUSY,)))
        self.assertFalse(self.view._seasons.get_visible())

    def descendants(self, widget: Gtk.Widget):
        child = widget.get_first_child()
        while child is not None:
            yield child
            yield from self.descendants(child)
            child = child.get_next_sibling()

    def test_first_answer_shows_while_another_indexer_is_still_out(self):
        self.search(
            "probe",
            SearchOutcome(results=(DEAD,), pending=("Knaben",)),
            SearchOutcome(results=(BUSY, DEAD)),
        )
        self.assertEqual([r.get_title() for r in self.rows()], [BUSY.title, DEAD.title])
        self.assertEqual(self.view._summary.get_label(), "2 releases, most seeded first")

    def test_waiting_on_the_last_indexer_keeps_the_spinner(self):
        self.search("probe", SearchOutcome(pending=("Knaben",)))
        self.assertEqual(self.shown(), "busy")

    def test_nothing_found_and_nothing_reachable_are_told_apart(self):
        self.search("pro<b>e", SearchOutcome())
        self.assertEqual(self.shown(), "message")
        self.assertEqual(self.view._message.get_title(), "Nothing found")
        self.assertIn("pro&lt;b&gt;e", self.view._message.get_description())
        self.assertFalse(self.view._retry.get_visible())

        down = SearchOutcome(failures=(Failure("Knaben", "couldn't be reached"),))
        self.search("probe", down)
        self.assertEqual(self.view._message.get_title(), "Couldn't search")
        self.assertEqual(self.view._message.get_description(), "Knaben couldn&apos;t be reached.")
        self.assertTrue(self.view._retry.get_visible())

        # Trying again asks for the same thing.
        self.script = [SearchOutcome(results=(BUSY,))]
        self.settled.clear()
        self.view._retry.emit("clicked")
        self.assertTrue(self.settled.wait(2))
        pump()
        self.assertEqual(self.asked[-1][0], "probe")
        self.assertEqual(self.shown(), "results")

    def test_a_slow_search_cannot_overwrite_a_newer_one(self):
        self.search("first", SearchOutcome(results=(DEAD,)))
        stale = self.view._generation
        self.search("second", SearchOutcome(results=(BUSY,)))
        self.view._show(stale, SearchOutcome(results=(DEAD,)))
        self.assertEqual([r.get_title() for r in self.rows()], [BUSY.title])

    def test_search_switched_off_says_where_to_turn_it_on(self):
        self.providers = []
        self.view.search("probe")
        self.assertEqual(self.asked, [])
        self.assertEqual(self.view._message.get_title(), "Search is switched off")

    def test_the_pages_own_bar_goes_back_through_the_window(self):
        # So a magnet pasted there plays, exactly as in the main bar.
        self.view._entry.set_text("  magnet:?xt=urn:btih:abc  ")
        self.view._entry.emit("activate")
        self.assertEqual(self.submitted, ["magnet:?xt=urn:btih:abc"])
        self.assertEqual(self.asked, [])


class InputRoutingTests(unittest.TestCase):
    """What the window does with text from an input bar."""

    def setUp(self):
        self.window = Mock()
        self.window._searches = lambda text: NabWindow._searches(self.window, text)
        self.providers = list(PROVIDERS)
        patcher = patch("nab.window._search_providers", lambda: self.providers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def submit(self, text: str) -> None:
        NabWindow._submit_input(self.window, text)

    def test_words_open_the_search_page(self):
        self.submit("big buck bunny")
        self.window.search_view.search.assert_called_once_with("big buck bunny")
        self.window.library.show_page.assert_called_once_with(self.window.search_view.page)
        self.window.input_entry.set_text.assert_called_once_with("")
        self.window._resolve_async.assert_not_called()

    def test_sources_still_play(self):
        for text in (f"magnet:?xt=urn:btih:{'a' * 40}", "https://example.com/v", "/no/such.mkv"):
            with self.subTest(text=text):
                self.window.reset_mock()
                self.submit(text)
                self.window._resolve_async.assert_called_once_with(text)
                self.window.search_view.search.assert_not_called()

    def test_with_search_off_words_lead_to_the_setting(self):
        self.providers = []
        self.window._can_enable_search.return_value = True
        self.submit("big buck bunny")
        self.window._offer_search.assert_called_once_with("big buck bunny")
        self.window._resolve_async.assert_not_called()
        self.submit("/no/such.mkv")
        self.window._resolve_async.assert_called_once_with("/no/such.mkv")

        with patch("nab.window.Adw.AlertDialog") as dialog:
            NabWindow._offer_search(self.window, "big buck bunny")
        _signal, respond = dialog.return_value.connect.call_args.args
        show = self.window.get_application.return_value.show_preferences
        respond(None, "close")
        show.assert_not_called()
        respond(None, "preferences")
        show.assert_called_once_with("search")

    def test_without_libtorrent_words_are_treated_as_a_source(self):
        self.providers = []
        self.window._can_enable_search.return_value = False
        self.submit("big buck bunny")
        self.window._resolve_async.assert_called_once_with("big buck bunny")
        self.window.search_view.search.assert_not_called()


class ResultSourceTests(unittest.TestCase):
    """Nabbing a result the library already has picks up where it left off."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = LibraryStore(Path(temporary.name) / "history.db")
        self.addCleanup(self.store._conn.close)
        self.window = Mock(library_store=self.store)
        self.window._search_result_source = (
            lambda result: NabWindow._search_result_source(self.window, result)
        )

    def remember(self, source: str) -> None:
        info = TorrentInfo(
            info_hash=BUSY.info_hash, name="Probe",
            video_files=(TorrentFile(index=0, sub_path="Probe.mkv", size=1),),
        )
        self.store.add(source, info)

    def test_a_new_torrent_opens_by_the_results_own_magnet(self):
        self.assertEqual(NabWindow._search_result_source(self.window, BUSY), BUSY.magnet)

    def test_a_known_torrent_keeps_the_magnet_it_was_nabbed_by(self):
        earlier = f"magnet:?xt=urn:btih:{BUSY.info_hash}&tr=udp%3A%2F%2Fold.example"
        self.remember(earlier)
        self.store.set_hidden([BUSY.info_hash], True)  # removed from the shelf: still known
        self.assertEqual(NabWindow._search_result_source(self.window, BUSY), earlier)

        NabWindow._play_search_result(self.window, BUSY)
        self.window.play_input.assert_called_once_with(earlier, title=BUSY.title)
        NabWindow._download_search_result(self.window, BUSY)
        self.window._request_download.assert_called_once_with(earlier)

    def test_a_torrent_file_that_may_have_moved_is_not_relied_on(self):
        self.remember("/downloads/probe.torrent")
        self.assertEqual(NabWindow._search_result_source(self.window, BUSY), BUSY.magnet)


if __name__ == "__main__":
    unittest.main()

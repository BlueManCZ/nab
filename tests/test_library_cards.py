"""A shelf card says what a title is and where it stands in two short lines."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from nab import artwork
from nab.history import HistoryDatabase
from nab.history.model import HistoryEntry
from nab.library.catalog import Episode, Kind, Season, Title
from nab.library.store import LibraryStore
from nab.library.view import LibraryView, _card_caption, _DownloadBadge
from nab.torrent.model import DownloadStatus, TorrentFile, TorrentInfo

ABOUT = {
    "id": 1, "overview": "A cat on his last life.", "genres": ["Animation", "Adventure"],
    "runtime": 103, "rating": 8.2, "makers": ["Joel Crawford"], "cast": ["Antonio Banderas"],
}


def _texts(widget: Gtk.Widget) -> list[str]:
    """Every label's text under `widget`, in order."""
    found = [widget.get_text()] if isinstance(widget, Gtk.Label) else []
    child = widget.get_first_child()
    while child is not None:
        found += _texts(child)
        child = child.get_next_sibling()
    return found


def _buttons(widget: Gtk.Widget, css: str) -> list[Gtk.Button]:
    found = [widget] if isinstance(widget, Gtk.Button) and widget.has_css_class(css) else []
    child = widget.get_first_child()
    while child is not None:
        found += _buttons(child, css)
        child = child.get_next_sibling()
    return found


def _episode(file_name: str, *, season=None, number=1, **state) -> Episode:
    return Episode(
        input=file_name, file_name=file_name, season=season, number=number,
        name=None, size=1000, progress=None, **state,
    )


def _movie(file_name: str, year: int | None = 2022, **state) -> Title:
    return Title(
        key="movie", name="Movie", year=year, kind=Kind.MOVIE,
        seasons=[Season(None, [_episode(file_name, **state)])],
    )


class CardCaptionTests(unittest.TestCase):
    def test_movie_caption_is_year_and_quality(self):
        self.assertEqual(_card_caption(_movie("Movie.2022.2160p.HDR.mkv")), "2022 · 4K HDR")
        self.assertEqual(_card_caption(_movie("Movie.mkv")), "2022")
        self.assertEqual(_card_caption(_movie("Movie.1080p.mkv", year=None)), "1080p")
        self.assertEqual(_card_caption(_movie("Movie.mkv", year=None)), "Movie")

    def test_show_caption_follows_watching_state(self):
        episodes = [_episode(f"Show.S01E0{n}.mkv", season=1, number=n) for n in (1, 2)]
        show = Title(key="show", name="Show", year=None, kind=Kind.SHOW,
                     seasons=[Season(1, episodes)])
        self.assertEqual(_card_caption(show), "Season 1")

        episodes[0].watched = True
        episodes[0].progress = HistoryEntry(
            id=1, title=None, input=episodes[0].input, source_type="magnet",
            duration=None, last_position=0, completed=True,
            nabbed_at="2026-01-01", last_played_at="2026-01-01", play_count=1,
        )
        show = Title(key="show", name="Show", year=None, kind=Kind.SHOW,
                     seasons=[Season(1, episodes)])
        self.assertEqual(_card_caption(show), "Up next · S01E02")


class DownloadBadgeTests(unittest.TestCase):
    def state(self, status: DownloadStatus, pending: bool = False):
        badge = _DownloadBadge()
        badge.update(status, pending)
        text = badge.get_last_child()
        return badge.get_visible(), text.get_text() if text.get_visible() else "", badge

    def test_untouched_file_shows_nothing(self):
        visible, _text, _badge = self.state(DownloadStatus(size=1000))
        self.assertFalse(visible)

    def test_partial_file_shows_how_much(self):
        for status in (DownloadStatus(420, 1000, wanted=True), DownloadStatus(420, 1000)):
            visible, text, _badge = self.state(status)
            self.assertTrue(visible)
            self.assertEqual(text, "42%")
        self.assertEqual(self.state(DownloadStatus(0, 1000, wanted=True))[1], "0%")

    def test_complete_file_is_a_mark_alone(self):
        visible, text, badge = self.state(DownloadStatus(1000, 1000))
        self.assertTrue(visible)
        self.assertEqual(text, "")
        self.assertEqual(badge.get_tooltip_text(), "Downloaded")
        self.assertIsInstance(badge.get_first_child(), Gtk.Image)

    def test_failure_and_preparation_are_spelled_out(self):
        visible, text, badge = self.state(DownloadStatus(0, 1000, wanted=True, error="disk full"))
        self.assertTrue(visible)
        self.assertEqual(text, "Failed")
        self.assertTrue(badge.has_css_class("failed"))
        self.assertIn("disk full", badge.get_tooltip_text())

        visible, text, badge = self.state(DownloadStatus(size=1000), pending=True)
        self.assertTrue(visible)
        self.assertEqual(text, "Preparing…")
        self.assertFalse(badge.has_css_class("failed"))


class TitlePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Adw.init()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.details = Mock(return_value=None)
        self.request_details = Mock()
        for target, name, value in (
            (artwork, "request", Mock()),
            (artwork, "status", Mock(return_value="")),
            (artwork, "details", self.details),
            (artwork, "request_details", self.request_details),
            ("nab.torrent.is_available", None, Mock(return_value=False)),
        ):
            patcher = patch(target, value) if name is None else patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        store = LibraryStore(root / "library.db")
        for digit, name, files in (
            ("a", "Puss.in.Boots.2022.2160p", ["Puss.in.Boots.2022.2160p.mkv"]),
            ("b", "Probe.S01", ["Probe.S01E01.mkv", "Probe.S01E02.mkv"]),
        ):
            store.add(f"magnet:?xt=urn:btih:{digit * 40}", TorrentInfo(
                info_hash=digit * 40, name=name,
                video_files=tuple(
                    TorrentFile(index=i, sub_path=f"{name}/{f}", size=1000)
                    for i, f in enumerate(files)
                ),
            ))
        self.play = Mock()
        self.view = LibraryView(
            HistoryDatabase(root / "history.db"), store,
            header=Gtk.Box(), play=self.play, add_toast=Mock(),
            cache_dir=lambda: root, download=Mock(),
        )
        self.view.refresh()
        self.movie = next(t for t in self.view._catalog if t.kind is Kind.MOVIE)
        self.show = next(t for t in self.view._catalog if t.kind is Kind.SHOW)

    def page_texts(self) -> list[str]:
        return _texts(self.view._title_page[1])

    def test_a_movie_has_a_page_of_its_own_without_an_episode_list(self):
        self.assertTrue(self.view.show_title_for(self.movie.episodes[0].input))
        self.assertEqual(self.view._title_page[2], self.movie.key)
        texts = self.page_texts()
        self.assertIn("Puss in Boots", texts)
        self.assertNotIn("Episodes", texts)
        self.play.assert_not_called()

    def test_saved_details_fill_the_page(self):
        self.details.return_value = ABOUT
        self.view._open_title(self.movie)
        texts = self.page_texts()
        self.assertIn("A cat on his last life.", texts)
        self.assertIn("Animation · Adventure", texts)
        self.assertIn("★ 8.2", texts)
        self.assertIn("Directed by Joel Crawford\nWith Antonio Banderas", texts)
        self.assertTrue(any(text.startswith("2022 · 1 h 43 min") for text in texts))
        self.request_details.assert_not_called()

    def test_missing_details_are_fetched_and_land_on_the_open_page(self):
        self.view._open_title(self.show)
        self.assertNotIn(ABOUT["overview"], self.page_texts())
        callback = self.request_details.call_args.args[-1]

        self.details.return_value = ABOUT
        callback(ABOUT)   # on a worker in real life; hands off to the main loop
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)
        texts = self.page_texts()
        self.assertIn(ABOUT["overview"], texts)
        self.assertIn("Created by Joel Crawford\nWith Antonio Banderas", texts)
        self.assertTrue(any("103 min episodes" in text for text in texts))
        # Details in hand, the rebuilt page asks for nothing more.
        self.assertEqual(self.request_details.call_count, 1)

    def test_a_card_plays_from_its_poster_without_opening_the_page(self):
        shelf = self.view._root_scrolled
        plays = _buttons(shelf, "nab-poster-play")
        self.assertEqual(len(plays), 2)
        for button in plays:
            button.emit("clicked")
        self.assertEqual(
            {call.args[0] for call in self.play.call_args_list},
            {self.movie.episodes[0].input, self.show.episodes[0].input},
        )
        self.assertIsNone(self.view._title_page)


class WelcomeTests(unittest.TestCase):
    """An empty library says how to begin."""

    def test_posters_are_offered_until_they_are_set_up(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            view = LibraryView(
                HistoryDatabase(root / "history.db"), LibraryStore(root / "library.db"),
                header=Gtk.Box(), play=Mock(), add_toast=Mock(),
                cache_dir=lambda: root, download=Mock(),
            )
            for settings, offered in (({}, True), ({"token": "secret"}, False)):
                with self.subTest(offered=offered), \
                        patch.object(artwork, "settings", return_value=settings):
                    view.refresh()
                    self.assertEqual(view._root_stack.get_visible_child_name(), "empty")
                    self.assertEqual(view._set_up_posters.get_visible(), offered)


if __name__ == "__main__":
    unittest.main()

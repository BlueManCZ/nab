"""Removing a title must not strand its downloaded files out of reach."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from nab import artwork  # noqa: E402
from nab.history import HistoryDatabase  # noqa: E402
from nab.library.store import LibraryStore  # noqa: E402
from nab.library.view import LibraryView  # noqa: E402
from nab.torrent.model import DownloadStatus, TorrentFile, TorrentInfo  # noqa: E402

HASH = "a" * 40
SOURCE = f"magnet:?xt=urn:btih:{HASH}"
EPISODE = "Probe.S01/Probe.S01E01.mkv"


class FakeDialog:
    """Stands in for Adw.AlertDialog, which needs a window to present on."""

    def __init__(self, heading="", body=""):
        self.heading, self.body = heading, body
        self.responses: dict[str, str] = {}
        self.enabled: dict[str, bool] = {}
        self._handler = None

    def add_response(self, response, label):
        self.responses[response] = label

    def set_response_enabled(self, response, enabled):
        self.enabled[response] = enabled

    def set_response_appearance(self, *_args):
        pass

    def set_default_response(self, _response):
        pass

    def set_close_response(self, _response):
        pass

    def connect(self, _signal, handler):
        self._handler = handler

    def present(self, _parent):
        pass

    def respond(self, response):
        self._handler(self, response)


class RemoveTitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Adw.init()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.cache = root / "cache"
        self.cache.mkdir()
        self.dialogs: list[FakeDialog] = []

        def dialog(**kwargs):
            self.dialogs.append(FakeDialog(**kwargs))
            return self.dialogs[-1]

        for target, name, value in (
            (artwork, "request", Mock()),
            (artwork, "status", Mock(return_value="")),
            # Download state is set by hand, never read from a real cache.
            ("nab.torrent.is_available", None, Mock(return_value=False)),
            (Adw, "AlertDialog", dialog),
        ):
            patcher = patch(target, value) if name is None else patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.store = LibraryStore(root / "library.db")
        self.store.add(SOURCE, TorrentInfo(
            info_hash=HASH, name="Probe.S01",
            video_files=(TorrentFile(index=0, sub_path=EPISODE, size=1000),),
        ))
        self.toasts: list[Adw.Toast] = []
        self.view = LibraryView(
            HistoryDatabase(root / "history.db"), self.store,
            header=Gtk.Box(), play=Mock(), add_toast=self.toasts.append,
            cache_dir=lambda: self.cache, download=Mock(),
        )
        self.view.refresh()
        self.title = self.view._catalog[0]
        self.view._stop_downloads = Mock()
        self.view._delete_files = Mock()

    def shelved(self) -> bool:
        return bool(self.store.torrents())

    def download(self) -> Path:
        path = self.cache / EPISODE
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 10)
        return path

    def test_title_without_downloads_is_removed_at_once_and_can_be_restored(self):
        self.view._remove_title(self.title.key)
        self.assertEqual(self.dialogs, [])
        self.assertFalse(self.shelved())
        self.view._stop_downloads.assert_not_called()
        self.toasts[-1].emit("button-clicked")
        self.assertTrue(self.shelved())

    def test_files_on_disk_or_a_running_download_ask_first(self):
        cases = {
            "partial file": self.download,
            "queued download": lambda: self.view._downloads.update(
                {(HASH, EPISODE): DownloadStatus(size=1000, wanted=True)}
            ),
        }
        for name, arrange in cases.items():
            with self.subTest(name):
                self.dialogs.clear()
                self.view._downloads.clear()
                arrange()
                self.view._remove_title(self.title.key)
                self.assertEqual(
                    list(self.dialogs[-1].responses), ["cancel", "remove", "delete"]
                )
                self.assertEqual(self.dialogs[-1].enabled, {"delete": True})
                self.assertTrue(self.shelved())

    def test_cancel_changes_nothing(self):
        path = self.download()
        self.view._remove_title(self.title.key)
        self.dialogs[-1].respond("cancel")
        self.assertTrue(self.shelved())
        self.assertTrue(path.exists())
        self.view._stop_downloads.assert_not_called()
        self.view._delete_files.assert_not_called()

    def test_remove_keeps_the_files_and_stops_the_downloads(self):
        path = self.download()
        self.view._remove_title(self.title.key)
        self.dialogs[-1].respond("remove")
        self.assertFalse(self.shelved())
        self.assertTrue(path.exists())
        self.view._stop_downloads.assert_called_once_with([HASH])
        self.view._delete_files.assert_not_called()
        self.assertEqual(self.toasts[-1].get_button_label(), "Undo")

    def test_remove_and_delete_hides_the_title_only_once_its_files_are_gone(self):
        self.download()
        self.view._remove_title(self.title.key)
        self.dialogs[-1].respond("delete")
        self.view._delete_files.assert_called_once_with(self.title, remove=True)
        self.assertTrue(self.shelved())

        self.view._on_files_deleted(self.title, True, "disk is read-only")
        self.assertTrue(self.shelved())
        self.assertIn("still in the library", self.dialogs[-1].body)

        self.view._on_files_deleted(self.title, True, None)
        self.assertFalse(self.shelved())
        # The files are gone, so there's nothing left to undo.
        self.assertIsNone(self.toasts[-1].get_button_label())

    def test_deleting_files_alone_keeps_the_title(self):
        self.view._on_files_deleted(self.title, False, None)
        self.assertTrue(self.shelved())

    def test_messages_show_a_title_with_an_ampersand_as_is(self):
        self.title.name = "Fast & Furious"
        self.view._on_files_deleted(self.title, False, None)
        self.view._on_files_deleted(self.title, True, None)
        self.view._hide_title(self.title)
        self.assertEqual(len(self.toasts), 3)
        for toast in self.toasts:
            self.assertIn("Fast & Furious", toast.get_title())
            self.assertFalse(toast.get_use_markup())

    def test_a_title_that_is_playing_can_be_removed_but_not_deleted(self):
        self.download()
        self.view.set_current(self.title.episodes[0].input)
        self.view._remove_title(self.title.key)
        self.assertEqual(self.dialogs[-1].enabled, {"delete": False})
        self.assertIn("Stop playback", self.dialogs[-1].body)


if __name__ == "__main__":
    unittest.main()

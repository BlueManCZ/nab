"""A file that's gone is reported in plain words, with a way out of the history."""

import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from nab.history.database import HistoryDatabase  # noqa: E402
from nab.window import NabWindow  # noqa: E402

MOVIE = "/media/films/Probe.2026.2160p-GRP/Probe.2026.2160p-GRP.mkv"
MAGNET = f"magnet:?xt=urn:btih:{'a' * 40}#file=Probe.S01E01.mkv"


def missing(path: str | None) -> FileNotFoundError:
    if path is None:
        return FileNotFoundError("mpv isn't installed")
    return FileNotFoundError(errno.ENOENT, "No such file", path)


class FakeDialog:
    """Stands in for Adw.AlertDialog, which needs a window to present on."""

    def __init__(self, heading="", body=""):
        self.heading, self.body = heading, body
        self.responses: dict[str, str] = {}
        self.extra_child = None
        self._handler = None

    def add_response(self, response, label):
        self.responses[response] = label

    def set_extra_child(self, child):
        self.extra_child = child

    def set_default_response(self, _response):
        pass

    def set_close_response(self, _response):
        pass

    def connect(self, _signal, handler):
        self._handler = handler

    def present(self, _parent):
        pass

    def respond(self, response):
        if self._handler is not None:
            self._handler(self, response)


class HistoryRemovalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = HistoryDatabase(Path(temporary.name) / "history.db")
        self.addCleanup(self.db._conn.close)

    def play(self, input=MOVIE) -> int:
        entry_id = self.db.upsert_play(
            input=input, source_type="local_file", title=Path(input).name, duration=3600
        )
        self.db.update_position(entry_id, 1200, 3600)
        self.db.update_media_info(entry_id, {"resolution": "3840 × 2160"})
        return entry_id

    def test_removed_entry_comes_back_exactly_as_it_was(self):
        self.play("/media/films/Other.mkv")
        entry = self.db.find(MOVIE) or self.db.get(self.play())
        self.db.remove(entry)
        self.assertIsNone(self.db.find(MOVIE))
        self.assertEqual(len(self.db.list_recent()), 1)
        orphans = self.db._conn.execute(
            "SELECT COUNT(*) FROM history_media WHERE entry_id = ?", (entry.id,)
        ).fetchone()[0]
        self.assertEqual(orphans, 0)

        self.db.restore(entry)
        self.assertEqual(self.db.find(MOVIE), entry)

    def test_restore_keeps_a_play_made_since_the_removal(self):
        entry = self.db.get(self.play())
        self.db.remove(entry)
        replayed = self.db.get(self.db.upsert_play(
            input=MOVIE, source_type="local_file", title="Probe", duration=None
        ))
        self.db.restore(entry)
        self.assertEqual(self.db.find(MOVIE), replayed)


class MissingFileDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Adw.init()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = HistoryDatabase(Path(temporary.name) / "history.db")
        self.addCleanup(self.db._conn.close)

        self.dialogs: list[FakeDialog] = []

        def dialog(**kwargs):
            self.dialogs.append(FakeDialog(**kwargs))
            return self.dialogs[-1]

        patcher = patch.object(Adw, "AlertDialog", dialog)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.window = Mock(history=self.db)
        for name in (
            "_on_file_missing", "_on_resolve_failed", "_show_failure", "_given_up",
            "_forget_entry", "_restore_entry", "_refresh_history",
        ):
            method = getattr(NabWindow, name)
            setattr(self.window, name, lambda *args, m=method: m(self.window, *args))

    def play(self, input: str, source_type: str = "local_file") -> None:
        self.db.upsert_play(input=input, source_type=source_type, title=None, duration=None)

    def report(self, text: str, path: str | None) -> FakeDialog:
        self.window._on_file_missing(text, missing(path))
        self.window._abandon_resolve.assert_called_once()
        return self.dialogs[-1]

    def toast(self) -> Adw.Toast:
        return self.window._toast_overlay.add_toast.call_args.args[0]

    def test_explains_in_words_and_shows_the_path_without_the_errno(self):
        dialog = self.report(MOVIE, MOVIE)
        self.assertEqual(dialog.heading, "File not found")
        self.assertNotIn("Errno", dialog.body)
        self.assertEqual(dialog.extra_child.get_label(), MOVIE)
        # Never played, so there's no record to offer to remove.
        self.assertEqual(list(dialog.responses), ["close"])

    def test_a_played_file_can_be_removed_from_history_and_put_back(self):
        self.play(MOVIE)
        dialog = self.report(MOVIE, MOVIE)
        self.assertEqual(dialog.responses["remove"], "Remove from History")

        dialog.respond("remove")
        self.assertIsNone(self.db.find(MOVIE))
        self.window.history_sidebar.refresh.assert_called_once()
        self.window.library.refresh.assert_called_once()

        self.toast().emit("button-clicked")
        self.assertIsNotNone(self.db.find(MOVIE))
        self.assertEqual(self.window.history_sidebar.refresh.call_count, 2)

    def test_closing_the_dialog_leaves_history_alone(self):
        self.play(MOVIE)
        self.report(MOVIE, MOVIE).respond("close")
        self.assertIsNotNone(self.db.find(MOVIE))
        self.window._toast_overlay.add_toast.assert_not_called()

    def test_a_torrent_episode_keeps_its_watched_state(self):
        self.play(MAGNET, "magnet")
        dialog = self.report(MAGNET, "/downloads/probe.torrent")
        self.assertNotIn("remove", dialog.responses)

    def test_an_error_without_a_path_falls_back_to_the_plain_report(self):
        dialog = self.report(MOVIE, None)
        self.assertEqual(dialog.heading, "Couldn't start playback")
        self.assertEqual(dialog.body, "mpv isn't installed")


if __name__ == "__main__":
    unittest.main()

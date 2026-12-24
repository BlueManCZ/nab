"""Saving settings must neither lose what was there nor expose it."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nab.config import load_config, save_config
from nab.history import database

BROKEN = '[artwork]\ntoken = "keep me"\n[playback\n'


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "config.toml"
        patcher = patch("nab.config.config_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def backups(self) -> list[Path]:
        return list(self.directory.glob("config.toml.broken-*"))

    def test_a_broken_file_is_kept_when_settings_are_saved(self):
        self.path.write_text(BROKEN)
        with self.assertLogs("nab.config"):
            data = load_config()
            save_config({**data, "playback": {"volume": 50.0}})
        self.assertEqual(load_config(), {"playback": {"volume": 50.0}})
        (backup,) = self.backups()
        self.assertEqual(backup.read_text(), BROKEN)
        self.assertEqual(mode(backup), 0o600)

    def test_a_file_that_is_not_utf8_is_kept_too(self):
        self.path.write_bytes(b'token = "\xff"\n')
        with self.assertLogs("nab.config"):
            self.assertEqual(load_config(), {})
            save_config({})
        self.assertEqual(len(self.backups()), 1)

    def test_a_valid_file_leaves_nothing_behind(self):
        save_config({"a": 1})
        save_config({"a": 2})
        self.assertEqual(load_config(), {"a": 2})
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_a_failed_save_leaves_the_old_file(self):
        save_config({"a": 1})
        with self.assertRaises(TypeError):
            save_config({"a": object()})
        self.assertEqual(load_config(), {"a": 1})
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_only_the_owner_can_read_it(self):
        save_config({"a": 1})
        self.assertEqual(mode(self.path), 0o600)
        self.path.chmod(0o644)
        load_config()
        self.assertEqual(mode(self.path), 0o600)

    def test_a_symlinked_file_stays_a_symlink(self):
        target = self.directory / "dotfiles.toml"
        target.write_text("a = 1\n")
        self.path.symlink_to(target)
        save_config({"a": 2})
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_text(), "a = 2\n")


class HistoryFileTests(unittest.TestCase):
    def test_only_the_owner_can_read_it(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            database, "data_home", return_value=Path(directory)
        ):
            path = database.default_db_path()
            self.assertEqual(mode(path), 0o600)
            path.chmod(0o644)
            database.default_db_path()
            self.assertEqual(mode(path), 0o600)


if __name__ == "__main__":
    unittest.main()

"""The launcher entry must start the Nab that wrote it, wherever that lives."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi.repository import GLib

from nab import install

ROOT = Path(__file__).resolve().parents[1]


def quietly(command) -> tuple[int, str]:
    with contextlib.redirect_stdout(io.StringIO()) as output:
        return command(), output.getvalue()


class LauncherTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.applications = Path(directory.name) / "applications"
        for patcher in (
            patch.object(install, "data_home", return_value=Path(directory.name) / "nab"),
            patch.object(install, "_refresh_launcher"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def installed(self, python: str) -> GLib.KeyFile:
        with patch.object(install.sys, "executable", python):
            self.assertEqual(quietly(install.install)[0], 0)
        (entry,) = self.applications.iterdir()
        keys = GLib.KeyFile()
        keys.load_from_file(str(entry), GLib.KeyFileFlags.NONE)
        return keys

    def test_awkward_paths_survive_the_way_a_launcher_reads_them(self):
        for directory in ("/opt/nab/bin", "/home/me/My Apps/bin", '/a"b$c`d\\e/bin', "/50%/bin"):
            with self.subTest(directory):
                keys = self.installed(f"{directory}/python")
                command = keys.get_string("Desktop Entry", "Exec")
                _ok, argv = GLib.shell_parse_argv(command)
                self.assertEqual(argv, [f"{directory}/nab".replace("%", "%%"), "%U"])
                self.assertEqual(
                    keys.get_string("Desktop Entry", "TryExec"), f"{directory}/nab"
                )

    def test_uninstalling_removes_the_entry_and_may_be_repeated(self):
        self.installed("/opt/nab/bin/python")
        for _ in range(2):
            self.assertEqual(quietly(install.uninstall)[0], 0)
            self.assertEqual(list(self.applications.iterdir()), [])


class CheckTests(unittest.TestCase):
    def check(self, found: set[str], gtk: str | None = None) -> tuple[int, str]:
        with patch.object(install.shutil, "which", lambda name: name if name in found else None), \
                patch.object(install, "_gtk_problem", return_value=gtk):
            return quietly(install.check)

    def test_only_what_nab_cannot_do_without_is_a_failure(self):
        status, output = self.check({"mpv"})
        self.assertEqual(status, 0)
        self.assertIn("Optional: Deno", output)
        self.assertIn("Optional: ffprobe", output)

        status, output = self.check({"ffprobe", "deno"}, gtk="libadwaita 1.5 is too old")
        self.assertEqual(status, 1)
        self.assertIn("Missing: mpv", output)
        self.assertIn("Missing: libadwaita 1.5", output)


class InstallerTests(unittest.TestCase):
    def test_the_readme_and_the_installer_name_the_same_packages(self):
        script = (ROOT / "install.sh").read_text()
        commands = [
            line for line in (ROOT / "README.md").read_text().splitlines()
            if line.startswith("sudo ")
        ]
        self.assertEqual(len(commands), 4)
        for command in commands:
            self.assertIn(f"say '{command}'", script)


if __name__ == "__main__":
    unittest.main()

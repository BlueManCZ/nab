"""A bug report helps with the bug and says nothing about its reporter."""

import getpass
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from nab import __version__, bug_report


class BugReportTests(unittest.TestCase):
    def setUp(self):
        bug_report.versions.cache_clear()
        self.addCleanup(bug_report.versions.cache_clear)

    def body(self) -> str:
        url = urlparse(bug_report.report_url())
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}",
                         "https://github.com/BlueManCZ/nab/issues/new")
        return parse_qs(url.query)["body"][0]

    def test_versions_are_filled_in(self):
        body = self.body()
        self.assertIn(f"- Nab: {__version__} (", body)
        for name in ("System", "mpv", "GTK", "libadwaita", "Python", "yt-dlp", "libtorrent"):
            self.assertRegex(body, rf"(?m)^- {name}: \S")

    def test_it_names_neither_the_user_nor_their_directories(self):
        with patch.object(bug_report.sys, "prefix", "/home/someone/.local/share/uv/tools/nab"):
            body = self.body()
        self.assertIn("(installer)", body)
        self.assertNotIn("/home", body)
        self.assertNotIn("someone", body)
        self.assertNotIn(str(Path.home()), body)
        if len(user := getpass.getuser()) > 3 and user != "root":
            self.assertNotIn(user, body)

    def test_a_missing_or_stuck_mpv_does_not_stop_the_report(self):
        stuck = bug_report.subprocess.TimeoutExpired("mpv", 2)
        with patch.object(bug_report.shutil, "which", return_value=None):
            self.assertIn("- mpv: not found", self.body())
        bug_report.versions.cache_clear()
        with patch.object(bug_report.shutil, "which", return_value="/usr/bin/mpv"), \
                patch.object(bug_report.subprocess, "run", side_effect=stuck):
            self.assertIn("- mpv: unknown", self.body())


if __name__ == "__main__":
    unittest.main()

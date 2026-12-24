"""A command must never outlive the mpv it was sent to."""

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nab.player import Player, PlayerError, _ytdl_options


class _FakeMPV:
    """Stands in for the IPC library: commands wait for a reply, as it does."""

    def __init__(self, *, quit_callback, **_options):
        self.quit_callback = quit_callback
        self.mpv_inter = SimpleNamespace(cid_wait={}, cid_result={})
        self.sent = threading.Event()

    def command(self, *_args):
        waiter = self.mpv_inter.cid_wait[1] = threading.Event()
        self.sent.set()
        if not waiter.wait(timeout=5):
            raise TimeoutError("No response from MPV.")
        raise RuntimeError(self.mpv_inter.cid_result[1]["error"])


class PlayerDisconnectTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("nab.player.MPV", _FakeMPV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.player = Player(socket_path="unused.sock")
        self.mpv = self.player._mpv

    def test_command_awaiting_a_reply_is_released_when_mpv_goes_away(self):
        errors = []

        def ask():
            try:
                self.player.command("get_property", "path")
            except Exception as exc:  # noqa: BLE001 - the test checks what it was
                errors.append(exc)

        caller = threading.Thread(target=ask)
        caller.start()
        self.assertTrue(self.mpv.sent.wait(timeout=2))
        self.mpv.quit_callback()
        caller.join(timeout=2)
        self.assertFalse(caller.is_alive())
        self.assertEqual(self.mpv.mpv_inter.cid_result[1]["error"], "mpv disconnected")

    def test_commands_are_refused_once_mpv_has_gone_away(self):
        self.mpv.quit_callback()
        with self.assertRaises(PlayerError):
            self.player.command("get_property", "path")
        self.assertFalse(self.mpv.sent.is_set())

    def test_disconnect_is_still_reported(self):
        seen = []
        self.player.on_disconnect(lambda: seen.append(True))
        self.mpv.quit_callback()
        self.assertEqual(seen, [True])


class YtdlOptionsTests(unittest.TestCase):
    def test_mpv_is_given_the_copy_installed_with_nab_if_there_is_one(self):
        with tempfile.TemporaryDirectory() as directory:
            ytdlp = Path(directory) / "yt-dlp"
            with patch("nab.player.sys.executable", str(Path(directory) / "python")):
                self.assertEqual(_ytdl_options(), {})
                ytdlp.touch()
                self.assertEqual(
                    _ytdl_options(), {"script_opts_append": f"ytdl_hook-ytdl_path={ytdlp}"}
                )


if __name__ == "__main__":
    unittest.main()

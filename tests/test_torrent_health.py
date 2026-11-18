"""Torrent diagnostics without network access or dependence on the user's drive."""

import errno
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nab.torrent.health import check_storage, download_error, metadata_hint

try:
    import libtorrent as lt
    from nab.torrent import engine as module
except ImportError:
    module = None


class StorageTests(unittest.TestCase):
    def test_full_cache_explains_where_and_how_to_fix_it(self):
        with patch("nab.torrent.health.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(OSError, "Preferences → Torrents") as error:
                check_storage(Path("/cache"))
        self.assertIn("/cache", str(error.exception))

    def test_available_space_does_not_require_room_for_the_whole_video(self):
        with patch("nab.torrent.health.shutil.disk_usage", return_value=SimpleNamespace(free=1024)):
            check_storage(Path("/cache"))

    def test_metadata_guidance_distinguishes_discovery_from_connection(self):
        self.assertIn("No peers found", metadata_hint(0, 0))
        self.assertIn("none are connected", metadata_hint(0, 7))
        self.assertIn("not supplied metadata", metadata_hint(2, 7))
        self.assertIn(".torrent file", metadata_hint(2, 7))


@unittest.skipIf(module is None, "libtorrent is needed for engine diagnostics")
class EngineHealthTests(unittest.TestCase):
    def setUp(self):
        self.engine = module.TorrentEngine()
        self.status = SimpleNamespace(
            errc=lt.error_code(), total_payload_download=0, is_finished=False,
            num_peers=0, list_peers=0, num_seeds=0,
        )
        self.clock = patch.object(module.time, "monotonic", return_value=0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.cache = patch.object(module, "_cache_dir", return_value=Path("/cache"))
        self.cache.start()
        self.addCleanup(self.cache.stop)

    def test_full_disk_error_is_actionable_and_other_errors_keep_their_detail(self):
        message = download_error(lt.error_code(errno.ENOSPC, lt.generic_category()), Path("/cache"))
        self.assertIn("drive is full", message)
        self.assertIn("Preferences", message)
        error = lt.error_code(errno.EACCES, lt.generic_category())
        self.assertIn(error.message(), download_error(error, Path("/cache")))
        self.assertEqual(download_error(lt.error_code(), Path("/cache")), "")

    def test_stall_warning_waits_a_minute_and_clears_when_data_arrives(self):
        self.assertEqual(self.engine._download_problem(self.status), "")
        self.now.return_value = 59
        self.assertEqual(self.engine._download_problem(self.status), "")
        self.now.return_value = 60
        self.assertIn("no peers are connected", self.engine._download_problem(self.status))
        self.status.num_peers = 2
        self.assertIn("connected peers", self.engine._download_problem(self.status))
        self.status.total_payload_download = 16384
        self.assertEqual(self.engine._download_problem(self.status), "")
        self.now.return_value = 119
        self.assertEqual(self.engine._download_problem(self.status), "")

    def test_finished_torrent_does_not_show_stall_warning(self):
        self.engine._download_problem(self.status)
        self.now.return_value = 100
        self.status.is_finished = True
        self.assertEqual(self.engine._download_problem(self.status), "")

    def test_metadata_wait_shows_guidance_only_after_grace_period(self):
        self.assertNotIn("Check your network", module._metadata_progress(self.status, 29))
        self.assertIn("Check your network", module._metadata_progress(self.status, 30))
        self.status.num_peers = 2
        self.status.list_peers = 7
        self.assertIn("2 of 7 peers", module._metadata_progress(self.status, 30))
        self.assertIn("not supplied metadata", module._metadata_progress(self.status, 30))

    def test_new_magnet_on_full_drive_fails_before_creating_a_session(self):
        params = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + "a" * 40)
        params.save_path = "/cache"
        with patch.object(self.engine, "_add_torrent_params", return_value=params), \
                patch.object(module, "check_storage", side_effect=OSError("drive is full")), \
                patch.object(self.engine, "_ensure_session") as session:
            with self.assertRaisesRegex(OSError, "drive is full"):
                self.engine.open_torrent("magnet:?xt=urn:btih:" + "a" * 40)
        session.assert_not_called()

    def test_cached_video_can_start_even_when_drive_is_full(self):
        storage = lt.file_storage()
        storage.add_file("movie.mp4", 16384)
        torrent = lt.create_torrent(storage, 16384, flags=lt.create_torrent.v1_only)
        torrent.set_hash(0, b"x" * 20)
        ti = lt.torrent_info(torrent.generate())
        h = self.engine._handle = Mock()
        h.torrent_file.return_value = ti
        self.engine._info = module._build_info(ti, None)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(module, "_cache_dir", return_value=Path(directory)), \
                patch.object(module, "check_storage") as check, \
                patch.object(module, "ByteRangeServer"):
            h.have_piece.return_value = True
            self.engine.select_file(0)
            check.assert_not_called()
            # Missing verified data must check space before waiting for peers.
            self.engine._file_index = -1
            h.have_piece.return_value = False
            check.side_effect = OSError("drive is full")
            with self.assertRaisesRegex(OSError, "drive is full"):
                self.engine.select_file(0)


if __name__ == "__main__":
    unittest.main()

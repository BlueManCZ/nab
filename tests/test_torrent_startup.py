"""Startup regressions for torrents with large, slowly arriving pieces."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    import libtorrent as lt
    from nab.torrent import engine as module
except ImportError:
    module = None


@unittest.skipIf(module is None, "libtorrent is needed for startup tests")
class StartupTests(unittest.TestCase):
    def setUp(self):
        self.engine = module.TorrentEngine()
        self.handle = self.engine._handle = Mock()
        self.handle.status.return_value = SimpleNamespace(
            errc=lt.error_code(), download_rate=1024 * 1024,
        )
        self.elapsed = 0

    def sleep(self, _seconds):
        self.elapsed += 10

    def wait(self, queue, completed_at):
        self.handle.get_download_queue.side_effect = queue
        self.handle.have_piece.side_effect = lambda _: self.elapsed >= completed_at
        with patch.object(module.time, "monotonic", side_effect=lambda: self.elapsed), \
                patch.object(module.time, "sleep", side_effect=self.sleep):
            self.engine._wait_for_initial_piece(4, 16 << 20, "episode", Mock())

    @staticmethod
    def partial(received, piece=4):
        return [{"piece_index": piece, "blocks": [
            {"state": 1, "block_size": 16 << 20, "bytes_progress": received},
        ]}]

    def test_buffering_is_reported_as_a_share_of_the_first_piece(self):
        progress = Mock()
        self.handle.get_download_queue.side_effect = lambda: self.partial(4 << 20)
        self.handle.have_piece.side_effect = lambda _: self.elapsed > 0
        with patch.object(module.time, "monotonic", side_effect=lambda: self.elapsed), \
                patch.object(module.time, "sleep", side_effect=self.sleep):
            self.engine._wait_for_initial_piece(4, 16 << 20, "episode.mkv", progress)
        progress.assert_called_once_with("Buffering… 25% · ↓ 1.0 MB/s · episode.mkv")

    def test_slow_first_piece_can_take_longer_than_a_minute(self):
        self.wait(lambda: self.partial(self.elapsed * 1024), completed_at=150)
        self.assertEqual(self.elapsed, 150)

    def test_other_pieces_do_not_keep_stalled_startup_alive(self):
        with self.assertRaisesRegex(TimeoutError, "no buffering progress for 60s"):
            self.wait(lambda: self.partial(self.elapsed * 1024, piece=5), 1000)
        self.assertEqual(self.elapsed, 60)

    def test_stall_after_partial_download_times_out(self):
        with self.assertRaises(TimeoutError):
            self.wait(lambda: self.partial(min(self.elapsed, 30) * 1024), 1000)
        self.assertEqual(self.elapsed, 90)

    def test_hash_failure_does_not_extend_timeout_by_redownloading_same_bytes(self):
        with self.assertRaises(TimeoutError):
            self.wait(lambda: self.partial((self.elapsed % 30) * 1024), 1000)
        self.assertEqual(self.elapsed, 80)

    def test_disk_error_is_reported_without_waiting_for_timeout(self):
        self.handle.status.return_value.errc = lt.error_code(28, lt.generic_category())
        with self.assertRaisesRegex(RuntimeError, "torrent cache drive is full"):
            self.wait(lambda: [], 1000)
        self.assertEqual(self.elapsed, 0)

    def test_playback_moves_buffer_ahead_of_cached_read(self):
        self.engine._piece_length = 1 << 20
        self.engine._file_offset = 10 << 20
        self.engine._file_size = 20 << 20
        self.handle.have_piece.side_effect = lambda piece: piece == 20
        self.assertTrue(self.engine.wait_for_piece(20))
        self.assertEqual(
            [call.args for call in self.handle.set_piece_deadline.call_args_list],
            [(piece, (piece - 20) * 50) for piece in range(21, 29)],
        )

    def test_playback_buffer_does_not_request_next_episode(self):
        self.engine._piece_length = 16 << 20
        self.engine._file_offset = 10 << 20
        self.engine._file_size = 20 << 20
        self.handle.have_piece.side_effect = lambda piece: piece == 0
        self.assertTrue(self.engine.wait_for_piece(0))
        self.assertEqual(
            [call.args for call in self.handle.set_piece_deadline.call_args_list],
            [(1, 50)],
        )

    def test_cache_probe_does_not_schedule_read_ahead(self):
        self.engine._piece_length = 1 << 20
        self.engine._file_size = 20 << 20
        self.handle.have_piece.return_value = False
        self.assertFalse(self.engine.wait_for_piece(0, timeout=0))
        self.handle.set_piece_deadline.assert_not_called()

    def test_startup_defers_competition_and_bounds_deadlines_to_selected_file(self):
        storage = lt.file_storage()
        storage.add_file("show/S01E01.mp4", 16 << 20)
        storage.add_file("show/S01E02.mp4", 32 << 20)
        storage.add_file("show/S01E01.srt", 100)
        torrent = lt.create_torrent(storage, 16 << 20, flags=lt.create_torrent.v1_only)
        for piece in range(storage.num_pieces()):
            torrent.set_hash(piece, b"x" * 20)
        ti = lt.torrent_info(torrent.generate())
        self.handle.torrent_file.return_value = ti
        self.engine._info = module._build_info(ti, None)
        self.handle.have_piece.return_value = True
        self.engine._wait_for_initial_piece = Mock()
        startup_calls = []
        self.engine._wait_for_initial_piece.side_effect = lambda *args: startup_calls.extend(
            self.handle.set_piece_deadline.call_args_list,
        )
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(module, "_cache_dir", return_value=Path(directory)), \
                patch.object(module, "ByteRangeServer") as server:
            server.return_value.start.return_value = "http://localhost/episode"
            self.engine.select_file(0)
        self.assertEqual([call.args for call in startup_calls], [(0, 0)])
        self.assertEqual(self.handle.prioritize_files.call_args_list[0].args[0], [4, 0, 0])
        self.assertEqual(self.handle.prioritize_files.call_args_list[1].args[0], [4, 1, 7])
        # Episode one occupies one large piece; episode two must not receive
        # startup deadlines just because there are fewer than 32 pieces.
        deadlines = [call.args[0] for call in self.handle.set_piece_deadline.call_args_list]
        self.assertNotIn(1, deadlines)
        self.assertNotIn(2, deadlines)
        self.handle.clear_piece_deadlines.assert_called_once()


if __name__ == "__main__":
    unittest.main()

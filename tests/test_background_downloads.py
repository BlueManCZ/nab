"""Concurrent torrents and verified library readiness, without a public swarm."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nab.resolver.source import join_torrent_fragment
from nab.torrent.model import DownloadStatus

try:
    import libtorrent as lt

    from nab.torrent import engine as module
except ImportError:
    module = None


def torrent_info():
    storage = lt.file_storage()
    # The first two files share a piece: readiness needs the boundary too.
    storage.add_file("show/S01E01.mp4", 20000)
    storage.add_file("show/S01E02.mp4", 20000)
    storage.add_file("show/S01E03.mp4", 20000)
    torrent = lt.create_torrent(storage, 16384, flags=lt.create_torrent.v1_only)
    for piece in range(storage.num_pieces()):
        torrent.set_hash(piece, b"x" * 20)
    return lt.torrent_info(torrent.generate())


@unittest.skipIf(module is None, "libtorrent is needed for download tests")
class DownloadTests(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        cache_patch = patch.object(module, "_cache_dir", return_value=Path(cache.name))
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.registry = patch.object(module, "_engines", {})
        self.registry.start()
        self.addCleanup(self.registry.stop)
        self.active = patch.object(module, "_engine", None)
        self.active.start()
        self.addCleanup(self.active.stop)
        self.ti = torrent_info()
        self.engine = module.TorrentEngine()
        self.engine._handle = self.handle = Mock()
        self.engine._info = module._build_info(self.ti, "hash")
        self.engine._info_hash = "hash"
        self.engine._uri = "magnet:?xt=urn:btih:hash"
        self.engine._priorities = [4, 0, 0]
        self.handle.torrent_file.return_value = self.ti
        self.handle.file_progress.return_value = [0, 0, 0]
        self.handle.status.return_value = SimpleNamespace(
            download_rate=1024, upload_rate=0, num_peers=2,
            errc=lt.error_code(), is_finished=True,
            total_payload_download=0,
        )

    def test_queue_same_torrent_does_not_interrupt_playback(self):
        server = self.engine._server = Mock()
        self.engine._file_index = 0
        module._engine = self.engine
        module._engines["hash"] = self.engine
        with patch.object(module, "torrent_identity", return_value="hash"):
            module.queue_download(join_torrent_fragment(
                self.engine._uri, "show/S01E03.mp4"
            ))
        self.assertIs(module.get_engine(), self.engine)
        self.assertEqual(self.engine._priorities, [4, 0, 1])
        server.stop.assert_not_called()
        self.assertEqual(self.engine.current_file_index(), 0)
        self.assertFalse(self.engine._background)

    def test_only_downloaded_parts_of_the_active_file_have_landed(self):
        path = Path("/cache/show/S01E01.mp4")
        self.engine._file_index = 0
        self.engine._file_path, self.engine._file_size = str(path), 20000
        self.engine._file_offset, self.engine._piece_length = 0, 16384
        self.handle.have_piece.side_effect = lambda piece: piece == 0
        self.assertTrue(self.engine.has_landed(path, 0, 10000))
        self.assertFalse(self.engine.has_landed(path, 10000, 20000))
        self.assertFalse(self.engine.has_landed(path.with_name("S01E02.mp4"), 0, 10000))
        # Looking must not steer the download.
        self.handle.set_piece_deadline.assert_not_called()

    def test_switching_torrents_retains_previous_download(self):
        self.engine._file_index = 0
        self.engine._server = Mock()
        module._engine = self.engine
        module._engines["hash"] = self.engine
        other = Mock()
        with patch.object(module, "torrent_identity", return_value="other"), \
                patch.object(module, "TorrentEngine", return_value=other):
            result = module.open_engine("other")
        self.assertIs(result, other)
        self.assertTrue(self.engine._background)
        self.handle.prioritize_files.assert_not_called()
        self.assertIs(module._engines["hash"], self.engine)
        self.assertIsNone(self.engine._server)

    def test_background_request_for_another_torrent_keeps_active_engine(self):
        module._engine = self.engine
        other = Mock()
        other.open_torrent.return_value = self.engine._info
        other.default_file_index.return_value = 0
        with patch.object(module, "torrent_identity", return_value="other"), \
                patch.object(module, "TorrentEngine", return_value=other):
            module.queue_download("magnet:?xt=urn:btih:other")
        self.assertIs(module.get_engine(), self.engine)
        other.select_file.assert_not_called()
        other.queue_file.assert_called_once_with(0)
        self.handle.prioritize_files.assert_not_called()

    def test_reopening_background_torrent_reuses_its_engine(self):
        module._engines["hash"] = self.engine
        with patch.object(module, "torrent_identity", return_value="hash"), \
                patch.object(module, "TorrentEngine") as factory:
            self.assertIs(module.open_engine(self.engine._uri), self.engine)
        factory.assert_not_called()

    def test_invalid_new_torrent_keeps_playing_engine(self):
        module._engine = self.engine
        self.engine._server = Mock()
        other = Mock()
        other.open_torrent.side_effect = ValueError("bad metadata")
        with patch.object(module, "torrent_identity", return_value="other"), \
                patch.object(module, "TorrentEngine", return_value=other), \
                self.assertRaises(ValueError):
            module.open_engine("other")
        self.assertIs(module.get_engine(), self.engine)
        self.engine._server.stop.assert_not_called()
        other.shutdown.assert_called_once()

    def test_new_priorities_cannot_be_reaped_using_stale_finished_status(self):
        self.engine._server = None
        self.engine.queue_file(2)
        self.engine._background = True
        status = self.engine.background_status()
        self.assertFalse(status.finished)
        self.assertEqual(status.total_wanted, 40000)
        self.assertEqual({f.index for f in status.pending}, {0, 2})

    def test_selecting_episode_preserves_manually_requested_later_episode(self):
        self.engine.queue_file(2)
        self.engine._wait_for_initial_piece = Mock()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(module, "_cache_dir", return_value=Path(directory)), \
                patch.object(module, "ByteRangeServer"):
            self.engine.select_file(0)
        self.assertEqual(self.engine._priorities[2], 1)

    def test_cancel_and_completion_leave_active_stream_alone(self):
        module._engines["hash"] = self.engine
        module._engine = self.engine
        other = Mock()
        other._background = True
        other.background_status.return_value = SimpleNamespace(finished=True)
        module._engines["other"] = other
        module.reap_background()
        other.shutdown.assert_called_once()
        self.assertIs(module._engines["hash"], self.engine)
        self.handle.save_resume_data.assert_not_called()
        third = Mock()
        third._background = True
        module._engines["third"] = third
        module.drop_engine_background()
        third.shutdown.assert_called_once()
        self.assertIs(module._engines["hash"], self.engine)

    def test_stopping_a_title_ends_only_its_background_queues(self):
        module._engines["hash"] = self.engine  # streaming: not a background queue
        removed, other = Mock(_background=True, _info_hash="removed"), Mock(
            _background=True, _info_hash="other"
        )
        module._engines.update(removed=removed, other=other)
        module.stop_downloads(["removed", "hash"])
        removed.shutdown.assert_called_once()
        other.shutdown.assert_not_called()
        self.assertEqual(set(module._engines), {"hash", "other"})
        self.handle.save_resume_data.assert_not_called()

    def test_saved_piece_map_distinguishes_sparse_full_size_file_from_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            params = lt.add_torrent_params()
            params.ti = self.ti
            params.have_pieces = [True, False, False, False]
            resume = root / "resume"
            resume.write_bytes(lt.write_resume_data_buf(params))
            for file in self.engine._info.video_files:
                target = root / file.sub_path
                target.parent.mkdir(exist_ok=True)
                with target.open("wb") as stream:
                    stream.truncate(file.size)
            with patch.object(module, "_cache_dir", return_value=root), \
                    patch.object(module, "_resume_path", return_value=resume):
                statuses = module.cached_downloads("hash")
                first = statuses[("hash", "show/S01E01.mp4")]
                self.assertEqual(first.done, 16384)
                self.assertFalse(first.ready)
                params.have_pieces = [True] * 4
                resume.write_bytes(lt.write_resume_data_buf(params))
                module._cached_downloads.cache_clear()
                self.assertTrue(module.cached_downloads("hash")[
                    ("hash", "show/S01E01.mp4")].ready)
                (root / "show/S01E01.mp4").unlink()
                self.assertNotIn(("hash", "show/S01E01.mp4"),
                                 module.cached_downloads("hash"))


class FakeTimer:
    """A threading.Timer that only goes off when the test says so."""

    daemon = False

    def __init__(self, _interval, function):
        self.fire = function
        self.cancelled = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


@unittest.skipIf(module is None, "libtorrent is needed for download tests")
class StreamPriorityTests(unittest.TestCase):
    """A stream short of data gets the line; the other torrents wait their turn."""

    def setUp(self):
        self.stream, self.queue = module.TorrentEngine(), module.TorrentEngine()
        self.stream._session, self.queue._session = Mock(), Mock()
        self.queue._background = True
        for target, value in (
            ("_engines", {"stream": self.stream, "queue": self.queue}),
            ("_stream_priority", module._StreamPriority()),
        ):
            patcher = patch.object(module, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        timers = patch.object(module.threading, "Timer", FakeTimer)
        timers.start()
        self.addCleanup(timers.stop)

    def limits(self, engine):
        return [
            call.args[0]["download_rate_limit"]
            for call in engine._session.apply_settings.call_args_list
        ]

    def let_go(self):
        module._stream_priority._lift.fire()

    def test_other_torrents_are_slowed_while_the_stream_waits_then_let_go(self):
        with module._stream_priority.waiting(self.stream):
            self.assertEqual(self.limits(self.queue), [module._YIELD_RATE_LIMIT])
            self.assertTrue(self.queue.yielding)
        self.assertTrue(self.queue.yielding)  # held a moment longer
        self.let_go()
        self.assertEqual(self.limits(self.queue), [module._YIELD_RATE_LIMIT, 0])
        self.assertFalse(self.queue.yielding)
        self.assertEqual(self.limits(self.stream), [])

    def test_waiting_again_keeps_the_others_slowed(self):
        with module._stream_priority.waiting(self.stream):
            pass
        first = module._stream_priority._lift
        with module._stream_priority.waiting(self.stream):
            self.assertTrue(first.cancelled)
            first.fire()  # too late to cancel: it must not undo the new wait
            self.assertTrue(self.queue.yielding)
        self.assertEqual(self.limits(self.queue), [module._YIELD_RATE_LIMIT])

    def test_a_slowed_torrent_that_becomes_the_stream_is_let_go_at_once(self):
        with module._stream_priority.waiting(self.stream):
            pass
        self.stream._background, self.queue._background = True, False
        with module._stream_priority.waiting(self.queue):
            self.assertFalse(self.queue.yielding)
            self.assertTrue(self.stream.yielding)

    def test_a_late_read_from_a_released_stream_slows_nothing(self):
        with module._stream_priority.waiting(self.queue):
            self.assertFalse(self.stream.yielding)
        self.assertIsNone(module._stream_priority._lift)

    def test_playback_waiting_on_a_piece_slows_the_rest(self):
        self.stream._handle = handle = Mock()
        seen = []

        def have_piece(_piece):
            seen.append(self.queue.yielding)
            return len(seen) > 1

        handle.have_piece.side_effect = have_piece
        self.assertTrue(self.stream.wait_for_piece(3))
        self.assertEqual(seen, [False, True])

    def test_reading_what_is_already_in_slows_nothing(self):
        self.stream._handle = Mock()
        self.stream._handle.have_piece.return_value = True
        self.assertTrue(self.stream.wait_for_piece(3))
        self.assertEqual(self.limits(self.queue), [])

    def test_the_queue_says_when_it_is_making_way(self):
        ti = torrent_info()
        self.queue._handle = handle = Mock()
        self.queue._info = module._build_info(ti, "hash")
        self.queue._uri = "magnet:?xt=urn:btih:hash"
        self.queue._priorities = [1, 0, 0]
        handle.torrent_file.return_value = ti
        handle.file_progress.return_value = [0, 0, 0]
        handle.status.return_value = SimpleNamespace(
            download_rate=1024, upload_rate=0, num_peers=2,
            errc=lt.error_code(), is_finished=False, total_payload_download=0,
        )
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(module, "_cache_dir", return_value=Path(directory)):
            self.assertFalse(module.engine_background_status().yielding)
            with module._stream_priority.waiting(self.stream):
                self.assertTrue(module.engine_background_status().yielding)

    def test_buffering_a_torrent_takes_it_off_the_queue_and_slows_the_rest(self):
        ti = torrent_info()
        self.stream._handle = handle = Mock()
        self.stream._info = module._build_info(ti, "hash")
        self.stream._uri = "magnet:?xt=urn:btih:hash"
        self.stream._background = True  # picked back up from the background
        handle.torrent_file.return_value = ti
        handle.file_progress.return_value = [0, 0, 0]
        seen = []
        self.stream._wait_for_initial_piece = Mock(side_effect=lambda *_: seen.append(
            (self.stream.background_status(), self.queue.yielding)
        ))
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(module, "_cache_dir", return_value=Path(directory)), \
                patch.object(module, "ByteRangeServer"):
            self.stream.select_file(0)
        self.assertEqual(seen, [(None, True)])

    def test_a_torrent_that_fails_to_buffer_goes_back_on_the_queue(self):
        ti = torrent_info()
        self.stream._handle = handle = Mock()
        self.stream._info = module._build_info(ti, "hash")
        self.stream._background = True
        handle.torrent_file.return_value = ti
        handle.file_progress.return_value = [0, 0, 0]
        self.stream._wait_for_initial_piece = Mock(side_effect=TimeoutError)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(module, "_cache_dir", return_value=Path(directory)), \
                self.assertRaises(TimeoutError):
            self.stream.select_file(0)
        self.assertTrue(self.stream._background)


class DownloadLabelTests(unittest.TestCase):
    def test_readiness_and_watch_progress_are_separate(self):
        self.assertEqual(DownloadStatus(100, 100).label, "Ready")
        self.assertEqual(DownloadStatus(0, 100).label, "Not downloaded")
        self.assertEqual(DownloadStatus(40, 100, True).label, "Downloading · 40%")
        self.assertEqual(DownloadStatus(40, 100).label, "Partially downloaded · 40%")
        self.assertIn("disk full", DownloadStatus(error="disk full").label)


if __name__ == "__main__":
    unittest.main()

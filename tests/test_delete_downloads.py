"""Disk deletion uses libtorrent's file list, without contacting a swarm."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

try:
    import libtorrent as lt
    from nab.torrent import engine as module
except ImportError:
    module = None


@unittest.skipIf(module is None, "libtorrent is needed for deletion tests")
class DeleteDownloadsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, value in (("_cache_dir", lambda: self.root), ("_engines", {}), ("_engine", None)):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        storage = lt.file_storage()
        storage.add_file("show/episode.mp4", 20000)
        storage.add_file("show/subtitle.srt", 100)
        torrent = lt.create_torrent(storage, 16384, flags=lt.create_torrent.v1_only)
        for piece in range(storage.num_pieces()):
            torrent.set_hash(piece, b"x" * 20)
        self.ti = lt.torrent_info(torrent.generate())
        self.hash = module._hash_string(self.ti.info_hashes())
        self.source = f"magnet:?xt=urn:btih:{self.hash}"
        self.resume = self.root / f"{self.hash}.resume"
        params = lt.add_torrent_params()
        params.ti = self.ti
        params.save_path = str(self.root)
        params.have_pieces = [True] * self.ti.num_pieces()
        self.resume.write_bytes(lt.write_resume_data_buf(params))
        (self.root / "show").mkdir()
        (self.root / "show/episode.mp4").write_bytes(b"x" * 20000)
        (self.root / "show/subtitle.srt").write_bytes(b"s" * 100)
        (self.root / "show/keep.txt").write_text("unrelated")

    def test_deletes_payload_and_sidecars_but_keeps_metadata_and_unrelated_files(self):
        module.delete_downloads([(self.hash, self.source)])
        self.assertFalse((self.root / "show/episode.mp4").exists())
        self.assertFalse((self.root / "show/subtitle.srt").exists())
        self.assertEqual((self.root / "show/keep.txt").read_text(), "unrelated")
        self.assertEqual(module.cached_downloads(self.hash), {})
        self.assertIsNotNone(module.read_cached_info(self.source))
        self.assertFalse(any(lt.read_resume_data(self.resume.read_bytes()).have_pieces))
        # Already-deleted downloads are safe to delete again.
        module.delete_downloads([(self.hash, self.source)])

    def test_missing_metadata_is_rejected_before_any_files_are_deleted(self):
        missing_hash = "a" * 40
        with self.assertRaisesRegex(ValueError, "metadata is missing"):
            module.delete_downloads([
                (self.hash, self.source),
                (missing_hash, f"magnet:?xt=urn:btih:{missing_hash}"),
            ])
        self.assertTrue((self.root / "show/episode.mp4").exists())

    def test_active_playback_is_rejected(self):
        engine = module.TorrentEngine()
        engine._info_hash = self.hash
        engine._file_index = 0
        module._engines[self.hash] = engine
        with self.assertRaisesRegex(ValueError, "Stop playback"):
            module.delete_downloads([(self.hash, self.source)])
        self.assertTrue((self.root / "show/episode.mp4").exists())

    def test_disk_failure_is_reported_when_payload_remains(self):
        class DeleteFailed:
            def message(self):
                return "Permission denied"

        session = Mock()
        session.pop_alerts.return_value = [DeleteFailed()]
        factory = Mock(return_value=session, delete_files=1)
        with patch.object(module.lt, "session", factory), \
                patch.object(module.lt, "torrent_delete_failed_alert", DeleteFailed):
            with self.assertRaisesRegex(OSError, "Permission denied"):
                module.delete_downloads([(self.hash, self.source)])
        self.assertTrue((self.root / "show/episode.mp4").exists())

    def test_changed_source_metadata_is_rejected(self):
        self.resume.unlink()
        source = self.root / "changed.torrent"
        source.write_bytes(lt.bencode(lt.create_torrent(self.ti).generate()))
        with self.assertRaisesRegex(ValueError, "metadata has changed"):
            module.delete_downloads([("a" * 40, str(source))])
        self.assertTrue((self.root / "show/episode.mp4").exists())

    def test_stops_background_download_and_clears_engine_registry(self):
        engine = module.TorrentEngine()
        params = lt.add_torrent_params()
        params.ti = self.ti
        params.save_path = str(self.root)
        params.flags |= lt.torrent_flags.paused
        params.flags &= ~lt.torrent_flags.auto_managed
        engine._session = lt.session({"listen_interfaces": "", "enable_dht": False})
        engine._handle = engine._session.add_torrent(params)
        engine._info_hash = self.hash
        engine._background = True
        engine._file_index = 0
        module._engines[self.hash] = engine
        module._engine = engine
        module.delete_downloads([(self.hash, self.source)])
        self.assertIsNone(engine._handle)
        self.assertEqual(module._engines, {})
        self.assertIsNone(module._engine)
        self.assertFalse((self.root / "show/episode.mp4").exists())


if __name__ == "__main__":
    unittest.main()

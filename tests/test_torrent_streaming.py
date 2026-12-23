"""Regression coverage for streaming cached torrent files to mpv.

Cached MKVs whose trailing metadata is missing, and MP4s whose index sits at
the end of the file.

Run with: python -m unittest discover -s tests
"""

import http.client
import json
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from nab.player import Player
from nab.torrent.http_server import ByteRangeServer
from nab.torrent.matroska import optional_metadata_offsets


def element(identifier, payload):
    ident = identifier.to_bytes((identifier.bit_length() + 7) // 8, "big")
    width = next(w for w in range(1, 9) if len(payload) < (1 << (7 * w)) - 1)
    size = ((1 << (7 * width)) | len(payload)).to_bytes(width, "big")
    return ident + size + payload


def header(*targets):
    entries = b"".join(
        element(0x4DBB, element(0x53AB, target.to_bytes(4, "big"))
                + element(0x53AC, offset.to_bytes(4, "big")))
        for target, offset in targets
    )
    # Unknown-length Segment, as used by streaming encoders.
    prefix = element(0x1A45DFA3, b"") + bytes.fromhex("18538067ff")
    return prefix + element(0x114D9B74, entries) + element(0x1F43B675, b"")


class CachedPieces:
    def __init__(self, missing=(), piece_length=4096):
        self.missing = set(missing)
        self.piece_length = piece_length
        self.calls = []

    def pieces_for_range(self, offset, length):
        return range(offset // self.piece_length,
                     (offset + length - 1) // self.piece_length + 1)

    def wait_for_piece(self, piece, timeout=30):
        self.calls.append((piece, timeout))
        return piece not in self.missing


class MatroskaTests(unittest.TestCase):
    def test_optional_offsets_are_segment_relative_and_exclude_required_headers(self):
        data = header((0x1C53BB6B, 9000), (0x1254C367, 9500),
                      (0x1549A966, 100), (0x1654AE6B, 200))
        self.assertEqual(optional_metadata_offsets(data), {9010, 9510})

    def test_invalid_and_truncated_headers_are_safe(self):
        for data in [b"", b"not matroska", b"\x00" * 32,
                     header((0x1C53BB6B, 9000))[:20]]:
            with self.subTest(data=data):
                self.assertEqual(optional_metadata_offsets(data), set())


class StreamingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "episode.mkv"
        data = header((0x1C53BB6B, 8990))  # absolute cue position: 9000
        self.path.write_bytes(data.ljust(10000, b"x"))

    def server(self, engine):
        server = ByteRangeServer(str(self.path), self.path.stat().st_size, engine)
        server.start()
        self.addCleanup(server.stop)
        return server

    def request(self, server, start, end, **headers):
        connection = http.client.HTTPConnection(*server._server.server_address, timeout=1)
        self.addCleanup(connection.close)
        connection.request("GET", "/episode.mkv",
                           headers={"Range": f"bytes={start}-{end}", **headers})
        return connection.getresponse()

    def test_missing_optional_metadata_ends_response_without_waiting(self):
        engine = CachedPieces(missing={2})
        server = self.server(engine)
        engine.calls.clear()
        response = self.request(server, 9000, 9999)
        self.assertEqual(response.status, 206)
        with self.assertRaises(http.client.IncompleteRead):
            response.read()
        self.assertEqual(engine.calls, [(2, 0)])
        # A failed metadata read must not prevent a fresh read of cached video.
        self.assertEqual(self.request(server, 0, 99).read(), self.path.read_bytes()[:100])

    def test_missing_video_keeps_normal_buffer_wait(self):
        engine = CachedPieces(missing={1})
        server = self.server(engine)
        engine.calls.clear()
        with self.assertRaises(http.client.IncompleteRead):
            self.request(server, 4096, 4195).read()
        self.assertEqual(engine.calls, [(1, 30)])

    def test_cached_metadata_is_served_unchanged(self):
        server = self.server(CachedPieces())
        self.assertEqual(self.request(server, 9000, 9999).read(), b"x" * 1000)

    def test_hanging_up_is_announced(self):
        # FFmpeg asks for one response per connection, then reuses the socket
        # for its next seek unless the server says it's closing.
        server = self.server(CachedPieces())
        closing = self.request(server, 0, 99, Connection="close")
        self.assertEqual(closing.getheader("Connection"), "close")
        self.assertIsNone(self.request(server, 0, 99).getheader("Connection"))

    def test_a_kept_connection_serves_the_next_request(self):
        server = self.server(CachedPieces())
        connection = http.client.HTTPConnection(*server._server.server_address, timeout=1)
        self.addCleanup(connection.close)
        for start in (9000, 0, 20000):  # the last is past the end: 416, no body
            connection.request("GET", "/episode.mkv", headers={"Range": f"bytes={start}-"})
            response = connection.getresponse()
            response.read()
        self.assertEqual(response.status, 416)
        connection.request("GET", "/episode.mkv", headers={"Range": "bytes=0-99"})
        self.assertEqual(connection.getresponse().read(), self.path.read_bytes()[:100])


class PlayerTests(unittest.TestCase):
    def test_torrent_options_are_per_file_and_keep_resume_position(self):
        player = Player.__new__(Player)
        player._mpv = Mock()
        player._disconnected = threading.Event()
        player.loadfile("http://localhost/episode.mkv", start=8.3, torrent=True)
        player._mpv.command.assert_called_once_with(
            "loadfile", "http://localhost/episode.mkv", "replace", -1,
            {"start": "8.3", "stream-lavf-o": "reconnect=0"},
        )
        player._mpv.reset_mock()
        player.loadfile("/local/movie.mkv")
        player._mpv.command.assert_called_once_with("loadfile", "/local/movie.mkv", "replace")


@unittest.skipUnless(shutil.which("mpv") and shutil.which("ffmpeg"),
                     "mpv and ffmpeg are needed for the playback regression")
class PlaybackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def encode(self, name, codec):
        path = self.directory / name
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=size=640x360:rate=25", "-t", "6", "-c:v", codec, str(path),
        ], check=True, capture_output=True, timeout=15)
        return path

    def play(self, path, engine, *, start):
        """Have mpv play `path` off the stream server the way Nab loads it."""
        server = ByteRangeServer(str(path), path.stat().st_size, engine)
        server.start()
        self.addCleanup(server.stop)
        ipc = str(self.directory / "mpv.sock")
        process = subprocess.Popen([
            "mpv", "--no-config", "--idle=once", "--vo=null", "--ao=null",
            "--length=0.2", "--cache=no", f"--input-ipc-server={ipc}",
        ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 3
            while not Path(ipc).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            with socket.socket(socket.AF_UNIX) as connection:
                connection.connect(ipc)
                player = Player.__new__(Player)
                player._mpv = Mock()
                player._disconnected = threading.Event()
                player.loadfile(server.url, start=start, torrent=True)
                command = player._mpv.command.call_args.args
                connection.sendall((json.dumps({"command": command}) + "\n").encode())
                output, _ = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()
        self.assertEqual(process.returncode, 0, output.decode())
        self.assertIn(b"VO: [null]", output)

    def test_mpv_resumes_cached_video_without_trailing_cues(self):
        path = self.encode("episode.mkv", "ffv1")
        offsets = optional_metadata_offsets(path.read_bytes()[:1 << 20])
        tail = {offset for offset in offsets if offset > path.stat().st_size // 2}
        self.assertTrue(tail, "Fixture must have trailing metadata")
        engine = CachedPieces(missing={offset // 4096 for offset in tail})
        self.play(path, engine, start=1)
        self.assertTrue(any(p in engine.missing and timeout == 0
                            for p, timeout in engine.calls))

    def test_mpv_resumes_mp4_indexed_at_the_end(self):
        # The index is read to the last byte of the file, and the seek back
        # to the video is the first request after a fully read response.
        path = self.encode("episode.mp4", "mpeg4")
        data = path.read_bytes()
        self.assertGreater(data.index(b"moov"), data.index(b"mdat"),
                           "Fixture must keep its index after the video")
        self.play(path, CachedPieces(), start=3)


if __name__ == "__main__":
    unittest.main()

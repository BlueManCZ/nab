"""Local HTTP server with byte-range support for streaming torrent files to mpv."""

import http.server
import logging
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from nab.torrent.matroska import optional_metadata_offsets

if TYPE_CHECKING:
    from nab.torrent.engine import TorrentEngine

log = logging.getLogger(__name__)

_CHUNK_SIZE = 256 * 1024


class _StreamServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    file_path: str
    file_size: int
    engine: "TorrentEngine"
    optional_metadata: frozenset[int]


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _StreamServer
    protocol_version = "HTTP/1.1"

    def _send_head(self, status: int, length: int, content_range: str | None = None) -> None:
        """Send the status line and headers for a body of `length` bytes."""
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        if content_range is not None:
            self.send_header("Content-Range", content_range)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if self.close_connection:
            # http.server hangs up when the client asks it to, but doesn't say
            # so, and an HTTP/1.1 client that isn't told sends its next request
            # down the dead socket. FFmpeg does that for the seek that follows
            # a response it read to the last byte (an MP4's index stored at
            # the end of the file), and takes the failure for the end of the
            # stream.
            self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self):
        self._send_head(200, self.server.file_size)

    def do_GET(self):
        range_hdr = self.headers.get("Range")
        if range_hdr:
            self._serve_range(range_hdr)
        else:
            self._serve_range("bytes=0-")

    def _serve_range(self, range_hdr: str):
        file_size = self.server.file_size
        m = re.match(r"bytes=(\d+)-(\d*)", range_hdr)
        if not m:
            self.send_error(400, "Invalid Range header")
            return

        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else file_size - 1
        end = min(end, file_size - 1)

        if start > end or start >= file_size:
            self._send_head(416, 0, f"bytes */{file_size}")
            return

        length = end - start + 1

        if start == 0 and end == file_size - 1:
            self._send_head(200, length)
        else:
            self._send_head(206, length, f"bytes {start}-{end}/{file_size}")

        engine = self.server.engine
        optional = start in self.server.optional_metadata
        try:
            with open(self.server.file_path, "rb") as f:
                f.seek(start)
                offset = start
                remaining = length
                while remaining > 0:
                    chunk_size = min(remaining, _CHUNK_SIZE)
                    for piece in engine.pieces_for_range(offset, chunk_size):
                        # Missing optional MKV headers must not hold up the
                        # cached video. The demuxer can build cues as it reads.
                        ready = (
                            engine.wait_for_piece(piece, timeout=0)
                            if optional else engine.wait_for_piece(piece)
                        )
                        if not ready:
                            # A short response must end the connection, or an
                            # HTTP/1.1 client waits for the promised body forever.
                            self.close_connection = True
                            return
                    chunk = f.read(chunk_size)
                    if not chunk:
                        self.close_connection = True
                        break
                    self.wfile.write(chunk)
                    offset += len(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        log.debug("http: " + format, *args)


class ByteRangeServer:
    """Serves a single file over HTTP with byte-range support on localhost."""

    def __init__(self, file_path: str, file_size: int, engine: "TorrentEngine"):
        metadata = frozenset()
        if Path(file_path).suffix.lower() in {".mkv", ".webm"}:
            # Parse only cached, verified bytes: sparse holes are not headers.
            prefix = bytearray()
            with open(file_path, "rb") as f:
                for offset in range(0, min(file_size, 1 << 20), 4096):
                    length = min(4096, file_size - offset)
                    if not all(
                        engine.wait_for_piece(p, timeout=0)
                        for p in engine.pieces_for_range(offset, length)
                    ):
                        break
                    prefix.extend(f.read(length))
            metadata = optional_metadata_offsets(bytes(prefix))
        self._server = _StreamServer(("127.0.0.1", 0), _Handler)
        self._server.file_path = file_path
        self._server.file_size = file_size
        self._server.engine = engine
        self._server.optional_metadata = metadata
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        name = Path(self._server.file_path).name
        return f"http://{host}:{port}/{quote(name)}"

    def start(self) -> str:
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="torrent-http",
            daemon=True,
        )
        self._thread.start()
        log.info("byte-range server at %s", self.url)
        return self.url

    def stop(self):
        self._server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._server.server_close()

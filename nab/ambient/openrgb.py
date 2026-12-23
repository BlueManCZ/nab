"""Just enough of the OpenRGB SDK protocol to drive lights from Nab.

OpenRGB's server (`openrgb --server`, or the SDK Server tab) speaks a small,
versioned binary protocol over TCP. Listing devices, switching modes and
setting colours has been there since version 0; this client asks for version
3 and no more, because that's where mode descriptions gained their brightness
fields, and OpenRGB 1.0 won't switch a device's mode without getting them back.

A mode is kept as the bytes the server described it with: switching to it, or
putting a device back the way it was found, is a matter of returning them.
"""

import socket
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Self

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6742

type Color = tuple[int, int, int]

# The newest protocol version this client speaks; older servers get less.
_PROTOCOL_VERSION = 3
_VENDOR_SINCE = 1
_BRIGHTNESS_SINCE = 3

_MAGIC = b"ORGB"
_HEADER = struct.Struct("<4sIII")
_CLIENT_NAME = "Nab"
_DIRECT_MODE = "Direct"
_TIMEOUT = 3.0
# Device details that sit between a controller's name and its modes:
# description, version, serial, location — and a vendor, once servers had one.
_DEVICE_DETAILS = 4
# A mode's settings past its name: a value, then this many unsigned fields,
# the last of which says where the mode's colours come from. Three more of
# them (brightness and its range) arrived with the brightness protocol.
_MODE_FIELDS = 8
_BRIGHTNESS_FIELDS = 3
_PER_LED_COLORS = 1


class OpenRGBError(OSError):
    """The server answered with something this client can't make sense of."""


class _Packet(IntEnum):
    CONTROLLER_COUNT = 0
    CONTROLLER_DATA = 1
    PROTOCOL_VERSION = 40
    SET_CLIENT_NAME = 50
    UPDATE_LEDS = 1050
    UPDATE_MODE = 1101


class ZoneKind(IntEnum):
    SINGLE = 0
    LINEAR = 1
    MATRIX = 2


@dataclass(frozen=True, slots=True)
class Mode:
    index: int
    name: str
    # True when the mode shows the colours set on each LED, rather than an
    # effect of its own.
    per_led: bool
    raw: bytes


@dataclass(frozen=True, slots=True)
class Zone:
    name: str
    kind: ZoneKind
    led_count: int


@dataclass(frozen=True, slots=True)
class Device:
    index: int
    name: str
    modes: tuple[Mode, ...]
    active_mode: int
    zones: tuple[Zone, ...]
    colors: tuple[Color, ...]

    @property
    def direct_mode(self) -> Mode | None:
        """The mode that shows colours as they're sent, if the device has one."""
        return next((mode for mode in self.modes if mode.name == _DIRECT_MODE), None)


class _Reader:
    """Walks a little-endian packet body laid out for a protocol version."""

    def __init__(self, data: bytes, version: int) -> None:
        self.data = data
        self.pos = 0
        self._details = _DEVICE_DETAILS + (version >= _VENDOR_SINCE)
        fields = _MODE_FIELDS + _BRIGHTNESS_FIELDS * (version >= _BRIGHTNESS_SINCE)
        self._mode_settings = struct.Struct("<i" + "I" * fields)

    def take(self, layout: struct.Struct) -> tuple:
        values = layout.unpack_from(self.data, self.pos)
        self.pos += layout.size
        return values

    def number(self, code: str) -> int:
        return self.take(struct.Struct("<" + code))[0]

    def skip(self, count: int) -> None:
        if self.pos + count > len(self.data):
            raise OpenRGBError("truncated controller description")
        self.pos += count

    def string(self) -> str:
        length = self.number("H")
        start = self.pos
        self.skip(length)
        return self.data[start:self.pos].rstrip(b"\0").decode(errors="replace")

    def mode(self, index: int) -> Mode:
        start = self.pos
        name = self.string()
        *_settings, color_mode = self.take(self._mode_settings)
        self.skip(4 * self.number("H"))
        return Mode(index, name, color_mode == _PER_LED_COLORS, self.data[start:self.pos])

    def zone(self) -> Zone:
        name = self.string()
        kind, _leds_min, _leds_max, led_count = self.take(struct.Struct("<iIII"))
        self.skip(self.number("H"))  # matrix map
        return Zone(name, ZoneKind(kind) if kind in set(ZoneKind) else ZoneKind.SINGLE, led_count)

    def led(self) -> None:
        self.string()
        self.skip(4)

    def color(self) -> Color:
        red, green, blue, _pad = self.take(struct.Struct("<BBBB"))
        return red, green, blue

    def device(self, index: int) -> Device:
        self.skip(4 + 4)  # size, device type
        name = self.string()
        for _ in range(self._details):
            self.string()
        mode_count = self.number("H")
        active_mode = self.number("i")
        modes = tuple(self.mode(i) for i in range(mode_count))
        zones = tuple(self.zone() for _ in range(self.number("H")))
        for _ in range(self.number("H")):
            self.led()
        colors = tuple(self.color() for _ in range(self.number("H")))
        if not 0 <= active_mode < len(modes):
            raise OpenRGBError(f"{name} reports a mode it doesn't have")
        return Device(index, name, modes, active_mode, zones, colors)


class OpenRGBClient:
    """A connection to an OpenRGB SDK server. Not thread-safe."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
        self._socket = socket.create_connection((host, port), timeout=_TIMEOUT)
        try:
            self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._version = self._negotiate()
            self._send(0, _Packet.SET_CLIENT_NAME, _CLIENT_NAME.encode() + b"\0")
        except OSError:
            self._socket.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self._socket.close()

    def devices(self) -> list[Device]:
        # A versioned server lays the description out for the version asked.
        asked = struct.pack("<I", self._version) if self._version else b""
        try:
            count = struct.unpack("<I", self._request(0, _Packet.CONTROLLER_COUNT))[0]
            return [
                _Reader(self._request(index, _Packet.CONTROLLER_DATA, asked), self._version).device(index)
                for index in range(count)
            ]
        except struct.error as exc:
            raise OpenRGBError("truncated controller description") from exc

    def set_mode(self, device: Device, mode: Mode) -> None:
        body = struct.pack("<i", mode.index) + mode.raw
        self._send(device.index, _Packet.UPDATE_MODE, self._sized(body))

    def set_colors(self, device: Device, colors: list[Color] | tuple[Color, ...]) -> None:
        body = struct.pack("<H", len(colors)) + b"".join(bytes((*color, 0)) for color in colors)
        self._send(device.index, _Packet.UPDATE_LEDS, self._sized(body))

    @staticmethod
    def _sized(body: bytes) -> bytes:
        # Bodies that vary in length open with their own size, counted in.
        return struct.pack("<I", 4 + len(body)) + body

    def _send(self, device: int, packet: _Packet, payload: bytes = b"") -> None:
        self._socket.sendall(_HEADER.pack(_MAGIC, device, packet, len(payload)) + payload)

    def _negotiate(self) -> int:
        """Agree on the newest protocol version both ends speak."""
        try:
            answer = self._request(0, _Packet.PROTOCOL_VERSION, struct.pack("<I", _PROTOCOL_VERSION))
            return min(struct.unpack("<I", answer)[0], _PROTOCOL_VERSION)
        except TimeoutError:
            # Servers from before versioning ignore the question.
            return 0
        except struct.error as exc:
            raise OpenRGBError("not an OpenRGB server") from exc

    def _request(self, device: int, packet: _Packet, payload: bytes = b"") -> bytes:
        self._send(device, packet, payload)
        while True:
            magic, _device, answered, size = _HEADER.unpack(self._receive(_HEADER.size))
            if magic != _MAGIC:
                raise OpenRGBError("not an OpenRGB server")
            body = self._receive(size)
            # The server also volunteers packets (the device list changed);
            # those aren't the answer.
            if answered == packet:
                return body

    def _receive(self, size: int) -> bytes:
        chunks = []
        while size:
            chunk = self._socket.recv(size)
            if not chunk:
                raise OpenRGBError("OpenRGB closed the connection")
            chunks.append(chunk)
            size -= len(chunk)
        return b"".join(chunks)

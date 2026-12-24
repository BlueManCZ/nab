"""Ambient lighting: the picture's colours reach the lights, and the lights
are handed back the way they were found."""

import socket
import struct
import threading
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

from nab.ambient import AmbientConfig, AmbientLight, StripLayout
from nab.ambient.color import Frame, grade
from nab.ambient.openrgb import OpenRGBClient, OpenRGBError, ZoneKind

_HEADER = struct.Struct("<4sIII")
_CONTROLLER_COUNT, _CONTROLLER_DATA, _PROTOCOL_VERSION, _DEVICE_LIST_UPDATED = 0, 1, 40, 100
_VENDOR_PROTOCOL, _BRIGHTNESS_PROTOCOL = 1, 3
_UPDATE_LEDS, _UPDATE_MODE = 1050, 1101
_PER_LED, _EFFECT = 1, 0
_FRAME_PROPERTY = "user-data/nab/ambient/frame"
_RATE_PROPERTY = "user-data/nab/ambient/rate"

RED, BLUE, WHITE = (255, 0, 0), (0, 0, 255), (255, 255, 255)


def _string(text: str) -> bytes:
    data = text.encode() + b"\0"
    return struct.pack("<H", len(data)) + data


def _zone(name: str, kind: ZoneKind, leds: int) -> bytes:
    return _string(name) + struct.pack("<iIII", kind, leds, leds, leds) + struct.pack("<H", 0)


@dataclass
class FakeMode:
    name: str
    color_mode: int
    # The top of the mode's brightness range; 0 for a mode without brightness.
    brightness: int = 0

    def describe(self, version: int) -> bytes:
        """The mode as a server lays it out for a protocol version."""
        dimmable = version >= _BRIGHTNESS_PROTOCOL
        fields = [
            0, 0, 0,                                # flags, speed range
            *([0, self.brightness] * dimmable),     # brightness range
            0, 0, 0,                                # colour count range, speed
            *([self.brightness] * dimmable),        # brightness
            0, self.color_mode,                     # direction, colour mode
        ]
        return _string(self.name) + struct.pack(f"<i{len(fields)}I", 0, *fields) + struct.pack("<H", 0)


@dataclass
class FakeDevice:
    name: str
    modes: list[FakeMode]
    active: int
    zones: list[bytes]
    colors: list[tuple[int, int, int]]
    # The modes it was switched to, and how often its colours were set.
    switched: list[str] = field(default_factory=list)
    updates: int = 0

    def describe(self, version: int) -> bytes:
        body = b"".join((
            struct.pack("<i", 0),
            _string(self.name),
            _string("") * (4 + (version >= _VENDOR_PROTOCOL)),
            struct.pack("<Hi", len(self.modes), self.active),
            *(mode.describe(version) for mode in self.modes),
            struct.pack("<H", len(self.zones)),
            *self.zones,
            struct.pack("<H", len(self.colors)),
            *(_string(f"LED {i}") + struct.pack("<I", 0) for i in range(len(self.colors))),
            struct.pack("<H", len(self.colors)),
            *(bytes((*color, 0)) for color in self.colors),
        ))
        return struct.pack("<I", len(body) + 4) + body


def _fan() -> FakeDevice:
    """Three LEDs, found running an effect of their own."""
    return FakeDevice(
        "Fan", [FakeMode("Direct", _PER_LED, brightness=100), FakeMode("Rainbow", _EFFECT, brightness=100)],
        active=1, zones=[_zone("Ring", ZoneKind.SINGLE, 3)], colors=[WHITE] * 3,
    )


def _strip() -> FakeDevice:
    """A four-LED strip, found in direct mode showing blue."""
    return FakeDevice(
        "Strip", [FakeMode("Direct", _PER_LED)],
        active=0, zones=[_zone("Header", ZoneKind.LINEAR, 4)], colors=[BLUE] * 4,
    )


class FakeOpenRGB:
    """An SDK server with canned devices, as strict as the real one about
    what it will act on."""

    def __init__(self, *devices: FakeDevice, protocol: int = 6, chatty: bool = False) -> None:
        self.devices = devices
        self._protocol = protocol
        self._chatty = chatty
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.connections = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self._listener.close()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._talk, args=(connection,), daemon=True).start()

    def _talk(self, connection: socket.socket) -> None:
        version = 0
        with connection:
            while header := self._read(connection, _HEADER.size):
                _magic, index, packet, size = _HEADER.unpack(header)
                body = self._read(connection, size)
                if packet == _PROTOCOL_VERSION:
                    # A server from before versioning ignores the question.
                    if self._protocol:
                        version = min(struct.unpack("<I", body)[0], self._protocol)
                        self._reply(connection, index, packet, struct.pack("<I", self._protocol))
                elif packet == _CONTROLLER_COUNT:
                    if self._chatty:
                        connection.sendall(_HEADER.pack(b"ORGB", 0, _DEVICE_LIST_UPDATED, 0))
                    self._reply(connection, index, packet, struct.pack("<I", len(self.devices)))
                elif packet == _CONTROLLER_DATA:
                    asked = struct.unpack("<I", body)[0] if body else 0
                    self._reply(connection, index, packet, self.devices[index].describe(asked))
                elif packet == _UPDATE_MODE:
                    self._switch(self.devices[index], body, version)
                elif packet == _UPDATE_LEDS:
                    device = self.devices[index]
                    count = struct.unpack_from("<H", body, 4)[0]
                    device.colors = [tuple(body[6 + 4 * i:9 + 4 * i]) for i in range(count)]
                    device.updates += 1

    def _switch(self, device: FakeDevice, body: bytes, version: int) -> None:
        size, index = struct.unpack_from("<Ii", body)
        mode = device.modes[index]
        # Like OpenRGB 1.0: a mode is only switched to when the request hands
        # its description back intact, brightness included — which a client
        # speaking an older protocol has no way of sending.
        understood = size == len(body) and body[8:] == mode.describe(version)
        if understood and (version >= _BRIGHTNESS_PROTOCOL or not mode.brightness):
            device.active = index
            device.switched.append(mode.name)

    @staticmethod
    def _reply(connection: socket.socket, device: int, packet: int, body: bytes) -> None:
        connection.sendall(_HEADER.pack(b"ORGB", device, packet, len(body)) + body)

    @staticmethod
    def _read(connection: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = connection.recv(size - len(data))
            if not chunk:
                return b""
            data += chunk
        return data


class FakePlayer:
    """The slice of `Player` ambient lighting talks to."""

    def __init__(self) -> None:
        self.commands: list[tuple] = []
        self.properties: dict[str, object] = {}
        self._observers: dict[str, object] = {}

    def command(self, *args) -> None:
        self.commands.append(args)

    def observe_property(self, name, callback) -> None:
        self._observers[name] = callback

    def set_property(self, name, value) -> None:
        self.properties[name] = value

    def publish(self, payload) -> None:
        """Deliver a sample the way mpv's sampler script would."""
        self._observers[_FRAME_PROPERTY](payload)


def _picture(*columns: tuple[int, int, int], height: int = 2) -> dict:
    """A sample whose columns are the given solid colours."""
    return {"w": len(columns), "h": height, "rgb": (b"".join(bytes(c) for c in columns) * height).hex()}


def _eventually(condition, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class FrameTests(unittest.TestCase):
    def test_anything_but_a_complete_sample_is_refused(self):
        for payload in (None, False, {}, {"w": 2, "h": 1, "rgb": "ff0000"}, {"w": 1, "h": 1, "rgb": "red"},
                        {"w": 0, "h": 0, "rgb": ""}):
            with self.subTest(payload=payload):
                self.assertIsNone(Frame.parse(payload))

    def test_each_side_of_the_picture_keeps_its_own_colour(self):
        frame = Frame.parse(_picture(RED, RED, BLUE, BLUE))
        self.assertEqual(frame.span(0.0, 0.5), (1.0, 0.0, 0.0))
        self.assertEqual(frame.span(0.5, 1.0), (0.0, 0.0, 1.0))
        self.assertEqual(frame.span(0.0, 1.0), (0.5, 0.0, 0.5))

    def test_a_slice_thinner_than_a_column_still_has_a_colour(self):
        frame = Frame.parse(_picture(RED, BLUE))
        self.assertEqual(frame.span(0.9, 0.95), (0.0, 0.0, 1.0))
        self.assertEqual(frame.span(1.0, 1.0), (0.0, 0.0, 1.0))

    def test_averaging_happens_in_linear_light(self):
        # Half black, half white is half the light — not the 50% grey pixel
        # value, which is far darker than that.
        frame = Frame.parse(_picture((0, 0, 0), WHITE))
        self.assertEqual(frame.span(0.0, 1.0), (0.5, 0.5, 0.5))


class GradeTests(unittest.TestCase):
    def test_no_saturation_leaves_white_light(self):
        red, green, blue = grade((0.8, 0.2, 0.1), brightness=1.0, saturation=0.0)
        self.assertAlmostEqual(red, green)
        self.assertAlmostEqual(green, blue)

    def test_brightness_past_full_scale_keeps_the_hue(self):
        red, green, blue = grade((0.5, 0.25, 0.0), brightness=4.0, saturation=1.0)
        self.assertEqual((red, green, blue), (1.0, 0.5, 0.0))


class ClientTests(unittest.TestCase):
    def serve(self, *devices: FakeDevice, **options) -> FakeOpenRGB:
        server = FakeOpenRGB(*devices, **options)
        self.addCleanup(server.close)
        return server

    def test_devices_are_described(self):
        server = self.serve(_fan(), _strip())
        with OpenRGBClient(port=server.port) as client:
            fan, strip = client.devices()
        self.assertEqual((fan.name, fan.active_mode, fan.colors), ("Fan", 1, (WHITE,) * 3))
        self.assertEqual(fan.direct_mode.name, "Direct")
        self.assertTrue(fan.direct_mode.per_led)
        self.assertFalse(fan.modes[1].per_led)
        self.assertEqual((strip.zones[0].kind, strip.zones[0].led_count), (ZoneKind.LINEAR, 4))

    def test_a_mode_with_brightness_can_be_switched_to(self):
        # OpenRGB 1.0 drops a mode change that doesn't carry the mode's
        # brightness, which only a new enough protocol has room for.
        server = self.serve(_fan())
        with OpenRGBClient(port=server.port) as client:
            fan, = client.devices()
            client.set_mode(fan, fan.direct_mode)
            self.assertTrue(_eventually(lambda: server.devices[0].switched == ["Direct"]))

    def test_older_servers_are_spoken_to_in_their_own_protocol(self):
        for protocol in (1, 2):
            with self.subTest(protocol=protocol):
                server = self.serve(_strip(), protocol=protocol)
                with OpenRGBClient(port=server.port) as client:
                    strip, = client.devices()
                    client.set_mode(strip, strip.direct_mode)
                    self.assertEqual(strip.colors, (BLUE,) * 4)
                    self.assertTrue(_eventually(lambda server=server: server.devices[0].switched == ["Direct"]))

    def test_a_server_from_before_versioning_still_works(self):
        server = self.serve(_strip(), protocol=0)
        with patch("nab.ambient.openrgb._TIMEOUT", 0.2), OpenRGBClient(port=server.port) as client:
            strip, = client.devices()
            client.set_colors(strip, [RED] * 4)
            self.assertTrue(_eventually(lambda: server.devices[0].colors == [RED] * 4))

    def test_packets_the_server_volunteers_are_not_mistaken_for_answers(self):
        server = self.serve(_fan(), chatty=True)
        with OpenRGBClient(port=server.port) as client:
            self.assertEqual([device.name for device in client.devices()], ["Fan"])

    def test_something_that_is_not_openrgb_is_an_error_not_a_crash(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def greet():
            connection, _ = listener.accept()
            with connection:
                connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                connection.recv(64)

        threading.Thread(target=greet, daemon=True).start()
        with self.assertRaises(OpenRGBError):
            OpenRGBClient(port=listener.getsockname()[1])


class AmbientLightTests(unittest.TestCase):
    def setUp(self):
        self.fan, self.strip = _fan(), _strip()
        self.server = FakeOpenRGB(self.fan, self.strip)
        self.addCleanup(self.server.close)
        self.player = FakePlayer()
        self.light = self.start()

    def start(self) -> AmbientLight:
        light = AmbientLight(self.config())
        self.addCleanup(light.detach, wait=True)
        light.attach(self.player)
        return light

    def config(self, **settings) -> AmbientConfig:
        # A short transition, so the lights arrive while the test is watching.
        return AmbientConfig(**{"enabled": True, "port": self.server.port, "smoothing": 0.1} | settings)

    def test_mpv_is_asked_to_sample_the_picture(self):
        (command, script), = self.player.commands
        self.assertEqual(command, "load-script")
        self.assertTrue(Path(script).is_file())
        self.assertGreater(self.player.properties[_RATE_PROPERTY], 0)

    def test_lights_take_the_pictures_colour(self):
        self.player.publish(_picture(RED, RED))
        self.assertTrue(_eventually(lambda: self.fan.colors == [RED] * 3))
        self.assertEqual(self.fan.switched, ["Direct"])
        # The strip was in direct mode already, so its mode is left alone.
        self.assertEqual(self.strip.switched, [])

    def test_a_strip_follows_the_picture_across(self):
        self.player.publish(_picture(RED, RED, BLUE, BLUE))
        self.assertTrue(_eventually(lambda: self.strip.colors == [RED, RED, BLUE, BLUE]))

    def test_a_strip_can_run_the_other_way(self):
        self.light.configure(self.config(strip=StripLayout.RIGHT_TO_LEFT))
        self.player.publish(_picture(RED, RED, BLUE, BLUE))
        self.assertTrue(_eventually(lambda: self.strip.colors == [BLUE, BLUE, RED, RED]))

    def test_lights_are_put_back_when_playback_ends(self):
        self.player.publish(_picture(RED, RED))
        self.assertTrue(_eventually(lambda: self.strip.colors == [RED] * 4))
        self.light.detach(wait=True)
        # The fan returns to its effect; the strip to the blue it was showing.
        self.assertTrue(_eventually(lambda: self.fan.switched == ["Direct", "Rainbow"]))
        self.assertTrue(_eventually(lambda: self.strip.colors == [BLUE] * 4))

    def test_lights_are_put_back_when_the_picture_goes_away(self):
        self.player.publish(_picture(RED, RED))
        self.assertTrue(_eventually(lambda: self.fan.colors == [RED] * 3))
        self.player.publish(False)
        self.assertTrue(_eventually(lambda: self.fan.switched == ["Direct", "Rainbow"]))

    def test_an_excluded_device_is_left_alone(self):
        self.light.configure(self.config(excluded=["Fan"]))
        self.player.publish(_picture(RED, RED))
        self.assertTrue(_eventually(lambda: self.strip.colors == [RED] * 4))
        self.assertEqual((self.fan.switched, self.fan.updates), ([], 0))

    def test_brightness_is_applied_without_letting_go_of_the_lights(self):
        self.player.publish(_picture(WHITE, WHITE))
        self.assertTrue(_eventually(lambda: self.fan.colors == [WHITE] * 3))
        self.light.configure(self.config(brightness=0.2))
        self.assertTrue(_eventually(lambda: self.fan.colors == [(51, 51, 51)] * 3))
        self.assertEqual(self.fan.switched, ["Direct"])
        self.assertEqual(self.server.connections, 1)

    def test_switching_off_puts_the_lights_back_and_stops_sampling(self):
        self.player.publish(_picture(RED, RED))
        self.assertTrue(_eventually(lambda: self.fan.colors == [RED] * 3))
        self.light.configure(self.config(enabled=False))
        self.assertTrue(_eventually(lambda: self.fan.switched == ["Direct", "Rainbow"]))
        self.assertEqual(self.player.properties[_RATE_PROPERTY], 0)

    def test_switching_on_lights_a_paused_picture(self):
        self.light.configure(self.config(enabled=False))
        self.player.publish(_picture(RED, RED))
        self.light.configure(self.config())
        self.assertTrue(_eventually(lambda: self.fan.colors == [RED] * 3))

    def test_a_sample_from_a_player_that_has_gone_is_ignored(self):
        self.light.detach(wait=True)
        self.player.publish(_picture(RED, RED))
        time.sleep(0.2)
        self.assertEqual(self.server.connections, 0)


class DisabledTests(unittest.TestCase):
    def test_lights_are_never_touched_while_switched_off(self):
        server = FakeOpenRGB(_fan())
        self.addCleanup(server.close)
        player = FakePlayer()
        light = AmbientLight(AmbientConfig(port=server.port))
        light.attach(player)
        player.publish(_picture(RED, RED))
        time.sleep(0.2)
        self.assertEqual(player.properties[_RATE_PROPERTY], 0)
        self.assertEqual(server.connections, 0)


class UnreachableTests(unittest.TestCase):
    def test_a_missing_server_is_not_retried_on_every_sample(self):
        attempts = []

        def refuse(*_address):
            attempts.append(time.monotonic())
            raise ConnectionRefusedError("nobody home")

        player = FakePlayer()
        light = AmbientLight(AmbientConfig(enabled=True))
        light.attach(player)
        with patch("nab.ambient.light.OpenRGBClient", refuse), self.assertLogs("nab.ambient.light", "WARNING"):
            player.publish(_picture(RED, RED))
            self.assertTrue(_eventually(lambda: bool(attempts)))
            for _ in range(5):
                time.sleep(0.02)
                player.publish(_picture(RED, RED))
        self.assertEqual(len(attempts), 1)


if __name__ == "__main__":
    unittest.main()

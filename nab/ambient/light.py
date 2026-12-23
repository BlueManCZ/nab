"""Ambient lighting: RGB devices follow the picture mpv is showing.

A script loaded into mpv (`sampler.lua`) publishes a coarse sample of the
picture a few times a second. `AmbientLight` listens for those and, while they
keep coming, runs a session that owns the OpenRGB connection: it puts the
devices into their direct mode, eases them toward each new sample, and puts
everything back the way it found it when playback ends.

The lights are only touched once there is a picture to show, so listening to
music — or having no OpenRGB running at all — leaves them alone.
"""

import logging
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from nab.ambient.color import BLACK, MAX_LEVEL, Frame, Linear, blend, grade
from nab.ambient.config import AmbientConfig, StripLayout
from nab.ambient.openrgb import Color, Device, OpenRGBClient, ZoneKind
from nab.player import Player, PlayerError

log = logging.getLogger(__name__)

_SAMPLER = Path(__file__).with_name("sampler.lua")
_RATE_PROPERTY = "user-data/nab/ambient/rate"
_FRAME_PROPERTY = "user-data/nab/ambient/frame"
# Samples asked of mpv each second. Every one makes mpv copy a full-size
# picture out of its renderer, so more of them costs playback smoothness; the
# easing between samples is what makes the lights look fluid.
_SAMPLE_RATE = 4
# Updates sent to the devices each second while their colours are moving.
_OUTPUT_RATE = 20
# How long to leave OpenRGB alone after it couldn't be reached.
_RETRY_DELAY = 30.0
# How long to wait for the lights to be put back before giving up on it.
_STOP_TIMEOUT = 3.0
# The lights ease toward a new colour exponentially; this many time constants
# in, the change is 95% done, which is what the smoothing preference times.
_SETTLE_CONSTANTS = 3
# A level has to move this far from what a LED was last sent before it's sent
# again. Dim scenes hover between two levels, and at the bottom of the range
# one step is a visible flicker.
_LEVEL_SLACK = 0.75

type _Span = tuple[float, float]

_WHOLE_PICTURE: _Span = (0.0, 1.0)


def _led_spans(device: Device, layout: StripLayout) -> list[_Span]:
    """The horizontal slice of picture each of a device's LEDs shows."""
    spans: list[_Span] = []
    for zone in device.zones:
        count = zone.led_count
        if zone.kind is not ZoneKind.LINEAR or count < 2 or layout is StripLayout.SINGLE:
            spans += [_WHOLE_PICTURE] * count
            continue
        strip = [(led / count, (led + 1) / count) for led in range(count)]
        spans += strip if layout is StripLayout.LEFT_TO_RIGHT else strip[::-1]
    # A device whose zones don't account for its LEDs gets one colour throughout.
    return spans if len(spans) == len(device.colors) else [_WHOLE_PICTURE] * len(device.colors)


def _settle(level: float, sent: int) -> int:
    return sent if abs(level - sent) < _LEVEL_SLACK else round(level)


class _Fixture:
    """One device's LEDs, eased toward the colours the picture asks of them."""

    def __init__(self, device: Device, layout: StripLayout) -> None:
        self.device = device
        self._direct = device.direct_mode
        self._spans = _led_spans(device, layout)
        self._target: list[Linear] = [BLACK] * len(self._spans)
        self._shown = list(self._target)
        self._sent: list[Color] = [(0, 0, 0)] * len(self._spans)

    @property
    def usable(self) -> bool:
        return self._direct is not None and bool(self._spans)

    def take_over(self, client: OpenRGBClient) -> None:
        if self.device.active_mode != self._direct.index:
            client.set_mode(self.device, self._direct)
        # Start from black, so what's sent from here on is known to be showing.
        client.set_colors(self.device, self._sent)

    def hand_back(self, client: OpenRGBClient) -> None:
        """Put the device back in the mode, and the colours, it was found in."""
        original = self.device.modes[self.device.active_mode]
        if original is not self._direct:
            client.set_mode(self.device, original)
        if original.per_led:
            client.set_colors(self.device, self.device.colors)

    def aim(self, frame: Frame, config: AmbientConfig) -> None:
        colors = {
            span: grade(frame.span(*span), brightness=config.brightness, saturation=config.saturation)
            for span in set(self._spans)
        }
        self._target = [colors[span] for span in self._spans]

    def advance(self, amount: float, client: OpenRGBClient) -> None:
        """Move `amount` of the way to the target, sending what changed."""
        self._shown = [blend(shown, target, amount) for shown, target in zip(self._shown, self._target)]
        colors = [
            tuple(_settle(channel * MAX_LEVEL, level) for channel, level in zip(shown, sent))
            for shown, sent in zip(self._shown, self._sent)
        ]
        if colors != self._sent:
            self._sent = colors
            client.set_colors(self.device, colors)


class _Session(threading.Thread):
    """Owns the OpenRGB connection for as long as there's a picture to follow."""

    def __init__(self, config: AmbientConfig) -> None:
        super().__init__(name="ambient-light", daemon=True)
        # Replaced from outside to regrade a running session; read once a tick.
        self.config = config
        # When the session gave up because OpenRGB couldn't be driven.
        self.failed_at: float | None = None
        self._inbox: deque[Any] = deque(maxlen=1)
        self._halt = threading.Event()

    def submit(self, payload: Any) -> None:
        self._inbox.append(payload)

    def stop(self) -> None:
        self._halt.set()

    @property
    def following(self) -> bool:
        """Still driving the lights, and not on its way out."""
        return self.is_alive() and not self._halt.is_set()

    def run(self) -> None:
        config = self.config
        try:
            with OpenRGBClient(config.host, config.port) as client:
                fixtures = [
                    fixture
                    for device in client.devices()
                    if device.name not in config.excluded
                    and (fixture := _Fixture(device, config.strip)).usable
                ]
                if not fixtures:
                    raise OSError("no devices with a direct mode to light")
                self._drive(client, fixtures)
        except OSError as exc:
            log.warning("ambient lighting unavailable (OpenRGB at %s:%s): %s", config.host, config.port, exc)
            self.failed_at = time.monotonic()

    def _drive(self, client: OpenRGBClient, fixtures: list[_Fixture]) -> None:
        log.info("ambient lighting on: %s", ", ".join(f.device.name for f in fixtures))
        frame: Frame | None = None
        graded: AmbientConfig | None = None
        for fixture in fixtures:
            fixture.take_over(client)
        try:
            previous = time.monotonic()
            while not self._halt.wait(1 / _OUTPUT_RATE):
                config = self.config
                try:
                    frame = Frame.parse(self._inbox.pop()) or frame
                    graded = None
                except IndexError:
                    pass
                if frame is not None and graded is not config:
                    graded = config
                    for fixture in fixtures:
                        fixture.aim(frame, config)
                now = time.monotonic()
                amount = 1 - math.exp(_SETTLE_CONSTANTS * (previous - now) / config.smoothing)
                previous = now
                for fixture in fixtures:
                    fixture.advance(amount, client)
        finally:
            for fixture in fixtures:
                fixture.hand_back(client)
            log.info("ambient lighting off")


class AmbientLight:
    """Lights the room from whatever the attached player is showing."""

    def __init__(self, config: AmbientConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._player: Player | None = None
        self._session: _Session | None = None
        # The newest sample from the attached player, kept so a change of
        # settings shows on a paused picture too.
        self._latest: Any = None

    def attach(self, player: Player) -> None:
        """Follow `player`'s picture from now on. Any thread."""
        try:
            player.command("load-script", str(_SAMPLER))
            # mpv reports on its IPC thread. Bind to this player, so a late
            # sample from an old one can't light the room after it has gone.
            player.observe_property(_FRAME_PROPERTY, lambda payload: self._on_frame(player, payload))
        except PlayerError as exc:
            log.warning("couldn't start sampling the picture: %s", exc)
            return
        with self._lock:
            self._player = player
            self._latest = None
            self._forget_finished()
        self._request_samples()

    def detach(self, *, wait: bool = False) -> None:
        """Stop following the player and put the lights back.

        Putting them back takes a moment and happens on the session's thread;
        `wait` holds on for it, for when the process is about to exit.
        """
        with self._lock:
            self._player = None
            self._latest = None
            session = self._session
        self._stop(session, wait=wait)

    def configure(self, config: AmbientConfig) -> None:
        """Take on new preferences, live. Call from the main thread."""
        with self._lock:
            previous, self._config = self._config, config
            session = self._session
            regrade = (
                session is not None and session.following
                and config.enabled and not previous.rewires(config)
            )
            if regrade:
                session.config = config
        if not regrade:
            # The next session has to find the lights as the user left them,
            # so this one must have finished putting them back first.
            self._stop(session, wait=True)
            with self._lock:
                self._forget_finished()
                # mpv stays quiet while the picture doesn't change (paused,
                # say), so don't wait on it for a sample to start from.
                if config.enabled and self._latest is not None:
                    self._show(self._latest)
        self._request_samples()

    def _request_samples(self) -> None:
        with self._lock:
            player, enabled = self._player, self._config.enabled
        if player is None:
            return
        try:
            player.set_property(_RATE_PROPERTY, _SAMPLE_RATE if enabled else 0)
        except PlayerError:
            # mpv is on its way out; its disconnect detaches us.
            pass

    def _on_frame(self, player: Player, payload: Any) -> None:
        # None is the property before the sampler's first report; False is the
        # sampler saying there's no picture (an audio file, say).
        if payload is None:
            return
        with self._lock:
            if player is not self._player:
                return
            if payload:
                self._latest = payload
                if self._config.enabled:
                    self._show(payload)
                return
            self._latest = None
            session = self._session
        self._stop(session, wait=False)

    def _forget_finished(self) -> None:
        """Drop a session that has ended, and with it any wait before trying
        OpenRGB again. One still putting the lights back stays. Lock held."""
        if self._session is not None and not self._session.is_alive():
            self._session = None

    def _show(self, payload: Any) -> None:
        """Hand a sample to the session, starting one if needed. Lock held."""
        session = self._session
        if session is not None:
            if session.is_alive():
                # One that's stopping drops this; the next sample gets a new one.
                session.submit(payload)
                return
            failed_at = session.failed_at
            if failed_at is not None and time.monotonic() - failed_at < _RETRY_DELAY:
                return
        self._session = session = _Session(self._config)
        session.submit(payload)
        session.start()

    @staticmethod
    def _stop(session: _Session | None, *, wait: bool) -> None:
        if session is None:
            return
        session.stop()
        if wait and session.is_alive():
            session.join(_STOP_TIMEOUT)

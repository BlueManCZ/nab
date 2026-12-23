"""The Lighting page of the preferences window."""

import threading
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from nab.ambient.config import (  # noqa: E402
    BRIGHTNESS_RANGE,
    SATURATION_RANGE,
    SMOOTHING_RANGE,
    AmbientConfig,
    StripLayout,
)
from nab.ambient.openrgb import DEFAULT_PORT, Device, OpenRGBClient  # noqa: E402

_STRIP_LABELS = {
    StripLayout.LEFT_TO_RIGHT: "Follow the picture, left to right",
    StripLayout.RIGHT_TO_LEFT: "Follow the picture, right to left",
    StripLayout.SINGLE: "One colour throughout",
}
_PERCENT = 100


def _split_address(text: str) -> tuple[str, int] | None:
    """Parse `host` or `host:port`; None if it's neither."""
    host, _, port = text.strip().rpartition(":")
    if not host:
        host, port = port, str(DEFAULT_PORT)
    if not host or not port.isdecimal() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


class AmbientPreferencesPage(Adw.PreferencesPage):
    __gtype_name__ = "NabAmbientPreferencesPage"

    def __init__(self, *, on_changed: Callable[[], None] | None = None) -> None:
        super().__init__(title="Lighting", icon_name="weather-clear-night-symbolic")
        self._on_changed = on_changed
        self._config = AmbientConfig.load()
        self._device_rows: list[Gtk.Widget] = []
        # Bumped by every device lookup, so a slow one can't overwrite a newer.
        self._lookup = 0

        self._build_picture_group()
        self._build_devices_group()
        self._refresh_devices()

    # ---------------------------------------------------------------- building

    def _build_picture_group(self) -> None:
        group = Adw.PreferencesGroup(
            title="Ambient lighting",
            description="Lights your RGB devices to match the picture while a video plays, "
                        "and puts them back afterwards. Needs OpenRGB running with its SDK "
                        "server enabled.",
        )
        self.add(group)

        enabled = Adw.SwitchRow(title="Follow the picture")
        enabled.set_active(self._config.enabled)
        enabled.connect("notify::active", lambda row, _p: self._update(enabled=row.get_active()))
        group.add(enabled)

        group.add(self._percent_row(
            "Brightness", "100% lights the room as brightly as the scene itself",
            "brightness", BRIGHTNESS_RANGE,
        ))
        group.add(self._percent_row(
            "Saturation", "How vivid the colours are; 0% is white light",
            "saturation", SATURATION_RANGE,
        ))

        smoothing = Adw.SpinRow.new_with_range(*SMOOTHING_RANGE, 0.1)
        smoothing.set_title("Transition")
        smoothing.set_subtitle("Seconds the lights take to settle on a new colour")
        smoothing.set_digits(1)
        # Set the value before connecting so the initial sync doesn't save.
        smoothing.set_value(self._config.smoothing)
        smoothing.connect(
            "notify::value", lambda row, _p: self._update(smoothing=round(row.get_value(), 1))
        )
        group.add(smoothing)

        layouts = list(_STRIP_LABELS)
        strip = Adw.ComboRow(
            title="LED strips",
            subtitle="How a strip is laid out along the screen",
            model=Gtk.StringList.new([_STRIP_LABELS[layout] for layout in layouts]),
        )
        strip.set_selected(layouts.index(self._config.strip))
        strip.connect(
            "notify::selected", lambda row, _p: self._update(strip=layouts[row.get_selected()])
        )
        group.add(strip)

    def _percent_row(
        self, title: str, subtitle: str, setting: str, bounds: tuple[float, float],
    ) -> Adw.SpinRow:
        low, high = bounds
        row = Adw.SpinRow.new_with_range(low * _PERCENT, high * _PERCENT, 10)
        row.set_title(title)
        row.set_subtitle(subtitle)
        row.set_digits(0)
        row.set_value(getattr(self._config, setting) * _PERCENT)
        row.connect(
            "notify::value",
            lambda spin, _p: self._update(**{setting: round(spin.get_value()) / _PERCENT}),
        )
        return row

    def _build_devices_group(self) -> None:
        self._devices = Adw.PreferencesGroup(title="Devices")
        self.add(self._devices)

        address = Adw.EntryRow(title="OpenRGB server")
        address.set_text(f"{self._config.host}:{self._config.port}")
        address.set_show_apply_button(True)
        address.connect("apply", self._on_address_apply)
        self._devices.add(address)

        self._status = Adw.ActionRow(title="Connection")
        retry = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        retry.set_valign(Gtk.Align.CENTER)
        retry.set_tooltip_text("Look for devices again")
        retry.connect("clicked", lambda _button: self._refresh_devices())
        self._status.add_suffix(retry)
        self._devices.add(self._status)

    # ----------------------------------------------------------------- changes

    def _update(self, **changes) -> None:
        for name, value in changes.items():
            setattr(self._config, name, value)
        self._config.save()
        if self._on_changed:
            self._on_changed()

    def _on_address_apply(self, row: Adw.EntryRow) -> None:
        address = _split_address(row.get_text())
        if address is None:
            row.add_css_class("error")
            return
        row.remove_css_class("error")
        host, port = address
        self._update(host=host, port=port)
        self._refresh_devices()

    def _on_device_toggled(self, name: str, lit: bool) -> None:
        excluded = [other for other in self._config.excluded if other != name]
        self._update(excluded=excluded if lit else [*excluded, name])

    # ----------------------------------------------------------------- devices

    def _refresh_devices(self) -> None:
        self._lookup += 1
        lookup = self._lookup
        host, port = self._config.host, self._config.port
        self._status.set_subtitle(f"Looking for devices at {host}:{port}…")

        def work():
            try:
                with OpenRGBClient(host, port) as client:
                    result = client.devices()
            except OSError as exc:
                result = exc
            GLib.idle_add(self._show_devices, lookup, result)

        threading.Thread(target=work, name="ambient-devices", daemon=True).start()

    def _show_devices(self, lookup: int, result: list[Device] | OSError) -> bool:
        if lookup != self._lookup:
            return False
        for row in self._device_rows:
            self._devices.remove(row)
        self._device_rows.clear()
        if isinstance(result, OSError):
            self._status.set_subtitle(f"Couldn't reach OpenRGB: {result.strerror or result}")
            return False
        self._status.set_subtitle(f"Connected. {len(result)} devices found.")
        # Devices are told apart by name, so twins share one switch.
        for name in dict.fromkeys(device.name for device in result):
            twins = [device for device in result if device.name == name]
            leds = sum(len(device.colors) for device in twins)
            drivable = any(device.direct_mode is not None and device.colors for device in twins)
            row = Adw.SwitchRow(
                title=GLib.markup_escape_text(name),
                subtitle=f"{leds} LEDs" if drivable else "Can't be set directly",
                sensitive=drivable,
            )
            row.set_active(drivable and name not in self._config.excluded)
            row.connect(
                "notify::active",
                lambda switch, _p, name=name: self._on_device_toggled(name, switch.get_active()),
            )
            self._devices.add(row)
            self._device_rows.append(row)
        return False

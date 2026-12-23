from dataclasses import dataclass, field, fields
from enum import StrEnum
from typing import Any, Self

from nab.ambient.openrgb import DEFAULT_HOST, DEFAULT_PORT
from nab.config import load_config, save_config

_TABLE = "ambient"

BRIGHTNESS_RANGE = (0.1, 4.0)
SATURATION_RANGE = (0.0, 2.0)
# Seconds the lights take to settle on a new colour.
SMOOTHING_RANGE = (0.1, 3.0)


class StripLayout(StrEnum):
    """How a strip of LEDs is spread across the picture."""

    LEFT_TO_RIGHT = "left-to-right"
    RIGHT_TO_LEFT = "right-to-left"
    SINGLE = "single"


def _number(value: Any, default: float, bounds: tuple[float, float]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    low, high = bounds
    return min(max(float(value), low), high)


def _layout(value: Any, default: StripLayout) -> StripLayout:
    try:
        return StripLayout(value)
    except ValueError:
        return default


@dataclass(slots=True)
class AmbientConfig:
    """Ambient lighting preferences, config.toml's [ambient] table.

    Only values that differ from the defaults are written, so a later change
    of default still reaches everyone who never touched the setting. Example:

        [ambient]
        enabled = true
        brightness = 1.5
        strip = "right-to-left"
        excluded = ["Razer Deathadder V2"]
    """

    enabled: bool = False
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    # Multiplies the picture's own light level: 1.0 lights the room as
    # brightly as the scene, which is dim for most films.
    brightness: float = 1.0
    saturation: float = 1.0
    smoothing: float = 1.0
    strip: StripLayout = StripLayout.LEFT_TO_RIGHT
    # OpenRGB device names to leave alone.
    excluded: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> Self:
        table = load_config().get(_TABLE) or {}
        defaults = cls()
        host = table.get("host")
        port = table.get("port")
        excluded = table.get("excluded")
        return cls(
            enabled=table.get("enabled") is True,
            host=host if isinstance(host, str) and host else defaults.host,
            port=port if isinstance(port, int) and 0 < port < 65536 else defaults.port,
            brightness=_number(table.get("brightness"), defaults.brightness, BRIGHTNESS_RANGE),
            saturation=_number(table.get("saturation"), defaults.saturation, SATURATION_RANGE),
            smoothing=_number(table.get("smoothing"), defaults.smoothing, SMOOTHING_RANGE),
            strip=_layout(table.get("strip"), defaults.strip),
            excluded=[str(name) for name in excluded] if isinstance(excluded, list) else [],
        )

    def save(self) -> None:
        data = load_config()
        defaults = type(self)()
        table = {
            f.name: value
            for f in fields(self)
            if (value := getattr(self, f.name)) != getattr(defaults, f.name)
        }
        if table:
            data[_TABLE] = table
        else:
            data.pop(_TABLE, None)
        save_config(data)

    def rewires(self, other: Self) -> bool:
        """Whether moving to `other` changes which lights are driven, or how
        the picture maps onto them — as opposed to just how they're graded."""
        return (self.host, self.port, self.strip, self.excluded) != (
            other.host, other.port, other.strip, other.excluded,
        )

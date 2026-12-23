"""Colour work for ambient lighting: from mpv's samples to LED levels.

Everything in between is linear light. A picture's pixels are gamma encoded,
and averaging them that way comes out too dark and too grey; LEDs, for their
part, put out light in proportion to the level they're sent.
"""

import math
from dataclasses import dataclass
from typing import Any, Self

type Linear = tuple[float, float, float]

BLACK: Linear = (0.0, 0.0, 0.0)
MAX_LEVEL = 255

# Rec. 709 luma weights: how much each channel adds to perceived brightness.
_LUMA = (0.2126, 0.7152, 0.0722)


def _decode(level: int) -> float:
    encoded = level / MAX_LEVEL
    return encoded / 12.92 if encoded <= 0.04045 else ((encoded + 0.055) / 1.055) ** 2.4


_SRGB_TO_LINEAR = tuple(_decode(level) for level in range(MAX_LEVEL + 1))


def _mean(colors: tuple[Linear, ...]) -> Linear:
    red, green, blue = (math.fsum(channel) / len(colors) for channel in zip(*colors))
    return red, green, blue


@dataclass(frozen=True, slots=True)
class Frame:
    """One sample of the picture, reduced to a colour per column."""

    columns: tuple[Linear, ...]

    @classmethod
    def parse(cls, payload: Any) -> Self | None:
        """Read what the mpv sampler publishes: `{w, h, rgb}`, with `rgb` the
        grid's sRGB pixels in row order, hex encoded. None if it isn't that."""
        try:
            width, height = int(payload["w"]), int(payload["h"])
            pixels = bytes.fromhex(payload["rgb"])
        except (KeyError, TypeError, ValueError):
            return None
        if width <= 0 or height <= 0 or len(pixels) != width * height * 3:
            return None
        row = width * 3
        columns = tuple(
            tuple(
                math.fsum(_SRGB_TO_LINEAR[level] for level in pixels[offset::row]) / height
                for offset in range(column * 3, column * 3 + 3)
            )
            for column in range(width)
        )
        return cls(columns)

    def span(self, start: float, end: float) -> Linear:
        """Mean colour of the slice of picture between two horizontal
        fractions, 0 being the left edge and 1 the right."""
        width = len(self.columns)
        first = min(max(math.floor(start * width), 0), width - 1)
        last = min(max(math.ceil(end * width), first + 1), width)
        return _mean(self.columns[first:last])


def grade(color: Linear, *, brightness: float, saturation: float) -> Linear:
    """Apply the user's saturation and brightness, keeping the result showable."""
    luma = sum(weight * channel for weight, channel in zip(_LUMA, color))
    red, green, blue = (
        max(0.0, luma + (channel - luma) * saturation) * brightness for channel in color
    )
    # Past full scale, dim the whole colour rather than clip one channel and
    # shift its hue.
    peak = max(red, green, blue, 1.0)
    return red / peak, green / peak, blue / peak


def blend(current: Linear, target: Linear, amount: float) -> Linear:
    red, green, blue = (c + (t - c) * amount for c, t in zip(current, target))
    return red, green, blue

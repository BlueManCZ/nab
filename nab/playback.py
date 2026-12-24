from dataclasses import dataclass, replace
from typing import Any, Self

from nab.config import load_config, save_config

# Volume mpv starts at the first time Nab runs, before the user has touched
# the slider. On the 0-100 scale mpv uses by default.
DEFAULT_VOLUME = 80.0
DEFAULT_AUTOPLAY_NEXT = True
DEFAULT_CROP_BLACK_BARS = True


@dataclass(slots=True)
class PlaybackConfig:
    """Playback preferences persisted in config.toml's [playback] table.

    Example:

        [playback]
        volume = 65.0
        autoplay_next = false
        crop_black_bars = false
    """

    volume: float | None = None
    # Whether the next episode starts when one plays out. Unset means yes.
    autoplay_next: bool | None = None
    # Whether black bars that are part of the video are cropped. Unset means yes.
    crop_black_bars: bool | None = None

    @classmethod
    def load(cls) -> Self:
        data = load_config()
        playback = data.get("playback") or {}
        volume = playback.get("volume")
        autoplay_next = playback.get("autoplay_next")
        crop_black_bars = playback.get("crop_black_bars")
        return cls(
            volume=float(volume) if isinstance(volume, (int, float)) else None,
            autoplay_next=autoplay_next if isinstance(autoplay_next, bool) else None,
            crop_black_bars=crop_black_bars if isinstance(crop_black_bars, bool) else None,
        )

    @classmethod
    def update(cls, **changes: Any) -> Self:
        """Persist `changes`, leaving every other preference as it was saved.

        The window and the preferences dialog both write here. Starting from
        a fresh read keeps one from writing back what it loaded before the
        other's change.
        """
        config = replace(cls.load(), **changes)
        config.save()
        return config

    def save(self) -> None:
        data = load_config()
        playback = data.setdefault("playback", {})
        for name in self.__slots__:
            value = getattr(self, name)
            if value is not None:
                playback[name] = value
            else:
                playback.pop(name, None)
        if not playback:
            data.pop("playback", None)
        save_config(data)

    @property
    def effective_volume(self) -> float:
        if self.volume is not None and self.volume >= 0:
            return self.volume
        return DEFAULT_VOLUME

    @property
    def effective_autoplay_next(self) -> bool:
        return DEFAULT_AUTOPLAY_NEXT if self.autoplay_next is None else self.autoplay_next

    @property
    def effective_crop_black_bars(self) -> bool:
        return DEFAULT_CROP_BLACK_BARS if self.crop_black_bars is None else self.crop_black_bars

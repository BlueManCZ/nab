from dataclasses import dataclass, field
from typing import Self

from nab.config import load_config, save_config
from nab.search.providers import PROVIDERS, Provider

_TABLE = "search"


@dataclass(slots=True)
class SearchConfig:
    """Torrent search preferences, config.toml's [search] table.

    Search is opt-in: no provider is asked until it's named here, and one
    added in a later version stays off as well. Example:

        [search]
        enabled = ["knaben"]
    """

    # Provider ids to ask. Naming none leaves search off.
    enabled: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> Self:
        enabled = (load_config().get(_TABLE) or {}).get("enabled")
        return cls(
            enabled=[str(i) for i in enabled] if isinstance(enabled, list) else [],
        )

    def save(self) -> None:
        data = load_config()
        if self.enabled:
            data[_TABLE] = {"enabled": sorted(set(self.enabled))}
        else:
            data.pop(_TABLE, None)
        save_config(data)

    def set_enabled(self, provider: Provider, enabled: bool) -> None:
        self.enabled = [i for i in self.enabled if i != provider.id]
        if enabled:
            self.enabled.append(provider.id)

    def is_enabled(self, provider: Provider) -> bool:
        return provider.id in self.enabled

    @property
    def providers(self) -> list[Provider]:
        """The providers to ask, in their listed order."""
        return [p for p in PROVIDERS if self.is_enabled(p)]

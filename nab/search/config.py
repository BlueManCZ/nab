from dataclasses import dataclass, field
from typing import Self

from nab.config import load_config, save_config
from nab.search.providers import PROVIDERS, Provider

_TABLE = "search"


@dataclass(slots=True)
class SearchConfig:
    """Torrent search preferences, config.toml's [search] table.

    Providers are on unless named here, so one added in a later version
    reaches everyone who never touched the setting. Example:

        [search]
        disabled = ["piratebay"]
    """

    # Provider ids not to ask. Naming all of them switches search off.
    disabled: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> Self:
        disabled = (load_config().get(_TABLE) or {}).get("disabled")
        return cls(
            disabled=[str(i) for i in disabled] if isinstance(disabled, list) else [],
        )

    def save(self) -> None:
        data = load_config()
        table = data.setdefault(_TABLE, {})
        if self.disabled:
            table["disabled"] = sorted(set(self.disabled))
        else:
            table.pop("disabled", None)
        if not table:
            data.pop(_TABLE, None)
        save_config(data)

    def set_enabled(self, provider: Provider, enabled: bool) -> None:
        self.disabled = [i for i in self.disabled if i != provider.id]
        if not enabled:
            self.disabled.append(provider.id)

    def is_enabled(self, provider: Provider) -> bool:
        return provider.id not in self.disabled

    @property
    def providers(self) -> list[Provider]:
        """The providers to ask, in their listed order."""
        return [p for p in PROVIDERS if self.is_enabled(p)]

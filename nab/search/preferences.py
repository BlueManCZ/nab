"""The Search page of the preferences window."""

from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from nab.search.config import SearchConfig  # noqa: E402
from nab.search.providers import PROVIDERS, Provider  # noqa: E402


class SearchPreferencesPage(Adw.PreferencesPage):
    __gtype_name__ = "NabSearchPreferencesPage"

    def __init__(self, *, on_changed: Callable[[], None] | None = None) -> None:
        super().__init__(name="search", title="Search", icon_name="system-search-symbolic")
        self._on_changed = on_changed
        self._config = SearchConfig.load()

        group = Adw.PreferencesGroup(
            title="Torrent search",
            description="Off until you turn on an indexer. Words typed into the bar "
                        "are then sent to it to look for video torrents, and it can "
                        "see your IP address. Make sure you have the right to access "
                        "what you download.",
        )
        self.add(group)
        for provider in PROVIDERS:
            row = Adw.SwitchRow(title=provider.name, subtitle=provider.description)
            # Set the state before connecting so the initial sync doesn't save.
            row.set_active(self._config.is_enabled(provider))
            row.connect("notify::active", self._on_toggled, provider)
            group.add(row)

    def _on_toggled(self, row: Adw.SwitchRow, _pspec, provider: Provider) -> None:
        self._config.set_enabled(provider, row.get_active())
        self._config.save()
        if self._on_changed is not None:
            self._on_changed()

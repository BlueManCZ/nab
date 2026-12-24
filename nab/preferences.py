import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from nab import artwork
from nab.ambient.preferences import AmbientPreferencesPage
from nab.gtkutil import log_dialog_error
from nab.playback import DEFAULT_AUTOPLAY_NEXT, DEFAULT_CROP_BLACK_BARS, PlaybackConfig
from nab.search.preferences import SearchPreferencesPage
from nab.torrent.config import (
    DEFAULT_DOWNLOAD_AHEAD,
    DEFAULT_METADATA_TIMEOUT,
    TorrentConfig,
    default_cache_dir,
)


class NabPreferencesWindow(Adw.PreferencesWindow):
    __gtype_name__ = "NabPreferencesWindow"

    def __init__(
        self, *, artwork_changed=None, ambient_changed=None, search_changed=None,
        crop_changed=None, **kwargs
    ):
        super().__init__(**kwargs)
        self.set_title("Preferences")
        self.set_default_size(480, -1)

        self._artwork_changed = artwork_changed
        self._crop_changed = crop_changed
        self._artwork_generation = 0
        self._torrent_config = TorrentConfig.load()
        self._build_playback_page()
        self._build_torrent_page()
        self.add(SearchPreferencesPage(on_changed=search_changed))
        page = Adw.PreferencesPage(name="artwork", title="Artwork", icon_name="image-x-generic-symbolic")
        self.add(page)
        group = Adw.PreferencesGroup(
            title="Movie and TV posters",
            description="Optional. Sends title searches to TMDB and caches posters and title details for offline use.",
        )
        page.add(group)
        row = Adw.PasswordEntryRow(title="TMDB API Read Access Token")
        row.set_text(artwork.settings().get("token", ""))
        row.set_show_apply_button(True)
        row.connect("apply", self._on_artwork_apply)
        group.add(row)
        self._artwork_status = Adw.ActionRow(
            title="Poster connection",
            subtitle=("Token saved. Press Test connection to check TMDB."
                      if row.get_text() else "Add a token above and press Apply to enable posters."),
        )
        test = Gtk.Button(label="Test connection", valign=Gtk.Align.CENTER)
        test.connect("clicked", lambda _button: self._on_artwork_apply(row))
        self._artwork_status.add_suffix(test)
        group.add(self._artwork_status)
        link = Adw.ActionRow(title="Get a TMDB token", subtitle="Create a free account and open API settings")
        button = Gtk.LinkButton(uri="https://www.themoviedb.org/settings/api", label="Open TMDB")
        button.set_valign(Gtk.Align.CENTER)
        link.add_suffix(button)
        group.add(link)
        self.add(AmbientPreferencesPage(on_changed=ambient_changed))

    def _on_artwork_apply(self, row) -> None:
        self._artwork_generation += 1
        generation = self._artwork_generation
        token = row.get_text().strip()
        try:
            artwork.configure(token)
        except OSError:
            self._artwork_status.set_subtitle("Could not save the token. Check configuration file permissions.")
            return
        if not token:
            self._artwork_status.set_subtitle("Online poster lookup disabled. Cached posters are still available.")
            if self._artwork_changed:
                self._artwork_changed()
            return
        self._artwork_status.set_subtitle("Token saved. Connecting to TMDB…")

        def finish(message, success):
            if generation != self._artwork_generation:
                return False
            self._artwork_status.set_subtitle(message)
            self.add_toast(Adw.Toast(title="TMDB connected" if success else "TMDB connection failed"))
            if success and self._artwork_changed:
                self._artwork_changed()
            return False

        def work():
            try:
                artwork.search("Dune", "movie", token)
            except (OSError, ValueError, TypeError) as exc:
                GLib.idle_add(finish, artwork.error_message(exc), False)
            else:
                GLib.idle_add(
                    finish,
                    "Connected to TMDB. Library posters are refreshing. "
                    "Hover over an unchanged card for its status, or use Change match….",
                    True,
                )
        threading.Thread(target=work, daemon=True).start()

    def _build_playback_page(self) -> None:
        page = Adw.PreferencesPage(
            title="Playback", icon_name="media-playback-start-symbolic"
        )
        self.add(page)

        group = Adw.PreferencesGroup(title="Series")
        page.add(group)

        row = Adw.SwitchRow(
            title="Play next episode automatically",
            subtitle="When an episode plays to its end, start the one after it",
        )
        # Set the state before connecting so the initial sync doesn't save.
        row.set_active(PlaybackConfig.load().effective_autoplay_next)
        row.connect("notify::active", self._on_autoplay_next_toggled)
        group.add(row)

        group = Adw.PreferencesGroup(title="Picture")
        page.add(group)

        row = Adw.SwitchRow(
            title="Crop black bars",
            subtitle="Show the picture larger when the bars are part of the video",
        )
        row.set_active(PlaybackConfig.load().effective_crop_black_bars)
        row.connect("notify::active", self._on_crop_toggled)
        group.add(row)

    def _on_autoplay_next_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        active = row.get_active()
        # Persist None at the default so a future default change still
        # reaches users who never touched this.
        PlaybackConfig.update(
            autoplay_next=None if active == DEFAULT_AUTOPLAY_NEXT else active
        )

    def _on_crop_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        active = row.get_active()
        PlaybackConfig.update(
            crop_black_bars=None if active == DEFAULT_CROP_BLACK_BARS else active
        )
        if self._crop_changed:
            self._crop_changed()

    def _build_torrent_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Torrents")
        page.set_icon_name("folder-download-symbolic")
        self.add(page)

        group = Adw.PreferencesGroup()
        group.set_title("Storage")
        page.add(group)

        self._cache_row = Adw.ActionRow()
        self._cache_row.set_title("Cache directory")
        self._cache_row.set_subtitle(str(self._torrent_config.effective_cache_dir))
        self._cache_row.set_subtitle_lines(1)

        browse_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        browse_btn.set_valign(Gtk.Align.CENTER)
        browse_btn.set_tooltip_text("Choose directory")
        browse_btn.connect("clicked", self._on_browse)
        self._cache_row.add_suffix(browse_btn)

        reset_btn = Gtk.Button.new_from_icon_name("edit-undo-symbolic")
        reset_btn.set_valign(Gtk.Align.CENTER)
        reset_btn.set_tooltip_text("Reset to default")
        reset_btn.connect("clicked", self._on_reset)
        self._cache_row.add_suffix(reset_btn)

        group.add(self._cache_row)

        network = Adw.PreferencesGroup()
        network.set_title("Network")
        page.add(network)

        self._timeout_row = Adw.SpinRow.new_with_range(30, 600, 10)
        self._timeout_row.set_title("Metadata timeout")
        self._timeout_row.set_subtitle(
            "Seconds to wait for a magnet's metadata before giving up"
        )
        self._timeout_row.set_digits(0)
        # Set the value before connecting so the initial sync doesn't save.
        self._timeout_row.set_value(self._torrent_config.effective_metadata_timeout)
        self._timeout_row.connect("notify::value", self._on_timeout_changed)
        network.add(self._timeout_row)

        downloads = Adw.PreferencesGroup()
        downloads.set_title("Downloads")
        page.add(downloads)

        self._ahead_row = Adw.SpinRow.new_with_range(0, 10, 1)
        self._ahead_row.set_title("Download ahead")
        self._ahead_row.set_subtitle(
            "Upcoming episodes to download in the background while watching "
            "(0 to disable)"
        )
        self._ahead_row.set_digits(0)
        # Set the value before connecting so the initial sync doesn't save.
        self._ahead_row.set_value(self._torrent_config.effective_download_ahead)
        self._ahead_row.connect("notify::value", self._on_ahead_changed)
        downloads.add(self._ahead_row)

    def _on_browse(self, _button: Gtk.Button) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title("Choose torrent cache directory")
        dialog.select_folder(self, None, self._on_folder_chosen)

    def _on_folder_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            gfile = dialog.select_folder_finish(result)
        except GLib.Error as exc:
            log_dialog_error(exc, "folder dialog")
            return
        path = gfile.get_path() if gfile else None
        if path:
            self._torrent_config.cache_dir = path
            self._torrent_config.save()
            self._cache_row.set_subtitle(path)

    def _on_reset(self, _button: Gtk.Button) -> None:
        self._torrent_config.cache_dir = None
        self._torrent_config.save()
        self._cache_row.set_subtitle(str(default_cache_dir()))

    def _on_timeout_changed(self, row: "Adw.SpinRow", _pspec) -> None:
        value = int(row.get_value())
        # Persist None when it matches the default so future default bumps
        # still reach users who never customised this.
        self._torrent_config.metadata_timeout = (
            None if value == DEFAULT_METADATA_TIMEOUT else value
        )
        self._torrent_config.save()

    def _on_ahead_changed(self, row: "Adw.SpinRow", _pspec) -> None:
        value = int(row.get_value())
        # Persist None at the default so a future default bump still reaches
        # users who never touched this.
        self._torrent_config.download_ahead = (
            None if value == DEFAULT_DOWNLOAD_AHEAD else value
        )
        self._torrent_config.save()

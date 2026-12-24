import logging
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from nab import MEDIA_EXTENSIONS, shortcuts
from nab.ambient import AmbientConfig, AmbientLight
from nab.crop import BarCropper
from nab.gtkutil import input_for, log_dialog_error, plain_toast
from nab.history import HistoryDatabase
from nab.history.model import HistoryEntry
from nab.history.progress import PlaybackProgress
from nab.history.sidebar import HistorySidebar
from nab.library.store import LibraryStore
from nab.library.view import LibraryView
from nab.media import from_mpv
from nab.nowplaying import BackgroundDownloadBar, NowPlayingBar
from nab.playback import PlaybackConfig
from nab.player import Player
from nab.playlist import OpenRequest, Playlist, source_entry
from nab.resolver import ResolvedSource, resolve
from nab.resolver.source import (
    TORRENT_FILE_SUFFIX,
    SourceType,
    classify,
    is_magnet_uri,
    join_torrent_fragment,
    split_torrent_fragment,
    torrent_for_cache_path,
)
from nab.search import Provider, SearchConfig, SearchResult, SeasonPick, is_query
from nab.search.view import SearchView
from nab.series.nav import SeriesNavigator
from nab.subtitles import SubtitlesConfig
from nab.subtitles.panel import SubtitlePanel
from nab.torrent.config import TorrentConfig
from nab.torrent.model import TorrentInfo

log = logging.getLogger(__name__)

# How often to persist the current playback position to history.
_POSITION_SAVE_INTERVAL = 5
# How often to refresh the live torrent stats on the now-playing strip.
_TORRENT_STATS_INTERVAL = 1
# Debounce window for persisting the volume; the slider fires continuously
# while dragged, so we coalesce writes to config.toml.
_VOLUME_SAVE_DELAY_MS = 500
# How many of a season's torrents to ask the swarm about at once.
_GATHERING = threading.BoundedSemaphore(4)
_OMNIBOX_WIDTH = 640
_SOURCE_HINT = "Paste a URL, magnet, .torrent, or file path…"
_SEARCH_HINT = "Search for a film or show, or paste a URL, magnet or file path…"


def _format_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _volume_icon(volume: float) -> str:
    level = "muted" if volume <= 0 else "low" if volume < 34 else "medium" if volume < 67 else "high"
    return f"audio-volume-{level}-symbolic"


def _torrent_cache_dir() -> Path | None:
    """Where finished torrent files live, or None without libtorrent."""
    from nab.torrent import is_available
    if not is_available():
        return None
    from nab.torrent.config import TorrentConfig
    return TorrentConfig.load().effective_cache_dir


def _search_providers() -> list[Provider]:
    """The indexers a search would ask; none when its results couldn't play."""
    from nab.torrent import is_available
    return SearchConfig.load().providers if is_available() else []


def _engine_status():
    """Live torrent stats from the shared engine, or None when unavailable."""
    from nab.torrent import is_available
    if not is_available():
        return None
    from nab.torrent.engine import engine_status
    return engine_status()


def _engine_background_status():
    """What the shared engine is finishing in the background, or None."""
    from nab.torrent import is_available
    if not is_available():
        return None
    from nab.torrent.engine import engine_background_status
    return engine_background_status()


class _UpdateGuard:
    """Reentrancy flag for code-driven `Gtk.Adjustment` changes.

    A `Gtk.Adjustment` fires `value-changed` whether we push mpv's value in or
    the user drags the widget. Wrap our own writes in `with guard:` so the
    `value-changed` handler can skip them (`if guard: return`) and only forward
    genuine user input back to mpv.
    """

    def __init__(self) -> None:
        self._active = False

    def __bool__(self) -> bool:
        return self._active

    def __enter__(self) -> None:
        self._active = True

    def __exit__(self, *_exc) -> bool:
        self._active = False
        return False


class NabWindow(Adw.ApplicationWindow):
    __gtype_name__ = "NabWindow"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_default_size(1180, 760)
        self.set_title("Nab")

        self.history = HistoryDatabase()
        self.library_store = LibraryStore(self.history.path)
        self.history_sidebar = HistorySidebar(
            self.history,
            on_activate=self._on_history_activate,
            on_remove=self._forget_entry,
        )
        self.player: Player | None = None
        self._current_entry_id: int | None = None
        self._current_source: ResolvedSource | None = None
        # What the dock is about, as (input, name): the nab in flight, else
        # what's playing. None while it's folded away.
        self._docked: tuple[str, str] | None = None
        # How far the file behind _current_entry_id has got, as history sees it.
        self._progress = PlaybackProgress()
        self._is_paused: bool = True
        self._seek_guard = _UpdateGuard()
        self._volume_guard = _UpdateGuard()
        self._save_position_source: int | None = None
        self._torrent_stats_source: int | None = None
        self._background_download_source: int | None = None
        self._download_requests: set[str] = set()
        self._downloads_closing = False
        # Bumped by every nab, so a finished stream release can tell whether
        # the download strip is still its to update.
        self._torrent_epoch = 0
        self._download_reaping = False
        self._volume_save_source: int | None = None
        # mpv is started on demand (and re-started after the user closes its
        # window). _pending_source holds what to play once a freshly-spawned
        # mpv is ready; _mpv_starting guards against spawning two at once.
        self._pending_source: ResolvedSource | None = None
        self._mpv_starting: bool = False
        # mpv's playlist holds the episodes around the one playing, and mpv
        # asks before it opens any of them (see _on_open_request).
        self.playlist = Playlist()
        # True while something the user nabbed is still being resolved
        # (see _set_resolving).
        self._nabbing = False
        # Episodes in other torrents already asked for behind the current one,
        # so that stopping their download isn't undone (see _download_ahead).
        self._asked_ahead: set[str] = set()

        self.series_nav = SeriesNavigator(
            play_input=self.play_input,
            save_position=self._save_position_now,
            on_change=self._on_series_changed,
            run_around=lambda input: self.library.run_around(input),
        )
        self.subtitle_panel = SubtitlePanel(
            SubtitlesConfig.load(),
            get_player=lambda: self.player,
            show_toast=self._show_toast,
        )
        self.background_download = BackgroundDownloadBar(
            on_cancel=self._cancel_background_download
        )
        self.ambient = AmbientLight(AmbientConfig.load())
        self.bar_cropper = BarCropper(PlaybackConfig.load().effective_crop_black_bars)
        self.search_view = SearchView(
            play=self._play_search_result,
            download=self._download_search_result,
            play_season=self._play_season,
            download_season=self._download_season,
            submit=self._submit_input,
            providers=_search_providers,
        )

        for name, handler in (
            ("open-file", self._on_open_file),
            ("focus-input", self._on_focus_input),
            ("show-history", self._on_show_history),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)
        self.set_help_overlay(shortcuts.build_window())

        self._build_ui()
        # No mpv yet — its window only opens once there's something to play.

        self.connect("close-request", self._on_close_request)
        self.history_sidebar.refresh()
        self.library.refresh()
        self.library.backfill_async()
        self._library_download_source = GLib.timeout_add_seconds(
            _TORRENT_STATS_INTERVAL, self._library_download_tick
        )

    # ---------------------------------------------------------------- UI build

    def _build_ui(self) -> None:
        # Sidebar = history. Content = main area.
        self.split = Adw.OverlaySplitView()
        self.split.set_show_sidebar(False)
        self.split.set_min_sidebar_width(320)
        self.split.set_max_sidebar_width(380)
        self.split.set_sidebar(self.history_sidebar.widget)
        self.history_sidebar.close_button.connect(
            "clicked", lambda _b: self.split.set_show_sidebar(False)
        )
        self.split.connect("notify::show-sidebar", self._on_history_visibility_changed)
        # Toasts overlay the content area (not the sidebar), so the overlay
        # wraps the content rather than the whole split.
        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(self._build_content())
        self.split.set_content(self._toast_overlay)
        # Files and links dragged in from other apps.
        drop = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY)
        drop.set_gtypes([Gdk.FileList, GObject.TYPE_STRING])
        drop.connect("drop", self._on_drop)
        self.split.add_controller(drop)
        self.split.add_css_class("nab-drop")
        self.set_content(self.split)
        breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 860sp"))
        breakpoint.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(breakpoint)

        self.split.bind_property(
            "show-sidebar",
            self.toggle_sidebar_button,
            "active",
            GObject.BindingFlags.BIDIRECTIONAL,
        )

    def _build_content(self) -> Gtk.Widget:
        # The library is a navigation view whose root page carries the input
        # header; the playback dock sits beneath it all, so playback stays in
        # reach on every page, and folds away when nothing's on.
        self.library = LibraryView(
            self.history,
            self.library_store,
            header=self._build_header(),
            play=self._play_from_library,
            add_toast=self._toast_overlay.add_toast,
            cache_dir=_torrent_cache_dir,
            download=self._request_download,
        )
        self.now_playing = NowPlayingBar(
            seek=self._build_seek_row(),
            transport=self._build_transport(),
            tools=self._build_tools(),
            on_open=self._on_now_playing_open,
        )
        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bottom.append(self.background_download.widget)
        bottom.append(self.now_playing.widget)

        toolbar = Adw.ToolbarView()
        toolbar.set_content(self.library.widget)
        toolbar.add_bottom_bar(bottom)
        return toolbar

    def _build_header(self) -> Gtk.Widget:
        header = Adw.HeaderBar()
        header.add_css_class("flat")

        self.toggle_sidebar_button = Gtk.ToggleButton()
        self.toggle_sidebar_button.set_icon_name("document-open-recent-symbolic")
        self.toggle_sidebar_button.set_tooltip_text("Show watch history")
        header.pack_start(self.toggle_sidebar_button)

        self.open_file_button = Gtk.Button(action_name="win.open-file")
        self.open_file_button.set_icon_name("document-open-symbolic")
        self.open_file_button.set_tooltip_text("Open local file…")
        header.pack_start(self.open_file_button)

        self.input_entry = Gtk.Entry()
        self.input_entry.add_css_class("nab-omnibox")
        self.reload_search()
        self.input_entry.set_hexpand(True)
        self.input_entry.connect("activate", self._on_input_activate)
        self.input_entry.connect("changed", self._on_input_changed)
        self.input_entry.connect("icon-press", lambda entry, _pos: self._on_input_activate(entry))

        title = Adw.Clamp(maximum_size=_OMNIBOX_WIDTH, child=self.input_entry)
        title.set_hexpand(True)
        header.set_title_widget(title)

        download = Gtk.Button(icon_name="folder-download-symbolic")
        download.set_tooltip_text("Download the entered torrent in the background")
        download.connect("clicked", lambda _b: self._request_download(
            self.input_entry.get_text().strip()
        ))
        header.pack_end(download)

        # Hamburger menu
        menu_button = Gtk.MenuButton()
        menu_button.set_icon_name("open-menu-symbolic")
        menu = Gio.Menu()
        menu.append("Preferences", "app.preferences")
        menu.append("Keyboard Shortcuts", "win.show-help-overlay")
        menu.append("Report a Bug", "app.report-bug")
        menu.append("About Nab", "app.about")
        menu_button.set_menu_model(menu)
        header.pack_end(menu_button)

        return header

    def _build_seek_row(self) -> Gtk.Widget:
        self.position_label = Gtk.Label(label="--:--", xalign=1.0)
        self.duration_label = Gtk.Label(label="--:--", xalign=0.0)
        for label in (self.position_label, self.duration_label):
            label.add_css_class("nab-time")
            label.add_css_class("numeric")

        self.seek_adjustment = Gtk.Adjustment(lower=0, upper=1, value=0)
        self.seek_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.seek_adjustment)
        self.seek_scale.add_css_class("nab-slider")
        self.seek_scale.set_draw_value(False)
        self.seek_scale.set_hexpand(True)
        self.seek_scale.set_sensitive(False)
        # This fires whether we push mpv's position in or the user drags the
        # slider; `self._seek_guard` lets the handler tell the two apart (see
        # _UpdateGuard) so only genuine user seeks are forwarded back to mpv.
        self.seek_adjustment.connect("value-changed", self._on_seek_value_changed)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.append(self.position_label)
        row.append(self.seek_scale)
        row.append(self.duration_label)
        return row

    def _build_transport(self) -> Gtk.Widget:
        self.play_pause_button = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        self.play_pause_button.add_css_class("nab-play")
        self.play_pause_button.connect("clicked", self._on_play_pause_clicked)
        self.play_pause_button.set_sensitive(False)

        # Series prev/next flank it; hidden until a series is detected.
        transport = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        transport.set_valign(Gtk.Align.CENTER)
        transport.append(self.series_nav.prev_button)
        transport.append(self.play_pause_button)
        transport.append(self.series_nav.next_button)
        return transport

    def _build_tools(self) -> list[Gtk.Widget]:
        self.volume_adjustment = Gtk.Adjustment(
            lower=0,
            upper=100,
            value=PlaybackConfig.load().effective_volume,
            step_increment=5,
        )
        self.volume_icon = Gtk.Image.new_from_icon_name(
            _volume_icon(self.volume_adjustment.get_value())
        )
        self.volume_icon.set_margin_start(6)
        self.volume_adjustment.connect(
            "value-changed",
            lambda adj: self.volume_icon.set_from_icon_name(_volume_icon(adj.get_value())),
        )
        self.volume_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.volume_adjustment)
        self.volume_scale.add_css_class("nab-slider")
        self.volume_scale.set_draw_value(False)
        self.volume_scale.set_size_request(100, -1)
        self.volume_scale.set_valign(Gtk.Align.CENTER)
        self.volume_scale.connect("value-changed", self._on_volume_changed)

        return [
            # Subtitle re-fetch button + spinner, and the episode picker: both
            # hidden until relevant.
            *self.subtitle_panel.bar_widgets,
            self.series_nav.menu_button,
            self.volume_icon,
            self.volume_scale,
        ]

    # ----------------------------------------------------------- mpv lifecycle

    def _start_mpv_async(self) -> None:
        def worker():
            player: Player | None = None
            try:
                player = Player()
                # Subscribe to the properties we drive UI off of. mpv fires
                # these on its IPC thread, so each observer marshals onto the
                # GTK main loop (see _observe_main). pause maps None->False;
                # the rest skip None updates.
                self._observe_main(player, "time-pos", self._apply_time_pos, float)
                self._observe_main(player, "duration", self._apply_duration, float)
                self._observe_main(player, "pause", self._apply_pause, bool, skip_none=False)
                self._observe_main(player, "media-title", self._apply_media_title, str)
                self._observe_main(player, "volume", self._apply_volume, float)
                self._observe_main(player, "eof-reached", self._apply_eof_reached, bool)
                player.on_event("start-file", lambda _data: GLib.idle_add(self._on_file_starting))
                player.on_event("end-file", self._on_end_file)
                for event in ("file-loaded", "video-reconfig", "audio-reconfig"):
                    player.on_event(event, lambda _data, p=player: self._capture_media_info(p))
                player.on_event("file-loaded", lambda _data: self.bar_cropper.on_file_loaded())
                # The user may close mpv's window at any time; the socket dies
                # and we treat it as Stop. Bind to *this* player so a late
                # signal from an old session can't tear down a newer one.
                player.on_disconnect(lambda: GLib.idle_add(self._on_mpv_disconnected, player))
                # Initial volume
                player.set_property("volume", self.volume_adjustment.get_value())
                self.ambient.attach(player)
                # mpv asks on its IPC thread, about this player's playlist.
                self.playlist.attach(
                    player,
                    lambda entry, p=player: GLib.idle_add(self._on_open_request, p, entry),
                )
                self.player = player
                GLib.idle_add(self._on_mpv_ready)
            except Exception as exc:
                log.exception("failed to start mpv")
                if player is not None:
                    player.close()
                GLib.idle_add(self._on_mpv_failed, str(exc))

        threading.Thread(target=worker, name="mpv-startup", daemon=True).start()

    def _on_mpv_ready(self) -> bool:
        self._mpv_starting = False
        log.info("mpv ready")
        if self._pending_source is not None:
            source = self._pending_source
            self._pending_source = None
            self._loadfile_now(source)
        return False

    def queue_initial_play(self, text: str) -> None:
        """Play an input handed in at launch (file manager, CLI arg, magnet…).

        mpv is started on demand by the resolve→playback path, so we can just
        play; there's no player to wait for.
        """
        self.play_input(text)

    def reload_ambient(self) -> None:
        """Pick up ambient lighting preferences that were just saved."""
        self.ambient.configure(AmbientConfig.load())

    def reload_crop(self) -> None:
        """Pick up the black bar preference that was just saved."""
        self.bar_cropper.configure(PlaybackConfig.load().effective_crop_black_bars)

    def reload_search(self) -> None:
        """Have the input bar offer search only while there's an indexer to ask."""
        self.input_entry.set_placeholder_text(
            _SEARCH_HINT if _search_providers() else _SOURCE_HINT
        )

    def _on_mpv_failed(self, msg: str) -> bool:
        self._mpv_starting = False
        self._pending_source = None
        self.now_playing.show("Couldn't start mpv", msg)
        self._show_toast(f"Couldn't start mpv: {msg}", timeout=6)
        self._release_torrent()
        return False

    def _on_mpv_disconnected(self, player: Player) -> bool:
        """The mpv window was closed (or mpv crashed): treat it as Stop.

        Persist where we were, drop the dead player, and reset transport.
        The next play spawns a fresh mpv window via `_begin_playback`.
        """
        if player is not self.player:
            # A newer mpv session already replaced this one — stale signal.
            return False
        log.info("mpv window closed — stopping playback")
        self._save_position_now()
        self._release_torrent()
        self._teardown_mpv()
        self._enter_stopped_state()
        return False

    def _teardown_mpv(self) -> None:
        """Drop the current player. Safe when mpv is already gone."""
        self.ambient.detach()
        self.bar_cropper.stop()
        self.playlist.detach()
        if self.player is not None:
            self.player.close()
            self.player = None

    def _enter_stopped_state(self) -> None:
        """Reset transport UI to 'nothing playing' after a Stop."""
        if self._save_position_source is not None:
            GLib.source_remove(self._save_position_source)
            self._save_position_source = None
        self._stop_torrent_stats()
        self._current_entry_id = None
        self._progress = PlaybackProgress()
        self._is_paused = True
        self._update_play_pause_icon()
        self.play_pause_button.set_sensitive(False)
        self.seek_scale.set_sensitive(False)
        with self._seek_guard:
            self.seek_adjustment.set_value(0)
        self.position_label.set_text("--:--")
        self.duration_label.set_text("--:--")
        self.set_title("Nab")
        self._docked = None
        self.now_playing.hide()
        # The last position just landed in history; show it on the shelf.
        self.library.set_current(None)
        self.history_sidebar.set_current(None)

    def shutdown_player(self) -> None:
        if self._save_position_source is not None:
            GLib.source_remove(self._save_position_source)
            self._save_position_source = None
        if self._volume_save_source is not None:
            GLib.source_remove(self._volume_save_source)
            self._volume_save_source = None
            self._save_volume_now(self.volume_adjustment.get_value())
        self._downloads_closing = True
        if self._library_download_source is not None:
            GLib.source_remove(self._library_download_source)
            self._library_download_source = None
        self._stop_torrent_stats()
        self._stop_background_download_watch()
        # The lights are put back on a thread of their own; hold on for it, or
        # exiting would leave them showing the last scene.
        self.ambient.detach(wait=True)
        # Ask mpv to quit, then drop it. _teardown_mpv nulls self.player, so
        # the disconnect this provokes is recognised as stale and ignored.
        if self.player is not None:
            self.player.quit()
        self._teardown_mpv()
        self._teardown_torrent()

    def _teardown_torrent(self) -> None:
        """Tear the whole torrent engine down (app exit).

        No-op when libtorrent isn't installed — which is also why the engine
        import is guarded.
        """
        from nab.torrent import is_available
        if not is_available():
            return
        from nab.torrent.engine import shutdown_engine
        shutdown_engine()

    def _release_torrent(self) -> None:
        """End the torrent stream, leaving its queue to finish in the background.

        Stopping the stream waits on its HTTP server and, for a torrent still
        being opened, on libtorrent — so it happens on a worker.
        """
        from nab.torrent import is_available
        if not is_available():
            return
        from nab.torrent.engine import stream_releaser
        release = stream_releaser()
        epoch = self._torrent_epoch

        def worker():
            release()
            GLib.idle_add(self._on_torrent_released, epoch)

        threading.Thread(target=worker, name="torrent-release", daemon=True).start()

    def _on_torrent_released(self, epoch: int) -> bool:
        # A nab started since then has the strip, and may be changing torrents.
        if epoch == self._torrent_epoch and not self._downloads_closing:
            self._sync_background_download()
        return False

    def _on_close_request(self, _w) -> bool:
        self.shutdown_player()
        return False

    # ------------------------------------------------------------- input flow

    def play_input(self, text: str, *, title: str | None = None) -> None:
        """Resolve and play `text`; `title` names it until the resolver can."""
        self._resolve_async(text, title=title)

    def _on_focus_input(self, _action, _param) -> None:
        """Put the cursor in the input bar, whichever page is open."""
        if self.library.is_showing(self.search_view.page):
            self.search_view.focus_entry()
            return
        self.library.show_root()
        self.input_entry.grab_focus()

    def _on_show_history(self, _action, _param) -> None:
        self.split.set_show_sidebar(not self.split.get_show_sidebar())

    def _on_drop(self, _target, value: Gdk.FileList | str, _x: float, _y: float) -> bool:
        """Play what was dropped on the window. False turns the drop down."""
        if self._nabbing:
            return False
        if isinstance(value, str):
            text = value.strip()
            # Stray words aren't looked up: only typing them is asking for it.
            if not text or is_query(text):
                return False
            self.play_input(text)
            return True
        files = value.get_files()
        if not files:
            return False
        self.play_input(input_for(files[0]))
        if len(files) > 1:
            self._show_toast(f"Playing the first of {len(files)} files")
        return True

    def _on_open_file(self, _action, _param) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title("Open video or torrent")

        video_filter = Gtk.FileFilter()
        video_filter.set_name("Video, audio & torrents")
        for ext in (*MEDIA_EXTENSIONS, TORRENT_FILE_SUFFIX):
            bare = ext.lstrip(".")
            video_filter.add_pattern(f"*.{bare}")
            video_filter.add_pattern(f"*.{bare.upper()}")
        all_filter = Gtk.FileFilter()
        all_filter.set_name("All files")
        all_filter.add_pattern("*")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(video_filter)
        filters.append(all_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(video_filter)

        dialog.open(self, None, self._on_file_chosen)

    def _on_file_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error as exc:
            log_dialog_error(exc, "file dialog")
            return
        path = gfile.get_path() if gfile is not None else None
        if path:
            self.play_input(path)

    def _on_input_activate(self, entry: Gtk.Entry) -> None:
        text = entry.get_text().strip()
        log.info("input activate: %r", text)
        if not text:
            return
        self._submit_input(text)

    def _searches(self, text: str) -> bool:
        """Whether submitting `text` looks it up rather than playing it."""
        return is_query(text) and bool(_search_providers())

    def _submit_input(self, text: str) -> None:
        """Act on what an input bar was given: search for words, nab a source."""
        if not self._searches(text):
            if is_query(text) and self._can_enable_search():
                self._offer_search(text)
            else:
                self._resolve_async(text)
            return
        self.input_entry.set_text("")
        self.search_view.search(text)
        self.library.show_page(self.search_view.page)

    def _can_enable_search(self) -> bool:
        """Whether search is off by choice, rather than for want of libtorrent."""
        from nab.torrent import is_available
        return is_available()

    def _offer_search(self, text: str) -> None:
        """Say why `text` went nowhere, and where search is turned on."""
        dialog = Adw.AlertDialog(
            heading="Search is off",
            body=(
                f"“{text}” isn't a link or a file on this computer. To look up "
                "titles on torrent indexers, turn one on in Preferences."
            ),
        )
        dialog.add_response("close", "Close")
        dialog.add_response("preferences", "Open Preferences")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.connect(
            "response",
            lambda _d, response: response == "preferences"
            and self.get_application().show_preferences("search"),
        )
        dialog.present(self)

    def _on_input_changed(self, entry: Gtk.Entry) -> None:
        # The way in stays out of sight until there's something to nab.
        text = entry.get_text().strip()
        searches = self._searches(text)
        icon = "system-search-symbolic" if searches else "media-playback-start-symbolic"
        entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.SECONDARY, icon if text else None
        )
        entry.set_icon_tooltip_text(
            Gtk.EntryIconPosition.SECONDARY, "Search" if searches else "Nab"
        )

    # ------------------------------------------------------------------ search

    def _search_result_source(self, result: SearchResult) -> str:
        """What to open for `result`.

        A torrent the library already knows keeps the magnet it was nabbed by:
        history is keyed on the source, so the same string is what finds the
        position to resume from.
        """
        known = self.library_store.source_for(result.info_hash)
        return known if known and is_magnet_uri(known) else result.magnet

    def _play_search_result(self, result: SearchResult) -> None:
        # Leave the outgoing video's position in history before switching.
        self._save_position_now()
        self.play_input(self._search_result_source(result), title=result.title)

    def _download_search_result(self, result: SearchResult) -> None:
        self._request_download(self._search_result_source(result))

    def _play_season(self, pick: SeasonPick) -> None:
        """Play a season's first episode, and line the rest up behind it."""
        first, *rest = pick.results
        self._play_search_result(first)
        self._gather_season(pick, rest, download=False)

    def _download_season(self, pick: SeasonPick) -> None:
        self._show_toast(f"Preparing {len(pick.episodes)} episodes to download…")
        self._gather_season(pick, pick.results, download=True)

    def _gather_season(
        self, pick: SeasonPick, results: Sequence[SearchResult], *, download: bool
    ) -> None:
        """Put `results` in the library, where the season is played on from.

        Each is its own torrent, whose files only the swarm can name. They're
        shelved as they answer, and queued for download too if asked.
        """
        sources = {self._search_result_source(r): r for r in results}
        waiting = set(sources)
        failed: list[SearchResult] = []

        def fetch(source: str) -> TorrentInfo:
            from nab.torrent.engine import fetch_info, queue_download
            # Asking the swarm first keeps the wait out of queue_download,
            # which nothing can start playing during.
            info = fetch_info(source)
            if download:
                _, info = queue_download(source)
            return info

        def settled(source: str, info: TorrentInfo | None) -> bool:
            if self._downloads_closing:
                return False
            waiting.discard(source)
            if info is None:
                failed.append(sources[source])
            else:
                self._shelve(source, info)
            if not waiting:
                self._on_season_gathered(pick, failed, download=download)
            return False

        def worker(source: str) -> None:
            with _GATHERING:
                if self._downloads_closing:
                    return
                try:
                    info = fetch(source)
                except Exception as exc:  # noqa: BLE001 - one failure mustn't lose the rest
                    log.warning("couldn't gather %s: %s", sources[source].title, exc)
                    info = None
            GLib.idle_add(settled, source, info)

        for source in sources:
            threading.Thread(
                target=worker, args=(source,), name="season-gather", daemon=True
            ).start()

    def _on_season_gathered(
        self, pick: SeasonPick, failed: Sequence[SearchResult], *, download: bool
    ) -> None:
        name = f"{pick.show} season {pick.season}"
        if failed:
            numbers = ", ".join(str(n) for n, r in pick.episodes if r in failed)
            self._show_toast(f"{name}: couldn't get episode {numbers}", timeout=8)
        elif download:
            self._show_toast(f"Downloading {name}")

    def _shelve(self, source: str, info: TorrentInfo) -> None:
        """Add a torrent to the library, and to what follows if it belongs there."""
        self.library_store.add(source, info)
        self.library.refresh()
        self.series_nav.library_changed()
        self._sync_background_download()

    def _resolve_async(
        self, text: str, *, recovering: bool = False, title: str | None = None,
        opening: OpenRequest | None = None,
    ) -> None:
        """Resolve `text` on a worker and play what it turns out to be.

        `opening` is set when it's mpv that wants `text`, for a playlist entry
        it has turned to: the result then goes to answer that, rather than
        being loaded over whatever mpv is doing.
        """
        # mpv is spawned on demand once we know what to play (see
        # _begin_playback), so resolving can start without a running player.
        if opening is None:
            self._set_resolving(True)
        # A previous torrent may still be polling stats into the strip; silence
        # it so resolve-progress and "Starting mpv…" messages aren't overwritten.
        self._stop_torrent_stats()
        # The resolver may take over the engine's torrent from its own thread,
        # so hands off it until that's settled (see _sync_background_download).
        self._torrent_epoch += 1
        self._stop_background_download_watch()
        self._docked = (text, title or "")
        if not recovering:
            self.now_playing.show(
                self.library.describe(text) or title or "Nabbing…",
                "Resolving…", busy=True,
            )
            self.now_playing.set_artwork(self.library.poster_for(text))
            self.now_playing.set_openable(False)

        def on_progress(msg: str) -> None:
            GLib.idle_add(self._on_resolve_progress, msg)

        def worker():
            try:
                source = resolve(text, on_progress=on_progress)
            except FileNotFoundError as exc:
                # A local file is gone. If it's a stranded torrent-cache file we
                # can re-fetch it via the torrent that produced it — but that
                # lookup touches the history DB, which is main-thread-only, so
                # hop back over there to decide. `recovering` stops a recovered
                # play that still fails from looping.
                GLib.idle_add(
                    self._on_file_missing if recovering else self._try_recover_cache_miss,
                    text, exc, opening,
                )
                return
            except Exception as exc:  # noqa: BLE001 - shown to the user
                log.warning("resolve raised for %r: %s", text, exc)
                GLib.idle_add(self._on_resolve_failed, str(exc), opening)
                return
            GLib.idle_add(self._on_resolved, source, opening)

        threading.Thread(target=worker, name="resolver", daemon=True).start()

    def _try_recover_cache_miss(
        self, text: str, error: FileNotFoundError, opening: OpenRequest | None = None
    ) -> bool:
        """Re-fetch a deleted torrent-cache file via its torrent (main thread).

        A finished torrent can be played straight from the cache as a local
        file; clearing the cache then leaves that history entry pointing at
        nothing. Map the missing path back to the magnet (or .torrent) that
        downloaded it and resolve that instead, which re-acquires the file.
        Falls back to reporting the file missing when there's no torrent
        source to recover from.
        """
        recovery: str | None = None
        missing = error.filename or text
        from nab.torrent import is_available
        if is_available():
            from nab.torrent.config import TorrentConfig
            cache_dir = TorrentConfig.load().effective_cache_dir
            recovery = torrent_for_cache_path(
                missing, cache_dir, self.history.torrent_inputs()
            )
        if recovery is None:
            return self._on_file_missing(text, error, opening)
        if self._given_up(opening):
            return False
        log.info("cache miss for %s — re-fetching via torrent", missing)
        self._on_resolve_progress("File missing from cache — re-fetching from torrent…")
        self._resolve_async(recovery, recovering=True, opening=opening)
        return False

    def _set_resolving(self, busy: bool) -> None:
        """Note that something the user nabbed is (no longer) being resolved.

        What mpv asks for off its playlist doesn't count: the input bar stays
        the user's while an episode follows on.
        """
        self._nabbing = busy
        self.input_entry.set_sensitive(not busy)

    def _on_resolve_progress(self, msg: str) -> bool:
        self.now_playing.set_status(msg, busy=True)
        return False

    def _on_resolve_failed(self, msg: str, opening: OpenRequest | None = None) -> bool:
        log.warning("resolve failed: %s", msg)
        if self._given_up(opening):
            return False
        self._abandon_resolve(opening)
        self._show_failure("Couldn't start playback", msg)
        return False

    def _given_up(self, opening: OpenRequest | None) -> bool:
        """Whether mpv has stopped waiting for what was resolved for `opening`.

        It has once it turned to another entry, was given something else to
        play, or went away. The window has followed it there already, so the
        late result has nothing left to change.
        """
        return opening is not None and not self.playlist.wants(opening)

    def _abandon_resolve(self, opening: OpenRequest | None = None) -> None:
        """Put the window back the way it was before a nab that came to nothing."""
        if opening is not None:
            # mpv has left the file before for an entry it can't open, so
            # nothing is playing: stop, with its window left up.
            self.playlist.refuse(opening)
            self._release_torrent()
            self._enter_stopped_state()
            return
        self._set_resolving(False)
        if self.player is None or not self.player.running:
            self._docked = None
            self.now_playing.hide()
            # Nothing will play what the failed nab may have left open.
            self._release_torrent()
        else:
            if self._current_source is not None:
                # Whatever was playing before the failed nab still is.
                self._show_now_playing(self._current_source)
                self.now_playing.set_status("Playing in mpv's window")
            self._sync_background_download()

    def _show_failure(self, title: str, message: str) -> None:
        """Keep actionable errors readable until the user dismisses them."""
        dialog = Adw.AlertDialog(heading=title, body=message)
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.present(self)

    def _on_file_missing(
        self, text: str, error: FileNotFoundError, opening: OpenRequest | None = None
    ) -> bool:
        """Say that the file `text` needs is gone, in words rather than errno.

        A file played before is still listed in the watch history, where it
        would fail the same way on every click, so offer to take it out.
        """
        if not error.filename:
            # Not one of the resolver's own: there's no path to talk about.
            return self._on_resolve_failed(str(error), opening)
        log.warning("resolve failed: %s", error)
        if self._given_up(opening):
            return False
        self._abandon_resolve(opening)

        dialog = Adw.AlertDialog(
            heading="File not found",
            body=(
                "This file is no longer where it used to be. It may have been "
                "moved, renamed or deleted, or the drive it's on isn't connected."
            ),
        )
        # Release names run long and say little; keep the path to the side.
        where = Gtk.Label(label=error.filename, justify=Gtk.Justification.CENTER)
        where.set_wrap(True)
        where.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        where.add_css_class("nab-caption")
        dialog.set_extra_child(where)
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        # Only a file of the user's own: a missing .torrent is the library's
        # to sort out, and that's where its title is removed.
        entry = (
            self.history.find(text)
            if classify(text) is SourceType.LOCAL_FILE else None
        )
        if entry is not None:
            dialog.add_response("remove", "Remove from History")
            dialog.connect(
                "response",
                lambda _d, response: response == "remove" and self._forget_entry(entry),
            )
        dialog.present(self)
        return False

    def _forget_entry(self, entry: HistoryEntry) -> None:
        """Take `entry` off the watch history, leaving a way to put it back."""
        self.history.remove(entry)
        self._refresh_history()

        toast = plain_toast("Removed from watch history")
        toast.set_button_label("Undo")
        toast.connect("button-clicked", lambda _t: self._restore_entry(entry))
        self._toast_overlay.add_toast(toast)

    def _restore_entry(self, entry: HistoryEntry) -> None:
        self.history.restore(entry)
        self._refresh_history()

    def _refresh_history(self) -> None:
        self.history_sidebar.refresh()
        # A file in the torrent cache also counts as its episode's progress.
        self.library.refresh()

    def _show_toast(self, text: str, timeout: int = 4) -> None:
        toast = plain_toast(text)
        toast.set_timeout(timeout)
        self._toast_overlay.add_toast(toast)

    def _on_resolved(
        self, source: ResolvedSource, opening: OpenRequest | None = None
    ) -> bool:
        if self._given_up(opening):
            if source.source_type.is_torrent and not self._streams_torrent():
                # The engine was left streaming this, for nobody.
                self._release_torrent()
            return False
        if opening is None:
            self._set_resolving(False)
            self.input_entry.set_text("")
        if source.source_type.is_torrent:
            self._sync_background_download()
        else:
            self._release_torrent()
        self._current_source = source
        self._asked_ahead.clear()
        # Nothing is known about the new entry's file until mpv reports on it;
        # what the outgoing one last said mustn't be saved under this one.
        self._progress = PlaybackProgress()
        try:
            self._current_entry_id = self.history.upsert_play(
                input=source.original_input,
                source_type=source.source_type.value,
                title=source.title,
                duration=source.duration,
            )
        except Exception:
            log.exception("history upsert failed")
            self._current_entry_id = None

        if source.torrent is not None:
            base, _ = split_torrent_fragment(source.original_input)
            try:
                self.library_store.add(base, source.torrent)
            except Exception:
                log.exception("library add failed")

        # Metadata-only UI; safe to run before mpv is up.
        self.subtitle_panel.on_source(source)
        self.history_sidebar.set_current(source.original_input)
        self.library.set_current(source.original_input)
        # After the library, which knows what follows in other torrents.
        self.series_nav.update(source)

        self._show_now_playing(source)
        self.now_playing.set_status("Starting mpv…", busy=True)

        # Hand off to mpv, spawning its window first if there isn't one.
        self._begin_playback(source, opening)
        return False

    def _streams_torrent(self) -> bool:
        """Whether mpv is up and what it's playing comes off the torrent engine."""
        source = self._current_source
        return (
            self.player is not None
            and self.player.running
            and source is not None
            and source.source_type.is_torrent
        )

    def _show_now_playing(self, source: ResolvedSource) -> None:
        """Title the strip and window after `source`, in library terms if known."""
        title = (
            self.library.describe(source.original_input)
            or source.title
            or source.original_input
        )
        self.set_title(f"Nab — {title}")
        self._docked = (source.original_input, source.title or "")
        self.now_playing.show(title, "")
        self.now_playing.set_artwork(self.library.poster_for(source.original_input))
        self.now_playing.set_openable(
            self.library.describe(source.original_input) is not None
        )

    def _on_now_playing_open(self) -> None:
        if self._current_source is not None:
            self.library.show_title_for(self._current_source.original_input)

    def _play_from_library(self, input_str: str) -> None:
        # Leave the outgoing episode's position in history before switching.
        self._save_position_now()
        self.play_input(input_str)

    def _begin_playback(
        self, source: ResolvedSource, opening: OpenRequest | None = None
    ) -> None:
        """Play `source` in mpv, spawning mpv first if its window isn't open.

        mpv starts lazily and is re-spawned after the user closes its window,
        so the first play — and any play after a Stop — has to wait for a fresh
        process. If mpv is already up we load immediately; otherwise we stash
        the source and `_on_mpv_ready` loads it once the socket is live.
        """
        if self.player is not None and self.player.running:
            self._loadfile_now(source, opening)
            return
        if opening is not None:
            # The mpv that asked is gone, and its window with it: that's a
            # Stop (see _on_mpv_disconnected), not a reason to open another.
            return
        self._pending_source = source
        if self._mpv_starting:
            # A spawn is already in flight; it'll pick up _pending_source.
            return
        # Clear any dead session now so its late disconnect (which would null
        # self.player and clobber this play's state) is recognised as stale.
        self._teardown_mpv()
        self._mpv_starting = True
        self._start_mpv_async()

    def _resume_position(self) -> float | None:
        """Where the current history entry should pick up from, if anywhere."""
        if self._current_entry_id is None:
            return None
        entry = self.history.get(self._current_entry_id)
        return entry.last_position if entry is not None and entry.resumable else None

    def _open_current(self, request: OpenRequest, source: ResolvedSource) -> None:
        """Answer mpv's `request` with `source`, the current one.

        The resume position goes along, so mpv applies it atomically as part
        of opening the file. A follow-up seek would race against file-loaded
        — mpv silently drops time-pos as "property unavailable" until the
        demuxer has the file open, which on slow sources (large MKVs, torrent
        streams) can be hundreds of ms after it was told what to open.
        """
        resume_pos = self._resume_position()
        self._progress = PlaybackProgress(start=resume_pos or 0.0)
        log.info(
            "open -> %s (source_type=%s, start=%s)",
            source.playable_url, source.source_type.value, resume_pos,
        )
        self.playlist.open(request, source, start=resume_pos)

    def _loadfile_now(
        self, source: ResolvedSource, opening: OpenRequest | None = None
    ) -> None:
        player = self.player
        if player is None:
            return

        if opening is None:
            # mpv asks what this opens once it gets to it, and hears where to
            # resume from then (_on_open_request).
            self.playlist.load(source)
        else:
            self._open_current(opening, source)
        # mpv preserves `pause` across loadfile; explicitly resume so opening
        # a new file from a paused state plays it.
        player.set_property("pause", False)
        self.now_playing.set_status("Playing in mpv's window")
        # Torrents keep downloading in the background while mpv plays, so show
        # the live transfer readout; everything else hides it.
        self._stop_torrent_stats()
        if source.source_type.is_torrent:
            self.now_playing.start_torrent()
            self._start_torrent_stats()

        self.play_pause_button.set_sensitive(True)
        self.seek_scale.set_sensitive(True)
        self._is_paused = False
        self._update_play_pause_icon()

        # Schedule periodic position saves while we're playing.
        if self._save_position_source is None:
            self._save_position_source = GLib.timeout_add_seconds(
                _POSITION_SAVE_INTERVAL, self._save_position_tick
            )

        # Subtitle discovery attaches tracks over the live IPC, so it belongs
        # here (mpv guaranteed up), not in _on_resolved.
        self.subtitle_panel.start_discovery(source)
        self.bar_cropper.follow(player, source)
        self._arrange_playlist()

    # ---------------------------------------------------------------- playlist

    def _on_series_changed(self) -> None:
        self._arrange_playlist()
        self._download_ahead()

    def _download_ahead(self) -> None:
        """Queue the next episodes that are in torrents of their own.

        Those in the torrent being streamed are the engine's to prefetch.
        """
        source = self._current_source
        if source is None:
            return
        count = TorrentConfig.load().effective_download_ahead
        inputs = [
            i for i in self.series_nav.upcoming_torrents(count) if i not in self._asked_ahead
        ]
        if not inputs:
            return
        self._asked_ahead.update(inputs)

        def still_wanted() -> bool:
            return self._current_source is source and not self._downloads_closing

        def queued() -> bool:
            if not self._downloads_closing:
                self.library.refresh_downloads()
                self._sync_background_download()
            return False

        def worker() -> None:
            from nab.torrent.engine import download_ahead
            for input in inputs:
                if not still_wanted():
                    return
                try:
                    if download_ahead(input, still_wanted):
                        log.info("downloading ahead: %s", input)
                        GLib.idle_add(queued)
                except Exception as exc:  # noqa: BLE001 - one failure mustn't stop the rest
                    log.warning("couldn't download %s ahead: %s", input, exc)

        threading.Thread(target=worker, name="download-ahead", daemon=True).start()

    def _arrange_playlist(self) -> None:
        """Put the rest of the series on mpv's playlist, around what's playing."""
        source = self._current_source
        # While the series is still being worked out, what's queued stays.
        if source is None or self.player is None or not self.series_nav.settled:
            return
        inputs, current = self.series_nav.lineup() or ([source.original_input], 0)
        self.playlist.arrange(inputs, current)

    def _on_open_request(self, player: Player, entry: str) -> bool:
        """mpv is holding `entry` back until it hears what that opens."""
        request = self.playlist.request(player, entry)
        if request is None:
            return False
        try:
            self._answer(request)
        except Exception:
            log.exception("couldn't work out what %r opens", entry)
            self.playlist.refuse(request)
        return False

    def _answer(self, request: OpenRequest) -> None:
        source = self._current_source
        if source is not None and source_entry(source) == request.entry:
            # What Nab just loaded, or mpv going over the same file again.
            self._open_current(request, source)
        elif self._nabbing:
            # Whatever mpv turned to, what's being nabbed is about to replace
            # it, and two resolves at once would fight over the torrent engine.
            self.playlist.refuse(request)
        else:
            # mpv moved along its playlist: the next episode following on, or
            # its own previous/next keys. Follow it there.
            self._resolve_async(request.input, opening=request)

    # ----------------------------------------------------------- torrent stats

    def _start_torrent_stats(self) -> None:
        """Poll the torrent engine and refresh the now-playing strip."""
        if self._torrent_stats_source is None:
            self._torrent_stats_source = GLib.timeout_add_seconds(
                _TORRENT_STATS_INTERVAL, self._torrent_stats_tick
            )

    def _stop_torrent_stats(self) -> None:
        if self._torrent_stats_source is not None:
            GLib.source_remove(self._torrent_stats_source)
            self._torrent_stats_source = None
        self.now_playing.stop_torrent()

    def _torrent_stats_tick(self) -> bool:
        st = _engine_status()
        if st is None:
            # Torrent gone (stopped/cleaned up) — drop the readout and lapse.
            self._torrent_stats_source = None
            self.now_playing.stop_torrent()
            return False
        self.now_playing.update_torrent(st)
        return True

    # ------------------------------------------------------ background download

    def _request_download(self, input: str) -> None:
        if not input or input in self._download_requests:
            return
        from nab.resolver.source import classify
        from nab.torrent import is_available
        if not is_available() or not classify(input).is_torrent:
            self._show_toast("Enter a magnet link or .torrent source to download")
            return
        self._download_requests.add(input)
        self.library.set_download_pending(input, True)
        self._show_toast("Preparing background download…")

        def worker():
            try:
                from nab.torrent.engine import queue_download
                base, info = queue_download(input)
            except Exception as exc:  # noqa: BLE001 - shown to the user
                GLib.idle_add(self._on_download_requested, input, None, None, str(exc))
            else:
                GLib.idle_add(self._on_download_requested, input, base, info, None)

        threading.Thread(target=worker, name="background-download", daemon=True).start()

    def _on_download_requested(self, input, base, info, error) -> bool:
        if self._downloads_closing:
            return False
        self._download_requests.discard(input)
        self.library.set_download_pending(input, False)
        if error:
            self._show_failure("Couldn't start download", error)
        else:
            self._shelve(base, info)
            if self.input_entry.get_text().strip() == input:
                self.input_entry.set_text("")
            self._show_toast("Background download added")
        return False

    def _library_download_tick(self) -> bool:
        self.library.refresh_downloads()
        self._sync_background_download()
        return True

    def _sync_background_download(self) -> None:
        """Follow whatever the engine is finishing, if anything (main thread)."""
        if not self._refresh_background_download():
            self._stop_background_download_watch()
        elif self._background_download_source is None:
            self._background_download_source = GLib.timeout_add_seconds(
                _TORRENT_STATS_INTERVAL, self._background_download_tick
            )

    def _stop_background_download_watch(self) -> None:
        if self._background_download_source is not None:
            GLib.source_remove(self._background_download_source)
            self._background_download_source = None
        self.background_download.hide()

    def _background_download_tick(self) -> bool:
        if self._refresh_background_download():
            return True
        self._background_download_source = None
        return False

    def _refresh_background_download(self) -> bool:
        """Update the strip. Returns whether there's still a download to follow."""
        st = _engine_background_status()
        if st is None:
            self.background_download.hide()
            return False
        if st.finished:
            # Done: drop the torrent rather than leave it seeding unattended.
            self._reap_background_downloads()
            if self.background_download.shown:
                self.background_download.hide()
                self._show_toast("Background download finished")
            return False
        self.background_download.update(
            self._background_download_title(st), st,
            release=self._background_release(st),
        )
        self._reap_background_downloads()
        return True

    def _reap_background_downloads(self) -> None:
        if self._download_reaping:
            return
        self._download_reaping = True

        def worker():
            from nab.torrent.engine import reap_background
            try:
                reap_background()
            finally:
                self._download_reaping = False

        threading.Thread(target=worker, name="download-completion", daemon=True).start()

    def _background_download_title(self, st) -> str:
        """Name what's downloading now, in library terms if known."""
        if not st.pending:
            return st.name  # just a subtitle or two left
        file = st.pending[0]
        title = (
            self.library.describe(join_torrent_fragment(st.source, file.sub_path))
            or file.name
        )
        others = len(st.pending) - 1
        return f"{title} + {others} more" if others else title

    def _background_release(self, st) -> str:
        """The torrent's own name, if the dock holds another copy of the same thing.

        Two releases of one episode read alike in library terms, and nothing
        else says why it would be downloading and loading at once.
        """
        if self._docked is None:
            return ""
        docked, name = self._docked
        inputs = [join_torrent_fragment(st.source, f.sub_path) for f in st.pending]
        if any(self.library.same_episode(i, docked) for i in inputs):
            return st.name
        # A torrent only reaches the library once it's resolved; until then
        # the name it was nabbed under is all there is to go by.
        if self.library.describe(docked) is None and any(
            self.library.is_title_of(i, name) for i in inputs
        ):
            return st.name
        return ""

    def _cancel_background_download(self) -> None:
        self._stop_background_download_watch()
        self._drop_background_torrent()

    def _drop_background_torrent(self) -> None:
        from nab.torrent.engine import drop_engine_background
        threading.Thread(target=drop_engine_background, name="download-stop", daemon=True).start()

    # ------------------------------------------------------------- mpv events

    def _capture_media_info(self, player: Player) -> None:
        """Read what mpv is decoding and hand it to the main loop to save.

        Runs on mpv's event thread, never the GTK one: mpv also fires these
        events while shutting down, when a query may go unanswered.
        """
        source = self._current_source
        entry_id = self._current_entry_id
        if player is not self.player or source is None or entry_id is None:
            return
        # Resolution may have selected a new source before mpv finishes the
        # old one. Never attach an outgoing file's metadata to the next entry.
        def read(name, fallback):
            try:
                return player.command("get_property", name) or fallback
            except Exception:  # noqa: BLE001 - mpv may be on its way out
                return fallback

        entry = source_entry(source)
        if read("path", "") != entry:
            return
        tracks = read("track-list", [])
        video = read("video-dec-params", {})
        container = read("file-format", "")
        if not tracks or read("path", "") != entry:
            return
        # Wait for decoded video properties rather than persisting a partial
        # snapshot that could be mistaken for a complete video description.
        if any(t.get("type") == "video" and not t.get("albumart") for t in tracks) and not video:
            return
        GLib.idle_add(
            self._save_media_info, player, entry_id, from_mpv(video, tracks, container)
        )

    def _save_media_info(self, player: Player, entry_id: int, details: dict) -> bool:
        # Playback may have moved on while the details were being read.
        if player is not self.player or entry_id != self._current_entry_id:
            return False
        try:
            if self.history.update_media_info(entry_id, details):
                self.history_sidebar.refresh()
                self.library.refresh()
        except Exception:
            log.exception("couldn't save media details")
        return False

    def _observe_main(
        self,
        player: Player,
        name: str,
        apply: Callable[[Any], bool],
        cast: Callable[[Any], Any],
        *,
        skip_none: bool = True,
    ) -> None:
        """Observe an mpv property, marshalling updates onto the GTK main loop.

        mpv delivers property changes on its IPC thread; `apply` must run on
        the main thread. `cast` normalises the raw value (float/bool/str);
        `skip_none=True` drops "property unavailable" (None) updates.
        """
        def on_change(value: Any) -> None:
            if value is None and skip_none:
                return
            GLib.idle_add(apply, cast(value))

        player.observe_property(name, on_change)

    def _apply_time_pos(self, value: float) -> bool:
        self._progress.report(value)
        self.position_label.set_text(_format_time(value))
        duration = self._progress.duration
        if duration and duration > 0:
            self.seek_adjustment.set_upper(duration)
        # Push the new position into the slider without making the handler
        # round-trip it back to mpv as a "user seek".
        with self._seek_guard:
            self.seek_adjustment.set_value(value)
        return False

    def _apply_duration(self, value: float) -> bool:
        self._progress.duration = value
        self.duration_label.set_text(_format_time(value))
        # set_upper can clamp the value and re-fire value-changed; treat that
        # as code-driven, not a user seek.
        with self._seek_guard:
            self.seek_adjustment.set_upper(max(value, 1.0))
        return False

    def _apply_pause(self, value: bool) -> bool:
        self._is_paused = value
        self._update_play_pause_icon()
        return False

    def _apply_volume(self, value: float) -> bool:
        # Clamp to slider range; mpv allows >100 with --volume-max.
        upper = self.volume_adjustment.get_upper()
        clamped = max(0.0, min(value, upper))
        # Push without re-firing the user-changed path back at mpv.
        with self._volume_guard:
            self.volume_adjustment.set_value(clamped)
        return False

    def _apply_media_title(self, title: str) -> bool:
        # If yt-dlp didn't give us a title, mpv may eventually produce one.
        if self._current_source and not self._current_source.title:
            self.set_title(f"Nab — {title}")
            self.now_playing.set_title(title)
        return False

    def _on_file_starting(self) -> bool:
        """mpv has turned to another file: one it was told to load, or its next."""
        # A position that beat it here was the outgoing file's.
        self._progress = PlaybackProgress(start=self._progress.start)
        return False

    def _on_end_file(self, data: dict) -> None:
        log.info("end-file reason=%s", data.get("reason"))
        GLib.idle_add(self._on_file_left)

    def _on_file_left(self) -> bool:
        """mpv has put a file down, finished or not."""
        # Not when a load made it: history is on the new file's entry by
        # then, and what's left to save was about the old one.
        if not self.playlist.loading:
            self._save_position_now()
        return False

    def _apply_eof_reached(self, reached: bool) -> bool:
        """mpv has parked at the end of a file, as keep-open has it do."""
        if not reached:
            return False
        self._on_finished()
        # A stream that gave out parks mpv the same way, and so does seeking
        # to the end; only an episode that played out brings on the next.
        if (
            self._progress.played_out
            and not self._nabbing
            and PlaybackConfig.load().effective_autoplay_next
        ):
            self.playlist.advance()
        return False

    def _on_finished(self) -> bool:
        """The file is over: record how far it got and tick it off the library."""
        self._save_position_now()
        self.library.refresh()
        return False

    # ---------------------------------------------------- transport / volume

    def _on_play_pause_clicked(self, _b) -> None:
        if self.player is None:
            return
        # Toggle on mpv's side. Computing `not self._is_paused` here races with
        # the property-change event: a click before the previous state has
        # echoed back uses stale state and can pin mpv into a paused state
        # (we send pause=True against an already-paused mpv → no event → loop).
        self.player.command("cycle", "pause")

    def _update_play_pause_icon(self) -> None:
        icon = "media-playback-start-symbolic" if self._is_paused else "media-playback-pause-symbolic"
        self.play_pause_button.set_icon_name(icon)

    def _on_volume_changed(self, scale: Gtk.Scale) -> None:
        # mpv echoing a volume back travels through _apply_volume under the
        # guard, so this only runs for genuine user changes. We still persist
        # even when no player is up, so a pre-playback tweak survives.
        if self._volume_guard:
            return
        if self.player is not None:
            self.player.set_property("volume", scale.get_value())
        self._schedule_volume_save(scale.get_value())

    def _schedule_volume_save(self, volume: float) -> None:
        if self._volume_save_source is not None:
            GLib.source_remove(self._volume_save_source)
        self._volume_save_source = GLib.timeout_add(
            _VOLUME_SAVE_DELAY_MS, self._save_volume_now, volume
        )

    def _save_volume_now(self, volume: float) -> bool:
        self._volume_save_source = None
        try:
            PlaybackConfig.update(volume=volume)
        except OSError:
            log.exception("failed to persist volume")
        return False

    def _on_seek_value_changed(self, adjustment: Gtk.Adjustment) -> None:
        if self._seek_guard or self.player is None:
            return
        target = adjustment.get_value()
        self.player.set_property("time-pos", target)

    # ----------------------------------------------------- history & position

    def _save_position_tick(self) -> bool:
        self._save_position_now()
        return True

    def _save_position_now(self) -> None:
        """Record how far the current file has got, once mpv has said."""
        position = self._progress.position
        if self._current_entry_id is None or position is None:
            return
        try:
            self.history.update_position(
                self._current_entry_id, position, self._progress.duration
            )
        except Exception:
            log.exception("history update_position failed")

    def _on_history_activate(self, input_str: str) -> None:
        self._save_position_now()
        self.play_input(input_str)
        self.split.set_show_sidebar(False)

    def _on_history_visibility_changed(self, *_args) -> None:
        visible = self.split.get_show_sidebar()
        self.toggle_sidebar_button.set_tooltip_text(
            "Hide watch history" if visible else "Show watch history"
        )
        if visible:
            self._save_position_now()
            self.history_sidebar.refresh()

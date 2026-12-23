"""Searchable playback history, styled as a companion to the library shelf."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from nab import style  # noqa: E402
from nab.history.database import HistoryDatabase  # noqa: E402
from nab.history.model import HistoryEntry  # noqa: E402
from nab.library.naming import clean_title, episode_title, show_name, title_key  # noqa: E402
from nab.media_widgets import details_button, media_description  # noqa: E402
from nab.series import find_season_episode  # noqa: E402


def _entry_title(entry: HistoryEntry) -> tuple[str, str]:
    """Use the library's naming rules, keeping episode identity on its own line."""
    raw = entry.title
    if not raw:
        source = urlsplit(entry.input)
        if source.scheme == "magnet":
            raw = parse_qs(source.query).get("dn", ["Untitled torrent"])[0]
        elif source.scheme in {"http", "https"}:
            raw = unquote(source.path.rsplit("/", 1)[-1]) or source.hostname or "Web stream"
        else:
            raw = Path(unquote(source.path or entry.input)).name
    match = find_season_episode(raw)
    if match is not None:
        title = show_name(raw) or clean_title(raw).name
        episode = f"S{int(match.group(1)):02d}E{int(match.group(2)):02d}"
        name = episode_title(raw)
        return title, f"{episode} · {name}" if name else episode
    title = clean_title(raw)
    return title.name, str(title.year) if title.year else ""


def _time(seconds: float) -> str:
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _playback_label(entry: HistoryEntry) -> str:
    if entry.completed:
        return "Watched · Play again"
    if entry.resumable:
        return f"Resume at {_time(entry.last_position)}"
    return "Play from start"


def _date_group(ts: str, now: datetime) -> str:
    try:
        played = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return "Earlier"
    days = (now.astimezone().date() - played.astimezone().date()).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 7:
        return "Previous 7 days"
    if days < 30:
        return "Previous 30 days"
    return "Earlier"


class HistorySidebar:
    """Owns the history controls and rows; playback stays with the window."""

    def __init__(
        self,
        history: HistoryDatabase,
        *,
        on_activate: Callable[[str], None],
        on_remove: Callable[[HistoryEntry], None],
    ) -> None:
        self._history = history
        self._on_activate = on_activate
        self._on_remove = on_remove
        self._entries: list[HistoryEntry] = []
        self._filter = "All"
        self._current_input: str | None = None
        self._build_widget()

    def _build_widget(self) -> None:
        toolbar = Adw.ToolbarView()
        toolbar.add_css_class("nab-history")
        header = Adw.HeaderBar()
        header.add_css_class("flat")
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)
        header.set_title_widget(Adw.WindowTitle(title="Watch history"))
        self.close_button = Gtk.Button(icon_name="window-close-symbolic")
        self.close_button.set_tooltip_text("Close watch history")
        header.pack_end(self.close_button)
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        controls.add_css_class("nab-history-controls")
        hint = Gtk.Label(label="Pick up where you left off, or watch again.", xalign=0)
        hint.set_wrap(True)
        hint.add_css_class("nab-caption")
        controls.append(hint)
        self._search = Gtk.SearchEntry(placeholder_text="Search watch history…")
        self._search.set_hexpand(True)
        self._search.connect("search-changed", lambda _s: self._render())
        controls.append(self._search)
        filters = Gtk.Box(spacing=4, homogeneous=True)
        filters.add_css_class("nab-history-filters")
        first = None
        for name in ("All", "In progress", "Watched"):
            button = Gtk.ToggleButton(label=name)
            button.add_css_class("flat")
            if first is None:
                first = button
                button.set_active(True)
            else:
                button.set_group(first)
            button.connect("toggled", self._on_filter_changed, name)
            filters.append(button)
        controls.append(filters)
        content.append(controls)

        self._list = Gtk.ListBox()
        self._list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._list.add_css_class("nab-history-list")
        self._list.connect("row-activated", self._on_row_activated)
        self._list.set_header_func(self._row_header)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key_pressed)
        self._list.add_controller(keys)
        toolbar.insert_action_group("history", self._build_actions())
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(self._list)
        scrolled.set_vexpand(True)

        self._empty = Adw.StatusPage()
        self._empty.add_css_class("compact")
        self._empty.set_vexpand(True)
        self._stack = Gtk.Stack()
        self._stack.add_named(scrolled, "entries")
        self._stack.add_named(self._empty, "empty")
        self._stack.set_vexpand(True)
        content.append(self._stack)
        toolbar.set_content(content)
        self._widget = toolbar

    @property
    def widget(self) -> Gtk.Widget:
        return self._widget

    def set_current(self, input_str: str | None) -> None:
        self._current_input = input_str
        self.refresh()

    def refresh(self) -> None:
        self._entries = self._history.list_recent(limit=None)
        self._render()

    def _on_filter_changed(self, button: Gtk.ToggleButton, name: str) -> None:
        if button.get_active():
            self._filter = name
            self._render()

    def _render(self) -> None:
        while (row := self._list.get_row_at_index(0)) is not None:
            self._list.remove(row)
        query = self._search.get_text().strip().casefold()
        now = datetime.now(UTC)
        visible = 0
        for entry in self._entries:
            title, detail = _entry_title(entry)
            if query and query not in f"{title} {detail} {entry.title or ''} {entry.input}".casefold():
                continue
            if self._filter == "In progress" and not entry.resumable:
                continue
            if self._filter == "Watched" and not entry.completed:
                continue
            row = self._build_row(entry, title, detail)
            row.date_group = _date_group(entry.last_played_at, now)
            self._list.append(row)
            visible += 1
        self._stack.set_visible_child_name("entries" if visible else "empty")
        if not self._entries:
            self._empty.set_icon_name("document-open-recent-symbolic")
            self._empty.set_title("Your viewing story starts here")
            self._empty.set_description("Play a file or link. It will appear here when you want to return to it.")
        else:
            self._empty.set_icon_name("system-search-symbolic")
            self._empty.set_title("No matching history")
            self._empty.set_description("Try another search or choose a different filter.")

    @staticmethod
    def _row_header(row: Gtk.ListBoxRow, before: Gtk.ListBoxRow | None) -> None:
        if before is not None and row.date_group == before.date_group:
            row.set_header(None)
            return
        label = Gtk.Label(label=row.date_group, xalign=0)
        label.add_css_class("nab-kicker")
        label.add_css_class("nab-history-group")
        row.set_header(label)

    def _build_row(self, entry: HistoryEntry, title: str, detail: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.entry = entry
        row.add_css_class("nab-history-row")
        playing = entry.input == self._current_input
        action = "Now playing" if playing else _playback_label(entry)
        row.set_tooltip_text(f"{entry.title or entry.input}\n{action}\nLast played: {entry.last_played_at} UTC")
        if playing:
            row.add_css_class("nab-playing")

        box = Gtk.Box(spacing=12)
        thumb = Gtk.Box()
        for css in ("nab-poster", "thumb", style.grade_class(title_key(title))):
            thumb.add_css_class(css)
        thumb.set_size_request(36, 50)
        thumb.set_hexpand(False)
        thumb.set_halign(Gtk.Align.START)
        thumb.set_valign(Gtk.Align.START)
        initial = Gtk.Label(label=title[:1].upper(), hexpand=True)
        initial.add_css_class("nab-poster-title")
        thumb.append(initial)
        box.append(thumb)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        quality = media_description(entry.title or entry.input, entry.media_info)
        for value, css in ((title, "nab-history-title"), (detail, "nab-caption"), (quality, "nab-caption"), (action, "nab-history-action")):
            if not value:
                continue
            label = Gtk.Label(label=value, xalign=0)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_max_width_chars(1)
            label.add_css_class(css)
            text.append(label)
        if entry.resumable and entry.duration and entry.duration > 0:
            bar = Gtk.ProgressBar(fraction=min(max(entry.last_position / entry.duration, 0), 1))
            bar.add_css_class("nab-progress")
            bar.add_css_class("faint")
            text.append(bar)
        box.append(text)
        box.append(details_button(entry.title or entry.input, entry.media_info))
        row.set_child(box)

        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self._on_row_context, row)
        row.add_controller(click)
        return row

    def _on_row_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        self._on_activate(row.entry.input)

    # ----------------------------------------------------------------- removal

    def _build_actions(self) -> Gio.SimpleActionGroup:
        group = Gio.SimpleActionGroup()
        remove = Gio.SimpleAction.new("remove", GLib.VariantType.new("x"))
        # Once the menu has let go of its row: removing rebuilds the list.
        remove.connect(
            "activate", lambda _a, param: GLib.idle_add(self._remove, param.get_int64())
        )
        group.add_action(remove)
        return group

    def _removable(self, entry: HistoryEntry) -> bool:
        # What's playing would only be recorded again at the next position save.
        return entry.input != self._current_input

    def _remove(self, entry_id: int) -> bool:
        entry = next((e for e in self._entries if e.id == entry_id), None)
        if entry is not None and self._removable(entry):
            self._on_remove(entry)
        return False

    def _on_row_context(self, _gesture, _n, x: float, y: float, row: Gtk.ListBoxRow) -> None:
        if not self._removable(row.entry):
            return
        menu = Gio.Menu()
        item = Gio.MenuItem.new("Remove from History", None)
        item.set_action_and_target_value(
            "history.remove", GLib.Variant.new_int64(row.entry.id)
        )
        menu.append_item(item)
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.set_parent(row)
        popover.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _on_key_pressed(self, _controller, keyval: int, _keycode, _state) -> bool:
        row = self._list.get_focus_child()
        if keyval != Gdk.KEY_Delete or row is None:
            return False
        self._remove(row.entry.id)
        return True

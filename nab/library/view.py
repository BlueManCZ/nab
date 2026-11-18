"""The library: a shelf of shows and movies, and a page per show.

The root page leads with what the user is watching — one click resumes the
right episode — over a poster grid of every title, and is lit in that title's
grade. A show's page, lit in its own, lists episodes by season with their
watched / in-progress / up-next state. Playing is delegated back to the window;
marking and removing go straight to the history and library stores, followed by
a refresh.
"""

import logging
import threading
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from nab import artwork, style  # noqa: E402
from nab.history import HistoryDatabase  # noqa: E402
from nab.library.catalog import Episode, Kind, Title, build_catalog  # noqa: E402
from nab.library.store import LibraryStore  # noqa: E402
from nab.media import group_quality  # noqa: E402
from nab.media_widgets import details_button, details_content, media_description  # noqa: E402
from nab.torrent.model import DownloadStatus  # noqa: E402
from nab.resolver.source import (  # noqa: E402
    TORRENT_SOURCE_TYPES,
    SourceType,
    classify,
    split_torrent_fragment,
)

log = logging.getLogger(__name__)

_ROOT_TAG = "library"
_CONTINUE_LIMIT = 6
_CARD_SIZE = (160, 240)
_HERO_SIZE = (180, 270)
_THUMB_SIZE = (40, 56)
_ROW_PROGRESS_WIDTH = 72
_HERO_PROGRESS_WIDTH = 260
_LIBRARY_WIDTH = 1240
_TITLE_WIDTH = 920


def _format_duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{minutes} min"


def _format_size(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    return f"{n / (1 << 20):.0f} MB"


def _remaining_text(episode: Episode) -> str | None:
    remaining = episode.remaining
    return f"{_format_duration(remaining)} left" if remaining else None


def _card_caption(title: Title) -> str:
    """One line under a poster: where the user is with this title, or what it is."""
    next_up = title.next_up
    if title.kind is Kind.MOVIE:
        movie = title.episodes[0]
        if movie.in_progress:
            return _remaining_text(movie) or "In progress"
        return str(title.year) if title.year else "Movie"
    if next_up is not None and next_up.in_progress:
        return f"{next_up.label} · {_remaining_text(next_up)}"
    if next_up is not None and title.started:
        return f"Up next · {next_up.label}"
    return title.season_span or _episode_count(title)


def _episode_count(title: Title) -> str:
    count = len(title.episodes)
    return f"{count} episode" if count == 1 else f"{count} episodes"


def _resume_detail(title: Title, episode: Episode) -> str:
    """What resuming `title` would play, in a line."""
    if title.kind is Kind.MOVIE:
        return _remaining_text(episode) or ""
    parts = [f"{episode.label} {episode.name or ''}".strip()]
    if episode.in_progress:
        parts.append(_remaining_text(episode))
    return " · ".join(p for p in parts if p)


def _episode_subtitle(episode: Episode, *, playing: bool, up_next: bool) -> str:
    if playing:
        return "Now playing"
    if episode.in_progress:
        return _remaining_text(episode) or "In progress"
    p = episode.progress
    if p is not None and p.duration:
        detail = _format_duration(p.duration)
    else:
        detail = _format_size(episode.size)
    return f"Up next · {detail}" if up_next else detail


def _progress_bar(fraction: float, *, width: int) -> Gtk.ProgressBar:
    bar = Gtk.ProgressBar(fraction=fraction)
    bar.add_css_class("nab-progress")
    bar.set_valign(Gtk.Align.CENTER)
    bar.set_halign(Gtk.Align.START)
    bar.set_size_request(width, -1)
    return bar


def _caption(text: str, **kwargs) -> Gtk.Label:
    label = Gtk.Label(label=text, **kwargs)
    label.add_css_class("nab-caption")
    return label


def _title_scale(name: str) -> str:
    """How large a poster can set `name` without breaking a word in two."""
    longest_word = max(map(len, name.split()), default=0)
    if longest_word <= 8 and len(name) <= 30:
        return "large"
    if longest_word <= 10 and len(name) <= 56:
        return "medium"
    return "small"


def _poster(title: Title, size: tuple[int, int], *, variant: str) -> Gtk.Widget:
    """Cached or fetched artwork, with a generated title card as fallback.

    `variant` is "thumb" (just the initial), "card", or "hero".
    """
    width, height = size
    overlay = Gtk.Overlay()
    overlay.set_size_request(width, height)
    overlay.set_halign(Gtk.Align.START)
    overlay.set_valign(Gtk.Align.START)
    overlay.set_overflow(Gtk.Overflow.HIDDEN)
    for css in ("nab-poster", style.grade_class(title.key), variant):
        overlay.add_css_class(css)

    inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    inner.add_css_class("nab-poster-inner")
    if variant == "thumb":
        initial = Gtk.Label(label=title.name[:1].upper())
        initial.add_css_class("nab-poster-title")
        initial.set_vexpand(True)
        inner.append(initial)
    else:
        name = Gtk.Label(label=title.name, xalign=0.0, yalign=1.0)
        name.set_wrap(True)
        name.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        name.set_lines(4 if variant == "card" else 6)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.set_max_width_chars(1)
        name.set_vexpand(True)
        name.set_valign(Gtk.Align.END)
        name.add_css_class("nab-poster-title")
        name.add_css_class(_title_scale(title.name))
        inner.append(name)

        fraction = title.fraction
        if fraction >= 1.0:
            overlay.add_css_class("finished")
            badge = Gtk.Image.new_from_icon_name("object-select-symbolic")
            badge.set_halign(Gtk.Align.END)
            badge.set_valign(Gtk.Align.START)
            badge.add_css_class("nab-poster-badge")
            badge.set_tooltip_text("Watched")
            overlay.add_overlay(badge)
        elif fraction > 0.0:
            bar = Gtk.ProgressBar(fraction=max(fraction, 0.04))
            bar.add_css_class("nab-progress")
            bar.add_css_class("flush")
            bar.set_valign(Gtk.Align.END)
            overlay.add_overlay(bar)
    overlay.set_child(inner)
    kind = "movie" if title.kind is Kind.MOVIE else "tv"
    overlay.set_tooltip_text(artwork.status(title.key, kind, title.name, title.year))

    def show(path):
        # Keep the Python wrapper alive until delivery. GTK owning the native
        # widget does not keep a Python weakref alive after _poster returns.
        overlay.set_tooltip_text(artwork.status(title.key, kind, title.name, title.year))
        if path is not None:
            try:
                texture = Gdk.Texture.new_from_filename(str(path))
            except GLib.Error:
                # Remove corrupt cache entries so a later lookup can repair them.
                path.unlink(missing_ok=True)
                return False
            picture = Gtk.Picture.new_for_paintable(texture)
            picture.set_content_fit(Gtk.ContentFit.COVER)
            picture.set_can_shrink(True)
            picture.set_size_request(width, height)
            # Pictures contribute the source image's natural width even with
            # can-shrink. Keep the card's sizing child and paint the artwork
            # in a non-measuring overlay, beneath progress/watched indicators.
            inner.set_opacity(0)
            overlay.add_overlay(picture)
            overlay.set_measure_overlay(picture, False)
            picture.insert_after(overlay, inner)
        return False

    artwork.request(title.key, "movie" if title.kind is Kind.MOVIE else "tv",
                    title.name, title.year, lambda path: GLib.idle_add(show, path))
    return overlay


def _page_box(*, width: int) -> tuple[Gtk.Widget, Gtk.Box]:
    """A page's centred column: returns the widget to show and the box to fill."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=40)
    box.set_margin_top(20)
    box.set_margin_bottom(48)
    box.set_margin_start(32)
    box.set_margin_end(32)
    clamp = Adw.Clamp(maximum_size=width, tightening_threshold=width)
    clamp.set_child(box)
    return clamp, box


def _section(heading: str, content: Gtk.Widget, *, note: str | None = None) -> Gtk.Widget:
    title = Gtk.Label(label=heading, xalign=0.0, hexpand=True)
    title.add_css_class("nab-section-title")
    header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
    header.append(title)
    if note:
        header.append(_caption(note))
    section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    section.append(header)
    section.append(content)
    return section


def _menu_item(label: str, action: str, target: str) -> Gio.MenuItem:
    item = Gio.MenuItem.new(label, None)
    item.set_action_and_target_value(f"library.{action}", GLib.Variant.new_string(target))
    return item


def _title_menu(title: Title) -> Gio.Menu:
    menu = Gio.Menu()
    marks = Gio.Menu()
    if title.fraction < 1.0:
        marks.append_item(_menu_item("Mark as Watched", "title-watched", title.key))
    if title.started:
        marks.append_item(_menu_item("Mark as Unwatched", "title-unwatched", title.key))
    menu.append_section(None, marks)
    menu.append_item(_menu_item("Change match…", "artwork", title.key))
    remove = Gio.Menu()
    remove.append_item(_menu_item("Delete Downloaded Files…", "delete-files", title.key))
    remove.append_item(_menu_item("Remove from Library", "remove", title.key))
    menu.append_section(None, remove)
    return menu


class LibraryView:
    """Owns the library's navigation view: the shelf and per-title pages."""

    def __init__(
        self,
        history: HistoryDatabase,
        store: LibraryStore,
        *,
        header: Gtk.Widget,
        play: Callable[[str], None],
        add_toast: Callable[[Adw.Toast], None],
        cache_dir: Callable[[], Path | None],
        download: Callable[[str], None],
    ) -> None:
        self._history = history
        self._store = store
        self._play = play
        self._add_toast = add_toast
        self._cache_dir = cache_dir
        self._download = download
        self._downloads: dict[tuple[str, str], DownloadStatus] = {}
        self._download_keys: dict[str, tuple[str, str]] = {}
        self._download_widgets: list[tuple] = []
        self._download_pending: set[str] = set()
        self._deleting_files = False
        self._catalog: list[Title] = []
        self._titles: dict[str, Title] = {}
        self._by_input: dict[str, tuple[Title, Episode]] = {}
        self._current_input: str | None = None
        # The open title page, if any: (page, its scrolled window, title key).
        self._title_page: tuple[Adw.NavigationPage, Gtk.ScrolledWindow, str] | None = None
        # The row to focus when the title page appears (the up-next episode).
        self._focus_row: Gtk.Widget | None = None

        self._nav = Adw.NavigationView()
        self._nav.connect("popped", self._on_popped)
        self._nav.insert_action_group("library", self._build_actions())
        self._nav.add(self._build_root(header))

    @property
    def widget(self) -> Gtk.Widget:
        return self._nav

    # ------------------------------------------------------------- public API

    def set_current(self, input: str | None) -> None:
        """Mark what's playing, so its row and card say so. Refreshes."""
        self._current_input = input
        self.refresh()

    def refresh(self) -> None:
        """Rebuild from the stores, keeping the open page and scroll position."""
        cache_dir = self._cache_dir()
        progress = self._store.progress_index(
            self._history.entries_of(t.value for t in TORRENT_SOURCE_TYPES),
            self._history.entries_of([SourceType.LOCAL_FILE.value]),
            cache_dir,
        )
        torrents = self._store.torrents()
        from nab.resolver.source import join_torrent_fragment
        self._download_keys = {
            join_torrent_fragment(t.source, f.sub_path): (t.info_hash, f.sub_path)
            for t in torrents for f in t.files
        }
        self._download_widgets.clear()
        self._catalog = build_catalog(torrents, progress)
        self.refresh_downloads()
        self._titles = {t.key: t for t in self._catalog}
        self._by_input = {
            input: (title, episode)
            for title in self._catalog
            for episode in title.episodes + title.extras
            for input in episode.inputs
        }
        self._fill_root()

        if self._title_page is not None:
            page, scrolled, key = self._title_page
            title = self._titles.get(key)
            if title is None:
                self._nav.pop_to_tag(_ROOT_TAG)
            else:
                page.set_title(title.name)
                page.menu_button.set_menu_model(_title_menu(title))
                _replace_preserving_scroll(scrolled, self._build_title_content(title))

    def set_download_pending(self, input: str, pending: bool) -> None:
        if pending:
            self._download_pending.add(input)
        else:
            self._download_pending.discard(input)
        self.refresh_downloads()

    def refresh_downloads(self) -> None:
        """Update only download widgets, preserving focus, menus and scrolling."""
        from nab.torrent import is_available
        if is_available():
            from nab.torrent.engine import cached_downloads, live_downloads
            self._downloads = {}
            for info_hash in {key[0] for key in self._download_keys.values()}:
                self._downloads.update(cached_downloads(info_hash))
            self._downloads.update(live_downloads())
        alive = []
        for episode, label, button, bar in self._download_widgets:
            if label.get_root() is not None:
                self._update_download(episode, label, button, bar)
                alive.append((episode, label, button, bar))
        self._download_widgets = alive

    def _update_download(self, episode, label, button, bar) -> None:
        status = self._downloads.get(
            self._download_keys.get(episode.input), DownloadStatus(size=episode.size)
        )
        pending = episode.input in self._download_pending
        compact = label.has_css_class("nab-download-status-compact")
        description = "Preparing download…" if pending else status.label
        subtitle_row = getattr(label, "download_subtitle_row", None)
        if subtitle_row is not None:
            row, subtitle = subtitle_row
            row.set_subtitle(f"{subtitle} · {description}")
            label.set_visible(False)
        elif compact:
            percent = min(99, int(100 * status.done / status.size)) if status.size else 0
            text = ("Preparing…" if pending else "Failed" if status.error else
                    "Ready" if status.ready else f"{percent}%" if status.done or status.wanted else "")
            label.set_text(text)
            label.set_visible(bool(text))
        else:
            label.set_text(description)
        label.set_tooltip_text(description)
        from nab.torrent import is_available
        button.set_visible(not status.ready and (not status.wanted or bool(status.error))
                           and not pending)
        button.set_sensitive(is_available() and not pending and not status.ready
                             and (not status.wanted or bool(status.error)))
        bar.set_fraction(min(1.0, status.done / status.size) if status.size else 0.0)
        bar.set_visible(status.wanted and not status.ready and not compact
                        and subtitle_row is None)
        if status.ready:
            label.add_css_class("success")
        else:
            label.remove_css_class("success")

    def _download_control(
        self, episode: Episode, *, compact: bool = False,
        subtitle_row: tuple[Adw.ActionRow, str] | None = None,
    ) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_valign(Gtk.Align.CENTER)
        if compact:
            box.add_css_class("nab-card-download")
        if subtitle_row is not None:
            box.set_size_request(32, -1)
        label = _caption("", xalign=0.0)
        label.download_subtitle_row = subtitle_row
        label.set_hexpand(not compact)
        if compact:
            label.add_css_class("nab-download-status-compact")
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(24)
        button = Gtk.Button(icon_name="folder-download-symbolic")
        button.add_css_class("flat")
        button.set_tooltip_text("Download in Background")
        button.connect("clicked", lambda _b: self._download(episode.input))
        bar = _progress_bar(0, width=48)
        box.append(label)
        box.append(bar)
        box.append(button)
        self._download_widgets.append((episode, label, button, bar))
        self._update_download(episode, label, button, bar)
        return box

    def describe(self, input: str) -> str | None:
        """A human title for `input` if it's in the library — `Show · S01E02 · Name`."""
        found = self._by_input.get(input)
        if found is None:
            return None
        title, episode = found
        if title.kind is Kind.MOVIE and episode in title.episodes:
            return title.name
        parts = [title.name, episode.label, episode.display_name]
        return " · ".join(p for p in parts if p)

    def poster_for(self, input: str) -> Gtk.Widget | None:
        """A thumbnail of the title `input` belongs to, if it's in the library."""
        found = self._by_input.get(input)
        return _poster(found[0], _THUMB_SIZE, variant="thumb") if found else None

    def show_title_for(self, input: str) -> bool:
        """Open the page of the title `input` belongs to. False if it has none."""
        found = self._by_input.get(input)
        if found is None:
            return False
        title, _ = found
        if title.kind is Kind.MOVIE:
            return False
        self._open_title(title)
        return True

    def backfill_async(self) -> None:
        """Shelve torrents from history that predate the library.

        Reads each one's metadata from resume data or its .torrent file on a
        worker thread — never the swarm — and records what it finds. Runs
        once per start; torrents already known (removed ones included) are
        skipped.
        """
        from nab.torrent import is_available
        if not is_available():
            return
        known = self._store.known_sources()
        sources = [
            base
            for base in dict.fromkeys(
                split_torrent_fragment(i)[0] for i in self._history.torrent_inputs()
            )
            if base not in known
        ]
        if not sources:
            return

        def worker():
            from nab.torrent.engine import read_cached_info
            found = []
            for source in sources:
                try:
                    info = read_cached_info(source)
                except Exception:
                    log.exception("couldn't read cached metadata for %s", source)
                    continue
                if info is not None:
                    found.append((source, info))
            GLib.idle_add(self._apply_backfill, found)

        threading.Thread(target=worker, name="library-backfill", daemon=True).start()

    def _apply_backfill(self, found) -> bool:
        for source, info in found:
            self._store.add(source, info, reveal=False)
        log.info("library backfill shelved %d torrent(s)", len(found))
        if found:
            self.refresh()
        return False

    # --------------------------------------------------------------- root page

    def _build_root(self, header: Gtk.Widget) -> Adw.NavigationPage:
        empty = Adw.StatusPage()
        empty.set_icon_name("video-x-generic-symbolic")
        empty.set_title("Nab anything")
        empty.set_description(
            "Paste a URL, magnet, or file path above and press Enter — "
            "a .torrent file works too. Torrents you nab collect here, "
            "ready to pick up where you left off."
        )

        self._root_scrolled = Gtk.ScrolledWindow()
        self._root_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._root_stack = Gtk.Stack()
        self._root_stack.add_named(empty, "empty")
        self._root_stack.add_named(self._root_scrolled, "shelf")

        self._root_toolbar = Adw.ToolbarView()
        self._root_toolbar.add_top_bar(header)
        self._root_toolbar.set_content(self._root_stack)
        return Adw.NavigationPage(child=self._root_toolbar, title="Library", tag=_ROOT_TAG)

    def _fill_root(self) -> None:
        resumable = [
            t for t in self._catalog
            if (n := t.next_up) is not None
            and (n.in_progress or (t.kind is Kind.SHOW and t.started))
        ][:_CONTINUE_LIMIT]
        style.light_room(self._root_toolbar, resumable[0].key if resumable else None)

        if not self._catalog:
            self._root_stack.set_visible_child_name("empty")
            return
        self._root_stack.set_visible_child_name("shelf")

        page, box = _page_box(width=_LIBRARY_WIDTH)
        if resumable:
            box.append(self._build_spotlight(resumable[0]))
            if others := resumable[1:]:
                box.append(_section("Also watching", self._build_tiles(others)))

        shelf = Gtk.FlowBox()
        shelf.set_selection_mode(Gtk.SelectionMode.NONE)
        shelf.set_homogeneous(True)
        shelf.set_valign(Gtk.Align.START)
        shelf.set_halign(Gtk.Align.START)
        shelf.set_min_children_per_line(2)
        shelf.set_max_children_per_line(12)
        shelf.set_column_spacing(24)
        shelf.set_row_spacing(28)
        shelf.connect("child-activated", self._on_card_activated)
        for title in self._catalog:
            shelf.append(self._card(title))
        box.append(_section("Library", shelf))

        _replace_preserving_scroll(self._root_scrolled, page)

    def _build_spotlight(self, title: Title) -> Gtk.Widget:
        """The head of the shelf: the title being watched, set large."""
        episode = title.next_up
        assert episode is not None
        spotlight = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        spotlight.set_margin_top(28)

        kicker = Gtk.Label(label="Continue watching", xalign=0.0)
        kicker.add_css_class("nab-kicker")
        spotlight.append(kicker)

        name = Gtk.Label(label=title.name, xalign=0.0)
        name.set_wrap(True)
        name.add_css_class("nab-display")
        name.add_css_class("spotlight")
        spotlight.append(name)

        if detail := _resume_detail(title, episode):
            lede = Gtk.Label(label=detail, xalign=0.0)
            lede.set_wrap(True)
            lede.add_css_class("nab-lede")
            spotlight.append(lede)

        if episode.in_progress:
            bar = _progress_bar(episode.fraction, width=_HERO_PROGRESS_WIDTH)
            bar.set_margin_top(10)
            spotlight.append(bar)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        actions.set_margin_top(16)
        actions.append(self._play_button(title))
        if title.kind is Kind.SHOW:
            episodes = Gtk.Button(label="All episodes")
            episodes.add_css_class("nab-secondary")
            episodes.connect("clicked", lambda _b: self._open_title(title))
            actions.append(episodes)
        spotlight.append(actions)
        return spotlight

    def _build_tiles(self, titles: list[Title]) -> Gtk.Widget:
        tiles = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        for title in titles:
            tiles.append(self._continue_tile(title))
        return tiles

    def _continue_tile(self, title: Title) -> Gtk.Widget:
        episode = title.next_up
        assert episode is not None
        name = Gtk.Label(label=title.name, xalign=0.0)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.add_css_class("nab-tile-name")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_valign(Gtk.Align.CENTER)
        text.append(name)
        detail = _caption(_resume_detail(title, episode), xalign=0.0)
        detail.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(detail)

        thumb = _poster(title, _THUMB_SIZE, variant="thumb")
        thumb.set_valign(Gtk.Align.CENTER)
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        content.append(thumb)
        content.append(text)

        tile = Gtk.Button(child=content)
        tile.add_css_class("flat")
        tile.add_css_class("nab-tile")
        tile.set_tooltip_text(f"{'Resume' if episode.in_progress else 'Play'} {episode.label}".strip())
        tile.connect("clicked", lambda _b: self._play(episode.input))
        return tile

    def _card(self, title: Title) -> Gtk.FlowBoxChild:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_valign(Gtk.Align.START)
        box.append(_poster(title, _CARD_SIZE, variant="card"))
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.add_css_class("nab-card-footer")
        caption = _caption(_card_caption(title), xalign=0.0)
        caption.set_hexpand(True)
        caption.set_max_width_chars(1)
        caption.set_ellipsize(Pango.EllipsizeMode.END)
        footer.append(caption)
        if title.kind is Kind.MOVIE:
            movie = title.episodes[0]
            footer.append(details_button(
                movie.file_name, movie.progress.media_info if movie.progress else None
            ))
            footer.append(self._download_control(title.episodes[0], compact=True))
        box.append(footer)
        if title.kind is Kind.MOVIE:
            movie = title.episodes[0]
            quality = media_description(movie.file_name, movie.progress.media_info if movie.progress else None)
            if quality:
                label = _caption(quality, xalign=0)
                label.set_ellipsize(Pango.EllipsizeMode.END)
                label.set_max_width_chars(1)
                label.set_tooltip_text(quality)
                box.append(label)

        child = Gtk.FlowBoxChild(child=box)
        child.add_css_class("nab-card")
        child.set_tooltip_text(title.name)
        child.title_key = title.key

        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self._on_card_context, child, title)
        child.add_controller(click)
        return child

    def _on_card_context(self, _gesture, _n, x: float, y: float, child, title: Title) -> None:
        popover = Gtk.PopoverMenu.new_from_model(_title_menu(title))
        popover.set_parent(child)
        popover.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _on_card_activated(self, _box: Gtk.FlowBox, child: Gtk.FlowBoxChild) -> None:
        title = self._titles.get(getattr(child, "title_key", ""))
        if title is None:
            return
        if title.kind is Kind.MOVIE:
            # A movie is one thing to watch; its card plays (or resumes) it.
            self._play(title.episodes[0].input)
        else:
            self._open_title(title)

    # -------------------------------------------------------------- title page

    def _open_title(self, title: Title) -> None:
        open_page = self._title_page
        if open_page is not None and open_page[2] == title.key and (
            self._nav.get_visible_page() is open_page[0]
        ):
            return
        self._nav.pop_to_tag(_ROOT_TAG)

        menu_button = Gtk.MenuButton(icon_name="view-more-symbolic")
        menu_button.set_tooltip_text("More")
        menu_button.set_menu_model(_title_menu(title))
        header = Adw.HeaderBar()
        # The page leads with the title in display type; don't say it twice.
        header.set_show_title(False)
        header.add_css_class("flat")
        header.pack_end(menu_button)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(self._build_title_content(title))

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(scrolled)
        style.light_room(toolbar, title.key)
        page = Adw.NavigationPage(child=toolbar, title=title.name, tag=f"title:{title.key}")
        page.menu_button = menu_button
        page.connect("shown", self._on_title_shown)
        self._title_page = (page, scrolled, title.key)
        self._nav.push(page)

    def _on_title_shown(self, _page: Adw.NavigationPage) -> None:
        # Land on the episode the user is most likely after.
        if self._focus_row is not None:
            self._focus_row.grab_focus()

    def _on_popped(self, _nav, page: Adw.NavigationPage) -> None:
        if self._title_page is not None and self._title_page[0] is page:
            self._title_page = None

    def _build_title_content(self, title: Title) -> Gtk.Widget:
        self._focus_row = None

        page, box = _page_box(width=_TITLE_WIDTH)
        box.append(self._build_hero(title))

        next_up = title.next_up
        for season in title.seasons:
            quality, differences = group_quality([
                (e.file_name, e.progress.media_info if e.progress else None)
                for e in season.episodes
            ])
            rows = self._episode_list()
            for episode, difference in zip(season.episodes, differences):
                row = self._episode_row(
                    episode, up_next=episode is next_up, quality_difference=difference
                )
                if episode is next_up:
                    self._focus_row = row
                rows.append(row)
            heading = (
                f"Season {season.number}" if season.number is not None else "Episodes"
            )
            note = f"{season.watched_count} of {len(season.episodes)} watched"
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            if quality:
                has_hints = any(not e.progress or not e.progress.media_info for e in season.episodes)
                provenance = " · Includes filename hints" if has_hints else ""
                label = _caption(f"Typical quality · {quality}{provenance}", xalign=0)
                label.set_wrap(True)
                label.set_tooltip_text(
                    "Common video properties from playback and filename hints. "
                    "Only differences appear beside individual episodes. "
                    "Open an episode’s More menu for its full media details."
                )
                content.append(label)
            content.append(rows)
            box.append(_section(heading, content, note=note))

        if title.extras:
            expander = Adw.ExpanderRow(
                title=f"{len(title.extras)} video{'s' if len(title.extras) != 1 else ''}",
                subtitle="Samples, featurettes and other bonus material",
            )
            for extra in title.extras:
                expander.add_row(self._episode_row(extra, up_next=False))
            rows = self._episode_list()
            rows.append(expander)
            box.append(_section("Extras", rows))

        return page

    @staticmethod
    def _episode_list() -> Gtk.ListBox:
        rows = Gtk.ListBox()
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        rows.add_css_class("nab-episodes")
        return rows

    def _build_hero(self, title: Title) -> Gtk.Widget:
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info.set_valign(Gtk.Align.END)
        info.set_hexpand(True)

        name = Gtk.Label(label=title.name, xalign=0.0)
        name.set_wrap(True)
        name.add_css_class("nab-display")
        info.append(name)

        meta = [str(title.year) if title.year else "", title.season_span]
        if title.kind is Kind.SHOW:
            meta.append(_episode_count(title))
        meta.append(_format_size(title.total_size))
        lede = Gtk.Label(label=" · ".join(m for m in meta if m), xalign=0.0)
        lede.set_wrap(True)
        lede.add_css_class("nab-lede")
        info.append(lede)

        if title.kind is Kind.MOVIE:
            primary = title.episodes[0]
            measured = primary.progress.media_info if primary.progress else None
            quality = media_description(primary.file_name, measured)
            technical = Gtk.Box(spacing=8)
            technical.append(details_button(primary.file_name, measured))
            if quality:
                label = _caption(quality, xalign=0)
                label.set_wrap(True)
                technical.append(label)
            info.append(technical)

        if title.kind is Kind.SHOW and title.started:
            progress = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            progress.set_margin_top(8)
            progress.append(_progress_bar(title.fraction, width=_HERO_PROGRESS_WIDTH))
            progress.append(_caption(f"{title.watched_count} of {len(title.episodes)} watched"))
            info.append(progress)

        button = self._play_button(title)
        button.set_margin_top(12)
        info.append(button)

        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=32)
        hero.append(_poster(title, _HERO_SIZE, variant="hero"))
        hero.append(info)
        return hero

    def _play_button(self, title: Title) -> Gtk.Button:
        verb, episode = self._primary_action(title)
        label = f"{verb} {episode.label}" if title.kind is Kind.SHOW else verb
        button = Gtk.Button(child=Adw.ButtonContent(
            icon_name="media-playback-start-symbolic", label=label
        ))
        button.add_css_class("nab-primary")
        button.set_halign(Gtk.Align.START)
        button.connect("clicked", lambda _b: self._play(episode.input))
        return button

    @staticmethod
    def _primary_action(title: Title) -> tuple[str, Episode]:
        next_up = title.next_up
        if next_up is None:
            return "Watch Again", title.episodes[0]
        if next_up.in_progress:
            return "Resume", next_up
        if title.started:
            return "Continue", next_up
        return "Play", next_up

    def _episode_row(
        self, episode: Episode, *, up_next: bool, quality_difference: str = ""
    ) -> Adw.ActionRow:
        playing = self._current_input is not None and self._current_input in episode.inputs
        row = Adw.ActionRow(title=episode.display_name, use_markup=False, activatable=True)
        subtitle = _episode_subtitle(episode, playing=playing, up_next=up_next)
        if quality_difference:
            subtitle = f"{subtitle} · {quality_difference}"
        row.set_subtitle(subtitle)
        row.set_tooltip_text(episode.file_name)
        row.add_suffix(self._download_control(episode, subtitle_row=(row, subtitle)))

        watch_status = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        watch_status.set_size_request(_ROW_PROGRESS_WIDTH, -1)
        watch_status.set_valign(Gtk.Align.CENTER)
        watch_status.set_halign(Gtk.Align.CENTER)
        row.add_suffix(watch_status)

        if episode.number is not None:
            number = Gtk.Label(label=str(episode.number), xalign=1.0)
            number.add_css_class("nab-episode-number")
            number.add_css_class("numeric")
            row.add_prefix(number)

        if playing:
            row.add_css_class("nab-playing")
            watch_status.append(Gtk.Image.new_from_icon_name("media-playback-start-symbolic"))
        elif episode.in_progress:
            watch_status.append(_progress_bar(episode.fraction, width=_ROW_PROGRESS_WIDTH))
        elif episode.watched:
            icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
            icon.add_css_class("nab-row-mark")
            icon.set_tooltip_text("Watched")
            watch_status.append(icon)
            row.add_css_class("nab-watched")

        menu = Gio.Menu()
        menu.append_item(_menu_item("Media Details", "media-details", episode.input))
        if episode.watched or episode.in_progress:
            menu.append_item(_menu_item("Mark as Unwatched", "mark-unwatched", episode.input))
        if not episode.watched:
            menu.append_item(_menu_item("Mark as Watched", "mark-watched", episode.input))
        more = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=menu)
        more.set_valign(Gtk.Align.CENTER)
        more.add_css_class("flat")
        more.add_css_class("nab-reveal")
        more.set_tooltip_text("More")
        row.add_suffix(more)

        row.connect("activated", lambda _r: self._play(episode.input))
        return row

    # ---------------------------------------------------------------- actions

    def _build_actions(self) -> Gio.SimpleActionGroup:
        group = Gio.SimpleActionGroup()
        handlers = {
            "artwork": self._change_artwork,
            "media-details": self._show_media_details,
            "mark-watched": lambda input: self._mark_episodes([input], True),
            "mark-unwatched": lambda input: self._mark_episodes([input], False),
            "title-watched": lambda key: self._mark_title(key, True),
            "title-unwatched": lambda key: self._mark_title(key, False),
            "remove": self._remove_title,
            "delete-files": self._delete_title_files,
        }
        for name, handler in handlers.items():
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect(
                "activate", lambda _a, param, h=handler: h(param.get_string())
            )
            group.add_action(action)
        return group

    def _change_artwork(self, key: str) -> None:
        title = self._titles.get(key)
        if title is None:
            return
        token = artwork.settings().get("token", "")
        if not token:
            self._add_toast(Adw.Toast(title="Add a TMDB token in Preferences → Artwork first"))
            return
        kind = "movie" if title.kind is Kind.MOVIE else "tv"
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, "set_margin_" + side)(18)
        entry = Gtk.SearchEntry(text=title.name, placeholder_text="Movie or show title")
        box.append(entry)
        status = Gtk.Label(label="Search for a title, then select its artwork.", wrap=True)
        box.append(status)
        results = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(results)
        box.append(scroll)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(box)
        dialog = Adw.Dialog(title="Change match", content_width=440, content_height=500)
        dialog.set_child(toolbar)
        generation = [0]

        def clear():
            while (child := results.get_first_child()) is not None:
                results.remove(child)

        def selected(result):
            status.set_label("Downloading artwork…")
            def work():
                try:
                    artwork.choose(key, kind, title.name, title.year, result)
                except (OSError, ValueError) as exc:
                    GLib.idle_add(status.set_label, artwork.error_message(exc))
                    return
                def done():
                    self.refresh()
                    dialog.close()
                    return False
                GLib.idle_add(done)
            threading.Thread(target=work, daemon=True).start()

        def search(_entry):
            generation[0] += 1
            current = generation[0]
            clear()
            status.set_label("Searching…")
            query = entry.get_text().strip()
            def populate(items, error):
                if current != generation[0]:
                    return False
                clear()
                status.set_label(error or ("Select a title" if items else "No artwork found"))
                for result in items:
                    name = result.get("title") or result.get("name", "")
                    date = result.get("release_date") or result.get("first_air_date", "")
                    button = Gtk.Button(label=f"{name} ({date[:4] or 'unknown year'})")
                    button.connect("clicked", lambda _b, r=result: selected(r))
                    results.append(button)
                return False
            def work():
                try:
                    items = [r for r in artwork.search(query, kind, token) if r.get("poster_path")]
                    GLib.idle_add(populate, items, None)
                except (OSError, ValueError, TypeError) as exc:
                    GLib.idle_add(populate, [], artwork.error_message(exc))
            threading.Thread(target=work, daemon=True).start()
        entry.connect("activate", search)
        dialog.present(self._nav)
        search(entry)

    def _show_media_details(self, input: str) -> None:
        found = self._by_input.get(input)
        if found is None:
            return
        title, episode = found
        measured = episode.progress.media_info if episode.progress else None
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(
            title="Media details", subtitle=f"{title.name} · {episode.label}".strip(" ·")
        ))
        toolbar.add_top_bar(header)
        toolbar.set_content(details_content(episode.file_name, measured))
        dialog = Adw.Dialog(title="Media details", content_width=400, content_height=560)
        dialog.set_child(toolbar)
        dialog.present(self._nav)

    def _set_watched(self, episode: Episode, watched: bool) -> None:
        # Unwatching has to clear every copy: any finished one counts.
        for input in episode.inputs if not watched else (episode.input,):
            self._history.set_watched(
                input,
                source_type=classify(input).value,
                title=episode.file_name,
                watched=watched,
            )

    def _mark_episodes(self, inputs: list[str], watched: bool) -> None:
        for input in inputs:
            found = self._by_input.get(input)
            if found is not None:
                self._set_watched(found[1], watched)
        self.refresh()

    def _mark_title(self, key: str, watched: bool) -> None:
        title = self._titles.get(key)
        if title is None:
            return
        for episode in title.episodes:
            if episode.watched != watched or (not watched and episode.in_progress):
                self._set_watched(episode, watched)
        self.refresh()

    def _delete_title_files(self, key: str) -> None:
        title = self._titles.get(key)
        if title is None or self._deleting_files:
            return
        dialog = Adw.AlertDialog(
            heading=f'Delete downloads for “{title.name}”?',
            body=(
                "Permanently delete all downloaded files for this title, including "
                "every season, release and bundled file. This cannot be undone. "
                "Background downloads for this title will stop. Stop playback of "
                "this title first.\n\n"
                "The title and your watch history will stay in the library, "
                "and you can download it again."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete Files")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response):
            if response != "delete" or self._deleting_files:
                return
            torrents = [
                (t.info_hash, t.source) for t in self._store.torrents()
                if t.info_hash in title.info_hashes
            ]
            self._deleting_files = True
            self._add_toast(Adw.Toast.new("Deleting downloaded files…"))

            def worker():
                error = None
                try:
                    from nab.torrent import is_available
                    if not is_available():
                        raise RuntimeError("Install libtorrent to delete downloads from Nab.")
                    from nab.torrent.engine import delete_downloads
                    delete_downloads(torrents)
                except Exception as exc:
                    log.exception("couldn't delete downloads")
                    error = str(exc)
                GLib.idle_add(self._on_files_deleted, title.name, error)

            threading.Thread(target=worker, name="delete-downloads", daemon=True).start()

        dialog.connect("response", on_response)
        dialog.present(self._nav)

    def _on_files_deleted(self, name: str, error: str | None) -> bool:
        self._deleting_files = False
        self.refresh()
        if error:
            dialog = Adw.AlertDialog(heading="Couldn't delete all downloaded files", body=error)
            dialog.add_response("close", "Close")
            dialog.set_close_response("close")
            dialog.present(self._nav)
        else:
            self._add_toast(Adw.Toast.new(f'Deleted downloads for “{name}”'))
        return False

    def _remove_title(self, key: str) -> None:
        title = self._titles.get(key)
        if title is None:
            return
        hashes = list(title.info_hashes)
        self._store.set_hidden(hashes, True)
        self.refresh()

        toast = Adw.Toast.new(f"Removed “{title.name}” from the library")
        toast.set_button_label("Undo")
        toast.connect("button-clicked", lambda _t: self._undo_remove(hashes))
        self._add_toast(toast)

    def _undo_remove(self, hashes: list[str]) -> None:
        self._store.set_hidden(hashes, False)
        self.refresh()


def _replace_preserving_scroll(scrolled: Gtk.ScrolledWindow, child: Gtk.Widget) -> None:
    """Swap `scrolled`'s content without jumping back to the top."""
    adjustment = scrolled.get_vadjustment()
    value = adjustment.get_value()
    scrolled.set_child(child)
    if value <= 0:
        return

    def restore() -> bool:
        adjustment.set_value(value)
        return False

    # The new child hasn't been measured yet, so the adjustment's range is
    # stale; restore once layout has caught up.
    GLib.idle_add(restore)

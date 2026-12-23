"""Transport-bar widget + logic for navigating a detected series.

Detection itself is pure (``nab.series``); this controller wires it to the
live source — scanning a local directory on a worker thread, or reading the
open torrent's file list — and owns the prev/next buttons and episode picker.
Switching episodes is delegated back to the window via callbacks, and what
the series holds is there for the asking (`lineup`).
"""

import logging
import threading
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

from nab import MEDIA_EXTENSIONS  # noqa: E402
from nab.library.catalog import Episode  # noqa: E402
from nab.resolver import ResolvedSource, SourceType  # noqa: E402
from nab.resolver.source import join_torrent_fragment, split_torrent_fragment  # noqa: E402
from nab.series import SeriesItem, SeriesView, detect_series  # noqa: E402

log = logging.getLogger(__name__)


def _is_media_filename(name: str) -> bool:
    return Path(name).suffix.lower() in MEDIA_EXTENSIONS


def _torrent_engine():
    """Return the torrent engine, or None if libtorrent isn't installed."""
    from nab.torrent import is_available
    if not is_available():
        return None
    from nab.torrent.engine import get_engine
    return get_engine()


class SeriesNavigator:
    """Owns the series prev/next + picker widgets and their detection logic."""

    def __init__(
        self,
        *,
        play_input: Callable[[str], None],
        save_position: Callable[[], None],
        on_change: Callable[[], None],
        run_around: Callable[[str], tuple[list[Episode], int] | None] = lambda _input: None,
    ) -> None:
        self._play_input = play_input
        self._save_position = save_position
        self._on_change = on_change
        # The library's episodes around an input, for one alone in its torrent.
        self._run_around = run_around
        # What plays each file of a series that spans torrents, by name.
        self._run_inputs: dict[str, str] = {}
        self._current_source: ResolvedSource | None = None
        self._current_series: SeriesView | None = None
        # False while the current source's series is still being detected.
        self._settled = True
        self._token = 0
        self._build_widgets()

    def _build_widgets(self) -> None:
        self.prev_button = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        self.prev_button.add_css_class("flat")
        self.prev_button.add_css_class("circular")
        self.prev_button.set_valign(Gtk.Align.CENTER)
        self.prev_button.set_tooltip_text("Previous in series")
        self.prev_button.connect("clicked", self._on_prev_clicked)

        self.popover = Gtk.Popover()
        self.menu_button = Gtk.MenuButton()
        self.menu_button.set_has_frame(False)
        self.menu_button.set_valign(Gtk.Align.CENTER)
        self.menu_button.set_tooltip_text("Show all in series")
        self.menu_button.set_popover(self.popover)

        self.next_button = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        self.next_button.add_css_class("flat")
        self.next_button.add_css_class("circular")
        self.next_button.set_valign(Gtk.Align.CENTER)
        self.next_button.set_tooltip_text("Next in series")
        self.next_button.connect("clicked", self._on_next_clicked)

        self._widgets = (
            self.prev_button,
            self.menu_button,
            self.next_button,
        )
        for w in self._widgets:
            w.set_visible(False)

    def update(self, source: ResolvedSource) -> None:
        """Refresh the series widget for the active source.

        Local files trigger filesystem-backed detection on a worker thread.
        Torrents resolve immediately from the (already-loaded) torrent file
        list. Other source types just hide the widget.
        """
        self._current_source = source
        self._settled = False
        self._run_inputs = {}
        self._token += 1
        token = self._token

        if source.source_type is SourceType.LOCAL_FILE:
            path = Path(source.playable_url)

            def worker():
                try:
                    siblings = [
                        p.name
                        for p in path.parent.iterdir()
                        if p.is_file()
                        and p.name != path.name
                        and _is_media_filename(p.name)
                    ]
                    view = detect_series(path.name, siblings)
                except OSError:
                    log.exception("series detection failed for %s", path)
                    view = None
                GLib.idle_add(self._apply, view, token)

            threading.Thread(target=worker, name="series-detect", daemon=True).start()
            return

        if source.source_type.is_torrent:
            view = self._torrent_series_view(source)
            self._apply(view, token)
            return

        self._apply(None, token)

    def library_changed(self) -> None:
        """Take in episodes the library has gained around the current one."""
        source, view = self._current_source, self._current_series
        if source is None or not self._settled or not source.source_type.is_torrent:
            return
        if view is not None and view.ordered and not self._run_inputs:
            return  # the torrent itself is the series
        run = self._library_series_view(source)
        if run is not None and run != view:
            self._apply(run, self._token)

    def _library_series_view(self, source: ResolvedSource) -> SeriesView | None:
        """The series `source` continues in other torrents, by the library."""
        run = self._run_around(source.original_input)
        if run is None:
            return None
        episodes, current = run
        self._run_inputs = {e.file_name: e.input for e in episodes}
        # The copy being played, which needn't be the one the library prefers.
        self._run_inputs[episodes[current].file_name] = source.original_input
        return SeriesView(
            items=tuple(SeriesItem(e.file_name, e.number or 0) for e in episodes),
            current_index=current,
        )

    def _torrent_series_view(self, source: ResolvedSource) -> SeriesView | None:
        """Build the series view for the currently-open torrent.

        An episode that is a torrent of its own is placed among the rest of
        its season in the library. Failing that too, falls back to a synthetic
        "all videos in torrent" view — every bundled file is intentional, so
        the user always gets a picker for a multi-file torrent.
        """
        engine = _torrent_engine()
        if engine is None:
            return None
        info = engine.current_info()
        if info is None:
            return None
        if len(info.video_files) < 2:
            return self._library_series_view(source)

        _, requested_sub_path = split_torrent_fragment(source.original_input)
        current = None
        if requested_sub_path is not None:
            current = info.by_sub_path(requested_sub_path)
        if current is None:
            current = info.by_index(engine.current_file_index())
        if current is None:
            return None
        current_name = current.name

        all_names = [f.name for f in info.video_files]
        siblings = [n for n in all_names if n != current_name]
        view = detect_series(current_name, siblings)
        if view is None:
            view = self._library_series_view(source)
        if view is not None:
            return view

        # Synthetic fallback: position-numbered list of every video file.
        items = tuple(
            SeriesItem(name=n, number=i + 1) for i, n in enumerate(all_names)
        )
        current_index = next(
            i for i, n in enumerate(all_names) if n == current_name
        )
        return SeriesView(items=items, current_index=current_index, ordered=False)

    @property
    def settled(self) -> bool:
        """Whether the current source's series has been worked out yet."""
        return self._settled

    def lineup(self) -> tuple[list[str], int] | None:
        """The series as inputs to play, in order, and which one is current.

        None when the current source isn't an episode of anything, including
        a torrent whose files are only listed together for the picker: those
        are things to choose between, not to watch one after another.
        """
        source, view = self._current_source, self._current_series
        if source is None or view is None or not self._settled or not view.ordered:
            return None
        inputs: list[str] = []
        current = 0
        for index, item in enumerate(view.items):
            if index == view.current_index:
                current = len(inputs)
                # As it was played, which is what history knows it by.
                inputs.append(source.original_input)
            elif (sibling := self._sibling_input(source, item.name)) is not None:
                inputs.append(sibling)
        return inputs, current

    def upcoming_torrents(self, count: int) -> list[str]:
        """The next `count` episodes, when the series continues in other torrents.

        Empty when the open torrent holds the series itself: the engine then
        downloads ahead within it (see ``TorrentEngine.select_file``).
        """
        lineup = self.lineup() if self._run_inputs else None
        if lineup is None:
            return []
        inputs, current = lineup
        return inputs[current + 1 : current + 1 + max(count, 0)]

    def _apply(self, view: SeriesView | None, token: int) -> bool:
        # Drop stale results from a previous file.
        if token != self._token:
            return False
        self._current_series = view
        self._settled = True
        show = view is not None
        for w in self._widgets:
            w.set_visible(show)
        if view is not None:
            self.prev_button.set_sensitive(view.prev is not None)
            self.next_button.set_sensitive(view.next is not None)
            self.menu_button.set_label(f"{view.current_index + 1} of {len(view.items)}")
            self._build_popover(view)
        self._on_change()
        return False

    def _build_popover(self, view: SeriesView) -> None:
        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.add_css_class("navigation-sidebar")
        for i, item in enumerate(view.items):
            row = Gtk.ListBoxRow()
            label = Gtk.Label(label=item.name, xalign=0.0)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_margin_start(8)
            label.set_margin_end(8)
            label.set_margin_top(6)
            label.set_margin_bottom(6)
            if i == view.current_index:
                label.add_css_class("heading")
            row.set_child(label)
            row.item_name = item.name
            listbox.append(row)
        listbox.connect("row-activated", self._on_row_activated)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_min_content_width(320)
        scrolled.set_max_content_height(420)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_child(listbox)
        self.popover.set_child(scrolled)

    def _on_prev_clicked(self, _b: Gtk.Button) -> None:
        if self._current_series is None:
            return
        item = self._current_series.prev
        if item is not None:
            self._switch_to_sibling(item.name)

    def _on_next_clicked(self, _b: Gtk.Button) -> None:
        if self._current_series is None:
            return
        item = self._current_series.next
        if item is not None:
            self._switch_to_sibling(item.name)

    def _on_row_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        name = getattr(row, "item_name", None)
        if name is None:
            return
        self.popover.popdown()
        self._switch_to_sibling(name)

    def _sibling_input(self, source: ResolvedSource, sibling_name: str) -> str | None:
        """What to play for the file named `sibling_name` alongside `source`.

        A local file is the path next door. A torrent's is its own source
        naming the sibling's sub-path — the engine's info-hash cache turns
        the second open_torrent into a no-op, so there's no metadata wait —
        unless the series spans torrents, when the library knows its input.
        None when the sibling can't be found there (any more).
        """
        if source.source_type is SourceType.LOCAL_FILE:
            return str(Path(source.playable_url).parent / sibling_name)

        if (input := self._run_inputs.get(sibling_name)) is not None:
            return input

        if source.source_type.is_torrent:
            engine = _torrent_engine()
            info = engine.current_info() if engine is not None else None
            if info is None:
                return None
            target = info.by_name(sibling_name)
            if target is None:
                log.warning("series row %r not found in torrent", sibling_name)
                return None
            base_uri, _ = split_torrent_fragment(source.original_input)
            return join_torrent_fragment(base_uri, target.sub_path)

        return None

    def _switch_to_sibling(self, sibling_name: str) -> None:
        """Play the sibling identified by ``sibling_name`` inside the current source."""
        source = self._current_source
        if source is None:
            return
        sibling = self._sibling_input(source, sibling_name)
        if sibling is None:
            return
        if source.source_type.is_torrent:
            # Persist the outgoing episode's position before we swap files.
            self._save_position()
        self._play_input(sibling)

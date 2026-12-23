"""The search page: releases the indexers have for a title, a click from playing.

A navigation page pushed over the library. It carries its own input bar so a
search can be refined in place, lists results most-seeded first — the ones
that start soonest — and hands the chosen one back to the window to nab or to
download in the background. Results are shown as each indexer answers.
"""

import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from nab import style  # noqa: E402
from nab.media import quality_tag  # noqa: E402
from nab.search.model import SearchResult  # noqa: E402
from nab.search.providers import Provider  # noqa: E402
from nab.search.query import SearchOutcome, search  # noqa: E402
from nab.search.scope import Scope, read_scope  # noqa: E402
from nab.search.season import SeasonPick, assemble_seasons  # noqa: E402
from nab.torrent.stats_view import format_size  # noqa: E402

_PAGE_TAG = "search"
_PAGE_WIDTH = 920
_ENTRY_WIDTH = 640
# Day counts at which an age steps up to the next unit.
_AGE_UNITS = ((365, "year"), (30, "month"), (7, "week"), (1, "day"))

_BUSY, _RESULTS, _MESSAGE = "busy", "results", "message"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _names(names: Sequence[str]) -> str:
    """`A`, `A and B`, `A, B and C`."""
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))


def format_age(added: datetime, now: datetime | None = None) -> str:
    """How long ago a release was listed, to its largest whole unit."""
    days = ((now or datetime.now(UTC)) - added).days
    for span, unit in _AGE_UNITS:
        if days >= span:
            return f"{_plural(days // span, unit)} ago"
    return "today"


def describe(result: SearchResult, now: datetime | None = None) -> str:
    """A result's second line: how big, from where, how old."""
    parts = [
        format_size(result.size) if result.size else None,
        result.origin,
        format_age(result.added, now) if result.added else None,
    ]
    return " · ".join(p for p in parts if p)


def summarise(outcome: SearchOutcome) -> str:
    """The line over the results: how many, and what's missing from them."""
    parts = [f"{_plural(len(outcome.results), 'release')}, most seeded first"]
    if outcome.pending:
        parts.append(f"still asking {_names(outcome.pending)}…")
    parts += [str(failure) for failure in outcome.failures]
    return " · ".join(parts)


def _spans(numbers: Sequence[int]) -> str:
    """`1–3, 5` for 1, 2, 3 and 5."""
    spans: list[list[int]] = []
    for number in numbers:
        if spans and number == spans[-1][1] + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in spans)


def describe_season(pick: SeasonPick) -> str:
    """A season's second line: which episodes, how big, and what isn't there."""
    parts = [f"Episodes {_spans([number for number, _ in pick.episodes])}"]
    if pick.size:
        parts.append(format_size(pick.size))
    if pick.missing:
        parts.append(f"missing {_spans(pick.missing)}")
    return " · ".join(parts)


class SearchView:
    """Owns the search page and the search behind it."""

    def __init__(
        self,
        *,
        play: Callable[[SearchResult], None],
        download: Callable[[SearchResult], None],
        play_season: Callable[[SeasonPick], None],
        download_season: Callable[[SeasonPick], None],
        submit: Callable[[str], None],
        providers: Callable[[], Sequence[Provider]],
        run: Callable[..., SearchOutcome] = search,
    ) -> None:
        self._play = play
        self._download = download
        self._play_season = play_season
        self._download_season = download_season
        self._submit = submit
        self._providers = providers
        self._run = run
        self._query = ""
        self._results: tuple[SearchResult, ...] = ()
        # Bumped by every search, so a slow one can't overwrite a newer.
        self._generation = 0

        self._entry = Gtk.Entry()
        self._entry.add_css_class("nab-omnibox")
        self._entry.set_placeholder_text("Search for a film or show…")
        self._entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.PRIMARY, "system-search-symbolic"
        )
        self._entry.set_hexpand(True)
        self._entry.connect("activate", self._on_entry_activate)

        header = Adw.HeaderBar()
        header.add_css_class("flat")
        header.set_title_widget(
            Adw.Clamp(maximum_size=_ENTRY_WIDTH, child=self._entry, hexpand=True)
        )

        self._stack = Gtk.Stack()
        self._stack.add_named(self._build_busy(), _BUSY)
        self._stack.add_named(self._build_results(), _RESULTS)
        self._message = Adw.StatusPage()
        self._retry = Gtk.Button(label="Try Again", halign=Gtk.Align.CENTER)
        self._retry.add_css_class("nab-secondary")
        self._retry.connect("clicked", lambda _b: self.search(self._query))
        self._message.set_child(self._retry)
        self._stack.add_named(self._message, _MESSAGE)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(self._stack)
        style.light_room(toolbar, None)
        self.page = Adw.NavigationPage(child=toolbar, title="Search", tag=_PAGE_TAG)

    # ---------------------------------------------------------------- building

    def _build_busy(self) -> Gtk.Widget:
        spinner = Adw.Spinner()
        spinner.set_size_request(32, 32)
        self._busy_label = Gtk.Label()
        self._busy_label.add_css_class("nab-caption")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_valign(Gtk.Align.CENTER)
        box.append(spinner)
        box.append(self._busy_label)
        return box

    def _build_results(self) -> Gtk.Widget:
        self._heading = Gtk.Label(xalign=0.0, wrap=True)
        self._heading.add_css_class("nab-section-title")
        self._summary = Gtk.Label(xalign=0.0, wrap=True)
        self._summary.add_css_class("nab-caption")
        self._list = self._build_list()
        self._season_list = self._build_list()
        seasons_heading = Gtk.Label(label="Whole seasons", xalign=0.0)
        seasons_heading.add_css_class("nab-section-title")
        seasons_note = Gtk.Label(
            label="Put together from single episodes, one release for each",
            xalign=0.0, wrap=True,
        )
        seasons_note.add_css_class("nab-caption")
        self._seasons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._seasons.append(seasons_heading)
        self._seasons.append(seasons_note)
        self._season_list.set_margin_top(14)
        self._seasons.append(self._season_list)
        self._seasons.set_visible(False)

        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        titles.append(self._heading)
        titles.append(self._summary)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(20)
        box.set_margin_bottom(48)
        box.set_margin_start(32)
        box.set_margin_end(32)
        box.append(self._seasons)
        box.append(titles)
        box.append(self._list)

        clamp = Adw.Clamp(maximum_size=_PAGE_WIDTH, tightening_threshold=_PAGE_WIDTH)
        clamp.set_child(box)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(clamp)
        return scrolled

    @staticmethod
    def _build_list() -> Gtk.ListBox:
        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.add_css_class("nab-results")
        return listbox

    @staticmethod
    def _scope_label(scope: Scope | None) -> Gtk.Label:
        """What a release covers: whole seasons stand out, episodes stay quiet."""
        label = Gtk.Label(label=scope.label if scope else "")
        label.set_valign(Gtk.Align.CENTER)
        label.add_css_class("nab-result-scope")
        if scope is not None and scope.whole:
            label.add_css_class("whole")
        return label

    def _result_row(self, result: SearchResult, scope: Gtk.Widget | None) -> Adw.ActionRow:
        return self._row(
            result.title, describe(result), quality_tag(result.title, None),
            seeders=result.seeders,
            seeders_hint=f"{_plural(result.leechers, 'peer')} downloading",
            hint=result.title,
            scope=scope,
            play=lambda: self._play(result),
            download=lambda: self._download(result),
            download_hint="Download in Background",
        )

    def _season_row(self, pick: SeasonPick) -> Adw.ActionRow:
        return self._row(
            f"{pick.show} · Season {pick.season}", describe_season(pick), pick.quality,
            seeders=pick.seeders,
            seeders_hint="On its least seeded episode",
            # Which releases it settled on, for whoever wants to check.
            hint="\n".join(r.title for r in pick.results),
            play=lambda: self._play_season(pick),
            download=lambda: self._download_season(pick),
            download_hint=f"Download All {len(pick.episodes)} Episodes in Background",
        )

    @staticmethod
    def _row(
        title: str, subtitle: str, quality: str, *,
        seeders: int, seeders_hint: str, hint: str,
        play: Callable[[], None], download: Callable[[], None], download_hint: str,
        scope: Gtk.Widget | None = None,
    ) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, use_markup=False, activatable=True)
        row.set_title_lines(2)
        row.set_subtitle(subtitle)
        row.set_tooltip_text(hint)

        # Prefixes stack up leftwards, so the one next to the title goes first.
        if scope is not None:
            row.add_prefix(scope)
        tag = Gtk.Label(label=quality)
        tag.add_css_class("nab-result-quality")
        row.add_prefix(tag)

        health = Gtk.Label(
            label=_plural(seeders, "seeder") if seeders else "No seeders", xalign=1.0
        )
        health.add_css_class("nab-caption")
        health.add_css_class("numeric")
        health.set_tooltip_text(seeders_hint)
        row.add_suffix(health)
        if not seeders:
            # Listed, but with nobody to fetch it from it may never start.
            row.add_css_class("nab-unseeded")

        button = Gtk.Button(icon_name="folder-download-symbolic")
        button.set_valign(Gtk.Align.CENTER)
        button.add_css_class("flat")
        button.set_tooltip_text(download_hint)
        button.connect("clicked", lambda _b: download())
        row.add_suffix(button)

        row.connect("activated", lambda _r: play())
        return row

    # ------------------------------------------------------------- public API

    def search(self, query: str) -> None:
        """Look `query` up, replacing whatever the page was showing."""
        query = query.strip()
        if not query:
            return
        self._generation += 1
        generation = self._generation
        self._query = query
        self._results = ()
        self._entry.set_text(query)
        self._entry.set_position(-1)
        self.page.set_title(f"Search — {query}")

        providers = tuple(self._providers())
        if not providers:
            self._show_message(
                "edit-find-symbolic", "Search is switched off",
                "Turn an indexer on in Preferences → Search.", retry=False,
            )
            return
        self._busy_label.set_label(f"Asking {_names([p.name for p in providers])}…")
        self._stack.set_visible_child_name(_BUSY)

        def on_update(outcome: SearchOutcome) -> None:
            GLib.idle_add(self._show, generation, outcome)

        threading.Thread(
            target=self._run, args=(query, providers, on_update),
            name="search", daemon=True,
        ).start()

    # ---------------------------------------------------------------- showing

    def _on_entry_activate(self, entry: Gtk.Entry) -> None:
        if text := entry.get_text().strip():
            self._submit(text)

    def _show(self, generation: int, outcome: SearchOutcome) -> bool:
        if generation != self._generation:
            return False  # a newer search has the page
        if outcome.results:
            self._show_results(outcome)
        elif not outcome.done:
            pass  # nothing yet, and someone may still have it
        elif outcome.failures:
            self._show_message(
                "network-offline-symbolic", "Couldn't search",
                ". ".join(map(str, outcome.failures)) + ".", retry=True,
            )
        else:
            self._show_message(
                "edit-find-symbolic", "Nothing found",
                f"No video torrents match “{self._query}”. Try fewer words, "
                "or the title a release would use.", retry=False,
            )
        return False

    def _show_message(self, icon: str, title: str, description: str, *, retry: bool) -> None:
        self._message.set_icon_name(icon)
        self._message.set_title(title)
        self._message.set_description(GLib.markup_escape_text(description))
        self._retry.set_visible(retry)
        self._stack.set_visible_child_name(_MESSAGE)

    def _show_results(self, outcome: SearchOutcome) -> None:
        self._heading.set_label(f"Results for “{self._query}”")
        self._summary.set_label(summarise(outcome))
        if outcome.results != self._results:
            focused = self._focused_hash()
            self._results = outcome.results
            self._list.remove_all()
            scopes = [read_scope(r.title) for r in outcome.results]
            # Among films alone there's nothing to tell apart.
            columns = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            for result, scope in zip(outcome.results, scopes):
                label = self._scope_label(scope) if any(scopes) else None
                if label is not None:
                    columns.add_widget(label)
                self._list.append(self._result_row(result, label))
            seasons = assemble_seasons(outcome.results)
            self._season_list.remove_all()
            for pick in seasons:
                self._season_list.append(self._season_row(pick))
            self._seasons.set_visible(bool(seasons))
            self._restore_focus(focused)
        self._stack.set_visible_child_name(_RESULTS)

    def _focused_hash(self) -> str | None:
        row = self._list.get_focus_child()
        if isinstance(row, Gtk.ListBoxRow) and 0 <= row.get_index() < len(self._results):
            return self._results[row.get_index()].info_hash
        return None

    def _restore_focus(self, info_hash: str | None) -> None:
        """Put the keyboard on a result, so Enter plays it.

        The row that had it keeps it across a re-list; a first listing lands
        on the top result unless the user has gone back to typing.
        """
        index = next(
            (i for i, r in enumerate(self._results) if r.info_hash == info_hash), None
        )
        if index is None:
            if self._entry.get_text().strip() != self._query:
                return
            index = 0
        if (row := self._list.get_row_at_index(index)) is not None:
            row.grab_focus()

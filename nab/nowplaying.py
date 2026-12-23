"""The dock beneath the library, and the strip above it.

The dock is what's loading or playing — and, for a torrent, how the download is
going — wherever the user is in the library, so browsing never hides it. It lays
out the window's seek row, transport and tools around the title, which is a
button back to the show it belongs to; the live torrent dashboard sits in a
popover off a compact transfer readout. With nothing on, it folds away.

The background-download strip stays independent of it: a torrent finishing its
queue after the stream ended is still using the network whatever else plays, so
it's always on show and can always be called off.
"""

from collections.abc import Callable, Iterable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango  # noqa: E402

from nab.torrent.stats_view import (  # noqa: E402
    TorrentStatsView,
    format_rate,
    format_size,
)


_DOWNLOAD_PROGRESS_WIDTH = 140


def _strip_text() -> tuple[Gtk.Widget, Gtk.Label, Gtk.Label]:
    """A title over a status line. Returns ``(box, title, status)``."""
    title = Gtk.Label(xalign=0.0)
    title.set_ellipsize(Pango.EllipsizeMode.END)
    title.add_css_class("nab-dock-text")
    status = Gtk.Label(xalign=0.0)
    status.set_ellipsize(Pango.EllipsizeMode.END)
    status.set_wrap(True)
    status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    status.set_lines(3)
    status.add_css_class("nab-caption")
    status.add_css_class("numeric")

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    box.set_valign(Gtk.Align.CENTER)
    box.append(title)
    box.append(status)
    return box, title, status


class NowPlayingBar:
    def __init__(
        self,
        *,
        seek: Gtk.Widget,
        transport: Gtk.Widget,
        tools: Iterable[Gtk.Widget],
        on_open: Callable[[], None],
    ) -> None:
        text, self._title, self._status = _strip_text()

        self._spinner = Adw.Spinner()
        self._spinner.set_visible(False)

        self._artwork = Adw.Bin()
        self._artwork.set_visible(False)

        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        content.append(self._spinner)
        content.append(self._artwork)
        content.append(text)

        self._open_button = Gtk.Button(child=content)
        self._open_button.add_css_class("flat")
        self._open_button.set_halign(Gtk.Align.START)
        self._open_button.set_valign(Gtk.Align.CENTER)
        self._open_button.connect("clicked", lambda _b: on_open())

        self.torrent_stats = TorrentStatsView()
        self.torrent_stats.widget.set_margin_top(12)
        self.torrent_stats.widget.set_margin_bottom(12)
        self.torrent_stats.widget.set_margin_start(12)
        self.torrent_stats.widget.set_margin_end(12)
        self.torrent_stats.widget.set_size_request(380, -1)
        popover = Gtk.Popover(child=self.torrent_stats.widget)

        self._transfer = Gtk.MenuButton(popover=popover)
        self._transfer.set_always_show_arrow(True)
        self._transfer.add_css_class("flat")
        self._transfer.add_css_class("numeric")
        self._transfer.set_valign(Gtk.Align.CENTER)
        self._transfer.set_tooltip_text("Torrent transfer")
        self._transfer.set_visible(False)

        end = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        end.set_halign(Gtk.Align.END)
        end.append(self._transfer)
        for tool in tools:
            end.append(tool)

        controls = Gtk.CenterBox()
        controls.set_start_widget(self._open_button)
        controls.set_center_widget(transport)
        controls.set_end_widget(end)

        seek.set_margin_start(12)
        seek.set_margin_end(12)
        seek.set_margin_top(6)
        controls.set_margin_start(8)
        controls.set_margin_end(16)
        controls.set_margin_bottom(10)

        dock = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        dock.add_css_class("nab-dock")
        dock.append(seek)
        dock.append(controls)

        self.widget: Gtk.Widget = Gtk.Revealer(child=dock)
        self.widget.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)

    def show(self, title: str, status: str, *, busy: bool = False) -> None:
        self._title.set_text(title)
        self._title.set_tooltip_text(title)
        self._status.set_text(status)
        self._status.set_tooltip_text(status)
        self._spinner.set_visible(busy)
        self.widget.set_reveal_child(True)

    def set_title(self, title: str) -> None:
        self._title.set_text(title)
        self._title.set_tooltip_text(title)

    def set_status(self, status: str, *, busy: bool = False) -> None:
        self._status.set_text(status)
        self._status.set_tooltip_text(status)
        self._spinner.set_visible(busy)

    def set_artwork(self, artwork: Gtk.Widget | None) -> None:
        """Show a thumbnail beside the title; None when there's nothing to show."""
        self._artwork.set_child(artwork)
        self._artwork.set_visible(artwork is not None)

    def set_openable(self, openable: bool) -> None:
        """Whether the title links to a page in the library.

        Not by making it insensitive: unlinked or not, it's still what's playing,
        and has to stay readable.
        """
        self._open_button.set_can_target(openable)
        self._open_button.set_focusable(openable)
        self._open_button.set_tooltip_text("Show in library" if openable else None)

    def hide(self) -> None:
        self.stop_torrent()
        self.widget.set_reveal_child(False)

    def start_torrent(self) -> None:
        self.torrent_stats.reset()
        self._transfer.remove_css_class("warning")
        self._transfer.set_tooltip_text("Show torrent transfer details")
        self._transfer.set_label("Buffering…")
        self._transfer.set_visible(True)

    def update_torrent(self, status) -> None:
        """Refresh from a ``TorrentStatus`` snapshot."""
        self.torrent_stats.update(status)
        if status.problem:
            self._transfer.set_label("Download needs attention")
            self._transfer.set_tooltip_text(status.problem)
            self._transfer.add_css_class("warning")
            return
        self._transfer.remove_css_class("warning")
        self._transfer.set_tooltip_text("Show torrent transfer details")
        label = f"↓ {format_rate(status.download_rate)}"
        if status.total_wanted > 0:
            done = min(1.0, status.total_done / status.total_wanted)
            if done < 1.0:
                label = f"{done * 100:.0f}% · {label}"
            else:
                label = "Downloaded"
        self._transfer.set_label(label)

    def stop_torrent(self) -> None:
        self._transfer.set_visible(False)
        self._transfer.popdown()


def background_fraction(status) -> float:
    """How much of a ``BackgroundStatus`` queue is in, 0..1."""
    if status.total_wanted <= 0:
        return 0.0
    return min(1.0, status.total_done / status.total_wanted)


def background_summary(status, *, release: str = "") -> str:
    """A ``BackgroundStatus`` as one line: the figures first, then whose they are."""
    parts = []
    if status.total_wanted > 0:
        parts.append(
            f"{background_fraction(status) * 100:.0f}% of "
            f"{format_size(status.total_wanted)}"
        )
    if status.yielding:
        # Otherwise a download cut to a trickle just looks like a bad swarm.
        parts.append("slowed for playback")
    parts += [
        f"↓ {format_rate(status.download_rate)}",
        f"↑ {format_rate(status.upload_rate)}",
        f"{status.num_peers} peer{'' if status.num_peers == 1 else 's'}",
    ]
    if release:
        parts.append(f"from {release}")
    return " · ".join(parts)


class BackgroundDownloadBar:
    def __init__(self, *, on_cancel: Callable[[], None]) -> None:
        text, self._title, self._status = _strip_text()
        text.set_hexpand(True)

        cancel = Gtk.Button.new_from_icon_name("process-stop-symbolic")
        cancel.add_css_class("flat")
        cancel.add_css_class("circular")
        cancel.set_valign(Gtk.Align.CENTER)
        cancel.set_tooltip_text("Stop all background downloads")
        cancel.connect("clicked", lambda _b: on_cancel())

        icon = Gtk.Image.new_from_icon_name("folder-download-symbolic")
        icon.set_opacity(0.7)

        self._progress = Gtk.ProgressBar()
        self._progress.add_css_class("nab-progress")
        self._progress.add_css_class("faint")
        self._progress.set_valign(Gtk.Align.CENTER)
        self._progress.set_size_request(_DOWNLOAD_PROGRESS_WIDTH, -1)

        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        strip.add_css_class("nab-dock")
        strip.append(icon)
        strip.append(text)
        strip.append(self._progress)
        strip.append(cancel)
        icon.set_margin_start(16)
        cancel.set_margin_end(16)
        text.set_margin_top(8)
        text.set_margin_bottom(8)

        self.widget: Gtk.Widget = Gtk.Revealer(child=strip)
        self.widget.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)

    @property
    def shown(self) -> bool:
        return self.widget.get_reveal_child()

    def update(self, title: str, status, *, release: str = "") -> None:
        """Refresh from a ``BackgroundStatus`` snapshot and make sure it's on show.

        `release` is the torrent's own name, for when `title` alone would read
        the same as what's in the dock.
        """
        label = f"Downloading {title}"
        self._title.set_text(label)
        self._title.set_tooltip_text(label)
        self._progress.set_fraction(background_fraction(status))
        message = status.problem or background_summary(status, release=release)
        self._status.set_text(message)
        self._status.set_tooltip_text(message)
        if status.problem:
            self._status.add_css_class("warning")
        else:
            self._status.remove_css_class("warning")
        self.widget.set_reveal_child(True)

    def hide(self) -> None:
        self.widget.set_reveal_child(False)

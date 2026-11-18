"""Live torrent transfer stats, rendered as a small dashboard.

Shown in the now-playing strip's popover while a torrent streams. Holds no
libtorrent dependency — it just reads attributes off whatever status snapshot
it's handed (see ``TorrentStatus`` in :mod:`nab.torrent.engine`), so it imports
cleanly even when libtorrent isn't installed.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402


def format_size(num_bytes: float) -> str:
    n = max(0.0, float(num_bytes))
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.0f} KB"
    return f"{n:.0f} B"


def format_rate(bytes_per_sec: float) -> str:
    return f"{format_size(bytes_per_sec)}/s"


def _stat_tile(caption: str) -> tuple[Gtk.Widget, Gtk.Label]:
    """A value over its caption. Returns ``(tile, value_label)``."""
    value = Gtk.Label(label="—")
    value.add_css_class("nab-stat-value")
    value.add_css_class("numeric")

    cap = Gtk.Label(label=caption)
    cap.add_css_class("nab-caption")

    tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    tile.append(value)
    tile.append(cap)
    return tile, value


class TorrentStatsView:
    """Progress bar + speed / swarm tiles, refreshed from a status snapshot."""

    def __init__(self) -> None:
        self._summary = Gtk.Label(xalign=0.0)
        self._summary.add_css_class("heading")
        self._summary.add_css_class("numeric")
        self._problem = Gtk.Label(xalign=0.0, wrap=True, max_width_chars=55)
        self._problem.add_css_class("warning")

        self._progress = Gtk.ProgressBar()
        self._progress.add_css_class("nab-progress")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18, homogeneous=True)
        labels: list[Gtk.Label] = []
        for caption in ("Download", "Upload", "Peers", "Seeds"):
            tile, value = _stat_tile(caption)
            row.append(tile)
            labels.append(value)
        self._down, self._up, self._peers, self._seeds = labels

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        outer.append(self._summary)
        outer.append(self._problem)
        outer.append(self._progress)
        row.set_margin_top(8)
        outer.append(row)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(440)
        clamp.set_child(outer)
        self.widget: Gtk.Widget = clamp

        self.reset()

    def reset(self) -> None:
        """Blank the tiles back to placeholders (no transfer data yet)."""
        self._progress.set_fraction(0.0)
        self._summary.set_text("Buffering…")
        self._problem.set_text("")
        self._problem.set_visible(False)
        for label in (self._down, self._up, self._peers, self._seeds):
            label.set_text("—")

    def update(self, st) -> None:
        """Refresh from a ``TorrentStatus`` snapshot."""
        self._problem.set_text(st.problem)
        self._problem.set_visible(bool(st.problem))
        self._down.set_text(format_rate(st.download_rate))
        self._up.set_text(format_rate(st.upload_rate))
        self._peers.set_text(str(st.num_peers))
        self._seeds.set_text(str(st.num_seeds))
        if st.total_wanted > 0:
            frac = min(1.0, st.total_done / st.total_wanted)
            self._progress.set_fraction(frac)
            self._summary.set_text(f"{frac * 100:.0f}% of {format_size(st.total_wanted)}")
        else:
            self._progress.set_fraction(0.0)
            self._summary.set_text("Buffering…")

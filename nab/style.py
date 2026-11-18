"""The app's look: its stylesheet, and the light each title is seen in.

Torrents come without artwork, so every title gets a *grade*: a film-style pair
of lights picked stably from its key. Its poster is lit with the grade, and so
is the page it leads, which is enough to make a shelf scannable at a glance and
give each show a room of its own.
"""

import zlib
from itertools import product
from pathlib import Path
from typing import NamedTuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

_STYLESHEET = Path(__file__).with_name("style.css")
# Laid over every grade: the look of film, and it hides gradient banding on dark.
_GRAIN = f'url("{Path(__file__).with_name("grain.png").as_uri()}")'
_GRADE_PREFIX = "nab-grade-"
_ROOM_CLASS = "nab-room"


class _Grade(NamedTuple):
    base: str  # the shadows; dark enough everywhere to carry white text
    key: str   # the main light
    fill: str  # the light it bounces off


_GRADES = (
    _Grade("#1c0a0e", "#c9343f", "#6b1236"),  # noir crimson
    _Grade("#06161d", "#1f8fa0", "#c9702f"),  # teal and tungsten
    _Grade("#150a22", "#8146d6", "#c93f8c"),  # neon
    _Grade("#1d1006", "#d98c2b", "#8a3414"),  # sodium vapour
    _Grade("#07131f", "#3274c9", "#1b3a78"),  # blue hour
    _Grade("#08170f", "#3a9c63", "#b8a63f"),  # overgrown
    _Grade("#1a0812", "#c73f73", "#e08a4f"),  # last light
    _Grade("#0e1016", "#71809e", "#2c3550"),  # overcast steel
    _Grade("#170e09", "#ab6a3e", "#d9a86c"),  # tobacco
    _Grade("#05171a", "#21ab9c", "#1d5375"),  # deep water
    _Grade("#110a1e", "#4f53cc", "#a33fb3"),  # ultraviolet
    _Grade("#17130a", "#b79a36", "#5c6a2b"),  # old film
)

# Where the lights sit: (key, fill). Only ever posters, so these are tuned for a
# 2:3 frame with the title anchored at the bottom.
_LIGHTS = (
    ("25% 10%", "95% 65%"),
    ("80% 5%", "5% 60%"),
    ("50% 0%", "100% 95%"),
    ("100% 30%", "0% 15%"),
)

_VARIANTS = tuple(product(_GRADES, _LIGHTS))


def _variant_rules() -> str:
    """One class per grade and lighting, for a poster or a room to wear."""
    rules = [f"""
.{_ROOM_CLASS} {{
    background-image:
        {_GRAIN},
        radial-gradient(ellipse 70% 520px at 50% -80px, alpha(white, 0.06), alpha(white, 0));
}}"""]
    for i, (grade, (key_at, fill_at)) in enumerate(_VARIANTS):
        rules.append(f"""
.nab-poster.{_GRADE_PREFIX}{i} {{
    background-color: {grade.base};
    background-image:
        {_GRAIN},
        radial-gradient(circle at {key_at}, {grade.key}, alpha({grade.key}, 0) 85%),
        radial-gradient(circle at {fill_at}, {grade.fill}, alpha({grade.fill}, 0) 80%);
}}
.{_ROOM_CLASS}.{_GRADE_PREFIX}{i} {{
    background-image:
        {_GRAIN},
        radial-gradient(ellipse 62% 560px at 22% -60px, alpha({grade.key}, 0.34), alpha({grade.key}, 0)),
        radial-gradient(ellipse 52% 460px at 86% -40px, alpha({grade.fill}, 0.26), alpha({grade.fill}, 0));
}}""")
    return "".join(rules)


def install() -> None:
    """Apply Nab's look to the default display. Call once, at startup."""
    # Video belongs in a dark room, whatever the desktop's doing.
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    provider = Gtk.CssProvider()
    provider.load_from_string(_STYLESHEET.read_text(encoding="utf-8") + _variant_rules())
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


def grade_class(key: str) -> str:
    """The lighting class for a title, stable across runs."""
    return f"{_GRADE_PREFIX}{zlib.crc32(key.encode()) % len(_VARIANTS)}"


def light_room(widget: Gtk.Widget, key: str | None) -> None:
    """Light `widget` as a room in the title `key`'s grade, or put the lights out."""
    for css in widget.get_css_classes():
        if css.startswith(_GRADE_PREFIX):
            widget.remove_css_class(css)
    widget.add_css_class(_ROOM_CLASS)
    if key is not None:
        widget.add_css_class(grade_class(key))

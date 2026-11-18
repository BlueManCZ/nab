"""Shared media summary and details controls for history and the library."""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from nab.media import from_filename, summary  # noqa: E402


def media_description(filename: str, measured: dict | None) -> str:
    text = summary(measured if measured else from_filename(filename))
    return f"{text} · From filename" if text and not measured else text


def details_button(filename: str, measured: dict | None) -> Gtk.MenuButton:
    button = Gtk.MenuButton(icon_name="dialog-information-symbolic")
    button.add_css_class("flat")
    button.add_css_class("nab-media-info")
    button.set_tooltip_text("Media details")
    button.set_valign(Gtk.Align.CENTER)

    def create_popup(menu_button):
        popover = Gtk.Popover(child=details_content(filename, measured))
        menu_button.set_popover(popover)

    button.set_create_popup_func(create_popup)
    return button


def details_content(filename: str, measured: dict | None) -> Gtk.ScrolledWindow:
    """The same file description in a popover or an episode details dialog."""
    info = measured if measured else from_filename(filename)
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    for edge in ("top", "bottom", "start", "end"):
        getattr(content, f"set_margin_{edge}")(16)

    def label(text, css=None):
        widget = Gtk.Label(label=text, xalign=0)
        widget.set_wrap(True)
        widget.set_max_width_chars(38)
        if css:
            widget.add_css_class(css)
        content.append(widget)

    label("Media details", "nab-section-title")
    label("Read by mpv during playback" if measured else "Filename hints · Play this file to read its media details.", "nab-caption")
    for key, title in (("resolution", "Resolution"), ("container", "Container"), ("video_codec", "Video codec"), ("dynamic_range", "Dynamic range"), ("bit_depth", "Bit depth"), ("frame_rate", "Frame rate"), ("pixel_format", "Pixel format"), ("color_primaries", "Color primaries")):
        if info.get(key):
            label(f"{title}  ·  {info[key]}")
        elif key not in {"pixel_format", "color_primaries"}:
            label(f"{title}  ·  {'Not reported' if measured else 'Not known yet'}", "nab-caption")
    for key, title in (("audio", "Audio tracks"), ("subtitles", "Subtitle tracks")):
        tracks = info.get(key)
        label(f"{title}{f' ({len(tracks)})' if tracks is not None else ''}", "nab-kicker")
        if tracks is None:
            label("Not known yet", "nab-caption")
        elif not tracks:
            label("None reported", "nab-caption")
        else:
            for index, track in enumerate(tracks, 1):
                label(f"{index}. {track}")
    label(filename, "nab-caption")
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scrolled.set_min_content_width(280)
    scrolled.set_max_content_height(440)
    scrolled.set_propagate_natural_height(True)
    scrolled.set_child(content)
    return scrolled

"""Nab's keyboard shortcuts: one table, both registered and shown from here."""

from typing import NamedTuple
from xml.sax.saxutils import escape

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


class Shortcut(NamedTuple):
    title: str
    action: str
    keys: tuple[str, ...]  # GTK accelerators


SHORTCUTS: dict[str, tuple[Shortcut, ...]] = {
    "Watch": (
        Shortcut("Type or paste a link", "win.focus-input", ("<Control>l",)),
        Shortcut("Open a file", "win.open-file", ("<Control>o",)),
        Shortcut("Show or hide the watch history", "win.show-history", ("<Control>h",)),
    ),
    "Nab": (
        Shortcut("Preferences", "app.preferences", ("<Control>comma",)),
        Shortcut(
            "Keyboard shortcuts", "win.show-help-overlay", ("<Control>question", "F1")
        ),
        Shortcut("Quit", "window.close", ("<Control>q", "<Control>w")),
    ),
}


def register(application: Gtk.Application) -> None:
    for shortcuts in SHORTCUTS.values():
        for shortcut in shortcuts:
            application.set_accels_for_action(shortcut.action, shortcut.keys)


def build_window() -> Gtk.ShortcutsWindow:
    """The window listing them, for Gtk.ApplicationWindow.set_help_overlay()."""
    # Gtk.Builder, because the widgets offer no other way to be filled in.
    # Adw.ShortcutsDialog would, but needs a newer libadwaita than Nab does.
    groups = "".join(
        f"""
        <child><object class="GtkShortcutsGroup">
          <property name="title">{escape(name)}</property>
          {"".join(
              f'''<child><object class="GtkShortcutsShortcut">
                <property name="title">{escape(s.title)}</property>
                <property name="accelerator">{escape(" ".join(s.keys))}</property>
              </object></child>'''
              for s in shortcuts
          )}
        </object></child>"""
        for name, shortcuts in SHORTCUTS.items()
    )
    builder = Gtk.Builder.new_from_string(
        f"""<interface><object class="GtkShortcutsWindow" id="window">
          <property name="modal">true</property>
          <child><object class="GtkShortcutsSection">{groups}</object></child>
        </object></interface>""",
        -1,
    )
    return builder.get_object("window")

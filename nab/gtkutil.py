"""Small shared GTK helpers."""

import logging

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

log = logging.getLogger(__name__)


def log_dialog_error(exc: GLib.Error, what: str) -> None:
    """Log a file-dialog GError, staying quiet when the user just dismissed it."""
    if exc.code != Gtk.DialogError.DISMISSED:
        log.warning("%s failed: %s", what, exc.message)


def plain_toast(text: str) -> Adw.Toast:
    """A toast showing `text` as is: a title may hold an `&`, which isn't markup."""
    return Adw.Toast(title=text, use_markup=False)


def input_for(file: Gio.File) -> str:
    """What to nab for a file, or a link, that another app handed over."""
    target = file.get_path() or file.get_uri()
    # GIO normalises `magnet:?xt=...` into `magnet:///?xt=...` when wrapping it
    # in a GFile (it inserts an empty authority). The resolver matches the
    # standard `magnet:?` form, so undo it here.
    if target.startswith("magnet:///"):
        target = "magnet:" + target[len("magnet:///"):]
    return target

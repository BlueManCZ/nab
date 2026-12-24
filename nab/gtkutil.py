"""Small shared GTK helpers."""

import logging

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

log = logging.getLogger(__name__)


def log_dialog_error(exc: GLib.Error, what: str) -> None:
    """Log a file-dialog GError, staying quiet when the user just dismissed it."""
    if exc.code != Gtk.DialogError.DISMISSED:
        log.warning("%s failed: %s", what, exc.message)


def plain_toast(text: str) -> Adw.Toast:
    """A toast showing `text` as is: a title may hold an `&`, which isn't markup."""
    return Adw.Toast(title=text, use_markup=False)

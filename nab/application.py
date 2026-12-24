import logging
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from nab import APP_ID, __version__, bug_report, shortcuts, style
from nab.gtkutil import input_for, log_dialog_error
from nab.preferences import NabPreferencesWindow
from nab.window import NabWindow

log = logging.getLogger(__name__)


class NabApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self._window: NabWindow | None = None

        prefs_action = Gio.SimpleAction.new("preferences", None)
        prefs_action.connect("activate", self._on_preferences)
        self.add_action(prefs_action)

        page_action = Gio.SimpleAction.new("preferences-page", GLib.VariantType.new("s"))
        page_action.connect("activate", lambda _a, page: self.show_preferences(page.get_string()))
        self.add_action(page_action)

        report_action = Gio.SimpleAction.new("report-bug", None)
        report_action.connect("activate", self._on_report_bug)
        self.add_action(report_action)

        about_action = Gio.SimpleAction.new("about", None)
        about_action.connect("activate", self._on_about)
        self.add_action(about_action)

    def do_startup(self) -> None:  # type: ignore[override]
        Adw.Application.do_startup(self)
        style.install()
        # Nab's own icon, for when it runs without being installed.
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            str(Path(__file__).with_name("data") / "icons")
        )
        Gtk.Window.set_default_icon_name(APP_ID)
        shortcuts.register(self)

    def do_activate(self) -> None:  # type: ignore[override]
        if self._window is None:
            self._window = NabWindow(application=self)
        self._window.present()

    def do_open(self, files, n_files, hint):  # type: ignore[override]
        self.do_activate()
        if files and self._window is not None:
            self._window.queue_initial_play(input_for(files[0]))

    def _on_preferences(self, _action, _param) -> None:
        self.show_preferences()

    def show_preferences(self, page: str | None = None) -> None:
        """Open Preferences, on the page named `page` if one is given."""
        win = NabPreferencesWindow(
            transient_for=self._window,
            artwork_changed=lambda: self._window.library.refresh() if self._window else None,
            ambient_changed=lambda: self._window.reload_ambient() if self._window else None,
            search_changed=lambda: self._window.reload_search() if self._window else None,
            crop_changed=lambda: self._window.reload_crop() if self._window else None,
        )
        win.connect("close-request", lambda *_: self._window.library.refresh() if self._window else None)
        if page is not None:
            win.set_visible_page_name(page)
        win.present()

    def _on_report_bug(self, _action, _param) -> None:
        """Open a new issue in the browser. Nothing is sent until it's submitted."""

        def opened(launcher: Gtk.UriLauncher, result: Gio.AsyncResult) -> None:
            try:
                launcher.launch_finish(result)
            except GLib.Error as exc:
                log_dialog_error(exc, "opening the bug report")

        Gtk.UriLauncher.new(bug_report.report_url()).launch(self._window, None, opened)

    def _on_about(self, _action, _param) -> None:
        about = Adw.AboutDialog(
            application_name="Nab",
            application_icon=APP_ID,
            version=__version__,
            license_type=Gtk.License.GPL_3_0,
            website=bug_report.REPOSITORY,
            issue_url=bug_report.report_url(),
            debug_info=bug_report.versions(),
        )
        about.add_legal_section(
            "TMDB", None, Gtk.License.CUSTOM,
            'This product uses the TMDB API but is not endorsed or certified by TMDB. '
            '<a href="https://www.themoviedb.org">The Movie Database</a>',
        )
        about.add_link("TMDB credits", "nab:tmdb-credits")
        about.connect("activate-link", self._on_about_link)
        about.present(self._window)

    def _on_about_link(self, about, uri: str) -> bool:
        if uri != "nab:tmdb-credits":
            return False
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, "set_margin_" + side)(24)
        logo = Gtk.Picture.new_for_filename(str(Path(__file__).with_name("tmdb-logo.svg")))
        logo.set_size_request(180, 40)
        logo.set_content_fit(Gtk.ContentFit.CONTAIN)
        box.append(logo)
        box.append(Gtk.Label(
            label="This product uses the TMDB API but is not endorsed or certified by TMDB.",
            wrap=True, max_width_chars=40,
        ))
        box.append(Gtk.LinkButton(uri="https://www.themoviedb.org", label="The Movie Database"))
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(box)
        dialog = Adw.Dialog(title="Artwork credits", content_width=360)
        dialog.set_child(toolbar)
        dialog.present(about)
        return True

    def do_shutdown(self) -> None:  # type: ignore[override]
        if self._window is not None:
            self._window.shutdown_player()
        Adw.Application.do_shutdown(self)

"""GTK-owned posters must still receive artwork after Python wrappers are collected."""

import gc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import GLib, Gtk  # noqa: E402

from nab import artwork  # noqa: E402
from nab.library.catalog import Kind  # noqa: E402
from nab.library.view import _poster  # noqa: E402


class ArtworkWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Gtk.init()

    def test_delayed_artwork_reaches_gtk_owned_cards(self):
        image = Path(__file__).resolve().parents[1] / 'nab' / 'grain.png'
        for variant, fraction in [('thumb', 0), ('card', 0.5), ('hero', 1)]:
            with self.subTest(variant=variant):
                parent = Gtk.Box()
                callbacks = []
                title = SimpleNamespace(key='probe', name='Probe', year=2020,
                                        kind=Kind.MOVIE, fraction=fraction)
                with patch.object(artwork, 'request', side_effect=lambda *args: callbacks.append(args[-1])), \
                     patch.object(artwork, 'status', return_value='Poster cached'):
                    # As in the real grid, only GTK retains the returned widget.
                    parent.append(_poster(title, (160, 240), variant=variant))
                    gc.collect()
                    before = (
                        parent.get_first_child().measure(Gtk.Orientation.HORIZONTAL, -1)[:2],
                        parent.get_first_child().measure(Gtk.Orientation.VERTICAL, 160)[:2],
                    )
                    callbacks.pop()(image)
                    while GLib.MainContext.default().pending():
                        GLib.MainContext.default().iteration(False)
                    overlay = parent.get_first_child()
                    picture = overlay.get_child()
                    while picture is not None and not isinstance(picture, Gtk.Picture):
                        picture = picture.get_next_sibling()
                    self.assertIsNotNone(picture)
                    self.assertIsNotNone(picture.get_paintable())
                    self.assertEqual(overlay.measure(Gtk.Orientation.HORIZONTAL, -1)[:2], before[0])
                    self.assertEqual(overlay.measure(Gtk.Orientation.VERTICAL, 160)[:2], before[1])
                    self.assertEqual(overlay.get_tooltip_text(), 'Poster cached')
                    if variant != 'thumb':
                        # Replacing the placeholder must retain progress/watched overlays.
                        self.assertIsNotNone(picture.get_next_sibling())
                    parent.remove(overlay)


if __name__ == '__main__':
    unittest.main()

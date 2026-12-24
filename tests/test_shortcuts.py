"""Shortcuts reach real actions, and dropped things are played, not looked up."""

import unittest
from unittest.mock import Mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, Gtk

from nab.gtkutil import input_for
from nab.shortcuts import SHORTCUTS, build_window
from nab.window import NabWindow

MAGNET = f"magnet:?xt=urn:btih:{'a' * 40}&dn=Probe"


class ShortcutTests(unittest.TestCase):
    def test_every_key_is_valid_and_used_once(self):
        keys = [key for group in SHORTCUTS.values() for s in group for key in s.keys]
        self.assertEqual(len(keys), len(set(keys)))
        for key in keys:
            with self.subTest(key):
                parsed, keyval, _modifiers = Gtk.accelerator_parse(key)
                self.assertTrue(parsed)
                self.assertNotEqual(keyval, 0)

    def test_the_window_listing_them_can_be_built(self):
        Gtk.init()
        self.assertIsInstance(build_window(), Gtk.ShortcutsWindow)


class DropTests(unittest.TestCase):
    def setUp(self):
        self.window = Mock(_nabbing=False)

    def drop(self, value) -> bool:
        return NabWindow._on_drop(self.window, None, value, 0, 0)

    def test_a_dropped_file_plays(self):
        self.assertTrue(self.drop(Gdk.FileList.new_from_list(
            [Gio.File.new_for_path("/films/A & B.mkv")]
        )))
        self.window.play_input.assert_called_once_with("/films/A & B.mkv")
        self.window._show_toast.assert_not_called()

    def test_only_the_first_of_several_files_plays_and_nab_says_so(self):
        self.drop(Gdk.FileList.new_from_list(
            [Gio.File.new_for_path(f"/films/{n}.mkv") for n in (1, 2, 3)]
        ))
        self.window.play_input.assert_called_once_with("/films/1.mkv")
        self.assertIn("first of 3", self.window._show_toast.call_args.args[0])

    def test_links_play_whether_dropped_as_text_or_as_a_file(self):
        for link in (MAGNET, "https://www.youtube.com/watch?v=aqz-KE-bpKQ&t=5"):
            with self.subTest(link):
                self.assertEqual(input_for(Gio.File.new_for_uri(link)), link)
                self.window.reset_mock()
                self.assertTrue(self.drop(f"{link}\n"))
                self.window.play_input.assert_called_once_with(link)

    def test_words_and_drops_while_busy_are_turned_down(self):
        self.assertFalse(self.drop("some selected words"))
        self.assertFalse(self.drop("  "))
        self.window._nabbing = True
        self.assertFalse(self.drop(MAGNET))
        self.window.play_input.assert_not_called()


if __name__ == "__main__":
    unittest.main()

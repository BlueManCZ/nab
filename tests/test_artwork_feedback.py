"""The token flow must show connection outcomes and refresh only after success."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from nab import artwork
from nab.preferences import NabPreferencesWindow


class ArtworkFeedbackTests(unittest.TestCase):
    def apply(self, token, error=None):
        window = SimpleNamespace(
            _artwork_generation=0, _artwork_status=Mock(),
            _artwork_changed=Mock(), add_toast=Mock(),
        )
        row = Mock()
        row.get_text.return_value = token
        with patch.object(artwork, 'configure') as configure, \
             patch.object(artwork, 'search', side_effect=error) as search, \
             patch('nab.preferences.threading.Thread') as thread, \
             patch('nab.preferences.GLib.idle_add', side_effect=lambda fn, *args: fn(*args)):
            thread.side_effect = lambda *, target, **kwargs: SimpleNamespace(start=target)
            NabPreferencesWindow._on_artwork_apply(window, row)
            configure.assert_called_once_with(token.strip())
        return window, search

    def test_success_is_visible_and_refreshes_without_closing_preferences(self):
        window, search = self.apply(' token ')
        search.assert_called_once_with('Dune', 'movie', 'token')
        self.assertIn('Connected to TMDB', window._artwork_status.set_subtitle.call_args.args[0])
        window._artwork_changed.assert_called_once()
        window.add_toast.assert_called_once()

    def test_rejected_token_is_visible_and_does_not_start_library_lookups(self):
        error = HTTPError('https://example.test', 401, 'Unauthorized', {}, None)
        window, _ = self.apply('bad-token', error)
        self.assertIn('rejected the token', window._artwork_status.set_subtitle.call_args.args[0])
        window._artwork_changed.assert_not_called()

    def test_offline_failure_is_visible(self):
        window, _ = self.apply('token', OSError('offline'))
        self.assertIn('Could not connect', window._artwork_status.set_subtitle.call_args.args[0])
        window._artwork_changed.assert_not_called()

    def test_clearing_token_confirms_disabled_state(self):
        window, search = self.apply('')
        self.assertIn('disabled', window._artwork_status.set_subtitle.call_args.args[0])
        search.assert_not_called()
        window._artwork_changed.assert_called_once()

    def test_configuration_write_failure_is_visible(self):
        window = SimpleNamespace(_artwork_generation=0, _artwork_status=Mock())
        with patch.object(artwork, 'configure', side_effect=OSError('read-only')):
            NabPreferencesWindow._on_artwork_apply(window, Mock())
        self.assertIn('Could not save', window._artwork_status.set_subtitle.call_args.args[0])


if __name__ == '__main__':
    unittest.main()

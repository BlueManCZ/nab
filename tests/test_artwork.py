"""Artwork matching, caching and failure isolation without a TMDB account."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from nab import artwork


class ArtworkTests(unittest.TestCase):
    def test_remakes_require_a_year_or_manual_selection(self):
        results = [dict(title="Dune", release_date=f"{year}-01-01", poster_path="/a.jpg")
                   for year in (1984, 2021)]
        self.assertIsNone(artwork.match(results, "Dune", None, "movie"))
        self.assertEqual(artwork.match(results, "Dune", 2021, "movie"), results[1])
        self.assertIsNone(artwork.match(results, "Dune", 2020, "movie"))

    def test_original_tv_name_and_missing_art(self):
        result = dict(name="Money Heist", original_name="La casa de papel",
                      first_air_date="2017-01-01", poster_path="/a.jpg")
        self.assertEqual(artwork.match([result], "La Casa de Papel", 2017, "tv"), result)
        result['poster_path'] = None
        self.assertIsNone(artwork.match([result], "Money Heist", None, "tv"))

    def test_cached_art_needs_no_token_or_network(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(artwork, 'cache_home', return_value=Path(directory)):
            path = artwork.cached('key', 'movie', 'Dune', 2021)
            path.parent.mkdir()
            path.write_bytes(b'cached')
            with patch.object(artwork, '_get') as network:
                found = []
                artwork.request('key', 'movie', 'Dune', 2021, found.append)
                self.assertEqual(found, [path])
                network.assert_not_called()

    def test_requests_are_coalesced_and_network_errors_are_isolated(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(artwork, 'cache_home', return_value=Path(directory)), patch.object(artwork, 'settings', return_value={'token': 'secret'}):
            entered, release, done = threading.Event(), threading.Event(), threading.Event()
            found = []
            def search(*args):
                entered.set()
                release.wait(2)
                raise OSError('offline')
            def callback(path):
                found.append(path)
                if len(found) == 2:
                    done.set()
            with patch.object(artwork, 'search', side_effect=search) as network:
                artwork.request('key', 'movie', 'Dune', 2021, callback)
                self.assertTrue(entered.wait(2))
                artwork.request('key', 'movie', 'Dune', 2021, callback)
                release.set()
                self.assertTrue(done.wait(2))
                self.assertEqual(found, [None, None])
                self.assertIn("Could not connect", artwork.status("key", "movie", "Dune", 2021))
                artwork.request('key', 'movie', 'Dune', 2021, callback)
                self.assertEqual(network.call_count, 1)

    def test_image_validation_and_atomic_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'art.jpg'
            with patch.object(artwork, '_get', return_value=b'not an image'):
                with self.assertRaises(ValueError):
                    artwork._download({'poster_path': '/a.jpg'}, path)
            self.assertFalse(path.exists())
            with patch.object(artwork, '_get', return_value=b'\xff\xd8\xffimage'):
                artwork._download({'poster_path': '/a.jpg'}, path)
            self.assertEqual(path.read_bytes(), b'\xff\xd8\xffimage')
            self.assertFalse(path.with_suffix('.tmp').exists())
            with self.assertRaises(ValueError):
                artwork._download({'poster_path': '//other.example/a.jpg'}, path)


if __name__ == '__main__':
    unittest.main()

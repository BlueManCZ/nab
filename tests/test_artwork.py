"""Artwork matching, caching and failure isolation without a TMDB account."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from nab import artwork


class ArtworkTests(unittest.TestCase):
    def test_remakes_require_a_year_or_manual_selection(self):
        results = [{"title": "Dune", "release_date": f"{year}-01-01", "poster_path": "/a.jpg"}
                   for year in (1984, 2021)]
        self.assertIsNone(artwork.match(results, "Dune", None, "movie"))
        self.assertEqual(artwork.match(results, "Dune", 2021, "movie"), results[1])
        self.assertIsNone(artwork.match(results, "Dune", 2020, "movie"))

    def test_original_tv_name_and_missing_art(self):
        result = {"name": "Money Heist", "original_name": "La casa de papel",
                  "first_air_date": "2017-01-01", "poster_path": "/a.jpg"}
        self.assertEqual(artwork.match([result], "La Casa de Papel", 2017, "tv"), result)
        result['poster_path'] = None
        self.assertIsNone(artwork.match([result], "Money Heist", None, "tv"))

    def test_localized_title_matches_a_lone_result(self):
        kranks = {"title": "Christmas with the Kranks",
                  "original_title": "Christmas with the Kranks",
                  "release_date": "2004-11-24", "poster_path": "/a.jpg"}
        other = {"title": "Upside Down Christmas", "release_date": "2010-12-01",
                 "poster_path": "/b.jpg"}
        self.assertEqual(artwork.match([kranks], "Vánoce naruby", None, "movie"), kranks)
        self.assertEqual(artwork.match([kranks], "Vánoce naruby", 2004, "movie"), kranks)
        self.assertIsNone(artwork.match([kranks], "Vánoce naruby", 2005, "movie"))
        # Several inexact results are a guess unless the year singles one out.
        self.assertIsNone(artwork.match([kranks, other], "Vánoce naruby", None, "movie"))
        self.assertEqual(artwork.match([kranks, other], "Vánoce naruby", 2004, "movie"), kranks)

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
            with patch.object(artwork, '_get', return_value=b'not an image'), \
                    self.assertRaises(ValueError):
                artwork._download({'poster_path': '/a.jpg'}, path)
            self.assertFalse(path.exists())
            with patch.object(artwork, '_get', return_value=b'\xff\xd8\xffimage'):
                artwork._download({'poster_path': '/a.jpg'}, path)
            self.assertEqual(path.read_bytes(), b'\xff\xd8\xffimage')
            self.assertFalse(path.with_suffix('.tmp').exists())
            with self.assertRaises(ValueError):
                artwork._download({'poster_path': '//other.example/a.jpg'}, path)


MOVIE = {
    'id': 315162, 'overview': ' A cat on his last life. ', 'runtime': 103,
    'vote_average': 8.212, 'vote_count': 9000,
    'genres': [{'id': 16, 'name': 'Animation'}, {'id': 12, 'name': 'Adventure'}],
    'credits': {
        'cast': [{'name': f'Actor {n}'} for n in range(9)],
        'crew': [{'name': 'Joel Crawford', 'job': 'Director'}, {'name': 'A Writer', 'job': 'Writer'}],
    },
}


class DetailsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name, value in (('cache_home', Path(directory.name)), ('settings', {'token': 'secret'})):
            patcher = patch.object(artwork, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        with artwork._LOCK:
            artwork._RETRY.clear()
        self.identity = ('key', 'movie', 'Puss in Boots', 2022)

    def wait(self, start) -> list:
        """Run a callback-taking request and return what it delivered."""
        done, found = threading.Event(), []
        start(lambda result: (found.append(result), done.set()))
        self.assertTrue(done.wait(2))
        return found

    def test_details_are_condensed_to_what_the_library_shows(self):
        movie = artwork.condense(MOVIE, 'movie')
        self.assertEqual(movie, {
            'id': 315162, 'overview': 'A cat on his last life.', 'runtime': 103, 'rating': 8.2,
            'genres': ['Animation', 'Adventure'], 'makers': ['Joel Crawford'],
            'cast': [f'Actor {n}' for n in range(6)],
        })
        show = artwork.condense({
            'id': 1, 'episode_run_time': [], 'vote_average': 0.0, 'vote_count': 0,
            'created_by': [{'name': 'Joe Penhall'}],
        }, 'tv')
        self.assertEqual((show['runtime'], show['rating'], show['makers']), (None, None, ['Joe Penhall']))
        self.assertEqual((show['overview'], show['genres'], show['cast']), ('', [], []))

    def test_details_are_saved_with_the_poster_and_read_without_network(self):
        import json
        result = {"id": 315162, "title": 'Puss in Boots', "release_date": '2022-12-07', "poster_path": '/a.jpg'}
        def get(url, token=''):
            return b'\xff\xd8\xffimage' if 'image.tmdb.org' in url else json.dumps(MOVIE).encode()
        with patch.object(artwork, 'search', return_value=[result]), \
             patch.object(artwork, '_get', side_effect=get) as network:
            found = self.wait(lambda callback: artwork.request(*self.identity, callback))
            self.assertEqual(found, [artwork.cached(*self.identity)])
            self.assertEqual(network.call_count, 2)
            self.assertEqual(artwork.details(*self.identity)['runtime'], 103)
            delivered = []
            artwork.request_details(*self.identity, delivered.append)
            self.assertEqual(delivered[0]['makers'], ['Joel Crawford'])
            self.assertEqual(network.call_count, 2)

    def test_a_failed_details_fetch_does_not_cost_the_poster(self):
        result = {"id": 315162, "title": 'Puss in Boots', "release_date": '2022-12-07', "poster_path": '/a.jpg'}
        def get(url, token=''):
            if 'image.tmdb.org' in url:
                return b'\xff\xd8\xffimage'
            raise OSError('offline')
        with patch.object(artwork, 'search', return_value=[result]), \
             patch.object(artwork, '_get', side_effect=get):
            found = self.wait(lambda callback: artwork.request(*self.identity, callback))
        self.assertEqual(found, [artwork.cached(*self.identity)])
        self.assertIsNone(artwork.details(*self.identity))

    def test_titles_shelved_before_details_existed_are_backfilled_once(self):
        import json
        result = {"id": 315162, "title": 'Puss in Boots', "release_date": '2022-12-07', "poster_path": '/a.jpg'}
        with patch.object(artwork, 'search', return_value=[result]) as search, \
             patch.object(artwork, '_get', return_value=json.dumps(MOVIE).encode()):
            found = self.wait(lambda callback: artwork.request_details(*self.identity, callback))
            self.assertEqual(found[0]['overview'], 'A cat on his last life.')
            self.assertEqual(search.call_count, 1)
        # No unambiguous match is remembered, not looked up on every rebuild.
        other = ('other', 'movie', 'Dune', None)
        with patch.object(artwork, 'search', return_value=[]) as search:
            self.assertEqual(self.wait(lambda cb: artwork.request_details(*other, cb)), [None])
            self.assertEqual(self.wait(lambda cb: artwork.request_details(*other, cb)), [None])
            self.assertEqual(search.call_count, 1)

    def test_choosing_another_match_replaces_its_details(self):
        import json
        path = artwork.cached(*self.identity).with_suffix('.json')
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'id': 1, 'overview': 'The wrong film.'}))
        result = {"id": 315162, "poster_path": '/a.jpg'}
        def get(url, token=''):
            return b'\xff\xd8\xffimage' if 'image.tmdb.org' in url else json.dumps(MOVIE).encode()
        with patch.object(artwork, '_get', side_effect=get):
            artwork.choose(*self.identity, result)
        self.assertEqual(artwork.details(*self.identity)['id'], 315162)
        # Offline, the stale description must go rather than stay under the new poster.
        def offline(url, token=''):
            if 'image.tmdb.org' in url:
                return b'\xff\xd8\xffimage'
            raise OSError('offline')
        path.write_text(json.dumps({'id': 1, 'overview': 'The wrong film.'}))
        with patch.object(artwork, '_get', side_effect=offline):
            artwork.choose(*self.identity, result)
        self.assertIsNone(artwork.details(*self.identity))


if __name__ == '__main__':
    unittest.main()

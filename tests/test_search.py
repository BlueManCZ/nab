"""Torrent search without a network: parsing, merging, and telling words from sources."""

import io
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

from nab.resolver.source import SourceType, classify, magnet_info_hash
from nab.search import SearchConfig, SearchError, SearchResult, is_query, search
from nab.search import providers as providers_module
from nab.search.model import PUBLIC_TRACKERS, magnet_announce, normalise_info_hash
from nab.search.providers import PROVIDERS, UNREADABLE, Knaben, PirateBay, Provider

HASH_A = "a" * 40
HASH_B = "b" * 40
# The same twenty bytes in the two forms a magnet may spell an info-hash.
BASE32_HASH = "YOP6H3X33NRNVHBH5NRZR72KPUXCNZ5L"
HEX_HASH = "c39fe3eefbdb62da9c27eb6398ff4a7d2e26e7ab"
NYAA_TRACKER = "http://nyaa.tracker.wf:7777/announce"


def result(info_hash=HASH_A, *, title="Probe 2026 1080p", seeders=5, **fields) -> SearchResult:
    return SearchResult(
        title=title, info_hash=info_hash, seeders=seeders,
        leechers=fields.pop("leechers", 1), origin=fields.pop("origin", "Test"), **fields,
    )


class StubProvider(Provider):
    """A provider that answers from memory, or fails the way it's told to."""

    def __init__(self, name, answer, *, gate: threading.Event | None = None):
        self.id = name.casefold()
        self.name = name
        self.description = ""
        self._answer = answer
        self._gate = gate

    def search(self, query):
        if self._gate is not None:
            self._gate.wait(2)
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer

    def _hits(self, query):
        raise NotImplementedError

    def _parse(self, hit):
        raise NotImplementedError


class InfoHashTests(unittest.TestCase):
    def test_both_magnet_spellings_normalise_to_lowercase_hex(self):
        self.assertEqual(normalise_info_hash(HEX_HASH.upper()), HEX_HASH)
        self.assertEqual(normalise_info_hash(BASE32_HASH), HEX_HASH)
        self.assertEqual(normalise_info_hash(f"  {BASE32_HASH.lower()} "), HEX_HASH)

    def test_anything_else_is_not_a_hash(self):
        for raw in ("", "abc", "z" * 40, "1" * 32, "a" * 41):
            with self.subTest(raw=raw):
                self.assertIsNone(normalise_info_hash(raw))


class MagnetTests(unittest.TestCase):
    def test_magnet_is_one_the_resolver_plays(self):
        magnet = result(title="Probe & Co: Part 2 [1080p]").magnet
        self.assertIs(classify(magnet), SourceType.MAGNET)
        self.assertEqual(magnet_info_hash(magnet), HASH_A)
        self.assertEqual(
            parse_qs(urlparse(magnet).query)["dn"], ["Probe & Co: Part 2 [1080p]"]
        )

    def test_listing_trackers_lead_and_public_ones_always_follow(self):
        listed = (NYAA_TRACKER, PUBLIC_TRACKERS[0])
        announce = magnet_announce(result(announce=listed).magnet)
        self.assertEqual(announce[0], NYAA_TRACKER)
        self.assertEqual(set(announce), {NYAA_TRACKER, *PUBLIC_TRACKERS})
        self.assertEqual(len(announce), len(set(announce)))
        self.assertEqual(magnet_announce(result().magnet), PUBLIC_TRACKERS)

    def test_only_tracker_urls_are_taken_from_a_listing(self):
        magnet = (
            f"magnet:?xt=urn:btih:{HASH_A}&tr=udp%3A%2F%2Ft.example%3A6969%2Fannounce"
            "&tr=file%3A%2F%2F%2Fetc%2Fpasswd&tr=javascript%3Aalert(1)"
        )
        self.assertEqual(magnet_announce(magnet), ("udp://t.example:6969/announce",))


class KnabenTests(unittest.TestCase):
    HIT: ClassVar = {
        "title": "Probe.2026.2160p.HDR.x265-GRP", "hash": HEX_HASH.upper(),
        "bytes": 4_000_000_000, "seeders": 120, "peers": 14, "tracker": "1337x",
        "date": "2026-03-11T23:00:00+00:00",
        "magnetUrl": f"magnet:?xt=urn:btih:{HEX_HASH}&tr=http%3A%2F%2Fnyaa.tracker.wf%3A7777%2Fannounce",
    }

    def ask(self, reply):
        with patch.object(providers_module, "_fetch_json", return_value=reply) as fetch:
            return Knaben().search("probe 2026"), fetch

    def test_listing_becomes_a_result(self):
        found, fetch = self.ask({"hits": [self.HIT]})
        self.assertEqual(found, [SearchResult(
            title="Probe.2026.2160p.HDR.x265-GRP", info_hash=HEX_HASH, seeders=120,
            leechers=14, origin="1337x", size=4_000_000_000,
            added=datetime(2026, 3, 11, 23, tzinfo=UTC), announce=(NYAA_TRACKER,),
        )])
        payload = fetch.call_args.args[1]
        self.assertEqual(payload["query"], "probe 2026")
        # Video only, every word matched, the adult shelf left out.
        self.assertEqual(payload["categories"], [2000000, 3000000, 6000000])
        self.assertEqual(payload["search_type"], "100%")
        self.assertTrue(payload["hide_xxx"])

    def test_identity_falls_back_to_the_magnet_and_base32(self):
        hit = {**self.HIT, "hash": None, "magnetUrl": f"magnet:?xt=urn:btih:{BASE32_HASH}"}
        found, _ = self.ask({"hits": [hit]})
        self.assertEqual([r.info_hash for r in found], [HEX_HASH])

    def test_unplayable_and_malformed_listings_are_left_out(self):
        hits = [
            {**self.HIT, "hash": None, "magnetUrl": None},  # nothing to open
            {**self.HIT, "title": "   "},
            "not a listing",
            {**self.HIT, "seeders": None, "bytes": "?", "date": "yesterday"},
        ]
        found, _ = self.ask({"hits": hits})
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].seeders, found[0].size, found[0].added), (0, None, None))

    def test_a_reply_of_the_wrong_shape_is_an_error(self):
        for reply in ({"error": "rate limited"}, ["hits"], None):
            with self.subTest(reply=reply), self.assertRaises(SearchError):
                self.ask(reply)


class PirateBayTests(unittest.TestCase):
    def ask(self, reply):
        with patch.object(providers_module, "_fetch_json", return_value=reply) as fetch:
            return PirateBay().search("probe & co"), fetch

    def test_string_fields_are_read_as_numbers(self):
        found, fetch = self.ask([{
            "name": "Probe.2026.1080p.WEB.H264", "info_hash": HEX_HASH.upper(),
            "seeders": "57", "leechers": "5", "size": "583689809", "added": "1753213824",
        }])
        self.assertEqual(found, [SearchResult(
            title="Probe.2026.1080p.WEB.H264", info_hash=HEX_HASH, seeders=57,
            leechers=5, origin="The Pirate Bay", size=583689809,
            added=datetime.fromtimestamp(1753213824, UTC),
        )])
        query = parse_qs(urlparse(fetch.call_args.args[0]).query)
        self.assertEqual(query, {"q": ["probe & co"], "cat": ["200"]})

    def test_no_results_placeholder_is_not_a_result(self):
        found, _ = self.ask([{
            "id": "0", "name": "No results returned", "info_hash": "0" * 40,
            "seeders": "0", "leechers": "0", "size": "0", "added": "0",
        }])
        self.assertEqual(found, [])

    def test_titles_are_kept_to_one_plain_line(self):
        found, _ = self.ask([{"name": "Probe\n\t 2026  \x00", "info_hash": HASH_A}])
        self.assertEqual(found[0].title, "Probe 2026")


class FetchTests(unittest.TestCase):
    def fetch(self, outcome):
        with patch.object(providers_module, "urlopen", side_effect=outcome):
            return providers_module._fetch_json("https://indexer.example/q")

    def test_failures_read_as_what_the_indexer_did(self):
        cases = {
            "returned an error (HTTP 503)": HTTPError("u", 503, "Unavailable", None, None),
            "couldn't be reached": URLError("no route"),
            "couldn't be reached ": TimeoutError("timed out"),
        }
        for message, error in cases.items():
            with self.subTest(error=error), self.assertRaises(SearchError) as raised:
                self.fetch(error)
            self.assertEqual(str(raised.exception), message.strip())

    def test_a_page_that_isnt_json_is_unreadable(self):
        # What a browser check serves in place of the API.
        with self.assertRaises(SearchError) as raised:
            self.fetch(lambda *_a, **_k: io.BytesIO(b"<html>Just a moment...</html>"))
        self.assertEqual(str(raised.exception), UNREADABLE)

    def test_the_request_says_who_is_asking_and_nothing_else(self):
        with patch.object(
            providers_module, "urlopen", return_value=io.BytesIO(b"[]")
        ) as opened:
            providers_module._fetch_json("https://indexer.example/q", {"query": "probe"})
        request = opened.call_args.args[0]
        self.assertEqual(request.data, b'{"query": "probe"}')
        self.assertEqual(
            {k.casefold() for k in request.headers},
            {"user-agent", "accept", "content-type"},
        )
        self.assertTrue(request.get_header("User-agent").startswith("nab/"))


class SearchTests(unittest.TestCase):
    def test_a_torrent_two_indexers_list_shows_once_with_the_best_of_both(self):
        stale = result(seeders=3, origin="Cache", size=700, announce=(NYAA_TRACKER,))
        live = result(seeders=40, origin="Live", announce=(PUBLIC_TRACKERS[0],))
        outcome = search("probe", [StubProvider("A", [stale]), StubProvider("B", [live])])
        (merged,) = outcome.results
        self.assertEqual((merged.seeders, merged.origin, merged.size), (40, "Live", 700))
        self.assertEqual(set(merged.announce), {NYAA_TRACKER, PUBLIC_TRACKERS[0]})
        self.assertTrue(outcome.done)

    def test_results_come_most_seeded_first(self):
        found = [
            result("1" * 40, title="dead", seeders=0),
            result("2" * 40, title="busy", seeders=900),
            result("3" * 40, title="fine", seeders=12),
        ]
        outcome = search("probe", [StubProvider("A", found)])
        self.assertEqual([r.title for r in outcome.results], ["busy", "fine", "dead"])

    def test_one_indexer_failing_doesnt_cost_the_others_results(self):
        providers = [
            StubProvider("Down", SearchError("couldn't be reached")),
            StubProvider("Broken", KeyError("hits")),
            StubProvider("Up", [result()]),
        ]
        with self.assertLogs("nab.search.query", "WARNING"):
            outcome = search("probe", providers)
        self.assertEqual(len(outcome.results), 1)
        self.assertEqual(
            sorted(map(str, outcome.failures)),
            ["Broken sent a response Nab couldn't read", "Down couldn't be reached"],
        )

    def test_answers_are_passed_on_as_each_indexer_settles(self):
        gate = threading.Event()
        updates = []

        def on_update(outcome):
            updates.append(outcome)
            gate.set()  # the slow one may answer now that the fast one has shown

        fast = StubProvider("Fast", [result(HASH_A)])
        slow = StubProvider("Slow", [result(HASH_B, seeders=99)], gate=gate)
        final = search("probe", [slow, fast], on_update)

        self.assertEqual([u.pending for u in updates], [("Slow",), ()])
        self.assertEqual([len(u.results) for u in updates], [1, 2])
        self.assertFalse(updates[0].done)
        self.assertEqual(final, updates[-1])

    def test_no_indexers_is_an_empty_finished_search(self):
        outcome = search("probe", [])
        self.assertEqual((outcome.results, outcome.failures, outcome.done), ((), (), True))


class QueryTests(unittest.TestCase):
    def test_words_are_a_query(self):
        for text in ("big buck bunny", "Sintel", "Dune: Part Two", "Probe.2026.1080p.mkv",
                     "probe s01e02"):
            with self.subTest(text=text):
                self.assertTrue(is_query(text))

    def test_sources_are_not(self):
        with tempfile.NamedTemporaryFile(suffix=".mkv") as existing:
            sources = (
                "", "   ",
                f"magnet:?xt=urn:btih:{HASH_A}",
                "https://example.com/watch?v=probe",
                "https://example.com/release.torrent",
                existing.name,
                # Shaped like a path: a typo should say "no such file", not be
                # sent to an indexer.
                "/media/films/Missing.mkv", "~/Videos/Missing.mkv", "./Missing.mkv",
                "../Missing.mkv", "file:///media/Missing.mkv",
                "Missing.Release.torrent",
            )
            for text in sources:
                with self.subTest(text=text):
                    self.assertFalse(is_query(text))


class ConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.toml"
        patcher = patch("nab.config.config_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_indexer_is_asked_until_one_is_switched_on(self):
        config = SearchConfig.load()
        self.assertEqual(config.providers, [])
        self.assertFalse(self.path.exists())

        config.set_enabled(PROVIDERS[1], True)
        config.save()
        self.assertEqual(SearchConfig.load().providers, [PROVIDERS[1]])
        self.assertIn('enabled = [\n    "piratebay",\n]', self.path.read_text())

    def test_switching_everything_back_off_leaves_no_trace(self):
        self.path.write_text('[search]\nenabled = ["piratebay", "knaben"]\n\n[ambient]\nenabled = true\n')
        config = SearchConfig.load()
        self.assertEqual(config.providers, list(PROVIDERS))
        for provider in PROVIDERS:
            config.set_enabled(provider, False)
        config.save()
        self.assertEqual(self.path.read_text(), "[ambient]\nenabled = true\n")

    def test_a_mangled_or_outdated_table_leaves_search_off(self):
        for table in ('enabled = "piratebay"', "enabled = true", "disabled = []"):
            with self.subTest(table):
                self.path.write_text(f"[search]\n{table}\n")
                self.assertEqual(SearchConfig.load().providers, [])


if __name__ == "__main__":
    unittest.main()

"""The torrent indexers Nab can ask, each behind the same small interface.

Only indexers with an open JSON API live here. Sites that sit behind a
browser check (1337x among them) can't be queried by a program without
defeating that check, which Nab doesn't do — their listings are reached
through an aggregator that indexes them instead.

Every provider asks for video only: Nab plays things, it doesn't fetch
software or books.
"""

import json
import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from nab import __version__
from nab.search.model import (
    SearchResult,
    magnet_announce,
    magnet_identity,
    normalise_info_hash,
)

log = logging.getLogger(__name__)

# Results asked of each provider. They come most-seeded first, so anything
# past this is a release nobody could start watching quickly anyway.
RESULT_LIMIT = 60
_TIMEOUT = 12
_MAX_RESPONSE = 4 << 20
_MAX_TITLE = 300
_USER_AGENT = f"nab/{__version__}"


class SearchError(Exception):
    """A provider couldn't answer.

    The message is a predicate to put after the provider's name —
    "couldn't be reached", "returned an error (HTTP 503)".
    """


UNREADABLE = "sent a response Nab couldn't read"


def _fetch_json(url: str, payload: dict[str, Any] | None = None) -> Any:
    """GET `url` — or POST `payload` to it as JSON — and decode the JSON reply."""
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(url, data=data, headers=headers), timeout=_TIMEOUT) as response:
            # One byte past the cap, so an oversized body is detectable
            # without reading all of it.
            body = response.read(_MAX_RESPONSE + 1)
    except HTTPError as exc:
        raise SearchError(f"returned an error (HTTP {exc.code})") from exc
    except OSError as exc:  # URLError, timeouts, connection resets
        raise SearchError("couldn't be reached") from exc
    if len(body) > _MAX_RESPONSE:
        raise SearchError(UNREADABLE)
    try:
        return json.loads(body)
    except ValueError as exc:
        raise SearchError(UNREADABLE) from exc


def _count(value: Any) -> int:
    """A non-negative integer out of an API field that may be a string or null."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _clean_title(value: Any) -> str:
    """A listing's title as one line of printable text."""
    text = "".join(c if c.isprintable() else " " for c in str(value or ""))
    return " ".join(text.split())[:_MAX_TITLE]


class Provider(ABC):
    """One torrent indexer that can be searched by title."""

    id: ClassVar[str]           # its key in config.toml
    name: ClassVar[str]         # what the user sees
    description: ClassVar[str]  # one line for the preferences row

    def search(self, query: str) -> list[SearchResult]:
        """Video torrents matching `query`. Blocks on the network.

        Raises SearchError when the indexer can't be reached or understood.
        Listings that are individually malformed are just left out.
        """
        hits = self._hits(query)
        if not isinstance(hits, list):
            raise SearchError(UNREADABLE)
        results = []
        for hit in hits:
            if isinstance(hit, dict) and (result := self._parse(hit)) is not None:
                results.append(result)
        return results

    @abstractmethod
    def _hits(self, query: str) -> Any:
        """Ask the indexer, returning its raw list of listings."""

    @abstractmethod
    def _parse(self, hit: dict[str, Any]) -> SearchResult | None:
        """One raw listing as a result, or None when it can't be played."""


class Knaben(Provider):
    """knaben.org — an aggregator over many public trackers."""

    id = "knaben"
    name = "Knaben"
    description = (
        "Aggregator covering The Pirate Bay, 1337x, YTS, Nyaa and other "
        "public trackers"
    )

    _URL = "https://api.knaben.org/v1"
    # Its top-level category ids for TV, movies and anime.
    _VIDEO_CATEGORIES = (2000000, 3000000, 6000000)

    def _hits(self, query: str) -> Any:
        reply = _fetch_json(self._URL, {
            # Every word of the query has to be in the title; its looser
            # scoring modes mostly return whatever is popular.
            "search_type": "100%",
            "search_field": "title",
            "query": query,
            "order_by": "seeders",
            "order_direction": "desc",
            "size": RESULT_LIMIT,
            "categories": list(self._VIDEO_CATEGORIES),
            "hide_unsafe": True,
            "hide_xxx": True,
        })
        return reply.get("hits") if isinstance(reply, dict) else None

    def _parse(self, hit: dict[str, Any]) -> SearchResult | None:
        magnet = hit.get("magnetUrl") or ""
        info_hash = normalise_info_hash(hit.get("hash") or "") or magnet_identity(magnet)
        title = _clean_title(hit.get("title"))
        if info_hash is None or not title:
            return None
        return SearchResult(
            title=title,
            info_hash=info_hash,
            seeders=_count(hit.get("seeders")),
            leechers=_count(hit.get("peers")),
            origin=_clean_title(hit.get("tracker")) or self.name,
            size=_count(hit.get("bytes")) or None,
            added=self._date(hit.get("date")),
            announce=magnet_announce(magnet),
        )

    @staticmethod
    def _date(value: Any) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class PirateBay(Provider):
    """The Pirate Bay, through its own API host."""

    id = "piratebay"
    name = "The Pirate Bay"
    description = "Asked directly, for live seeder counts"

    _URL = "https://apibay.org/q.php"
    _VIDEO_CATEGORY = 200
    # "No results" arrives as one placeholder listing with this hash.
    _PLACEHOLDER_HASH = "0" * 40

    def _hits(self, query: str) -> Any:
        hits = _fetch_json(
            f"{self._URL}?{urlencode({'q': query, 'cat': self._VIDEO_CATEGORY})}"
        )
        return hits[:RESULT_LIMIT] if isinstance(hits, list) else hits

    def _parse(self, hit: dict[str, Any]) -> SearchResult | None:
        info_hash = normalise_info_hash(str(hit.get("info_hash") or ""))
        title = _clean_title(hit.get("name"))
        if info_hash in (None, self._PLACEHOLDER_HASH) or not title:
            return None
        return SearchResult(
            title=title,
            info_hash=info_hash,
            seeders=_count(hit.get("seeders")),
            leechers=_count(hit.get("leechers")),
            origin=self.name,
            size=_count(hit.get("size")) or None,
            added=self._date(hit.get("added")),
        )

    @staticmethod
    def _date(value: Any) -> datetime | None:
        try:
            return datetime.fromtimestamp(int(value), UTC) if int(value) > 0 else None
        except (TypeError, ValueError, OverflowError, OSError):
            return None


# Every provider Nab knows, in the order preferences lists them.
PROVIDERS: tuple[Provider, ...] = (Knaben(), PirateBay())

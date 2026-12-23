"""What a torrent search hands back, whichever indexer answered.

Plain data with no network or GTK dependency: a result is a torrent's
identity plus what a person needs to choose between releases, and it knows how
to turn itself into the magnet the resolver plays.
"""

import base64
import binascii
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, quote, urlparse

# Open trackers added to every magnet we build. An indexer's API often hands
# out a bare info-hash, and the DHT alone can take a while to find a swarm —
# these give libtorrent somewhere to ask straight away.
PUBLIC_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://open.demonii.com:1337/announce",
)

_HEX_HASH_RE = re.compile(r"[0-9a-f]{40}")
_BASE32_HASH_LENGTH = 32
_MAGNET_HASH_RE = re.compile(r"xt=urn:btih:([a-z0-9]+)", re.IGNORECASE)
# Announce URLs come from an indexer's response; only these reach a magnet.
_ANNOUNCE_SCHEMES = frozenset({"udp", "http", "https", "ws", "wss"})


def normalise_info_hash(raw: str) -> str | None:
    """A v1 info-hash as lowercase hex, or None when `raw` isn't one.

    Indexers hand hashes out in either of the two forms a magnet allows:
    40 hex digits or 32 base32 characters. The rest of Nab keys torrents by
    the hex form.
    """
    value = raw.strip().lower()
    if _HEX_HASH_RE.fullmatch(value):
        return value
    if len(value) == _BASE32_HASH_LENGTH:
        try:
            return base64.b32decode(value.upper()).hex()
        except binascii.Error:
            return None
    return None


def magnet_identity(magnet: str) -> str | None:
    """The normalised info-hash a magnet URI names, or None."""
    match = _MAGNET_HASH_RE.search(magnet)
    return normalise_info_hash(match.group(1)) if match else None


def magnet_announce(magnet: str) -> tuple[str, ...]:
    """The tracker announce URLs a magnet URI carries, in order."""
    urls = parse_qs(urlparse(magnet).query).get("tr", ())
    return tuple(u for u in urls if urlparse(u).scheme in _ANNOUNCE_SCHEMES)


@dataclass(slots=True, frozen=True)
class SearchResult:
    """One torrent an indexer listed for a query."""

    title: str
    info_hash: str             # lowercase hex, see normalise_info_hash
    seeders: int
    leechers: int
    origin: str                # the site listing it, e.g. "1337x"
    size: int | None = None    # bytes
    added: datetime | None = None
    announce: tuple[str, ...] = ()  # trackers the listing itself named

    @property
    def magnet(self) -> str:
        """The magnet URI that plays this torrent.

        Built here rather than passed through from the indexer, so every
        provider yields the same shape and the public trackers are always in.
        """
        trackers = dict.fromkeys((*self.announce, *PUBLIC_TRACKERS))
        parts = [f"xt=urn:btih:{self.info_hash}", f"dn={quote(self.title, safe='')}"]
        parts += [f"tr={quote(url, safe='')}" for url in trackers]
        return "magnet:?" + "&".join(parts)

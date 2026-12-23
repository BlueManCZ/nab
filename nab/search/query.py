"""Running a search: telling a query from a source, and asking the indexers.

The providers are asked side by side and their answers merged by info-hash,
so a release two sites list shows up once. Each answer is passed on as it
lands — one slow indexer shouldn't stand between the user and results another
already returned.
"""

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace

from nab.resolver.source import SourceType, classify, local_path
from nab.search.model import SearchResult
from nab.search.providers import UNREADABLE, Provider, SearchError

log = logging.getLogger(__name__)

# Text that opens like one of these is a path, however wrong it turns out to be.
_PATH_PREFIXES = ("/", "~", "./", "../", "file://")


def is_query(text: str) -> bool:
    """Whether `text` is words to search for rather than a source to open.

    Anything the resolver has a reading for — a URL, a magnet, a file that
    exists — is a source. So is text shaped like a path, so a mistyped one
    still gets "no such file" instead of being sent off to an indexer.
    """
    text = text.strip()
    if not text or text.startswith(_PATH_PREFIXES):
        return False
    if classify(text) is not SourceType.LOCAL_FILE:
        return False
    try:
        return not local_path(text).exists()
    except (OSError, ValueError):
        return True


@dataclass(slots=True, frozen=True)
class Failure:
    """A provider that couldn't answer, and why — "couldn't be reached"."""

    provider: str
    reason: str

    def __str__(self) -> str:
        return f"{self.provider} {self.reason}"


@dataclass(slots=True, frozen=True)
class SearchOutcome:
    """Where a search stands: what's in, who failed, and who's still out."""

    results: tuple[SearchResult, ...] = ()
    failures: tuple[Failure, ...] = ()
    pending: tuple[str, ...] = ()  # names of providers yet to answer

    @property
    def done(self) -> bool:
        return not self.pending


def _merge(held: SearchResult, other: SearchResult) -> SearchResult:
    """One result for a torrent two providers listed.

    The healthier listing wins — a stale cache undercounts seeders more often
    than a live one overcounts — and takes whatever the other knew that it
    didn't.
    """
    best, rest = (held, other) if held.seeders >= other.seeders else (other, held)
    return replace(
        best,
        size=best.size or rest.size,
        added=best.added or rest.added,
        announce=tuple(dict.fromkeys((*best.announce, *rest.announce))),
    )


def _ranked(results: dict[str, SearchResult]) -> tuple[SearchResult, ...]:
    """Most seeded first: the releases that will start playing soonest."""
    return tuple(sorted(
        results.values(), key=lambda r: (-r.seeders, -r.leechers, r.title.casefold())
    ))


def search(
    query: str,
    providers: Sequence[Provider],
    on_update: Callable[[SearchOutcome], None] | None = None,
) -> SearchOutcome:
    """Ask every provider for `query` and merge what they return.

    Blocks until all have answered or failed, so call it from a worker
    thread. `on_update` is called on that thread with a fresh outcome each
    time a provider settles; the last one is also the return value.
    """
    outcome = SearchOutcome(pending=tuple(p.name for p in providers))
    if not providers:
        return outcome

    merged: dict[str, SearchResult] = {}
    failures: list[Failure] = []
    pending = {p.name: None for p in providers}
    with ThreadPoolExecutor(len(providers), thread_name_prefix="search") as pool:
        asked = {pool.submit(p.search, query): p for p in providers}
        for future in as_completed(asked):
            provider = asked[future]
            try:
                found = future.result()
            except SearchError as exc:
                log.warning("search: %s %s", provider.name, exc)
                failures.append(Failure(provider.name, str(exc)))
            except Exception:
                log.exception("search: %s failed unexpectedly", provider.name)
                failures.append(Failure(provider.name, UNREADABLE))
            else:
                for result in found:
                    held = merged.get(result.info_hash)
                    merged[result.info_hash] = _merge(held, result) if held else result
            del pending[provider.name]
            outcome = SearchOutcome(_ranked(merged), tuple(failures), tuple(pending))
            if on_update is not None:
                on_update(outcome)
    return outcome

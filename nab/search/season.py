"""Putting a whole season together out of single-episode releases.

Indexers often carry a season only as separate episodes, each from several
release groups. What they list — title, size, seeders — is enough to choose
one release per episode: the title names the show, season, episode, quality
and group. It isn't enough to know how long the season is, so a season here
runs to the last episode anyone listed, and gaps before that are owned up to.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from nab.library.naming import clean_title, title_key
from nab.media import quality_tag
from nab.search.model import SearchResult
from nab.search.scope import holds_more
from nab.series import find_season_episode

# The group signs a release after its last hyphen; sites add tags after that.
_GROUP_RE = re.compile(
    r"-([a-z0-9]+)(?:\.(?:mkv|mp4|avi))?(?:\s*\[[^\]]*\])*[\s.…]*$", re.IGNORECASE
)
_DOLBY_VISION_RE = re.compile(r"\b(?:dv|dovi|dolby[ ._]?vision)\b", re.IGNORECASE)
# An indexer may cut a long title short, and the group with it. This much of
# a group's name is enough to recognise it by.
_GROUP_STEM = 3
# Below this share of the known episodes it isn't a season, just a few of them.
_MIN_COVERAGE = 0.5


@dataclass(slots=True, frozen=True)
class SeasonPick:
    """One release for each episode of a season, all of one quality."""

    show: str
    season: int
    quality: str  # as `quality_tag` has it, less the HDR; "" when unnamed
    episodes: tuple[tuple[int, SearchResult], ...]  # in viewing order
    missing: tuple[int, ...] = ()  # listed in some quality, or skipped over

    @property
    def results(self) -> tuple[SearchResult, ...]:
        return tuple(result for _, result in self.episodes)

    @property
    def size(self) -> int | None:
        """Bytes in all, or None when some listing didn't say."""
        sizes = [r.size for r in self.results]
        return sum(s for s in sizes if s) if all(sizes) else None

    @property
    def seeders(self) -> int:
        """Of its least seeded episode: the season is only as healthy as that."""
        return min(r.seeders for r in self.results)


# Releases that look and sound alike: the same group, the same kind of picture.
_Family = tuple[str, bool]


@dataclass(slots=True, frozen=True)
class _Listing:
    show: str
    year: int | None
    season: int
    episode: int
    quality: str
    family: _Family
    result: SearchResult


def _read(result: SearchResult) -> _Listing | None:
    """What a listing's title says it is, or None unless it's one episode."""
    title = result.title
    token = find_season_episode(title)
    if token is None or holds_more(title, token.end()):
        return None
    named = clean_title(title[: token.start()]) if token.start() else None
    if named is None or not title_key(named.name):
        return None
    group = _GROUP_RE.search(title)
    return _Listing(
        show=named.name,
        year=named.year,
        season=int(token.group(1)),
        episode=int(token.group(2)),
        quality=quality_tag(title, None).removesuffix("HDR").strip(),
        family=(
            group.group(1).casefold() if group else "",
            _DOLBY_VISION_RE.search(title) is not None,
        ),
        result=result,
    )


def _by_season(listings: Iterable[_Listing]) -> list[list[_Listing]]:
    """Listings grouped by show and season.

    A year only tells shows apart when there are two of them under one name;
    a listing that doesn't give it could then be either, and is left out.
    """
    shows: dict[str, list[_Listing]] = defaultdict(list)
    for listing in listings:
        shows[title_key(listing.show)].append(listing)
    seasons: dict[tuple, list[_Listing]] = defaultdict(list)
    for key, group in shows.items():
        remade = len({item.year for item in group if item.year}) > 1
        for item in group:
            if not remade:
                seasons[key, None, item.season].append(item)
            elif item.year:
                seasons[key, item.year, item.season].append(item)
    return list(seasons.values())


def _families(listings: Sequence[_Listing]) -> dict[str, _Family]:
    """Each listing's family by info-hash, with cut-off group names completed."""
    groups = {item.family[0] for item in listings}

    def whole(group: str) -> str:
        if len(group) < _GROUP_STEM:
            return group
        return max((g for g in groups if g.startswith(group)), key=len)

    return {
        item.result.info_hash: (whole(item.family[0]), item.family[1])
        for item in listings
    }


def _choose(listings: Sequence[_Listing]) -> tuple[tuple[int, SearchResult], ...]:
    """The best release for each episode, mixing families as little as possible.

    The family with the most episodes anyone seeds goes first, so picture,
    sound and subtitle timing stay the same throughout; the others fill in
    what it lacks. A release nobody seeds is only ever a last resort.
    """
    families = _families(listings)
    covers: dict[_Family, set[int]] = defaultdict(set)
    seeders: Counter[_Family] = Counter()
    for item in listings:
        if item.result.seeders:
            family = families[item.result.info_hash]
            covers[family].add(item.episode)
            seeders[family] += item.result.seeders

    def preference(item: _Listing) -> tuple:
        family = families[item.result.info_hash]
        return (
            item.result.seeders > 0, len(covers.get(family, ())),
            seeders[family], family, item.result.seeders,
        )

    chosen: dict[int, _Listing] = {}
    for item in listings:
        held = chosen.get(item.episode)
        if held is None or preference(item) > preference(held):
            chosen[item.episode] = item
    return tuple((number, chosen[number].result) for number in sorted(chosen))


def assemble_seasons(results: Iterable[SearchResult]) -> tuple[SeasonPick, ...]:
    """The seasons `results` can make up, one per quality.

    Season by season, each one's most complete quality first and the better
    seeded of equals.
    """
    listings = [item for r in results if (item := _read(r)) is not None]
    picks: list[SeasonPick] = []
    for season in _by_season(listings):
        listed = {item.episode for item in season}
        # Episode 0 is a special: worth having, but never missed.
        known = listed | set(range(1, max(listed) + 1))
        qualities: dict[str, list[_Listing]] = defaultdict(list)
        for item in season:
            qualities[item.quality].append(item)
        name = Counter(item.show for item in season).most_common(1)[0][0]
        for quality, items in qualities.items():
            episodes = _choose(items)
            if len(episodes) < 2 or len(episodes) < _MIN_COVERAGE * len(known):
                continue
            missing = known - {number for number, _ in episodes} - {0}
            picks.append(SeasonPick(
                name, season[0].season, quality, episodes, tuple(sorted(missing))
            ))
    picks.sort(key=lambda p: (
        title_key(p.show), p.season, len(p.missing), -p.seeders, p.quality
    ))
    return tuple(picks)

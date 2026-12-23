"""How much of a show a release holds, going by its title: an episode or whole seasons."""

import re
from dataclasses import dataclass

from nab.series import find_season_episode

# What follows an episode number when the release holds more than that one:
# `S01E01-E10`, `S01E01-10`, `S01E01 E02`.
_MORE_EPISODES_RE = re.compile(
    r"-(\d{1,3})(?!\w)"
    r"|[\s._]*[-–~&+]?[\s._]*(?:s\d{1,2}[\s._]*)?e(?:p[\s._]*)?(\d{1,3})",
    re.IGNORECASE,
)
# `S01E01E02`, run together.
_JOINED_EPISODES_RE = re.compile(r"s\d{1,2}e(\d{1,3})(?:e\d{1,3})*e(\d{1,3})\b", re.IGNORECASE)
# The rest are matched with dots and underscores already turned to spaces.
# Anime numbers episodes past the season: `Show S2 - 05`.
_DASHED_EPISODE_RE = re.compile(
    r"\bs(?:eason )?\d{1,2} - (\d{1,3})(?:v\d)?\b", re.IGNORECASE
)
# `S02`, `S01-S04`, `S01-04`, `S01 S02 S03`.
_SEASONS_RE = re.compile(
    r"\bs(\d{1,2})(?:(?:(?: ?[-–&+] ?| )s\d{1,2})*(?: ?[-–&+] ?| )s(\d{1,2})|-(\d{1,2}))?\b",
    re.IGNORECASE,
)
# `Season 2`, `Seasons 1-4`, `Season 1 to 4`.
_SEASONS_WORD_RE = re.compile(
    r"\bseasons? ?(\d{1,2})(?:(?: ?[-–&] ?| to )(?:s(?:eason )?)?(\d{1,2}))?\b", re.IGNORECASE
)
_SERIES_RE = re.compile(r"\bcomplete (?:tv )?series\b", re.IGNORECASE)
# A season released in halves isn't all there.
_PART_RE = re.compile(r" ?-? ?\(?(?:part|vol(?:ume)?) ?(\d)\b", re.IGNORECASE)


def _span(noun: str, first: int, last: int) -> str:
    return f"{noun} {first}" if first == last else f"{noun}s {first}–{last}"


@dataclass(slots=True, frozen=True)
class Scope:
    """What a release says it covers."""

    label: str           # `Season 2`, `Episode 5`
    whole: bool = False  # whole seasons, as against some episodes


def holds_more(title: str, end: int) -> re.Match[str] | None:
    """The rest of an episode range, if the episode token ending at `end` opens one."""
    return _MORE_EPISODES_RE.match(title, end)


def read_scope(title: str) -> Scope | None:
    """What `title` covers, or None when it doesn't say: a film, most likely."""
    if (token := find_season_episode(title)) is not None:
        first = last = int(token.group(2))
        if (more := holds_more(title, token.end())) is not None:
            last = int(more.group(1) or more.group(2))
        return Scope(_span("Episode", first, last))
    if (joined := _JOINED_EPISODES_RE.search(title)) is not None:
        return Scope(_span("Episode", int(joined.group(1)), int(joined.group(2))))

    text = " ".join(title.replace("_", " ").replace(".", " ").split())
    if (dashed := _DASHED_EPISODE_RE.search(text)) is not None:
        return Scope(_span("Episode", *[int(dashed.group(1))] * 2))
    seasons = _SEASONS_RE.search(text) or _SEASONS_WORD_RE.search(text)
    if seasons is not None:
        first, *rest = (int(n) for n in seasons.groups() if n)
        label = _span("Season", first, max([first, *rest]))
        if (part := _PART_RE.match(text, seasons.end())) is not None:
            return Scope(f"{label}, part {part.group(1)}")
        return Scope(label, whole=True)
    return Scope("Whole series", whole=True) if _SERIES_RE.search(text) else None

"""Torrent search: type a title, get releases to nab.

GTK-free at this level; the results page lives in ``nab.search.view``.
"""

from nab.search.config import SearchConfig
from nab.search.model import SearchResult
from nab.search.providers import PROVIDERS, Provider, SearchError
from nab.search.query import Failure, SearchOutcome, is_query, search
from nab.search.season import SeasonPick, assemble_seasons

__all__ = [
    "PROVIDERS",
    "Failure",
    "Provider",
    "SearchConfig",
    "SearchError",
    "SearchOutcome",
    "SearchResult",
    "SeasonPick",
    "assemble_seasons",
    "is_query",
    "search",
]

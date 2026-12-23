"""Optional TMDB artwork and title details. Network and disk writes run off
the GTK thread."""

import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from nab.config import load_config, save_config
from nab.paths import cache_home

log = logging.getLogger(__name__)

_API = "https://api.themoviedb.org/3"
_RETRY_SECONDS = 300
_CAST_SHOWN = 6
_MAKERS_SHOWN = 3
_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="artwork")
_LOCK = threading.Lock()
_PENDING = {}
_RETRY = {}
_STATUS = {}


def settings() -> dict:
    return load_config().get("artwork", {})


def configure(token: str) -> None:
    data = load_config()
    data.setdefault("artwork", {})["token"] = token.strip()
    save_config(data)
    with _LOCK:
        _RETRY.clear()
        _STATUS.clear()


def error_message(error: Exception) -> str:
    if isinstance(error, HTTPError):
        if error.code in (401, 403):
            return "TMDB rejected the token. Use your API Read Access Token."
        if error.code == 429:
            return "TMDB is busy. Please try again later."
        return f"TMDB returned an error (HTTP {error.code}). Try again later."
    if isinstance(error, OSError):
        return "Could not connect to TMDB. Check your internet connection and try again."
    return "Could not load artwork. Please try again."


def status(key: str, kind: str, name: str, year: int | None) -> str:
    path = cached(key, kind, name, year)
    if path.exists():
        return "Poster saved for offline use. Use Change match… to choose another title."
    if not settings().get("token"):
        return "Add a TMDB token in Preferences → Artwork to fetch posters."
    with _LOCK:
        return _STATUS.get(path, "Looking up artwork…")


def _get(url: str, token: str = "") -> bytes:
    headers = {"User-Agent": "Nab", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=10) as response:
        data = response.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise ValueError("Artwork response too large")
    return data


def search(name: str, kind: str, token: str) -> list[dict]:
    url = f"{_API}/search/{kind}?" + urlencode({
        "query": name, "include_adult": "false",
    })
    return json.loads(_get(url, token)).get("results", [])


def _normal(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name).casefold() if c.isalnum())


def match(results: list[dict], name: str, year: int | None, kind: str) -> dict | None:
    """Only auto-select an unambiguous title (of the right year, when known).

    An exact title wins. Failing that, a lone result is trusted: TMDB also
    searches translated titles but answers with the English one, so a
    localized name never equals what comes back.
    """
    field = "title" if kind == "movie" else "name"
    date = "release_date" if kind == "movie" else "first_air_date"
    plausible = [r for r in results if r.get("poster_path") and
                 (year is None or str(r.get(date, ""))[:4] == str(year))]
    exact = [r for r in plausible if _normal(name) in
             {_normal(r.get(field, "")), _normal(r.get("original_" + field, ""))}]
    candidates = exact or plausible
    return candidates[0] if len(candidates) == 1 else None


def identity(key: str, kind: str, name: str, year: int | None) -> str:
    return hashlib.sha256(json.dumps([key, kind, name, year]).encode()).hexdigest()


def cached(key: str, kind: str, name: str, year: int | None) -> Path:
    return cache_home() / "artwork" / (identity(key, kind, name, year) + ".jpg")


def _download(result: dict, path: Path) -> None:
    poster = result.get("poster_path", "")
    if not re.fullmatch(r"/[A-Za-z0-9]+\.(jpg|png)", poster):
        raise ValueError("Invalid poster path")
    data = _get("https://image.tmdb.org/t/p/w500" + poster)
    if not (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n")):
        raise ValueError("Invalid poster image")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def _names(people: list[dict], limit: int) -> list[str]:
    return [p["name"] for p in people if p.get("name")][:limit]


def condense(raw: dict, kind: str) -> dict:
    """What the library shows of a TMDB title, in a shape of our own.

    Kept small and flat so the cache doesn't tie the views to TMDB's schema.
    """
    credits = raw.get("credits") or {}
    if kind == "movie":
        runtime = raw.get("runtime")
        makers = [p for p in credits.get("crew") or [] if p.get("job") == "Director"]
    else:
        runtime = next(iter(raw.get("episode_run_time") or []), None)
        makers = raw.get("created_by") or []
    return {
        "id": int(raw["id"]),
        "overview": str(raw.get("overview") or "").strip(),
        "genres": _names(raw.get("genres") or [], limit=4),
        "runtime": int(runtime) if runtime else None,
        # An unrated title reports 0.0, which is not a verdict.
        "rating": round(float(raw["vote_average"]), 1) if raw.get("vote_count") else None,
        "makers": _names(makers, _MAKERS_SHOWN),
        "cast": _names(credits.get("cast") or [], _CAST_SHOWN),
    }


def _details_path(key: str, kind: str, name: str, year: int | None) -> Path:
    return cached(key, kind, name, year).with_suffix(".json")


def details(key: str, kind: str, name: str, year: int | None) -> dict | None:
    """The title's saved details, if a match has been made. Never the network."""
    try:
        found = json.loads(_details_path(key, kind, name, year).read_text())
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _save_details(result: dict, kind: str, token: str, path: Path) -> dict:
    url = f"{_API}/{kind}/{int(result['id'])}?" + urlencode({"append_to_response": "credits"})
    found = condense(json.loads(_get(url, token)), kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(found))
    temporary.replace(path)
    return found


def _try_save_details(result: dict, kind: str, token: str, path: Path) -> None:
    """Details ride along with a poster, but never cost the poster itself."""
    try:
        _save_details(result, kind, token, path)
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("couldn't fetch details for TMDB %s %s", kind, result.get("id"))


def choose(key: str, kind: str, name: str, year: int | None, result: dict) -> None:
    # A manual selection replaces the cached automatic selection and survives restarts.
    _download(result, cached(key, kind, name, year))
    details_path = _details_path(key, kind, name, year)
    # The old details describe the title this one replaces.
    details_path.unlink(missing_ok=True)
    if token := settings().get("token", ""):
        _try_save_details(result, kind, token, details_path)


def _once(slot: Path, callback: Callable, work: Callable[[], object | None]) -> None:
    """Run `work` on a worker once for `slot`, however many callers ask.

    Everyone waiting gets its result; a miss (None) is remembered for a
    while, so freshly rebuilt widgets don't each start a new lookup.
    """
    with _LOCK:
        if slot in _PENDING:
            _PENDING[slot].append(callback)
            return
        if _RETRY.get(slot, 0) > time.monotonic():
            # Deliver the previous outcome to freshly rebuilt widgets too.
            _POOL.submit(callback, None)
            return
        _PENDING[slot] = [callback]

    def run():
        found = None
        try:
            found = work()
        finally:
            with _LOCK:
                callbacks = _PENDING.pop(slot)
                if found is None:
                    _RETRY[slot] = time.monotonic() + _RETRY_SECONDS
            for done in callbacks:
                done(found)

    _POOL.submit(run)


def request(key: str, kind: str, name: str, year: int | None, callback) -> None:
    """Callback runs on a worker; callers must marshal GTK updates themselves."""
    path = cached(key, kind, name, year)
    if path.exists():
        callback(path)
        return
    token = settings().get("token", "")
    if not token:
        return
    details_path = _details_path(key, kind, name, year)

    def work():
        message = "No unique title match. Use Change match… to select artwork."
        with _LOCK:
            _STATUS[path] = "Looking up artwork…"
        try:
            result = match(search(name, kind, token), name, year, kind)
            if result:
                _download(result, path)
                _try_save_details(result, kind, token, details_path)
                return path
        except (OSError, ValueError, KeyError, TypeError) as exc:
            message = error_message(exc)
        finally:
            with _LOCK:
                _STATUS[path] = message
        return None

    _once(path, callback, work)


def request_details(key: str, kind: str, name: str, year: int | None, callback) -> None:
    """Fetch details for a title that has none saved — one shelved before
    details existed, or whose fetch failed alongside its poster.

    Callback runs on a worker with the details, or None when the title has no
    unambiguous match (a hand-picked one must be picked again).
    """
    if (found := details(key, kind, name, year)) is not None:
        callback(found)
        return
    token = settings().get("token", "")
    if not token:
        return
    path = _details_path(key, kind, name, year)

    def work():
        try:
            result = match(search(name, kind, token), name, year, kind)
            return _save_details(result, kind, token, path) if result else None
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("couldn't fetch details for %r", name)
            return None

    _once(path, callback, work)

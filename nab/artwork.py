"""Optional TMDB artwork. Network and disk writes run off the GTK thread."""

import hashlib
import json
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from nab.config import load_config, save_config
from nab.paths import cache_home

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
    url = f"https://api.themoviedb.org/3/search/{kind}?" + urlencode({
        "query": name, "include_adult": "false",
    })
    return json.loads(_get(url, token)).get("results", [])


def _normal(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name).casefold() if c.isalnum())


def match(results: list[dict], name: str, year: int | None, kind: str) -> dict | None:
    """Only auto-select an unambiguous exact title (and year when known)."""
    field = "title" if kind == "movie" else "name"
    date = "release_date" if kind == "movie" else "first_air_date"
    candidates = [r for r in results if r.get("poster_path") and
                  _normal(name) in {_normal(r.get(field, "")),
                                    _normal(r.get("original_" + field, ""))} and
                  (year is None or str(r.get(date, ""))[:4] == str(year))]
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


def choose(key: str, kind: str, name: str, year: int | None, result: dict) -> None:
    # A manual selection replaces the cached automatic selection and survives restarts.
    _download(result, cached(key, kind, name, year))


def request(key: str, kind: str, name: str, year: int | None, callback) -> None:
    """Callback runs on a worker; callers must marshal GTK updates themselves."""
    path = cached(key, kind, name, year)
    if path.exists():
        callback(path)
        return
    token = settings().get("token", "")
    if not token:
        return
    with _LOCK:
        if path in _PENDING:
            _PENDING[path].append(callback)
            return
        if _RETRY.get(path, 0) > time.monotonic():
            # Deliver the previous outcome to freshly rebuilt widgets too.
            _POOL.submit(callback, None)
            return
        _PENDING[path] = [callback]
        _STATUS[path] = "Looking up artwork…"

    def work():
        found = None
        message = "No unique title match. Use Change match… to select artwork."
        try:
            result = match(search(name, kind, token), name, year, kind)
            if result:
                _download(result, path)
                found = path
        except (OSError, ValueError, KeyError, TypeError) as exc:
            message = error_message(exc)
        finally:
            with _LOCK:
                _STATUS[path] = message
                callbacks = _PENDING.pop(path)
                if found is None:
                    _RETRY[path] = time.monotonic() + 300
            for done in callbacks:
                done(found)

    _POOL.submit(work)

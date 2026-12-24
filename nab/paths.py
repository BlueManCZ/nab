"""Centralized XDG Base Directory paths for the nab application."""

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

_APP = "nab"


def _xdg(var: str, default: Path) -> Path:
    """App-scoped XDG dir: ``$<var>/nab`` or ``<default>/nab``."""
    base = os.environ.get(var)
    return (Path(base) if base else default) / _APP


def config_home() -> Path:
    return _xdg("XDG_CONFIG_HOME", Path.home() / ".config")


def data_home() -> Path:
    return _xdg("XDG_DATA_HOME", Path.home() / ".local" / "share")


def cache_home() -> Path:
    return _xdg("XDG_CACHE_HOME", Path.home() / ".cache")


def runtime_dir() -> Path:
    # Unlike the others this is the bare base dir, not app-scoped: callers
    # name their own files (e.g. nab-mpv-<pid>.sock) rather than nest a subdir.
    base = os.environ.get("XDG_RUNTIME_DIR")
    return Path(base) if base else Path("/tmp")


def make_private(path: Path) -> None:
    """Close `path` to everyone but its owner, where the filesystem allows it."""
    try:
        mode = path.stat().st_mode
        if mode & 0o077:
            path.chmod(mode & 0o700)
    except OSError as exc:
        log.warning("couldn't restrict access to %s: %s", path, exc)

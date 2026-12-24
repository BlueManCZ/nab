"""Shared configuration utilities for reading and writing config.toml."""

import logging
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import tomli_w

from nab.paths import config_home, make_private

log = logging.getLogger(__name__)


def config_path() -> Path:
    return config_home() / "config.toml"


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {}
    make_private(path)
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError):  # ValueError: bad TOML, or not UTF-8
        log.exception("failed to parse %s; using defaults", path)
        return {}


def _set_aside_if_broken(path: Path) -> None:
    """Keep a copy of a config file that doesn't parse.

    load_config() reads one as empty, so what is about to be saved over it
    lacks everything it held. Raises OSError if it can't be read or copied,
    which must stop the save.
    """
    if not path.exists():
        return
    content = path.read_bytes()
    try:
        tomllib.loads(content.decode())
    except ValueError:
        fd, backup = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.broken-")
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        log.warning("%s doesn't parse; kept a copy at %s", path, backup)


def save_config(data: dict[str, Any]) -> None:
    """Replace config.toml with `data`, readable only by its owner."""
    # Resolved, so a config symlinked from elsewhere stays a symlink.
    path = config_path().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    _set_aside_if_broken(path)
    # Moved into place whole, so a crash mid-write can't leave half a file.
    # mkstemp creates it with mode 0600.
    fd, partial = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            tomli_w.dump(data, f)
        os.replace(partial, path)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise

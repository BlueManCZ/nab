"""A GitHub issue with the versions already filled in.

Versions only: nothing here may say what someone watches or where they keep
it. So no titles, links, paths, settings, logs or error messages, which tend
to quote the others.
"""

import functools
import os
import platform
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlencode

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from nab import __version__

REPOSITORY = "https://github.com/BlueManCZ/nab"
_NOT_FOUND = "not found"
_PACKAGES = ("yt-dlp", "libtorrent", "subliminal", "PyGObject")

_BODY = """\
**What happened?**



**How can it be reproduced?**

1. 

<!-- This will be public. Leave out titles, links and file names you'd rather \
keep to yourself. -->

**Versions**

{versions}
"""


def _installed_by() -> str:
    """How this Nab got here, without saying where it is."""
    if "/uv/tools/" in f"{sys.prefix}/":
        return "installer"
    if (Path(__file__).parents[1] / ".git").exists():
        return "checkout"
    return "package"


def _system() -> str:
    try:
        return platform.freedesktop_os_release()["PRETTY_NAME"]
    except (OSError, KeyError):
        return platform.system()


def _desktop() -> str:
    names = (os.environ.get(v) for v in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE"))
    return ", ".join(filter(None, names)) or "unknown"


def _mpv_version() -> str:
    if (mpv := shutil.which("mpv")) is None:
        return _NOT_FOUND
    try:
        output = subprocess.run(
            [mpv, "--no-config", "--version"],
            capture_output=True, text=True, timeout=2, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    # "mpv v0.40.0 Copyright © …"
    words = output.split(maxsplit=2)
    return words[1] if len(words) > 1 else "unknown"


def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return _NOT_FOUND


def _library_version(library) -> str:
    return ".".join(
        str(getattr(library, f"get_{part}_version")()) for part in ("major", "minor", "micro")
    )


@functools.cache
def versions() -> str:
    """What Nab is running on, one Markdown list item per line."""
    found = {
        "Nab": f"{__version__} ({_installed_by()})",
        "System": _system(),
        "Desktop": _desktop(),
        "mpv": _mpv_version(),
        "GTK": _library_version(Gtk),
        "libadwaita": _library_version(Adw),
        "Python": platform.python_version(),
        **{name: _package_version(name) for name in _PACKAGES},
    }
    return "\n".join(f"- {name}: {value}" for name, value in found.items())


def report_url() -> str:
    """The new issue page, for the user to finish and submit."""
    return f"{REPOSITORY}/issues/new?{urlencode({'body': _BODY.format(versions=versions())})}"

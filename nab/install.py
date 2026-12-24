"""The launcher entry, and whether the system has what Nab needs.

uv puts Nab in an environment of its own, but can neither add it to the app
launcher nor install mpv and GTK. install.sh runs ``nab --install`` for the
first and ``nab --check`` for the second.
"""

import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from nab import APP_ID
from nab.paths import data_home

_DESKTOP_FILE = f"{APP_ID}.desktop"
_MIN_ADWAITA = (1, 6)

# Characters the desktop entry spec reserves inside an Exec argument.
_EXEC_RESERVED = frozenset(" \t\"'\\<>~|&;$*?#()`")


def _desktop_path() -> Path:
    # data_home() is Nab's own directory; launcher entries sit beside it.
    return data_home().parent / "applications" / _DESKTOP_FILE


def _exec_argument(path: str) -> str:
    """Quote `path` for an Exec line, per the desktop entry spec.

    The backslashes quoting adds are doubled, because the file's values are
    unescaped once before the line is split into arguments.
    """
    path = path.replace("%", "%%")
    if not _EXEC_RESERVED.intersection(path):
        return path
    quoted = re.sub(r'(["`$\\])', r"\\\1", path)
    return '"{}"'.format(quoted.replace("\\", "\\\\"))


def _render(template: str) -> str:
    """The launcher entry, pointed at the Nab that is running.

    By full path: launchers often start without ~/.local/bin on PATH.
    """
    command = Path(sys.executable).with_name("nab")
    values = {
        "Exec": f"{_exec_argument(str(command))} %U",
        "TryExec": str(command).replace("\\", "\\\\"),
    }
    return re.sub(
        r"^(Exec|TryExec)=.*$",
        lambda match: f"{match[1]}={values[match[1]]}",
        template,
        flags=re.MULTILINE,
    )


def _refresh_launcher(directory: Path) -> None:
    """Have file managers notice the change now rather than at next login."""
    if (tool := shutil.which("update-desktop-database")) is not None:
        subprocess.run([tool, str(directory)], check=False)


def install() -> int:
    """Add Nab to the app launcher and the "Open With" menu."""
    template = Path(__file__).with_name("data") / _DESKTOP_FILE
    target = _desktop_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_render(template.read_text()))
    _refresh_launcher(target.parent)
    print(f"Added {target}")
    return 0


def uninstall() -> int:
    """Take Nab off the app launcher. Settings and library stay."""
    target = _desktop_path()
    if target.exists():
        target.unlink()
        _refresh_launcher(target.parent)
        print(f"Removed {target}")
    return 0


def _gtk_problem() -> str | None:
    """What keeps Nab's window from opening, if anything."""
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw
    except (ImportError, ValueError) as exc:
        return f"GTK 4 or libadwaita can't be loaded ({exc})"
    version = (Adw.get_major_version(), Adw.get_minor_version())
    if version < _MIN_ADWAITA:
        found, needed = (".".join(map(str, v)) for v in (version, _MIN_ADWAITA))
        return f"libadwaita {found} is too old, Nab needs {needed} or newer"
    return None


def check() -> int:
    """Report what's missing from the system. Returns 1 if Nab can't work."""
    from nab.subtitles import is_available as has_subtitles
    from nab.torrent import is_available as has_torrents

    missing = [problem] if (problem := _gtk_problem()) else []
    if shutil.which("mpv") is None:
        missing.append("mpv isn't installed, and it plays everything")
    optional = [
        note
        for found, note in (
            (shutil.which("ffprobe"), "ffprobe (part of FFmpeg): subtitles can't be retimed"),
            (shutil.which("ffmpeg"), "ffmpeg: black bars can't be cropped"),
            (shutil.which("deno"), "Deno: some YouTube formats may be missing"),
            (has_torrents(), "libtorrent: torrents and search are off"),
            (has_subtitles(), "subliminal: subtitles aren't looked up"),
        )
        if not found
    ]
    for line in missing:
        print(f"Missing: {line}")
    for line in optional:
        print(f"Optional: {line}")
    if not missing:
        print("Nab has everything it needs.")
    return 1 if missing else 0


COMMANDS: dict[str, Callable[[], int]] = {
    "--install": install,
    "--uninstall": uninstall,
    "--check": check,
}

"""Actionable torrent diagnostics, independent of libtorrent and GTK."""

import errno
import shutil
from pathlib import Path


def storage_message(cache: Path) -> str:
    return (
        f'The torrent cache drive is full ({cache}). '
        'Free space on this drive or choose another cache directory in '
        'Preferences → Torrents → Cache directory, then retry.'
    )


def check_storage(cache: Path) -> None:
    """Reject a download when no space is available to the current user."""
    if shutil.disk_usage(cache).free == 0:
        raise OSError(storage_message(cache))


def download_error(error, cache: Path) -> str:
    if not error.value():
        return ""
    # libtorrent's generic/system categories expose native errno values.
    if error.value() == errno.ENOSPC and error.category().name() in (
        "generic", "system",
    ):
        return storage_message(cache)
    return (
        f"Torrent download failed: {error.message()}. "
        "Check that the cache drive is connected, writable, and has free space, "
        "then retry."
    )


def metadata_hint(connected: int, discovered: int) -> str:
    if connected:
        return (
            "Connected peers have not supplied metadata yet. "
            "Keep waiting or try a .torrent file or another source."
        )
    if discovered:
        return (
            "Peers were found, but none are connected. "
            "Check your network or VPN, or try another source."
        )
    return (
        "No peers found yet. The torrent may be unavailable, or peer discovery "
        "may be blocked. Check your network or VPN, or try another source."
    )

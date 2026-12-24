#!/usr/bin/env sh
# Installs or updates Nab for the current user, using uv.
#
#   curl -LsSf https://raw.githubusercontent.com/BlueManCZ/nab/main/install.sh | sh
#
# See usage() for the options. Never asks for root: system packages that are
# missing are named, not installed.

set -eu

REPOSITORY='https://github.com/BlueManCZ/nab'
SOURCE="${NAB_SOURCE:-git+$REPOSITORY.git}"
# The newest Python that libtorrent publishes builds for. uv downloads it if
# the system has another.
PYTHON='3.13'

usage() {
    cat <<'EOF'
Usage: install.sh [--uninstall | --system-packages | --help]

  (no option)        Install Nab, or update it and yt-dlp to the latest version.
  --uninstall        Remove Nab. Your settings, library and downloads stay.
  --system-packages  Print the command that installs the system packages.

Environment:
  NAB_SOURCE         Install from here instead of GitHub, e.g. a checkout's path.
EOF
}

say() { printf '%s\n' "$*"; }
err() { printf '%s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

# The command that installs what Nab needs on this distribution, or nothing
# if it isn't one we know. CI installs from these lists.
system_packages() {
    # In a subshell, so os-release's variables stay out of the script.
    family="$(
        # shellcheck source=/dev/null
        if [ -r /etc/os-release ]; then . /etc/os-release; fi
        printf '%s %s' "${ID:-}" "${ID_LIKE:-}"
    )"
    for name in $family; do
        case "$name" in
            arch)
                say 'sudo pacman -S --needed base-devel git mpv ffmpeg gtk4 libadwaita cairo gobject-introspection-runtime deno'
                return ;;
            debian|ubuntu)
                say 'sudo apt install build-essential git pkg-config mpv ffmpeg python3-dev libcairo2-dev libgirepository-2.0-dev gir1.2-gtk-4.0 gir1.2-adw-1'
                return ;;
            fedora)
                say 'sudo dnf install gcc git pkgconf-pkg-config mpv /usr/bin/ffprobe python3-devel cairo-gobject-devel gobject-introspection gtk4 libadwaita'
                return ;;
            gentoo)
                say 'sudo emerge --ask --noreplace dev-vcs/git media-video/mpv media-video/ffmpeg gui-libs/gtk gui-libs/libadwaita'
                return ;;
        esac
    done
}

suggest_packages() {
    command="$(system_packages)"
    if [ -n "$command" ]; then
        err 'Install the system packages with:'
        err
        err "    $command"
    else
        err "Install them with your package manager. $REPOSITORY#installation lists them."
    fi
}

# PyGObject and pycairo are compiled during the install. Looking first gives a
# clear answer in place of a compiler's.
check_build_tools() {
    missing=''
    have git || missing="$missing git"
    have cc || have gcc || missing="$missing C-compiler"
    if have pkg-config; then
        for library in cairo cairo-gobject girepository-2.0; do
            pkg-config --exists "$library" || missing="$missing $library"
        done
    else
        missing="$missing pkg-config"
    fi
    if [ -n "$missing" ]; then
        err "Nab can't be installed yet. Missing:$missing"
        suggest_packages
        err
        err 'Then run this installer again.'
        exit 1
    fi
}

ensure_uv() {
    if have uv; then return; fi
    PATH="$HOME/.local/bin:$PATH"
    export PATH
    if have uv; then return; fi

    # stdin is the script itself under curl | sh, so ask on the terminal.
    if ! (: </dev/tty) 2>/dev/null; then
        err 'Nab is installed with uv, which is missing. Get it from'
        err 'https://docs.astral.sh/uv/ and run this installer again.'
        exit 1
    fi
    printf 'Nab is installed with uv, which is missing. Get it from astral.sh? [Y/n] ' >/dev/tty
    read -r answer </dev/tty
    case "$answer" in
        [Nn]*) err 'Nothing was installed.'; exit 1 ;;
    esac
    curl -LsSf https://astral.sh/uv/install.sh | sh
    have uv || { err "uv couldn't be installed."; exit 1; }
}

# By full path, so another program called nab is never run by mistake.
nab_command() { printf '%s/nab' "$(uv tool dir --bin)"; }

do_install() {
    check_build_tools
    ensure_uv
    say 'Installing Nab. This can take a few minutes the first time.'
    # --upgrade moves the dependencies too, which is how yt-dlp keeps up with
    # the sites it supports.
    uv tool install --force --upgrade --reinstall-package nab --python "$PYTHON" \
        "nab[torrent,subtitles] @ $SOURCE"

    nab="$(nab_command)"
    "$nab" --install
    say
    if ! "$nab" --check; then
        suggest_packages
        exit 1
    fi
    say
    say 'Done. Open Nab from your app launcher.'
    if ! have nab; then
        say "To run it as 'nab' in a terminal too, run: uv tool update-shell"
    fi
}

do_uninstall() {
    PATH="$PATH:$HOME/.local/bin"
    if ! have uv || ! uv tool list 2>/dev/null | grep -q '^nab '; then
        err "This installer didn't install Nab here."
        exit 1
    fi
    # While there is still a Nab to ask.
    "$(nab_command)" --uninstall || true
    uv tool uninstall nab
    say 'Your settings, library and downloads were kept, in:'
    say "  ${XDG_CONFIG_HOME:-$HOME/.config}/nab"
    say "  ${XDG_DATA_HOME:-$HOME/.local/share}/nab"
    say "  ${XDG_CACHE_HOME:-$HOME/.cache}/nab"
}

# Called on the last line, so a download cut short runs nothing.
main() {
    case "${1:-}" in
        '') do_install ;;
        --uninstall) do_uninstall ;;
        --system-packages) system_packages ;;
        --help|-h) usage ;;
        *) err "Unknown option: $1"; usage >&2; exit 2 ;;
    esac
}

main "$@"

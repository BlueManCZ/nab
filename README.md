# Nab

A native GTK4/libadwaita app for Linux that plays local files, web videos, magnet
links and torrents through [mpv](https://mpv.io).

Paste a link or open a file, and Nab finds the stream, plays it and remembers
where you left off. Video plays in mpv's own window, which keeps HDR working on
compositors that support it.

![Nab's library, with a film to resume and a grid of titles](docs/images/library.webp)

> Nab is in early development. Expect rough edges.

## Features

- **Plays almost anything:** local files, YouTube and other sites supported by
  yt-dlp, magnet links and `.torrent` files
- **Instant torrent streaming:** watch while it downloads, with more downloads
  running in the background
- **Library:** movies and shows grouped by title, with posters and details from TMDB
- **History and resume:** pick up any video where you stopped
- **Series support:** episode picker, automatic next episode and download ahead
- **Search:** look up titles on public torrent indexers (off by default)
- **Subtitles:** found automatically and retimed to match the video
- **HDR:** uses mpv's `gpu-next` renderer
- **Ambient lighting:** RGB devices follow the picture through OpenRGB

## Installation

Nab runs from a source checkout. You need Python 3.12 or newer, libadwaita 1.6
or newer, [uv](https://docs.astral.sh/uv/), and these system packages:

**Arch Linux**

```sh
sudo pacman -S --needed base-devel mpv ffmpeg gtk4 libadwaita cairo gobject-introspection
```

**Debian 13+ / Ubuntu 24.10+**

```sh
sudo apt install build-essential pkg-config mpv ffmpeg python3-dev libcairo2-dev libgirepository-2.0-dev gir1.2-gtk-4.0 gir1.2-adw-1
```

**Fedora**

```sh
sudo dnf install gcc pkgconf-pkg-config mpv /usr/bin/ffprobe python3-devel cairo-gobject-devel gobject-introspection-devel gtk4 libadwaita
```

**Gentoo**

```sh
sudo emerge --ask media-video/mpv media-video/ffmpeg gui-libs/gtk gui-libs/libadwaita
```

Then get Nab and its Python dependencies:

```sh
git clone https://github.com/BlueManCZ/nab.git
cd nab
uv sync --all-extras
```

`--all-extras` adds torrent and subtitle support. Leave it out for a minimal
install. If `libtorrent` has no build for your Python version, add
`--python 3.13`.

To add Nab to your app launcher and the file manager's "Open With" menu:

```sh
uv run scripts/install-user-desktop.py
```

Run this again if you move the checkout.

For YouTube, also install [Deno](https://deno.com), which yt-dlp needs to reach
all formats.

### Updating

```sh
git pull
uv sync --all-extras
```

If a site stops working, a newer yt-dlp often fixes it:

```sh
uv sync --all-extras --upgrade-package yt-dlp
```

This changes `uv.lock`. Run `git restore uv.lock` before the next `git pull`.

## Usage

```sh
uv run nab                                        # open the app
uv run nab video.mkv                              # play a local file
uv run nab "https://www.youtube.com/watch?v=..."  # play a web video
uv run nab "magnet:?xt=urn:btih:..."              # stream a magnet link
uv run nab release.torrent                        # stream a torrent
```

## Documentation

- [User guide](docs/guide.md): library, downloads, search, subtitles, artwork and lighting
- [Configuration](docs/configuration.md): all settings and where data is stored

Found a bug or have an idea? [Open an issue](https://github.com/BlueManCZ/nab/issues).

## Legal

Nab does not host or distribute any content. You are responsible for making sure
you have the right to access what you play or download. Torrents also upload to
other peers and show them your IP address; see
[Privacy](docs/guide.md#privacy).

This product uses the TMDB API but is not endorsed or certified by TMDB.

The screenshot shows posters of Blender open films, used under Creative Commons
licenses. See [image credits](docs/images/CREDITS.md).

## License

[GPL-3.0-or-later](LICENSE)

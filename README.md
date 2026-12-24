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

You need libadwaita 1.6 or newer and a few system packages:

**Arch Linux**

```sh
sudo pacman -S --needed base-devel git mpv ffmpeg gtk4 libadwaita cairo gobject-introspection deno
```

**Debian 13+ / Ubuntu 24.10+**

```sh
sudo apt install build-essential git pkg-config mpv ffmpeg python3-dev libcairo2-dev libgirepository-2.0-dev gir1.2-gtk-4.0 gir1.2-adw-1
```

**Fedora**

```sh
sudo dnf install gcc git pkgconf-pkg-config mpv /usr/bin/ffprobe python3-devel cairo-gobject-devel gobject-introspection-devel gtk4 libadwaita
```

**Gentoo**

```sh
sudo emerge --ask --noreplace dev-vcs/git media-video/mpv media-video/ffmpeg gui-libs/gtk gui-libs/libadwaita
```

Then install Nab:

```sh
curl -LsSf https://raw.githubusercontent.com/BlueManCZ/nab/main/install.sh | sh
```

[The script](install.sh) installs Nab for your user with
[uv](https://docs.astral.sh/uv/) and adds it to your app launcher and the file
manager's "Open With" menu. It never asks for root, and tells you if something is
missing.

For YouTube, also install [Deno](https://deno.com), which yt-dlp needs to reach
all formats.

### Updating

Run the same command again. It also updates yt-dlp, which often helps when a site
stops working.

### Uninstalling

```sh
curl -LsSf https://raw.githubusercontent.com/BlueManCZ/nab/main/install.sh | sh -s -- --uninstall
```

Your settings, library and downloads are kept.

### Running from a checkout

```sh
git clone https://github.com/BlueManCZ/nab.git
cd nab
uv sync --all-extras
uv run nab
```

`--all-extras` adds torrent and subtitle support. If `libtorrent` has no build for
your Python version, add `--python 3.13`. `uv run nab --install` adds the checkout
to your app launcher; run it again if you move the checkout.

## Usage

Open Nab from your app launcher, or from a terminal:

```sh
nab                                        # open the app
nab video.mkv                              # play a local file
nab "https://www.youtube.com/watch?v=..."  # play a web video
nab "magnet:?xt=urn:btih:..."              # stream a magnet link
nab release.torrent                        # stream a torrent
nab --check                                # see if anything is missing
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

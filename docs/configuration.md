# Configuration

Most settings live in **Preferences**. They are stored in
`$XDG_CONFIG_HOME/nab/config.toml` (usually `~/.config/nab/config.toml`), which
you can also edit by hand. Every field is optional, and
the values below are the defaults. Subtitle settings are only
available in the file.

```toml
[playback]
volume = 80.0              # 0–100, updated when you move the slider
autoplay_next = true       # start the next episode when one ends
crop_black_bars = true     # crop bars that are part of the video

[torrent]
# cache_dir = "/path/to/cache"  # default: $XDG_CACHE_HOME/nab/torrents
metadata_timeout = 180     # seconds to wait for a magnet's metadata
download_ahead = 1         # upcoming episodes to fetch; 0 turns it off

[search]
enabled = []               # indexers to ask: "knaben", "piratebay"; none turns search off

[subtitles]
enabled = true             # look for subtitles automatically
languages = ["en"]         # ISO 639 codes; the first is selected by default
save_next_to_video = true  # false keeps them in $XDG_CACHE_HOME/nab/subtitles
sync = true                # retime downloaded subtitles to match the video

[subtitles.opensubtitles]  # optional extra provider
# username = "..."
# password = "..."

[artwork]
# token = "..."            # TMDB API Read Access Token

[ambient]
enabled = false
brightness = 1.0           # 0.1–4.0
saturation = 1.0           # 0.0–2.0
smoothing = 1.0            # 0.1–3.0, seconds to settle on a new colour
strip = "left-to-right"    # or "right-to-left", "single"
excluded = []              # OpenRGB device names to leave alone
# host = "127.0.0.1"       # OpenRGB server
# port = 6742
```

The TMDB token and OpenSubtitles password are stored as plain text, in a file only
your user can read.

If the file has a syntax error, Nab uses the defaults until it is fixed. Should a
setting be saved in the meantime, your version is kept next to it as
`config.toml.broken-…`.

## Where Nab keeps its data

| Path | Contents |
| --- | --- |
| `$XDG_CONFIG_HOME/nab/config.toml` | Settings |
| `$XDG_DATA_HOME/nab/history.db` | Watch history and resume positions |
| `$XDG_CACHE_HOME/nab/torrents` | Downloaded torrent data |
| `$XDG_CACHE_HOME/nab/metainfo` | `.torrent` files fetched from URLs |
| `$XDG_CACHE_HOME/nab/subtitles` | Subtitles for streamed torrents |
| `$XDG_CACHE_HOME/nab/artwork` | Posters, title details and manual matches |

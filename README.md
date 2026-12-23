# Nab

A native GTK4/libadwaita app for watching local files, web URLs (YouTube etc.),
magnet links and `.torrent` files — on disk or straight from a URL. Nab resolves
and streams each source — running its own torrent engine for magnets and torrents —
then drives mpv, which handles the actual playback in its own window. Everything
you nab gets recorded in history.

## Architecture in one paragraph

mpv runs as a **subprocess in its own window** with `--vo=gpu-next`, so HDR works on
Wayland and X11 compositors that support it. Nab's GTK4 / libadwaita window is a
*controller* — input bar, transport controls, history sidebar — and talks to mpv over a
JSON IPC socket. We do not embed mpv into the GTK widget: mainline mpv has no Wayland
support for `--wid` (upstream issue [#9654][9654], open since 2021), and the libmpv
render API would cost us `gpu-next`/HDR (issue [#6575][6575], open since 2019). The
honest trade is two windows on screen but real HDR. If embedded HDR ever becomes
non-negotiable we replace mpv with a `FFmpeg + libplacebo` in-process pipeline; that's
a multi-month rewrite and is deferred.

[9654]: https://github.com/mpv-player/mpv/issues/9654
[6575]: https://github.com/mpv-player/mpv/issues/6575

## Status: v0.1 prototype

What works:
- GTK4 + libadwaita main window with input bar, transport controls, history sidebar
- mpv runs as a subprocess, controlled via JSON IPC over a Unix socket
- Local files and web URLs (yt-dlp) play, with title and duration shown
- Watch history persists to SQLite at `$XDG_DATA_HOME/nab/history.db`
- Resume position is updated every 5 seconds during playback
- Media details in history and the library: resolution, container, video codec,
  dynamic range, bit depth, frame rate, and audio/subtitle tracks with language,
  codec and channel layout where available. Before playback, release-name tags
  appear as **From filename** hints. Opening a file in mpv saves its reported
  source properties for future browsing; missing properties stay unknown.
  Series show typical quality once per season, with only differing properties
  on episode rows. Full per-file details are in each episode's **More → Media
  Details** menu.
- Automatic subtitle discovery for local files and torrents (via `subliminal`,
  free providers by default). Torrents that ship their own subtitles use those
  instead. Configure languages and optional OpenSubtitles credentials in
  `$XDG_CONFIG_HOME/nab/config.toml` (see [Subtitles](#subtitles) below).
- Magnet and `.torrent` streaming (via `libtorrent`): pieces are streamed to
  mpv over a local byte-range HTTP server as they arrive. A `.torrent` ships its
  own metadata, so it starts without the swarm metadata wait. A `.torrent` URL
  is downloaded to `$XDG_CACHE_HOME/nab/metainfo` first and served from there on
  replay. The torrent cache directory is configurable in Preferences.
  Stopping doesn't waste the head start: the episode and the ones queued behind
  it finish downloading while Nab stays open, in a strip you can cancel, and the
  torrent is dropped once they're in so it doesn't keep seeding.
- Background downloads during playback: paste another magnet or `.torrent`
  source and click the header's download button, or use **Download in Background**
  beside a library episode or on a movie's poster (the buttons appear when the
  card is pointed at or focused). This keeps the current video playing;
  switching torrents also keeps the previous download running. Episodes
  show **Not downloaded**, **Downloading** with progress, **Partially downloaded**,
  or **Ready**, separately from watched state; a movie's card shows a download
  mark with the percentage, and the mark alone once it is ready. Readiness uses verified torrent
  pieces, including saved progress after restarting Nab. Downloads run while
  Nab is open; the bottom strip shows combined background progress and lets you
  stop all background downloads without stopping playback. Whenever the stream
  you're watching has to wait for data, background downloads are slowed to a
  trickle so it gets the line, and the strip says so; when it is fetching
  another release of what's playing, it names that release. Cached files stay
  available, and completed background torrents stop seeding automatically.
- Series navigation: a prev/next + episode picker appears for on-disk series
  (`S01E01`, `01`, …) and multi-file torrents.
- Episodes follow on: the rest of a detected series sits on mpv's own playlist,
  so the next episode starts when one plays out (a switch in Preferences →
  Playback turns that off), and mpv's previous/next keys and buttons step
  through the series without a trip back to Nab's window. Each
  episode is only resolved when mpv gets to it, picks up where history left it,
  and is recorded as it plays. A stream that gives out before the end stays
  parked where it stopped rather than skipping ahead.
- Download ahead: while an episode plays, the next one is fetched in the
  background, whether it's in the same torrent or in another one in the library.
  Preferences → Torrents sets how many episodes (0 turns it off). It stops at a
  missing episode and at the end of the season when episodes are separate torrents.
- Library: every torrent you nab is shelved by title, so a show's seasons from
  separate torrents (even duplicate releases) merge into one entry. The home
  screen leads with "Continue Watching", then a poster grid — each card names
  the title over one line of where it stands (time left, what's up next, or year
  and quality such as `4K HDR`; hover it for the full media description).
  Clicking a card opens the title's page; the play button that appears on its
  poster plays or resumes without going there. A page leads with the title's
  runtime, genres, TMDB score, synopsis, and director or creator and cast when
  [TMDB is connected](#cover-art-and-title-details); a movie's page adds its
  media details and download state, and a show's page lists
  episodes by season with watched / in-progress / up-next state, and episodes
  can be marked watched by hand. Torrents nabbed before the library existed are
  picked up from their cached resume data on start.
  Use **Delete Downloaded Files…** in a title's menu to free disk space after
  confirmation. This stops its background downloads and deletes every season,
  release and bundled file for that title, while keeping its library entry and
  watch history for downloading again. Stop playback of that title first.
  **Remove from Library** hides the entry and stops its background downloads.
  When the title has downloaded files, it asks whether to keep them on disk or
  delete them too.
- Ambient lighting: RGB devices follow the picture through
  [OpenRGB](https://openrgb.org) while a video plays, and go back to what they
  were showing afterwards. Off by default; see [Ambient lighting](#ambient-lighting).
- Torrent search: type a title into the input bar instead of pasting a link
  and Nab lists the releases public indexers have for it, most seeded first.
  Click one (or press Enter on it) to start watching, or use its download
  button to fetch it in the background. A season listed only as separate episodes
  can be played or downloaded in one go. See [Search](#search).

`libtorrent` and `subliminal` are optional — Nab degrades gracefully when they
aren't installed (torrent sources and subtitle discovery are simply disabled). See
the `torrent` / `subtitles` extras in `pyproject.toml`.

Slated for next iterations:
- Thumbnails, fullscreen control auto-hide, keyboard shortcuts
- Proper packaged install (system-wide .desktop + AppStream metainfo + icon)
- Flatpak manifest + AUR PKGBUILD + Gentoo ebuild

## Run

Two things must come from the system: the **mpv** binary and the **GTK4 /
libadwaita** native libraries (which pull in cairo and gobject-introspection —
PyGObject and pycairo build and link against them). On Gentoo:

```sh
emerge media-video/mpv dev-libs/libadwaita
```

Everything else is Python and managed by [uv](https://docs.astral.sh/uv/).
`uv sync` builds PyGObject and pycairo from source against those system libraries:

```sh
uv sync                  # core dependencies
uv sync --all-extras     # also torrents (libtorrent) and subtitles (subliminal)
```

Then launch from the repo root:

```sh
uv run nab                                          # opens the controller window
uv run nab /path/to/file.mp4                        # autoplay a local file
uv run nab "https://www.youtube.com/watch?v=..."    # autoplay a URL
uv run nab /path/to/release.torrent                 # stream a .torrent file
uv run nab "https://host/release.torrent"           # or one behind a URL
uv run nab "magnet:?xt=urn:btih:..."                # stream a magnet
```

## Open from a file manager

For the dev checkout there's a per-user `.desktop` entry. After `uv sync`, run once:

```sh
uv run scripts/install-user-desktop.py
```

This drops `io.github.bluemancz.nab.desktop` into `~/.local/share/applications/`
with an `Exec` line that runs the project's uv venv (`.venv/bin/python -m nab`),
claims the common video/audio MIME types plus `application/x-bittorrent` and
`x-scheme-handler/magnet`, and
refreshes the desktop database. Nab then shows up in the file manager's "Open With" list and
in app launchers. Re-run after moving the repo. Remove with `rm
~/.local/share/applications/io.github.bluemancz.nab.desktop`.

## Layout

```
nab/
├── __init__.py           version, APP_ID, media extension sets
├── __main__.py           CLI entry point (python3 -m nab)
├── application.py        Adw.Application subclass
├── window.py             Main window (controller)
├── preferences.py        Adw.PreferencesWindow (playback, torrents, artwork, lighting)
├── paths.py              XDG base-directory helpers
├── config.py             config.toml read/write helpers
├── gtkutil.py            small shared GTK helpers (file-dialog error logging)
├── player.py             Player: spawns mpv with HDR flags + JSON IPC via python-mpv-jsonipc
├── ambient/
│   ├── sampler.lua       mpv script: publishes a coarse sample of the picture
│   ├── color.py          Linear-light averaging and grading of a sample
│   ├── openrgb.py        Minimal OpenRGB SDK client
│   ├── light.py          Eases the devices toward each sample, restores them after
│   ├── config.py         User preferences (TOML)
│   └── preferences.py    Lighting page of the preferences window
├── playlist/
│   ├── hook.lua          mpv script: asks Nab what each playlist entry opens
│   └── playlist.py       Queues the series on mpv's playlist, answers the script
├── resolver/
│   ├── metainfo.py       Downloads + caches a .torrent behind a URL
│   ├── source.py         Detection: local / magnet / .torrent / web / direct
│   └── ytdlp.py          yt-dlp wrapper
├── search/
│   ├── model.py          SearchResult, and the magnet built from one
│   ├── providers.py      The indexers: one small class per JSON API
│   ├── query.py          Tells a query from a source; asks, merges and ranks
│   ├── scope.py          Tells a whole season from an episode by its title
│   ├── season.py         Puts a season together from single-episode releases
│   ├── config.py         Which indexers are on (TOML)
│   ├── view.py           The results page
│   └── preferences.py    Search page of the preferences window
├── series/
│   ├── detect.py         Pure filename-based series detection
│   └── nav.py            Series prev/next + episode-picker widget
├── subtitles/
│   ├── bundled.py        Sidecars shipped inside a torrent
│   ├── config.py         User preferences (TOML)
│   ├── discover.py       Subliminal-based discovery + sub-add via IPC
│   ├── panel.py          Re-fetch-subtitles button widget
│   └── sync.py           Retimes scraped subtitles to the release
├── history/
│   ├── database.py       SQLite schema + upsert / update / list
│   ├── model.py          HistoryEntry dataclass
│   └── sidebar.py        History-list sidebar widget
└── torrent/
    ├── engine.py         libtorrent session + sequential streaming
    ├── http_server.py    localhost byte-range server feeding mpv
    ├── stats_view.py     live transfer-stats dashboard widget
    └── config.py         cache-dir preference (TOML)
```

## Search

Anything typed into the input bar that isn't a URL, a magnet or a file is
treated as a title to look up. Text shaped like a path (`/…`, `~/…`, `./…`)
never is, so a mistyped path still says "no such file" rather than being sent
anywhere. Search needs `libtorrent`, since its results are magnets.

The results page lists each release with the quality its name claims, its
size, where it was listed, its age and its seeder count. Releases with the
most seeders come first — they start soonest — and ones with none are dimmed. Each
release of a show is labelled with what its title says it covers: a solid tag for
whole seasons (`Season 2`), plain text for episodes (`Episode 5`).
Activating a row nabs it like a pasted magnet; the button at its end downloads
it in the background instead. The page has its own input bar for refining the
search, and the library is one step back.

When the results hold single episodes of a season, **Whole seasons** above them
offers the season as one row per quality. Nab picks one release for each
episode, staying with one release group and one kind of picture (Dolby Vision
or not) where it can and filling gaps from others; hover the row to see which.
Playing it starts the first episode and shelves the rest in the library as the
swarm describes them, so they follow on although each is its own torrent. Its
download button fetches them all. Only listings go into this: a season runs to
the last episode anyone listed, episodes missing before that are named, and
playback stops at such a gap rather than skip over it.

Indexers are asked side by side and their answers merged by info-hash, so a
release listed in two places shows once, and results appear as soon as the
first indexer answers:

- **Knaben** — an aggregator over The Pirate Bay, 1337x, YTS, Nyaa and other
  public trackers.
- **The Pirate Bay** — asked directly through its API, for live seeder counts.

Only video categories are requested. Sites that sit behind a browser check,
1337x itself among them, can't be queried directly without defeating that
check, which Nab doesn't attempt; their listings arrive through the aggregator
to the extent it carries them. Adding an indexer that has a JSON API is one
`Provider` subclass in `nab/search/providers.py`.

A search sends the words you typed, and nothing else, to each enabled indexer.
Switch indexers off in **Preferences → Search**, or in `config.toml`; with all
of them off the input bar goes back to accepting sources only.

```toml
[search]
disabled = ["piratebay"]  # provider ids: "knaben", "piratebay"
```

## Subtitles

When you play a local file, Nab kicks off a background search via
[subliminal](https://github.com/Diaoul/subliminal) and feeds any matches to
mpv over IPC. The `.srt` is saved next to the video file so mpv auto-loads it
on subsequent plays (no DB lookup, no Nab involvement).

Magnets work the same way, with two differences:

- **The torrent's own subtitles win.** If the release ships sidecars for the
  file you're playing, Nab gives those files download priority, waits up to 20
  seconds for them, and attaches them — they're almost always better synced
  than anything scraped. Only if the torrent has none does it fall back to the
  providers. Image-based tracks (VobSub, PGS) are skipped: they run to tens of
  megabytes and would compete with the stream.
- **Matching is on the release name, not the file.** The video in the torrent
  cache is a partially-downloaded sparse image, so its hash means nothing;
  the release name is what the free providers key on anyway. Scraped subtitles
  are saved under `$XDG_CACHE_HOME/nab/subtitles/<info-hash>/` (mpv can't
  auto-load a sidecar next to a file it's streaming over HTTP) and reused on
  replay.

Either way, the toolbar's subtitle button re-runs the provider search and
selects the first result — use it when the automatic pick is wrong.

### Sync

Providers match on release *name*, which does not pin down the release's
*cut*: a subtitle for the same episode may have been timed against a longer
recap, an extra distributor card, or a PAL transfer, and then plays seconds or
minutes out of step. So anything scraped gets retimed against the release
before it reaches mpv.

The reference is the release's own timing — a sidecar it shipped with, or
failing that its muxed subtitle tracks. Only *when* is needed, never *what*,
so an image-based track works as well as a text one: `ffprobe` reports packet
timestamps without anything having to read the pictures, over the first 20
minutes only, which keeps the read cheap and stays inside what a streaming
torrent has already downloaded. Matching the two event lists is then
one-dimensional — vote every plausible pairwise difference into a histogram,
take the peak, and check a handful of framerate ratios in case the pace is
off too.

A subtitle is only rewritten when the winning alignment explains the data far
better than leaving it alone does; noise, a mismatched episode, and a subtitle
that was already in sync all read as "no answer" and the file is left exactly
as it came. The download is kept beside it as `<name>.orig` — both as an
undo and so that re-running corrects the timing instead of compounding it.
Set `sync = false` to switch this off.

Configuration lives at `$XDG_CONFIG_HOME/nab/config.toml`. All fields are
optional:

```toml
[subtitles]
enabled = true            # set to false to disable discovery entirely
languages = ["en", "cs"]  # ISO 639-1 or 639-3; first is auto-selected
save_next_to_video = true # if false, saves to $XDG_CACHE_HOME/nab/subtitles/
sync = true               # retime scraped subtitles to the release (see Sync)

[subtitles.opensubtitles]
# Optional. Enables the opensubtitlescom provider for better movie coverage.
# Sign up at https://www.opensubtitles.com/ and put credentials here.
# username = "..."
# password = "..."
```

Free providers (Podnapisi, Gestdown, TVsubtitles) are queried by default and
require no signup. Discovery is best-effort: no match, network failure, or a
missing `subliminal` install all fail silently.

### Cover art and title details

Nab can fetch movie and show posters from TMDB, along with each title's
synopsis, runtime, genres, score, and director or creator and cast. In **Preferences → Artwork**,
enter your **API Read Access Token** from
[TMDB API settings](https://www.themoviedb.org/settings/api) and press Apply.
Nab shows connection progress, confirms success or explains a connection error,
and refreshes the library automatically after connecting. Use **Test connection**
to check an existing token. Hover over an unchanged card for its lookup status;
ambiguous titles can be selected using **Change match…**. Clearing the token stops new lookups;
already cached posters remain available offline.

Title searches run in the background. Nab only automatically picks an exact,
unambiguous title match, including the release year when known. Use a title's
**Change match…** menu to search and select a different movie or show (press
Enter to search). Your selection stays cached across restarts. Failed lookups
leave the generated title card in place and are retried after five minutes on
subsequent library refreshes. Posters are stored in `$XDG_CACHE_HOME/nab/artwork`
(default `~/.cache/nab/artwork`); deleting that cache resets selections.

Details are saved beside each poster when it is matched, and stay available
offline. A title whose poster was cached before details existed gets them the
first time its page is opened, if it still has an exact, unambiguous match; one
you matched by hand needs **Change match…** once more. Changing a match replaces
its details too.

The token is saved locally in Nab's `config.toml` under `[artwork]` as `token`.
TMDB requires attribution and offers free API access for noncommercial use;
see [TMDB's terms and FAQ](https://developer.themoviedb.org/docs/faq).
The bundled TMDB logo comes from its
[official attribution documentation](https://developer.themoviedb.org/docs/logos-and-attribution).

### Ambient lighting

Nab can light your RGB devices to match the picture, like the bias lighting on
a TV. It talks to [OpenRGB](https://openrgb.org), which has to be running with
its SDK server on (`openrgb --server`, or the **SDK Server** tab). Switch it on
in **Preferences → Lighting**, where you also pick which devices take part.

While a video plays, a script inside mpv samples the picture about four times a
second and Nab eases the lights toward it; HDR video is sampled as it would look
on an SDR screen. A strip of LEDs follows the picture from one side to the
other, everything else shows its overall colour. Lights are only taken over
once there is a picture, so music leaves them alone, and when playback ends
each device returns to the mode and colours it had before.

Sampling copies a full-size frame out of mpv's renderer, so it isn't free: the
script waits longer between samples the longer each one takes. Brightness is
relative to the scene itself — 100% lights the room as brightly as the picture,
which is dim for most films, so turn it up to taste.

```toml
[ambient]
enabled = true
brightness = 1.5        # 0.1–4.0
saturation = 1.0        # 0.0–2.0
smoothing = 1.0         # seconds to settle on a new colour
strip = "left-to-right" # or "right-to-left", "single"
excluded = ["Razer Deathadder V2"]  # OpenRGB device names to leave alone
# host = "127.0.0.1"
# port = 6742
```

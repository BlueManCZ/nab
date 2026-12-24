# User guide

- [Library](#library)
- [Torrents and downloads](#torrents-and-downloads)
- [Search](#search)
- [Black bars](#black-bars)
- [Subtitles](#subtitles)
- [Cover art and title details](#cover-art-and-title-details)
- [Ambient lighting](#ambient-lighting)

All settings are listed in [Configuration](configuration.md).

## Library

Every torrent you open is added to the library, grouped by title. Seasons from
separate torrents are merged into one entry.

Two entries in a title's menu clean up after it:

- **Delete Downloaded Files…** frees disk space for the whole title but keeps
  its library entry and watch history. Stop playback of the title first.
- **Remove from Library** hides the title and asks whether to delete its
  downloaded files too.

## Torrents and downloads

Torrents play while they download. When you stop watching, the current episode
and the ones queued behind it finish downloading as long as Nab stays open.

To download without interrupting playback, paste another source and press the
download button in the header, or use **Download in Background** in the library.
Background downloads slow down whenever the video you are watching needs the
bandwidth. Completed background torrents stop seeding automatically.

While an episode plays, Nab also fetches the next one. Change how many in
**Preferences → Torrents**.

### Privacy

BitTorrent is peer to peer, so while a torrent is active:

- Nab uploads the parts you have to other peers. Sharing a work without
  permission is illegal in many countries.
- Trackers and other peers can see your IP address and which torrent you are
  downloading. Nab does not hide it.
- Nab listens on port 6881 and asks your router to open it through UPnP or
  NAT-PMP.

## Search

Search is off until you turn on an indexer in **Preferences → Search**. Nab can
ask [Knaben](https://knaben.org), an aggregator, and The Pirate Bay.

Then type a title into the input bar to look it up. Results are sorted by
seeders. Activate one to play it, or use its download button to fetch it in the
background. Search requires `libtorrent`.

When a season is only available as single episodes, **Whole seasons** combines
them so you can play or download the season in one go. Playback stops at a
missing episode rather than skipping it.

Each indexer you turn on receives the words you typed and, like any website, can
see your IP address. With all of them off, search is disabled.

You are responsible for making sure you have the right to access what you
download.

## Black bars

Many films and shows have black bars that are part of the video, which leaves the
picture boxed in on an ultrawide screen. Nab crops them for local files and
torrents, a few seconds into playback. No picture is lost: films that switch to a
taller image for some scenes keep room for it throughout. Bars that remain are
there because the picture and the window have different shapes.

A `video-crop` you set in mpv yourself is left alone. This needs `ffmpeg`, and can
be turned off in **Preferences → Playback**.

## Subtitles

Nab looks for subtitles in the background when you play a local file or a
torrent. Subtitles included in a torrent are preferred. Otherwise Nab uses
[subliminal](https://github.com/Diaoul/subliminal) to query Podnapisi, Gestdown
and TVsubtitles, none of which need an account. OpenSubtitles can be added in the
[configuration](configuration.md).

For local files, subtitles are saved next to the video. If the automatic pick is
wrong, the subtitle button in the toolbar searches again.

Downloaded subtitles are often timed for a different cut, so Nab retimes them
against the video's own subtitle tracks when it can do so confidently. The
original is kept as `<name>.orig`. This needs `ffprobe`, and can be turned off
with `sync = false`.

## Cover art and title details

Posters, synopses, ratings and cast come from [TMDB](https://www.themoviedb.org).
To enable them, create an **API Read Access Token** in your
[TMDB API settings](https://www.themoviedb.org/settings/api) and enter it in
**Preferences → Artwork**.

Only exact, unambiguous matches are picked automatically. Use **Change match…**
in a title's menu to choose another. Posters and details stay available offline.

TMDB's API is free for noncommercial use with attribution; see its
[FAQ](https://developer.themoviedb.org/docs/faq).

## Ambient lighting

Nab can match your RGB devices to the picture through
[OpenRGB](https://openrgb.org). Start OpenRGB with its SDK server enabled
(`openrgb --server`), then turn on **Preferences → Lighting** and choose which
devices take part. They return to their previous state when playback ends.

Brightness follows the scene, so 100% is dim for most films. Raise it to taste.
Sampling the picture uses some GPU time.

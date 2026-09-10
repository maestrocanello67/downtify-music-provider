# Downtify Music Provider for Music Assistant

A [Music Assistant](https://music-assistant.io/) music provider backed by
[Downtify](https://github.com/henriquesebastiao/downtify) — a self-hosted service that resolves
metadata from YouTube Music and downloads audio with `yt-dlp`.

You search from inside Music Assistant like with any streaming provider. The difference is what
happens when you press play or add something to your library: the track (or the whole album) is
**downloaded as a real, fully tagged file** into a folder you own, and played back from disk from
then on.

---

## Why use this instead of the YouTube Music provider?

Music Assistant's built-in YouTube Music provider is a *streaming* provider: every play re-resolves
the stream and pulls the audio over the network. Nothing stays on your disk. That's fine until you
want the music to actually be *yours*.

| | YouTube Music provider | Downtify provider |
|---|---|---|
| Where the audio lives | YouTube's servers | your own disk, as `.mp3`/`.flac`/`.m4a`/`.opus` files |
| If the video is removed, region-locked, or replaced | the track stops working | your file keeps playing — you already have it |
| If YouTube changes something and `yt-dlp` breaks | playback stops until it's fixed upstream | already-downloaded music is unaffected |
| Offline / no-internet playback | not possible | works, it's a local file |
| Usable by other apps (Jellyfin, Plex, phone sync, a car USB stick) | no | yes — ordinary files in an ordinary folder |
| Tags & cover art | metadata lives only in MA's database | embedded in the file itself (title, artist, album, year, track no., cover) |
| Repeat plays | re-downloads/re-streams every time | read from disk, instantly |
| If you ever drop this provider | library entries die with it | the files stay; point a Filesystem provider at them and nothing is lost |

The short version: **the YouTube Music provider gives you access, this gives you a library.** It is
the difference between a bookmark and a copy on your shelf.

A second, subtler benefit: because tracks are downloaded from a single *album* resolution rather
than one video at a time, every track of a release keeps the album name, cover and track number of
the release you actually picked. Downloading videos one by one tends to drift — a track from a
"best of" compilation gets tagged with whatever album YouTube Music considers canonical for that
video, and your library ends up with fragmented albums.

### What it doesn't do

- It is **not** a way to browse or replay your YouTube Music account (no likes, no personal
  playlists, no history). It's a catalog search + downloader.
- The first play of a track is as slow as a download. Later plays are instant.
- Only download music you're actually entitled to have. Check what applies where you live.

---

## How it works

```mermaid
flowchart LR
    subgraph MA["Music Assistant container"]
        SEARCH["Search box"]
        PLAY["Add to library<br/>or press play"]
    end

    subgraph DOWNTIFY["Downtify container"]
        META["YouTube Music<br/>metadata"]
        DL["yt-dlp + ffmpeg"]
    end

    FOLDER[("Shared folder<br/>host: /srv/music")]

    SEARCH -- "search" --> META
    META -- "results" --> SEARCH
    PLAY -- "download" --> DL
    DL -- "writes tagged files" --> FOLDER
    FOLDER -. "played directly from disk<br/>(mounted read-only)" .-> PLAY
```

Both containers must see the same folder: Downtify writes to it, Music Assistant reads from it.
That shared folder is the whole trick, and it's the one thing people get wrong on first setup.

The provider keeps its own small index (in Music Assistant's cache, marked persistent) of what has
been downloaded, so your Downtify library survives restarts and shows up under
**Library → Tracks / Albums**.

---

## Requirements

- **Music Assistant Server 2.10.x** (developed against 2.10.1)
- **Downtify 2.10.0 or newer** — earlier versions lack the search, artist and album-download API
  endpoints this provider relies on
- A folder both containers can reach (a bind mount, an NFS/SMB share, whatever — as long as the
  path resolves in both)

---

## Part 1 — Set up Downtify

If you already run Downtify, skip to Part 2; just make sure it's ≥ 2.10.0 and note its URL and its
downloads folder.

### 1.1 Run it

```yaml
services:
  downtify:
    container_name: downtify
    image: ghcr.io/henriquesebastiao/downtify:latest
    restart: unless-stopped
    ports:
      - '8000:8000'
    volumes:
      # left side = a real folder on your host; this is where your music will live
      - /srv/music:/downloads
      - downtify_data:/data
    dns:
      - 1.1.1.1

volumes:
  downtify_data:
```

```bash
docker compose up -d downtify
```

Open <http://localhost:8000> and download one track by hand to confirm it works end to end. Files
should appear in `/srv/music` on the host.

### 1.2 Pick your format

In the Downtify web UI, open the settings and choose the audio format and bitrate (default: MP3
320 kbps; FLAC, M4A, OGG and OPUS are also available). This is a Downtify setting, not a Music
Assistant one — the provider simply plays whatever Downtify wrote.

### 1.3 Optional: cookies for restricted tracks

Some tracks (age-restricted, or only served to signed-in clients) need YouTube cookies. Export them
in Netscape format, mount the file into the container, and point Downtify at it:

```yaml
    volumes:
      - /srv/downtify/youtube-cookies.txt:/data/youtube-cookies.txt:ro
    environment:
      - DOWNTIFY_COOKIES_FILE=/data/youtube-cookies.txt
```

See the [Downtify README](https://github.com/henriquesebastiao/downtify) for the other
`DOWNTIFY_*` options (`DOWNTIFY_PORT`, `DOWNTIFY_YT_PLAYER_CLIENTS`, `DOWNTIFY_YT_PO_TOKEN`, …).

### 1.4 Networking note

Music Assistant must be able to reach Downtify over HTTP. Easiest is putting both containers on the
same Docker network and using the container name (`http://downtify:8000`). If Music Assistant runs
with `network_mode: host`, use the host's IP and the published port instead.

---

## Part 2 — Install the provider into Music Assistant

Music Assistant loads providers from its own package directory, so the provider is installed by
mounting this repository into that directory. No rebuild of the image is needed.

### 2.1 Get the code

```bash
git clone <repository-url> /srv/downtify_music_provider
```

### 2.2 Find the providers directory in your container

The Python version in the path changes between Music Assistant releases, so look it up rather than
copying a path blindly:

```bash
docker exec music-assistant-server \
  sh -c 'ls -d /app/venv/lib/python*/site-packages/music_assistant/providers'
```

For Music Assistant 2.10.1 this prints:

```
/app/venv/lib/python3.14/site-packages/music_assistant/providers
```

### 2.3 Mount it

Add the bind mount to the Music Assistant service, plus a read-only mount of Downtify's downloads
folder so MA can play the files:

```yaml
  music-assistant-server:
    image: ghcr.io/music-assistant/server:latest
    container_name: music-assistant-server
    restart: unless-stopped
    volumes:
      - /srv/music-assistant/data:/data/
      # the provider itself
      - /srv/downtify_music_provider:/app/venv/lib/python3.14/site-packages/music_assistant/providers/downtify
      # the same folder Downtify writes to, read-only
      - /srv/music:/downtify-downloads:ro
    ports:
      - 8097:8097
```

The mount target **must** be named `downtify` — it has to match the `domain` in
[`manifest.json`](manifest.json).

```bash
docker compose up -d --force-recreate music-assistant-server
```

> **After every Music Assistant upgrade**, re-check the `python3.x` part of the path. If the
> version bumps, the mount silently lands in a directory that no longer exists and the provider
> just disappears from the list.

---

## Part 3 — Configure the provider in Music Assistant

Go to **Settings → Music Providers → + Add Provider → Downtify**.

| Setting | What to put there |
|---|---|
| **Downtify server URL** | `http://downtify:8000` — as reachable *from the MA container* |
| **Downloads path (as seen by Music Assistant)** *(advanced)* | `/downtify-downloads` — the path *inside the MA container* where Downtify's `/downloads` folder is mounted |
| **Trigger a library sync after each download** | on, if you also run a Filesystem provider over the same folder (see below) |
| **Provider(s) to sync after download** | your Filesystem provider instance |
| **Delay before triggering sync (seconds)** *(advanced)* | `5` is a sane default |

The two paths are the classic mistake: **Downtify's `/downloads` and Music Assistant's downloads
path must be the same underlying folder.** In the example above, host `/srv/music` is
`/downloads` in the Downtify container and `/downtify-downloads` in the MA container.

Sanity check after saving: search for a track, hit play. It should start after a download pause of a
few seconds, and a new file should appear in `/srv/music`.

The provider is `multi_instance`, so you can add several instances pointed at different Downtify
servers or different folders.

### Recommended: pair it with a Filesystem provider

Add a **Filesystem (local disk)** provider pointed at the same folder (`/downtify-downloads`).
You then get the best of both:

- the Downtify provider handles **search and acquisition**,
- the Filesystem provider handles the **long-term library** — it scans real files, so your music
  stays in Music Assistant even if you later remove this provider entirely.

Music Assistant merges the two into a single library entry per track by name/artist matching. The
"trigger a library sync after each download" options exist for exactly this pairing: after a
download finishes, the Filesystem provider is asked to rescan so the new files show up in seconds
rather than at its next scheduled sync. The small delay avoids both providers racing to insert the
same new track at the same moment, which can produce duplicate or dropped entries. A burst of
downloads only triggers one sync, timed from the last one.

---

## Using it

**Search** — searching in Music Assistant returns Downtify tracks, albums and artists alongside
your other providers' results.

**Add to library = download.** Adding a track downloads that track. Adding an album downloads the
entire album in one operation, from one shared tracklist, so the whole release is tagged
consistently.

**Play = download on demand.** Pressing play on a track that isn't downloaded yet fetches it first,
then streams it from disk. If the track is known to belong to an album (because you opened that
album earlier), the whole album is fetched instead of just that track — same reason: consistent
tagging.

**Artists** — artist pages work: full discography, top tracks, top albums, artist bio/photo, and
"similar artists".

**Removing from the library** takes the item out of the provider's index but **keeps the downloaded
file**. Delete the file yourself if you want it gone.

Downloads are deduplicated and concurrency-limited (4 at a time), and re-adding something already
on disk is a no-op.

---

## Troubleshooting

**The provider doesn't appear in the "Add Provider" list.**
The mount path is wrong or the directory name isn't `downtify`. Verify with:
```bash
docker exec music-assistant-server ls /app/venv/lib/python*/site-packages/music_assistant/providers/downtify
```
It should list `__init__.py`, `client.py`, `manifest.json`, `icon.svg`.

**Search returns nothing / provider won't set up.**
Music Assistant can't reach Downtify. Test from inside the container:
```bash
docker exec music-assistant-server curl -s "http://downtify:8000/api/songs/search?query=test" | head -c 200
```
If that fails, it's networking or the URL, not the provider. A 404 on that endpoint means your
Downtify is older than 2.10.0.

**"Downloaded file missing on disk".**
The two folders aren't the same folder, or the mount isn't there. Compare:
```bash
docker exec downtify ls -la /downloads | head
docker exec music-assistant-server ls -la /downtify-downloads | head
```
Both listings must show the same files.

**Downloads fail for specific tracks.**
Usually a YouTube-side restriction. Try the same track in the Downtify web UI to confirm it's not
the provider, then look at cookies (§1.3) or a PO token.

**More detail in the logs.**
Set `LOG_LEVEL=debug` on the Music Assistant container; this provider logs each API call, each
download and each sync trigger.

---

## Development

The whole provider is two files:

- [`client.py`](client.py) — a thin async wrapper over the Downtify REST API (search, resolve,
  download)
- [`__init__.py`](__init__.py) — the `MusicProvider` implementation: search, library, artist
  browsing, the download-on-demand logic and the persistent index

Because it's a bind mount, editing the files on the host and restarting the Music Assistant
container is enough to test a change:

```bash
docker compose restart music-assistant-server
```

---

## Credits

- [Downtify](https://github.com/henriquesebastiao/downtify) by
  [@henriquesebastiao](https://github.com/henriquesebastiao) — does all the heavy lifting
- [Music Assistant](https://github.com/music-assistant/server) — the platform this plugs into

This project is not affiliated with, endorsed by, or connected to YouTube, Google, or Spotify.
You are responsible for how you use it.

# Downtify Music Provider for Music Assistant

A [Music Assistant](https://music-assistant.io/) provider backed by
[Downtify](https://github.com/henriquesebastiao/downtify). You search from inside Music Assistant
like with any streaming provider — but when you press play or add something to your library, the
track (or whole album) is **downloaded as a real, tagged file** into a folder you own, and played
from disk from then on.

## Why not just use the YouTube Music provider?

That one is a *streaming* provider: every play re-resolves the stream, and nothing stays on your
disk. This one builds a library.

| | YouTube Music | Downtify |
|---|---|---|
| Audio lives | on YouTube's servers | on your disk, as MP3/FLAC/M4A/OPUS |
| Video pulled or region-locked | track stops working | your file keeps playing |
| `yt-dlp` breaks upstream | playback stops | downloaded music unaffected |
| Offline | no | yes |
| Other apps (Jellyfin, phone sync, car USB) | no | yes, ordinary files |
| Tags & cover art | only in MA's database | embedded in the file |
| If you drop the provider | library entries die with it | files stay — point a Filesystem provider at them |

Because tracks are downloaded from a single *album* resolution rather than one video at a time,
every track keeps the album name, cover and track number of the release you actually picked.
One-at-a-time downloads tend to drift, tagging compilation tracks with whatever album YouTube Music
considers canonical.

**It is not** a way to browse your YouTube Music account (no likes, playlists or history) — it's
catalog search plus a downloader. First play of a track is as slow as a download; later plays are
instant. Only download music you're entitled to have.

## How it works

```mermaid
flowchart LR
    subgraph MA[Music Assistant]
        SEARCH[Search box]
        PLAY[Add to library<br>or press play]
    end
    subgraph DT[Downtify]
        META[YouTube Music metadata]
        DL[yt-dlp and ffmpeg]
    end
    FOLDER[(Shared folder)]
    SEARCH -->|search| META
    META -->|results| SEARCH
    PLAY -->|download| DL
    DL -->|writes tagged files| FOLDER
    FOLDER -.->|played from disk, read-only| PLAY
```

Both containers must see the same folder: Downtify writes to it, Music Assistant reads from it.
That's the one thing people get wrong on first setup.

The provider keeps a small persistent index of what it has downloaded, so your library survives
restarts and appears under **Library → Tracks / Albums**.

## Requirements

- Music Assistant Server **2.10.x** (developed against 2.10.1)
- Downtify **2.10.0 or newer** — earlier versions lack the search, artist and album-download endpoints
- A folder both containers can reach

## 1. Run Downtify

```yaml
services:
  downtify:
    container_name: downtify
    image: ghcr.io/henriquesebastiao/downtify:latest
    restart: unless-stopped
    ports:
      - '8000:8000'
    volumes:
      - /srv/music:/downloads      # host folder where your music will live
      - downtify_data:/data
    dns:
      - 1.1.1.1

volumes:
  downtify_data:
```

Open <http://localhost:8000>, download one track by hand to confirm it works, and pick your audio
format/bitrate in its settings (default MP3 320). Music Assistant must be able to reach this URL —
same Docker network, or the host IP if MA runs with `network_mode: host`.

For age-restricted tracks, mount a Netscape-format cookies file and set
`DOWNTIFY_COOKIES_FILE=/data/youtube-cookies.txt`.

## 2. Install the provider

Music Assistant loads providers from its own package directory, so mount this repo into it. The
Python version in the path changes between releases — look it up rather than copying blindly:

```bash
docker exec music-assistant-server \
  sh -c 'ls -d /app/venv/lib/python*/site-packages/music_assistant/providers'
```

Then in the Music Assistant service:

```yaml
    volumes:
      - /srv/downtify_music_provider:/app/venv/lib/python3.14/site-packages/music_assistant/providers/downtify
      - /srv/music:/downtify-downloads:ro    # same folder Downtify writes to
```

The mount target **must** be named `downtify`, matching `domain` in `manifest.json`. Recreate the
container afterwards. **Re-check the `python3.x` path after every MA upgrade** — if it bumps, the
mount lands in a directory that no longer exists and the provider silently disappears.

## 3. Configure it

**Settings → Music Providers → + Add Provider → Downtify**

| Setting | Value |
|---|---|
| Downtify server URL | `http://downtify:8000`, as reachable *from the MA container* |
| Downloads path *(advanced)* | `/downtify-downloads` — path *inside the MA container* |
| Sync after download | on, if you pair it with a Filesystem provider |
| Provider(s) to sync | your Filesystem provider instance |
| Sync delay *(advanced)* | `5` seconds |

Downtify's `/downloads` and MA's downloads path must be **the same underlying folder** — above,
host `/srv/music` is `/downloads` in one container and `/downtify-downloads` in the other.

**Recommended:** also add a **Filesystem (local disk)** provider pointed at the same folder.
Downtify then handles search and acquisition while Filesystem owns the long-term library, so your
music survives even if you remove this provider. MA merges the two into one entry per track. The
sync options exist for this pairing: after a download, the Filesystem provider rescans so files
appear in seconds. The delay stops both providers racing to insert the same track, which can cause
duplicates. A burst of downloads triggers only one sync.

## Using it

- **Add to library = download.** Adding an album fetches the whole release in one operation.
- **Play = download on demand.** If the track belongs to an album you've opened, the whole album is
  fetched, for consistent tagging.
- **Artists** work fully: discography, top tracks, top albums, bio/photo, similar artists.
- **Removing from the library** drops it from the index but **keeps the file**.

Downloads are deduplicated and limited to 4 at a time.

## Troubleshooting

**Not in the "Add Provider" list** — wrong mount path or directory name:
```bash
docker exec music-assistant-server ls /app/venv/lib/python*/site-packages/music_assistant/providers/downtify
```

**Search returns nothing** — MA can't reach Downtify:
```bash
docker exec music-assistant-server curl -s "http://downtify:8000/api/songs/search?query=test" | head -c 200
```
A 404 there means your Downtify is older than 2.10.0.

**"Downloaded file missing on disk"** — the two folders aren't the same folder. Compare
`docker exec downtify ls /downloads` with
`docker exec music-assistant-server ls /downtify-downloads`; both must show the same files.

**Downloads fail for specific tracks** — usually a YouTube restriction. Try the same track in the
Downtify web UI, then look at cookies.

Set `LOG_LEVEL=debug` on the MA container for per-call, per-download logging.

## Development

Two files: `client.py` (async wrapper over the Downtify REST API) and `__init__.py` (the
`MusicProvider`: search, library, artist browsing, download-on-demand, persistent index). It's a
bind mount, so edit and `docker compose restart music-assistant-server` to test.

## License

**GNU General Public License v3.0 or later** — see [LICENSE](LICENSE). GPL-3.0 rather than the
GPL-2.0 Linux uses, deliberately: this provider imports Music Assistant, which is Apache-2.0, and
Apache-2.0 is incompatible with GPL-2.0. It also matches Downtify's own license.

## Credits

- [Downtify](https://github.com/henriquesebastiao/downtify) by
  [@henriquesebastiao](https://github.com/henriquesebastiao) — does the heavy lifting
- [Music Assistant](https://github.com/music-assistant/server) — the platform this plugs into

Not affiliated with YouTube, Google or Spotify. You are responsible for how you use it.

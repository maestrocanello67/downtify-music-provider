# Downtify Music Provider for Music Assistant
# Copyright (C) 2026 Downtify Music Provider contributors
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version. See the LICENSE file for the full text.
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Thin async HTTP client for the Downtify REST API.

Downtify (https://github.com/henriquesebastiao/downtify) resolves track/album
metadata from YouTube Music and downloads audio via yt-dlp. This client only
wraps the handful of endpoints the music provider needs: free-text search,
resolving a YouTube Music id back into full metadata, and triggering an
actual download.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

LOGGER = logging.getLogger(__name__)

YOUTUBE_WATCH_URL = "https://music.youtube.com/watch?v={}"
YOUTUBE_BROWSE_URL = "https://music.youtube.com/browse/{}"
YOUTUBE_CHANNEL_URL = "https://music.youtube.com/channel/{}"

# Resolving/searching hits Downtify's in-process YT Music client and should
# be quick. Downloading involves yt-dlp + ffmpeg and can legitimately take
# minutes for a long track on a slow connection.
_API_TIMEOUT = aiohttp.ClientTimeout(total=30)
_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=1800)


class DowntifyError(Exception):
    """Raised when the Downtify API returns an error or is unreachable."""


class DowntifyClient:
    """Thin wrapper around the Downtify REST API used by the music provider."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str) -> None:
        """Initialize the client with a shared aiohttp session and base URL."""
        self._session = session
        self._base_url = base_url.rstrip("/")

    async def search_songs(self, query: str) -> list[dict[str, Any]]:
        """Free-text search for songs (YouTube Music backed)."""
        data = await self._get("/api/songs/search", {"query": query})
        return data if isinstance(data, list) else []

    async def search_albums(self, query: str) -> list[dict[str, Any]]:
        """Free-text search for albums (YouTube Music backed)."""
        data = await self._get("/api/albums/search", {"query": query})
        return data if isinstance(data, list) else []

    async def search_artists(self, query: str) -> list[dict[str, Any]]:
        """Free-text search for artists (YouTube Music backed)."""
        data = await self._get("/api/artists/search", {"query": query})
        return data if isinstance(data, list) else []

    async def get_artist_top_songs(self, channel_id: str) -> list[dict[str, Any]]:
        """Fetch an artist's 'Top songs' shelf preview (no further pagination offered)."""
        data = await self._get("/api/artists/top_songs", {"channel_id": channel_id})
        return data if isinstance(data, list) else []

    async def get_artist_top_albums(self, channel_id: str) -> list[dict[str, Any]]:
        """Fetch an artist's most popular albums (YouTube Music's own
        "Popularity" sort on their discography page, top 5).

        For the full discography (every album/single), use
        `resolve_artist_albums` instead.
        """
        data = await self._get("/api/artists/top_albums", {"channel_id": channel_id})
        return data if isinstance(data, list) else []

    async def get_artist_info(self, channel_id: str) -> dict[str, Any]:
        """Fetch an artist's own profile info: name, thumbnail, bio.

        Distinct from their releases/top tracks/top albums - this is
        just the "About" info for the artist page itself.
        """
        data = await self._get("/api/artists/info", {"channel_id": channel_id})
        return data if isinstance(data, dict) else {}

    async def get_similar_artists(self, channel_id: str) -> list[dict[str, Any]]:
        """Fetch an artist's "Fans might also like" shelf.

        A short, fixed list (~10) - no further pagination offered.
        """
        data = await self._get("/api/artists/similar", {"channel_id": channel_id})
        return data if isinstance(data, list) else []

    async def resolve_track(self, video_id: str) -> dict[str, Any]:
        """Resolve a YouTube Music video id into full track metadata."""
        # Downtify intermittently answers with the song id but an empty name
        # (and no artists) for a track it resolves fine moments later. Accepting
        # that would index and register the download as "Unknown Track", which
        # Music Assistant then merges with every other such track - so retry
        # once, then fail rather than return blank metadata.
        for _attempt in range(2):
            data = await self._get("/api/url", {"url": YOUTUBE_WATCH_URL.format(video_id)})
            if isinstance(data, dict) and data.get("song_id") and data.get("name"):
                return data
            LOGGER.debug("Incomplete metadata for track %s: %s", video_id, data)
        raise DowntifyError(f"Could not resolve track {video_id}")

    async def resolve_album_tracks(self, browse_id: str) -> list[dict[str, Any]]:
        """Resolve a YouTube Music album browse id into its ordered track list."""
        data = await self._get("/api/url", {"url": YOUTUBE_BROWSE_URL.format(browse_id)})
        if not isinstance(data, list):
            raise DowntifyError(f"Could not resolve album {browse_id}")
        return data

    async def resolve_artist_albums(self, channel_id: str) -> list[dict[str, Any]]:
        """Resolve every album/single of an artist as lightweight summaries (no tracklists)."""
        data = await self._get("/api/url", {"url": YOUTUBE_CHANNEL_URL.format(channel_id)})
        if not isinstance(data, list):
            raise DowntifyError(f"Could not resolve artist {channel_id}")
        return data

    async def download(self, url: str) -> str:
        """Download a track by (YouTube Music) URL, return its download-dir-relative filename."""
        LOGGER.debug("POST /api/download/url url=%s", url)
        try:
            async with self._session.post(
                f"{self._base_url}/api/download/url",
                params={"url": url},
                timeout=_DOWNLOAD_TIMEOUT,
            ) as resp:
                resp.raise_for_status()
                filename = await resp.json()
        except aiohttp.ClientError as exc:
            LOGGER.debug("POST /api/download/url failed for %s: %s", url, exc)
            raise DowntifyError(f"Download failed for {url}: {exc}") from exc
        if not isinstance(filename, str) or not filename:
            raise DowntifyError(f"Download did not return a filename for {url}")
        LOGGER.debug("POST /api/download/url url=%s -> %s", url, filename)
        return filename

    async def download_album(self, browse_id: str) -> dict[str, str]:
        """Download every track of an album/browse id in one shot.

        Unlike calling `download()` once per track, this downloads all
        tracks from a single, shared tracklist resolution server-side, so
        every track keeps the exact metadata (album name/artist, cover,
        track number) of the release the user actually picked. Downloading
        one video at a time would instead re-resolve each track's catalog
        metadata independently, which can drift to a different release for
        compilations/"best of" albums that share tracks with other,
        differently-tagged canonical albums.

        Returns a mapping of song_id -> relative filename for every track
        that downloaded successfully (failed tracks are simply absent).
        """
        LOGGER.debug("POST /api/download/album browse_id=%s", browse_id)
        try:
            async with self._session.post(
                f"{self._base_url}/api/download/album",
                params={"url": YOUTUBE_BROWSE_URL.format(browse_id)},
                timeout=_DOWNLOAD_TIMEOUT,
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()
        except aiohttp.ClientError as exc:
            LOGGER.debug("POST /api/download/album failed for %s: %s", browse_id, exc)
            raise DowntifyError(f"Album download failed for {browse_id}: {exc}") from exc
        if not isinstance(data, dict):
            raise DowntifyError(f"Album download did not return a mapping for {browse_id}")
        LOGGER.debug(
            "POST /api/download/album browse_id=%s -> %d file(s)", browse_id, len(data)
        )
        return data

    async def _get(
        self,
        path: str,
        params: dict[str, str],
        timeout: aiohttp.ClientTimeout = _API_TIMEOUT,
    ) -> Any:
        LOGGER.debug("GET %s params=%s", path, params)
        try:
            async with self._session.get(
                f"{self._base_url}{path}", params=params, timeout=timeout
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()
        except aiohttp.ClientError as exc:
            LOGGER.debug("GET %s failed: %s", path, exc)
            raise DowntifyError(f"Downtify request to {path} failed: {exc}") from exc
        size = len(data) if isinstance(data, (list, dict)) else "n/a"
        LOGGER.debug("GET %s -> %s (size=%s)", path, type(data).__name__, size)
        return data

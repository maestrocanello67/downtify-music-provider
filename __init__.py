# Downtify Music Provider for Music Assistant
# Copyright (C) 2026 Downtify Music Provider contributors
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version. See the LICENSE file for the full text.
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Downtify Music Provider for Music Assistant.

Downtify (https://github.com/henriquesebastiao/downtify) is a self-hosted
service that resolves track/album metadata from YouTube Music and downloads
audio via yt-dlp. This provider lets you search Downtify's catalog (songs and
albums), and adds a "download" step when a track/album is added to the Music
Assistant library: the file is fetched from Downtify and served locally from
then on.

This requires Downtify's own '/downloads' volume to also be mounted (usually
read-only) somewhere inside the Music Assistant container - see the
'library_path' config entry.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    ProviderType,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError, UnsupportedFeaturedException
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemMetadata,
    MediaItemType,
    ProviderMapping,
    SearchResults,
    Track,
)
from music_assistant_models.streamdetails import StreamDetails
from music_assistant_models.unique_list import UniqueList

from music_assistant.helpers.compare import compare_strings, compare_track
from music_assistant.helpers.tags import async_parse_tags
from music_assistant.helpers.util import parse_title_and_version
from music_assistant.models.music_provider import MusicProvider

from .client import DowntifyClient, DowntifyError, YOUTUBE_WATCH_URL

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


CONF_BASE_URL = "base_url"
CONF_LIBRARY_PATH = "library_path"
CONF_SYNC_AFTER_DOWNLOAD = "sync_after_download"
CONF_SYNC_PROVIDERS = "sync_providers"
CONF_SYNC_DELAY_SECONDS = "sync_delay_seconds"
DEFAULT_SYNC_DELAY_SECONDS = 5

# cache categories used to persist our own "library index" (song/album id ->
# metadata + downloaded-file info) across restarts, since Downtify's catalog
# (all of YouTube Music) is vastly larger than what the user has downloaded.
_CACHE_CATEGORY_TRACKS = 1
_CACHE_CATEGORY_ALBUMS = 2
# song_id -> album_id, learned whenever an album's tracklist is resolved (e.g.
# to build a play queue). Lets playback of an as-yet-undownloaded track detect
# it belongs to an album and fetch the whole release in one go, instead of
# falling back to a track-by-track download that can drift to the wrong
# release for compilations/"best of" albums. This is just a playback-time
# hint, not core library data, so it isn't marked persistent.
_CACHE_CATEGORY_TRACK_ALBUM_MAP = 3
_INDEX_KEY = "library"
# the index entries are marked persistent=True so they survive cache clears;
# the expiration is just a long backstop, not a real TTL.
_INDEX_EXPIRATION = 10 * 365 * 24 * 3600
_TRACK_ALBUM_MAP_EXPIRATION = 24 * 3600
# library item id -> epoch of the last match attempt that found nothing, one
# cache entry per media type, so the daily library matching task doesn't
# re-search YouTube Music for every unmatched item each run. Retried once
# _LIBRARY_MATCH_RETRY_SECONDS passes.
_CACHE_CATEGORY_MATCH_ATTEMPTS = 4
_LIBRARY_MATCH_RETRY_SECONDS = 30 * 24 * 3600
# pause between items: an artist or album can cost a dozen YouTube Music searches
_LIBRARY_MATCH_DELAY_SECONDS = 1
# matched one by one through Music Assistant's own (search based) matching.
# Tracks aren't: see _match_library_album_tracks.
_LIBRARY_MATCH_MEDIA_TYPES = (MediaType.ARTIST, MediaType.ALBUM)
# cache key (in _CACHE_CATEGORY_MATCH_ATTEMPTS) for library albums whose tracks
# were checked against their Downtify tracklist and left some unmatched
_ALBUM_TRACKS_MATCH_KEY = "album_tracks"

# album id -> {"ts", "songs"}: every resolved tracklist, downloaded or not, so
# reopening an album never waits on YouTube Music. Served even when stale (a
# refresh then runs in the background); the expiration only bounds the cache.
_CACHE_CATEGORY_ALBUM_TRACKLISTS = 5
_ALBUM_TRACKLIST_REFRESH_SECONDS = 7 * 24 * 3600
_ALBUM_TRACKLIST_EXPIRATION = 180 * 24 * 3600
# how long opening a *library* album (one another provider already has
# complete, see _library_album_complete_locally) waits for a live tracklist resolve. Past
# this, we answer with no tracks - the album opens with its library tracks -
# and the resolve keeps running in the background to fill the cache above.
_LIBRARY_ALBUM_TRACKS_BUDGET_SECONDS = 2.0

# album search results whose tracklist is checked for a single-track download
_ALBUM_LOOKUP_CANDIDATES = 3
# what a single-track download takes over from its album's tracklist entry:
# Downtify's own track lookup leaves the album fields blank
_ALBUM_SONG_FIELDS = (
    "album_name",
    "album_artist",
    "track_number",
    "album_track_total",
    "year",
    "release_date",
    "release_type",
)

SUPPORTED_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS_EDIT,
    ProviderFeature.LIBRARY_ALBUMS_EDIT,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TRACKS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.ARTIST_TOPALBUMS,
    ProviderFeature.SIMILAR_ARTISTS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return DowntifyProvider(mass, manifest, config, SUPPORTED_FEATURES)


def _sync_target_options(mass: MusicAssistant) -> list[ConfigValueOption]:
    """List other music providers that support a library sync, for the sync-targets picker.

    Built dynamically from currently loaded providers so the dropdown always
    reflects reality (e.g. the 'Filesystem (local disk)' instance(s) actually
    configured), rather than a hardcoded/stale list.
    """
    options = [
        ConfigValueOption(title=provider.name, value=provider.instance_id)
        for provider in mass.get_providers(ProviderType.MUSIC)
        if provider.domain != "downtify"
        and (
            ProviderFeature.LIBRARY_TRACKS in provider.supported_features
            or ProviderFeature.LIBRARY_ALBUMS in provider.supported_features
        )
    ]
    return sorted(options, key=lambda option: str(option.title))


def _parse_release_date(value: Any) -> datetime | None:
    """Parse Downtify's year/release_date fields into a datetime, if possible."""
    text = str(value or "").strip()
    if len(text) >= 4 and text[:4].isdigit():
        try:
            return datetime(int(text[:4]), 1, 1)
        except ValueError:
            return None
    return None


def _parse_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed


def _release_type_version_hint(song_or_album: dict[str, Any]) -> str:
    """Mirror filesystem_local's own tag-based version fallback (see
    `music_assistant.helpers.tags.AudioTags.version`): a release classified
    as "live" implies every track's version is "Live", even when the word
    isn't spelled out in the title itself."""
    release_type = str(song_or_album.get("release_type") or "").lower()
    return "Live" if "live" in release_type else ""


class DowntifyProvider(MusicProvider):
    """Music provider that bridges Music Assistant to a self-hosted Downtify instance."""

    _client: DowntifyClient
    _library_path: str

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return (
            ConfigEntry(
                key=CONF_BASE_URL,
                type=ConfigEntryType.STRING,
                label="Downtify server URL",
                default_value="http://downtify:8000",
                required=True,
                description="Base URL of your Downtify instance (the service that resolves "
                "and downloads tracks from YouTube Music).",
            ),
            ConfigEntry(
                key=CONF_LIBRARY_PATH,
                type=ConfigEntryType.STRING,
                label="Downloads path (as seen by Music Assistant)",
                default_value="/downtify-downloads",
                required=True,
                description="Absolute path, inside this Music Assistant container, where "
                "Downtify's downloaded files appear. This must be the same underlying "
                "folder as Downtify's own '/downloads' mount.",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_SYNC_AFTER_DOWNLOAD,
                type=ConfigEntryType.BOOLEAN,
                label="Trigger a library sync after each download",
                default_value=False,
                required=False,
                description="After a track or album finishes downloading, trigger a library "
                "sync of the provider(s) selected below - e.g. a 'Filesystem (local disk)' "
                "provider pointed at the same folder - so the new file(s) show up there soon "
                "after, instead of waiting for its next scheduled sync.",
            ),
            ConfigEntry(
                key=CONF_SYNC_PROVIDERS,
                type=ConfigEntryType.STRING,
                multi_value=True,
                label="Provider(s) to sync after download",
                default_value=[],
                required=False,
                options=_sync_target_options(self.mass),
                depends_on=CONF_SYNC_AFTER_DOWNLOAD,
                description="Which other provider instance(s) to sync (tracks + albums) after "
                "each download completes. Typically the 'Filesystem (local disk)' provider "
                "that points at the same folder as this provider's 'Downloads path' setting.",
            ),
            ConfigEntry(
                key=CONF_SYNC_DELAY_SECONDS,
                type=ConfigEntryType.INTEGER,
                label="Delay before triggering sync (seconds)",
                default_value=DEFAULT_SYNC_DELAY_SECONDS,
                required=False,
                depends_on=CONF_SYNC_AFTER_DOWNLOAD,
                description="Wait this many seconds after a download completes before "
                "triggering the sync above. Triggering it immediately can race the other "
                "provider's own library scan against ours, since both may end up trying to "
                "match/insert the very same new tracks into the library at the same time - "
                "occasionally causing duplicate or dropped entries. A burst of several "
                "downloads only triggers one sync, timed from the last one.",
                advanced=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        base_url = str(self.config.get_value(CONF_BASE_URL)).rstrip("/")
        self._library_path = str(self.config.get_value(CONF_LIBRARY_PATH))
        self._client = DowntifyClient(self.mass.http_session, base_url)
        self._download_locks: dict[str, asyncio.Lock] = {}
        self._album_download_locks: dict[str, asyncio.Lock] = {}
        self._download_semaphore = asyncio.Semaphore(4)
        self._album_resolves: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}
        self._sync_after_download = bool(self.config.get_value(CONF_SYNC_AFTER_DOWNLOAD))
        self._sync_provider_ids = list(self.config.get_value(CONF_SYNC_PROVIDERS) or [])
        self._sync_delay_seconds = (
            _parse_int(self.config.get_value(CONF_SYNC_DELAY_SECONDS)) or DEFAULT_SYNC_DELAY_SECONDS
        )

    @property
    def _library_match_task_id(self) -> str:
        return f"{self.instance_id}_match_library"

    async def loaded_in_mass(self) -> None:
        """Register the recurring library matching task."""
        # Music Assistant only matches an item against other providers when
        # it's added to the library or refreshed by hand, so items already in
        # the library would otherwise never pick up a Downtify mapping.
        self.mass.tasks.register_scheduled_task(
            task_id=self._library_match_task_id,
            name=f"Match library with {self.name}",
            handler=self._match_library,
            schedule=TaskSchedule.daily(hour=3),
            initial_delay=300,
            allow_retry=True,
        )

    async def unload(self, is_removed: bool = False) -> None:
        """Unregister the library matching task."""
        for task in list(self._album_resolves.values()):
            task.cancel()
        await self.mass.tasks.unregister_scheduled_task_and_wait(
            self._library_match_task_id, clear_persisted_state=is_removed
        )
        await super().unload(is_removed)

    @property
    def is_streaming_provider(self) -> bool:
        """Report as a streaming provider so Music Assistant matches library items against it.

        Search and browse are backed by YouTube Music, a catalog far larger than
        what's been downloaded. MA only tries to link library artists/albums/tracks
        to streaming providers, so a local-provider flag would hide that catalog
        from matching.
        """
        return True

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Include artists, which search/get_artist serve without a library listing.

        MA derives this from the LIBRARY_* features by default, so without the
        override artists are missing and library artists are never matched
        against this provider.
        """
        return {MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK}

    async def _match_library(self) -> None:
        """Link library artists, albums and tracks without a Downtify mapping."""
        for media_type in _LIBRARY_MATCH_MEDIA_TYPES:
            await self._match_library_items(media_type)
        await self._match_library_album_tracks()

    async def _match_library_album_tracks(self) -> None:
        """Link library tracks through the Downtify tracklist of their linked album.

        Matching tracks one search at a time can't work: Downtify's search
        results carry no album id, and Music Assistant's strict track matching
        needs the album to match (or a shared ISRC etc.). A linked album's
        tracklist does carry its album id, and costs one request for the whole
        album instead of one search per track. Tracks on albums that aren't
        linked to Downtify are left alone.
        """
        albums_ctrl = self.mass.music.albums
        tracks_ctrl = self.mass.music.tracks
        attempts: dict[str, float] = dict(
            await self.cache.get(
                _ALBUM_TRACKS_MATCH_KEY,
                provider=self.instance_id,
                category=_CACHE_CATEGORY_MATCH_ATTEMPTS,
                default={},
            )
        )
        now = time.time()
        attempts = {k: v for k, v in attempts.items() if now - v < _LIBRARY_MATCH_RETRY_SECONDS}
        albums: list[tuple[Album, str]] = []
        offset = 0
        while True:
            page = await albums_ctrl.library_items(limit=500, offset=offset, summary=False)
            if not page:
                break
            offset += len(page)
            for album in page:
                if str(album.item_id) in attempts:
                    continue
                prov_album_id = next(
                    (
                        m.item_id
                        for m in album.provider_mappings
                        if m.provider_instance == self.instance_id
                    ),
                    None,
                )
                if prov_album_id:
                    albums.append((album, prov_album_id))
        self.logger.info("Library matching: %d linked album(s) to check for tracks", len(albums))
        matched = 0
        try:
            for album, prov_album_id in albums:
                try:
                    library_tracks = [
                        track
                        # in_library_only: otherwise Music Assistant also fetches every
                        # linked provider's tracklist, ours included, a second time
                        for track in await albums_ctrl.tracks(
                            album.item_id, "library", in_library_only=True
                        )
                        if not any(m.provider_domain == self.domain for m in track.provider_mappings)
                    ]
                    if not library_tracks:
                        continue  # nothing left to link, no need to ask Downtify
                    candidates = await self._album_tracks(prov_album_id)
                except Exception as exc:  # one album failing shouldn't end the run
                    self.logger.warning(
                        "Library matching failed for tracks of album %r: %s", album.name, exc
                    )
                    attempts[str(album.item_id)] = time.time()
                    continue
                unmatched = 0
                for track in library_tracks:
                    candidate = next(
                        (
                            c
                            for c in candidates
                            if compare_track(track, c, strict=True, track_albums=[album])
                        ),
                        None,
                    )
                    if candidate is None:
                        unmatched += 1
                        continue
                    candidates.remove(candidate)
                    await tracks_ctrl.add_provider_mappings(
                        track.item_id, candidate.provider_mappings
                    )
                    matched += 1
                    self.logger.debug("Library matching: linked track %r", track.name)
                if unmatched:
                    attempts[str(album.item_id)] = time.time()
                await asyncio.sleep(_LIBRARY_MATCH_DELAY_SECONDS)
        finally:
            # also on cancellation, so a stopped run doesn't redo finished albums
            await self.cache.set(
                _ALBUM_TRACKS_MATCH_KEY,
                attempts,
                expiration=_LIBRARY_MATCH_RETRY_SECONDS,
                provider=self.instance_id,
                category=_CACHE_CATEGORY_MATCH_ATTEMPTS,
            )
        self.logger.info("Library matching: linked %d track(s) via album tracklists", matched)

    async def _match_library_items(self, media_type: MediaType) -> None:
        """Link library items of one media type to their Downtify counterpart.

        Uses Music Assistant's own matching (the same one a manual refresh
        runs), only against this provider. Items that find no match are
        remembered and skipped until _LIBRARY_MATCH_RETRY_SECONDS passes.
        """
        ctrl = self.mass.music.get_controller(media_type)
        attempts: dict[str, float] = dict(
            await self.cache.get(
                media_type.value,
                provider=self.instance_id,
                category=_CACHE_CATEGORY_MATCH_ATTEMPTS,
                default={},
            )
        )
        now = time.time()
        attempts = {k: v for k, v in attempts.items() if now - v < _LIBRARY_MATCH_RETRY_SECONDS}
        candidates: list[Artist | Album | Track] = []
        offset = 0
        while True:
            page = await ctrl.library_items(limit=500, offset=offset, summary=False)
            if not page:
                break
            offset += len(page)
            candidates.extend(
                item
                for item in page
                if str(item.item_id) not in attempts
                and not any(m.provider_domain == self.domain for m in item.provider_mappings)
            )
        self.logger.info("Library matching: %d %s(s) to try", len(candidates), media_type.value)
        matched = 0
        try:
            for item in candidates:
                try:
                    mappings = await ctrl.match_provider(item, self)
                except Exception as exc:  # one item failing shouldn't end the run
                    self.logger.warning(
                        "Library matching failed for %s %r: %s", media_type.value, item.name, exc
                    )
                    mappings = []
                if mappings:
                    await ctrl.add_provider_mappings(item.item_id, mappings)
                    matched += 1
                    self.logger.debug("Library matching: linked %s %r", media_type.value, item.name)
                else:
                    attempts[str(item.item_id)] = time.time()
                await asyncio.sleep(_LIBRARY_MATCH_DELAY_SECONDS)
        finally:
            # also on cancellation, so a stopped run doesn't redo finished items
            await self.cache.set(
                media_type.value,
                attempts,
                expiration=_LIBRARY_MATCH_RETRY_SECONDS,
                provider=self.instance_id,
                category=_CACHE_CATEGORY_MATCH_ATTEMPTS,
            )
        self.logger.info(
            "Library matching: linked %d of %d %s(s)", matched, len(candidates), media_type.value
        )

    # ---------------------------------------------------------------------
    # search
    # ---------------------------------------------------------------------

    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """Perform search on musicprovider."""
        self.logger.debug("Search %r for media_types=%s limit=%s", search_query, media_types, limit)
        results = SearchResults()
        if MediaType.TRACK in media_types:
            try:
                songs = await self._client.search_songs(search_query)
            except DowntifyError as exc:
                self.logger.warning("Song search failed: %s", exc)
                songs = []
            results.tracks = [
                self._song_to_track(song) for song in songs if song.get("song_id")
            ][:limit]
        if MediaType.ALBUM in media_types:
            try:
                albums = await self._client.search_albums(search_query)
            except DowntifyError as exc:
                self.logger.warning("Album search failed: %s", exc)
                albums = []
            results.albums = [
                self._album_summary_to_album(album) for album in albums if album.get("album_id")
            ][:limit]
        if MediaType.ARTIST in media_types:
            try:
                artists = await self._client.search_artists(search_query)
            except DowntifyError as exc:
                self.logger.warning("Artist search failed: %s", exc)
                artists = []
            results.artists = [
                self._artist_summary_to_artist(artist)
                for artist in artists
                if artist.get("name")
            ][:limit]
        self.logger.debug(
            "Search %r returned %d track(s), %d album(s), %d artist(s)",
            search_query,
            len(results.tracks),
            len(results.albums),
            len(results.artists),
        )
        return results

    # ---------------------------------------------------------------------
    # library
    # ---------------------------------------------------------------------

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library (= previously downloaded) tracks from the provider."""
        index = await self._tracks_index()
        for song in index.values():
            if not song.get("relative_path"):
                continue
            yield self._song_to_track(song, relative_path=song["relative_path"], in_library=True)

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve library (= previously added) albums from the provider."""
        index = await self._albums_index()
        for album_id, album in index.items():
            yield self._album_from_stored(album_id, album)

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id.

        Our artist item_id is simply the artist's display name (see
        `_artists_from_names`), so the channel id is resolved afresh on
        every call - no caching here, deliberately: Music Assistant
        already controls its own metadata-refresh cadence (it's the
        caller deciding when this needs re-fetching), so caching on our
        side would just be second-guessing that. Falls back to a bare,
        image-less Artist if the channel id or its info can't be
        resolved for any reason, since this must never raise - Music
        Assistant calls it whenever it refreshes an artist's metadata
        (e.g. via MusicBrainz/TheAudioDB/Last.fm) for every provider that
        has a mapping for that artist - including ours, since any
        track/album of ours always carries one - regardless of whether
        LIBRARY_ARTISTS is declared. Leaving it unimplemented (the
        default raises NotImplementedError) breaks that refresh for the
        artist entirely, not just our own mapping.
        """
        fallback = self._artists_from_names([prov_artist_id])[0]
        channel_id = await self._resolve_artist_channel_id(prov_artist_id)
        if not channel_id:
            self.logger.debug(
                "get_artist(%r): no channel id resolved, using bare fallback", prov_artist_id
            )
            return fallback
        try:
            info = await self._client.get_artist_info(channel_id)
        except DowntifyError as exc:
            self.logger.warning("Artist info fetch failed for %s: %s", prov_artist_id, exc)
            return fallback
        if not info.get("name"):
            self.logger.debug(
                "get_artist(%r): no info returned for channel %s, using bare fallback",
                prov_artist_id,
                channel_id,
            )
            return fallback
        self.logger.debug("get_artist(%r): resolved via channel %s", prov_artist_id, channel_id)
        return self._artist_info_to_artist(prov_artist_id, info)

    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        tracks_index = await self._tracks_index()
        stored = tracks_index.get(prov_track_id)
        if stored and not stored.get("name"):
            # indexed from a blank Downtify response (see resolve_track): repair
            # the entry from a fresh lookup instead of serving "Unknown Track"
            try:
                song = await self._client.resolve_track(prov_track_id)
            except DowntifyError as exc:
                raise MediaNotFoundError(str(exc)) from exc
            stored = {**song, "relative_path": stored.get("relative_path")}
            tracks_index[prov_track_id] = stored
            await self._save_tracks_index(tracks_index)
            self.logger.info("get_track(%s): repaired blank index entry", prov_track_id)
        if stored and await self._file_exists(stored.get("relative_path")):
            # already downloaded - serve straight from our own index instead of
            # resolving it again via Downtify (and, in turn, YouTube Music)
            self.logger.debug("get_track(%s): served from local index", prov_track_id)
            return self._song_to_track(
                stored, relative_path=stored["relative_path"], in_library=True
            )
        # Downtify's own track lookup carries no album (not even its name), and
        # without one Music Assistant's strict track matching can never link
        # this track to a library one. When an album tracklist we've resolved
        # contains the track, take it from there instead: same one request, but
        # with the album and track number.
        if album_id := (await self._track_album_map()).get(prov_track_id):
            try:
                album_tracks = await self._album_tracks(album_id)
            except MediaNotFoundError:
                album_tracks = []
            for track in album_tracks:
                if track.item_id == prov_track_id:
                    self.logger.debug(
                        "get_track(%s): resolved via album %s", prov_track_id, album_id
                    )
                    return track
        try:
            song = await self._client.resolve_track(prov_track_id)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        self.logger.debug("get_track(%s): resolved %r", prov_track_id, song.get("name"))
        return self._song_to_track(
            song,
            relative_path=stored.get("relative_path") if stored else None,
            in_library=stored is not None,
        )

    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        songs = await self._cached_album_songs(prov_album_id)
        if songs is None:
            try:
                songs = await self._album_songs(prov_album_id)
            except DowntifyError as exc:
                raise MediaNotFoundError(str(exc)) from exc
            if not songs:
                raise MediaNotFoundError(f"Album not found: {prov_album_id}")
            self.logger.debug(
                "get_album(%s): resolved %d track(s)", prov_album_id, len(songs)
            )
        else:
            self.logger.debug(
                "get_album(%s): served from local index (%d track(s))",
                prov_album_id,
                len(songs),
            )
        albums_index = await self._albums_index()
        return self._album_from_tracks(
            prov_album_id, songs, in_library=prov_album_id in albums_index
        )

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks for given album id."""
        cached_songs = await self._cached_album_songs(prov_album_id)
        if cached_songs is not None:
            # already downloaded - serve straight from our own index instead of
            # resolving it again via Downtify (and, in turn, YouTube Music)
            self.logger.debug(
                "get_album_tracks(%s): served from local index (%d track(s))",
                prov_album_id,
                len(cached_songs),
            )
            return [
                self._song_to_track(
                    song,
                    album_id=prov_album_id,
                    relative_path=song["relative_path"],
                    in_library=True,
                )
                for song in cached_songs
            ]
        return await self._album_tracks(prov_album_id, fast=True)

    async def _album_tracks(self, prov_album_id: str, *, fast: bool = False) -> list[Track]:
        """Album tracks from the tracklist cache or a live resolve.

        With `fast` (Music Assistant opening an album) and an album the library
        already has complete from another provider, a slow live resolve is cut off
        after _LIBRARY_ALBUM_TRACKS_BUDGET_SECONDS and answered with no tracks,
        so the album shows its library tracks right away.
        """
        budget = None
        if fast and await self._library_album_complete_locally(prov_album_id):
            budget = _LIBRARY_ALBUM_TRACKS_BUDGET_SECONDS
        try:
            songs = await self._album_songs(prov_album_id, budget=budget)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        if songs is None:
            self.logger.info(
                "get_album_tracks(%s): no answer within %.1fs, showing library tracks "
                "only; the tracklist is still being resolved in the background",
                prov_album_id,
                budget,
            )
            return []
        self.logger.debug(
            "get_album_tracks(%s): %d track(s)", prov_album_id, len(songs)
        )
        tracks_index = await self._tracks_index()
        track_album_map = await self._track_album_map()
        map_changed = False
        tracks: list[Track] = []
        for song in songs:
            song_id = str(song.get("song_id") or "")
            if not song_id:
                continue
            if track_album_map.get(song_id) != prov_album_id:
                track_album_map[song_id] = prov_album_id
                map_changed = True
            stored = tracks_index.get(song_id)
            tracks.append(
                self._song_to_track(
                    song,
                    album_id=prov_album_id,
                    relative_path=stored.get("relative_path") if stored else None,
                    in_library=stored is not None,
                )
            )
        if map_changed:
            await self._save_track_album_map(track_album_map)
        return tracks

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of all albums for the given artist.

        Deliberately lightweight: only album-level metadata is resolved
        here, never each release's tracklist (that only happens once the
        user actually opens a specific album, via the normal
        `get_album_tracks` path). Resolving every tracklist just to list
        an artist's discography would mean one extra YouTube Music
        round-trip per release, turning this into a multi-minute call for
        a prolific artist.

        Singles are excluded: an artist can easily have dozens of them
        (promo edits, remixes, one-off collaborations), which clutters this
        listing far more than it helps - full albums and EPs are what's
        actually useful to browse/download here.
        """
        channel_id = await self._resolve_artist_channel_id(prov_artist_id)
        if not channel_id:
            self.logger.debug(
                "get_artist_albums(%r): no channel id resolved", prov_artist_id
            )
            return []
        try:
            releases = await self._client.resolve_artist_albums(channel_id)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        albums = [
            self._album_summary_to_album(release)
            for release in releases
            if release.get("album_id") and release.get("release_type") != "Single"
        ]
        self.logger.debug(
            "get_artist_albums(%r): resolved %d album(s) via channel %s",
            prov_artist_id,
            len(albums),
            channel_id,
        )
        return albums

    async def get_artist_tracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of all tracks for the given artist.

        YouTube Music has no "every track ever released" enumeration
        (only a "Top songs" shelf) - same data as `get_artist_toptracks`.
        Implementing this (rather than leaving it unsupported) matters:
        without it, Music Assistant falls back to enumerating every
        album via `get_artist_albums` and resolving each one's full
        tracklist just to answer this - one YouTube Music round-trip per
        release instead of one total, which for a prolific artist turns
        opening the artist page into dozens of sequential API calls.
        """
        return await self.get_artist_toptracks(prov_artist_id)

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of most popular tracks for the given artist.

        YouTube Music's own "Top songs" shelf preview - a short,
        already-ranked list, not paginated further.
        """
        channel_id = await self._resolve_artist_channel_id(prov_artist_id)
        if not channel_id:
            self.logger.debug(
                "get_artist_toptracks(%r): no channel id resolved", prov_artist_id
            )
            return []
        try:
            songs = await self._client.get_artist_top_songs(channel_id)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        tracks = [self._song_to_track(song) for song in songs if song.get("song_id")]
        self.logger.debug(
            "get_artist_toptracks(%r): resolved %d track(s) via channel %s",
            prov_artist_id,
            len(tracks),
            channel_id,
        )
        return tracks

    async def get_artist_topalbums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of most popular albums for the given artist.

        Sorted by YouTube Music's own "Popularity" order on the artist's
        discography page (top 5) - for the full discography (every
        album/single), see `get_artist_albums`.
        """
        channel_id = await self._resolve_artist_channel_id(prov_artist_id)
        if not channel_id:
            self.logger.debug(
                "get_artist_topalbums(%r): no channel id resolved", prov_artist_id
            )
            return []
        try:
            releases = await self._client.get_artist_top_albums(channel_id)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        albums = [
            self._album_summary_to_album(release)
            for release in releases
            if release.get("album_id")
        ]
        self.logger.debug(
            "get_artist_topalbums(%r): resolved %d album(s) via channel %s",
            prov_artist_id,
            len(albums),
            channel_id,
        )
        return albums

    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """Retrieve a dynamic list of similar artists based on the provided artist.

        YouTube Music's own "Fans might also like" shelf - a short,
        fixed list (~10), not paginated further, so `limit` only ever
        trims it down, never expands it.
        """
        channel_id = await self._resolve_artist_channel_id(prov_artist_id)
        if not channel_id:
            self.logger.debug(
                "get_similar_artists(%r): no channel id resolved", prov_artist_id
            )
            return []
        try:
            related = await self._client.get_similar_artists(channel_id)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        artists = [
            self._artist_summary_to_artist(artist)
            for artist in related
            if artist.get("name")
        ][:limit]
        self.logger.debug(
            "get_similar_artists(%r): resolved %d artist(s) via channel %s",
            prov_artist_id,
            len(artists),
            channel_id,
        )
        return artists

    async def _resolve_artist_channel_id(self, artist_name: str) -> str | None:
        """Resolve an artist's display name back to a YouTube Music channel id.

        Our own artist item_id is just the display name (see
        `_artists_from_names`/`get_artist`), so a channel id lookup is
        needed before their discography can be resolved. Prefers an exact
        (case-insensitive) name match; falls back to the top search result
        otherwise, since search already ranks by relevance.
        """
        try:
            results = await self._client.search_artists(artist_name)
        except DowntifyError as exc:
            self.logger.warning("Failed to resolve artist %r: %s", artist_name, exc)
            return None
        target = artist_name.strip().lower()
        for result in results:
            if str(result.get("name") or "").strip().lower() == target:
                channel_id = str(result.get("artist_id") or "") or None
                self.logger.debug(
                    "Resolved channel id %s for artist %r (exact match)",
                    channel_id,
                    artist_name,
                )
                return channel_id
        if results:
            channel_id = str(results[0].get("artist_id") or "") or None
            self.logger.debug(
                "Resolved channel id %s for artist %r (fallback to top search result)",
                channel_id,
                artist_name,
            )
            return channel_id
        self.logger.debug("No channel id found for artist %r", artist_name)
        return None

    async def _album_songs(
        self, album_id: str, *, budget: float | None = None
    ) -> list[dict[str, Any]] | None:
        """An album's tracklist: from the tracklist cache, else resolved live.

        A cached tracklist is returned at once, even a stale one (which then
        gets refreshed in the background). A live resolve is awaited fully,
        or at most `budget` seconds: past that, None is returned and the
        resolve carries on in the background to fill the cache.
        """
        cached = await self.cache.get(
            album_id,
            provider=self.instance_id,
            category=_CACHE_CATEGORY_ALBUM_TRACKLISTS,
        )
        if cached and cached.get("songs"):
            if time.time() - float(cached.get("ts") or 0) > _ALBUM_TRACKLIST_REFRESH_SECONDS:
                self._start_album_resolve(album_id)
            return list(cached["songs"])
        task = self._start_album_resolve(album_id)
        if budget is None:
            return await asyncio.shield(task)
        try:
            return await asyncio.wait_for(asyncio.shield(task), budget)
        except TimeoutError:
            return None

    def _start_album_resolve(self, album_id: str) -> asyncio.Task[list[dict[str, Any]]]:
        """Resolve an album's tracklist into the cache, one resolve per album at a time."""
        if (task := self._album_resolves.get(album_id)) is not None:
            return task

        async def _resolve() -> list[dict[str, Any]]:
            songs = await self._client.resolve_album_tracks(album_id)
            if songs:
                await self.cache.set(
                    album_id,
                    {"ts": time.time(), "songs": songs},
                    expiration=_ALBUM_TRACKLIST_EXPIRATION,
                    provider=self.instance_id,
                    category=_CACHE_CATEGORY_ALBUM_TRACKLISTS,
                )
            return songs

        def _done(done: asyncio.Task[list[dict[str, Any]]]) -> None:
            self._album_resolves.pop(album_id, None)
            if not done.cancelled() and (exc := done.exception()) is not None:
                # only reaches anyone when the caller stopped waiting (budget/refresh)
                self.logger.debug("Background resolve of album %s failed: %s", album_id, exc)

        task = asyncio.get_running_loop().create_task(_resolve())
        task.add_done_callback(_done)
        self._album_resolves[album_id] = task
        return task

    async def _library_album_complete_locally(self, album_id: str) -> bool:
        """Whether Music Assistant already has this whole album from another provider
        (e.g. local files), so it can be shown without our tracklist.

        The album's real size is known when tracks of it were downloaded through
        us (`album_track_total` in the tracks index). Otherwise the local track
        numbers decide: at least 2 tracks, numbered 1..N on every disc with no
        gap. A lone single or a partial download isn't complete, and must wait
        for the full tracklist.
        """
        try:
            library_album = await self.mass.music.albums.get_library_item_by_prov_id(
                album_id, self.instance_id
            )
            if not library_album:
                return False
            library_tracks = await self.mass.music.albums.get_library_album_tracks(
                library_album.item_id
            )
        except Exception:  # noqa: BLE001 - only decides whether to apply the time budget
            return False
        local_tracks = [
            track
            for track in library_tracks
            if any(m.provider_instance != self.instance_id for m in track.provider_mappings)
        ]
        known_totals = [
            total
            for entry in (await self._tracks_index()).values()
            if entry.get("album_id") == album_id
            and (total := _parse_int(entry.get("album_track_total")))
        ]
        if known_totals:
            return len(local_tracks) >= max(known_totals)
        if len(local_tracks) < 2:
            return False
        discs: dict[int, set[int]] = {}
        for track in local_tracks:
            discs.setdefault(track.disc_number or 1, set()).add(track.track_number)
        return all(numbers == set(range(1, max(numbers) + 1)) for numbers in discs.values())

    async def _cached_album_songs(self, album_id: str) -> list[dict[str, Any]] | None:
        """Return this album's songs straight from our local cache, if complete.

        Avoids the network round-trip to Downtify (and, in turn, YouTube
        Music) for an album that's already been resolved and fully
        downloaded. `_track_album_map` is learned by `get_album_tracks` the
        first time an album is opened (or played), so this only ever helps
        on repeat opens - and self-heals via that map's TTL: once it expires,
        the next open naturally falls back to a fresh live resolution, so a
        stale/incomplete local copy can't get stuck forever.
        """
        track_album_map = await self._track_album_map()
        song_ids = [sid for sid, aid in track_album_map.items() if aid == album_id]
        if not song_ids:
            return None
        tracks_index = await self._tracks_index()
        songs: list[dict[str, Any]] = []
        for song_id in song_ids:
            entry = tracks_index.get(song_id)
            if not entry or not await self._file_exists(entry.get("relative_path")):
                return None
            songs.append(entry)
        songs.sort(key=lambda s: _parse_int(s.get("track_number")) or 0)
        return songs

    async def library_add(self, item: MediaItemType) -> bool:
        """Add item to provider's library: this is where the actual download happens."""
        if isinstance(item, Track):
            try:
                # Music Assistant's own add_item_to_library already registers this
                # exact item concurrently with this call, so don't do it a second
                # time here - just handle the download.
                await self._ensure_track_downloaded(item.item_id, register_in_library=False)
            except DowntifyError as exc:
                self.logger.error("Failed to download track %s: %s", item.item_id, exc)
                return False
            return True
        if isinstance(item, Album):
            try:
                songs = await self._client.resolve_album_tracks(item.item_id)
            except DowntifyError as exc:
                self.logger.error("Failed to resolve album %s: %s", item.item_id, exc)
                return False
            if not songs:
                return False
            # Same reasoning as above for the album itself; its tracks are not
            # covered by that concurrent call though, so those still get
            # registered (register_album=False only skips the album row).
            if not await self._download_album_tracks(item.item_id, songs, register_album=False):
                return False
            albums_index = await self._albums_index()
            albums_index[item.item_id] = self._album_to_stored(item)
            await self._save_albums_index(albums_index)
            return True
        return False

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from provider's library (index only, downloaded file is kept)."""
        if media_type == MediaType.TRACK:
            index = await self._tracks_index()
            if index.pop(prov_item_id, None) is not None:
                await self._save_tracks_index(index)
            self.logger.debug("library_remove: track %s removed from index", prov_item_id)
            return True
        if media_type == MediaType.ALBUM:
            index = await self._albums_index()
            if index.pop(prov_item_id, None) is not None:
                await self._save_albums_index(index)
            self.logger.debug("library_remove: album %s removed from index", prov_item_id)
            return True
        return False

    # ---------------------------------------------------------------------
    # playback
    # ---------------------------------------------------------------------

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for a track, downloading it first if needed."""
        if media_type != MediaType.TRACK:
            raise UnsupportedFeaturedException(f"Unsupported media type: {media_type}")
        try:
            entry = await self._ensure_track_downloaded(item_id)
        except DowntifyError as exc:
            raise MediaNotFoundError(str(exc)) from exc
        relative_path = entry["relative_path"]
        abs_path = self._absolute_path(relative_path)
        if not await asyncio.to_thread(os.path.isfile, abs_path):
            raise MediaNotFoundError(f"Downloaded file missing on disk: {relative_path}")
        size = await asyncio.to_thread(lambda: os.stat(abs_path).st_size)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=await self._file_audio_format(abs_path),
            media_type=MediaType.TRACK,
            stream_type=StreamType.LOCAL_FILE,
            duration=_parse_int(entry.get("duration")) or None,
            size=size,
            path=abs_path,
            allow_seek=True,
            can_seek=True,
        )

    async def _file_audio_format(self, abs_path: str) -> AudioFormat:
        """Return the audio format of a downloaded file, probed from the file itself.

        Music Assistant rates a lossy stream by its bit rate and shows "Quality
        unknown" without one, and Downtify doesn't report the format it
        downloads in, so read it from the file.
        """
        content_type = ContentType.try_parse(Path(abs_path).suffix.lstrip("."))
        try:
            tags = await async_parse_tags(abs_path)
        except Exception as exc:  # noqa: BLE001 - playback works without it
            self.logger.debug("Could not probe audio format of %s: %s", abs_path, exc)
            return AudioFormat(content_type=content_type)
        probed = {
            "sample_rate": tags.sample_rate,
            "bit_depth": tags.bits_per_sample,
            "channels": tags.channels,
            "bit_rate": tags.bit_rate,
        }
        # a value the probe couldn't read keeps AudioFormat's own default
        return AudioFormat(
            content_type=content_type, **{k: v for k, v in probed.items() if v}
        )

    # ---------------------------------------------------------------------
    # download / index helpers
    # ---------------------------------------------------------------------

    def _absolute_path(self, relative_path: str) -> str:
        return os.path.join(self._library_path, relative_path)

    async def _file_exists(self, relative_path: str | None) -> bool:
        if not relative_path:
            return False
        return await asyncio.to_thread(os.path.isfile, self._absolute_path(relative_path))

    async def _ensure_track_downloaded(
        self,
        song_id: str,
        song: dict[str, Any] | None = None,
        *,
        register_in_library: bool = True,
    ) -> dict[str, Any]:
        """Ensure the track is downloaded to disk; return its index entry.

        If this track is known to belong to an album (learned from a prior
        `get_album_tracks` call, e.g. while building a play queue), the whole
        album is downloaded together instead of just this one track - see
        `_ensure_album_downloaded`.

        `register_in_library` adds the track to the Music Assistant library
        on a fresh download, so MA's own (name/artist based) matching can
        merge it with an equivalent item from another provider - e.g. a
        filesystem provider that scans the same downloaded file - into a
        single library entry. Pass False when the caller (`library_add`)
        already knows Music Assistant is registering this exact item itself.
        """
        index = await self._tracks_index()
        entry = index.get(song_id)
        if entry and await self._file_exists(entry.get("relative_path")):
            return entry
        lock = self._download_locks.setdefault(song_id, asyncio.Lock())
        async with lock:
            # re-check now that we hold the lock: another task may have just finished
            index = await self._tracks_index()
            entry = index.get(song_id)
            if entry and await self._file_exists(entry.get("relative_path")):
                return entry
            album_id = (await self._track_album_map()).get(song_id)
            if album_id:
                entry = await self._ensure_album_downloaded(album_id, song_id)
                if entry:
                    return entry
                # album download failed, or this id wasn't actually part of
                # it (stale mapping) - fall back to a single-track download
            if song is None:
                song = await self._client.resolve_track(song_id)
            url = song.get("url") or YOUTUBE_WATCH_URL.format(song_id)
            self.logger.info("Downloading track %r (%s)", song.get("name"), song_id)
            async with self._download_semaphore:
                relative_path = await self._client.download(url)
            self.logger.info("Downloaded track %s -> %s", song_id, relative_path)
            entry = {**song, "relative_path": relative_path}
            index = await self._tracks_index()
            index[song_id] = entry
            await self._save_tracks_index(index)
            # in the background: finding the album costs a search and a tracklist
            # lookup, which playback of the downloaded file doesn't need to wait for
            self.mass.create_task(
                self._link_downloaded_track(song_id, register_track=register_in_library),
                task_id=f"downtify_link_track_{self.instance_id}_{song_id}",
            )
            return entry

    async def _link_downloaded_track(self, song_id: str, *, register_track: bool) -> None:
        """Attach a single-track download to its Downtify album, then register it.

        Downtify's track lookup carries no album, so the registered track had
        none, and neither it nor its album could be merged with what a
        filesystem provider scans from the very same file: a duplicate track,
        and a library album without a Downtify mapping. Downtify does tag the
        file with the album it picked, so find that album from the tags. Only
        the album's tracklist is resolved; nothing else gets downloaded.

        Registering the album and track before the configured sync runs lets
        the filesystem provider's items merge into them, as with album downloads.
        """
        index = await self._tracks_index()
        entry = index.get(song_id)
        if entry is None:
            return
        try:
            if found := await self._find_album_of_download(song_id, entry):
                album_id, songs = found
                album_song = next(s for s in songs if str(s.get("song_id") or "") == song_id)
                entry = {
                    **entry,
                    **{k: album_song[k] for k in _ALBUM_SONG_FIELDS if k in album_song},
                    "album_id": album_id,
                }
                index = await self._tracks_index()
                index[song_id] = entry
                await self._save_tracks_index(index)
                self.logger.debug("Linked downloaded track %s to album %s", song_id, album_id)
                await self._register_in_library(self._album_from_tracks(album_id, songs))
        except Exception as exc:  # noqa: BLE001 - the download itself already succeeded
            self.logger.warning("Failed to find the album of downloaded track %s: %s", song_id, exc)
        await self._trigger_configured_sync()
        if register_track:
            track = self._song_to_track(
                entry, relative_path=entry["relative_path"], in_library=True
            )
            await self._register_in_library(track)

    async def _find_album_of_download(
        self, song_id: str, entry: dict[str, Any]
    ) -> tuple[str, list[dict[str, Any]]] | None:
        """Return the Downtify album (id and tracklist) the downloaded file was tagged with.

        The album must list this very song, so an album that merely shares the
        name (e.g. Blur's "Leisure" for LEISURE's) is never picked.
        """
        tags = await async_parse_tags(self._absolute_path(entry["relative_path"]))
        album_artists = tags.album_artists or tags.artists
        if not tags.album or not album_artists:
            return None
        albums = await self._client.search_albums(f"{album_artists[0]} - {tags.album}")
        candidates = [
            album
            for album in albums
            if album.get("album_id")
            and compare_strings(str(album.get("name") or ""), tags.album)
            and any(
                compare_strings(str(artist), album_artist)
                for artist in album.get("artists") or []
                for album_artist in album_artists
            )
        ]
        for album in candidates[:_ALBUM_LOOKUP_CANDIDATES]:
            songs = await self._client.resolve_album_tracks(str(album["album_id"]))
            if any(str(s.get("song_id") or "") == song_id for s in songs):
                return str(album["album_id"]), songs
        self.logger.debug(
            "No Downtify album %r by %s lists downloaded track %s",
            tags.album,
            album_artists[0],
            song_id,
        )
        return None

    async def _ensure_album_downloaded(
        self, album_id: str, wanted_song_id: str
    ) -> dict[str, Any] | None:
        """Download every track of an album if any of it is missing, then
        return the index entry for `wanted_song_id`.
        """
        try:
            songs = await self._client.resolve_album_tracks(album_id)
        except DowntifyError as exc:
            self.logger.error("Failed to resolve album %s: %s", album_id, exc)
            return None
        if not songs:
            return None
        await self._download_album_tracks(album_id, songs)
        tracks_index = await self._tracks_index()
        return tracks_index.get(wanted_song_id)

    async def _download_album_tracks(
        self,
        album_id: str,
        songs: list[dict[str, Any]],
        *,
        register_album: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Download every song in `songs` (already resolved for `album_id`) via
        the whole-album endpoint and update the tracks index.

        Downloading from one shared, already-resolved tracklist keeps every
        track's metadata (album name/artist, cover, track number) consistent
        with the specific release the user picked. Downloading tracks one at
        a time instead re-resolves each video's catalog metadata
        independently, which can drift to a different release for
        compilations/"best of" albums that share tracks with other,
        differently-tagged canonical albums.

        Serialized per album (and skips the download entirely if every track
        is already on disk) so the two ways this gets triggered - an explicit
        "add to library" and a playback-triggered download of the same album
        - can never race each other into two independent download+registration
        passes. Without this, concurrent passes can each pass MA's
        library-match check before either has committed its own insert,
        creating a duplicate library row for the same track.

        Every downloaded track (and, unless `register_album` is False, the
        album itself) is registered in the Music Assistant library so its own
        matching can merge these with an equivalent item from another
        provider - e.g. a filesystem provider that scans the same downloaded
        file - into a single library entry. Pass `register_album=False` when
        the caller (`library_add`) already knows Music Assistant is
        registering the album itself concurrently.

        Returns the (possibly pre-existing) index entries, keyed by song_id,
        for tracks that are downloaded successfully (failed tracks are simply
        absent).
        """
        lock = self._album_download_locks.setdefault(album_id, asyncio.Lock())
        async with lock:
            tracks_index = await self._tracks_index()
            existing_paths = [
                (tracks_index.get(str(s.get("song_id") or "")) or {}).get("relative_path")
                for s in songs
            ]
            already_complete = bool(existing_paths) and all(
                await asyncio.gather(*(self._file_exists(p) for p in existing_paths))
            )
            if already_complete:
                return {
                    song_id: tracks_index[song_id]
                    for s in songs
                    if (song_id := str(s.get("song_id") or "")) in tracks_index
                }
            try:
                song_to_filename = await self._client.download_album(album_id)
            except DowntifyError as exc:
                self.logger.error("Failed to download album %s: %s", album_id, exc)
                return {}
            tracks_index = await self._tracks_index()
            updated: dict[str, dict[str, Any]] = {}
            for song in songs:
                song_id = str(song.get("song_id") or "")
                relative_path = song_to_filename.get(song_id)
                if not song_id or not relative_path:
                    continue
                entry = {**song, "relative_path": relative_path, "album_id": album_id}
                tracks_index[song_id] = entry
                updated[song_id] = entry
            if updated:
                await self._save_tracks_index(tracks_index)
                await self._trigger_configured_sync()
            if register_album and updated:
                await self._register_in_library(
                    self._album_from_tracks(album_id, songs, in_library=True)
                )
            for song_id, entry in updated.items():
                track = self._song_to_track(
                    entry,
                    album_id=album_id,
                    relative_path=entry["relative_path"],
                    in_library=True,
                )
                await self._register_in_library(track)
        return updated

    async def _register_in_library(self, item: Track | Album) -> None:
        """Add a downloaded item to the Music Assistant library.

        Best-effort: lets Music Assistant's own matching (by name/sort_name,
        falling back to a case-insensitive string compare - see
        `compare_strings` in music_assistant.helpers.compare) merge this item
        with an equivalent one added independently by another provider - most
        commonly a filesystem provider scanning the very same downloaded
        file - into a single library entry with both provider mappings,
        instead of two disconnected items. A failure here must never break
        the download itself.
        """
        if not item.name or item.name == "Unknown Track":
            # blank metadata would merge this with every other unnamed track;
            # the configured library sync still picks the file up by its tags
            self.logger.warning("Not registering %s in the library: no metadata", item.item_id)
            return
        try:
            if isinstance(item, Track):
                await self.mass.music.tracks.add_item_to_library(item)
            elif isinstance(item, Album):
                await self.mass.music.albums.add_item_to_library(item)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Failed to register %r in the library: %s", item.name, exc)

    async def _trigger_configured_sync(self) -> None:
        """Schedule a delayed, debounced library sync of the configured provider(s).

        Best-effort only: a failure here must never break the download itself,
        it just means the other provider's library won't refresh via this
        path (it will still pick up the new file(s) on its own next scheduled
        sync).

        The sync isn't fired immediately: doing so races the other
        provider's own library scan against ours: both may end up trying to
        match/insert the very same, just-downloaded tracks into the library
        at essentially the same moment, and Music Assistant's own
        match-then-insert sequence isn't atomic against that, occasionally
        producing duplicate or dropped entries. Waiting `_sync_delay_seconds`
        lets our own writes fully settle first. The wait is scheduled as a
        single debounced background task (same task_id, abort_existing=True)
        so a burst of several downloads in a row still only triggers one
        sync, timed from the last one - not one overlapping sync per
        download.
        """
        if not self._sync_after_download or not self._sync_provider_ids:
            return
        self.mass.create_task(
            self._delayed_sync(),
            task_id=f"downtify_sync_trigger_{self.instance_id}",
            abort_existing=True,
        )

    async def _delayed_sync(self) -> None:
        await asyncio.sleep(self._sync_delay_seconds)
        try:
            await self.mass.music.start_sync(
                media_types=[MediaType.TRACK, MediaType.ALBUM],
                providers=list(self._sync_provider_ids),
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "Failed to trigger sync of configured provider(s) %s: %s",
                self._sync_provider_ids,
                exc,
            )

    async def _tracks_index(self) -> dict[str, dict[str, Any]]:
        return dict(
            await self.cache.get(
                _INDEX_KEY, provider=self.instance_id, category=_CACHE_CATEGORY_TRACKS, default={}
            )
        )

    async def _save_tracks_index(self, index: dict[str, dict[str, Any]]) -> None:
        await self.cache.set(
            _INDEX_KEY,
            index,
            expiration=_INDEX_EXPIRATION,
            provider=self.instance_id,
            category=_CACHE_CATEGORY_TRACKS,
            persistent=True,
        )

    async def _track_album_map(self) -> dict[str, str]:
        return dict(
            await self.cache.get(
                _INDEX_KEY,
                provider=self.instance_id,
                category=_CACHE_CATEGORY_TRACK_ALBUM_MAP,
                default={},
            )
        )

    async def _save_track_album_map(self, mapping: dict[str, str]) -> None:
        await self.cache.set(
            _INDEX_KEY,
            mapping,
            expiration=_TRACK_ALBUM_MAP_EXPIRATION,
            provider=self.instance_id,
            category=_CACHE_CATEGORY_TRACK_ALBUM_MAP,
        )

    async def _albums_index(self) -> dict[str, dict[str, Any]]:
        return dict(
            await self.cache.get(
                _INDEX_KEY, provider=self.instance_id, category=_CACHE_CATEGORY_ALBUMS, default={}
            )
        )

    async def _save_albums_index(self, index: dict[str, dict[str, Any]]) -> None:
        await self.cache.set(
            _INDEX_KEY,
            index,
            expiration=_INDEX_EXPIRATION,
            provider=self.instance_id,
            category=_CACHE_CATEGORY_ALBUMS,
            persistent=True,
        )

    # ---------------------------------------------------------------------
    # model mapping helpers
    # ---------------------------------------------------------------------

    def _album_type(self, value: str | None) -> AlbumType:
        if not value:
            return AlbumType.UNKNOWN
        try:
            return AlbumType(value.strip().lower())
        except ValueError:
            return AlbumType.UNKNOWN

    def _artists_from_names(self, names: list[str]) -> list[Artist]:
        clean_names = [n.strip() for n in names if n and n.strip()] or ["Unknown Artist"]
        artists = []
        for name in clean_names:
            # The artist's display name doubles as its item_id (rather than a
            # lossy slug) specifically so get_artist() can rebuild the exact
            # same Artist object from just the id, with no stored lookup or
            # network round-trip needed.
            artist_id = name
            artists.append(
                Artist(
                    item_id=artist_id,
                    provider=self.instance_id,
                    name=name,
                    provider_mappings={
                        ProviderMapping(
                            item_id=artist_id,
                            provider_domain=self.domain,
                            provider_instance=self.instance_id,
                            available=True,
                        )
                    },
                )
            )
        return artists

    def _artist_summary_to_artist(self, artist: dict[str, Any]) -> Artist:
        """Build an Artist from a search-result summary (name + cover_url).

        Only used for search results: unlike `_artists_from_names`, this
        carries the thumbnail YouTube Music's own artist search already
        returns for free. `item_id` is still the display name, same as
        everywhere else, so this Artist merges correctly with the plain
        name-only one `get_artist`/`_artists_from_names` would otherwise
        rebuild for the same artist.
        """
        name = str(artist.get("name") or "").strip() or "Unknown Artist"
        return Artist(
            item_id=name,
            provider=self.instance_id,
            name=name,
            metadata=MediaItemMetadata(images=self._image_from_cover(artist.get("cover_url"))),
            provider_mappings={
                ProviderMapping(
                    item_id=name,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                )
            },
        )

    def _artist_info_to_artist(self, prov_artist_id: str, info: dict[str, Any]) -> Artist:
        """Build an Artist from `get_artist_info`'s full profile data
        (thumbnail + bio) - the richer counterpart to
        `_artist_summary_to_artist` (search results only carry a
        thumbnail, never a bio).

        `item_id`/`name` are kept as `prov_artist_id` (not `info["name"]`)
        so this always matches the identity Music Assistant already knows
        this artist by, even in the unlikely case YouTube Music's own
        casing/spelling differs slightly.
        """
        return Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=prov_artist_id,
            metadata=MediaItemMetadata(
                images=self._image_from_cover(info.get("cover_url")),
                description=info.get("description") or None,
            ),
            provider_mappings={
                ProviderMapping(
                    item_id=prov_artist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                )
            },
        )

    def _artists_from_song(self, song: dict[str, Any]) -> list[Artist]:
        names = song.get("artists")
        if not names and song.get("artist"):
            names = [song["artist"]]
        return self._artists_from_names(list(names or []))

    def _image_from_cover(self, cover_url: str | None) -> UniqueList[MediaItemImage] | None:
        if not cover_url:
            return None
        return UniqueList([
            MediaItemImage(
                type=ImageType.THUMB,
                path=cover_url,
                provider=self.instance_id,
                remotely_accessible=True,
            )
        ])

    def _song_to_track(
        self,
        song: dict[str, Any],
        *,
        album_id: str | None = None,
        relative_path: str | None = None,
        in_library: bool = False,
    ) -> Track:
        song_id = str(song.get("song_id") or "")
        album: ItemMapping | None = None
        # index entries remember the album they were downloaded as part of (or
        # linked to afterwards), so a track served from the index keeps it
        album_id = album_id or song.get("album_id")
        album_name = song.get("album_name")
        if album_id and album_name:
            # Split the edition suffix out of the album title here too - see the
            # longer explanation in _album_summary_to_album. This mapping is what
            # cross-provider track matching compares against the album of a track
            # scanned by another provider, and compare_track() gates every one of
            # its merge branches behind compare_album(), so leaving the raw
            # "Rated R - Deluxe Edition" here would never match a filesystem
            # provider's parsed "Rated R" + version "Deluxe Edition" - splitting
            # the very same downloaded file into two tracks.
            mapped_album_name, mapped_album_version = parse_title_and_version(album_name)
            album = ItemMapping(
                item_id=album_id,
                provider=self.instance_id,
                name=mapped_album_name,
                version=mapped_album_version,
                media_type=MediaType.ALBUM,
            )
        content_type = ContentType.UNKNOWN
        if relative_path:
            content_type = ContentType.try_parse(Path(relative_path).suffix.lstrip("."))
        track_number = _parse_int(song.get("track_number")) or 0
        # Split a "(Live)"/"(Remastered ...)"/etc. suffix out of the title into
        # its own version field using Music Assistant's own parsing rules -
        # the exact same helper filesystem_local (and most built-in
        # providers) use. Without this, a track like "Intro (live)" here
        # would never match "Intro" + version "Live" as scanned by a
        # filesystem provider from the very same downloaded file, since
        # cross-provider track matching compares name and version separately.
        name, version = parse_title_and_version(
            song.get("name") or "Unknown Track", _release_type_version_hint(song)
        )
        return Track(
            item_id=song_id,
            provider=self.instance_id,
            name=name,
            version=version,
            duration=_parse_int(song.get("duration")) or 0,
            artists=UniqueList(self._artists_from_song(song)),
            album=album,
            track_number=track_number,
            # Downtify only ever handles single-disc releases and tags files
            # accordingly (disc=1 whenever a track number is known - see
            # downtify/downloader.py). Matching that here matters for more
            # than display: Music Assistant's cross-provider track matching
            # requires disc_number to be known and equal on both sides
            # alongside track_number, so leaving this at the default 0 would
            # stop this track from ever merging with the same recording
            # scanned by another provider (e.g. a filesystem provider
            # reading the same downloaded file).
            disc_number=1 if track_number else 0,
            metadata=MediaItemMetadata(
                explicit=bool(song.get("explicit")),
                images=self._image_from_cover(song.get("cover_url")),
                release_date=_parse_release_date(song.get("release_date") or song.get("year")),
            ),
            provider_mappings={
                ProviderMapping(
                    item_id=song_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                    in_library=in_library or None,
                    audio_format=AudioFormat(content_type=content_type),
                )
            },
        )

    def _album_summary_to_album(self, album: dict[str, Any]) -> Album:
        album_id = str(album.get("album_id") or "")
        # split any "(Deluxe)"/"(Live)"/etc. suffix into its own version field,
        # the same way filesystem_local parses a scanned album's name - see
        # the longer explanation in _song_to_track.
        name, version = parse_title_and_version(album.get("name") or "Unknown Album")
        return Album(
            item_id=album_id,
            provider=self.instance_id,
            name=name,
            version=version,
            artists=UniqueList(self._artists_from_names(list(album.get("artists") or []))),
            year=_parse_int(album.get("year")),
            album_type=self._album_type(album.get("release_type")),
            metadata=MediaItemMetadata(
                explicit=bool(album.get("explicit")),
                images=self._image_from_cover(album.get("cover_url")),
            ),
            provider_mappings={
                ProviderMapping(
                    item_id=album_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                )
            },
        )

    def _album_from_tracks(
        self, album_id: str, songs: list[dict[str, Any]], *, in_library: bool = False
    ) -> Album:
        first = songs[0]
        album_artist_raw = str(first.get("album_artist") or "").strip()
        artist_names = (
            [a.strip() for a in album_artist_raw.split(",") if a.strip()]
            if album_artist_raw
            else list(first.get("artists") or [])
        )
        name, version = parse_title_and_version(first.get("album_name") or "Unknown Album")
        return Album(
            item_id=album_id,
            provider=self.instance_id,
            name=name,
            version=version,
            artists=UniqueList(self._artists_from_names(artist_names)),
            year=_parse_int(str(first.get("year") or first.get("release_date") or "")[:4]),
            album_type=self._album_type(first.get("release_type")),
            metadata=MediaItemMetadata(
                # None rather than False when no track is flagged: `songs` may be
                # only the downloaded part of the album, and compare_album() refuses
                # to merge an explicit album with one that is known not to be
                explicit=True if any(s.get("explicit") for s in songs) else None,
                images=self._image_from_cover(first.get("cover_url")),
            ),
            provider_mappings={
                ProviderMapping(
                    item_id=album_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                    in_library=in_library or None,
                )
            },
        )

    def _album_to_stored(self, album: Album) -> dict[str, Any]:
        return {
            "name": album.name,
            "artists": [a.name for a in album.artists],
            "cover_url": album.image.path if album.image else None,
            "year": album.year,
            "release_type": album.album_type.value,
            "explicit": album.metadata.explicit,
        }

    def _album_from_stored(self, album_id: str, stored: dict[str, Any]) -> Album:
        name, version = parse_title_and_version(stored.get("name") or "Unknown Album")
        return Album(
            item_id=album_id,
            provider=self.instance_id,
            name=name,
            version=version,
            artists=UniqueList(self._artists_from_names(list(stored.get("artists") or []))),
            year=_parse_int(stored.get("year")),
            album_type=self._album_type(stored.get("release_type")),
            metadata=MediaItemMetadata(
                explicit=stored.get("explicit"),
                images=self._image_from_cover(stored.get("cover_url")),
            ),
            provider_mappings={
                ProviderMapping(
                    item_id=album_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=True,
                    in_library=True,
                )
            },
        )

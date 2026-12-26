"""Authenticated Home Assistant media browser for COOAU SD previews."""

from __future__ import annotations

import asyncio
import os
import logging
from collections import OrderedDict
from datetime import date, time
import secrets

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.media_player import BrowseError, MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import CloudEdgeMeariCoordinator, SdCameraBusy, SdListRetryable
from .p2p_streamer.sd_clip import Preview, interval_duration
from .p2p_streamer.sd_playback import RecordingInterval

_SOURCE_KEY = f"{DOMAIN}_sd_media_source"
_CACHE_SECONDS = 120
_PREVIEW_TTL = 300
_MONTHS = 12
_SD_IDLE_WAIT = 25.0
_SD_IDLE_POLL = 1.0
_SD_RETRY_DELAY = 2.0
_LOGGER = logging.getLogger(__name__)


def _months(today: date) -> list[str]:
    return [
        f"{(today.year * 12 + today.month - 1 - offset) // 12:04d}-"
        f"{(today.year * 12 + today.month - 1 - offset) % 12 + 1:02d}"
        for offset in range(_MONTHS)
    ]


def _interval_id(interval: RecordingInterval) -> str:
    return f"{interval.start:%H%M%S}-{interval.end:%H%M%S}"


def _parse_interval(value: str) -> RecordingInterval:
    start, sep, end = value.partition("-")
    if not sep or len(start) != 6 or len(end) != 6:
        raise ValueError("Invalid SD recording ID")
    interval = RecordingInterval(time.fromisoformat(start), time.fromisoformat(end))
    if _interval_id(interval) != value or not interval_duration(interval):
        raise ValueError("Invalid SD recording ID")
    return interval


def _range(value: str | None, length: int) -> tuple[int, int, bool]:
    """Return a single HTTP range as half-open bounds; reject invalid ranges."""
    if value is None:
        return 0, length, False
    if len(value) > 80 or not value.startswith("bytes=") or "," in value:
        raise ValueError("Unsupported range")
    start, sep, end = value[6:].partition("-")
    if not sep or not (start or end) or any(
        item and (not item.isascii() or not item.isdecimal()) for item in (start, end)
    ):
        raise ValueError("Invalid range")
    if not start:
        suffix = int(end)
        if suffix <= 0:
            raise ValueError("Invalid suffix")
        return max(0, length - suffix), length, True
    lower = int(start)
    upper = min(int(end) + 1, length) if end else length
    if lower >= length or lower >= upper:
        raise ValueError("Unsatisfiable range")
    return lower, upper, True


async def async_get_media_source(hass: HomeAssistant) -> CloudplusSdSource:
    """Load lazily when the HA media browser asks for integration sources."""
    source = hass.data.get(_SOURCE_KEY)
    if source is None:
        source = CloudplusSdSource(hass)
        hass.data[_SOURCE_KEY] = source
        hass.http.register_view(_SdPreviewView(source))
    return source


class CloudplusSdSource(MediaSource):
    """Browse months/days and select an actual camera-reported recording."""

    name = "CloudEdge / Meari SD recordings"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass
        self._lists: OrderedDict[tuple[str, str], tuple[float, tuple]] = OrderedDict()
        self._resolve_lock = asyncio.Lock()
        self._list_lock = asyncio.Lock()
        self._preview: tuple[str, str, Preview] | None = None
        self._preview_expiry: asyncio.TimerHandle | None = None

    def _cameras(self) -> dict[str, CloudEdgeMeariCoordinator]:
        return {
            key: value for key, value in self.hass.data.get(DOMAIN, {}).items()
            if isinstance(value, CloudEdgeMeariCoordinator) and value.supports_sd_probe
        }

    def _parse(self, identifier: str) -> tuple[list[str], CloudEdgeMeariCoordinator]:
        parts = identifier.split("/")
        if not 1 <= len(parts) <= 4 or any(not part for part in parts):
            raise ValueError("Invalid SD media ID")
        camera = self._cameras().get(parts[0])
        if camera is None:
            raise ValueError("Camera not available")
        if len(parts) >= 2 and parts[1] not in _months(dt_util.now().date()):
            raise ValueError("Month outside available browser range")
        if len(parts) >= 3:
            day = date.fromisoformat(parts[2])
            if day.isoformat() != parts[2] or parts[2][:7] != parts[1]:
                raise ValueError("Invalid SD day")
        return parts, camera

    @staticmethod
    def _folder(identifier: str, title: str, children: list | None = None) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN, identifier=identifier, title=title,
            media_class=MediaClass.DIRECTORY, media_content_type=MediaType.VIDEO,
            can_play=False, can_expand=True, children=children,
        )

    async def _list(self, camera: CloudEdgeMeariCoordinator, key: tuple[str, str],
                    day: date, *, by_month: bool) -> tuple:
        # Serialize cache misses; a second browser opening the same folder
        # reuses the first result instead of waking the camera again.
        async with self._list_lock:
            now = asyncio.get_running_loop().time()
            cached = self._lists.get(key)
            if cached is not None and cached[0] > now:
                self._lists.move_to_end(key)
                return cached[1]
            result = await self._fetch_list(camera, day, by_month=by_month)
            if not isinstance(result, tuple):
                raise RuntimeError("Unexpected SD media result")
            self._lists[key] = (asyncio.get_running_loop().time() + _CACHE_SECONDS, result)
            self._lists.move_to_end(key)
            while len(self._lists) > 32:
                self._lists.popitem(last=False)
            return result

    @staticmethod
    async def _fetch_list(camera: CloudEdgeMeariCoordinator, day: date,
                          *, by_month: bool) -> tuple:
        """Wait for the existing worker; retry one transient read-only failure."""
        loop = asyncio.get_running_loop()
        idle_deadline = loop.time() + _SD_IDLE_WAIT
        retried = False
        while True:
            try:
                return await camera.async_sd_media(day, by_month=by_month)
            except SdCameraBusy:
                remaining = idle_deadline - loop.time()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(_SD_IDLE_POLL, remaining))
            except SdListRetryable:
                if retried:
                    raise
                retried = True
                _LOGGER.warning("SD list: retrying once after transient response failure")
                await asyncio.sleep(_SD_RETRY_DELAY)
                # Give the first session time to finish its cleanup. A real
                # live viewer remains protected by the coordinator idle gate.
                idle_deadline = loop.time() + _SD_IDLE_WAIT

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browsing a camera/month folder only queries when needed."""
        if not item.identifier:
            return self._folder("", self.name, [
                self._folder(key, value.device_name)
                for key, value in self._cameras().items()
            ])
        try:
            parts, camera = self._parse(item.identifier)
            entry_id = parts[0]
            if len(parts) == 1:
                return self._folder(item.identifier, camera.device_name, [
                    self._folder(f"{entry_id}/{month}", month)
                    for month in _months(dt_util.now().date())
                ])
            if len(parts) == 2:
                month = parts[1]
                days = await self._list(camera, (entry_id, month),
                                        date.fromisoformat(f"{month}-01"), by_month=True)
                return self._folder(item.identifier, month, [
                    self._folder(f"{entry_id}/{month}/{day.isoformat()}", day.isoformat())
                    for day in sorted(days, reverse=True) if isinstance(day, date)
                ])
            if len(parts) == 3:
                day = date.fromisoformat(parts[2])
                intervals = await self._list(camera, (entry_id, parts[2]), day, by_month=False)
                return self._folder(item.identifier, day.isoformat(), [
                    BrowseMediaSource(
                        domain=DOMAIN, identifier=f"{item.identifier}/{_interval_id(interval)}",
                        title=f"{interval.start:%H:%M:%S} – {interval.end:%H:%M:%S} "
                              f"({interval_duration(interval)} s)",
                        media_class=MediaClass.VIDEO, media_content_type=MediaType.VIDEO,
                        can_play=True, can_expand=False,
                    ) for interval in sorted(
                        (value for value in intervals if isinstance(value, RecordingInterval)
                         and interval_duration(value) > 0),
                        key=lambda value: value.start, reverse=True
                    )
                ])
            raise ValueError("Recording is not a folder")
        except SdCameraBusy:
            raise BrowseError("Camera is still busy. Close live camera views and try again.") from None
        except SdListRetryable:
            raise BrowseError("SD list temporarily unavailable after retry. Try again shortly.") from None
        except (RuntimeError, ValueError, TimeoutError):
            raise BrowseError("SD list unavailable. Check the camera connection and try again.") from None

    def _expire_preview(self, token: str) -> None:
        if self._preview is not None and self._preview[0] == token:
            self._preview[2].close()
            self._preview = None
            self._preview_expiry = None

    def _cache_preview(self, entry_id: str, video: Preview) -> str:
        # Only one clip across the integration, automatically evicted.
        if self._preview_expiry is not None:
            self._preview_expiry.cancel()
        if self._preview is not None:
            self._preview[2].close()
        token = secrets.token_urlsafe(24)
        self._preview = (token, entry_id, video)
        self._preview_expiry = asyncio.get_running_loop().call_later(
            max(_PREVIEW_TTL, video.duration + 120), self._expire_preview, token
        )
        return f"/api/{DOMAIN}/sd_preview/{token}.mp4"

    def preview_file(self, token: str) -> Preview | None:
        preview = self._preview
        if preview is None or preview[0] != token or preview[1] not in self._cameras():
            return None
        return preview[2]

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Read the selected recording and create one temporary private preview."""
        if self._resolve_lock.locked():
            raise Unresolvable("Another SD preview is being prepared")
        async with self._resolve_lock:
            try:
                parts, camera = self._parse(item.identifier)
                if len(parts) != 4:
                    raise ValueError("Select an SD recording")
                interval = _parse_interval(parts[3])
                video = await camera.async_sd_media(
                    date.fromisoformat(parts[2]), selected_interval=interval
                )
                if not isinstance(video, Preview):
                    raise RuntimeError("No SD preview returned")
                # HA's media source resolver signs this relative authenticated URL.
                return PlayMedia(self._cache_preview(parts[0], video), "video/mp4")
            except (RuntimeError, ValueError, TimeoutError):
                raise Unresolvable(
                    "SD preview unavailable. Close live camera views and try again."
                ) from None


class _SdPreviewView(HomeAssistantView):
    """Serve the temporary clip only through HA's authenticated HTTP layer."""

    name = f"api:{DOMAIN}:sd_preview"
    url = f"/api/{DOMAIN}/sd_preview/{{token}}.mp4"
    requires_auth = True

    def __init__(self, source: CloudplusSdSource) -> None:
        self.source = source

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        video = self.source.preview_file(token)
        if video is None:
            raise web.HTTPNotFound
        length = video.size
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store",
                   "Content-Type": "video/mp4"}
        try:
            start, end, partial = _range(request.headers.get("Range"), length)
        except ValueError:
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={"Content-Range": f"bytes */{length}"}
            ) from None
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{length}"
        headers["Content-Length"] = str(end - start)
        # Duplicate the descriptor: cached clip expiry cannot invalidate an
        # active transfer. All disk reads run outside HA's event loop.
        fd = video.duplicate_fd()
        try:
            response = web.StreamResponse(status=206 if partial else 200, headers=headers)
            await response.prepare(request)
            while start < end:
                read = asyncio.create_task(asyncio.to_thread(
                    os.pread, fd, min(end - start, 256 * 1024), start
                ))
                try:
                    data = await asyncio.shield(read)
                except asyncio.CancelledError:
                    # Do not close/reuse the FD while a worker still reads it.
                    await read
                    raise
                if not data:
                    raise RuntimeError("Incomplete SD media file")
                await response.write(data)
                start += len(data)
            await response.write_eof()
            return response
        finally:
            os.close(fd)

    async def head(self, request: web.Request, token: str) -> web.Response:
        video = self.source.preview_file(token)
        if video is None:
            raise web.HTTPNotFound
        return web.Response(content_type="video/mp4", headers={
            "Content-Length": str(video.size), "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
        })

"""Simulated Home Assistant media browser contract and HTTP range handling."""

import asyncio
from datetime import date, datetime, time
import importlib
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from test_sd_query import sd
from custom_components.cloudplus.p2p_streamer.sd_clip import Preview


def module(name, **values):
    result = ModuleType(name)
    result.__dict__.update(values)
    return result


class BrowseError(Exception):
    pass


class Unresolvable(Exception):
    pass


class MediaSource:
    def __init__(self, domain):
        self.domain = domain


class BrowseMediaSource:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class PlayMedia:
    def __init__(self, url, mime_type):
        self.url = url
        self.mime_type = mime_type


class SdCameraBusy(RuntimeError):
    pass


class SdListRetryable(RuntimeError):
    pass


class Coordinator:
    supports_sd_probe = True
    device_name = "Synthetic camera"

    def __init__(self):
        self.calls = []

    async def async_sd_media(self, day, *, by_month=False, selected_interval=None):
        self.calls.append((day, by_month, selected_interval))
        if by_month:
            return (date(2030, 5, 24),)
        if selected_interval is not None:
            file = tempfile.TemporaryFile()
            file.write(b"synthetic mp4 fixture")
            file.flush()
            return Preview(file, 21, 10, "h264", 0, 20.0)
        return (sd.RecordingInterval(time(8, 15), time(8, 15, 20)),)


def load_source():
    name = "custom_components.cloudplus.media_source"
    # Isolate test doubles rather than require a full HA runtime.
    names = {
        "homeassistant": module("homeassistant"),
        "homeassistant.components": module("homeassistant.components"),
        "homeassistant.components.http": module(
            "homeassistant.components.http", HomeAssistantView=object
        ),
        "homeassistant.components.media_player": module(
            "homeassistant.components.media_player", BrowseError=BrowseError,
            MediaClass=SimpleNamespace(DIRECTORY="directory", VIDEO="video"),
            MediaType=SimpleNamespace(VIDEO="video"),
        ),
        "homeassistant.components.media_source": module(
            "homeassistant.components.media_source", MediaSource=MediaSource,
            BrowseMediaSource=BrowseMediaSource, MediaSourceItem=object,
            PlayMedia=PlayMedia, Unresolvable=Unresolvable,
        ),
        "homeassistant.core": module("homeassistant.core", HomeAssistant=object),
        "homeassistant.util": module("homeassistant.util", dt=SimpleNamespace(
            now=lambda: datetime(2030, 5, 25))),
        "custom_components.cloudplus.const": module(
            "custom_components.cloudplus.const", DOMAIN="cloudplus"),
        "custom_components.cloudplus.coordinator": module(
            "custom_components.cloudplus.coordinator", CloudEdgeMeariCoordinator=Coordinator,
            SdCameraBusy=SdCameraBusy, SdListRetryable=SdListRetryable),
    }
    with patch.dict(sys.modules, names):
        return importlib.import_module(name)


source_module = load_source()


class BrowserTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.camera = Coordinator()
        self.views = []
        self.hass = SimpleNamespace(
            data={"cloudplus": {"camera_id": self.camera, "account": {"type": "account"}}},
            http=SimpleNamespace(register_view=self.views.append),
        )
        self.source = await source_module.async_get_media_source(self.hass)

    async def asyncTearDown(self):
        if self.source._preview_expiry:
            self.source._preview_expiry.cancel()
        if self.source._preview:
            self.source._expire_preview(self.source._preview[0])

    async def browse(self, identifier):
        return await self.source.async_browse_media(SimpleNamespace(identifier=identifier))

    async def test_exact_browsing_and_resolution(self):
        root = await self.browse("")
        self.assertEqual(root.children[0].identifier, "camera_id")
        camera = await self.browse("camera_id")
        self.assertEqual(camera.children[0].identifier, "camera_id/2030-05")
        self.assertEqual(self.camera.calls, [])  # no unnecessary cloud calls
        month = await self.browse(camera.children[0].identifier)
        day = await self.browse(month.children[0].identifier)
        recording = day.children[0]
        self.assertTrue(recording.can_play)
        self.assertEqual(recording.identifier, "camera_id/2030-05/2030-05-24/081500-081520")
        await self.browse(month.children[0].identifier)
        self.assertEqual(len(self.camera.calls), 2)  # cached
        video = await self.source.async_resolve_media(SimpleNamespace(identifier=recording.identifier))
        self.assertEqual(video.mime_type, "video/mp4")
        self.assertEqual(self.camera.calls[-1][2], sd.RecordingInterval(time(8, 15), time(8, 15, 20)))
        self.assertTrue(self.views[0].requires_auth)
        token = video.url.rsplit("/", 1)[1][:-4]
        view = self.views[0]
        # Test the real HTTP handler using aiohttp's local test server.
        from aiohttp.test_utils import TestClient, TestServer
        app = web.Application()
        async def handler(req):
            return await view.get(req, token)
        app.router.add_get("/clip", handler)
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/clip", headers={"Range": "bytes=0-8"})
            self.assertEqual(response.status, 206)
            self.assertEqual(await response.read(), b"synthetic")
        with self.assertRaises(web.HTTPRequestRangeNotSatisfiable):
            await view.get(SimpleNamespace(headers={"Range": "bytes=999-"}), token)
        self.source._expire_preview(token)
        with self.assertRaises(web.HTTPNotFound):
            await view.get(SimpleNamespace(headers={}), token)

    async def test_busy_then_transient_then_success(self):
        expected = (date(2030, 5, 24),)
        self.camera.async_sd_media = AsyncMock(side_effect=[
            SdCameraBusy(), SdListRetryable(), SdCameraBusy(), expected])
        with patch.object(source_module, "_SD_IDLE_POLL", 0), patch.object(source_module, "_SD_RETRY_DELAY", 0):
            month = await self.browse("camera_id/2030-05")
        self.assertEqual(len(month.children), 1)
        self.assertEqual(self.camera.async_sd_media.await_count, 4)

    async def test_busy_deadline_and_retry_limit(self):
        self.camera.async_sd_media = AsyncMock(side_effect=SdCameraBusy())
        with patch.object(source_module, "_SD_IDLE_WAIT", 0):
            with self.assertRaisesRegex(BrowseError, "still busy"):
                await self.browse("camera_id/2030-05")
        self.assertEqual(self.camera.async_sd_media.await_count, 1)
        self.camera.async_sd_media = AsyncMock(side_effect=SdListRetryable())
        with patch.object(source_module, "_SD_RETRY_DELAY", 0):
            with self.assertRaisesRegex(BrowseError, "after retry"):
                await self.browse("camera_id/2030-05")
        self.assertEqual(self.camera.async_sd_media.await_count, 2)

    async def test_permanent_failure_not_retried(self):
        self.camera.async_sd_media = AsyncMock(side_effect=RuntimeError("rejected"))
        with self.assertRaisesRegex(BrowseError, "Check the camera connection"):
            await self.browse("camera_id/2030-05")
        self.assertEqual(self.camera.async_sd_media.await_count, 1)

    async def test_concurrent_list_requests_share_cache(self):
        original = self.camera.async_sd_media
        async def fetch(*args, **kwargs):
            await asyncio.sleep(0)
            return await original(*args, **kwargs)
        self.camera.async_sd_media = AsyncMock(side_effect=fetch)
        a, b = await asyncio.gather(self.browse("camera_id/2030-05"), self.browse("camera_id/2030-05"))
        self.assertEqual(a.children[0].identifier, b.children[0].identifier)
        self.assertEqual(self.camera.async_sd_media.await_count, 1)

    async def test_cancelled_busy_wait_does_not_retry(self):
        self.camera.async_sd_media = AsyncMock(side_effect=SdCameraBusy())
        task = asyncio.create_task(self.browse("camera_id/2030-05"))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.camera.async_sd_media.await_count, 1)

    async def test_invalid_identifier_no_camera_calls(self):
        for identifier in ("other", "camera_id/../../", "camera_id/2030-05/2030-04-24"):
            with self.assertRaises(BrowseError):
                await self.browse(identifier)
        self.assertEqual(self.camera.calls, [])

    async def test_register_view_only_once(self):
        self.assertIs(await source_module.async_get_media_source(self.hass), self.source)
        self.assertEqual(len(self.views), 1)


class RangeTest(unittest.TestCase):
    def test_ranges(self):
        for value, expected in ((None, (0, 20, False)), ("bytes=4-9", (4, 10, True)),
                                ("bytes=15-", (15, 20, True)), ("bytes=-5", (15, 20, True)),
                                ("bytes=1-99", (1, 20, True))):
            self.assertEqual(source_module._range(value, 20), expected)
        for value in ("bytes=20-", "bytes=-0", "bytes=2-1", "bytes=1-2,3-4"):
            with self.assertRaises(ValueError):
                source_module._range(value, 20)

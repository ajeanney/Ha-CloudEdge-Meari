"""Offline tests for Wake on View: a live view wakes a battery camera."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from debug_tools.bootstrap import _bootstrap_integration_modules

MODULES = _bootstrap_integration_modules()
CAMERA = MODULES["camera"].CloudEdgeMeariCamera
COORDINATOR = MODULES["coordinator"].CloudEdgeMeariCoordinator


def camera(battery: bool = True, enabled: bool = True):
    """A camera entity over a fake coordinator recording wake requests."""
    coord = SimpleNamespace(
        is_battery_camera=battery, view_wake_enabled=enabled, wake_camera=Mock()
    )
    cam = CAMERA.__new__(CAMERA)
    cam._coordinator = coord
    return cam, coord.wake_camera


def open_views(cam) -> None:
    asyncio.run(cam.async_create_stream())
    asyncio.run(cam.async_handle_async_webrtc_offer("sdp", "session", Mock()))


class ViewWakeTests(unittest.TestCase):
    def test_hls_and_webrtc_views_wake_the_camera(self):
        cam, wake = camera()
        open_views(cam)
        self.assertEqual(wake.call_count, 2)

    def test_off_by_default_and_ignored_for_mains_cameras(self):
        for battery, enabled in ((True, False), (False, True)):
            cam, wake = camera(battery, enabled)
            open_views(cam)
            wake.assert_not_called()

    def test_option_is_read_from_the_entry(self):
        coord = COORDINATOR.__new__(COORDINATOR)
        self.assertFalse(coord.view_wake_enabled)
        coord._entry = SimpleNamespace(options={})
        self.assertFalse(coord.view_wake_enabled)
        coord._entry = SimpleNamespace(options={"view_wake": True})
        self.assertTrue(coord.view_wake_enabled)


if __name__ == "__main__":
    unittest.main()

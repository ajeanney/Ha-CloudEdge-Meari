"""Offline tests for Wake on View and WebRTC provider selection."""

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


def open_view(cam) -> None:
    asyncio.run(cam.async_create_stream())


class ViewWakeTests(unittest.TestCase):
    def test_hls_view_wakes_the_camera(self):
        cam, wake = camera()
        open_view(cam)
        wake.assert_called_once()

    def test_webrtc_offer_handler_is_inherited(self):
        # HA detects native WebRTC by comparing the offer handler implementation.
        self.assertNotIn("async_handle_async_webrtc_offer", CAMERA.__dict__)

    def test_off_by_default_and_ignored_for_mains_cameras(self):
        for battery, enabled in ((True, False), (False, True)):
            cam, wake = camera(battery, enabled)
            open_view(cam)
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

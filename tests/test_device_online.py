"""Device online status: the IoT server's view of whether a camera is reachable (issue #88)."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from debug_tools.bootstrap import _bootstrap_integration_modules

MODULES = _bootstrap_integration_modules()
API = MODULES["api"]
COORDINATOR = MODULES["coordinator"].CloudEdgeMeariCoordinator


def client(response: dict) -> object:
    """An account client that lists one camera and answers every OpenAPI GET with *response*."""
    account = API.MeariApiClient("user@example.invalid", "secret")
    account.openapi_server = "https://openapi.example"
    account.access_id, account.access_key, account.user_id = "id", "key", 7
    account.devices = {1: {"snNum": "ppsl0123456789abcdef", "deviceSignature": "token", "t": 5}}
    account._http_get = Mock(return_value=Mock(json=Mock(return_value=response)))
    return account


class DeviceStatusApiTests(unittest.TestCase):
    def test_query_carries_the_device_token(self):
        account = client({"deviceid": "0123456789abcdef", "status": "dormancy"})
        self.assertEqual(account.get_device_status("ppsl0123456789abcdef"), "dormancy")
        params = account._http_get.call_args.kwargs["params"]
        self.assertEqual((params["deviceid"], params["token"], params["t"]), ("0123456789abcdef", "token", "5"))

    def test_rejected_query_is_unknown(self):
        account = client({"errid": 401, "errstr": "Authorization Failed"})
        self.assertEqual(account.get_device_status("ppsl0123456789abcdef"), "unknown")


def coordinator() -> object:
    """A camera's coordinator state with Motion on, without threads or cloud."""
    coord = COORDINATOR.__new__(COORDINATOR)
    coord.hass = Mock()
    coord.hass.loop.is_closed.return_value = False
    coord._sn_num = "synthetic-camera"
    coord._available = True
    coord._motion_detected = True
    coord._motion_type = "motion"
    coord._motion_callbacks = []
    coord._read_iot_config = Mock(return_value=None)  # the IoT values are not under test
    coord._fire_update = Mock()
    coord._api = Mock()
    return coord


class DeviceOnlineCoordinatorTests(unittest.TestCase):
    def poll(self, coord, status: str) -> None:
        coord._api.get_device_status.return_value = status
        coord._poll_status()

    def test_offline_camera_is_unavailable_and_motion_clears(self):
        coord = coordinator()
        with self.assertLogs(level="WARNING"):
            self.poll(coord, "notfound")
        self.assertFalse(coord.available)
        self.assertFalse(coord._motion_detected)
        with self.assertLogs(level="INFO"):
            self.poll(coord, "online")
        self.assertTrue(coord.available)

    def test_sleeping_battery_camera_stays_available(self):
        coord = coordinator()
        self.poll(coord, "dormancy")
        self.assertTrue(coord.available)
        self.assertTrue(coord._motion_detected)

    def test_failed_query_keeps_the_last_state(self):
        coord = coordinator()
        self.poll(coord, "unknown")
        self.assertTrue(coord.available)
        self.poll(coord, "offline")
        self.poll(coord, "unknown")
        self.assertFalse(coord.available)


if __name__ == "__main__":
    unittest.main()

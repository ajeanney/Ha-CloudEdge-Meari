"""Device online status: the IoT server's view of whether a camera is reachable (issue #88)."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from debug_tools.bootstrap import _bootstrap_integration_modules

MODULES = _bootstrap_integration_modules()
API = MODULES["api"]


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


if __name__ == "__main__":
    unittest.main()

"""Offline tests for capability parsing and the status poll interval option."""

from __future__ import annotations

import importlib
import unittest

from debug_tools.bootstrap import _bootstrap_integration_modules

_bootstrap_integration_modules()
IOT = importlib.import_module("custom_components.cloudplus.coordinator.iot")


class ParseCapabilitiesTests(unittest.TestCase):
    def test_top_level_version_is_included(self):
        caps = IOT.parse_capabilities({"capability": '{"ver":85,"caps":{"afq":90}}'})
        self.assertEqual(caps, {"afq": 90, "ver": 85})

    def test_inner_version_wins(self):
        caps = IOT.parse_capabilities({"capability": '{"ver":85,"caps":{"ver":22}}'})
        self.assertEqual(caps["ver"], 22)

    def test_flat_capabilities_are_unchanged(self):
        self.assertEqual(IOT.parse_capabilities({"capability": {"afq": 6}}), {"afq": 6})

    def test_invalid_capabilities_are_empty(self):
        self.assertEqual(IOT.parse_capabilities({"capability": "not json"}), {})


class PowerManagementTests(unittest.TestCase):
    def test_battery_or_power_management_flag(self):
        self.assertTrue(IOT.supports_power_management({"ver": 85, "bat": 1}, {}))
        self.assertTrue(IOT.supports_power_management({"ver": 85, "pwm": 1}, {}))
        self.assertFalse(IOT.supports_power_management({"ver": 85}, {"devTypeID": 4}))

    def test_old_capabilities_go_by_device_type(self):
        self.assertTrue(IOT.supports_power_management({"ver": 5}, {"devTypeID": "4"}))
        self.assertTrue(IOT.supports_power_management({}, {"devTypeID": 5}))
        self.assertFalse(IOT.supports_power_management({}, {"devTypeID": 6}))


class StatusPollIntervalTests(unittest.TestCase):
    def test_default_is_upstream_interval(self):
        self.assertEqual(IOT.status_poll_interval(None), 300.0)
        self.assertEqual(IOT.status_poll_interval({}), 300.0)

    def test_configured_value_is_used(self):
        self.assertEqual(IOT.status_poll_interval({"status_poll_interval": 60}), 60.0)

    def test_value_is_clamped(self):
        self.assertEqual(IOT.status_poll_interval({"status_poll_interval": 1}), 15.0)
        self.assertEqual(IOT.status_poll_interval({"status_poll_interval": 99999}), 3600.0)

    def test_garbage_falls_back_to_default(self):
        self.assertEqual(IOT.status_poll_interval({"status_poll_interval": "x"}), 300.0)


if __name__ == "__main__":
    unittest.main()

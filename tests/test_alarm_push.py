"""Offline tests for MQTT alarm-push classification."""

from __future__ import annotations

import importlib
import json
import unittest
from unittest.mock import Mock

from debug_tools.bootstrap import _bootstrap_integration_modules

_bootstrap_integration_modules()
EVENT = importlib.import_module("custom_components.cloudplus.motion_event")
MOTION = importlib.import_module("custom_components.cloudplus.coordinator.motion")


class AlarmPushTests(unittest.TestCase):
    # Synthetic copy of a real noise push: evt=1 is a flag, not PIR.
    PUSH = json.dumps(
        {
            "event": "alarm",
            "params": {
                "result": {
                    "evt": "1",
                    "msgid": "189",
                    "deviceID": "42",
                    "alert": "device:Camera has detected noise",
                }
            },
        }
    ).encode()

    def test_alarm_push_is_detected(self):
        self.assertTrue(EVENT.is_alarm_push(self.PUSH))
        self.assertFalse(EVENT.is_alarm_push(b'{"event": "app"}'))
        self.assertFalse(EVENT.is_alarm_push(b"not json"))
        self.assertFalse(EVENT.is_alarm_push(b"[]"))

    def test_doorbell_call_push_is_detected(self):
        for msgid in (111, "134"):
            push = {"event": "x", "params": {"result": {"msgid": msgid, "data": {}}}}
            self.assertTrue(EVENT.is_alarm_push(json.dumps(push).encode()))
            push["params"]["result"] = {"msg": {"msgid": msgid}}
            self.assertTrue(EVENT.is_alarm_push(json.dumps(push).encode()))
        other = {"params": {"result": {"msgid": 809}}}
        self.assertFalse(EVENT.is_alarm_push(json.dumps(other).encode()))

    def test_evt_flag_is_not_used_as_alarm_type(self):
        self.assertIsNone(EVENT.parse_motion_event(self.PUSH))

    def test_push_does_not_notify_with_a_guessed_type(self):
        listener = MOTION.MotionEventListener(Mock())
        on_motion, on_sound = Mock(), Mock()
        listener.register(42, "sn", on_motion, on_sound, Mock(), Mock())
        listener._handle_payload(self.PUSH, "mqtt")
        on_motion.assert_not_called()
        on_sound.assert_not_called()

    def test_explicit_type_in_a_push_is_still_used(self):
        push = json.dumps(
            {"event": "alarm", "params": {"eventType": 6, "deviceID": "42"}}
        ).encode()
        event = EVENT.parse_motion_event(push)
        self.assertEqual(event["evt_name"], "Noise")
        self.assertTrue(event["is_sound"])

    def test_evt_still_classifies_non_push_payloads(self):
        event = EVENT.parse_motion_event(b'{"deviceID": "42", "evt": 2}')
        self.assertEqual(event["evt_name"], "Motion")


if __name__ == "__main__":
    unittest.main()

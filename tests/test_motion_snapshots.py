"""Offline regression tests using the existing standalone integration loader."""

from __future__ import annotations

import hashlib
import importlib
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from debug_tools.bootstrap import _bootstrap_integration_modules

MODULES = _bootstrap_integration_modules()
MOTION = importlib.import_module("custom_components.cloudplus.coordinator.motion")
COORDINATOR = MODULES["coordinator"].CloudEdgeMeariCoordinator
# Synthetic protocol bytes; no camera captures, credentials or device identifiers.
JPEG = b"\xff\xd8\xff" + bytes(range(256)) * 8
SERIAL = "synthetic-camera"
IMAGE_URL = "https://example.invalid/alarm.jpgx3"


def obfuscate(data: bytes, serial: str = SERIAL) -> bytes:
    """Build a synthetic Meari payload including its unchanged suffix."""
    material = f"{serial}|{len(serial)}|meari.stream".encode()
    key = hashlib.md5(material, usedforsecurity=False).hexdigest().encode()
    return bytes(value ^ key[index % len(key)] for index, value in
                 enumerate(data[:1024])) + data[1024:]


class MotionSnapshotTests(unittest.TestCase):
    """Exercise parsing, camera routing and backward-compatible failures."""

    def setUp(self):
        self.enterContext(patch.object(MOTION, "EVENT_IMAGE_RETRY_DELAYS", (0, 0, 0)))
        self.api = Mock()
        self.api.download_snapshot.return_value = obfuscate(JPEG)
        self.listener = MOTION.MotionEventListener(self.api)
        self.received = Mock()
        self.other = Mock()
        self.sound = Mock()
        self.image = Mock()
        self.ring = Mock()
        self.listener.register(42, SERIAL, self.received, self.sound, self.image, self.ring)
        self.listener.register(43, "other-camera", self.other, Mock(), Mock(), Mock())

    def dispatch(self, **overrides):
        event = {"deviceID": "42", "eventType": 2, "imageUrl": IMAGE_URL}
        event.update(overrides)
        self.listener._handle_payload(json.dumps({"params": event}).encode(), "test")

    def test_plain_jpeg_is_unchanged(self):
        self.assertEqual(MOTION._decode_event_snapshot(JPEG, SERIAL), JPEG)

    def test_obfuscated_image_preserves_suffix(self):
        self.assertEqual(MOTION._decode_event_snapshot(obfuscate(JPEG), SERIAL), JPEG)

    def test_wrong_camera_and_invalid_data_are_rejected(self):
        for data, serial in [(obfuscate(JPEG), "wrong-camera"),
                             (b"", SERIAL), (b"invalid", SERIAL),
                             (obfuscate(JPEG), "")]:
            with self.subTest(serial=serial, size=len(data)):
                self.assertIsNone(MOTION._decode_event_snapshot(data, serial))

    def test_nested_url_and_invalid_scheme(self):
        self.assertEqual(MOTION._find_image_url(
            {"items": [{"data": {"picUrl": IMAGE_URL}}]}), IMAGE_URL)
        self.assertEqual(MOTION._find_image_url({"imageUrl": "file:///tmp/a"}), "")

    def test_event_photo_only_reaches_owning_camera(self):
        self.dispatch()
        self.received.assert_called_once_with("Motion", JPEG)
        self.other.assert_not_called()

    def test_serial_only_routing(self):
        self.dispatch(deviceID="", licenseID=SERIAL)
        self.received.assert_called_once_with("Motion", JPEG)
        self.other.assert_not_called()

    def test_missing_image_still_delivers_motion_without_extra_lookup(self):
        self.dispatch(imageUrl="")
        self.received.assert_called_once_with("Motion", None)
        self.api.download_snapshot.assert_not_called()
        self.api.get_device_events.assert_not_called()

    def test_failed_download_still_delivers_motion(self):
        self.api.download_snapshot.return_value = None
        with patch.object(MOTION.threading, "Thread"):
            self.dispatch()
        self.received.assert_called_once_with("Motion", None)

    def run_retries(self, downloads):
        """Dispatch an alarm whose picture isn't uploaded yet; run its retry inline."""
        self.api.download_snapshot.side_effect = downloads
        with patch.object(MOTION.threading, "Thread") as thread:
            self.dispatch()
            return thread.call_args.kwargs

    def test_late_upload_installs_event_image_without_retriggering_motion(self):
        retry = self.run_retries([None, None, obfuscate(JPEG)])
        self.received.assert_called_once_with("Motion", None)
        retry["target"](*retry["args"])
        self.image.assert_called_once_with(JPEG)
        self.received.assert_called_once()
        self.other.assert_not_called()

    def test_retry_gives_up_quietly(self):
        retry = self.run_retries([None] * 4)
        retry["target"](*retry["args"])
        self.assertEqual(self.api.download_snapshot.call_count, 4)
        self.image.assert_not_called()

    def test_newer_alarm_cancels_stale_retry(self):
        retry = self.run_retries([None, obfuscate(JPEG), obfuscate(JPEG)])
        self.dispatch()  # newer alarm with its own (downloaded) picture
        retry["target"](*retry["args"])
        self.image.assert_not_called()

    def test_invalid_image_still_delivers_motion(self):
        self.api.download_snapshot.return_value = b"invalid"
        self.dispatch()
        self.received.assert_called_once_with("Motion", None)

    def test_non_motion_does_not_download(self):
        self.dispatch(eventType=21)
        self.api.download_snapshot.assert_not_called()
        self.received.assert_not_called()
        self.sound.assert_not_called()

    def test_sound_alarms_reach_sound_callback_not_motion(self):
        self.dispatch(eventType=7)
        self.dispatch(eventType=6)
        self.assertEqual(
            [c.args for c in self.sound.call_args_list], [("Baby cry",), ("Noise",)]
        )
        self.received.assert_not_called()
        self.other.assert_not_called()
        self.api.download_snapshot.assert_not_called()

    def test_visitor_rings_once_from_event_log_only(self):
        visitor = {"deviceID": "42", "eventType": 3, "msgID": "old"}
        self.api.get_device_events.side_effect = (
            lambda device, _day: [visitor] if device == "42" else []
        )
        self.api.get_new_device_events.return_value = [
            {"deviceID": "42", "imageAlertType": "3", "devLocalTime": "20261216115200"}
        ]
        self.listener._poll_device_events()
        self.api.get_device_events.side_effect = (
            lambda device, _day: [visitor, dict(visitor, msgID="new")]
            if device == "42" else []
        )
        self.api.get_new_device_events.return_value = [
            {"deviceID": "42", "imageAlertType": "3", "devLocalTime": "20261216115300"}
        ]
        self.dispatch(eventType=3)  # an MQTT copy of the same press
        self.listener._poll_device_events()
        self.listener._poll_device_events()
        self.ring.assert_called_once_with()
        self.received.assert_not_called()
        self.sound.assert_not_called()

    def test_poll_startup_seeds_without_notifying_then_delivers_new_image(self):
        old = {"deviceID": "42", "eventType": 2, "msgID": "old", "imageUrl": IMAGE_URL}
        self.api.get_device_events.side_effect = lambda device, _day: [old] if device == "42" else []
        self.api.get_new_device_events.return_value = []
        self.listener._poll_device_events()
        self.received.assert_not_called()
        self.api.download_snapshot.assert_not_called()
        self.api.get_device_events.side_effect = (
            lambda device, _day: [old, dict(old, msgID="new")] if device == "42" else []
        )
        self.listener._poll_device_events()
        self.listener._poll_device_events()
        self.received.assert_called_once_with("Motion", JPEG)

    def test_camera_registering_after_first_poll_is_seeded_too(self):
        late = Mock()
        old = {"deviceID": "44", "eventType": 2, "msgID": "old44"}
        self.api.get_device_events.side_effect = lambda device, _day: [old] if device == "44" else []
        self.api.get_new_device_events.return_value = [
            {"deviceID": "44", "imageAlertType": "2", "devLocalTime": "20261108101010"}
        ]
        self.listener._poll_device_events()
        self.listener.register(44, "late-camera", late, Mock(), Mock(), Mock())
        self.listener._poll_device_events()
        self.listener._poll_device_events()
        late.assert_not_called()

    def test_failed_first_read_seeds_on_the_next_success(self):
        old = {"deviceID": "42", "eventType": 2, "msgID": "old"}
        self.api.get_device_events.side_effect = RuntimeError("1023")
        self.api.get_new_device_events.return_value = []
        self.listener._poll_device_events()
        self.api.get_device_events.side_effect = lambda device, _day: [old] if device == "42" else []
        self.listener._poll_device_events()
        self.received.assert_not_called()

    def test_day_rollover_does_not_refire_summary_rows(self):
        summary = {"deviceID": "42", "imageAlertType": "1", "devLocalTime": "20261108235000"}
        self.api.get_device_events.return_value = []
        self.api.get_new_device_events.return_value = [summary]
        with patch.object(MOTION.time, "strftime", return_value="20261108"):
            self.listener._poll_device_events()
        with patch.object(MOTION.time, "strftime", return_value="20261109"):
            self.listener._poll_device_events()
        self.received.assert_not_called()

    def test_trim_keeps_the_newest_ids(self):
        with patch.object(MOTION, "_SEEN_ALARM_CAP", 3):
            for event_id in "abcde":
                self.listener._remember_event("42", event_id)
            self.listener._trim_seen_events()
        self.assertEqual([k[1] for k in self.listener._seen_alarm_keys], ["c", "d", "e"])


class SnapshotCacheTests(unittest.TestCase):
    """Check event publication order and a conversion already in progress."""

    def setUp(self):
        self.coord = SimpleNamespace(
            _latest_image=None, _latest_image_source="", _latest_image_generation=0,
            _latest_image_updated_at=0.0, _motion_detected=False, _is_snap=False,
            _fire_update=Mock(), _set_motion=Mock(), _video_to_jpeg=Mock(return_value=JPEG),
            _snapshot_convert_lock=threading.Lock(),
        )
        self.coord._note_event_image = lambda image: COORDINATOR._note_event_image(
            self.coord, image
        )

    def test_event_image_is_available_when_motion_is_published(self):
        def check_image(*_args):
            self.assertEqual(self.coord._latest_image, JPEG)
            self.assertEqual(self.coord._latest_image_source, "event")
            self.assertGreater(self.coord._latest_image_updated_at, 0)
        self.coord._set_motion.side_effect = check_image
        COORDINATOR._note_motion(self.coord, "Motion", JPEG)
        self.coord._set_motion.assert_called_once_with(True, "Motion")
        self.assertEqual(self.coord._latest_image_generation, 1)

    def test_late_event_image_does_not_touch_motion(self):
        COORDINATOR._note_event_image(self.coord, JPEG)
        self.assertEqual(self.coord._latest_image_source, "event")
        self.assertEqual(self.coord._latest_image_generation, 1)
        self.coord._set_motion.assert_not_called()

    def test_missing_image_does_not_claim_new_freshness(self):
        COORDINATOR._note_motion(self.coord, "Motion")
        self.assertEqual(self.coord._latest_image_updated_at, 0)
        self.assertEqual(self.coord._latest_image_source, "")
        self.coord._set_motion.assert_called_once_with(True, "Motion")

    def test_inflight_video_conversion_cannot_replace_active_event_image(self):
        def convert(_codec, _payload):
            COORDINATOR._note_motion(self.coord, "Motion", b"event-photo")
            self.coord._motion_detected = True
            return JPEG
        self.coord._video_to_jpeg.side_effect = convert
        self.coord._snapshot_convert_lock.acquire()
        COORDINATOR._convert_snapshot(self.coord, "h264", b"frame")
        self.assertEqual(self.coord._latest_image, b"event-photo")
        self.assertEqual(self.coord._latest_image_source, "event")
        self.assertFalse(self.coord._snapshot_convert_lock.locked())

    def test_live_conversion_resumes_after_motion(self):
        self.coord._latest_image_source = "event"
        self.coord._snapshot_convert_lock.acquire()
        COORDINATOR._convert_snapshot(self.coord, "h264", b"frame")
        self.assertEqual(self.coord._latest_image, JPEG)
        self.assertEqual(self.coord._latest_image_source, "live")
        self.assertFalse(self.coord._snapshot_convert_lock.locked())


if __name__ == "__main__":
    unittest.main()

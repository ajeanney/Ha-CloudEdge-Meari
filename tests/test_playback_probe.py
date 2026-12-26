"""SD playback control state machine; no hardware, credentials or stored footage."""

from datetime import date, datetime
import struct
import unittest

from test_sd_query import query_module, sd, _response


def ack(sequence, subcommand):
    body = struct.pack("<III", subcommand, 0, 0)
    return struct.pack(">IIII32sI", 0x56565099, 1, sequence, 0x131B,
                       b"0" * 32, len(body)) + body


class PlaybackProbeTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.sent = []
        self.query = query_module.SdQuery(
            date(2030, 5, 25), by_month=False, http_password="synthetic",
            signer=lambda *_: "a" * 32, month_first=True,
            fallback_to_latest=True, playback=True, clock=lambda: self.now,
        )
        self.query.start(self.sent.append)

    def start_playback(self):
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response(["081500-081520", "090000-090020"], sequence=1))
        self.assertTrue(self.query.playback_active)
        self.assertFalse(self.query.done)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[2][8:16], struct.pack(">II", 2, 0x131A))
        self.assertEqual(self.sent[2][52:], sd.build_playback_start(
            datetime(2030, 5, 24, 9, 0)))

    def test_native_control_and_media(self):
        self.start_playback()
        self.query.feed(ack(9, 16))
        self.query.feed(ack(2, 1))
        self.assertFalse(self.query.diagnostics["playback_ack"])
        self.query.feed(ack(2, 16))
        self.assertTrue(self.query.diagnostics["playback_ack"])
        self.query.observe_playback_media(9, 5000, False)
        self.assertEqual(len(self.sent), 3)
        self.query.observe_playback_media(1, 2000, True)
        self.assertFalse(self.query.playback_active)
        self.assertFalse(self.query.done)
        self.assertEqual(self.sent[3][8:16], struct.pack(">II", 3, 0x131A))
        self.assertEqual(self.sent[3][52:], sd.build_playback_stop())
        self.query.stop_playback()
        self.assertEqual(len(self.sent), 4)
        self.query.feed(ack(3, 1))
        self.assertTrue(self.query.done)
        self.assertEqual(len(self.query.result()), 2)
        self.assertEqual(self.query.diagnostics["video_frames"], 10)
        self.assertTrue(self.query.diagnostics["stop_ack"])

    def test_timeout_stops_without_media(self):
        self.start_playback()
        self.now += 10.0
        self.query.expire()
        self.assertEqual(len(self.sent), 4)
        self.assertFalse(self.query.done)
        self.now += 0.75
        self.query.expire()
        self.assertTrue(self.query.done)
        self.assertEqual(self.query.diagnostics["video_frames"], 0)
        self.assertFalse(self.query.diagnostics["stop_ack"])

    def test_empty_day_never_starts(self):
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response([], sequence=1))
        self.assertTrue(self.query.done)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.query.diagnostics["playback"], "no_recordings")

    def test_rejected_day_never_starts(self):
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response([], sequence=1, code=500))
        self.assertTrue(self.query.done)
        self.assertEqual(len(self.sent), 2)

    def test_explicit_stop_idempotent(self):
        self.start_playback()
        self.query.stop_playback()
        self.query.stop_playback()
        self.assertEqual(len(self.sent), 4)
        self.assertTrue(self.query.diagnostics["stop_sent"])

    def test_no_media_after_stop(self):
        self.start_playback()
        self.query.stop_playback()
        self.query.observe_playback_media(100, 100000, True)
        self.assertEqual(self.query.diagnostics["video_frames"], 0)

    def test_stop_send_failure_is_terminal(self):
        self.start_playback()
        def bad_send(_):
            raise OSError("synthetic transport failure")
        self.query._send = bad_send
        self.query.stop_playback()
        self.assertTrue(self.query.done)
        self.assertEqual(self.query.diagnostics["playback"], "stop_failed")
        self.assertFalse(self.query.diagnostics["stop_sent"])


if __name__ == "__main__":
    unittest.main()

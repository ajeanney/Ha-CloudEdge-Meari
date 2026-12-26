"""Synthetic, offline SD search and playback protocol regression tests."""

from __future__ import annotations

import base64
from datetime import date, datetime, time, timezone
import importlib
import json
import struct
import unittest

from debug_tools.bootstrap import _bootstrap_integration_modules

_bootstrap_integration_modules()

sd = importlib.import_module("custom_components.cloudplus.p2p_streamer.sd_playback")
protocol = importlib.import_module("custom_components.cloudplus.p2p_streamer.protocol")


def _response(value: object, code: int = 200) -> bytes:
    return json.dumps({"http_code": code, "http_result": json.dumps(value)}).encode()


def _packet(command: int, sequence: int, body: bytes) -> bytes:
    return struct.pack(">IIII32sI", 0x56565099, 1, sequence, command, b"0" * 32, len(body)) + body


class SdPlaybackTests(unittest.TestCase):
    def test_month_request_exact_wire_format(self):
        packet = sd.build_sd_search_request(
            date(2030, 2, 1), by_month=True, password="dummy"
        )
        expected_body = (
            b'{"action":"POST","rec_type":0,"videoid":0,"month":"203002",'
            rb'"deviceurl":"http:\/\/127.0.0.1\/devices\/record\/search_by_month"}'
        )
        headers, body = packet.split(b"\r\n\r\n")
        self.assertEqual(body, expected_body)
        self.assertEqual(headers, b"\r\n".join([
            b"POST /devices/record/search_by_month HTTP/1.0",
            b"Host: 127.0.0.1",
            b"User-Agent: Awesome HTTP Client",
            b"Content-Type: text/plain, charset=us-ascii",
            b"Connection: close",
            b"Authorization: Basic " + base64.b64encode(b"admin:dummy"),
            f"Content-Length: {len(expected_body)}".encode(),
        ]))

    def test_day_request_exact_wire_format(self):
        packet = sd.build_sd_search_request(
            date(2030, 2, 9), by_month=False, password="dummy"
        )
        headers, body = packet.split(b"\r\n\r\n")
        self.assertTrue(headers.startswith(b"POST /devices/record/search_by_day HTTP/1.0\r\n"))
        self.assertEqual(body, (
            b'{"action":"POST","rec_type":0,"videoid":0,"version":1,"day":"20300209",'
            rb'"deviceurl":"http:\/\/127.0.0.1\/devices\/record\/search_by_day"}'
        ))

    def test_request_invalid_password(self):
        for password in ("", "foo\nbar", "ä"):
            with self.subTest(password=password), self.assertRaises(ValueError):
                sd.build_sd_search_request(date(2030, 1, 1), by_month=True, password=password)

    def test_vvp_request_dynamic_length_and_signer_arguments(self):
        body = b"abc"
        observed = []

        def signer(seq, cmd, length):
            observed.append((seq, cmd, length))
            return "a" * 32

        packet = sd.build_sd_vvp_packet(sd.VVP_SD_HTTP_REQUEST, 9, body, signer)
        self.assertEqual(observed, [(9, 0x8000, 3)])
        self.assertEqual(packet, struct.pack(">IIII32sI", 0x56565099, 1, 9, 0x8000, b"a" * 32, 3) + body)

    def test_existing_signer_can_be_used_without_changing_live_protocol(self):
        def signer(seq, cmd, length):
            return protocol.build_vvp_auth_md5("synthetic-key", seq, cmd, length, "synthetic-id")

        body = sd.build_playback_stop()
        packet = sd.build_sd_vvp_packet(sd.VVP_SD_PLAYBACK, 4, body, signer)
        self.assertEqual(packet[16:48].decode(), signer(4, 0x131A, 24))
        self.assertEqual(len(packet), 76)

    def test_reject_invalid_request(self):
        for command, seq, body, auth in [
            (0x1234, 0, b"x", "a" * 32),
            (0x8000, -1, b"x", "a" * 32),
            (0x8000, 0, b"x", "not-a-digest"),
            (0x131A, 0, b"x", "a" * 32),
        ]:
            with self.subTest(command=command, seq=seq), self.assertRaises(ValueError):
                sd.build_sd_vvp_packet(command, seq, body, lambda *_: auth)

    def test_response_correlates_sequence_and_command(self):
        body = _response([])
        packet = _packet(sd.VVP_SD_HTTP_RESPONSE, 5, body)
        self.assertEqual(sd.parse_sd_vvp_response(packet, sd.VVP_SD_HTTP_RESPONSE, 5), body)
        for candidate, cmd, seq in [
            (packet, sd.VVP_SD_HTTP_RESPONSE, 6),
            (packet, sd.VVP_SD_PLAYBACK_ACK, 5),
            (packet[:-1], sd.VVP_SD_HTTP_RESPONSE, 5),
            (packet + b"x", sd.VVP_SD_HTTP_RESPONSE, 5),
            (packet[:20], sd.VVP_SD_HTTP_RESPONSE, 5),
            (b"\x00" + packet[1:], sd.VVP_SD_HTTP_RESPONSE, 5),
        ]:
            with self.subTest(seq=seq, cmd=cmd), self.assertRaises(ValueError):
                sd.parse_sd_vvp_response(candidate, cmd, seq)

    def test_month_flags_padded_leap_and_non_leap(self):
        for year in (2030, 2032):
            days = 29 if year == 2032 else 28
            flags = [1] + [0] * (days - 2) + [1]
            for padded in (flags, flags + [0] * (31 - days)):
                self.assertEqual(
                    sd.parse_sd_month(_response(padded), date(year, 2, 10)),
                    (date(year, 2, 1), date(year, 2, days)),
                )

    def test_month_empty_and_invalid_flags(self):
        self.assertEqual(sd.parse_sd_month(_response([0] * 31), date(2030, 1, 1)), ())
        for flags in ([1], [True] * 31, [2] * 31, [0] * 30 + [1]):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                sd.parse_sd_month(_response(flags), date(2030, 2, 1))

    def test_day_intervals_and_empty(self):
        self.assertEqual(sd.parse_sd_day(_response([])), ())
        self.assertEqual(
            sd.parse_sd_day(_response(["081500-081520", "235955-000010"])),
            (sd.RecordingInterval(time(8, 15), time(8, 15, 20)),
             sd.RecordingInterval(time(23, 59, 55), time(0, 0, 10))),
        )

    def test_day_invalid_envelopes_and_intervals(self):
        for body in (
            b"not-json", b"[]", b'{"http_code":200,"http_result":[]}',
            _response([], 401), _response({"not": "list"}), _response([42]),
            _response(["246000-120000"]), _response(["1200-1300"]),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                sd.parse_sd_day(body)

    def test_playback_start_matches_layout(self):
        body = sd.build_playback_start(datetime(2030, 2, 9, 8, 15, 20))
        self.assertEqual(body.hex(), "000000001000000000000000ee07020900080f1401020000")
        with self.assertRaises(ValueError):
            sd.build_playback_start(datetime(2030, 2, 9, tzinfo=timezone.utc))

    def test_playback_stop_matches_layout(self):
        self.assertEqual(
            sd.build_playback_stop().hex(),
            "000000000100000000000000000000000000000000000000",
        )

    def test_playback_ack_does_not_infer_status(self):
        body = struct.pack("<III", 16, 5, 6)
        self.assertEqual(sd.parse_playback_ack(body, 16), (5, 6))
        with self.assertRaises(ValueError):
            sd.parse_playback_ack(body, 1)
        with self.assertRaises(ValueError):
            sd.parse_playback_ack(body[:-1], 16)

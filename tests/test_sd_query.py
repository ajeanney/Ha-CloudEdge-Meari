"""One-shot SD enumeration using actual IVA/KCP framing and synthetic peers."""

from __future__ import annotations

import base64
from datetime import date, time
import hashlib
import importlib
import json
import struct
import unittest

from debug_tools.bootstrap import _bootstrap_integration_modules

_bootstrap_integration_modules()
query_module = importlib.import_module("custom_components.cloudplus.p2p_streamer.sd_query")
sd = importlib.import_module("custom_components.cloudplus.p2p_streamer.sd_playback")
kcp_module = importlib.import_module("custom_components.cloudplus.kcp_tunnel")


def _response(value, *, sequence=0, code=200, command=0x8001):
    body = json.dumps({"http_code": code, "http_result": json.dumps(value)}).encode()
    return struct.pack(">IIII32sI", 0x56565099, 1, sequence, command, b"0" * 32, len(body)) + body


class SdQueryTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.outbound = []

    def make_query(self, by_month=False):
        return query_module.SdQuery(
            date(2030, 5, 1),
            by_month=by_month,
            http_password="synthetic",
            signer=lambda *_: "a" * 32,
            timeout_s=5.0,
            clock=lambda: self.now,
        )

    def test_verified_cooau_authentication_synthetic(self):
        # Independent calculation using invented credentials, not capture data.
        key = "1234567890abcdef" * 2
        serial = "ABCD12345"
        query = query_module.SdQuery.from_cooau_device(
            date(2030, 5, 1), {"hostKey": key, "snNum": serial}
        )
        query.start(self.outbound.append)
        packet = self.outbound[0]
        body = packet[52:]
        expected = hashlib.md5(
            f"admin|{key[:16]}|{0x56565099}|0|{0x8000}|{len(body)}|"
            f"meari.p2p.ppcs|00000000000{serial}".encode()
        ).hexdigest().encode()
        self.assertEqual(packet[16:48], expected)
        self.assertIn(b"Authorization: Basic " + base64.b64encode(
            f"admin:{key}".encode()
        ) + b"\r\n", body)

    def test_unverified_credential_shape_is_rejected(self):
        for key in ("", "a" * 16, "a" * 33, " " * 32, "ä" * 32):
            with self.subTest(key_length=len(key)), self.assertRaises(ValueError):
                query_module.SdQuery.from_cooau_device(
                    date(2030, 5, 1), {"hostKey": key, "snNum": "ABCD12345"}
                )
        with self.assertRaises(ValueError):
            query_module.SdQuery.from_cooau_device(
                date(2030, 5, 1), {"hostKey": "a" * 32}
            )

    def test_roundtrip_actual_kcp_two_simulated_peers(self):
        query = self.make_query()
        client = kcp_module.KcpTunnel(self.outbound.append)
        camera_outbound = []
        camera = kcp_module.KcpTunnel(camera_outbound.append)
        # Native startup: IVA handshake then a single HTTP query, not live start.
        client.send_handshake(kcp_module.IVA_MODE_P2P)
        query.start(client.send_iva_data)
        self.assertEqual(len(self.outbound), 2)
        handshake = camera.process_input(self.outbound[0])
        self.assertEqual(handshake[0], "handshake")
        kind, payload = camera.process_input(self.outbound[1])
        self.assertEqual(kind, "data")
        self.assertEqual(struct.unpack_from(">I", payload, 12)[0], 0x8000)
        self.assertIn(b"search_by_day", payload)
        # Response large enough to force fragmentation. Test out-of-order
        # delivery after the transport has established the initial sequence.
        camera.send_handshake(kcp_module.IVA_MODE_P2P)
        reply = _response(["081500-081520"] * 100)
        camera.send_iva_data(reply)
        self.assertGreater(len(camera_outbound), 2)
        client.process_input(camera_outbound[0])
        for datagram in reversed(camera_outbound[1:]):
            result = client.process_input(datagram)
            if result and result[0] == "data":
                query.feed(result[1])
        self.assertEqual(query.result(), (sd.RecordingInterval(time(8,15),time(8,15,20)),)*100)
        self.assertTrue(query.done)
        self.assertEqual(len(self.outbound), 2)  # no control retry or playback start

    def test_accepts_empty_day_as_success(self):
        query = self.make_query()
        query.start(self.outbound.append)
        self.assertTrue(query.feed(_response([])))
        self.assertEqual(query.result(), ())

    def test_month_result(self):
        query = self.make_query(by_month=True)
        query.start(self.outbound.append)
        query.feed(_response([1] + [0]*30))
        self.assertEqual(query.result(), (date(2030,5,1),))

    def test_ignore_unrelated_and_duplicate_responses(self):
        query = self.make_query()
        query.start(self.outbound.append)
        self.assertFalse(query.feed(_response([], sequence=1)))
        self.assertFalse(query.feed(_response([], command=0x131b)))
        self.assertFalse(query.feed(b"unrelated video"))
        self.assertFalse(query.done)
        self.assertTrue(query.feed(_response([])))
        self.assertFalse(query.feed(_response(["081500-081520"])))
        self.assertEqual(query.result(), ())

    def test_timeout_and_late_packet(self):
        query = self.make_query()
        query.start(self.outbound.append)
        self.now += 5.0
        query.expire()
        self.assertTrue(query.done)
        self.assertFalse(query.feed(_response([])))
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            query.result()
        self.assertEqual(len(self.outbound), 1)

    def test_rejected_response_fails_without_exposing_payload(self):
        query = self.make_query()
        query.start(self.outbound.append)
        self.assertTrue(query.feed(_response("synthetic-secret", code=401)))
        with self.assertRaisesRegex(RuntimeError, "^Invalid or rejected SD response$"):
            query.result()

    def test_malformed_matching_response_is_terminal(self):
        query = self.make_query()
        query.start(self.outbound.append)
        self.assertTrue(query.feed(_response([])[:-1]))
        self.assertTrue(query.done)
        with self.assertRaises(RuntimeError):
            query.result()

    def test_cancelled_before_start_never_sends(self):
        query = self.make_query()
        query.fail("Cancelled")
        with self.assertRaises(RuntimeError):
            query.start(self.outbound.append)
        self.assertEqual(self.outbound, [])

    def test_send_error_no_retry(self):
        query = self.make_query()

        def fail(_):
            raise OSError("private transport detail")

        query.start(fail)
        self.assertTrue(query.started)
        with self.assertRaisesRegex(RuntimeError, "^SD request could not be sent$"):
            query.result()
        with self.assertRaises(RuntimeError):
            query.start(self.outbound.append)

"""Tests of the local backend: ONVIF and RTSP, on a simulated camera."""

from __future__ import annotations

import os
import random
import shutil
import struct
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

import relay.local_backend as local_backend
import relay.recorder as recorder_module
from conftest import BASE_URL, Phone, make_settings, new_phone, wait_until
from fake_camera import FakeCamera, access_units
from relay.app import create_app
from relay.onvif import OnvifError, motion_state, parse_answer, safe_path, safe_token
from relay.rtsp import H264Depacketizer, H265Depacketizer, parse_rtp, parse_sdp

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
PASSWORD = "local-pass"


@pytest.fixture
def camera() -> Iterator[FakeCamera]:
    fake = FakeCamera(PASSWORD).start()
    yield fake
    fake.stop()


def local_app(tmp_path: Path, camera: FakeCamera, monkeypatch: Any, password: str = PASSWORD) -> Any:
    # The simulated camera lives on the loopback address, which a real one never does.
    monkeypatch.setattr(local_backend, "is_home_address", lambda host: host == "127.0.0.1")
    settings = make_settings(
        tmp_path, RELAY_BACKEND="onvif", RELAY_ONVIF_HOST="127.0.0.1",
        RELAY_ONVIF_PORT=str(camera.onvif_port), RELAY_ONVIF_PASSWORD=password,
    )
    return create_app(settings)


@pytest.fixture
def app(tmp_path: Path, camera: FakeCamera, monkeypatch: Any) -> Any:
    return local_app(tmp_path, camera, monkeypatch)


@pytest.fixture
def client(app: Any) -> Iterator[Any]:
    with TestClient(app, base_url=BASE_URL) as test_client:
        assert wait_until(lambda: app.state.relay.backend_ready)
        yield test_client


@pytest.fixture
def relay(app: Any, client: Any) -> Any:
    return app.state.relay


@pytest.fixture
def phone(relay: Any, client: Any) -> Phone:
    return new_phone(relay, client)


@pytest.fixture
def camera_id(relay: Any, client: Any, phone: Phone) -> str:
    available = client.get("/v1/cameras/available", headers=phone.headers).json()["cameras"]
    assert [c["serial"] for c in available] == ["128565198"]
    chosen = available[0]["id"]
    assert client.post("/v1/cameras", json={"camera_id": chosen}, headers=phone.headers).status_code == 201
    return chosen


# --- through the API ----------------------------------------------------------


def test_the_camera_is_found_locally_with_what_it_can_do(client: Any, phone: Phone, camera_id: str) -> None:
    def status() -> str:
        return client.get(f"/v1/cameras/{camera_id}", headers=phone.headers).json()["status"]

    assert wait_until(lambda: status() == "connected", 10)
    body = client.get(f"/v1/cameras/{camera_id}", headers=phone.headers).json()
    caps = body["capabilities"]
    assert body["model"] == "Sim B17T" and body["firmware"] == "sim-1"
    assert caps["ptz"] and caps["positions"] and caps["restart"] and caps["live"]
    assert caps["qualities"] == ["qhd", "sd"] and caps["detection_types"] == ["any_motion"]
    assert not (caps["siren"] or caps["light"] or caps["warning"] or caps["wifi_setup"] or caps["factory_reset"])


def test_live_video_comes_from_the_local_stream(
    relay: Any, client: Any, phone: Phone, camera_id: str, camera: FakeCamera
) -> None:
    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    playlist = client.get(live["hls_url"])
    assert playlist.status_code == 200 and "#EXTM3U" in playlist.text
    init = client.get(live["hls_url"].rsplit("/", 1)[0] + "/init.mp4")
    assert init.status_code == 200 and b"ftyp" in init.content[:32]
    with client.stream("GET", live["ts_url"]) as stream:
        assert next(stream.iter_bytes())[0] == 0x47
    assert camera.viewers == 1  # two consumers, one connection to the camera
    assert client.delete(f"/v1/cameras/{camera_id}/live/{live['session_id']}", headers=phone.headers).status_code == 204
    assert wait_until(lambda: camera.viewers == 0, 10)  # nobody watches: the camera is left alone


def test_quality_switches_profile(client: Any, phone: Phone, camera_id: str) -> None:
    url = f"/v1/cameras/{camera_id}/live/quality"
    assert client.put(url, json={"quality": "sd"}, headers=phone.headers).status_code == 204
    assert client.get(f"/v1/cameras/{camera_id}", headers=phone.headers).json()["state"]["quality"] == "sd"
    assert client.put(url, json={"quality": "hd"}, headers=phone.headers).json() == {"error": "quality_not_supported"}


def test_movement_and_saved_positions_are_local(
    client: Any, phone: Phone, camera_id: str, camera: FakeCamera
) -> None:
    h = phone.headers
    base = f"/v1/cameras/{camera_id}"
    assert client.post(f"{base}/ptz", json={"direction": "left", "duration_ms": 100}, headers=h).status_code == 204
    assert client.post(f"{base}/ptz", json={"direction": "up", "duration_ms": 100}, headers=h).status_code == 204
    assert camera.moves == [(-0.5, 0.0), (0.0, 0.5)]
    assert wait_until(lambda: camera.stops >= 2, 5)  # each move stops by itself
    assert client.post(f"{base}/positions/2/goto", headers=h).status_code == 404
    assert client.put(f"{base}/positions/2", json={"name": "Porte"}, headers=h).json() == {"slot": 2, "name": "Porte"}
    assert camera.presets == {"PRESET_0": "eyesedge-2"}
    assert client.put(f"{base}/positions/2", json={"name": "Porte d'entrée"}, headers=h).status_code == 200
    assert list(camera.presets) == ["PRESET_0"]  # saved again in the same slot, not duplicated
    assert client.post(f"{base}/positions/2/goto", headers=h).status_code == 204
    assert camera.gotos == ["PRESET_0"]
    assert client.delete(f"{base}/positions/2", headers=h).status_code == 204
    assert camera.presets == {}


def test_local_motion_becomes_a_sealed_clip(
    relay: Any, client: Any, phone: Phone, camera_id: str, camera: FakeCamera, monkeypatch: Any
) -> None:
    monkeypatch.setattr(recorder_module, "CLIP_LENGTHS", (2, 30, 60))
    relay.store.update_camera_settings(camera_id, {"clip_length": 2})
    camera.motion = True
    assert wait_until(lambda: relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5), 40)
    camera.motion = False
    clip = client.get("/v1/clips", headers=phone.headers).json()["clips"][0]
    assert clip["type"] == "any_motion" and clip["serial"] == "128565198"
    sealed = client.get(f"/v1/clips/{clip['id']}/content", headers=phone.headers).content
    assert phone.open_clip(clip, sealed)[4:8] == b"ftyp"


def test_restart_is_local_and_announced(client: Any, phone: Phone, camera_id: str, camera: FakeCamera) -> None:
    h = phone.headers
    assert wait_until(lambda: client.get(f"/v1/cameras/{camera_id}", headers=h).json()["status"] == "connected", 10)
    cursor = client.get("/v1/events", headers=h).json()["next"]
    assert client.post(f"/v1/cameras/{camera_id}/restart", headers=h).status_code == 202
    assert camera.reboots == 1
    kinds = [(e["kind"], e["payload"].get("status")) for e in client.get(f"/v1/events?after={cursor}", headers=h).json()["events"]]
    assert ("camera.status", "disconnected") in kinds


def test_what_only_the_vendor_cloud_offers_is_declared_absent(client: Any, phone: Phone, camera_id: str) -> None:
    h = phone.headers
    base = f"/v1/cameras/{camera_id}"
    for path, body, code in (
        ("/siren", {"on": True}, "siren_not_supported"), ("/light", {"on": True}, "light_not_supported"),
        ("/warning", None, "warning_not_supported"), ("/wifi/scan", None, "wifi_setup_not_supported"),
    ):
        response = client.post(base + path, json=body, headers=h) if body else client.post(base + path, headers=h)
        assert response.status_code == 501 and response.json() == {"error": code}
    refused = client.patch(f"{base}/settings", json={"detection_type": "person"}, headers=h)
    assert refused.status_code == 501
    assert client.patch(f"{base}/settings", json={"detection_enabled": False}, headers=h).status_code == 200


def test_a_camera_that_disappears_is_reported(client: Any, phone: Phone, camera_id: str, camera: FakeCamera) -> None:
    h = phone.headers
    assert wait_until(lambda: client.get(f"/v1/cameras/{camera_id}", headers=h).json()["status"] == "connected", 10)
    camera.stop()
    assert wait_until(lambda: client.get(f"/v1/cameras/{camera_id}", headers=h).json()["status"] == "disconnected", 40)
    response = client.post(f"/v1/cameras/{camera_id}/ptz", json={"direction": "left"}, headers=h)
    assert response.status_code == 503 and response.json() == {"error": "camera_offline"}


# --- security -----------------------------------------------------------------


def test_a_wrong_camera_password_gets_nowhere(tmp_path: Path, camera: FakeCamera, monkeypatch: Any) -> None:
    app = local_app(tmp_path, camera, monkeypatch, password="not-the-password")
    with TestClient(app, base_url=BASE_URL) as client:
        time.sleep(1.5)
        relay = app.state.relay
        assert relay.backend_ready is False and camera.viewers == 0
        phone = new_phone(relay, client)
        assert client.get("/v1/cameras/available", headers=phone.headers).json()["cameras"] == []


def test_an_address_handed_out_by_the_camera_is_never_followed(
    client: Any, phone: Phone, camera_id: str, camera: FakeCamera
) -> None:
    camera.stream_host = "203.0.113.9"  # a compromised camera points the relay elsewhere
    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    assert client.get(live["hls_url"]).status_code == 200  # the relay kept talking to the configured host
    assert camera.viewers == 1


def test_the_camera_password_is_in_no_process_argument(
    client: Any, phone: Phone, camera_id: str, camera: FakeCamera
) -> None:
    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    assert client.get(live["hls_url"]).status_code == 200
    children = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
    assert len(children) >= 2  # the muxer and the HLS writer at least
    arguments = subprocess.run(["ps", "-o", "args=", "-p", ",".join(children)], capture_output=True, text=True).stdout
    assert "ffmpeg" in arguments and PASSWORD not in arguments and "rtsp://" not in arguments


def test_only_private_addresses_are_accepted_for_a_camera() -> None:
    accepted = [h for h in ("192.168.1.50", "10.0.0.8", "172.16.4.2") if local_backend.is_home_address(h)]
    refused = [h for h in ("8.8.8.8", "127.0.0.1", "169.254.169.254", "example.com", "", "::1", "0.0.0.0",
                           "192.168.1.1.evil.example", "100.64.0.1", "224.0.0.1", "255.255.255.255")
               if local_backend.is_home_address(h)]
    assert len(accepted) == 3 and refused == []


@pytest.mark.parametrize(
    "address",
    ["http://x/../../etc/passwd", "http://x/a b", "http://x/" + "a" * 300, "http://x/a\r\nHost: evil",
     "http://x/a<script>", "javascript:alert(1)", "http://[bad/", "http://x/a/../b"],
)
def test_hostile_addresses_from_the_camera_are_refused(address: str) -> None:
    with pytest.raises(OnvifError):
        safe_path(address)


def test_camera_addresses_only_lend_their_path() -> None:
    assert safe_path("http://203.0.113.9:8000/event_service/Subscriber0") == "/event_service/Subscriber0"
    assert safe_path("rtsp://203.0.113.9:8554/Streaming/Channels/101?a=1&amp;b=2") == "/Streaming/Channels/101?a=1&b=2"
    assert safe_token("PRESET_0") == "PRESET_0"
    for token in ("", "a b", "x</PresetToken>", "a" * 65, "é"):
        with pytest.raises(OnvifError):
            safe_token(token)


def test_xml_bombs_and_oversized_answers_are_refused() -> None:
    bomb = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;">]><l>&b;</l>'
    for raw in (bomb, b"<!ENTITY x SYSTEM 'file:///etc/passwd'><a/>", b"<a>" + b"x" * (1024 * 1024 + 1), b"not xml", b""):
        with pytest.raises(OnvifError):
            parse_answer(raw)
    assert parse_answer(b"<a><b>ok</b></a>").tag == "a"


def test_motion_events_are_read_strictly() -> None:
    assert motion_state({"topic": "tns1:VideoSource/MotionAlarm", "data": {"State": "true"}}) is True
    assert motion_state({"topic": "tns1:RuleEngine/CellMotionDetector/Motion", "data": {"IsMotion": "false"}}) is False
    assert motion_state({"topic": "tns1:Device/Trigger/Relay", "data": {"State": "true"}}) is None
    assert motion_state({"topic": "tns1:VideoSource/MotionAlarm", "data": {"State": "maybe"}}) is None
    assert motion_state({}) is None


# --- the stream parsers -------------------------------------------------------


def _rtp(payload: bytes, marker: bool, stamp: int) -> bytes:
    return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, 1, stamp, 1) + payload


def test_fragmented_and_aggregated_video_is_rebuilt_exactly() -> None:
    key = next(u for u in access_units() if any(n[0] & 0x1F == 5 for n in u))
    big = max(key, key=len)
    assert len(big) > 1200
    unpacker = H264Depacketizer({})
    out = []
    small = [n for n in key if n is not big]
    stap = bytes([24]) + b"".join(struct.pack("!H", len(n)) + n for n in small)
    out += unpacker.feed(stap, False, 9000)
    chunks = [big[i:i + 900] for i in range(1, len(big), 900)]
    for index, chunk in enumerate(chunks):
        flags = (0x80 if index == 0 else 0) | (0x40 if index == len(chunks) - 1 else 0)
        out += unpacker.feed(bytes([(big[0] & 0xE0) | 28, flags | (big[0] & 0x1F)]) + chunk, index == len(chunks) - 1, 9000)
    assert len(out) == 1
    frame, stamp, is_key = out[0]
    assert stamp == 9000 and is_key is True
    assert frame == b"".join(b"\x00\x00\x00\x01" + n for n in [*small, big])


def test_a_frame_ends_when_the_timestamp_changes_even_without_marker() -> None:
    unpacker = H264Depacketizer({"sprop-parameter-sets": "Z0IAHg==,aM4="})
    assert unpacker.feed(b"\x41aaaa", False, 100) == []
    done = unpacker.feed(b"\x65bbbb", False, 200)
    assert done == [(b"\x00\x00\x00\x01\x41aaaa", 100, False)]
    key = unpacker.feed(b"\x41cccc", False, 300)
    assert key[0][2] is True and key[0][0].startswith(b"\x00\x00\x00\x01\x67")  # parameter sets put back in front


def test_a_fragment_without_its_beginning_is_dropped() -> None:
    unpacker = H264Depacketizer({})
    assert unpacker.feed(bytes([0x7C, 0x05]) + b"tail", True, 1) == []
    hevc = H265Depacketizer({})
    assert hevc.feed(bytes([49 << 1, 1, 0x13]) + b"tail", True, 1) == []
    assert hevc.feed(bytes([19 << 1, 1]) + b"idr", True, 2)[0][2] is True


def test_malformed_rtp_and_sdp_are_handled() -> None:
    assert parse_rtp(b"") is None and parse_rtp(b"\x00" * 12) is None
    assert parse_rtp(b"\x90" + b"\x00" * 11) is None  # extension flag with no extension
    assert parse_rtp(_rtp(b"abc", True, 7)) == (96, True, 7, b"abc")
    padded = bytearray(_rtp(b"abc\x00\x02", False, 7))
    padded[0] |= 0x20
    assert parse_rtp(bytes(padded)) == (96, False, 7, b"abc")
    tracks = parse_sdp("m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=fmtp:96 a=1;sprop-parameter-sets=QQ==\r\n"
                       "a=control:trackID=0\r\nm=audio 0 RTP/AVP 0\r\nm=application 0 RTP/AVP x\r\na=control:evil\r\n")
    assert [(t.kind, t.codec, t.control) for t in tracks] == [("video", "H264", "trackID=0"), ("audio", "PCMU", "")]
    assert parse_sdp("garbage\r\nm=\r\na=rtpmap:zz") == []


def test_stream_parsers_survive_random_input() -> None:
    rng = random.Random(27112026)
    for _ in range(20000):
        blob = rng.randbytes(rng.choice((0, 1, 2, 3, 12, 13, 20, 60, 1400)))
        parse_rtp(blob)
        for unpacker in (H264Depacketizer({}), H265Depacketizer({})):
            unpacker.feed(blob, rng.random() < 0.5, rng.randrange(1 << 32))
            unpacker.feed(blob[::-1], True, rng.randrange(1 << 32))
        parse_sdp(blob.decode("latin-1"))
        try:
            parse_answer(blob)
        except OnvifError:
            pass

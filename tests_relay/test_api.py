"""Functional tests of the API, on the simulated camera."""

from __future__ import annotations

import shutil
import time
from typing import Any, get_args

import pytest

import relay.recorder as recorder_module
from conftest import Phone, new_phone, wait_until
from relay import schemas
from relay.events import build_push_payload

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def serial_of(relay: Any, camera_id: str) -> str:
    return relay.store.camera(camera_id)["serial"]


def test_health_says_only_ok(client: Any) -> None:
    response = client.get("/v1/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_pair_login_and_list_devices(relay: Any, client: Any) -> None:
    phone = new_phone(relay, client, "iPhone du salon")
    devices = client.get("/v1/devices", headers=phone.headers).json()["devices"]
    assert [d["name"] for d in devices] == ["iPhone du salon"]
    assert devices[0]["current"] is True


def test_add_list_and_remove_camera(relay: Any, client: Any, phone: Phone) -> None:
    assert client.get("/v1/cameras", headers=phone.headers).json()["cameras"] == []
    available = client.get("/v1/cameras/available", headers=phone.headers).json()["cameras"]
    assert {c["serial"] for c in available} == {"128565198", "128565207"}
    chosen = available[0]["id"]
    added = client.post("/v1/cameras", json={"camera_id": chosen}, headers=phone.headers)
    assert added.status_code == 201
    body = added.json()
    assert body["status"] == "connected"
    assert body["capabilities"]["siren"] is True
    assert body["capabilities"]["talk"] is False
    assert body["capabilities"]["detection_types"] == ["person", "animal", "any_motion"]
    assert len(client.get("/v1/cameras", headers=phone.headers).json()["cameras"]) == 1
    assert client.delete(f"/v1/cameras/{chosen}", headers=phone.headers).status_code == 204
    assert client.get(f"/v1/cameras/{chosen}", headers=phone.headers).status_code == 404


def test_commands_reach_the_camera(relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any) -> None:
    h = phone.headers
    base = f"/v1/cameras/{camera_id}"
    assert client.post(f"{base}/siren", json={"on": True}, headers=h).status_code == 204
    assert client.get(base, headers=h).json()["state"]["siren_on"] is True
    assert client.post(f"{base}/siren", json={"on": False}, headers=h).status_code == 204
    assert client.post(f"{base}/light", json={"on": True}, headers=h).status_code == 204
    assert client.get(base, headers=h).json()["state"]["light_on"] is True
    assert client.post(f"{base}/warning", headers=h).status_code == 204
    assert client.post(f"{base}/ptz", json={"direction": "left", "duration_ms": 100}, headers=h).status_code == 204
    assert client.post(f"{base}/ptz/stop", headers=h).status_code == 204
    commands = backend.commands(serial_of(relay, camera_id))
    assert commands[:5] == ["siren:1", "siren:0", "light:1", "warning", "ptz:left"]
    assert "ptz:stop" in commands


def test_positions(relay: Any, client: Any, phone: Phone, camera_id: str) -> None:
    h = phone.headers
    base = f"/v1/cameras/{camera_id}/positions"
    assert client.get(base, headers=h).json() == {"positions": [], "max_positions": 6}
    assert client.post(f"{base}/1/goto", headers=h).status_code == 404
    saved = client.put(f"{base}/1", json={"name": "Porte"}, headers=h)
    assert saved.json() == {"slot": 1, "name": "Porte"}
    assert client.post(f"{base}/1/goto", headers=h).status_code == 204
    assert client.put(f"{base}/9", json={"name": "Trop"}, headers=h).status_code == 400
    assert client.delete(f"{base}/1", headers=h).status_code == 204
    assert client.get(base, headers=h).json()["positions"] == []


def test_talk_is_declared_unavailable(client: Any, phone: Phone, camera_id: str) -> None:
    response = client.post(f"/v1/cameras/{camera_id}/talk", headers=phone.headers)
    assert response.status_code == 501
    assert response.json() == {"error": "talk_not_supported"}


def test_settings_round_trip(relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any) -> None:
    h = phone.headers
    url = f"/v1/cameras/{camera_id}/settings"
    assert client.get(url, headers=h).json() == {
        "detection_enabled": True, "detection_type": "any_motion",
        "clip_length_seconds": 30, "auto_siren": False,
    }
    patched = client.patch(
        url, headers=h,
        json={"detection_type": "person", "clip_length_seconds": 60, "auto_siren": True},
    )
    assert patched.status_code == 200
    assert patched.json() == {
        "detection_enabled": True, "detection_type": "person",
        "clip_length_seconds": 60, "auto_siren": True,
    }
    state = backend.state(serial_of(relay, camera_id))
    assert state.detection_type == "person" and state.auto_siren is True
    assert client.patch(url, headers=h, json={}).status_code == 400
    assert client.patch(url, headers=h, json={"clip_length_seconds": 45}).status_code == 400
    two_minutes = client.patch(url, headers=h, json={"clip_length_seconds": 120})
    assert two_minutes.status_code == 200 and two_minutes.json()["clip_length_seconds"] == 120
    assert client.get(url, headers=h).json()["clip_length_seconds"] == 120
    assert set(get_args(schemas.ClipLength)) == set(recorder_module.CLIP_LENGTHS)


def test_wifi_setup(relay: Any, client: Any, phone: Phone, camera_id: str) -> None:
    h = phone.headers
    base = f"/v1/cameras/{camera_id}/wifi"
    networks = client.post(f"{base}/scan", headers=h).json()["networks"]
    assert [n["ssid"] for n in networks] == ["Maison", "Maison-Invités", "Voisin-2G"]
    bad = client.post(base, json={"ssid": "Maison", "password": "mauvais-mot-de-passe"}, headers=h)
    assert bad.status_code == 202 and bad.json()["state"] == "failed"
    good = client.post(base, json={"ssid": "Maison", "password": "exemple-de-mot-de-passe"}, headers=h)
    assert good.json()["state"] == "connected"
    assert client.get(base, headers=h).json()["state"] == "connected"


def test_factory_reset_needs_the_serial_then_marks_needs_setup(
    relay: Any, client: Any, phone: Phone, camera_id: str
) -> None:
    h = phone.headers
    url = f"/v1/cameras/{camera_id}/factory-reset"
    assert client.post(url, json={"confirm_serial": "000"}, headers=h).json() == {"error": "confirmation_mismatch"}
    serial = client.get(f"/v1/cameras/{camera_id}", headers=h).json()["serial"]
    assert client.post(url, json={"confirm_serial": serial}, headers=h).status_code == 202
    assert client.get(f"/v1/cameras/{camera_id}", headers=h).json()["status"] == "needs_setup"
    client.post(f"/v1/cameras/{camera_id}/wifi", json={"ssid": "Maison", "password": "exemple-de-mot-de-passe"}, headers=h)
    client.get(f"/v1/cameras/{camera_id}/wifi", headers=h)
    assert client.get(f"/v1/cameras/{camera_id}", headers=h).json()["status"] == "connected"


def test_offline_camera_refuses_commands_and_announces_it(
    relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any
) -> None:
    h = phone.headers
    cursor = client.get("/v1/events", headers=h).json()["next"]
    backend.set_online(serial_of(relay, camera_id), False)
    response = client.post(f"/v1/cameras/{camera_id}/siren", json={"on": True}, headers=h)
    assert response.status_code == 503 and response.json() == {"error": "camera_offline"}
    assert client.get(f"/v1/cameras/{camera_id}", headers=h).json()["status"] == "disconnected"
    events = client.get(f"/v1/events?after={cursor}", headers=h).json()["events"]
    assert [(e["kind"], e["payload"]["status"]) for e in events] == [("camera.status", "disconnected")]


def test_events_long_poll_returns_when_something_happens(client: Any, phone: Phone, camera_id: str) -> None:
    h = phone.headers
    cursor = client.get("/v1/events", headers=h).json()["next"]
    started = time.monotonic()
    assert client.get(f"/v1/events?after={cursor}&wait=1", headers=h).json()["events"] == []
    assert time.monotonic() - started >= 0.9
    client.post(f"/v1/cameras/{camera_id}/light", json={"on": True}, headers=h)
    body = client.get(f"/v1/events?after={cursor}&wait=5", headers=h).json()
    assert body["events"][0]["kind"] == "camera.light"
    assert body["next"] == body["events"][-1]["seq"]


@needs_ffmpeg
def test_live_hls_and_ts(relay: Any, client: Any, phone: Phone, camera_id: str) -> None:
    h = phone.headers
    started = client.post(f"/v1/cameras/{camera_id}/live", json={"quality": "sd"}, headers=h)
    assert started.status_code == 201
    live = started.json()
    assert live["quality"] == "sd"
    playlist = client.get(live["hls_url"])
    assert playlist.status_code == 200
    assert playlist.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert "#EXTM3U" in playlist.text and "init.mp4" in playlist.text
    ticket_base = live["hls_url"].rsplit("/", 1)[0]
    init = client.get(f"{ticket_base}/init.mp4")
    assert init.status_code == 200 and b"ftyp" in init.content[:32]
    with client.stream("GET", live["ts_url"]) as stream:
        first = next(stream.iter_bytes())
    assert first[0] == 0x47  # MPEG-TS sync byte
    keep = client.post(f"/v1/cameras/{camera_id}/live/{live['session_id']}/keepalive", headers=h)
    assert keep.json()["ready"] is True
    assert client.delete(f"/v1/cameras/{camera_id}/live/{live['session_id']}", headers=h).status_code == 204
    assert client.get(live["hls_url"]).status_code == 404
    assert not any(relay.live.root.iterdir())


@needs_ffmpeg
def test_live_session_dies_without_keepalive(relay: Any, client: Any, phone: Phone, camera_id: str) -> None:
    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    session = relay.live.get(live["session_id"], phone.device_id)
    session.expires_at = time.monotonic() - 1
    assert client.get(live["hls_url"]).status_code == 404
    relay.live.reap()
    assert not relay.hubs.watching(serial_of(relay, camera_id))


@needs_ffmpeg
def test_motion_becomes_a_sealed_clip_erased_on_ack(
    relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(recorder_module, "CLIP_LENGTHS", (2, 30, 60))
    relay.store.update_camera_settings(camera_id, {"clip_length": 2})
    h = phone.headers
    cursor = client.get("/v1/events", headers=h).json()["next"]
    backend.trigger_motion(serial_of(relay, camera_id), "person")
    assert wait_until(lambda: relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5), 40)

    events = client.get(f"/v1/events?after={cursor}", headers=h).json()["events"]
    assert [e["kind"] for e in events] == ["camera.detection", "clip.created"]
    assert all(e["payload"]["type"] == "person" for e in events)
    listing = client.get("/v1/clips?type=person", headers=h).json()
    clip = listing["clips"][0]
    assert clip["media_available"] is True and clip["type"] == "person" and clip["duration"] > 0
    day = clip["day"]
    assert client.get(f"/v1/clips/days?month={day[:7]}", headers=h).json()["days"] == [{"day": day, "count": 1}]
    assert client.get("/v1/clips?type=animal", headers=h).json()["clips"] == []

    sealed = client.get(f"/v1/clips/{clip['id']}/content", headers=h)
    assert sealed.status_code == 200 and b"ftyp" not in sealed.content[:64]
    video = phone.open_clip(clip, sealed.content)
    assert video[4:8] == b"ftyp"
    thumb = client.get(f"/v1/clips/{clip['id']}/thumbnail", headers=h)
    assert phone.open_clip(clip, thumb.content, thumbnail=True)[:2] == b"\xff\xd8"

    on_disk = relay.clips.content_path(clip["id"])
    assert on_disk.exists() and b"ftyp" not in on_disk.read_bytes()[:64]
    assert client.post(f"/v1/clips/{clip['id']}/ack", headers=h).status_code == 204
    assert not on_disk.exists() and not relay.clips.thumbnail_path(clip["id"]).exists()
    after = client.get(f"/v1/clips/{clip['id']}", headers=h).json()
    assert after["media_available"] is False and after["sealed"] is None
    assert client.get(f"/v1/clips/{clip['id']}/content", headers=h).json() == {"error": "clip_media_gone"}
    assert client.delete(f"/v1/clips/{clip['id']}", headers=h).status_code == 204
    assert client.get(f"/v1/clips/{clip['id']}", headers=h).status_code == 404


def detections(relay: Any) -> list[dict[str, Any]]:
    return [e for e in relay.store.events_after(0) if e["kind"] == "camera.detection"]


def test_a_detection_is_announced_at_once_without_waiting_for_its_clip(
    relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any
) -> None:
    h = phone.headers
    cursor = client.get("/v1/events", headers=h).json()["next"]
    backend.trigger_motion(serial_of(relay, camera_id), "person")

    first = client.get(f"/v1/events?after={cursor}&wait=5", headers=h).json()["events"][0]
    assert first["kind"] == "camera.detection"
    assert first["payload"]["camera_id"] == camera_id and first["payload"]["type"] == "person"
    assert relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5) == []

    push = build_push_payload(first["kind"], first["payload"])
    assert push is not None and push["aps"]["alert"]["loc-key"] == "PUSH_DETECTION_PERSON"
    assert push["eyesedge"] == {"kind": "camera.detection", "camera_id": camera_id}
    clip_event = {"clip_id": "c", "camera_id": camera_id, "type": "person"}
    assert build_push_payload("clip.created", clip_event) is None  # one notification per detection


def test_nothing_is_recorded_when_no_device_is_paired(relay: Any, client: Any, backend: Any) -> None:
    serial = backend.list_cameras()[0].serial
    relay.store.set_camera_added(relay.store.camera_by_serial(serial)["id"], True)
    backend.trigger_motion(serial, "person")
    time.sleep(0.5)
    assert relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5) == []
    assert detections(relay) == []
    assert not relay.hubs.watching(serial)


def test_detection_off_records_nothing(relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any) -> None:
    url = f"/v1/cameras/{camera_id}/settings"
    assert client.patch(url, json={"detection_enabled": False}, headers=phone.headers).status_code == 200
    backend.trigger_motion(serial_of(relay, camera_id), "person")
    time.sleep(0.5)
    assert relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5) == []
    assert detections(relay) == []


@needs_ffmpeg
def test_a_local_stream_is_kept_warm_for_instant_start(tmp_path: Any, monkeypatch: Any) -> None:
    from fastapi.testclient import TestClient

    from conftest import BASE_URL, make_settings
    from relay.app import create_app
    from relay.backend import FakeBackend

    backend = FakeBackend()
    backend.local = True  # this camera's video never leaves the home network
    app = create_app(make_settings(tmp_path, RELAY_PREROLL_SECONDS="4"), backend)
    with TestClient(app, base_url=BASE_URL) as client:
        relay = app.state.relay
        assert wait_until(lambda: relay.backend_ready)
        phone = new_phone(relay, client)
        available = client.get("/v1/cameras/available", headers=phone.headers).json()["cameras"]
        camera_id = available[0]["id"]
        serial = relay.store.camera(camera_id)["serial"]
        client.post("/v1/cameras", json={"camera_id": camera_id}, headers=phone.headers)
        assert wait_until(lambda: relay.hubs.held() == [serial], 15)  # opened with nobody watching
        assert wait_until(lambda: relay.hubs.preroll_seconds(serial) >= 3, 15)
        started = time.monotonic()
        live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
        assert client.get(live["hls_url"]).status_code == 200
        assert time.monotonic() - started < 4  # the buffered seconds make the playlist appear at once
        client.delete(f"/v1/cameras/{camera_id}/live/{live['session_id']}", headers=phone.headers)
        assert relay.hubs.watching(serial)  # still held after the viewer left
        client.delete(f"/v1/cameras/{camera_id}", headers=phone.headers)
        assert wait_until(lambda: relay.hubs.held() == [] and not relay.hubs.watching(serial), 15)


def test_a_cloud_stream_is_never_kept_open(tmp_path: Any) -> None:
    from fastapi.testclient import TestClient

    from conftest import BASE_URL, make_settings
    from relay.app import create_app
    from relay.backend import FakeBackend

    app = create_app(make_settings(tmp_path, RELAY_PREROLL_SECONDS="4"), FakeBackend())  # not local
    with TestClient(app, base_url=BASE_URL) as client:
        relay = app.state.relay
        assert wait_until(lambda: relay.backend_ready)
        for row in relay.store.cameras():
            relay.store.set_camera_added(row["id"], True)
        relay._keep_warm()
        assert relay.hubs.held() == [] and client.get("/v1/health").status_code == 200

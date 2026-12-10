"""Security tests: what the relay must refuse, hide or erase."""

from __future__ import annotations

import base64
import os
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
import segno
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

import relay.recorder as recorder_module
from relay.__main__ import qr_for_terminal
from conftest import BASE_URL, Phone, make_settings, new_phone, wait_until
from relay.app import create_app
from relay.backend import CameraBackend, FakeBackend
from relay.config import ConfigError, load_settings
from relay.meari_backend import _load_library, classify_event, parse_wifi_list

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
HEX = "0123456789abcdef0123456789abcdef"
OPEN_TAGS = {"Public", "Media"}


def private_operations(app: Any) -> Iterator[tuple[str, str]]:
    """Every operation that must demand a token, with its path filled in."""
    for path, item in app.openapi()["paths"].items():
        for method, operation in item.items():
            if OPEN_TAGS & set(operation.get("tags", [])):
                continue
            filled = (
                path.replace("{camera_id}", HEX).replace("{clip_id}", HEX)
                .replace("{target_id}", HEX).replace("{session_id}", "abc").replace("{slot}", "1")
            )
            yield method.upper(), filled


# --- authentication ---------------------------------------------------------


def test_every_private_route_refuses_a_caller_without_token(app: Any, client: Any) -> None:
    operations = list(private_operations(app))
    assert len(operations) >= 35
    for method, path in operations:
        response = client.request(method, path, json={})
        assert response.status_code == 401, f"{method} {path} answered {response.status_code}"
        assert response.json() == {"error": "authentication_required"}
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    ["Bearer", "Bearer ", "Bearer null", "Bearer undefined", "Basic YWRtaW46YWRtaW4=",
     "Bearer " + "A" * 43, "Bearer " + "A" * 5000, "bearer eyJhbGciOiJub25lIn0.e30.",
     "Token abc", "Bearer \x00"],
)
def test_made_up_credentials_are_refused(app: Any, client: Any, header: str) -> None:
    for method, path in list(private_operations(app))[:6]:
        response = client.request(method, path, json={}, headers={"Authorization": header})
        assert response.status_code == 401


def test_a_token_stops_working_when_it_expires(relay: Any, client: Any, phone: Phone) -> None:
    assert client.get("/v1/cameras", headers=phone.headers).status_code == 200
    for token in relay.auth._tokens.values():
        token.expires_at = time.monotonic() - 1
    assert client.get("/v1/cameras", headers=phone.headers).status_code == 401


def test_tokens_are_kept_only_as_hashes(relay: Any, phone: Phone) -> None:
    assert phone.token not in relay.auth._tokens
    assert all(len(digest) == 64 for digest in relay.auth._tokens)


def test_unpairing_cuts_access_at_once(relay: Any, client: Any, phone: Phone) -> None:
    other = new_phone(relay, client, "iPad")
    assert client.delete(f"/v1/devices/{other.device_id}", headers=phone.headers).status_code == 204
    assert client.get("/v1/cameras", headers=other.headers).status_code == 401
    assert other.login(client).status_code == 401
    assert client.get("/v1/cameras", headers=phone.headers).status_code == 200


def test_a_challenge_works_once_only(client: Any, phone: Phone) -> None:
    challenge = client.post("/v1/auth/challenge", json={"device_id": phone.device_id}).json()["challenge"]
    body = {"device_id": phone.device_id, "challenge": challenge, "signature": phone.sign(challenge)}
    assert client.post("/v1/auth/token", json=body).status_code == 200
    assert client.post("/v1/auth/token", json=body).status_code == 401  # replay


def test_a_wrong_signature_also_burns_the_challenge(client: Any, phone: Phone) -> None:
    challenge = client.post("/v1/auth/challenge", json={"device_id": phone.device_id}).json()["challenge"]
    thief = Phone()
    bad = {"device_id": phone.device_id, "challenge": challenge, "signature": thief.sign(challenge, phone.device_id)}
    assert client.post("/v1/auth/token", json=bad).json() == {"error": "authentication_failed"}
    good = {"device_id": phone.device_id, "challenge": challenge, "signature": phone.sign(challenge)}
    assert client.post("/v1/auth/token", json=good).status_code == 401


def test_a_challenge_cannot_be_moved_to_another_device(relay: Any, client: Any, phone: Phone) -> None:
    other = new_phone(relay, client, "iPad")
    challenge = client.post("/v1/auth/challenge", json={"device_id": phone.device_id}).json()["challenge"]
    body = {"device_id": other.device_id, "challenge": challenge, "signature": other.sign(challenge)}
    assert client.post("/v1/auth/token", json=body).status_code == 401


def test_an_unknown_device_cannot_be_told_from_a_known_one(client: Any, phone: Phone) -> None:
    known = client.post("/v1/auth/challenge", json={"device_id": phone.device_id})
    unknown = client.post("/v1/auth/challenge", json={"device_id": HEX})
    assert known.status_code == unknown.status_code == 200
    assert set(known.json()) == set(unknown.json())
    ghost = Phone()
    challenge = unknown.json()["challenge"]
    body = {"device_id": HEX, "challenge": challenge, "signature": ghost.sign(challenge, HEX)}
    assert client.post("/v1/auth/token", json=body).json() == {"error": "authentication_failed"}


# --- pairing ----------------------------------------------------------------


def test_pairing_needs_a_valid_code(client: Any) -> None:
    response = Phone().pair(client, "AAAA-AAAA-AAAA-AAAA-AAAA")
    assert response.status_code == 403 and response.json() == {"error": "invalid_pairing_code"}


def test_a_pairing_code_works_once(relay: Any, client: Any) -> None:
    code, _ = relay.auth.new_pairing_code()
    assert Phone().pair(client, code).status_code == 201
    assert Phone().pair(client, code).status_code == 403


def test_an_expired_pairing_code_is_refused(relay: Any, client: Any) -> None:
    code, _ = relay.auth.new_pairing_code()
    relay.store._run("UPDATE pairing_codes SET expires_at = ?", (int(time.time()) - 1,))
    assert Phone().pair(client, code).status_code == 403


def test_wrong_guesses_cannot_block_a_genuine_pairing(relay: Any, client: Any) -> None:
    code, _ = relay.auth.new_pairing_code()
    for _ in range(5):
        Phone().pair(client, "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ")
    relay.limiter._hits.clear()  # the owner pairs from another address, or a minute later
    assert Phone().pair(client, code).status_code == 201


def test_pairing_is_rate_limited_per_address(client: Any) -> None:
    statuses = [Phone().pair(client, "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ").status_code for _ in range(7)]
    assert statuses[:5] == [403] * 5 and statuses[5:] == [429, 429]


def test_a_malformed_key_does_not_consume_the_code(relay: Any, client: Any) -> None:
    code, _ = relay.auth.new_pairing_code()
    body = Phone().pair_body(code)
    body["signing_key"] = base64.b64encode(b"\x04" + b"\x01" * 64).decode()  # not on the curve
    assert client.post("/v1/pair", json=body).status_code == 400
    assert Phone().pair(client, code).status_code == 201


def test_one_key_cannot_serve_both_purposes(relay: Any, client: Any) -> None:
    code, _ = relay.auth.new_pairing_code()
    body = Phone().pair_body(code)
    body["encryption_key"] = body["signing_key"]
    assert client.post("/v1/pair", json=body).json() == {"error": "keys_must_differ"}


def test_the_number_of_devices_is_capped(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, RELAY_MAX_DEVICES="1"), FakeBackend())
    with TestClient(app, base_url=BASE_URL) as client:
        relay = app.state.relay
        new_phone(relay, client)
        code, _ = relay.auth.new_pairing_code()
        assert Phone().pair(client, code).json() == {"error": "too_many_devices"}


# --- request hygiene --------------------------------------------------------


def test_an_unknown_host_name_is_refused(client: Any) -> None:
    response = client.get("/v1/health", headers={"Host": "evil.example"})
    assert response.status_code == 421 and response.json() == {"error": "unknown_host"}


def test_requests_coming_from_a_web_page_are_refused(client: Any, phone: Phone) -> None:
    headers = {**phone.headers, "Origin": "https://evil.example"}
    assert client.get("/v1/cameras", headers=headers).status_code == 403
    assert client.get("/v1/health", headers={"Origin": "null"}).status_code == 403


def test_oversized_and_unbounded_bodies_are_refused(client: Any, phone: Phone) -> None:
    big = client.post("/v1/pair", content=b"{" + b" " * 20000 + b"}", headers={"Content-Type": "application/json"})
    assert big.status_code == 413
    chunked = client.post("/v1/pair", content=iter([b"{}"]), headers={"Content-Type": "application/json"})
    assert chunked.status_code == 411


@pytest.mark.parametrize(
    "body",
    [{"on": "true"}, {"on": 1}, {"on": None}, {"on": True, "admin": True}, {}, [], "on", {"on": [True]}],
)
def test_malformed_command_bodies_are_refused_without_reaching_the_camera(
    relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any, body: Any
) -> None:
    response = client.post(f"/v1/cameras/{camera_id}/siren", json=body, headers=phone.headers)
    assert response.status_code == 400 and response.json() == {"error": "invalid_request"}
    assert backend.commands(relay.store.camera(camera_id)["serial"]) == []


def test_errors_never_repeat_what_was_sent(client: Any, phone: Phone, camera_id: str) -> None:
    marker = "<script>alert('x')</script>"
    response = client.post(f"/v1/cameras/{camera_id}/siren", json={"on": marker}, headers=phone.headers)
    assert marker not in response.text and "script" not in response.text
    assert "script" not in client.get(f"/v1/cameras/{marker}", headers=phone.headers).text


def test_an_unexpected_failure_reveals_nothing(tmp_path: Path) -> None:
    backend = FakeBackend()
    app = create_app(make_settings(tmp_path), backend)
    with TestClient(app, base_url=BASE_URL, raise_server_exceptions=False) as client:
        relay = app.state.relay
        assert wait_until(lambda: relay.backend_ready)
        phone = new_phone(relay, client)
        row = relay.store.cameras()[0]
        relay.store.set_camera_added(row["id"], True)

        def explode(*_args: Any) -> None:
            raise RuntimeError("/Users/secret/path token=abc123")

        backend.set_light = explode  # type: ignore[method-assign]
        response = client.post(f"/v1/cameras/{row['id']}/light", json={"on": True}, headers=phone.headers)
        assert response.status_code == 500 and response.json() == {"error": "internal_error"}
        assert "secret" not in response.text and "Traceback" not in response.text


def test_there_is_no_documentation_endpoint(client: Any) -> None:
    for path in ("/docs", "/redoc", "/openapi.json", "/v1/openapi.json", "/", "/v1", "/admin", "/.env", "/debug"):
        assert client.get(path).status_code == 404, path


def test_every_answer_carries_the_protective_headers(client: Any) -> None:
    for response in (client.get("/v1/health"), client.get("/nope"), client.post("/v1/pair", json={})):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-security-policy"].startswith("default-src 'none'")
        assert "strict-transport-security" in response.headers
        assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "query",
    ["day=2026-11-26' OR '1'='1", "day=2026-13-01", "month=2026-11%25", "camera_id=1 OR 1=1",
     "type=person'--", "before=-1", "limit=100000", "camera_id=../../etc/passwd"],
)
def test_injection_attempts_in_queries_are_rejected(relay: Any, client: Any, phone: Phone, query: str) -> None:
    path = "/v1/clips/days" if query.startswith("month") else "/v1/clips"
    response = client.get(f"{path}?{query}", headers=phone.headers)
    assert response.status_code == 400 and response.json() == {"error": "invalid_request"}
    assert relay.store.device_count() == 1  # the database is untouched


def test_no_route_gives_raw_access_to_device_settings(app: Any) -> None:
    paths = " ".join(app.openapi()["paths"])
    for word in ("iot", "raw", "config", "password", "debug", "exec", "shell"):
        assert word not in paths
    assert not any("iot" in name or name in {"get_value", "set_value"} for name in dir(CameraBackend))


# --- live sessions ----------------------------------------------------------


@needs_ffmpeg
def test_a_live_session_belongs_to_the_device_that_opened_it(
    relay: Any, client: Any, phone: Phone, camera_id: str
) -> None:
    intruder = new_phone(relay, client, "Autre appareil")
    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    base = f"/v1/cameras/{camera_id}/live/{live['session_id']}"
    assert client.post(f"{base}/keepalive", headers=intruder.headers).status_code == 404
    assert client.delete(base, headers=intruder.headers).status_code == 404
    assert client.post(f"{base}/keepalive", headers=phone.headers).status_code == 200


@needs_ffmpeg
def test_media_only_serves_the_three_expected_file_names(
    relay: Any, client: Any, phone: Phone, camera_id: str
) -> None:
    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    assert client.get(live["hls_url"]).status_code == 200
    base = live["hls_url"].rsplit("/", 1)[0]
    for name in ("..%2F..%2Frelay.sqlite3", "%2e%2e%2f%2e%2e%2faudit.log", "index.m3u8%00.jpg",
                 "relay.sqlite3", ".env", "seg0.m4s.bak", "init.mp4/..", "seg-1.m4s", "INDEX.M3U8"):
        response = client.get(f"{base}/{name}")
        assert response.status_code == 404, name
        assert b"SQLite" not in response.content


def test_a_guessed_media_ticket_gets_nothing(client: Any) -> None:
    for ticket in ("A" * 43, "a" * 20, "../../etc/passwd", "x", "%00" * 10):
        assert client.get(f"/v1/media/{ticket}/index.m3u8").status_code == 404
        assert client.get(f"/v1/media/{ticket}/stream.ts").status_code == 404


@needs_ffmpeg
def test_the_number_of_live_sessions_is_capped(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, RELAY_MAX_LIVE_SESSIONS="1"), FakeBackend())
    with TestClient(app, base_url=BASE_URL) as client:
        relay = app.state.relay
        assert wait_until(lambda: relay.backend_ready)
        phone = new_phone(relay, client)
        ids = []
        for row in relay.store.cameras():
            relay.store.set_camera_added(row["id"], True)
            ids.append(row["id"])
        assert client.post(f"/v1/cameras/{ids[0]}/live", headers=phone.headers).status_code == 201
        second = client.post(f"/v1/cameras/{ids[1]}/live", headers=phone.headers)
        assert second.status_code == 429 and second.json() == {"error": "too_many_live_sessions"}


# --- clips ------------------------------------------------------------------


@needs_ffmpeg
def test_a_clip_can_only_be_opened_by_devices_paired_when_it_was_made(
    relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(recorder_module, "CLIP_LENGTHS", (2, 30, 60))
    relay.store.update_camera_settings(camera_id, {"clip_length": 2})
    backend.trigger_motion(relay.store.camera(camera_id)["serial"], "any_motion")
    assert wait_until(lambda: relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5), 40)
    clip = client.get("/v1/clips", headers=phone.headers).json()["clips"][0]
    sealed = client.get(f"/v1/clips/{clip['id']}/content", headers=phone.headers).content

    late = new_phone(relay, client, "Appareil arrivé après")
    assert client.get(f"/v1/clips/{clip['id']}", headers=late.headers).json()["sealed"] is None
    refused = client.get(f"/v1/clips/{clip['id']}/content", headers=late.headers)
    assert refused.status_code == 403 and refused.json() == {"error": "clip_not_sealed_for_device"}

    stranger = Phone()
    stranger.device_id = phone.device_id
    with pytest.raises(InvalidTag):
        stranger.open_clip(clip, sealed)  # another private key cannot unwrap
    with pytest.raises(InvalidTag):
        phone.open_clip(clip, sealed[:-1] + bytes([sealed[-1] ^ 1]))  # tampering is detected
    with pytest.raises(InvalidTag):
        phone.open_clip({**clip, "id": HEX}, sealed)  # a key cannot be replayed on another clip


@needs_ffmpeg
def test_no_plaintext_video_is_left_anywhere_on_disk(
    relay: Any, client: Any, phone: Phone, camera_id: str, backend: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(recorder_module, "CLIP_LENGTHS", (2, 30, 60))
    relay.store.update_camera_settings(camera_id, {"clip_length": 2})
    backend.trigger_motion(relay.store.camera(camera_id)["serial"], "any_motion")
    assert wait_until(lambda: relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5), 40)
    leftovers = [
        p for p in relay.settings.data_dir.rglob("*")
        if p.is_file() and p.suffix in {".mp4", ".ts", ".m4s", ".jpg", ".m3u8"}
    ]
    assert leftovers == []
    assert list(relay.live.root.iterdir()) == []  # and the live folder is empty again


def test_removing_a_device_removes_its_clip_keys(relay: Any, client: Any, phone: Phone) -> None:
    relay.store.add_clip(
        {"id": HEX, "camera_id": HEX, "started_at": 1, "day": "2026-11-26", "duration": 1.0,
         "type": "person", "size": 1, "content_nonce": b"n" * 12, "thumb_nonce": None},
        [{"device_id": phone.device_id, "ephemeral": b"e", "nonce": b"n", "wrapped": b"w"}],
    )
    relay.clips.content_path(HEX).write_bytes(b"sealed")
    assert relay.store.clip_key(HEX, phone.device_id) is not None
    assert client.delete("/v1/devices/me", headers=phone.headers).status_code == 204
    assert relay.store.clip_key(HEX, phone.device_id) is None
    # Nobody is left who could decrypt it: the sealed file goes too.
    assert not relay.clips.content_path(HEX).exists() and relay.store.clip(HEX) is None


def test_old_clips_are_purged(relay: Any, client: Any) -> None:
    old = int(time.time()) - 40 * 86400
    relay.store.add_clip(
        {"id": HEX, "camera_id": HEX, "started_at": old, "day": "2026-10-01", "duration": 1.0,
         "type": "person", "size": 1, "content_nonce": b"n" * 12, "thumb_nonce": None}, [],
    )
    relay.clips.content_path(HEX).write_bytes(b"sealed")
    assert relay.clips.purge(30) == 1
    assert not relay.clips.content_path(HEX).exists() and relay.store.clip(HEX) is None


# --- secrets at rest --------------------------------------------------------


def test_the_wifi_password_is_written_nowhere(relay: Any, client: Any, phone: Phone, camera_id: str) -> None:
    secret = "Tr3s-Secret-Wifi!"
    response = client.post(
        f"/v1/cameras/{camera_id}/wifi", json={"ssid": "Maison", "password": secret}, headers=phone.headers
    )
    assert response.status_code == 202 and secret not in response.text
    relay.store._db.execute("PRAGMA wal_checkpoint(FULL)")
    for path in relay.settings.data_dir.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes(), path


def test_the_audit_log_names_actions_but_no_secret(relay: Any, client: Any, phone: Phone, camera_id: str) -> None:
    client.post(f"/v1/cameras/{camera_id}/siren", json={"on": True}, headers=phone.headers)
    log = relay.settings.audit_path.read_text()
    assert '"action":"siren"' in log and phone.device_id in log
    assert phone.token not in log


def test_private_files_are_closed_to_other_users(relay: Any, client: Any, phone: Phone) -> None:
    def mode(path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    s = relay.settings
    assert mode(s.data_dir) == 0o700 and mode(s.clips_dir) == 0o700 and mode(s.run_dir) == 0o700
    assert mode(s.db_path) == 0o600 and mode(s.audit_path) == 0o600


def test_unsafe_configurations_are_refused(tmp_path: Path) -> None:
    base = {"RELAY_DATA_DIR": str(tmp_path), "RELAY_BACKEND": "fake"}
    with pytest.raises(ConfigError):
        load_settings(env={**base, "RELAY_HOST": "0.0.0.0"}, dotenv=None)
    with pytest.raises(ConfigError):
        load_settings(env={**base, "RELAY_HOST": "192.168.1.20", "RELAY_TLS": "0"}, dotenv=None)
    with pytest.raises(ConfigError):
        load_settings(env={**base, "RELAY_BACKEND": "shell"}, dotenv=None)
    readable = tmp_path / "secrets.env"
    readable.write_text("CLOUDEDGE_PASSWORD=x\n")
    os.chmod(readable, 0o644)
    with pytest.raises(ConfigError):
        load_settings(env=base, dotenv=readable)
    os.chmod(readable, 0o600)
    settings = load_settings(env=base, dotenv=readable)
    assert settings.secret("CLOUDEDGE_PASSWORD") == "x" and "x" not in repr(settings).split("data_dir")[0]
    assert "CLOUDEDGE_PASSWORD" not in repr(settings)


# --- the camera library -----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "trusted"),
    [
        ("https://meari-oss-eu.oss-eu-central-1.aliyuncs.com/a/b.jpgx2?Signature=x", True),
        ("http://meari-oss-eu.oss-eu-central-1.aliyuncs.com/a.jpg", False),
        ("https://169.254.169.254/latest/meta-data/", False),
        ("https://127.0.0.1:8443/v1/health", False),
        ("https://aliyuncs.com.evil.example/a.jpg", False),
        ("https://user:pw@x.aliyuncs.com/a.jpg", False),
        ("https://x.aliyuncs.com:8080/a.jpg", False),
        ("file:///etc/passwd", False),
        ("https://192.168.68.1/", False),
        ("", False),
    ],
)
def test_the_library_only_fetches_images_from_the_vendor_storage(url: str, trusted: bool) -> None:
    assert _load_library()["api"].is_trusted_snapshot_url(url) is trusted


def test_wifi_scan_answers_are_parsed_defensively() -> None:
    assert parse_wifi_list('{"r":[{"s":"Faible","t":20},{"s":"Fort","t":200},{"s":"Fort","t":150}]}') == ["Fort", "Faible"]
    assert parse_wifi_list({"r": [{"s": ""}, {"x": 1}, "junk", {"s": "A" * 100}]}) == []
    assert parse_wifi_list("not json") == [] and parse_wifi_list(None) == [] and parse_wifi_list(42) == []
    # The shape the real LC323 sends (field test): band and level, duplicates, a 5 GHz entry.
    real = ('{"ls":[{"s":"Maison","w":5,"f":"2.4","l":60},{"s":"Maison-Plus","w":5,"f":"2.4","l":100},'
            '{"s":"Maison","w":5,"f":"2.4","l":40},{"s":"Rapide","w":5,"f":"5","l":100}]}')
    assert parse_wifi_list(real) == ["Maison-Plus", "Maison"]


def test_vendor_alarm_names_map_to_the_three_app_types() -> None:
    assert classify_event("Person") == "person" and classify_event("Human body") == "person"
    assert classify_event("Pet") == "animal" and classify_event("Cat") == "animal"
    assert classify_event("PIR") == "any_motion" and classify_event("whatever") == "any_motion"


# --- findings of the independent review -------------------------------------


def _fake_clip(relay: Any, device_id: str, clip_id: str = HEX, size: int = 6, started_at: int = 1) -> None:
    relay.store.add_clip(
        {"id": clip_id, "camera_id": HEX, "started_at": started_at, "day": "2026-11-26", "duration": 1.0,
         "type": "person", "size": size, "content_nonce": b"n" * 12, "thumb_nonce": None},
        [{"device_id": device_id, "ephemeral": b"e", "nonce": b"n", "wrapped": b"w"}],
    )
    relay.clips.content_path(clip_id).write_bytes(b"x" * size)


def test_a_device_that_cannot_read_a_clip_cannot_erase_it(relay: Any, client: Any, phone: Phone) -> None:
    _fake_clip(relay, phone.device_id)
    late = new_phone(relay, client, "Appareil arrivé après")
    assert client.post(f"/v1/clips/{HEX}/ack", headers=late.headers).json() == {"error": "clip_not_sealed_for_device"}
    assert client.delete(f"/v1/clips/{HEX}", headers=late.headers).status_code == 403
    assert relay.clips.content_path(HEX).exists()
    assert client.post(f"/v1/clips/{HEX}/ack", headers=phone.headers).status_code == 204
    assert not relay.clips.content_path(HEX).exists()
    assert client.delete(f"/v1/clips/{HEX}", headers=late.headers).status_code == 204  # only the index line is left


def test_a_newer_device_cannot_unpair_an_older_one(relay: Any, client: Any, phone: Phone) -> None:
    newer = new_phone(relay, client, "Appareil récent")  # same second as the first: order still holds
    listed = {d["name"]: d["can_unpair"] for d in client.get("/v1/devices", headers=newer.headers).json()["devices"]}
    assert listed == {"iPhone de test": False, "Appareil récent": True}
    refused = client.delete(f"/v1/devices/{phone.device_id}", headers=newer.headers)
    assert refused.status_code == 403 and refused.json() == {"error": "not_allowed"}
    assert client.get("/v1/cameras", headers=phone.headers).status_code == 200
    assert client.delete(f"/v1/devices/{newer.device_id}", headers=phone.headers).status_code == 204
    assert client.delete(f"/v1/devices/{HEX}", headers=phone.headers).status_code == 404


def test_a_device_unpaired_during_a_recording_gets_no_key(
    relay: Any, client: Any, phone: Phone, camera_id: str, monkeypatch: Any
) -> None:
    leaving = new_phone(relay, client, "Appareil retiré pendant l'enregistrement")

    def capture(_serial: str, _length: int) -> bytes:
        relay.auth.revoke(leaving.device_id, by="test")
        return b"\x00" * 4096

    monkeypatch.setattr(relay.recorder, "_capture", capture)
    relay.recorder._record(relay.store.camera(camera_id), "person")
    clip = relay.store.list_clips(day=None, camera_id=None, clip_type=None, before=None, limit=5)[0]
    assert relay.store.clip_key(clip["id"], phone.device_id) is not None
    assert relay.store.clip_key(clip["id"], leaving.device_id) is None


def test_the_oldest_clips_make_room_when_the_quota_is_reached(relay: Any, client: Any, phone: Phone) -> None:
    relay.clips._quota = 100
    ids = [f"{i:032x}" for i in (1, 2, 3)]
    for index, clip_id in enumerate(ids):
        _fake_clip(relay, phone.device_id, clip_id, size=40, started_at=index + 1)
    relay.clips.make_room(40)  # 120 stored + 40 incoming > 100
    assert not relay.clips.content_path(ids[0]).exists() and not relay.clips.content_path(ids[1]).exists()
    assert relay.clips.content_path(ids[2]).exists()
    assert relay.store.clip(ids[0])["state"] == "delivered"


def test_the_audit_log_is_bounded(relay: Any, client: Any, monkeypatch: Any) -> None:
    import relay.auth as auth_module

    monkeypatch.setattr(auth_module, "AUDIT_MAX_BYTES", 2000)
    for _ in range(200):
        relay.audit.write("noise", ip="10.0.0.1")
    path = relay.settings.audit_path
    assert path.stat().st_size < 4000 and path.with_suffix(".log.1").exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_expired_challenges_do_not_crowd_out_live_ones(relay: Any, client: Any, phone: Phone) -> None:
    for _ in range(50):
        relay.auth.challenge(HEX)
    for value in list(relay.auth._challenges):
        relay.auth._challenges[value] = (HEX, time.monotonic() - 1)
    relay.auth.challenge(phone.device_id)
    assert len(relay.auth._challenges) == 1


@needs_ffmpeg
def test_a_stream_reader_that_stops_reading_does_not_keep_the_camera_on(
    relay: Any, client: Any, phone: Phone, camera_id: str
) -> None:
    import asyncio

    live = client.post(f"/v1/cameras/{camera_id}/live", headers=phone.headers).json()
    session = relay.live.get(live["session_id"], phone.device_id)
    serial = relay.store.camera(camera_id)["serial"]

    async def read_one_chunk_then_stall() -> None:
        relay.live.claim_ts_slot(session)
        stream = relay.live.ts_stream(session)
        assert (await stream.__anext__())[:1] == b"\x47"
        # The reader now stalls with the generator suspended; the session ends meanwhile.
        await asyncio.to_thread(relay.live.stop, session.id, phone.device_id)
        await stream.aclose()

    asyncio.run(read_one_chunk_then_stall())
    assert wait_until(lambda: not relay.hubs.watching(serial), 5)


@needs_ffmpeg
def test_a_slow_camera_does_not_freeze_the_other_requests(tmp_path: Path) -> None:
    import threading

    class SlowBackend(FakeBackend):
        def open_stream(self, serial: str, sink: Any) -> Any:
            time.sleep(3)  # the vendor cloud is stalling
            return super().open_stream(serial, sink)

    app = create_app(make_settings(tmp_path), SlowBackend())
    with TestClient(app, base_url=BASE_URL) as client:
        relay = app.state.relay
        assert wait_until(lambda: relay.backend_ready)
        row = relay.store.cameras()[0]
        worker = threading.Thread(target=lambda: relay.live.start("d" * 32, row["id"], row["serial"]))
        worker.start()
        time.sleep(0.5)
        started = time.monotonic()
        relay.live.reap()  # what the event loop does every 5 seconds
        with pytest.raises(Exception):
            relay.live.by_ticket("A" * 43)
        assert client.get("/v1/health").status_code == 200
        assert time.monotonic() - started < 1.0
        worker.join()


def test_live_segments_go_to_a_private_unpredictable_folder(relay: Any, client: Any) -> None:
    root = relay.live.root
    assert root.name.startswith("eyesedge-live-") and len(root.name) > len("eyesedge-live-") + 6
    assert stat.S_IMODE(root.stat().st_mode) == 0o700 and root.stat().st_uid == os.getuid()


def test_the_pairing_code_is_never_a_process_argument() -> None:
    source = (Path(__file__).resolve().parent.parent / "relay" / "__main__.py").read_text()
    # The QR code is drawn inside the relay: no other program ever receives the code.
    assert "subprocess" not in source and "qrencode" not in source


def test_the_pairing_qr_code_is_complete_and_white_on_black() -> None:
    text = '{"v":1,"hosts":["192.0.2.10"],"port":8443,"tls":true,"pin":"x","code":"ABCD-EFGH-JKLM-NPQR-STUV"}'
    plain = qr_for_terminal(text, colour=False).splitlines()
    assert plain and all(set(line) <= set(" ▀▄█") for line in plain)
    drawn: list[list[int]] = []  # 1 = dark module; a space shows the black background
    for line in plain:
        drawn.append([0 if char in "▀█" else 1 for char in line])
        drawn.append([0 if char in "▄█" else 1 for char in line])
    wanted = [[int(bool(v)) for v in row] for row in segno.make(text, error="m", micro=False).matrix_iter(border=4)]
    assert drawn[: len(wanted)] == wanted
    # A light terminal theme must not invert the code: a phone would not read it.
    assert qr_for_terminal(text, colour=True).splitlines() == [f"\x1b[97;40m{line}\x1b[0m" for line in plain]

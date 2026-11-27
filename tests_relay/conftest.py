"""Shared fixtures: a relay on a simulated camera, and a simulated iPhone."""

from __future__ import annotations

import base64
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from relay import crypto  # noqa: E402
from relay.app import create_app  # noqa: E402
from relay.backend import FakeBackend  # noqa: E402
from relay.config import load_settings  # noqa: E402

BASE_URL = "https://127.0.0.1"


class Phone:
    """What the iOS app does: holds two private keys, pairs, logs in, decrypts."""

    def __init__(self, name: str = "iPhone de test") -> None:
        self.name = name
        self.signing = ec.generate_private_key(ec.SECP256R1())
        self.encryption = ec.generate_private_key(ec.SECP256R1())
        self.device_id = ""
        self.token = ""

    @staticmethod
    def _pub(key: ec.EllipticCurvePrivateKey) -> str:
        return base64.b64encode(crypto.public_key_x963(key.public_key())).decode()

    def pair_body(self, code: str) -> dict[str, Any]:
        return {
            "pairing_code": code,
            "device_name": self.name,
            "signing_key": self._pub(self.signing),
            "encryption_key": self._pub(self.encryption),
        }

    def pair(self, client: TestClient, code: str) -> Any:
        response = client.post("/v1/pair", json=self.pair_body(code))
        if response.status_code == 201:
            self.device_id = response.json()["device_id"]
        return response

    def sign(self, challenge: str, device_id: str | None = None) -> str:
        message = crypto.auth_message(device_id or self.device_id, challenge)
        return base64.b64encode(self.signing.sign(message, ec.ECDSA(hashes.SHA256()))).decode()

    def login(self, client: TestClient) -> Any:
        challenge = client.post("/v1/auth/challenge", json={"device_id": self.device_id}).json()["challenge"]
        response = client.post(
            "/v1/auth/token",
            json={"device_id": self.device_id, "challenge": challenge, "signature": self.sign(challenge)},
        )
        if response.status_code == 200:
            self.token = response.json()["access_token"]
        return response

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def open_clip(self, clip: dict[str, Any], sealed_bytes: bytes, *, thumbnail: bool = False) -> bytes:
        """Unwrap the content key and decrypt, exactly as the app must."""
        sealed = clip["sealed"]
        wrapped = crypto.WrappedKey(
            base64.b64decode(sealed["ephemeral_key"]),
            base64.b64decode(sealed["key_nonce"]),
            base64.b64decode(sealed["wrapped_key"]),
        )
        key = crypto.unwrap_key(
            wrapped, self.encryption, clip["id"].encode() + b"|key|" + self.device_id.encode()
        )
        nonce = base64.b64decode(sealed["thumbnail_nonce" if thumbnail else "content_nonce"])
        aad = clip["id"].encode() + (b"|thumbnail" if thumbnail else b"|content")
        return crypto.open_blob(key, nonce, sealed_bytes, aad)


def make_settings(tmp_path: Path, **env: str) -> Any:
    values = {"RELAY_DATA_DIR": str(tmp_path / "data"), "RELAY_BACKEND": "fake", **env}
    return load_settings(env=values, dotenv=None)


def wait_until(predicate: Any, timeout: float = 15.0, step: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def app(tmp_path: Path, backend: FakeBackend) -> Any:
    return create_app(make_settings(tmp_path), backend)


@pytest.fixture
def client(app: Any) -> Any:
    with TestClient(app, base_url=BASE_URL) as test_client:
        assert wait_until(lambda: app.state.relay.backend_ready)
        yield test_client


@pytest.fixture
def relay(app: Any, client: Any) -> Any:
    return app.state.relay


def new_phone(relay: Any, client: TestClient, name: str = "iPhone de test") -> Phone:
    phone = Phone(name)
    code, _ = relay.auth.new_pairing_code()
    assert phone.pair(client, code).status_code == 201
    assert phone.login(client).status_code == 200
    return phone


@pytest.fixture
def phone(relay: Any, client: Any) -> Phone:
    return new_phone(relay, client)


@pytest.fixture
def camera_id(relay: Any, client: Any, phone: Phone) -> str:
    """A camera already added to the app."""
    available = client.get("/v1/cameras/available", headers=phone.headers).json()["cameras"]
    chosen = available[0]["id"]
    assert client.post("/v1/cameras", json={"camera_id": chosen}, headers=phone.headers).status_code == 201
    return chosen

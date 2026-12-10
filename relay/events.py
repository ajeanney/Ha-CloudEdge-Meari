"""Event bus and Apple push notifications.

The bus is what the app listens to while it is open (long-poll). Push is what
reaches it while it is closed. A push never carries an image, a name or a
network detail: only a type and opaque identifiers the app resolves through
the authenticated API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from .config import Settings
from .crypto import b64e
from .store import Store

_LOGGER = logging.getLogger(__name__)

APNS_TOKEN_RE = re.compile(r"^[0-9a-f]{64,200}$")
APNS_JWT_TTL_S = 45 * 60

#: Event kind -> localisation key the app must define in its string catalog.
#: A detection is announced when it happens (``camera.detection``), not when
#: its clip is ready (``clip.created``): the clip comes one clip length later.
PUSH_KEYS = {
    ("camera.detection", "person"): "PUSH_DETECTION_PERSON",
    ("camera.detection", "animal"): "PUSH_DETECTION_ANIMAL",
    ("camera.detection", "any_motion"): "PUSH_DETECTION_MOTION",
    ("camera.status", "disconnected"): "PUSH_CAMERA_DISCONNECTED",
    ("camera.status", "connected"): "PUSH_CAMERA_RECONNECTED",
}


class EventBus:
    """Durable, ordered events with long-poll wake-up."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: set[asyncio.Future[None]] = set()
        self._listeners: list[Any] = []

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def add_listener(self, listener: Any) -> None:
        """``listener(kind, payload)`` coroutine function, run on the loop."""
        self._listeners.append(listener)

    def publish(self, kind: str, payload: dict[str, Any]) -> int:
        """Record an event. Safe to call from any thread."""
        seq = self._store.add_event(kind, payload)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._wake, kind, payload)
        return seq

    def _wake(self, kind: str, payload: dict[str, Any]) -> None:
        for waiter in list(self._waiters):
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()
        for listener in self._listeners:
            task = asyncio.ensure_future(listener(kind, payload))
            task.add_done_callback(_log_task_error)

    async def wait(self, after: int, timeout: float) -> list[dict[str, Any]]:
        """Events newer than ``after``; waits up to ``timeout`` when none yet."""
        events = self._store.events_after(after)
        if events or timeout <= 0:
            return events
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            await asyncio.wait_for(waiter, timeout)
        except asyncio.TimeoutError:
            return []
        finally:
            self._waiters.discard(waiter)
        return self._store.events_after(after)


def _log_task_error(task: asyncio.Future[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        _LOGGER.warning("Event listener failed: %s", type(task.exception()).__name__)


def build_push_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The APNs body for an event, or None when that event is not announced."""
    qualifier = payload.get("type") if kind == "camera.detection" else payload.get("status")
    key = PUSH_KEYS.get((kind, str(qualifier)))
    if key is None:
        return None
    return {
        "aps": {
            "alert": {"loc-key": key, "loc-args": [str(payload.get("serial", ""))]},
            "sound": "default",
            "thread-id": str(payload.get("camera_id", "")),
        },
        "eyesedge": {"kind": kind, "camera_id": payload.get("camera_id")},
    }


class PushSender:
    """Sends Apple push notifications with a provider token (.p8 key)."""

    def __init__(self, settings: Settings, store: Store) -> None:
        self._store = store
        self._key_id = settings.apns_key_id
        self._team_id = settings.apns_team_id
        self._bundle_id = settings.apns_bundle_id
        self._key_file = settings.secret("RELAY_APNS_KEY_FILE")
        self._jwt: tuple[str, float] | None = None
        self._client: Any = None

    @property
    def enabled(self) -> bool:
        return bool(self._key_id and self._team_id and self._bundle_id and self._key_file)

    def _provider_token(self) -> str:
        now = time.time()
        if self._jwt and now - self._jwt[1] < APNS_JWT_TTL_S:
            return self._jwt[0]
        key = serialization.load_pem_private_key(
            Path(self._key_file).expanduser().read_bytes(), password=None
        )
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ValueError("APNs key must be an EC private key")

        def part(obj: dict[str, Any]) -> str:
            raw = json.dumps(obj, separators=(",", ":")).encode()
            return b64e(raw).replace("+", "-").replace("/", "_").rstrip("=")

        signing_input = f"{part({'alg': 'ES256', 'kid': self._key_id})}.{part({'iss': self._team_id, 'iat': int(now)})}"
        r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
        signature = b64e(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        token = signing_input + "." + signature.replace("+", "-").replace("/", "_").rstrip("=")
        self._jwt = (token, now)
        return token

    async def on_event(self, kind: str, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        body = build_push_payload(kind, payload)
        if body is None:
            return
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(http2=True, timeout=10)
        try:
            token = self._provider_token()
        except (OSError, ValueError) as exc:
            _LOGGER.warning("APNs key unusable: %s", type(exc).__name__)
            return
        for device in self._store.devices():
            apns = str(device.get("apns_token") or "")
            if not APNS_TOKEN_RE.match(apns):
                continue
            host = "api.sandbox.push.apple.com" if device.get("apns_sandbox") else "api.push.apple.com"
            try:
                response = await self._client.post(
                    f"https://{host}/3/device/{apns}",
                    json=body,
                    headers={
                        "authorization": f"bearer {token}",
                        "apns-topic": self._bundle_id,
                        "apns-push-type": "alert",
                        "apns-priority": "10",
                    },
                )
            except httpx.HTTPError as exc:
                _LOGGER.warning("APNs unreachable: %s", type(exc).__name__)
                continue
            if response.status_code in (400, 410):
                reason = ""
                try:
                    reason = str(response.json().get("reason", ""))
                except ValueError:
                    pass
                if response.status_code == 410 or reason == "BadDeviceToken":
                    self._store.set_push_token(str(device["id"]), "", True)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

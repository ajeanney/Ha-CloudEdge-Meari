"""Relay authentication: pairing, proof of key, short-lived tokens, throttling.

The model, in order:

1. **Pairing** happens once, with a one-time code printed on the relay itself
   (so it needs physical presence). The device hands over two public keys; the
   private halves never leave its Secure Enclave.
2. **Login** is a challenge the device signs. Nothing replayable crosses the
   wire and the relay holds no password.
3. **Access tokens** are random, live 15 minutes, and are kept only as hashes
   in memory: a database theft or a restart yields no usable token.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import crypto
from .store import Store

PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
PAIRING_CODE_LEN = 20  # 20 symbols x 5 bits = 100 bits
MAX_PENDING_CHALLENGES = 2048
AUDIT_MAX_BYTES = 5 * 1024 * 1024
MAX_TOKENS_PER_DEVICE = 4


class AuthError(Exception):
    """Authentication failed. The message is safe to return to the client."""

    def __init__(self, code: str, status: int = 401) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class RateLimiter:
    """Sliding-window limiter keyed by an arbitrary string."""

    def __init__(self, max_keys: int = 4096) -> None:
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
                while len(self._hits) > self._max_keys:
                    self._hits.popitem(last=False)
            else:
                self._hits.move_to_end(key)
            while hits and now - hits[0] > window:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True

    def retry_after(self, key: str, window: float) -> int:
        with self._lock:
            hits = self._hits.get(key)
            if not hits:
                return 1
            return max(1, int(window - (time.monotonic() - hits[0])) + 1)


@dataclass
class _Token:
    device_id: str
    expires_at: float


class AuditLog:
    """Append-only JSON lines: who did what, never with a secret in it."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)

    def write(self, action: str, **fields: Any) -> None:
        entry = {"ts": int(time.time()), "action": action}
        entry.update({k: v for k, v in fields.items() if v is not None})
        line = json.dumps(entry, separators=(",", ":"), ensure_ascii=True)
        with self._lock:
            try:
                if self._path.stat().st_size > AUDIT_MAX_BYTES:  # keep one previous file
                    os.replace(self._path, self._path.with_suffix(".log.1"))
                    os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT, 0o600))
            except OSError:
                pass
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")


def generate_pairing_code() -> str:
    raw = os.urandom(PAIRING_CODE_LEN)
    return "".join(PAIRING_ALPHABET[b % len(PAIRING_ALPHABET)] for b in raw)


def normalize_pairing_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch in PAIRING_ALPHABET)


def pairing_code_hash(code: str) -> str:
    return crypto.sha256_hex(b"EyesEdge-pairing-v1\n" + normalize_pairing_code(code).encode())


class AuthService:
    """Pairing, challenges and access tokens."""

    def __init__(
        self,
        store: Store,
        audit: AuditLog,
        *,
        token_ttl: int,
        challenge_ttl: int,
        pairing_ttl: int,
        max_devices: int,
    ) -> None:
        self._store = store
        self._audit = audit
        self._token_ttl = token_ttl
        self._challenge_ttl = challenge_ttl
        self._pairing_ttl = pairing_ttl
        self._max_devices = max_devices
        self._lock = threading.Lock()
        self._challenges: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._tokens: dict[str, _Token] = {}

    # --- pairing -----------------------------------------------------------

    def new_pairing_code(self) -> tuple[str, int]:
        """Create a one-time code (operator action, from the relay's console)."""
        code = generate_pairing_code()
        expires_at = int(time.time()) + self._pairing_ttl
        self._store.add_pairing_code(pairing_code_hash(code), expires_at)
        self._audit.write("pairing.code_created", expires_at=expires_at)
        return code, expires_at

    def pair(
        self, code: str, name: str, signing_key: bytes, encryption_key: bytes, ip: str
    ) -> str:
        """Exchange a valid one-time code for a device identity."""
        now = int(time.time())
        # Validate the keys first: a malformed request must not burn a code.
        crypto.load_p256_public_key(signing_key)
        crypto.load_p256_public_key(encryption_key)
        if signing_key == encryption_key:
            raise AuthError("keys_must_differ", 400)
        if not self._store.consume_pairing_code(pairing_code_hash(code), now):
            # No lock-out here: a 100-bit code cannot be guessed at 5 tries a
            # minute, and a lock-out would let anyone on the network block pairing.
            self._audit.write("pairing.rejected", ip=ip)
            raise AuthError("invalid_pairing_code", 403)
        if self._store.device_count() >= self._max_devices:
            self._audit.write("pairing.refused_full", ip=ip)
            raise AuthError("too_many_devices", 409)
        if self._store.signing_key_exists(signing_key):
            raise AuthError("device_already_paired", 409)
        device_id = self._store.add_device(name, signing_key, encryption_key)
        self._audit.write("pairing.accepted", device=device_id, ip=ip)
        return device_id

    # --- challenge / token -------------------------------------------------

    def challenge(self, device_id: str) -> tuple[str, int]:
        """Issue a challenge. Unknown devices get one too (no enumeration)."""
        value = crypto.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            while self._challenges:  # insertion order is expiry order: drop the dead first
                oldest = next(iter(self._challenges))
                if self._challenges[oldest][1] >= now:
                    break
                del self._challenges[oldest]
            self._challenges[value] = (device_id, now + self._challenge_ttl)
            while len(self._challenges) > MAX_PENDING_CHALLENGES:
                self._challenges.popitem(last=False)
        return value, self._challenge_ttl

    def token(self, device_id: str, challenge: str, signature: bytes, ip: str) -> tuple[str, int]:
        """Trade a signed challenge for an access token."""
        with self._lock:
            pending = self._challenges.pop(challenge, None)  # single use, even on failure
        device = self._store.device(device_id)
        valid = (
            pending is not None
            and pending[0] == device_id
            and pending[1] >= time.monotonic()
            and device is not None
            and crypto.verify_signature(
                bytes(device["signing_key"]), crypto.auth_message(device_id, challenge), signature
            )
        )
        if not valid:
            self._audit.write("auth.rejected", device=device_id[:32], ip=ip)
            raise AuthError("authentication_failed", 401)
        value = crypto.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._tokens = {h: t for h, t in self._tokens.items() if t.expires_at > now}
            mine = sorted(
                (h for h, t in self._tokens.items() if t.device_id == device_id),
                key=lambda h: self._tokens[h].expires_at,
            )
            for stale in mine[: max(0, len(mine) - MAX_TOKENS_PER_DEVICE + 1)]:
                self._tokens.pop(stale, None)
            self._tokens[crypto.sha256_hex(value.encode())] = _Token(
                device_id, now + self._token_ttl
            )
        self._store.touch_device(device_id)
        self._audit.write("auth.accepted", device=device_id, ip=ip)
        return value, self._token_ttl

    def authenticate(self, bearer: str) -> str:
        """Return the device id behind a token, or raise."""
        if not bearer or len(bearer) > 128:
            raise AuthError("authentication_required", 401)
        digest = crypto.sha256_hex(bearer.encode())
        with self._lock:
            token = self._tokens.get(digest)
            if token is None or token.expires_at <= time.monotonic():
                self._tokens.pop(digest, None)
                raise AuthError("authentication_required", 401)
            device_id = token.device_id
        if self._store.device(device_id) is None:  # revoked meanwhile
            self.drop_tokens(device_id)
            raise AuthError("authentication_required", 401)
        return device_id

    def drop_tokens(self, device_id: str) -> None:
        with self._lock:
            self._tokens = {h: t for h, t in self._tokens.items() if t.device_id != device_id}

    def revoke(self, device_id: str, by: str) -> bool:
        ok = self._store.revoke_device(device_id)
        self.drop_tokens(device_id)
        if ok:
            self._audit.write("device.revoked", device=device_id, by=by)
        return ok

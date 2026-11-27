"""Relay storage: one private SQLite file.

Holds paired devices, cameras and their relay-side settings, the clip index
(the clip bytes themselves are sealed files in ``clips/``) and the event log.
Every query is parameterised; nothing here builds SQL from caller text.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    signing_key BLOB NOT NULL,
    encryption_key BLOB NOT NULL,
    apns_token TEXT NOT NULL DEFAULT '',
    apns_sandbox INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL DEFAULT 0,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pairing_codes (
    code_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cameras (
    id TEXT PRIMARY KEY,
    serial TEXT NOT NULL UNIQUE,
    display_serial TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    added INTEGER NOT NULL DEFAULT 0,
    needs_setup INTEGER NOT NULL DEFAULT 0,
    detection_enabled INTEGER NOT NULL DEFAULT 1,
    detection_type TEXT NOT NULL DEFAULT 'any_motion',
    clip_length INTEGER NOT NULL DEFAULT 30,
    auto_siren INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    camera_id TEXT NOT NULL,
    slot INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (camera_id, slot)
);
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    day TEXT NOT NULL,
    duration REAL NOT NULL,
    type TEXT NOT NULL,
    size INTEGER NOT NULL,
    state TEXT NOT NULL,
    content_nonce BLOB NOT NULL,
    thumb_nonce BLOB,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS clips_day ON clips (day, started_at);
CREATE TABLE IF NOT EXISTS clip_keys (
    clip_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    ephemeral BLOB NOT NULL,
    nonce BLOB NOT NULL,
    wrapped BLOB NOT NULL,
    PRIMARY KEY (clip_id, device_id)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
"""

CAMERA_SETTING_COLUMNS = ("detection_enabled", "detection_type", "clip_length", "auto_siren")
MAX_EVENTS = 2000


def new_id() -> str:
    return uuid.uuid4().hex


class Store:
    """Thread-safe access to the relay database."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        if not existed:
            os.chmod(path, 0o600)
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(SCHEMA)
        for suffix in ("-wal", "-shm"):
            side = Path(str(path) + suffix)
            if side.exists():
                os.chmod(side, 0o600)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _all(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, tuple(args)).fetchall()]

    def _one(self, sql: str, args: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(sql, tuple(args)).fetchone()
            return dict(row) if row else None

    def _run(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            return self._db.execute(sql, tuple(args)).rowcount

    # --- pairing codes -----------------------------------------------------

    def add_pairing_code(self, code_hash: str, expires_at: int) -> None:
        self._run("DELETE FROM pairing_codes WHERE expires_at < ? OR used = 1", (int(time.time()),))
        self._run(
            "INSERT INTO pairing_codes (code_hash, expires_at) VALUES (?, ?)",
            (code_hash, expires_at),
        )

    def consume_pairing_code(self, code_hash: str, now: int) -> bool:
        """Atomically burn a valid, unused code. True when it was valid."""
        return (
            self._run(
                "UPDATE pairing_codes SET used = 1 "
                "WHERE code_hash = ? AND used = 0 AND expires_at >= ?",
                (code_hash, now),
            )
            == 1
        )

    def pending_pairing_codes(self, now: int) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM pairing_codes WHERE used = 0 AND expires_at >= ?", (now,)
        )
        return int(row["n"]) if row else 0

    # --- devices -----------------------------------------------------------

    def add_device(self, name: str, signing_key: bytes, encryption_key: bytes) -> str:
        device_id = new_id()
        self._run(
            "INSERT INTO devices (id, name, signing_key, encryption_key, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (device_id, name, signing_key, encryption_key, int(time.time())),
        )
        return device_id

    def device(self, device_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT rowid AS seq, * FROM devices WHERE id = ? AND revoked = 0", (device_id,)
        )

    def devices(self) -> list[dict[str, Any]]:
        return self._all("SELECT rowid AS seq, * FROM devices WHERE revoked = 0 ORDER BY rowid")

    def device_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM devices WHERE revoked = 0")
        return int(row["n"]) if row else 0

    def signing_key_exists(self, signing_key: bytes) -> bool:
        return (
            self._one(
                "SELECT 1 AS x FROM devices WHERE signing_key = ? AND revoked = 0", (signing_key,)
            )
            is not None
        )

    def touch_device(self, device_id: str) -> None:
        self._run("UPDATE devices SET last_seen = ? WHERE id = ?", (int(time.time()), device_id))

    def set_push_token(self, device_id: str, token: str, sandbox: bool) -> None:
        self._run(
            "UPDATE devices SET apns_token = ?, apns_sandbox = ? WHERE id = ?",
            (token, 1 if sandbox else 0, device_id),
        )

    def revoke_device(self, device_id: str) -> bool:
        changed = self._run(
            "UPDATE devices SET revoked = 1, apns_token = '' WHERE id = ? AND revoked = 0",
            (device_id,),
        )
        self._run("DELETE FROM clip_keys WHERE device_id = ?", (device_id,))
        return changed == 1

    # --- cameras -----------------------------------------------------------

    def upsert_camera(self, serial: str, name: str, display_serial: str) -> str:
        row = self._one("SELECT id FROM cameras WHERE serial = ?", (serial,))
        if row is None and display_serial:
            # Same physical camera seen by another backend (cloud key vs local serial):
            # keep its row, its settings and its clips.
            row = self._one("SELECT id FROM cameras WHERE display_serial = ?", (display_serial,))
            if row:
                self._run("UPDATE cameras SET serial = ? WHERE id = ?", (serial, row["id"]))
        if row:
            self._run(
                "UPDATE cameras SET name = ?, display_serial = ? WHERE id = ?",
                (name, display_serial, row["id"]),
            )
            return str(row["id"])
        camera_id = new_id()
        self._run(
            "INSERT INTO cameras (id, serial, display_serial, name, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (camera_id, serial, display_serial, name, int(time.time())),
        )
        return camera_id

    def camera(self, camera_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM cameras WHERE id = ?", (camera_id,))

    def camera_by_serial(self, serial: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM cameras WHERE serial = ?", (serial,))

    def cameras(self, *, added: bool | None = None) -> list[dict[str, Any]]:
        if added is None:
            return self._all("SELECT * FROM cameras ORDER BY created_at, serial")
        return self._all(
            "SELECT * FROM cameras WHERE added = ? ORDER BY created_at, serial",
            (1 if added else 0,),
        )

    def set_camera_added(self, camera_id: str, added: bool) -> None:
        self._run("UPDATE cameras SET added = ? WHERE id = ?", (1 if added else 0, camera_id))

    def set_camera_needs_setup(self, camera_id: str, needs_setup: bool) -> None:
        self._run(
            "UPDATE cameras SET needs_setup = ? WHERE id = ?", (1 if needs_setup else 0, camera_id)
        )

    def update_camera_settings(self, camera_id: str, changes: dict[str, Any]) -> None:
        for column, value in changes.items():
            if column not in CAMERA_SETTING_COLUMNS:  # fixed allow-list, never caller SQL
                raise KeyError(column)
            self._run(f"UPDATE cameras SET {column} = ? WHERE id = ?", (value, camera_id))

    # --- positions ---------------------------------------------------------

    def positions(self, camera_id: str) -> list[dict[str, Any]]:
        return self._all(
            "SELECT slot, name FROM positions WHERE camera_id = ? ORDER BY slot", (camera_id,)
        )

    def save_position(self, camera_id: str, slot: int, name: str) -> None:
        self._run(
            "INSERT INTO positions (camera_id, slot, name) VALUES (?, ?, ?) "
            "ON CONFLICT (camera_id, slot) DO UPDATE SET name = excluded.name",
            (camera_id, slot, name),
        )

    def delete_position(self, camera_id: str, slot: int) -> bool:
        return (
            self._run("DELETE FROM positions WHERE camera_id = ? AND slot = ?", (camera_id, slot))
            == 1
        )

    # --- clips -------------------------------------------------------------

    def add_clip(self, clip: dict[str, Any], keys: list[dict[str, Any]]) -> None:
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute(
                    "INSERT INTO clips (id, camera_id, started_at, day, duration, type, size, "
                    "state, content_nonce, thumb_nonce, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?)",
                    (
                        clip["id"],
                        clip["camera_id"],
                        clip["started_at"],
                        clip["day"],
                        clip["duration"],
                        clip["type"],
                        clip["size"],
                        clip["content_nonce"],
                        clip.get("thumb_nonce"),
                        int(time.time()),
                    ),
                )
                for key in keys:
                    self._db.execute(
                        "INSERT INTO clip_keys (clip_id, device_id, ephemeral, nonce, wrapped) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (clip["id"], key["device_id"], key["ephemeral"], key["nonce"], key["wrapped"]),
                    )
                self._db.execute("COMMIT")
            except sqlite3.Error:
                self._db.execute("ROLLBACK")
                raise

    def clip(self, clip_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM clips WHERE id = ? AND state != 'deleted'", (clip_id,))

    def clip_key(self, clip_id: str, device_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM clip_keys WHERE clip_id = ? AND device_id = ?", (clip_id, device_id)
        )

    def list_clips(
        self,
        *,
        day: str | None,
        camera_id: str | None,
        clip_type: str | None,
        before: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM clips WHERE state != 'deleted'"
        args: list[Any] = []
        if day:
            sql += " AND day = ?"
            args.append(day)
        if camera_id:
            sql += " AND camera_id = ?"
            args.append(camera_id)
        if clip_type:
            sql += " AND type = ?"
            args.append(clip_type)
        if before is not None:
            sql += " AND started_at < ?"
            args.append(before)
        sql += " ORDER BY started_at DESC LIMIT ?"
        args.append(limit)
        return self._all(sql, args)

    def clip_days(self, month: str, camera_id: str | None) -> list[dict[str, Any]]:
        sql = (
            "SELECT day, COUNT(*) AS count FROM clips "
            "WHERE state != 'deleted' AND day LIKE ? ESCAPE '\\'"
        )
        args: list[Any] = [month + "-%"]
        if camera_id:
            sql += " AND camera_id = ?"
            args.append(camera_id)
        return self._all(sql + " GROUP BY day ORDER BY day", args)

    def set_clip_state(self, clip_id: str, state: str) -> None:
        self._run("UPDATE clips SET state = ? WHERE id = ?", (state, clip_id))
        if state != "ready":
            self._run("DELETE FROM clip_keys WHERE clip_id = ?", (clip_id,))

    def unreadable_clips(self) -> list[dict[str, Any]]:
        """Stored clips no paired device holds a key for any more."""
        return self._all(
            "SELECT id FROM clips WHERE state = 'ready' "
            "AND id NOT IN (SELECT clip_id FROM clip_keys)"
        )

    def ready_clips_oldest_first(self) -> list[dict[str, Any]]:
        return self._all("SELECT id, size FROM clips WHERE state = 'ready' ORDER BY started_at")

    def clips_older_than(self, cutoff: int) -> list[dict[str, Any]]:
        return self._all("SELECT id, state FROM clips WHERE started_at < ?", (cutoff,))

    def purge_clip(self, clip_id: str) -> None:
        self._run("DELETE FROM clip_keys WHERE clip_id = ?", (clip_id,))
        self._run("DELETE FROM clips WHERE id = ?", (clip_id,))

    # --- events ------------------------------------------------------------

    def add_event(self, kind: str, payload: dict[str, Any]) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO events (ts, kind, payload) VALUES (?, ?, ?)",
                (int(time.time()), kind, json.dumps(payload, separators=(",", ":"))),
            )
            seq = int(cur.lastrowid or 0)
            self._db.execute("DELETE FROM events WHERE seq <= ?", (seq - MAX_EVENTS,))
            return seq

    def events_after(self, seq: int, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT seq, ts, kind, payload FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
            (seq, limit),
        )
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def last_event_seq(self) -> int:
        row = self._one("SELECT COALESCE(MAX(seq), 0) AS seq FROM events")
        return int(row["seq"]) if row else 0

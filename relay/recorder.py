"""Detection clips: record on an alarm, seal for the paired devices, delete on receipt.

The privacy rules of the project live here:

* a clip **never exists in clear on disk**. ffmpeg writes it to a pipe, the
  relay holds it in memory just long enough to encrypt it, and only the
  sealed bytes are written;
* the content key is wrapped for each paired iPhone/iPad and then forgotten:
  the relay keeps no key able to read a stored clip back, so a stolen disk
  yields nothing;
* the moment a device confirms it saved the clip (``acknowledge``), the sealed
  file is erased from the relay. iCloud is then the only online copy;
* whatever was never fetched is erased after the retention period, and the
  oldest clips make room when the storage quota is reached.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import crypto
from .backend import BackendError, CameraBackend
from .events import EventBus
from .live import CameraHubs, FfmpegPipe
from .store import Store, new_id

_LOGGER = logging.getLogger(__name__)

MAX_CLIP_BYTES = 200 * 1024 * 1024
MIN_CLIP_BYTES = 2048
FIRST_BYTE_TIMEOUT_S = 25.0
CLIP_LENGTHS = (30, 60, 120)  # the same list as schemas.ClipLength


def erase(path: Path) -> None:
    """Remove a sealed file. Its content is ciphertext, so unlinking is enough."""
    try:
        path.unlink()
    except OSError:
        pass


class ClipService:
    """The sealed clip files and their index."""

    def __init__(self, store: Store, clips_dir: Path, quota_bytes: int) -> None:
        self._store = store
        self._dir = clips_dir
        self._quota = quota_bytes
        clips_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(clips_dir, 0o700)

    def content_path(self, clip_id: str) -> Path:
        return self._dir / f"{clip_id}.sealed"

    def thumbnail_path(self, clip_id: str) -> Path:
        return self._dir / f"{clip_id}.thumb"

    def save(
        self,
        *,
        camera_id: str,
        started_at: int,
        duration: float,
        clip_type: str,
        video: bytes,
        thumbnail: bytes | None,
        devices: list[dict[str, Any]],
    ) -> str:
        """Seal a clip for every paired device and index it."""
        clip_id = new_id()
        sealed = crypto.seal_blob(video, clip_id.encode() + b"|content")
        self.make_room(len(sealed.ciphertext))
        thumb_nonce = None
        self._write(self.content_path(clip_id), sealed.ciphertext)
        if thumbnail:
            thumb_nonce, thumb_ct = crypto.seal_with_key(
                sealed.key, thumbnail, clip_id.encode() + b"|thumbnail"
            )
            self._write(self.thumbnail_path(clip_id), thumb_ct)
        keys = []
        for device in devices:
            device_id = str(device["id"])
            wrapped = crypto.wrap_key_for_device(
                sealed.key,
                bytes(device["encryption_key"]),
                clip_id.encode() + b"|key|" + device_id.encode(),
            )
            keys.append(
                {
                    "device_id": device_id,
                    "ephemeral": wrapped.ephemeral_public,
                    "nonce": wrapped.nonce,
                    "wrapped": wrapped.wrapped,
                }
            )
        day = dt.datetime.fromtimestamp(started_at).strftime("%Y-%m-%d")
        self._store.add_clip(
            {
                "id": clip_id,
                "camera_id": camera_id,
                "started_at": started_at,
                "day": day,
                "duration": duration,
                "type": clip_type,
                "size": len(sealed.ciphertext),
                "content_nonce": sealed.nonce,
                "thumb_nonce": thumb_nonce,
            },
            keys,
        )
        return clip_id

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)

    def _erase_media(self, clip_id: str) -> None:
        erase(self.content_path(clip_id))
        erase(self.thumbnail_path(clip_id))

    def make_room(self, incoming: int) -> None:
        """Erase the oldest stored clips until ``incoming`` bytes fit in the quota."""
        ready = self._store.ready_clips_oldest_first()
        used = sum(int(row["size"]) for row in ready)
        for row in ready:
            if used + incoming <= self._quota:
                return
            self._erase_media(str(row["id"]))
            self._store.set_clip_state(str(row["id"]), "delivered")
            used -= int(row["size"])

    def acknowledge(self, clip_id: str) -> None:
        """A device saved the clip: erase the relay's copy, keep the index line."""
        self._erase_media(clip_id)
        self._store.set_clip_state(clip_id, "delivered")

    def delete(self, clip_id: str) -> None:
        self._erase_media(clip_id)
        self._store.set_clip_state(clip_id, "deleted")

    def purge(self, retention_days: int) -> int:
        """Erase everything older than the retention period."""
        cutoff = int(time.time()) - retention_days * 86400
        rows = self._store.clips_older_than(cutoff)
        for row in rows:
            self._erase_media(str(row["id"]))
            self._store.purge_clip(str(row["id"]))
        return len(rows)

    def sweep_orphans(self) -> None:
        """Erase what nobody can use: files the index no longer knows (after a
        crash) and clips whose every key holder has been unpaired."""
        for row in self._store.unreadable_clips():
            self.delete(str(row["id"]))
        for path in self._dir.iterdir():
            clip = self._store.clip(path.stem)
            if clip is None or clip["state"] != "ready":
                erase(path)


def _run(args: list[str], data: bytes, timeout: float) -> bytes:
    """Run a helper on in-memory data; returns its output, empty on failure."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
            args, input=data, capture_output=True, timeout=timeout, check=False
        )
    except (subprocess.TimeoutExpired, OSError):
        return b""
    return done.stdout


def _duration(video: bytes, fallback: float) -> float:
    """Length of the clip in seconds, from its video timestamps."""
    out = _run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "packet=pts_time", "-of", "csv=p=0", "-i", "pipe:0"],
        video, timeout=20,
    )
    stamps = []
    for line in out.decode("ascii", "replace").splitlines():
        try:
            stamps.append(float(line.strip().rstrip(",")))
        except ValueError:
            continue
    if len(stamps) < 2:
        return fallback
    return round(max(stamps) - min(stamps), 1)


class Recorder:
    """Turns a motion alarm into a sealed clip."""

    def __init__(
        self,
        *,
        store: Store,
        hubs: CameraHubs,
        clips: ClipService,
        bus: EventBus,
        backend: CameraBackend,
    ) -> None:
        self._store = store
        self._hubs = hubs
        self._clips = clips
        self._bus = bus
        self._backend = backend
        self._active: set[str] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def on_motion(self, serial: str, detection_type: str) -> None:
        """Backend callback; safe from any thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._spawn, serial, detection_type)

    def _spawn(self, serial: str, detection_type: str) -> None:
        task = asyncio.ensure_future(self._handle(serial, detection_type))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def recording(self, serial: str) -> bool:
        return serial in self._active

    async def _handle(self, serial: str, detection_type: str) -> None:
        camera = self._store.camera_by_serial(serial)
        if camera is None or not camera["added"] or not camera["detection_enabled"]:
            return
        if not self._store.devices():
            return  # nobody could ever decrypt it: do not record at all
        with self._lock:
            if serial in self._active:
                return  # one clip at a time per camera
            self._active.add(serial)
        # Announced now, not with the clip: the notification must not wait for the recording.
        self._bus.publish(
            "camera.detection",
            {
                "camera_id": str(camera["id"]),
                "serial": str(camera["display_serial"] or camera["serial"]),
                "type": detection_type,
                "detected_at": int(time.time()),
            },
        )
        try:
            await asyncio.to_thread(self._record, camera, detection_type)
        except Exception:
            _LOGGER.exception("Recording failed")
        finally:
            with self._lock:
                self._active.discard(serial)

    def _capture(self, serial: str, length: int) -> bytes:
        """Record ``length`` seconds from the camera into memory (fragmented MP4)."""

        def args() -> list[str]:
            try:
                codec = self._backend.state(serial).video_codec
            except BackendError:
                codec = "h264"
            tag = ["-tag:v", "hvc1"] if codec in {"hevc", "h265"} else []
            return [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts",
                "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy", "-bsf:a", "aac_adtstoasc", *tag,
                "-t", str(length), "-fs", str(MAX_CLIP_BYTES),
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-f", "mp4", "pipe:1",
            ]

        pipe = FfmpegPipe(args, capture_limit=MAX_CLIP_BYTES)
        unsubscribe = None
        try:
            preroll = self._hubs.preroll(serial)
            if preroll:
                pipe.feed(preroll)
            unsubscribe = self._hubs.subscribe(serial, pipe.feed)
            deadline = time.monotonic() + FIRST_BYTE_TIMEOUT_S
            while pipe.process is None and time.monotonic() < deadline:
                time.sleep(0.2)
            if pipe.process is None:
                return b""  # the camera never produced video
            deadline = time.monotonic() + length + 30
            while pipe.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.25)
        except BackendError:
            return b""
        finally:
            if unsubscribe is not None:
                unsubscribe()
            pipe.finish(timeout=15)
        return b"" if pipe.overflowed else pipe.output

    def _record(self, camera: dict[str, Any], detection_type: str) -> None:
        serial = str(camera["serial"])
        length = int(camera["clip_length"]) if int(camera["clip_length"]) in CLIP_LENGTHS else 30
        if shutil.which("ffmpeg") is None:
            return
        started_at = int(time.time()) - self._hubs.preroll_seconds(serial)
        video = self._capture(serial, length)
        if len(video) < MIN_CLIP_BYTES:
            return
        thumbnail = _run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "6", "-f", "mjpeg", "pipe:1"],
            video, timeout=30,
        )
        devices = self._store.devices()  # read now: a device unpaired meanwhile gets no key
        if not devices:
            return
        clip_id = self._clips.save(
            camera_id=str(camera["id"]),
            started_at=started_at,
            duration=_duration(video, float(length)),
            clip_type=detection_type,
            video=video,
            thumbnail=thumbnail if thumbnail[:2] == b"\xff\xd8" else None,
            devices=devices,
        )
        self._bus.publish(
            "clip.created",
            {
                "clip_id": clip_id,
                "camera_id": str(camera["id"]),
                "serial": str(camera["display_serial"] or camera["serial"]),
                "type": detection_type,
                "started_at": started_at,
            },
        )

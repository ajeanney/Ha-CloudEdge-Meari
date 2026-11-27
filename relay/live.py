"""Live viewing: one camera session shared by every consumer, served two ways.

* **HLS** (fragmented MP4) for the system player on iOS.
* **MPEG-TS** over one long HTTP response, for a low-latency custom player.

The camera is contacted only while somebody watches or a clip is recorded.
A live session is owned by the device that opened it and dies within a minute
unless that device keeps renewing it with its access token, so a leaked media
ticket is useless almost immediately.

HLS segments are the only video the relay ever writes in clear. They go to a
private, randomly named folder in memory-backed storage (never the disk on
Linux) and are removed when the session ends.
"""

from __future__ import annotations

import asyncio
import collections
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Callable

from . import crypto
from .backend import BackendError, CameraBackend, ChunkSink, StreamHandle
from .config import ConfigError

HLS_NAME_RE = re.compile(r"(index\.m3u8|init\.mp4|seg\d{1,9}\.m4s)")
HLS_CONTENT_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".mp4": "video/mp4",
    ".m4s": "video/iso.segment",
}
MAX_SESSION_AGE_S = 30 * 60
TS_QUEUE_CHUNKS = 512
PIPE_QUEUE_CHUNKS = 4096
SCRATCH_PREFIX = "eyesedge-live-"


def ram_scratch_base() -> Path | None:
    """A memory-backed directory this user may write to, if the system has one."""
    candidates = [os.environ.get("XDG_RUNTIME_DIR"), "/dev/shm"]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        try:
            if path.is_dir() and not path.is_symlink() and os.access(path, os.W_OK | os.X_OK):
                return path
        except OSError:
            continue
    return None


def make_scratch_dir(fallback: Path, allow_disk: bool) -> Path:
    """Create the private folder that holds live segments.

    ``mkdtemp`` gives a random name created exclusively with mode 0700, so no
    other local user can prepare the path in advance. Folders left by a
    crashed run are removed first, only when they are ours and real folders.
    """
    base = ram_scratch_base()
    if base is None:
        if not allow_disk:
            raise ConfigError(
                "No memory-backed scratch directory (XDG_RUNTIME_DIR or /dev/shm). "
                "Set RELAY_ALLOW_DISK_SCRATCH=1 to accept live segments on disk."
            )
        fallback.mkdir(parents=True, exist_ok=True)
        os.chmod(fallback, 0o700)
        base = fallback
    for stale in base.glob(SCRATCH_PREFIX + "*"):
        try:
            info = stale.lstat()
        except OSError:
            continue
        if stale.is_dir() and not stale.is_symlink() and info.st_uid == os.getuid():
            shutil.rmtree(stale, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=base))


class FfmpegPipe:
    """Feeds stream bytes to an ffmpeg process without ever blocking the feeder.

    With ``capture_limit`` the process output is kept in memory (never on
    disk) up to that many bytes; past it the process is stopped.
    """

    def __init__(
        self,
        args_factory: Callable[[], list[str]],
        cwd: Path | None = None,
        capture_limit: int | None = None,
    ) -> None:
        self._args_factory = args_factory
        self._cwd = cwd
        self._capture_limit = capture_limit
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=PIPE_QUEUE_CHUNKS)
        self._process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._output = bytearray()
        self.overflowed = False

    @property
    def process(self) -> subprocess.Popen | None:
        return self._process

    @property
    def output(self) -> bytes:
        return bytes(self._output)

    def feed(self, chunk: bytes) -> None:
        if self._closed:
            return
        with self._lock:
            if self._thread is None:  # started on the first byte: the codec is known by then
                self._process = subprocess.Popen(  # noqa: S603 - fixed arguments, no shell
                    self._args_factory(),
                    cwd=self._cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE if self._capture_limit else subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._thread = threading.Thread(target=self._write_loop, daemon=True)
                self._thread.start()
                if self._capture_limit:
                    self._reader = threading.Thread(target=self._read_loop, daemon=True)
                    self._reader.start()
        try:
            self._queue.put_nowait(chunk)
        except queue.Full:
            pass  # ffmpeg is stalled: drop rather than hold the camera thread

    def _write_loop(self) -> None:
        process = self._process
        assert process is not None and process.stdin is not None
        try:
            while True:
                chunk = self._queue.get()
                if chunk is None:
                    break
                process.stdin.write(chunk)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    def _read_loop(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None and self._capture_limit
        while True:
            chunk = process.stdout.read(256 * 1024)
            if not chunk:
                return
            if len(self._output) + len(chunk) > self._capture_limit:
                self.overflowed = True
                process.kill()
                return
            self._output += chunk

    def finish(self, timeout: float) -> int | None:
        """Close the input and wait for ffmpeg to end."""
        self._closed = True
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        process = self._process
        if process is None:
            return None
        try:
            code: int | None = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            code = None
        if self._reader is not None:
            self._reader.join(timeout=5)
        return code

    def kill(self) -> None:
        self._closed = True
        process = self._process
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass


@dataclass
class _Feed:
    sinks: list[ChunkSink] = field(default_factory=list)
    handle: StreamHandle | None = None
    preroll: collections.deque[tuple[float, bytes]] = field(default_factory=collections.deque)


class CameraHubs:
    """One camera stream per camera, however many consumers there are.

    ``subscribe`` and the function it returns may talk to the camera and can
    take seconds: call them from a worker thread, never from the event loop.
    """

    def __init__(self, backend: CameraBackend, preroll_seconds: int = 0) -> None:
        self._backend = backend
        self._preroll_seconds = preroll_seconds
        self._feeds: dict[str, _Feed] = {}
        self._holds: dict[str, Callable[[], None]] = {}
        self._lock = threading.RLock()

    def subscribe(self, serial: str, sink: ChunkSink) -> Callable[[], None]:
        """Start receiving the stream; returns the function that stops it."""
        with self._lock:
            feed = self._feeds.setdefault(serial, _Feed())
            feed.sinks.append(sink)
            if feed.handle is None:
                try:
                    feed.handle = self._backend.open_stream(
                        serial, lambda chunk, f=feed: self._dispatch(f, chunk)
                    )
                except BackendError:
                    feed.sinks.remove(sink)
                    raise

        def unsubscribe() -> None:
            handle: StreamHandle | None = None
            with self._lock:
                if sink in feed.sinks:
                    feed.sinks.remove(sink)
                if not feed.sinks:
                    handle, feed.handle = feed.handle, None
                    feed.preroll.clear()
            if handle is not None:
                handle.close()

        return unsubscribe

    def _dispatch(self, feed: _Feed, chunk: bytes) -> None:
        if self._preroll_seconds > 0:
            now = time.monotonic()
            feed.preroll.append((now, chunk))
            while feed.preroll and now - feed.preroll[0][0] > self._preroll_seconds:
                feed.preroll.popleft()
        for sink in list(feed.sinks):
            try:
                sink(chunk)
            except Exception:  # one broken consumer must not starve the others
                with self._lock:
                    if sink in feed.sinks:
                        feed.sinks.remove(sink)

    def hold(self, serial: str) -> None:
        """Keep a camera's stream open with nobody watching (keep-warm)."""
        with self._lock:
            if serial in self._holds:
                return
        release = self.subscribe(serial, lambda _chunk: None)
        with self._lock:
            self._holds[serial] = release

    def release(self, serial: str) -> None:
        with self._lock:
            release = self._holds.pop(serial, None)
        if release is not None:
            release()

    def held(self) -> list[str]:
        with self._lock:
            return list(self._holds)

    def preroll(self, serial: str) -> bytes:
        with self._lock:
            feed = self._feeds.get(serial)
            return b"".join(chunk for _t, chunk in feed.preroll) if feed else b""

    def preroll_seconds(self, serial: str) -> int:
        """How far back the buffered video of this camera reaches, in seconds."""
        with self._lock:
            feed = self._feeds.get(serial)
            if not feed or not feed.preroll:
                return 0
            return int(time.monotonic() - feed.preroll[0][0])

    def watching(self, serial: str) -> bool:
        feed = self._feeds.get(serial)  # lock-free read: safe to call from the event loop
        return bool(feed and feed.sinks)

    def close(self) -> None:
        with self._lock:
            feeds, self._feeds = list(self._feeds.values()), {}
            self._holds.clear()
        for feed in feeds:
            feed.sinks.clear()
            if feed.handle is not None:
                feed.handle.close()


@dataclass
class LiveSession:
    id: str
    device_id: str
    camera_id: str
    serial: str
    ticket_hash: str
    directory: Path
    created: float
    expires_at: float
    pipe: FfmpegPipe | None = None
    unsubscribers: list[Callable[[], None]] = field(default_factory=list)
    ts_clients: int = 0
    ended: bool = False


class LiveError(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class LiveService:
    """Creates, renews and ends live sessions, and serves their media.

    The lock only guards the session tables and is never held while talking
    to the camera or to ffmpeg, so the event loop can always take it at once.
    """

    def __init__(
        self,
        hubs: CameraHubs,
        backend: CameraBackend,
        run_dir: Path,
        *,
        session_ttl: int,
        max_sessions: int,
        allow_disk_scratch: bool = sys.platform == "darwin",
    ) -> None:
        self._hubs = hubs
        self._backend = backend
        self._root = make_scratch_dir(run_dir / "live", allow_disk_scratch)
        self._ttl = session_ttl
        self._max = max_sessions
        self._sessions: dict[str, LiveSession] = {}
        self._by_ticket: dict[str, str] = {}
        self._lock = threading.Lock()

    @property
    def root(self) -> Path:
        return self._root

    def _hls_args(self, serial: str) -> list[str]:
        args = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts",
            # Half the default look-ahead: the stream starts sooner, sound is still found.
            "-analyzeduration", "2500000",
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            # The camera's AAC arrives in ADTS framing, which MP4 refuses as is.
            "-bsf:a", "aac_adtstoasc",
        ]
        try:
            codec = self._backend.state(serial).video_codec
        except BackendError:
            codec = "h264"
        if codec in {"hevc", "h265"}:
            args += ["-tag:v", "hvc1"]  # the only HEVC tag Apple players accept
        return args + [
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
            "-hls_flags", "delete_segments+independent_segments",
            "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", "seg%d.m4s", "index.m3u8",
        ]

    def start(self, device_id: str, camera_id: str, serial: str) -> tuple[LiveSession, str]:
        """Open a session for this device on this camera (replacing its previous one).

        Blocking (it contacts the camera): run it in a worker thread.
        """
        if shutil.which("ffmpeg") is None:
            raise LiveError("stream_unavailable", 503)
        ticket = crypto.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            replaced = [
                self._detach(s) for s in list(self._sessions.values())
                if s.device_id == device_id and s.camera_id == camera_id
            ]
            if len(self._sessions) >= self._max:
                full = True
            else:
                full = False
                session = LiveSession(
                    id=crypto.token_urlsafe(12),
                    device_id=device_id,
                    camera_id=camera_id,
                    serial=serial,
                    ticket_hash=crypto.sha256_hex(ticket.encode()),
                    directory=self._root / crypto.token_urlsafe(12),
                    created=now,
                    expires_at=now + self._ttl,
                )
                self._sessions[session.id] = session  # the slot is reserved from here
                self._by_ticket[session.ticket_hash] = session.id
        for old in replaced:
            self._cleanup(old)
        if full:
            raise LiveError("too_many_live_sessions", 429)
        try:
            session.directory.mkdir(mode=0o700)
            session.pipe = FfmpegPipe(lambda: self._hls_args(serial), cwd=session.directory)
            recent = self._hubs.preroll(serial)
            if recent:
                session.pipe.feed(recent)  # the last seconds, so the playlist exists at once
            unsubscribe = self._hubs.subscribe(serial, session.pipe.feed)
        except (BackendError, OSError):
            with self._lock:
                self._detach(session)
            self._cleanup(session)
            raise
        with self._lock:
            session.unsubscribers.append(unsubscribe)
            raced = session.ended
        if raced:  # ended (unpaired, replaced) while the camera was being contacted
            self._cleanup(session)
            raise LiveError("live_session_not_found", 404)
        return session, ticket

    def get(self, session_id: str, device_id: str) -> LiveSession:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.device_id != device_id:
                raise LiveError("live_session_not_found", 404)
            return session

    def by_ticket(self, ticket: str) -> LiveSession:
        """Resolve a media ticket; unknown and expired look the same."""
        if not ticket or len(ticket) > 128:
            raise LiveError("not_found", 404)
        digest = crypto.sha256_hex(ticket.encode())
        with self._lock:
            session = self._sessions.get(self._by_ticket.get(digest, ""))
            if session is None or session.ended or session.expires_at <= time.monotonic():
                raise LiveError("not_found", 404)
            return session

    def keepalive(self, session_id: str, device_id: str) -> int:
        session = self.get(session_id, device_id)
        now = time.monotonic()
        with self._lock:
            if session.ended or now - session.created > MAX_SESSION_AGE_S:
                raise LiveError("live_session_not_found", 404)
            session.expires_at = now + self._ttl
        return self._ttl

    def _detach(self, session: LiveSession) -> LiveSession:
        """Forget a session at once (call with the lock held)."""
        session.ended = True
        self._sessions.pop(session.id, None)
        self._by_ticket.pop(session.ticket_hash, None)
        return session

    def _cleanup(self, session: LiveSession) -> None:
        """Release what a detached session held. Blocking; never under the lock."""
        with self._lock:
            unsubscribers, session.unsubscribers = session.unsubscribers, []
        for unsubscribe in unsubscribers:
            try:
                unsubscribe()
            except Exception:  # the camera side may already be gone
                pass
        if session.pipe is not None:
            session.pipe.kill()
        shutil.rmtree(session.directory, ignore_errors=True)

    def stop(self, session_id: str, device_id: str) -> None:
        """Blocking: run it in a worker thread."""
        session = self.get(session_id, device_id)
        with self._lock:
            self._detach(session)
        self._cleanup(session)

    def _end_where(self, predicate: Callable[[LiveSession], bool]) -> None:
        with self._lock:
            doomed = [self._detach(s) for s in list(self._sessions.values()) if predicate(s)]
        for session in doomed:
            self._cleanup(session)

    def stop_device(self, device_id: str) -> None:
        self._end_where(lambda s: s.device_id == device_id)

    def stop_camera(self, camera_id: str) -> None:
        self._end_where(lambda s: s.camera_id == camera_id)

    def reap(self) -> None:
        """End sessions nobody renewed. Blocking: run it in a worker thread."""
        now = time.monotonic()
        self._end_where(lambda s: s.expires_at <= now or now - s.created > MAX_SESSION_AGE_S)

    def close(self) -> None:
        self._end_where(lambda _s: True)
        shutil.rmtree(self._root, ignore_errors=True)

    def ready(self, session: LiveSession) -> bool:
        return (session.directory / "index.m3u8").exists()

    async def hls_file(self, session: LiveSession, name: str) -> tuple[bytes, str]:
        """Read one HLS file of a session; the name must match a fixed pattern exactly."""
        if not HLS_NAME_RE.fullmatch(name):
            raise LiveError("not_found", 404)
        path = session.directory / name
        if name == "index.m3u8":
            for _ in range(80):  # the first segment takes a few seconds to exist
                if path.exists() or session.ended:
                    break
                await asyncio.sleep(0.25)
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise LiveError("not_found", 404) from exc
        return data, HLS_CONTENT_TYPES[path.suffix]

    def claim_ts_slot(self, session: LiveSession) -> None:
        with self._lock:
            if session.ended:
                raise LiveError("not_found", 404)
            if session.ts_clients >= 2:
                raise LiveError("too_many_stream_clients", 429)
            session.ts_clients += 1

    async def ts_stream(self, session: LiveSession) -> AsyncIterator[bytes]:
        """Yield the raw MPEG-TS stream for as long as the session lives.

        The caller has claimed a slot with ``claim_ts_slot``. The camera
        subscription is registered on the session, so ending the session
        stops it even when the HTTP client has stopped reading.
        """
        loop = asyncio.get_running_loop()
        chunks: asyncio.Queue[bytes] = asyncio.Queue(maxsize=TS_QUEUE_CHUNKS)

        def push(chunk: bytes) -> None:
            try:
                chunks.put_nowait(chunk)
            except asyncio.QueueFull:
                pass  # a client too slow for live video loses data, not the server

        def sink(chunk: bytes) -> None:
            loop.call_soon_threadsafe(push, chunk)

        unsubscribe: Callable[[], None] | None = None
        try:
            unsubscribe = await asyncio.to_thread(self._hubs.subscribe, session.serial, sink)
            with self._lock:
                if session.ended:
                    raise LiveError("not_found", 404)
                session.unsubscribers.append(unsubscribe)
            while not session.ended and session.expires_at > time.monotonic():
                try:
                    yield await asyncio.wait_for(chunks.get(), timeout=2.0)
                except asyncio.TimeoutError:
                    continue
        except (BackendError, LiveError):
            return
        finally:
            with self._lock:
                session.ts_clients -= 1
                mine = unsubscribe is not None and unsubscribe in session.unsubscribers
                if mine:
                    session.unsubscribers.remove(unsubscribe)
            if unsubscribe is not None and (mine or session.ended):
                loop.run_in_executor(None, unsubscribe)  # idempotent; never block the loop

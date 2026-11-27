"""Camera backends: the one interface the relay drives, and a simulated camera.

The API layer never talks to a camera library directly. It calls a
:class:`CameraBackend`, whose methods are the *closed list* of things a client
may ask of a camera. There is deliberately no generic "read/write a device
setting" method: that is what keeps the Wi-Fi password, the video password and
the other raw device codes out of reach of the network.

All methods block; the API runs them in worker threads with a timeout.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable

DETECTION_TYPES = ("person", "animal", "any_motion")
PTZ_DIRECTIONS = ("left", "right", "up", "down")
QUALITIES = ("auto", "sd", "hd", "qhd")
MAX_POSITIONS = 6

MotionCallback = Callable[[str, str], None]  # (serial, detection type)
StatusCallback = Callable[[str, bool], None]  # (serial, online)
ChunkSink = Callable[[bytes], None]


class BackendError(Exception):
    """A camera operation failed. ``code`` is safe to show to the client."""

    def __init__(self, code: str, status: int = 502) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class NotSupported(BackendError):
    """This camera, or this backend, cannot do that."""

    def __init__(self, code: str = "not_supported") -> None:
        super().__init__(code, 501)


@dataclass(frozen=True)
class CameraInfo:
    """``serial`` is the backend's own key; ``display_serial`` is what the app shows."""

    serial: str
    name: str
    model: str = ""
    firmware: str = ""
    display_serial: str = ""


@dataclass
class CameraState:
    """What the relay knows about a camera right now. ``None`` = unknown."""

    online: bool | None = None
    light_on: bool | None = None
    siren_on: bool | None = None
    detection_enabled: bool | None = None
    detection_type: str | None = None
    auto_siren: bool | None = None
    quality: str = "auto"
    video_codec: str = "h264"


@dataclass(frozen=True)
class Capabilities:
    live: bool = True
    audio: bool = True
    talk: bool = False
    ptz: bool = False
    positions: bool = False
    siren: bool = False
    warning: bool = False
    light: bool = False
    detection_types: tuple[str, ...] = ("any_motion",)
    qualities: tuple[str, ...] = ("auto",)
    wifi_setup: bool = False
    restart: bool = False
    factory_reset: bool = False


class StreamHandle:
    """Returned by ``open_stream``; closing it stops the camera session."""

    def __init__(self, on_close: Callable[[], None]) -> None:
        self._on_close = on_close
        self._closed = False
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._on_close()


class CameraBackend(ABC):
    """Everything the relay may ask of the cameras."""

    @abstractmethod
    def start(self, on_motion: MotionCallback, on_status: StatusCallback) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def list_cameras(self) -> list[CameraInfo]: ...

    @abstractmethod
    def capabilities(self, serial: str) -> Capabilities: ...

    @abstractmethod
    def state(self, serial: str) -> CameraState: ...

    @abstractmethod
    def open_stream(self, serial: str, sink: ChunkSink) -> StreamHandle:
        """Start delivering MPEG-TS bytes to ``sink`` (called from a thread)."""

    def streams_locally(self, serial: str) -> bool:
        """True when this camera's video never leaves the home network.

        Only then may the relay keep the stream open all the time (instant
        start, clips that begin before the alarm): doing so through a vendor
        cloud would hold a remote session open permanently.
        """
        return False

    @abstractmethod
    def set_quality(self, serial: str, quality: str) -> None: ...

    @abstractmethod
    def snapshot(self, serial: str) -> bytes | None: ...

    @abstractmethod
    def set_light(self, serial: str, on: bool) -> None: ...

    @abstractmethod
    def set_siren(self, serial: str, on: bool) -> None: ...

    @abstractmethod
    def warning(self, serial: str) -> None:
        """Short deterrent: a burst of sound with the light flashing."""

    @abstractmethod
    def ptz(self, serial: str, direction: str) -> None: ...

    @abstractmethod
    def ptz_stop(self, serial: str) -> None: ...

    @abstractmethod
    def save_position(self, serial: str, slot: int, name: str) -> None: ...

    @abstractmethod
    def goto_position(self, serial: str, slot: int) -> None: ...

    @abstractmethod
    def delete_position(self, serial: str, slot: int) -> None: ...

    @abstractmethod
    def set_detection(self, serial: str, enabled: bool) -> None: ...

    @abstractmethod
    def set_detection_type(self, serial: str, detection_type: str) -> None: ...

    @abstractmethod
    def set_auto_siren(self, serial: str, on: bool) -> None: ...

    @abstractmethod
    def wifi_scan(self, serial: str) -> list[str]:
        """2.4 GHz network names the camera sees, strongest first."""

    @abstractmethod
    def wifi_connect(self, serial: str, ssid: str, password: str) -> None: ...

    @abstractmethod
    def wifi_state(self, serial: str) -> str:
        """One of ``idle``, ``connecting``, ``connected``, ``failed``."""

    @abstractmethod
    def restart(self, serial: str) -> None: ...

    @abstractmethod
    def factory_reset(self, serial: str) -> None: ...


# --- simulated camera ------------------------------------------------------


@dataclass
class _FakeCamera:
    info: CameraInfo
    state: CameraState = field(default_factory=CameraState)
    wifi: str = "idle"
    positions: set[int] = field(default_factory=set)
    sinks: list[ChunkSink] = field(default_factory=list)
    process: subprocess.Popen | None = None
    reader: threading.Thread | None = None
    commands: list[str] = field(default_factory=list)


class FakeBackend(CameraBackend):
    """A simulated camera, for tests and for building the app without hardware.

    It behaves like the real backend from the API's point of view: a moving
    test pattern with a tone as the live stream, settings that stick, a Wi-Fi
    list, and motion events fired on demand (``trigger_motion``) or on a timer.
    """

    NETWORKS = ["Maison", "Maison-Invités", "Voisin-2G"]
    WRONG_PASSWORD = "mauvais-mot-de-passe"

    def __init__(self, serials: tuple[str, ...] = ("128565198", "128565207"), motion_interval: int = 0) -> None:
        self._cams = {
            s: _FakeCamera(
                CameraInfo(s, f"Caméra {s[-4:]}", "LC323-SIM", "sim-1.0"),
                CameraState(
                    online=True,
                    light_on=False,
                    siren_on=False,
                    detection_enabled=True,
                    detection_type="any_motion",
                    auto_siren=False,
                    quality="qhd",
                ),
            )
            for s in serials
        }
        self._lock = threading.RLock()
        self._on_motion: MotionCallback | None = None
        self._on_status: StatusCallback | None = None
        self._motion_interval = motion_interval
        self.local = False  # tests set it to exercise the keep-warm stream
        self._stop = threading.Event()
        self._timer: threading.Thread | None = None

    def _cam(self, serial: str) -> _FakeCamera:
        cam = self._cams.get(serial)
        if cam is None:
            raise BackendError("camera_not_found", 404)
        return cam

    def _online(self, serial: str) -> _FakeCamera:
        cam = self._cam(serial)
        if not cam.state.online:
            raise BackendError("camera_offline", 503)
        return cam

    # test / demo hooks ------------------------------------------------------

    def trigger_motion(self, serial: str, detection_type: str = "any_motion") -> None:
        if self._on_motion and self._cam(serial).state.detection_enabled:
            self._on_motion(serial, detection_type)

    def set_online(self, serial: str, online: bool) -> None:
        self._cam(serial).state.online = online
        if self._on_status:
            self._on_status(serial, online)

    def commands(self, serial: str) -> list[str]:
        return list(self._cam(serial).commands)

    # CameraBackend ----------------------------------------------------------

    def start(self, on_motion: MotionCallback, on_status: StatusCallback) -> None:
        self._on_motion, self._on_status = on_motion, on_status
        self._stop.clear()
        if self._motion_interval > 0:
            self._timer = threading.Thread(target=self._motion_loop, daemon=True)
            self._timer.start()

    def _motion_loop(self) -> None:
        kinds = ("person", "animal", "any_motion")
        index = 0
        while not self._stop.wait(self._motion_interval):
            serial = next(iter(self._cams))
            try:
                self.trigger_motion(serial, kinds[index % len(kinds)])
            except BackendError:
                pass
            index += 1

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for cam in self._cams.values():
                cam.sinks.clear()
                self._stop_process(cam)

    def list_cameras(self) -> list[CameraInfo]:
        return [c.info for c in self._cams.values()]

    def capabilities(self, serial: str) -> Capabilities:
        self._cam(serial)
        return Capabilities(
            ptz=True,
            positions=True,
            siren=True,
            warning=True,
            light=True,
            detection_types=DETECTION_TYPES,
            qualities=("auto", "sd", "qhd"),
            wifi_setup=True,
            restart=True,
            factory_reset=True,
        )

    def state(self, serial: str) -> CameraState:
        return self._cam(serial).state

    def streams_locally(self, serial: str) -> bool:
        return self.local and serial in self._cams

    def open_stream(self, serial: str, sink: ChunkSink) -> StreamHandle:
        cam = self._online(serial)
        if shutil.which("ffmpeg") is None:
            raise BackendError("stream_unavailable", 503)
        with self._lock:
            cam.sinks.append(sink)
            if cam.process is None:
                self._start_process(cam)

        def close() -> None:
            with self._lock:
                if sink in cam.sinks:
                    cam.sinks.remove(sink)
                if not cam.sinks:
                    self._stop_process(cam)

        return StreamHandle(close)

    def _start_process(self, cam: _FakeCamera) -> None:
        cam.process = subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-re",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-g", "15", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "32k",
                "-f", "mpegts", "pipe:1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        process = cam.process

        def pump() -> None:
            assert process.stdout is not None
            while True:
                chunk = process.stdout.read(188 * 64)
                if not chunk:
                    return
                for sink in list(cam.sinks):
                    try:
                        sink(chunk)
                    except Exception:  # a broken consumer must not stop the others
                        pass

        cam.reader = threading.Thread(target=pump, daemon=True)
        cam.reader.start()

    @staticmethod
    def _stop_process(cam: _FakeCamera) -> None:
        process, cam.process = cam.process, None
        if process is None:
            return
        process.kill()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        if process.stdout:
            process.stdout.close()

    def set_quality(self, serial: str, quality: str) -> None:
        self._online(serial).state.quality = quality

    def snapshot(self, serial: str) -> bytes | None:
        self._online(serial)
        if shutil.which("ffmpeg") is None:
            return None
        done = subprocess.run(  # noqa: S603
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", "testsrc2=size=640x360:rate=1", "-frames:v", "1",
                "-f", "mjpeg", "pipe:1",
            ],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False,
        )
        return done.stdout or None

    def set_light(self, serial: str, on: bool) -> None:
        cam = self._online(serial)
        cam.state.light_on = on
        cam.commands.append(f"light:{int(on)}")

    def set_siren(self, serial: str, on: bool) -> None:
        cam = self._online(serial)
        cam.state.siren_on = on
        cam.commands.append(f"siren:{int(on)}")

    def warning(self, serial: str) -> None:
        self._online(serial).commands.append("warning")

    def ptz(self, serial: str, direction: str) -> None:
        self._online(serial).commands.append(f"ptz:{direction}")

    def ptz_stop(self, serial: str) -> None:
        self._online(serial).commands.append("ptz:stop")

    def save_position(self, serial: str, slot: int, name: str) -> None:
        cam = self._online(serial)
        cam.positions.add(slot)
        cam.commands.append(f"position:save:{slot}")

    def goto_position(self, serial: str, slot: int) -> None:
        cam = self._online(serial)
        if slot not in cam.positions:
            raise BackendError("position_not_found", 404)
        cam.commands.append(f"position:goto:{slot}")

    def delete_position(self, serial: str, slot: int) -> None:
        cam = self._cam(serial)
        cam.positions.discard(slot)
        cam.commands.append(f"position:delete:{slot}")

    def set_detection(self, serial: str, enabled: bool) -> None:
        self._online(serial).state.detection_enabled = enabled

    def set_detection_type(self, serial: str, detection_type: str) -> None:
        self._online(serial).state.detection_type = detection_type

    def set_auto_siren(self, serial: str, on: bool) -> None:
        self._online(serial).state.auto_siren = on

    def wifi_scan(self, serial: str) -> list[str]:
        self._online(serial)
        return list(self.NETWORKS)

    def wifi_connect(self, serial: str, ssid: str, password: str) -> None:
        cam = self._online(serial)
        cam.commands.append("wifi:connect")
        if ssid not in self.NETWORKS or password == self.WRONG_PASSWORD:
            cam.wifi = "failed"
        else:
            cam.wifi = "connected"

    def wifi_state(self, serial: str) -> str:
        return self._cam(serial).wifi

    def restart(self, serial: str) -> None:
        cam = self._online(serial)
        cam.commands.append("restart")

    def factory_reset(self, serial: str) -> None:
        cam = self._online(serial)
        cam.commands.append("factory_reset")
        cam.wifi = "idle"
        time.sleep(0)  # yield; the real camera goes offline here

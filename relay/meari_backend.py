"""Meari / CloudEdge backend: drives the real camera through the forked library.

Three decisions shape this file:

* **No local port.** The library normally serves the video on a TCP socket.
  Here that socket is replaced by an in-process hub, so the only way to the
  video is through the relay's authenticated API.
* **A closed command map.** Each API verb maps to named device codes below.
  The codes that carry secrets (Wi-Fi password 243, video password 217, ONVIF
  password 122) are never read back, and no generic get/set is offered.
* **No image fetched from the vendor.** The library's alarm-snapshot download
  is switched off; the relay records its own clip instead.

Codes marked "to validate" could not be exercised while the camera was off;
see the functional test booklet.
"""

from __future__ import annotations

import asyncio
import collections
import importlib
import json
import logging
import sys
import threading
import time
import types
from typing import Any, Callable

from .backend import (
    BackendError,
    CameraBackend,
    CameraInfo,
    CameraState,
    Capabilities,
    ChunkSink,
    MotionCallback,
    NotSupported,
    StatusCallback,
    StreamHandle,
)
from .config import REPO_ROOT, Settings

_LOGGER = logging.getLogger(__name__)

# --- device code map (single source of truth) -------------------------------
CODE_MOTION_ENABLE = "106"
CODE_HUMAN_DET = "108"
CODE_AI_TYPES = "234"  # JSON {"car","person","packageAi","pet"}            (to validate)
CODE_AUTO_ALARM = "182"  # siren + flash on every detection                 (to validate)
CODE_AUTO_ALARM_TYPE = "183"  # 0 sound, 1 light, 2 sound + strobe          (to validate)
CODE_SIREN = "823"  # action: manual siren 1/0                              (to validate)
CODE_SIREN_REMAINING = "1013"
CODE_LIGHT_STATUS = "1010"
CODE_PRESET = "848"  # saved positions: left unanswered by the LC323, never sent
CODE_RESTART = "800"  # action: soft reset                            (validated 2026-11-27)
CODE_FACTORY_RESET = "251"  # action: restore factory                       (to validate)
CODE_WIFI_SCAN = "804"  # action: list nearby networks                (validated 2026-11-27)
CODE_WIFI_SET = "243"  # {"s": ssid, "p": password} - write only            (to validate)
CODE_WIFI_STATE = "1030"
CODE_WIFI_NAME = "100"

PERSON_EVENTS = {"human body", "person", "face", "face detected", "visitor"}
ANIMAL_EVENTS = {"pet", "cat", "dog bark", "cat meow"}
STATUS_POLL_S = 30.0
RESTART_MIN_OFFLINE_S = 20.0
WARNING_BURST_S = 3.0
ONLINE_STATES = {"online", "dormancy"}


def classify_event(name: str) -> str:
    """Map a vendor alarm name to one of the app's three detection types."""
    key = name.strip().lower()
    if key in PERSON_EVENTS:
        return "person"
    if key in ANIMAL_EVENTS:
        return "animal"
    return "any_motion"


def parse_wifi_list(raw: Any) -> list[str]:
    """Extract network names from the camera's scan answer, strongest first.

    The LC323 answers ``{"ls":[{"s":"name","w":5,"f":"2.4","l":100}, ...]}``
    as a JSON string (``s`` name, ``f`` band, ``l`` level). Only 2.4 GHz
    networks are kept: the camera cannot join the others. Unknown shapes
    yield an empty list rather than an error.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    items = (raw.get("ls") or raw.get("r")) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    found: list[tuple[int, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("s") or item.get("ssid")
        if not isinstance(name, str) or not name.strip() or len(name) > 64:
            continue
        band = item.get("f")
        if band is not None and not str(band).startswith("2.4"):
            continue
        try:
            signal = int(item.get("l", item.get("t", 0)) or 0)
        except (TypeError, ValueError):
            signal = 0
        found.append((signal, name.strip()))
    found.sort(key=lambda pair: -pair[0])
    return list(dict.fromkeys(name for _signal, name in found))


def _load_library() -> dict[str, Any]:
    """Import the forked library without Home Assistant installed."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    if "homeassistant" not in sys.modules:
        ha = types.ModuleType("homeassistant")
        ha.__path__ = []  # type: ignore[attr-defined]
        core = types.ModuleType("homeassistant.core")
        core.HomeAssistant = type("HomeAssistant", (), {})  # type: ignore[attr-defined]
        core.callback = lambda func: func  # type: ignore[attr-defined]
        sys.modules["homeassistant"] = ha
        sys.modules["homeassistant.core"] = core
    base = REPO_ROOT / "custom_components" / "cloudplus"
    for name, path in (
        ("custom_components", REPO_ROOT / "custom_components"),
        ("custom_components.cloudplus", base),
    ):
        if name not in sys.modules:
            pkg = types.ModuleType(name)
            pkg.__path__ = [str(path)]  # type: ignore[attr-defined]
            sys.modules[name] = pkg
    prefix = "custom_components.cloudplus."
    return {
        "api": importlib.import_module(prefix + "api"),
        "coordinator": importlib.import_module(prefix + "coordinator"),
        "stream_server": importlib.import_module(prefix + "coordinator.stream_server"),
        "muxer": importlib.import_module(prefix + "coordinator.muxer"),
    }


class _NullSocket:
    """Stands in for a client socket; the hub only ever closes it."""

    def close(self) -> None:
        return None


def _make_hub_class(stream_server_mod: Any) -> type:
    """Build the in-process replacement for the library's TCP stream server."""
    base = stream_server_mod.StreamServer
    client_cls = stream_server_mod._Client
    queue_len = stream_server_mod.CLIENT_QUEUE_CHUNKS

    class InProcessHub(base):  # type: ignore[misc, valid-type]
        """Same fan-out and start-on-a-keyframe logic, but no socket at all."""

        def start(self) -> None:
            with self._lifecycle_lock:
                self._running = True
                self._port = 0

        def ensure_running(self) -> int:
            self.start()
            return 0

        def stop(self) -> None:
            with self._lifecycle_lock:
                self._running = False
            with self._lock:
                for client in self._clients:
                    client.event.set()
                self._clients.clear()
                self._bootstrap.reset()

        def subscribe(self, sink: ChunkSink) -> Callable[[], None]:
            """Deliver the stream to ``sink``; returns the unsubscribe function."""
            queue: collections.deque[bytes] = collections.deque(maxlen=queue_len)
            event = threading.Event()
            wait_generation = 0
            with self._lock:
                bootstrap = self._bootstrap.snapshot()
                target_generation = self._bootstrap_generation_unlocked() + 1
            if self._on_missing_bootstrap is not None:
                try:
                    if self._on_missing_bootstrap():
                        wait_generation = target_generation
                except (OSError, RuntimeError):
                    pass
            client = client_cls(_NullSocket(), queue, event, wait_generation)
            with self._lock:
                if wait_generation:
                    if self._bootstrap_generation_unlocked() >= wait_generation:
                        bootstrap = self._bootstrap.snapshot()
                        client.wait_generation = 0
                    else:
                        bootstrap = b""
                if bootstrap:
                    queue.append(bootstrap)
                    event.set()
                self._clients.append(client)
            alive = threading.Event()
            alive.set()

            def pump() -> None:
                while alive.is_set() and self._running:
                    event.wait(timeout=0.5)
                    event.clear()
                    while queue and alive.is_set():
                        try:
                            sink(queue.popleft())
                        except Exception:  # a failing consumer only loses itself
                            alive.clear()

            threading.Thread(target=pump, name="relay-hub-pump", daemon=True).start()

            def unsubscribe() -> None:
                alive.clear()
                with self._lock:
                    self._clients = [c for c in self._clients if c is not client]
                event.set()

            return unsubscribe

    return InProcessHub


class _Camera:
    """One real camera: its coordinator, its hub and what we last saw of it."""

    def __init__(self, device: dict[str, Any], coordinator: Any, hub: Any) -> None:
        self.device = device
        self.coordinator = coordinator
        self.hub = hub
        self.online: bool | None = None
        self.siren_on = False
        self.wifi_state = "idle"
        self.wifi_target = ""
        self.restarting_until = 0.0


class MeariBackend(CameraBackend):
    """The real camera, through the vendor cloud for signalling."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lib: dict[str, Any] | None = None
        self._api: Any = None
        self._cams: dict[str, _Camera] = {}
        self._on_motion: MotionCallback | None = None
        self._on_status: StatusCallback | None = None
        self._stop = threading.Event()
        self._poller: threading.Thread | None = None
        self._lock = threading.RLock()
        self.loop: asyncio.AbstractEventLoop | None = None

    # --- lifecycle ----------------------------------------------------------

    def start(self, on_motion: MotionCallback, on_status: StatusCallback) -> None:
        if self.loop is None:
            raise BackendError("backend_not_bound", 500)
        email = self._settings.secret("CLOUDEDGE_EMAIL")
        password = self._settings.secret("CLOUDEDGE_PASSWORD")
        if not email or not password:
            raise BackendError("vendor_credentials_missing", 500)
        self._on_motion, self._on_status = on_motion, on_status
        self._lib = _load_library()
        api = self._lib["api"].MeariApiClient(
            email=email, password=password, country_code="FR", phone_code="33",
            app_profile="cloudedge",
        )
        api.download_snapshot = lambda _url: None  # never fetch vendor-hosted images
        api.login()
        self._api = api
        hub_cls = _make_hub_class(self._lib["stream_server"])
        hass = types.SimpleNamespace(loop=self.loop, data={})
        for device in api.get_camera_devices():
            serial = str(device.get("snNum") or "")
            if not serial:
                continue
            coordinator = self._lib["coordinator"].CloudEdgeMeariCoordinator(
                hass=hass,
                api=api,
                device=device,
                video_password=self._settings.secret("CAMERA_PASSWORD") or None,
                initial_frame_grab=False,
                snapshot_conversion_enabled=True,
            )
            hub = hub_cls(coordinator._request_stream_bootstrap, "127.0.0.1")
            coordinator._stream_server = hub
            coordinator._muxer = self._lib["muxer"].FfmpegMuxer(hub.broadcast)
            self._hook_motion(serial, coordinator)
            self._cams[serial] = _Camera(device, coordinator, hub)
            try:
                coordinator.prefetch_lamp(api)
            except (OSError, RuntimeError, ValueError, KeyError):
                _LOGGER.warning("Settings prefetch failed for one camera")
            asyncio.run_coroutine_threadsafe(coordinator.async_start(), self.loop).result(15)
        self._stop.clear()
        self._poller = threading.Thread(target=self._poll_loop, name="relay-status", daemon=True)
        self._poller.start()

    def _hook_motion(self, serial: str, coordinator: Any) -> None:
        """Hear every alarm, not only the rising edge the library exposes."""
        original = coordinator._note_motion

        def note(motion_type: str, event_image: bytes | None = None) -> None:
            original(motion_type, None)
            if self._on_motion is not None:
                try:
                    self._on_motion(serial, classify_event(str(motion_type)))
                except Exception:
                    _LOGGER.exception("Motion handler failed")

        coordinator._note_motion = note

    def stop(self) -> None:
        self._stop.set()
        for cam in self._cams.values():
            try:
                if self.loop is not None and not self.loop.is_closed():
                    asyncio.run_coroutine_threadsafe(
                        cam.coordinator.async_stop(), self.loop
                    ).result(15)
            except Exception:
                _LOGGER.warning("Camera session did not stop cleanly")
        self._cams.clear()

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            for serial in list(self._cams):
                self._refresh_status(serial)
            self._stop.wait(STATUS_POLL_S)

    def _refresh_status(self, serial: str) -> bool:
        cam = self._cams.get(serial)
        if cam is None or self._api is None:
            return False
        if time.monotonic() < cam.restarting_until:
            return False  # the cloud still says "online" for a while after a restart order
        try:
            online = str(self._api.get_device_status(serial)).lower() in ONLINE_STATES
        except (OSError, RuntimeError, ValueError, KeyError):
            online = False
        changed = cam.online is not None and cam.online != online
        cam.online = online
        if changed and self._on_status is not None:
            self._on_status(serial, online)
        return online

    # --- helpers ------------------------------------------------------------

    def _cam(self, serial: str) -> _Camera:
        cam = self._cams.get(serial)
        if cam is None:
            raise BackendError("camera_not_found", 404)
        return cam

    def _online(self, serial: str) -> _Camera:
        cam = self._cam(serial)
        if not cam.online and not self._refresh_status(serial):
            raise BackendError("camera_offline", 503)
        return cam

    def _value(self, cam: _Camera, code: str) -> Any:
        return cam.coordinator.get_iot_value(code)

    def _int(self, cam: _Camera, code: str) -> int | None:
        raw = self._value(cam, code)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _has(self, cam: _Camera, code: str) -> bool:
        return self._value(cam, code) is not None

    def _set(self, cam: _Camera, code: str, value: Any) -> None:
        """Store a setting (through the cloud, which pushes it to the camera)."""
        try:
            ok = cam.coordinator.set_iot_value(code, value)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise BackendError("command_failed") from exc
        if not ok:
            raise BackendError("command_failed")

    def _action(self, serial: str, code: str, value: Any) -> None:
        """Run an action on the camera itself."""
        try:
            ok = self._api.send_device_action(serial, code, value)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise BackendError("command_failed") from exc
        if not ok:
            raise BackendError("command_failed")

    def _ai_types(self, cam: _Camera) -> dict[str, int] | None:
        raw = self._value(cam, CODE_AI_TYPES)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return None
        return raw if isinstance(raw, dict) else None

    # --- local access (used by the local backend) ---------------------------

    def local_endpoint(self, serial: str) -> tuple[str, str, bool]:
        """(address, ONVIF password, ONVIF enabled) as the camera last reported them."""
        self._cam(serial)
        try:
            values = self._api.get_device_iot_values(serial, ["121", "122", "126"])
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise BackendError("command_failed") from exc
        import base64
        import binascii

        raw = str(values.get("122") or "")
        try:
            password = base64.b64decode(raw, validate=True).decode()
        except (binascii.Error, ValueError, UnicodeDecodeError):
            password = raw
        try:
            enabled = int(values.get("121") or 0) == 1
        except (TypeError, ValueError):
            enabled = False
        return str(values.get("126") or ""), password, enabled

    def enable_local(self, serial: str) -> None:
        """Turn the camera's ONVIF service on (it only takes while the camera is online)."""
        self._set(self._online(serial), "121", 1)

    # --- CameraBackend ------------------------------------------------------

    def list_cameras(self) -> list[CameraInfo]:
        out = []
        for serial, cam in self._cams.items():
            dev = cam.device
            display = str(self._value(cam, "50") or dev.get("deviceID") or serial)
            model = str(self._value(cam, "63") or dev.get("deviceTypeName") or "")
            if "://" in model:  # the vendor sometimes puts a picture address there
                model = ""
            out.append(
                CameraInfo(
                    serial=serial,
                    name=str(dev.get("deviceName") or display),
                    model=model[:64],
                    firmware=str(self._value(cam, "52") or ""),
                    display_serial=display,
                )
            )
        return out

    def capabilities(self, serial: str) -> Capabilities:
        cam = self._cam(serial)
        coord = cam.coordinator
        types_ = ["any_motion"]
        ai = self._ai_types(cam)
        if self._has(cam, CODE_HUMAN_DET) or coord.supports_iot("person_det") or (ai and "person" in ai):
            types_.insert(0, "person")
        if ai and "pet" in ai:
            types_.insert(1 if "person" in types_ else 0, "animal")
        qualities = [label.lower() for label in coord.quality_profiles.values()]
        if coord.supports_auto_quality or not qualities:
            qualities.insert(0, "auto")
        siren = coord.supports_iot("siren") or self._has(cam, CODE_SIREN_REMAINING)
        light = coord.has_lamp or self._has(cam, CODE_LIGHT_STATUS)
        return Capabilities(
            talk=False,
            ptz=bool(coord.has_ptz),
            positions=False,  # the LC323 does not answer the preset code (tested 2026-11-27)
            siren=bool(siren),
            warning=bool(siren and light),
            light=bool(light),
            detection_types=tuple(types_),
            qualities=tuple(dict.fromkeys(qualities)),
            wifi_setup=True,
            restart=True,
            factory_reset=True,
        )

    def state(self, serial: str) -> CameraState:
        cam = self._cam(serial)
        coord = cam.coordinator
        ai = self._ai_types(cam) or {}
        if self._int(cam, CODE_HUMAN_DET) == 1 or int(ai.get("person", 0) or 0) == 1:
            detection_type = "person"
        elif int(ai.get("pet", 0) or 0) == 1:
            detection_type = "animal"
        else:
            detection_type = "any_motion"
        motion = self._int(cam, CODE_MOTION_ENABLE)
        auto = self._int(cam, CODE_AUTO_ALARM)
        remaining = self._int(cam, CODE_SIREN_REMAINING) or 0
        labels = coord.quality_profiles
        quality = labels.get(coord.vvp_quality, "auto").lower() if coord.vvp_quality is not None else "auto"
        light_known = coord.has_lamp or self._has(cam, CODE_LIGHT_STATUS)
        return CameraState(
            online=cam.online,
            light_on=(bool(coord.lamp_on) or self._int(cam, CODE_LIGHT_STATUS) == 1) if light_known else None,
            siren_on=cam.siren_on or remaining > 0,
            detection_enabled=None if motion is None else motion == 1,
            detection_type=detection_type,
            auto_siren=None if auto is None else auto == 1,
            quality=quality,
            video_codec=str(getattr(coord._video_codec, "value", coord._video_codec)).lower(),
        )

    def open_stream(self, serial: str, sink: ChunkSink) -> StreamHandle:
        cam = self._online(serial)
        unsubscribe = cam.hub.subscribe(sink)
        cam.coordinator.wake_camera()
        return StreamHandle(unsubscribe)

    def set_quality(self, serial: str, quality: str) -> None:
        cam = self._online(serial)
        coord = cam.coordinator
        if quality == "auto":
            if not coord.supports_auto_quality and coord.quality_profiles:
                raise NotSupported("quality_not_supported")
            coord.set_vvp_quality(None)
            return
        for profile_id, label in coord.quality_profiles.items():
            if label.lower() == quality:
                coord.set_vvp_quality(profile_id)
                return
        raise NotSupported("quality_not_supported")

    def snapshot(self, serial: str) -> bytes | None:
        return self._cam(serial).coordinator.get_latest_image()

    def set_light(self, serial: str, on: bool) -> None:
        cam = self._online(serial)
        try:
            ok = cam.coordinator.set_lamp(on)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise BackendError("command_failed") from exc
        if not ok:
            raise BackendError("command_failed")

    def set_siren(self, serial: str, on: bool) -> None:
        cam = self._online(serial)
        self._action(serial, CODE_SIREN, 1 if on else 0)
        cam.siren_on = on

    def warning(self, serial: str) -> None:
        """Emulated: siren and light together for a few seconds, then both off."""
        cam = self._online(serial)
        was_lit = bool(cam.coordinator.lamp_on)
        self.set_siren(serial, True)
        if not was_lit:
            self.set_light(serial, True)

        def release() -> None:
            for step in (lambda: self.set_siren(serial, False),
                         lambda: None if was_lit else self.set_light(serial, False)):
                try:
                    step()
                except BackendError:
                    _LOGGER.warning("Warning burst could not be released cleanly")

        timer = threading.Timer(WARNING_BURST_S, release)
        timer.daemon = True
        timer.start()

    def ptz(self, serial: str, direction: str) -> None:
        cam = self._online(serial)
        if not cam.coordinator.has_ptz:
            raise NotSupported("ptz_not_supported")
        if not cam.coordinator.ptz_move(direction):
            raise BackendError("command_failed")

    def ptz_stop(self, serial: str) -> None:
        cam = self._online(serial)
        if not cam.coordinator.has_ptz:
            raise NotSupported("ptz_not_supported")
        if not cam.coordinator.ptz_stop():
            raise BackendError("command_failed")

    def _preset(self, serial: str, slot: int, act: str, name: str = "") -> None:
        """Saved positions: not available on this camera.

        Field test of 2026-11-27: the LC323 leaves code 848 unanswered (the
        cloud returns a timeout) whatever the payload shape, and stops
        answering other requests for a few seconds afterwards. The vendor app
        must use another channel. Refused here so the camera is never sent it.
        """
        self._cam(serial)
        raise NotSupported("positions_not_supported")

    def save_position(self, serial: str, slot: int, name: str) -> None:
        self._preset(serial, slot, "set", name)

    def goto_position(self, serial: str, slot: int) -> None:
        self._preset(serial, slot, "goto")

    def delete_position(self, serial: str, slot: int) -> None:
        self._preset(serial, slot, "del")

    def set_detection(self, serial: str, enabled: bool) -> None:
        self._set(self._online(serial), CODE_MOTION_ENABLE, 1 if enabled else 0)

    def set_detection_type(self, serial: str, detection_type: str) -> None:
        cam = self._online(serial)
        if detection_type not in self.capabilities(serial).detection_types:
            raise NotSupported("detection_type_not_supported")
        if self._has(cam, CODE_HUMAN_DET):
            self._set(cam, CODE_HUMAN_DET, 1 if detection_type == "person" else 0)
        ai = self._ai_types(cam)
        if ai is not None:
            wanted = dict(ai)
            if "person" in wanted:
                wanted["person"] = 1 if detection_type == "person" else 0
            if "pet" in wanted:
                wanted["pet"] = 1 if detection_type == "animal" else 0
            self._set(cam, CODE_AI_TYPES, json.dumps(wanted, separators=(",", ":")))

    def set_auto_siren(self, serial: str, on: bool) -> None:
        cam = self._online(serial)
        if not self._has(cam, CODE_AUTO_ALARM):
            raise NotSupported("auto_siren_not_supported")
        if on and self._has(cam, CODE_AUTO_ALARM_TYPE):
            self._set(cam, CODE_AUTO_ALARM_TYPE, 0)
        self._set(cam, CODE_AUTO_ALARM, 1 if on else 0)

    def wifi_scan(self, serial: str) -> list[str]:
        self._online(serial)
        self._action(serial, CODE_WIFI_SCAN, 1)
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            try:
                values = self._api.get_device_iot_values(serial, [CODE_WIFI_SCAN])
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                raise BackendError("command_failed") from exc
            names = parse_wifi_list(values.get(CODE_WIFI_SCAN))
            if names:
                return names
            time.sleep(1.5)
        return []

    def wifi_connect(self, serial: str, ssid: str, password: str) -> None:
        cam = self._online(serial)
        payload = json.dumps({"s": ssid, "p": password}, separators=(",", ":"), ensure_ascii=False)
        cam.wifi_state, cam.wifi_target = "connecting", ssid
        try:
            self._action(serial, CODE_WIFI_SET, payload)
        except BackendError:
            cam.wifi_state = "failed"
            raise

    def wifi_state(self, serial: str) -> str:
        cam = self._cam(serial)
        if cam.wifi_state != "connecting":
            return cam.wifi_state
        try:
            values = self._api.get_device_iot_values(serial, [CODE_WIFI_NAME])
        except (OSError, RuntimeError, ValueError, KeyError):
            return "connecting"
        import base64
        import binascii

        raw = values.get(CODE_WIFI_NAME)
        current = ""
        if isinstance(raw, str):
            try:
                current = base64.b64decode(raw, validate=True).decode("utf-8", "replace")
            except (binascii.Error, ValueError):
                current = raw
        if current == cam.wifi_target and self._refresh_status(serial):
            cam.wifi_state = "connected"
        return cam.wifi_state

    def restart(self, serial: str) -> None:
        """Restart the camera and announce it.

        Field test of 2026-11-27: the LC323 leaves the network 2 seconds after
        the order and is back about 25 seconds later, faster than the status
        poll. So the relay itself reports it offline at once, then checks every
        few seconds until it answers again.
        """
        cam = self._online(serial)
        self._action(serial, CODE_RESTART, 1)
        cam.restarting_until = time.monotonic() + RESTART_MIN_OFFLINE_S
        cam.online = False
        if self._on_status is not None:
            self._on_status(serial, False)

        def watch() -> None:
            deadline = time.monotonic() + 240.0
            self._stop.wait(RESTART_MIN_OFFLINE_S)
            while not self._stop.is_set() and time.monotonic() < deadline:
                if self._refresh_status(serial):
                    return
                self._stop.wait(4.0)

        threading.Thread(target=watch, name="relay-restart-watch", daemon=True).start()

    def factory_reset(self, serial: str) -> None:
        self._online(serial)
        self._action(serial, CODE_FACTORY_RESET, 1)

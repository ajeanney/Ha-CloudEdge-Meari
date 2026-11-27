"""Local backend: the camera driven over the home network, with ONVIF and RTSP.

What goes local, and therefore keeps working with the camera cut off from the
Internet: live video and sound, movement, saved positions, motion detection,
restart, and whether the camera is there.

What the camera only offers through its vendor cloud: siren, light, the
on-camera detection type, Wi-Fi setup, factory reset. In **hybrid** mode those
are passed to the cloud backend; in pure **onvif** mode they are reported as
not supported, and the relay never contacts the vendor at all.

In hybrid mode the cloud is also what tells the relay the camera's current
address and ONVIF password, so nothing has to be typed in. In onvif mode both
come from the settings (give the camera a fixed address on the router).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
import time
from typing import Any

from .backend import (
    MAX_POSITIONS,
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
from .config import Settings
from .onvif import OnvifClient, OnvifError, Profile, motion_state
from .rtsp import RtspClient, RtspError

_LOGGER = logging.getLogger(__name__)

PTZ_SPEEDS = {"left": (-0.5, 0.0), "right": (0.5, 0.0), "up": (0.0, 0.5), "down": (0.0, -0.5)}
OFFLINE_AFTER_FAILURES = 3
RESTART_GRACE_S = 15.0
SUBSCRIPTION_S = 120
EVENT_WAIT_S = 1
EVENT_PAUSE_S = 1.0


HOME_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def is_home_address(host: str) -> bool:
    """True for an address of a home network: the only place a camera may live.

    An explicit list, not "is private": that would also let through 0.0.0.0,
    the loopback and the link-local range where cloud metadata services sit.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.version == 4 and any(address in network for network in HOME_NETWORKS)


def preset_name(slot: int) -> str:
    return f"eyesedge-{slot}"


class _Local:
    """One camera's local side."""

    def __init__(self, serial: str, client: OnvifClient, user: str, password: str, profiles: list[Profile]) -> None:
        self.serial = serial
        self.client = client
        self.user, self.password = user, password
        ordered = sorted(profiles, key=lambda p: p.width * p.height, reverse=True)
        self.profiles = {"qhd": ordered[0]}
        if len(ordered) > 1:
            self.profiles["sd"] = ordered[-1]
        self.quality = "qhd"
        self.online: bool | None = None
        self.motion: bool | None = None
        self.codec = ordered[0].encoding or "h264"
        self.sinks: list[ChunkSink] = []
        self.lock = threading.RLock()
        self.stream_thread: threading.Thread | None = None
        self.stream_stop = threading.Event()
        self.connection_stop = threading.Event()
        self.restarting_until = 0.0

    @property
    def profile(self) -> str:
        return self.profiles[self.quality].token

    @property
    def control_profile(self) -> str:
        return self.profiles["qhd"].token


class LocalBackend(CameraBackend):
    """ONVIF/RTSP first; the optional cloud backend for what only it can do."""

    def __init__(self, settings: Settings, cloud: CameraBackend | None = None) -> None:
        self._settings = settings
        self._cloud = cloud
        self._cams: dict[str, _Local] = {}
        self._infos: dict[str, CameraInfo] = {}
        self._on_motion: MotionCallback | None = None
        self._on_status: StatusCallback | None = None
        self._stop = threading.Event()
        self._muxer_cls: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    @loop.setter
    def loop(self, value: asyncio.AbstractEventLoop | None) -> None:
        self._loop = value
        if self._cloud is not None and hasattr(self._cloud, "loop"):
            self._cloud.loop = value  # type: ignore[attr-defined]

    # --- lifecycle ----------------------------------------------------------

    def start(self, on_motion: MotionCallback, on_status: StatusCallback) -> None:
        from .meari_backend import _load_library

        self._on_motion, self._on_status = on_motion, on_status
        self._muxer_cls = _load_library()["muxer"].FfmpegMuxer
        self._stop.clear()
        if self._cloud is not None:
            self._cloud.start(on_motion, self._cloud_status)
            for info in self._cloud.list_cameras():
                self._infos[info.serial] = info
                try:
                    self._attach_from_cloud(info.serial)
                except (BackendError, OnvifError) as exc:
                    _LOGGER.warning("No local access to one camera (%s); using the cloud for it", type(exc).__name__)
        else:
            self._attach_from_settings()
        for cam in self._cams.values():
            threading.Thread(target=self._monitor, args=(cam,), name="relay-local-monitor", daemon=True).start()

    def _client(self, host: str, password: str) -> OnvifClient:
        if not is_home_address(host):
            raise BackendError("camera_address_refused", 502)
        return OnvifClient(host, self._settings.onvif_port, self._settings.onvif_user, password)

    def _attach_from_cloud(self, serial: str) -> None:
        cloud: Any = self._cloud
        host, password, enabled = cloud.local_endpoint(serial)
        if not enabled:
            cloud.enable_local(serial)
            time.sleep(6)
            host, password, enabled = cloud.local_endpoint(serial)
            if not enabled:
                raise BackendError("local_access_disabled", 502)
        client = self._client(host, password)
        self._cams[serial] = _Local(serial, client, self._settings.onvif_user, password, self._profiles(client))

    def _attach_from_settings(self) -> None:
        host = self._settings.onvif_host
        password = self._settings.secret("RELAY_ONVIF_PASSWORD")
        if not host or not password:
            raise BackendError("local_camera_not_configured", 500)
        client = self._client(host, password)
        info = client_info(client)
        serial = info["serial"] or host
        self._infos[serial] = CameraInfo(serial, serial, info["model"], info["firmware"], serial)
        self._cams[serial] = _Local(serial, client, self._settings.onvif_user, password, self._profiles(client))

    @staticmethod
    def _profiles(client: OnvifClient) -> list[Profile]:
        profiles = client.profiles()
        if not profiles:
            raise OnvifError("no video profile")
        return profiles

    def stop(self) -> None:
        self._stop.set()
        for cam in self._cams.values():
            with cam.lock:
                cam.sinks.clear()
                cam.stream_stop.set()
                cam.connection_stop.set()
            cam.client.close()
        if self._cloud is not None:
            self._cloud.stop()
        self._cams.clear()

    # --- presence and motion ------------------------------------------------

    def _cloud_status(self, serial: str, online: bool) -> None:
        if serial not in self._cams and self._on_status is not None:
            self._on_status(serial, online)  # cloud-only camera: the cloud is all we know

    def _set_online(self, cam: _Local, online: bool) -> None:
        if online and time.monotonic() < cam.restarting_until:
            return
        previous, cam.online = cam.online, online
        if previous is not None and previous != online and self._on_status is not None:
            self._on_status(cam.serial, online)

    def _monitor(self, cam: _Local) -> None:
        """Listen for motion; the same exchange tells whether the camera is there."""
        subscription: str | None = None
        renew_at = 0.0
        failures = 0
        while not self._stop.is_set():
            try:
                if subscription is None:
                    subscription = cam.client.subscribe(SUBSCRIPTION_S)
                    renew_at = time.monotonic() + SUBSCRIPTION_S / 2
                # Short waits with a pause in between: while the camera holds an event
                # request it answers nothing else, so a long wait would delay a "stop
                # moving" or a "go to position" by as much.
                events = cam.client.pull(subscription, EVENT_WAIT_S)
                if time.monotonic() > renew_at:
                    cam.client.renew(subscription, SUBSCRIPTION_S)
                    renew_at = time.monotonic() + SUBSCRIPTION_S / 2
            except OnvifError:
                subscription = None
                failures += 1
                if failures >= OFFLINE_AFTER_FAILURES:
                    self._set_online(cam, False)
                    self._follow_address(cam)
                # Wait longer after each failure (3, 6, 12 ... 60 s): a camera that is
                # down, or that a request upsets, must never be hammered.
                self._stop.wait(min(3.0 * 2 ** min(failures - 1, 5), 60.0))
                continue
            failures = 0
            self._set_online(cam, True)
            for event in events:
                state = motion_state(event)
                if state is None:
                    continue
                cam.motion = state
                if state and self._on_motion is not None:
                    # Repeated while movement lasts: the recorder takes one clip at a
                    # time, so a long presence becomes consecutive clips.
                    self._on_motion(cam.serial, "any_motion")
            self._stop.wait(EVENT_PAUSE_S)
        if subscription is not None:
            cam.client.unsubscribe(subscription)

    def _follow_address(self, cam: _Local) -> None:
        """The router may have given the camera a new address: ask the cloud."""
        if self._cloud is None:
            return
        try:
            host, password, enabled = self._cloud.local_endpoint(cam.serial)  # type: ignore[attr-defined]
        except BackendError:
            return
        if enabled and host != cam.client.host and is_home_address(host):
            cam.client.close()
            cam.client = OnvifClient(host, self._settings.onvif_port, cam.user, password)
            cam.password = password

    # --- helpers ------------------------------------------------------------

    def _known(self, serial: str) -> None:
        if serial not in self._infos:
            raise BackendError("camera_not_found", 404)

    def _local(self, serial: str) -> _Local | None:
        self._known(serial)
        return self._cams.get(serial)

    def _reachable(self, serial: str) -> _Local | None:
        cam = self._local(serial)
        if cam is not None and not cam.online and not cam.client.ping():
            raise BackendError("camera_offline", 503)
        return cam

    def _cloud_or_refuse(self, code: str) -> Any:
        if self._cloud is None:
            raise NotSupported(code)
        return self._cloud

    @staticmethod
    def _run(action: Any, *args: Any) -> Any:
        try:
            return action(*args)
        except OnvifError as exc:
            raise BackendError("command_failed") from exc

    # --- CameraBackend ------------------------------------------------------

    def list_cameras(self) -> list[CameraInfo]:
        return list(self._infos.values())

    def capabilities(self, serial: str) -> Capabilities:
        cam = self._local(serial)
        cloud = self._cloud.capabilities(serial) if self._cloud is not None else None
        if cam is None:
            if cloud is None:
                raise BackendError("camera_not_found", 404)
            return cloud
        return Capabilities(
            live=True,
            audio=True,
            talk=False,
            ptz=True,
            positions=True,
            siren=bool(cloud and cloud.siren),
            warning=bool(cloud and cloud.warning),
            light=bool(cloud and cloud.light),
            detection_types=cloud.detection_types if cloud else ("any_motion",),
            qualities=tuple(cam.profiles),
            wifi_setup=bool(cloud and cloud.wifi_setup),
            restart=True,
            factory_reset=bool(cloud and cloud.factory_reset),
        )

    def state(self, serial: str) -> CameraState:
        cam = self._local(serial)
        state = CameraState()
        if self._cloud is not None:
            try:
                state = self._cloud.state(serial)
            except BackendError:
                pass
        if cam is not None:
            state.online = cam.online
            state.quality = cam.quality
            state.video_codec = cam.codec
        return state

    def open_stream(self, serial: str, sink: ChunkSink) -> StreamHandle:
        cam = self._reachable(serial)
        if cam is None:
            return self._cloud_or_refuse("stream_unavailable").open_stream(serial, sink)
        with cam.lock:
            cam.sinks.append(sink)
            if cam.stream_thread is None:
                cam.stream_stop = threading.Event()
                cam.stream_thread = threading.Thread(
                    target=self._stream, args=(cam, cam.stream_stop), name="relay-local-stream", daemon=True
                )
                cam.stream_thread.start()

        def close() -> None:
            with cam.lock:
                if sink in cam.sinks:
                    cam.sinks.remove(sink)
                if not cam.sinks:
                    cam.stream_stop.set()
                    cam.connection_stop.set()

        return StreamHandle(close)

    def streams_locally(self, serial: str) -> bool:
        return serial in self._cams

    def _stream(self, cam: _Local, stop: threading.Event) -> None:
        """Play the camera's RTSP stream into the muxer until nobody watches."""
        muxer = self._muxer_cls(lambda data: self._fan_out(cam, data))
        timing: dict[str, Any] = {"started": False, "last": None}

        def on_video(frame: bytes, stamp: int, key: bool) -> None:
            if not timing["started"]:
                if not key:
                    return  # a stream must begin on a full picture
                muxer.start(cam.codec, advertised_fps=20.0)
                timing["started"] = True
            interval = None
            if timing["last"] is not None:
                ticks = (stamp - timing["last"]) & 0xFFFFFFFF
                if 0 < ticks < 180000:
                    interval = ticks / 90000
            timing["last"] = stamp
            muxer.write_video(frame, pts_interval_s=interval)

        def on_audio(payload: bytes) -> None:
            if timing["started"]:
                muxer.write_audio(payload)

        failures = 0
        try:
            while not stop.is_set():
                with cam.lock:
                    cam.connection_stop = connection = threading.Event()
                    if stop.is_set():
                        break
                try:
                    port, path = cam.client.stream_location(cam.profile)
                    client = RtspClient(cam.client.host, port, path, cam.user, cam.password, on_video, on_audio)
                    client.run(connection)
                    if client.codec:
                        cam.codec = client.codec
                    failures = 0
                except (RtspError, OnvifError) as exc:
                    failures += 1
                    _LOGGER.warning("Local stream interrupted (%s)", type(exc).__name__)
                    stop.wait(min(2.0 * 2 ** min(failures - 1, 4), 30.0))  # 2, 4, 8 ... 30 s
                muxer.stop()  # a new connection (or quality) starts a clean stream
                timing.update(started=False, last=None)
        finally:
            muxer.stop()
            with cam.lock:
                if cam.stream_thread is threading.current_thread():
                    cam.stream_thread = None

    @staticmethod
    def _fan_out(cam: _Local, data: bytes) -> None:
        for sink in list(cam.sinks):
            try:
                sink(data)
            except Exception:  # a failing consumer only loses itself
                with cam.lock:
                    if sink in cam.sinks:
                        cam.sinks.remove(sink)

    def set_quality(self, serial: str, quality: str) -> None:
        cam = self._local(serial)
        if cam is None:
            return self._cloud_or_refuse("quality_not_supported").set_quality(serial, quality)
        wanted = "qhd" if quality == "auto" else quality
        if wanted not in cam.profiles:
            raise NotSupported("quality_not_supported")
        with cam.lock:
            changed, cam.quality = cam.quality != wanted, wanted
            if changed:
                cam.connection_stop.set()  # the stream loop reconnects on the other profile

    def snapshot(self, serial: str) -> bytes | None:
        self._known(serial)
        return self._cloud.snapshot(serial) if self._cloud is not None else None

    def set_light(self, serial: str, on: bool) -> None:
        self._known(serial)
        self._cloud_or_refuse("light_not_supported").set_light(serial, on)

    def set_siren(self, serial: str, on: bool) -> None:
        self._known(serial)
        self._cloud_or_refuse("siren_not_supported").set_siren(serial, on)

    def warning(self, serial: str) -> None:
        self._known(serial)
        self._cloud_or_refuse("warning_not_supported").warning(serial)

    def ptz(self, serial: str, direction: str) -> None:
        cam = self._reachable(serial)
        if cam is None:
            return self._cloud_or_refuse("ptz_not_supported").ptz(serial, direction)
        pan, tilt = PTZ_SPEEDS[direction]
        self._run(cam.client.move, cam.control_profile, pan, tilt)

    def ptz_stop(self, serial: str) -> None:
        cam = self._reachable(serial)
        if cam is None:
            return self._cloud_or_refuse("ptz_not_supported").ptz_stop(serial)
        self._run(cam.client.stop, cam.control_profile)

    def _positions_cam(self, serial: str, slot: int) -> _Local:
        cam = self._reachable(serial)
        if cam is None:
            raise NotSupported("positions_not_supported")
        if not 1 <= slot <= MAX_POSITIONS:
            raise BackendError("invalid_position", 400)
        return cam

    def save_position(self, serial: str, slot: int, name: str) -> None:
        cam = self._positions_cam(serial, slot)
        existing = self._run(cam.client.presets, cam.control_profile).get(preset_name(slot))
        self._run(cam.client.set_preset, cam.control_profile, preset_name(slot), existing)

    def goto_position(self, serial: str, slot: int) -> None:
        cam = self._positions_cam(serial, slot)
        token = self._run(cam.client.presets, cam.control_profile).get(preset_name(slot))
        if token is None:
            raise BackendError("position_not_found", 404)
        self._run(cam.client.goto_preset, cam.control_profile, token)

    def delete_position(self, serial: str, slot: int) -> None:
        cam = self._positions_cam(serial, slot)
        token = self._run(cam.client.presets, cam.control_profile).get(preset_name(slot))
        if token is not None:
            self._run(cam.client.remove_preset, cam.control_profile, token)

    def set_detection(self, serial: str, enabled: bool) -> None:
        """The relay itself stops recording; the camera setting follows when reachable."""
        self._known(serial)
        if self._cloud is not None:
            try:
                self._cloud.set_detection(serial, enabled)
            except BackendError:
                if serial not in self._cams:
                    raise

    def set_detection_type(self, serial: str, detection_type: str) -> None:
        self._known(serial)
        if self._cloud is None:
            if detection_type != "any_motion":
                raise NotSupported("detection_type_not_supported")
            return
        self._cloud.set_detection_type(serial, detection_type)

    def set_auto_siren(self, serial: str, on: bool) -> None:
        self._known(serial)
        self._cloud_or_refuse("auto_siren_not_supported").set_auto_siren(serial, on)

    def wifi_scan(self, serial: str) -> list[str]:
        self._known(serial)
        return self._cloud_or_refuse("wifi_setup_not_supported").wifi_scan(serial)

    def wifi_connect(self, serial: str, ssid: str, password: str) -> None:
        self._known(serial)
        self._cloud_or_refuse("wifi_setup_not_supported").wifi_connect(serial, ssid, password)

    def wifi_state(self, serial: str) -> str:
        self._known(serial)
        return self._cloud.wifi_state(serial) if self._cloud is not None else "idle"

    def restart(self, serial: str) -> None:
        cam = self._reachable(serial)
        if cam is None:
            return self._cloud_or_refuse("restart_not_supported").restart(serial)
        self._run(cam.client.reboot)
        cam.restarting_until = time.monotonic() + RESTART_GRACE_S
        previous, cam.online = cam.online, False
        if previous and self._on_status is not None:
            self._on_status(serial, False)

    def factory_reset(self, serial: str) -> None:
        self._known(serial)
        self._cloud_or_refuse("factory_reset_not_supported").factory_reset(serial)


def client_info(client: OnvifClient) -> dict[str, str]:
    try:
        return client.device_info()
    except OnvifError as exc:
        raise BackendError("camera_offline", 503) from exc

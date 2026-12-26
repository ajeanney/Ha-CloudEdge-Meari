"""Per-camera coordinator: worker, state machine, MPEG-TS mux and fan-out."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date
import logging
import subprocess
import threading
import time
from typing import Any, Callable, TYPE_CHECKING

from homeassistant.core import HomeAssistant

from ..api import MeariApiClient
from ..const import (
    CONF_MOTION_TIMEOUT,
    CONF_MOTION_WAKE,
    CONF_STREAM_HOST_MODE,
    CONF_STREAM_QUALITY,
    DEFAULT_MOTION_TIMEOUT,
    DOMAIN,
    STREAM_HOST_MODES,
)
from ..p2p_streamer import (
    ADAPTIVE_STREAM_ID,
    P2PStreamer,
    parse_quality_setting,
    stream_id_for_quality,
)
from ..p2p_streamer.sd_query import SdQuery, SdResult
from ..p2p_streamer.sd_clip import Preview, interval_duration
from ..p2p_streamer.sd_playback import RecordingInterval
from ..p2p_streamer.session_support import DIRECT_VIDEO_STALL_RESTART_S
from ..p2p_streamer.codecs import (
    CodecName,
    CodecParameterCache,
    codec_live_pacing_buffer,
    demuxer_for,
    detect_codec,
    is_keyframe,
    runtime_policy_for,
    startup_backlog_frames,
    uses_arrival_timed_mux,
    uses_timestamp_timed_mux,
)
from .iot import parse_capabilities, status_poll_interval, supports_power_management
from .motion import MotionEventListener
from .ffmpeg_util import video_to_jpeg
from .muxer import CameraFrameInterval, FfmpegMuxer
from .state import CoordinatorStateMixin
from .stream_server import StreamServer

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

IDLE_ADVERTISED_FPS = 15.0
IDLE_REFRESH_INTERVAL = 0.5
IDLE_NO_CLIENT_SLEEP = 1.0
IDLE_FRAME_RETRY_INITIAL_S = 20.0
IDLE_FRAME_RETRY_MAX_S = 180.0
IDLE_GRAB_WAKE_RETRY_S = 8.0
IDLE_GRAB_STREAM_RETRY_S = 1.5
BATTERY_POLL_INTERVAL = 300.0
LIVE_VIDEO_STALL_RESTART_S = 12.0
LIVE_STARTUP_STALL_RESTART_S = 25.0
LIVE_VIDEO_MIN_INTERVAL = 1.0 / 30.0
LIVE_ADAPTIVE_IPC_MUX_HOLD_S = 1.0
LIVE_ADAPTIVE_IPC_MUX_QUIET_S = 1.2
LIVE_P2P_VIDEO_GAP_S = 1.0
# Awake without live video for this long (wake, stall, reconnect): keep the
# still frame flowing so consumers like Frigate never see the stream die.
LIVE_STILL_BRIDGE_S = 3.0
SNAPSHOT_CARD_REFRESH_INTERVAL = 3.0
SNAPSHOT_CARD_REQUEST_TTL = 30.0


_MOTION_LISTENERS_LOCK = threading.Lock()


class SdCameraBusy(RuntimeError):
    """The camera worker has not become idle yet."""


class SdListRetryable(RuntimeError):
    """A read-only SD enumeration failed for a potentially transient reason."""


@dataclass
class _SdJob:
    day: date
    expires: float
    playback: bool
    by_month: bool = False
    exact_day: bool = False
    selected_interval: RecordingInterval | None = None
    future: Future[SdResult | Preview] | None = None
    cancel: threading.Event | None = None


class CloudEdgeMeariCoordinator(CoordinatorStateMixin):
    """Small runtime coordinator used by debug.py and camera entity."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: MeariApiClient,
        device: dict[str, Any],
        video_password: str | None = None,
        initial_frame_grab: bool = True,
        initial_grab_timeout: int = 45,
        snapshot_conversion_enabled: bool = True,
        snapshot_min_interval: float = 10.0,
        entry: "ConfigEntry | None" = None,
    ) -> None:
        self.hass = hass
        self._entry = entry
        # Shared by every camera of the account; self._api is only set while a
        # session runs on it.
        self._account_api = api
        self._device = device
        self._configured_video_password = (video_password or "").strip()
        self._video_password = self._configured_video_password
        self._video_e2ee_enabled: bool | None = None

        self._device_id = int(device.get("deviceID", 0) or 0)
        self._sn_num = str(device.get("snNum", ""))
        self._device_name = str(device.get("deviceName", self._sn_num) or self._sn_num)
        self._device_category = str(device.get("_category", "")).lower()
        self._capabilities = parse_capabilities(device)
        self._is_snap = self._device_category == "snap" or (
            self.is_doorbell and supports_power_management(self._capabilities, device)
        )
        self._iot_data: dict[int | str, Any] = {}

        self._available = False
        self._camera_awake = False
        self._latest_image: bytes | None = None
        self._latest_image_source = ""
        self._latest_image_generation = 0
        self._latest_image_updated_at = 0.0
        self._latest_video_kf: bytes | None = None
        self._snapshot_conversion_enabled = bool(snapshot_conversion_enabled)
        self._snapshot_convert_interval = max(1.0, float(snapshot_min_interval))
        self._last_snapshot_convert_time = 0.0
        self._snapshot_requested_until = 0.0
        self._snapshot_convert_lock = threading.Lock()
        self._motion_type = ""
        self._motion_detected = False
        self._last_motion_time = 0.0
        options = entry.options if entry else {}
        self._motion_wake_enabled = bool(options.get(CONF_MOTION_WAKE, True))
        self._motion_timeout = int(options.get(CONF_MOTION_TIMEOUT, DEFAULT_MOTION_TIMEOUT))
        self._status_poll_interval = status_poll_interval(options)
        host_mode = options.get(CONF_STREAM_HOST_MODE)
        self._stream_host_mode = host_mode if host_mode in STREAM_HOST_MODES else "ip"
        self._initial_frame_grab = bool(initial_frame_grab)
        self._initial_grab_timeout = max(30.0, float(initial_grab_timeout))

        self._battery_percent: int | None = None
        self._battery_charging = False
        self._has_lamp = False
        self._lamp_on = False
        self._iot_read_failures = 0
        self._has_ptz = self.supports_iot("ptz")

        self._sd_probe_lock = threading.Lock()
        self._sd_probe: _SdJob | None = None
        self._sd_probe_active = False
        self._running = False
        self._thread: threading.Thread | None = None
        self._stream_thread: threading.Thread | None = None
        self._idle_thread: threading.Thread | None = None
        self._api: MeariApiClient | None = None
        self._p2p_streamer: P2PStreamer | None = None
        self._last_p2p_diagnostics: dict[str, Any] = {}
        self._motion_listener: MotionEventListener | None = None
        self._motion_listener_unsub: Callable[[], None] | None = None
        self._wake_event = threading.Event()
        self._idle_stop = threading.Event()
        self._idle_frame_ready = threading.Event()
        self._idle_frame_refresh = threading.Event()
        self._idle_stream_reset = threading.Event()
        self._stream_restart = threading.Event()

        self._stream_server = StreamServer(
            self._request_stream_bootstrap, self._stream_bind_host
        )
        self._muxer = FfmpegMuxer(self._stream_server.broadcast)

        self._video_codec = CodecName.HEVC
        self._video_mux_target_fps = 15.0
        self._p2p_session_generation = 0
        self._stream_started_at = 0.0
        self._wake_active_at = 0.0
        self._last_p2p_video_time = 0.0
        self._last_p2p_audio_time = 0.0
        self._last_video_time = 0.0
        self._last_mux_video_mono = 0.0
        self._live_video_written_at = 0.0
        self._last_mux_video_timestamp_ms: int | None = None
        self._live_frame_interval = CameraFrameInterval()
        self._last_p2p_video_gap_time = 0.0
        self._live_mux_ready = False
        self._live_first_video_time = 0.0
        self._keep_live_mux_on_restart = False
        self._p2p_video_frames = 0
        self._live_deadline = 0.0
        self._idle_video_frame: bytes | None = None
        self._idle_video_codec = self._video_codec
        self._idle_frame_lock = threading.Lock()

        self._stream_idr_seed = b""
        self._stream_idr_collecting = False
        self._stream_idr_seed_generation = 0
        self._startup_safe_min_seed_generation = 0

        quality_setting = entry.options.get(CONF_STREAM_QUALITY) if entry else None
        self._vvp_quality: int | None = parse_quality_setting(device, quality_setting)
        self._codec_params = CodecParameterCache()
        self._stream_started_keyframe = False

        self._update_callbacks: list[Callable[[], None]] = []
        self._motion_callbacks: list[Callable[[], None]] = []
        self._sound_callbacks: list[Callable[[str], None]] = []
        self._ring_callbacks: list[Callable[[], None]] = []

    async def async_start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stream_server.start()
        self._start_idle_loop()
        self._available = True
        self._thread = threading.Thread(target=self._watch_loop, daemon=True)
        self._thread.start()
        self._fire_update()

    async def async_stop(self) -> None:
        self._running = False
        with self._sd_probe_lock:
            pending, self._sd_probe = self._sd_probe, None
            if pending is not None and pending.future is not None:
                pending.future.cancel()
        await self._run_blocking(self._stop_blocking)
        self._available = False
        self._set_camera_awake(False)
        self._fire_update()

    async def _run_blocking(self, func: Callable[[], None]) -> None:
        add_job = getattr(self.hass, "async_add_executor_job", None)
        if callable(add_job):
            await add_job(func)
        else:
            await asyncio.to_thread(func)

    def _stop_blocking(self) -> None:
        self._stop_motion_listener()
        self._idle_stop.set()
        self._stop_streamer(join_timeout=4)
        if self._idle_thread is not None:
            self._idle_thread.join(timeout=4)
            self._idle_thread = None
        if self._stream_thread is not None:
            self._stream_thread.join(timeout=4)
            self._stream_thread = None
        if self._thread is not None:
            self._thread.join(timeout=4)
            self._thread = None
        self._muxer.stop()
        self._stream_server.stop()

    def _watch_loop(self) -> None:
        while self._running:
            try:
                api = self._account_api
                api.relogin()
                self._api = api
                self._available = True
                self._fire_update()
                try:
                    self._start_motion_listener(api)
                    self._session_loop()
                finally:
                    self._stop_motion_listener()
                    self._stop_streamer(join_timeout=4)
                    self._api = None
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                _LOGGER.warning("Coordinator session loop failed: %s", exc)
            except Exception:  # pylint: disable=broad-exception-caught
                # This is the final boundary of a daemon thread. Letting an
                # unforeseen library/protocol exception escape would freeze
                # every entity at its last value until HA restarts.
                _LOGGER.exception("Unexpected coordinator session loop failure")
            self._available = False
            self._set_motion(False)
            self._set_camera_awake(False)
            self._fire_update()
            if self._running:
                time.sleep(2)

    def _session_loop(self) -> None:
        self._poll_status()
        if self._is_snap:
            self._snap_session_loop()
        else:
            self._ipc_session_loop()

    @property
    def supports_sd_probe(self) -> bool:
        """Expose the manual experiment only on modern COOAU battery cameras."""
        return (
            self._is_snap
            and str(getattr(self._account_api, "app_profile", "")).lower() == "cooau"
            and str(self._device.get("deviceP2P") or "").lower() != "ppcs"
        )

    def request_sd_probe(self, day: date, *, playback: bool = False) -> None:
        """Queue one read-only test for the existing idle camera worker."""
        self._queue_sd_job(_SdJob(day, time.monotonic() + 5.0, playback))

    async def async_sd_media(
        self, day: date, *, by_month: bool = False,
        selected_interval: RecordingInterval | None = None,
    ) -> SdResult | Preview:
        """Fetch selected SD data on the existing worker, not the HA event loop."""
        if by_month and selected_interval is not None:
            raise ValueError("Month searches cannot select a recording")
        future: Future[SdResult | Preview] = Future()
        cancel = threading.Event()
        self._queue_sd_job(_SdJob(
            day, time.monotonic() + 5.0, selected_interval is not None,
            by_month=by_month, exact_day=True, selected_interval=selected_interval,
            future=future, cancel=cancel,
        ))
        timeout = (85.0 if selected_interval is None else
                   100.0 + interval_duration(selected_interval) * 3)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
        except TimeoutError:
            cancel.set()
            raise RuntimeError("SD media request timed out") from None
        except asyncio.CancelledError:
            cancel.set()
            raise

    def _queue_sd_job(self, job: _SdJob) -> None:
        with self._sd_probe_lock:
            if not self.supports_sd_probe or not self._running or self._api is None:
                raise RuntimeError("SD test unavailable")
            if (
                self._sd_probe is not None
                or self._sd_probe_active
                or self._camera_awake
                or self._stream_server.client_count
                or self._wake_event.is_set()
                or time.monotonic() < self._live_deadline
                or (self._stream_thread is not None and self._stream_thread.is_alive())
                or self.charging_mode
            ):
                raise SdCameraBusy("SD test requires an idle camera")
            self._sd_probe = job

    def _run_pending_sd_probe(self) -> None:
        """Run exclusively on the coordinator watch thread, never beside live video."""
        with self._sd_probe_lock:
            pending = self._sd_probe
            self._sd_probe = None
            if pending is None:
                return
            day, expires, playback = pending.day, pending.expires, pending.playback
            future = pending.future
            if future is not None and not future.set_running_or_notify_cancel():
                return
            if (
                not self._running
                or self._api is None
                or time.monotonic() >= expires
                or time.monotonic() < self._live_deadline
                or self._camera_awake
                or self._stream_server.client_count
                or self._wake_event.is_set()
                or (self._stream_thread is not None and self._stream_thread.is_alive())
                or self.charging_mode
            ):
                _LOGGER.warning("SD test skipped: camera no longer idle")
                if future is not None:
                    future.set_exception(SdCameraBusy("Camera is not idle"))
                return
            self._sd_probe_active = True

        query = None
        streamer = None
        stage = "credentials"
        started_at = time.monotonic()
        try:
            query = SdQuery.from_cooau_device(
                day, self._device, by_month=pending.by_month,
                month_first=not pending.by_month,
                fallback_to_latest=not pending.exact_day,
                playback=playback, selected_interval=pending.selected_interval,
                storage_dir=self.hass.config.path(".storage") if pending.selected_interval is not None else None,
                cancelled=pending.cancel.is_set if pending.cancel is not None else None,
            )
            stage = "create_session"
            streamer = P2PStreamer(
                api=self._api,
                device=self._device,
                client_id=self.get_iot_value(1),
                sd_query=query,
                on_video=query.clip.add_video if query.clip is not None else None,
            )
            self._p2p_streamer = streamer
            if not self._running:
                raise RuntimeError("Camera stopped")
            stage = "session"
            streamer.run_session()
            stage = "result"
            intervals = query.result()
            if pending.by_month:
                _LOGGER.warning("SD month successful: %d recording days", len(intervals))
            else:
                _LOGGER.warning("SD test successful: %d recording intervals", len(intervals))
            if playback:
                stats = query.diagnostics
                _LOGGER.warning(
                    "SD playback test: video_frames=%d video_bytes=%d keyframes=%d "
                    "start_ack=%s stop_sent=%s stop_ack=%s",
                    stats["video_frames"], stats["video_bytes"], stats["keyframes"],
                    stats["playback_ack"], stats["stop_sent"], stats["stop_ack"],
                )
            if future is not None:
                if query.clip is not None:
                    stage = "remux"
                    if not stats["keyframes"] or not stats["stop_sent"]:
                        raise RuntimeError("SD playback not confirmed")
                    preview = query.clip.render(streamer.diagnostics["codec"])
                    _LOGGER.warning("SD recording ready: frames=%d codec=%s bytes=%d audio_samples=%d duration=%.2fs",
                                    preview.frames, preview.codec, preview.size,
                                    preview.audio_samples, preview.duration)
                    if pending.cancel is not None and pending.cancel.is_set():
                        preview.close()
                        raise RuntimeError("SD media request cancelled")
                    future.set_result(preview)
                else:
                    future.set_result(intervals)
        except (OSError, RuntimeError, ValueError, KeyError) as err:
            # Only fixed stage names and exception classes, no exception text.
            _LOGGER.warning("SD test failed: stage=%s exception=%s", stage, type(err).__name__)
            if future is not None and not future.done():
                # Only read-only enumeration may be retried, and never an auth
                # rejection, credential error, or failed playback/remux.
                diagnostics = query.diagnostics if query is not None else {}
                outcome = diagnostics.get("outcome")
                status = diagnostics.get("http_status")
                retryable = (
                    not playback and stage in ("session", "result")
                    and (outcome in ("timeout", "session_ended", "send_failed")
                         or (outcome == "invalid_response" and status == 200)
                         or (isinstance(err, OSError) and status is None))
                )
                error = SdListRetryable if retryable else RuntimeError
                future.set_exception(error("SD media request failed"))
        finally:
            if query is not None and query.clip is not None:
                query.clip.close()
            if future is not None and not future.done():
                future.set_exception(RuntimeError("SD media request ended"))
            _LOGGER.warning(
                "SD test diagnostic: duration=%.1fs query=%s",
                time.monotonic() - started_at,
                query.diagnostics if query is not None else "not_created",
            )
            self._p2p_streamer = None
            with self._sd_probe_lock:
                self._sd_probe_active = False

    def _snap_session_loop(self) -> None:
        self._poll_battery()
        if self._idle_grab_allowed and not self._idle_frame_ready.is_set():
            self._run_initial_frame_grab()

        last_battery_poll = time.monotonic()
        last_status_poll = time.monotonic()
        idle_retry_s = IDLE_FRAME_RETRY_INITIAL_S
        next_grab_retry = time.monotonic() + idle_retry_s
        while self._running:
            now = time.monotonic()
            if self._snap_housekeeping(now - last_battery_poll >= BATTERY_POLL_INTERVAL):
                self._poll_battery()
                last_battery_poll = now
            if now - last_status_poll >= self._status_poll_interval:
                self._poll_status()
                last_status_poll = now

            if (
                self._idle_grab_allowed
                and (
                    self._idle_frame_refresh.is_set()
                    or not self._idle_frame_ready.is_set()
                )
                and (self._idle_frame_refresh.is_set() or now >= next_grab_retry)
            ):
                self._idle_frame_refresh.clear()
                if self._run_initial_frame_grab():
                    self._stream_restart.clear()
                    idle_retry_s = IDLE_FRAME_RETRY_INITIAL_S
                else:
                    _LOGGER.warning(
                        "Idle frame unavailable for %s; retrying in %.0fs",
                        self._sn_num,
                        idle_retry_s,
                    )
                    idle_retry_s = min(
                        IDLE_FRAME_RETRY_MAX_S,
                        idle_retry_s * 1.5,
                    )
                next_grab_retry = time.monotonic() + idle_retry_s

            self._consume_wake_event()
            self._track_motion(now)
            self._run_pending_sd_probe()

            if time.monotonic() < self._live_deadline:
                self._run_live_until_deadline()
                continue

            self._set_camera_awake(False)
            time.sleep(0.2)

    def _ipc_session_loop(self) -> None:
        self._set_camera_awake(True)
        last_status_poll = time.monotonic()
        while self._running:
            now = time.monotonic()
            if self._stream_restart.is_set():
                self._stream_restart.clear()
                self._stop_streamer(join_timeout=2)
                self._muxer.stop()
                self._stream_server.reset_bootstrap()
            if now - last_status_poll >= self._status_poll_interval:
                self._poll_status()
                last_status_poll = now
            self._consume_wake_event()
            self._track_motion(now)
            if not self._ipc_stream_wanted(time.monotonic()):
                self._stop_streamer(join_timeout=2)
                self._muxer.stop()
                time.sleep(1)
                continue

            if not self._stream_thread or not self._stream_thread.is_alive():
                self._stream_thread = None
                self._start_streamer_once()
            elif self._stream_video_stale(now):
                self._restart_stale_stream(now, context="ipc")
                continue

            worker = self._stream_thread
            if worker is None:
                time.sleep(1)
                continue
            worker.join(timeout=1)
            if not worker.is_alive() and self._stream_thread is worker:
                self._stream_thread = None

    def _ipc_stream_wanted(self, now: float) -> bool:
        """A mains camera streams for a viewer, a wake, or a card asking for stills."""
        return (
            self._stream_server.client_count > 0
            or now < self._live_deadline
            # Without this the still is never taken, or stays at the last viewer's frame.
            or now < self._snapshot_requested_until
        )

    def _run_initial_frame_grab(self) -> bool:
        self._set_camera_awake(True)
        self._idle_frame_ready.clear()
        deadline = time.monotonic() + self._initial_grab_timeout
        next_wake = 0.0
        next_stream = 0.0
        while self._running and time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_wake:
                self._send_wake()
                next_wake = now + IDLE_GRAB_WAKE_RETRY_S
            worker = self._stream_thread
            if (worker is None or not worker.is_alive()) and now >= next_stream:
                self._stream_thread = None
                self._start_streamer_once(grab_only=True)
                next_stream = now + IDLE_GRAB_STREAM_RETRY_S
            if self._idle_frame_ready.wait(timeout=0.2):
                break
        got_frame = self._idle_frame_ready.is_set()
        self._stop_streamer(join_timeout=4)
        self._set_camera_awake(False)
        return got_frame

    def _run_live_until_deadline(self) -> None:
        self._set_camera_awake(True)
        while self._running and time.monotonic() < self._live_deadline:
            now = time.monotonic()
            self._consume_wake_event()
            if self._stream_restart.is_set():
                self._stream_restart.clear()
                self._stop_streamer(join_timeout=2)
                self._muxer.stop()
                self._stream_server.reset_bootstrap()
                self._stream_started_keyframe = False
                self._reset_live_mux_timing()
                continue
            worker = self._stream_thread
            if worker is None or not worker.is_alive():
                keep_mux = worker is not None or self._keep_live_mux_on_restart
                self._stream_thread = None
                self._keep_live_mux_on_restart = False
                if not keep_mux:
                    self._muxer.stop()
                self._start_streamer_once()
            elif self._stream_video_stale(now):
                self._restart_stale_stream(now, context="live")
                time.sleep(0.5)
                continue

            worker = self._stream_thread
            if worker is None:
                time.sleep(0.5)
                continue
            worker.join(timeout=0.5)
            if not worker.is_alive() and self._stream_thread is worker:
                self._keep_live_mux_on_restart = True
                self._stream_thread = None
                time.sleep(0.5)

        if self._running and time.monotonic() < self._live_deadline:
            return
        self._request_streamer_stop()
        self._set_motion(False)
        self._prime_idle_stream()
        if time.monotonic() >= self._live_deadline:
            self._set_camera_awake(False)
        self._join_streamer(join_timeout=1)

    def _consume_wake_event(self) -> None:
        if not self._wake_requested():
            return
        self._wake_event.clear()
        self._extend_live_deadline()
        self._send_wake()

    def _send_wake(self) -> None:
        if not self._is_snap or self._api is None:
            return
        try:
            self._api.wake_device(self._sn_num, self._device_id)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            _LOGGER.debug("Wake failed for %s: %s", self._sn_num, exc)

    def _start_motion_listener(self, api: MeariApiClient) -> None:
        self._stop_motion_listener()
        # One listener per account, keyed by the account's shared client. The
        # cameras start together, so get-or-create must not race: a second
        # listener means a second MQTT session the broker evicts the first for.
        with _MOTION_LISTENERS_LOCK:
            listeners = self.hass.data.setdefault(DOMAIN, {}).setdefault(
                "_motion_listeners", {}
            )
            listener = listeners.get(api)
            if listener is None:
                listener = MotionEventListener(api)
                listeners[api] = listener
            self._motion_listener_unsub = listener.register(
                self._device_id,
                self._sn_num,
                self._note_motion,
                self._note_sound,
                self._note_event_image,
                self._note_ring,
            )
            self._motion_listener = listener
            listener.start()

    def _stop_motion_listener(self) -> None:
        with _MOTION_LISTENERS_LOCK:
            unsub = self._motion_listener_unsub
            listener = self._motion_listener
            self._motion_listener_unsub = None
            self._motion_listener = None
            if unsub is not None:
                unsub()
            if listener is not None and not listener.has_callbacks:
                listener.stop()
                listeners = self.hass.data.get(DOMAIN, {}).get("_motion_listeners", {})
                if listeners.get(self._account_api) is listener:
                    listeners.pop(self._account_api, None)

    def _start_idle_loop(self) -> None:
        if not self._is_snap:
            return
        if self._idle_thread is not None and self._idle_thread.is_alive():
            return
        self._idle_stop.clear()
        self._idle_thread = threading.Thread(
            target=self._idle_loop,
            name=f"cloudplus_idle_{self._sn_num}",
            daemon=True,
        )
        self._idle_thread.start()

    def _request_stream_bootstrap(self) -> bool:
        if not self._running:
            return False
        if self._is_snap and not self._camera_awake:
            return False
        streamer = self._p2p_streamer
        if streamer is None:
            return False
        streamer.request_keyframe()
        return True

    def get_latest_image(self) -> bytes | None:
        self._snapshot_requested_until = time.monotonic() + SNAPSHOT_CARD_REQUEST_TTL
        return self._latest_image

    def set_vvp_quality(self, quality: int | None) -> None:
        if quality == self._vvp_quality:
            return
        self._vvp_quality = quality
        self._codec_params.clear(self._video_codec)
        self._stream_started_keyframe = False
        self._reset_live_mux_timing()
        self._stream_restart.set()
        if self._is_snap:
            self._idle_frame_ready.clear()
            self._idle_frame_refresh.set()
            if self.charging_mode:
                self.request_check_in()  # the only still is gone; clients need the new one
            self._idle_stream_reset.set()
            with self._idle_frame_lock:
                self._idle_video_frame = None
                self._latest_video_kf = None
            self._latest_image = None
            self._latest_image_source = ""
            self._latest_image_generation += 1
            self._latest_image_updated_at = 0.0
        self._fire_update()

    def _idle_loop(self) -> None:
        next_frame = time.monotonic()
        pts_interval = IDLE_REFRESH_INTERVAL
        awake_since, bridging = 0.0, False
        while self._running and not self._idle_stop.is_set():
            if self._idle_stream_reset.is_set():
                self._idle_stream_reset.clear()
                self._muxer.stop()
                self._stream_server.reset_bootstrap()
                next_frame = time.monotonic()

            if self._camera_awake:
                now = next_frame = time.monotonic()
                awake_since = awake_since or now
                stalled_s = now - max(awake_since, self._live_video_written_at)
                if stalled_s < LIVE_STILL_BRIDGE_S or not self._stream_server.client_count:
                    bridging = False
                    self._idle_stop.wait(0.1)
                    continue
                if not bridging:
                    bridging = True
                    self._begin_live_still_bridge(stalled_s)
                self._write_live_still()
                self._idle_stop.wait(IDLE_REFRESH_INTERVAL)
                continue
            awake_since, bridging = 0.0, False

            with self._idle_frame_lock:
                frame = self._idle_video_frame
                codec = self._idle_video_codec
            if not frame:
                self._idle_stop.wait(0.2)
                continue

            has_clients = self._stream_server.client_count > 0
            bootstrap_ready = bool(
                self._stream_server.bootstrap_state().get("ready", False)
            )
            if not has_clients and bootstrap_ready:
                self._muxer.stop()
                next_frame = time.monotonic()
                self._idle_stop.wait(IDLE_NO_CLIENT_SLEEP)
                continue

            self._muxer.start(codec, advertised_fps=IDLE_ADVERTISED_FPS)
            self._muxer.write_video(frame, pts_interval_s=pts_interval)
            next_frame += IDLE_REFRESH_INTERVAL
            delay = max(0.0, next_frame - time.monotonic())
            if delay > IDLE_REFRESH_INTERVAL:
                next_frame = time.monotonic() + IDLE_REFRESH_INTERVAL
                delay = IDLE_REFRESH_INTERVAL
            self._idle_stop.wait(delay)

    def _begin_live_still_bridge(self, stalled_s: float) -> None:
        _LOGGER.debug(
            "No live video for %.1fs on %s; bridging with the still frame",
            stalled_s,
            self._sn_num,
        )
        # The still is a keyframe: live resumes on its own next keyframe, and
        # its PTS steps restart from there.
        self._stream_started_keyframe = False
        self._reset_live_mux_timing()

    def _write_live_still(self) -> None:
        with self._idle_frame_lock:
            frame, codec = self._idle_video_frame, self._idle_video_codec
        if not frame:
            return
        # Into whichever muxer runs: restarting it with idle settings would
        # cost an ffmpeg respawn and a discontinuity.
        if not self._muxer.running:
            self._muxer.start(codec, advertised_fps=IDLE_ADVERTISED_FPS)
        if self._muxer.codec == CodecName.parse(codec):
            self._muxer.write_video(frame, pts_interval_s=IDLE_REFRESH_INTERVAL)

    def _prime_idle_stream(self) -> None:
        with self._idle_frame_lock:
            frame = self._idle_video_frame
            codec = self._idle_video_codec
        if not frame:
            return
        self._muxer.start(codec, advertised_fps=IDLE_ADVERTISED_FPS)
        self._muxer.replace_video(frame, pts_interval_s=IDLE_REFRESH_INTERVAL)

    def _stop_streamer(self, join_timeout: float = 4.0) -> None:
        self._request_streamer_stop()
        self._join_streamer(join_timeout)

    def _request_streamer_stop(self) -> None:
        streamer = self._p2p_streamer
        if streamer is not None:
            streamer.request_stop()

    def _join_streamer(self, join_timeout: float = 4.0) -> None:
        worker = self._stream_thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=join_timeout)
            if not worker.is_alive() and self._stream_thread is worker:
                self._stream_thread = None

    def _stream_video_stale(self, now: float) -> bool:
        worker = self._stream_thread
        if worker is None or not worker.is_alive() or self._stream_started_at <= 0.0:
            return False
        streamer = self._p2p_streamer
        if streamer is not None and getattr(streamer, "awaiting_wake", False):
            # Dormant camera still being woken: the engine owns this window
            # (DORMANCY_WAKE_TIMEOUT_S). Don't restart underneath it, and only
            # start the first-video clock once the wake completes.
            self._wake_active_at = now
            return False
        if self._last_p2p_video_time >= self._stream_started_at:
            timeout = max(
                LIVE_VIDEO_STALL_RESTART_S,
                runtime_policy_for(self._video_codec).source_idle_reconnect_s,
            )
            if streamer is not None and getattr(streamer, "direct_confirmed", False):
                # A confirmed direct LAN peer is hard-won on battery cameras;
                # let the engine ride out brief silences (it stays patient for
                # DIRECT_SOURCE_IDLE_RECONNECT_S) rather than restarting it back
                # onto the lossy relay.
                timeout = max(timeout, DIRECT_VIDEO_STALL_RESTART_S)
            return now - self._last_p2p_video_time >= timeout
        baseline = max(self._stream_started_at, self._wake_active_at)
        return now - baseline >= LIVE_STARTUP_STALL_RESTART_S

    def _restart_stale_stream(self, now: float, *, context: str) -> None:
        if self._last_p2p_video_time >= self._stream_started_at:
            idle_s = now - self._last_p2p_video_time
            reason = f"no video for {idle_s:.1f}s"
        else:
            idle_s = now - self._stream_started_at
            reason = f"no first video after {idle_s:.1f}s"
        _LOGGER.warning(
            "Restarting stale %s P2P stream for %s (%s)",
            context,
            self._sn_num,
            reason,
        )
        self._keep_live_mux_on_restart = True
        self._stop_streamer(join_timeout=2)
        self._reset_live_mux_timing()

    def _reset_live_mux_timing(self) -> None:
        self._last_mux_video_mono = 0.0
        self._last_mux_video_timestamp_ms = None

    def _next_live_video_interval(
        self, now: float, timestamp_ms: int | None
    ) -> float | None:
        last = self._last_mux_video_mono
        self._last_mux_video_mono = now
        adaptive = self._stream_quality() is None

        if uses_arrival_timed_mux(self._video_codec, adaptive=adaptive):
            if last <= 0.0:
                return None
            return max(LIVE_VIDEO_MIN_INTERVAL, now - last)

        current_ts = None if timestamp_ms is None else int(timestamp_ms) & 0xFFFFFFFF
        previous_ts = self._last_mux_video_timestamp_ms
        self._last_mux_video_timestamp_ms = current_ts
        delta_ms = (
            None
            if current_ts is None or previous_ts is None
            else (current_ts - previous_ts) & 0xFFFFFFFF
        )

        if uses_timestamp_timed_mux(self._video_codec, adaptive=adaptive):
            if not delta_ms or delta_ms > 0x7FFFFFFF:
                return None
            return max(0.001, delta_ms / 1000.0)

        return self._live_frame_interval.update(delta_ms)

    def _stream_quality(self) -> int | None:
        return self._vvp_quality

    def _remember_idle_frame(self, codec: str, payload: bytes) -> None:
        frame = bytes(payload)
        with self._idle_frame_lock:
            self._idle_video_codec = codec
            self._idle_video_frame = frame
            self._latest_video_kf = frame
        self._note_camera_video()
        self._maybe_convert_snapshot(codec, frame)

    def _maybe_convert_snapshot(self, codec: str, payload: bytes) -> None:
        if not self._snapshot_conversion_enabled or not payload:
            return
        if self._motion_detected and self._latest_image_source == "event":
            return
        now = time.monotonic()
        interval = self._snapshot_convert_interval
        if now <= self._snapshot_requested_until:
            interval = min(interval, SNAPSHOT_CARD_REFRESH_INTERVAL)
        if (
            self._latest_image is not None
            and now - self._last_snapshot_convert_time < interval
        ):
            return
        if not self._snapshot_convert_lock.acquire(  # pylint: disable=consider-using-with
            blocking=False
        ):
            return
        self._last_snapshot_convert_time = now
        threading.Thread(
            target=self._convert_snapshot,
            args=(codec, bytes(payload)),
            name=f"cloudplus_snapshot_{self._sn_num}",
            daemon=True,
        ).start()

    def _convert_snapshot(self, codec: str, payload: bytes) -> None:
        try:
            jpeg = self._video_to_jpeg(codec, payload)
            # An event may arrive while ffmpeg is converting an older frame.
            if jpeg and not (
                self._motion_detected and self._latest_image_source == "event"
            ):
                self._latest_image = jpeg
                self._latest_image_source = "live"
                self._latest_image_generation += 1
                self._latest_image_updated_at = time.time()
                self._fire_update()
        finally:
            self._snapshot_convert_lock.release()

    _video_to_jpeg = staticmethod(video_to_jpeg)

    def _start_streamer_once(self, *, grab_only: bool = False) -> None:
        if self._stream_thread is not None and self._stream_thread.is_alive():
            return
        if self._api is None:
            return

        self._p2p_session_generation += 1
        self._stream_started_at = time.monotonic()
        self._stream_started_keyframe = False
        self._reset_live_mux_timing()
        self._last_p2p_video_gap_time = self._stream_started_at
        self._live_mux_ready = False
        self._live_first_video_time = 0.0

        def stream_allowed() -> bool:
            return (
                grab_only or not self._is_snap or time.monotonic() < self._live_deadline
            )

        def on_video(payload: bytes, timestamp_ms: int | None = None) -> None:
            if not stream_allowed():
                return
            now = time.monotonic()
            previous_video_time = self._last_p2p_video_time
            self._last_p2p_video_time = now
            self._last_video_time = now
            self._p2p_video_frames += 1
            if self._live_first_video_time <= 0.0:
                self._live_first_video_time = now
                self._last_p2p_video_gap_time = now
            if (
                previous_video_time >= self._stream_started_at
                and now - previous_video_time >= LIVE_P2P_VIDEO_GAP_S
            ):
                self._last_p2p_video_gap_time = now
                if not self._live_mux_ready:
                    self._muxer.reset_live_timing()
                    self._reset_live_mux_timing()
            detected = detect_codec(payload, default=self._video_codec)
            if detected != self._video_codec:
                self._video_codec = detected
                self._codec_params.clear(detected)
                self._muxer.stop()
                self._stream_started_keyframe = False
                self._reset_live_mux_timing()

            self._codec_params.update(self._video_codec, payload)
            if not self._codec_params.ready(self._video_codec):
                return
            frame_is_keyframe = is_keyframe(self._video_codec, payload)
            if not self._stream_started_keyframe:
                if not frame_is_keyframe:
                    return
                self._stream_started_keyframe = True

            payload = self._codec_params.with_params(self._video_codec, payload)
            if frame_is_keyframe:
                self._remember_idle_frame(self._video_codec, payload)
            if self._hold_startup_mux(now):
                return
            self._muxer.start(
                self._video_codec,
                advertised_fps=self._video_mux_target_fps,
                pacing_buffer_s=self._live_pacing_buffer_s(),
            )
            self._muxer.write_video(
                payload,
                pts_interval_s=self._next_live_video_interval(now, timestamp_ms),
            )
            self._live_video_written_at = now
            if grab_only and frame_is_keyframe and self._p2p_streamer is not None:
                self._p2p_streamer.request_stop()

        def on_audio(payload: bytes) -> None:
            if not stream_allowed():
                return
            self._last_p2p_audio_time = time.monotonic()
            self._muxer.write_audio(payload)

        def _worker() -> None:
            streamer = P2PStreamer(
                api=self._api,
                device=self._device,
                on_video=on_video,
                on_audio=on_audio,
                vvp_quality=self._stream_quality(),
                video_password=self._video_password,
                client_id=self.get_iot_value(1),
            )
            streamer.lens_v_id = self.lens_v_id
            self._p2p_streamer = streamer
            try:
                streamer.run_session()
            finally:
                self._last_p2p_diagnostics = streamer.diagnostics
                self._p2p_streamer = None

        self._stream_thread = threading.Thread(target=_worker, daemon=True)
        self._stream_thread.start()

    def _hold_startup_mux(self, now: float) -> bool:
        if self._live_mux_ready:
            return False
        if not self._stream_uses_adaptive_id():
            self._live_mux_ready = True
            return False
        first_video_time = self._live_first_video_time or self._stream_started_at
        if now - first_video_time < LIVE_ADAPTIVE_IPC_MUX_HOLD_S:
            return True
        if now - self._last_p2p_video_gap_time < LIVE_ADAPTIVE_IPC_MUX_QUIET_S:
            return True
        self._live_mux_ready = True
        return False

    def _stream_uses_adaptive_id(self) -> bool:
        return (
            stream_id_for_quality(self._device, self._stream_quality())
            == ADAPTIVE_STREAM_ID
        )

    def _live_pacing_buffer_s(self) -> float:
        return codec_live_pacing_buffer(
            self._video_codec,
            self._device,
            sorted(self.quality_profiles),
            adaptive=self._stream_uses_adaptive_id(),
        )

    def _count_recent_gap_events(self, *, severity: str, within_s: float) -> int:
        _ = severity
        _ = within_s
        return 0

    def _is_valid_idr_seed(self, seed: bytes) -> bool:
        return bool(seed)

    def _probe_bootstrap_seed_decode(
        self, seed: bytes, *, max_frames: int = 6
    ) -> tuple[bool, str]:
        _ = max_frames
        if not seed:
            seed = self._stream_server.bootstrap_snapshot()
        strong = bool(seed) and bool(
            self._stream_server.bootstrap_state().get("strong", False)
        )
        return (strong, "idr-with-params" if strong else "seed-not-strong")

    def get_gap_skip_events_snapshot(self) -> list[dict[str, Any]]:
        return []

    def get_stream_join_diagnostics_snapshot(self) -> list[dict[str, Any]]:
        return []

    def get_startup_bootstrap_state(self) -> dict[str, Any]:
        now = time.monotonic()
        video_age_s = (
            (now - self._last_p2p_video_time)
            if self._last_p2p_video_time > 0
            else 999.0
        )
        bootstrap = self._stream_server.bootstrap_state()
        seed_generation = int(bootstrap.get("generation", 0) or 0)
        if seed_generation != self._stream_idr_seed_generation:
            self._stream_idr_seed = self._stream_server.bootstrap_snapshot()
            self._stream_idr_seed_generation = seed_generation
        seed_valid = bool(bootstrap.get("ready", False))
        seed_strong = seed_valid and bool(bootstrap.get("strong", False))
        policy = runtime_policy_for(self._video_codec)
        backlog_frame_target = startup_backlog_frames(self._video_codec)
        frames_since_seed = int(bootstrap.get("frames_since_seed", 0) or 0)
        follow_frame_target = min(
            backlog_frame_target,
            max(4, int(float(self._video_mux_target_fps or 15.0) * 1.2)),
        )
        required_generation = max(
            int(policy.startup_seed_min_generations),
            int(self._startup_safe_min_seed_generation),
            1,
        )
        backlog_ready = (
            seed_strong
            and seed_generation >= required_generation
            and frames_since_seed >= follow_frame_target
        )
        startup_safe = video_age_s < 1.0 and backlog_ready
        return {
            "startup_safe": startup_safe,
            "block_reason": (
                "ready"
                if startup_safe
                else (
                    "seed-awaiting-idr"
                    if video_age_s < 1.0 and not seed_valid
                    else "backlog-warming" if video_age_s < 1.0 else "video-not-recent"
                )
            ),
            "seed_valid": seed_valid,
            "seed_strong": seed_strong,
            "seed_video_bytes": int(bootstrap.get("bytes", 0) or 0),
            "seed_strength_reason": (
                "idr-with-params"
                if seed_strong
                else "seed-awaiting-params" if seed_valid else "seed-empty"
            ),
            "seed_mono": 0.0,
            "seed_generation": seed_generation,
            "required_seed_generation": required_generation,
            "seed_age_s": 0.0,
            "frames_since_seed": frames_since_seed,
            "collecting": bool(bootstrap.get("collecting", False)),
            "video_age_s": float(video_age_s),
            "backlog_follow_video_pusi_target": follow_frame_target,
            "backlog_ready": bool(backlog_ready),
            "backlog_generation_safe": True,
            "backlog_candidate_bytes": int(bootstrap.get("bytes", 0) or 0),
            "preferred_join_mode": "ready-backlog" if backlog_ready else "pending",
            "adaptive_stream": self._stream_uses_adaptive_id(),
            "latest_severe_gap_event": None,
        }

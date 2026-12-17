"""MQTT motion listener for Meari cloud events."""

from __future__ import annotations

import hashlib
import json
import logging
import ssl
import threading
import time
from typing import Any, Callable

import paho.mqtt.client as mqtt

from ..api import MeariApiClient
from ..motion_event import is_alarm_push, parse_motion_event

_LOGGER = logging.getLogger(__name__)
ALARM_POLL_INTERVAL = 15.0
ALARM_POLL_ERROR_INTERVAL = 60.0
MQTT_KEEPALIVE_S = 60
# A fresh platform login re-issues mqttSignature; don't log in more often than
# this when the broker keeps rejecting the credentials.
MQTT_CREDENTIAL_REFRESH_INTERVAL = 600.0
# CONNACK "Bad user name or password" / "Not authorized" (MQTT 3.1.1 and 5).
_MQTT_BAD_CREDENTIAL_CODES = frozenset({4, 5, 134, 135})
# Cap on remembered event ids so the dedup set can't grow without bound.
_SEEN_ALARM_CAP = 4000
# The event entry (with its final imageUrl) appears before the camera finishes
# uploading the alarm picture, so the first download often fails. Retry ~20 s.
EVENT_IMAGE_RETRY_DELAYS = (2.0, 3.0, 5.0, 5.0, 5.0)
_IMAGE_URL_KEYS = (
    "imageUrl",
    "imageURL",
    "picUrl",
    "picURL",
    "thumbUrl",
    "snapshotUrl",
)


def _find_image_url(raw_event: dict[str, Any]) -> str:
    """Return the first event snapshot URL found in a nested payload."""
    queue: list[Any] = [raw_event]
    seen: set[int] = set()
    while queue:
        item = queue.pop(0)
        if isinstance(item, dict):
            if id(item) in seen:
                continue
            seen.add(id(item))
            for key in _IMAGE_URL_KEYS:
                value = item.get(key)
                if isinstance(value, str) and value.startswith(
                    ("http://", "https://")
                ):
                    return value
            queue.extend(item.values())
        elif isinstance(item, list):
            queue.extend(item)
    return ""


def _decode_event_snapshot(data: bytes, sn_num: str) -> bytes | None:
    """Decode Meari event JPEG obfuscation for the owning camera."""
    if data.startswith(b"\xff\xd8\xff"):
        return data
    if not data or not sn_num:
        return None

    key_material = f"{sn_num}|{len(sn_num)}|meari.stream".encode()
    key = hashlib.md5(key_material, usedforsecurity=False).hexdigest().encode()  # noqa: S324
    encrypted_size = min(1024, len(data))
    decoded = bytes(
        value ^ key[index % len(key)]
        for index, value in enumerate(data[:encrypted_size])
    ) + data[encrypted_size:]
    if not decoded.startswith(b"\xff\xd8\xff"):
        return None
    return decoded


def _mqtt_callback_code(args: tuple) -> object:
    """Return rc/reason_code from Paho v1/v2 callback tail args."""
    if len(args) >= 2:
        return args[1]
    if args:
        return args[0]
    return 0


def _mqtt_code_ok(code: object) -> bool:
    if code is None or code == 0:
        return True
    value = getattr(code, "value", None)
    if value == 0:
        return True
    try:
        return int(code) == 0
    except (TypeError, ValueError):
        return False


def _mqtt_bad_credentials(code: object) -> bool:
    value = getattr(code, "value", code)
    try:
        return int(value) in _MQTT_BAD_CREDENTIAL_CODES
    except (TypeError, ValueError):
        return False


def _event_topics(api: MeariApiClient) -> list[str]:
    user_id = str(api.user_id or "").strip()
    if not user_id:
        return []

    prefixes = [user_id]
    client_id = str(getattr(api, "client_id", "") or "").strip()
    if client_id and client_id != user_id:
        prefixes.insert(0, client_id)

    topics = [
        f"$bsssvr/iot/{prefix}/{user_id}/event/update/accepted" for prefix in prefixes
    ]
    return list(dict.fromkeys(topics))


class MotionEventListener:
    """Account-scoped Meari MQTT listener that dispatches camera motion events."""

    def __init__(self, api: MeariApiClient) -> None:
        self._api = api
        self._client = None
        self._callbacks: list[
            tuple[
                str,
                str,
                Callable[[str, bytes | None], None],
                Callable[[str], None],
                Callable[[bytes], None],
                Callable[[], None],
            ]
        ] = []
        self._lock = threading.Lock()
        self._stop_poll = threading.Event()
        self._poll_now = threading.Event()
        self._poll_thread: threading.Thread | None = None
        # Insertion-ordered so trimming drops the oldest ids, never recent ones.
        self._seen_alarm_keys: dict[tuple[str, str], None] = {}
        # "<source>:<device_id>" whose first successful read was recorded without
        # dispatching. Per device, so a camera registering later is seeded too.
        self._seeded_sources: set[str] = set()
        # Bumped per image-bearing alarm, so a late retry can't replace a newer one.
        self._image_alarm_seq: dict[str, int] = {}
        self._mqtt_connect_warned = False
        self._mqtt_credentials_stale = threading.Event()
        self._last_credential_refresh = float("-inf")

    @property
    def has_callbacks(self) -> bool:
        with self._lock:
            return bool(self._callbacks)

    def register(
        self,
        device_id: int,
        sn_num: str,
        on_motion: Callable[[str, bytes | None], None],
        on_sound: Callable[[str], None],
        on_image: Callable[[bytes], None],
        on_ring: Callable[[], None],
    ) -> Callable[[], None]:
        item = (str(device_id), str(sn_num), on_motion, on_sound, on_image, on_ring)
        with self._lock:
            self._callbacks.append(item)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._callbacks.remove(item)
                except ValueError:
                    pass

        return unsubscribe

    def start(self) -> None:
        self._start_alarm_poll()
        if self._client is not None:
            return
        if not self._api.mqtt_host:
            return

        user_id = str(self._api.user_id or "").strip()
        topics = _event_topics(self._api)
        if not user_id or not topics:
            return

        def on_connect(client, _userdata, *args):
            rc = _mqtt_callback_code(args)
            if _mqtt_code_ok(rc):
                self._mqtt_connect_warned = False
                for topic in topics:
                    client.subscribe(topic, qos=2)
                _LOGGER.debug(
                    "MQTT motion listener subscribed to %s",
                    ", ".join(topics),
                )
            else:
                if _mqtt_bad_credentials(rc):
                    # Retrying with the same mqttSignature can't succeed; let
                    # the poll thread fetch a fresh one with a new login.
                    self._mqtt_credentials_stale.set()
                msg = "MQTT motion listener connect failed: rc=%s; using poll fallback"
                if self._mqtt_connect_warned:
                    _LOGGER.debug(msg, rc)
                else:
                    self._mqtt_connect_warned = True
                    _LOGGER.warning(msg, rc)

        def on_disconnect(_client, _userdata, *args):
            rc = _mqtt_callback_code(args)
            if not _mqtt_code_ok(rc):
                _LOGGER.debug("MQTT motion listener disconnected: rc=%s", rc)

        def on_message(_client, _userdata, msg):
            self._handle_payload(msg.payload, "mqtt")
            if is_alarm_push(msg.payload):
                # The push has no alarm type; the event log does.
                self._poll_now.set()

        try:
            client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=user_id,
                clean_session=True,
                protocol=mqtt.MQTTv311,
            )
        except (AttributeError, TypeError):
            client = mqtt.Client(
                client_id=user_id,
                clean_session=True,
                protocol=mqtt.MQTTv311,
            )

        client.username_pw_set(self._api.access_id, self._api.mqtt_signature)
        ssl_ctx = ssl.create_default_context()
        client.tls_set_context(ssl_ctx)
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        client.reconnect_delay_set(min_delay=3, max_delay=60)

        self._client = client
        try:
            client.connect_async(
                self._api.mqtt_host, self._api.mqtt_port, keepalive=MQTT_KEEPALIVE_S
            )
            client.loop_start()
        except (OSError, ValueError) as exc:
            _LOGGER.warning("MQTT motion listener failed to start: %s", exc)
            self._client = None
            try:
                client.disconnect()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop_alarm_poll()
        client = self._client
        self._client = None
        if client is None:
            return
        try:
            client.loop_stop()
            client.disconnect()
        except OSError:
            pass

    def _start_alarm_poll(self) -> None:
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._stop_poll.clear()
        self._poll_thread = threading.Thread(target=self._alarm_poll_loop, daemon=True)
        self._poll_thread.start()

    def _stop_alarm_poll(self) -> None:
        self._stop_poll.set()
        self._poll_now.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=2)
            self._poll_thread = None

    def _alarm_poll_loop(self) -> None:
        # This is the primary delivery path whenever the live MQTT push is
        # unavailable — most often because the broker requires clientId ==
        # userID, so a phone logged in to the same account keeps evicting our
        # MQTT session.
        while not self._stop_poll.is_set():
            self._refresh_stale_mqtt_credentials()
            try:
                if not self._poll_device_events():
                    raise RuntimeError("all motion event endpoints failed")
                wait_s = ALARM_POLL_INTERVAL
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                _LOGGER.debug("Alarm event poll failed: %s", exc)
                wait_s = (
                    ALARM_POLL_INTERVAL
                    if self._reauthenticate_api()
                    else ALARM_POLL_ERROR_INTERVAL
                )
            self._poll_now.wait(wait_s)
            self._poll_now.clear()

    def _refresh_stale_mqtt_credentials(self) -> bool:
        """Log in again after the broker rejected the MQTT credentials."""
        if not self._mqtt_credentials_stale.is_set():
            return False
        now = time.monotonic()
        if now - self._last_credential_refresh < MQTT_CREDENTIAL_REFRESH_INTERVAL:
            return False
        self._mqtt_credentials_stale.clear()
        self._last_credential_refresh = now
        _LOGGER.debug("MQTT credentials rejected; renewing the cloud session")
        return self._reauthenticate_api()

    def _reauthenticate_api(self) -> bool:
        try:
            self._api.relogin()
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            _LOGGER.warning("Motion event reauthentication failed: %s", exc)
            return False

        client = self._client
        if client is not None:
            client.username_pw_set(
                self._api.access_id,
                self._api.mqtt_signature,
            )
        _LOGGER.info("Motion event cloud session reauthenticated")
        return True

    def _remember_event(self, device_id: str, event_id: str) -> bool:
        """Return True first time a cloud event key is seen."""
        key = (device_id, event_id)
        if key in self._seen_alarm_keys:
            return False
        self._seen_alarm_keys[key] = None
        return True

    def _trim_seen_events(self) -> None:
        # Never cleared on day rollover: the summary rows outlive the day and
        # would all re-fire at midnight. Oldest ids go first; they belong to
        # past days' logs, which are never polled again.
        excess = len(self._seen_alarm_keys) - _SEEN_ALARM_CAP
        for key in list(self._seen_alarm_keys)[: max(0, excess)]:
            del self._seen_alarm_keys[key]

    def _was_seeded(self, source: str, device_id: str) -> bool:
        """Mark *source* seeded for *device_id*; return whether it already was.

        A device's first successful read only records what already exists, so
        pre-existing events don't fire motion when HA starts or a camera
        registers later than the others.
        """
        key = f"{source}:{device_id}"
        seeded = key in self._seeded_sources
        self._seeded_sources.add(key)
        return seeded

    def _event_id(self, raw_event: dict, *, prefix: str = "") -> str:
        event_id = str(
            raw_event.get("msgID")
            or raw_event.get("msgId")
            or raw_event.get("eventTime")
            or raw_event.get("devLocalTime")
            or ""
        ).strip()
        if event_id:
            return f"{prefix}{event_id}"
        return f"{prefix}{json.dumps(raw_event, sort_keys=True, separators=(',', ':'))}"

    def _poll_new_event_summary(self, devices: set[tuple[str, str]]) -> bool:
        registered_ids = {device_id for device_id, _sn in devices}
        try:
            events = self._api.get_new_device_events()
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            _LOGGER.debug("New-event summary poll failed: %s", exc)
            return False
        dispatch_ids = {
            device_id
            for device_id in registered_ids
            if self._was_seeded("summary", device_id)
        }
        for raw_event in events:
            device_id = str(
                raw_event.get("deviceID")
                or raw_event.get("deviceId")
                or raw_event.get("device_id")
                or ""
            ).strip()
            if not device_id or device_id not in registered_ids:
                continue
            event_id = self._event_id(raw_event, prefix="summary:")
            if self._remember_event(device_id, event_id) and device_id in dispatch_ids:
                self._handle_payload(json.dumps(raw_event).encode(), "event summary")
        return True

    def _poll_device_events(self) -> bool:
        """Poll each registered device's event log and dispatch new motions."""
        day = time.strftime("%Y%m%d")
        with self._lock:
            devices = {item[:2] for item in self._callbacks}
        if not devices:
            return True

        event_log_ok = False
        for device_id, _sn in devices:
            try:
                events = self._api.get_device_events(device_id, day)
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                _LOGGER.debug("Event list poll failed for %s: %s", device_id, exc)
                continue
            event_log_ok = True
            dispatch = self._was_seeded("list", device_id)
            for raw_event in events:
                if not isinstance(raw_event, dict):
                    continue
                msg_id = str(
                    raw_event.get("msgID")
                    or raw_event.get("msgId")
                    or raw_event.get("eventTime")
                    or ""
                ).strip()
                if msg_id and self._remember_event(device_id, msg_id) and dispatch:
                    self._handle_payload(json.dumps(raw_event).encode(), "event list")

        summary_ok = self._poll_new_event_summary(devices)

        self._trim_seen_events()
        return event_log_ok or summary_ok

    def _matching_callbacks(
        self, device_id: str, license_id: str
    ) -> list[
        tuple[
            str,
            Callable[[str, bytes | None], None],
            Callable[[str], None],
            Callable[[bytes], None],
            Callable[[], None],
        ]
    ]:
        with self._lock:
            callbacks = list(self._callbacks)
        return [
            item[1:]
            for item in callbacks
            if (device_id and device_id == item[0])
            or (not device_id and license_id and license_id == item[1])
        ]

    def _handle_payload(self, payload: bytes, source: str) -> None:
        try:
            event = parse_motion_event(payload)
        except (ValueError, KeyError, TypeError) as exc:
            _LOGGER.debug("MQTT motion payload parse failed: %s", exc)
            return
        if not event or not (
            event["is_motion"] or event["is_sound"] or event["is_doorbell"]
        ):
            return

        device_id = event["device_id"]
        license_id = event["license_id"]
        if not device_id and not license_id:
            return
        callbacks = self._matching_callbacks(device_id, license_id)
        if event["is_sound"]:
            _LOGGER.debug(
                "Sound alarm %s via %s for device %s (%d camera(s))",
                event["evt_name"], source, device_id, len(callbacks),
            )
            for _sn, _on_motion, on_sound, _on_image, _on_ring in callbacks:
                on_sound(str(event["evt_name"]))
            return
        if event["is_doorbell"]:
            # A ring is an event, not a state: only the event log's msgID de-dup
            # guarantees one ring per press. MQTT pushes just wake that poll.
            if source != "event list":
                return
            _LOGGER.debug(
                "Doorbell ring via %s for device %s (%d camera(s))",
                source, device_id, len(callbacks),
            )
            for _sn, _on_motion, _on_sound, _on_image, on_ring in callbacks:
                on_ring()
            return

        motion_type = str(event["evt_name"])
        image_url = _find_image_url(event["raw"])
        encrypted_image = (
            self._api.download_snapshot(image_url) if image_url else None
        )
        _LOGGER.debug(
            "Motion alarm %s via %s for device %s (%d camera(s)); event image: %s",
            motion_type,
            source,
            device_id,
            len(callbacks),
            "downloaded" if encrypted_image
            else "not uploaded yet, retrying" if image_url
            else "no URL in event",
        )
        for sn_num, on_motion, _on_sound, _on_image, _on_ring in callbacks:
            event_image = (
                _decode_event_snapshot(encrypted_image, sn_num)
                if encrypted_image
                else None
            )
            if encrypted_image and event_image is None:
                _LOGGER.debug("Event image for device %s is not a JPEG", device_id)
            on_motion(motion_type, event_image)

        if not image_url or not callbacks:
            return
        alarm_key = device_id or license_id
        with self._lock:
            seq = self._image_alarm_seq.get(alarm_key, 0) + 1
            self._image_alarm_seq[alarm_key] = seq
        if not encrypted_image:
            threading.Thread(
                target=self._retry_event_image,
                args=(image_url, alarm_key, seq, callbacks),
                name="cloudplus_event_image",
                daemon=True,
            ).start()

    def _is_latest_image_alarm(self, alarm_key: str, seq: int) -> bool:
        with self._lock:
            return self._image_alarm_seq.get(alarm_key) == seq

    def _retry_event_image(
        self, image_url: str, alarm_key: str, seq: int, callbacks: list
    ) -> None:
        """Install an alarm picture the camera uploaded after its event entry."""
        for attempt, delay in enumerate(EVENT_IMAGE_RETRY_DELAYS, start=2):
            if self._stop_poll.wait(delay) or not self._is_latest_image_alarm(
                alarm_key, seq
            ):
                return
            encrypted_image = self._api.download_snapshot(image_url)
            if encrypted_image:
                break
        else:
            _LOGGER.debug("Event image for device %s never became available", alarm_key)
            return
        if not self._is_latest_image_alarm(alarm_key, seq):
            return
        _LOGGER.debug(
            "Event image for device %s downloaded on attempt %d", alarm_key, attempt
        )
        for sn_num, _on_motion, _on_sound, on_image, _on_ring in callbacks:
            event_image = _decode_event_snapshot(encrypted_image, sn_num)
            if event_image is not None:
                on_image(event_image)

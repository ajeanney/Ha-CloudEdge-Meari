"""One-shot read-only SD enumeration on a dedicated modern P2P session."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime
import math
import json
import struct
import time
from typing import Any

from .sd_clip import SdClip
from .protocol import VVP_MAGIC, build_vvp_auth_md5, format_licence_id
from .sd_playback import (
    AuthSigner,
    PLAYBACK_START,
    PLAYBACK_STOP,
    VVP_SD_PLAYBACK,
    VVP_SD_PLAYBACK_ACK,
    build_playback_start,
    build_playback_stop,
    parse_playback_ack,
    RecordingInterval,
    VVP_SD_HTTP_REQUEST,
    VVP_SD_HTTP_RESPONSE,
    build_sd_search_request,
    build_sd_vvp_packet,
    parse_sd_day,
    parse_sd_month,
    parse_sd_vvp_response,
)

SdResult = tuple[date, ...] | tuple[RecordingInterval, ...]


class SdQuery:
    """A bounded read-only transaction. All methods run in the P2P worker thread.

    The caller supplies verified camera-specific HTTP/VVP authentication and
    must use a separate P2PStreamer, never an existing live stream.
    """

    def __init__(
        self,
        day: date,
        *,
        by_month: bool,
        http_password: str,
        signer: AuthSigner,
        month_first: bool = False,
        fallback_to_latest: bool = False,
        playback: bool = False,
        selected_interval: RecordingInterval | None = None,
        storage_dir: str | None = None,
        cancelled: Callable[[], bool] | None = None,
        timeout_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not math.isfinite(timeout_s) or not 0 < timeout_s <= 15:
            raise ValueError("SD response timeout must be within 15 seconds")
        if by_month and month_first:
            raise ValueError("Month-only and month-first modes are exclusive")
        if fallback_to_latest and not month_first:
            raise ValueError("Latest-day fallback requires month-first mode")
        if playback and (by_month or not month_first):
            raise ValueError("Playback requires a month-first day query")
        if selected_interval is not None and (not playback or fallback_to_latest):
            raise ValueError("Selected playback requires the exact recorded day")
        self._cancelled = cancelled
        self._last_media_at: float | None = None
        self._selected_interval = selected_interval
        self.clip = SdClip(selected_interval, storage_dir) if selected_interval is not None else None
        self._playback = playback
        self._playback_state = "waiting" if playback else "disabled"
        self._playback_signer = signer if playback else None
        self._playback_ack = False
        self._stop_ack = False
        self._stop_sent = False
        self._media_frames = 0
        self._media_bytes = 0
        self._keyframes = 0
        self._day = day
        self._by_month = by_month or month_first
        self._sequence = 0
        self._month_count: int | None = None
        self._month_status: int | None = None
        self._day_listed: bool | None = None
        self._fallback_to_latest = fallback_to_latest
        self._fallback_used = False
        self._send: Callable[[bytes], None] | None = None
        # Match the app: month sequence 0, optional day sequence 1.
        # Construct only the requested read-only packets; never log them.
        self._packet = build_sd_vvp_packet(
            VVP_SD_HTTP_REQUEST, 0,
            build_sd_search_request(day, by_month=self._by_month, password=http_password),
            signer,
        )
        def build_day_packet(selected: date) -> bytes:
            return build_sd_vvp_packet(
                VVP_SD_HTTP_REQUEST, 1,
                build_sd_search_request(selected, by_month=False, password=http_password),
                signer,
            )

        self._next_packet_factory = build_day_packet if month_first else None
        self._timeout_s = timeout_s
        self._clock = clock
        self._deadline: float | None = None
        self._result: SdResult | None = None
        self._error: str | None = None
        self._received = 0
        self._vvp = 0
        self._http_responses = 0
        self._seq_mismatches = 0
        self._parse_stage = "none"
        self._http_status: int | None = None
        self._transport: tuple[int, int, bool] | None = None

    @classmethod
    def from_cooau_device(
        cls,
        day: date,
        device: Mapping[str, Any],
        *,
        by_month: bool = False,
        month_first: bool = False,
        fallback_to_latest: bool = False,
        playback: bool = False,
        selected_interval: RecordingInterval | None = None,
        storage_dir: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> SdQuery:
        """Use the verified C5/B411B authentication with the existing device data."""
        key = device.get("hostKey")
        serial = device.get("snNum")
        if (
            not isinstance(key, str)
            or len(key) != 32
            or not key.isascii()
            or any(not 33 <= ord(char) <= 126 for char in key)
            or not isinstance(serial, str)
            or not serial.strip()
        ):
            raise ValueError("Unsupported COOAU SD camera credentials")
        licence = format_licence_id(serial)

        def sign(seq: int, command: int, length: int) -> str:
            return build_vvp_auth_md5(key, seq, command, length, licence)

        return cls(
            day, by_month=by_month, http_password=key, signer=sign,
            month_first=month_first, fallback_to_latest=fallback_to_latest,
            playback=playback, selected_interval=selected_interval, storage_dir=storage_dir,
            cancelled=cancelled,
        )

    @property
    def done(self) -> bool:
        """Whether the query has a final result or a terminal failure."""
        return self._error is not None or (
            self._result is not None and self._playback_state not in ("playing", "stopping")
        )

    @property
    def started(self) -> bool:
        """Whether the bounded transaction has started."""
        return self._deadline is not None

    def record_transport(self, sent: int, acked: int, handshake: bool) -> None:
        """Store only non-sensitive transport counters and flags."""
        self._transport = (sent, acked, handshake)

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Safe summary; never expose keys, serials, payloads or recording times."""
        outcomes = {
            "SD request could not be sent": "send_failed",
            "SD request timed out": "timeout",
            "Invalid or rejected SD response": "invalid_response",
            "SD query session ended before a response": "session_ended",
        }
        return {
            "started": self.started,
            "outcome": "success" if self._result is not None and self._error is None else outcomes.get(
                self._error, "pending" if self._error is None else "other_failure"
            ),
            "received": self._received,
            "vvp": self._vvp,
            "http_responses": self._http_responses,
            "seq_mismatches": self._seq_mismatches,
            "parse_stage": self._parse_stage,
            "http_status": self._http_status,
            "request": "month" if self._by_month else "day",
            "sequence": self._sequence,
            "month_http_status": self._month_status,
            "month_recording_days": self._month_count,
            "day_listed": self._day_listed,
            "fallback_used": self._fallback_used,
            "transport_sent_acked_handshake": self._transport,
            **({"playback": self._playback_state, "playback_ack": self._playback_ack,
                "stop_sent": self._stop_sent, "stop_ack": self._stop_ack,
                "video_frames": self._media_frames, "video_bytes": self._media_bytes,
                "keyframes": self._keyframes} if self._playback else {}),
        }

    def start(self, send: Callable[[bytes], None]) -> None:
        """Send the initial request after IVA startup; never start twice."""
        if self.done or self._deadline is not None:
            raise RuntimeError("SD query is single-use")
        self._send = send
        packet, self._packet = self._packet, b""
        self._send_packet(packet)

    def _send_packet(self, packet: bytes) -> None:
        self._deadline = self._clock() + self._timeout_s
        if self._send is None:
            self.fail("SD request could not be sent")
            return
        try:
            self._send(packet)
        except (OSError, RuntimeError, ValueError):
            self.fail("SD request could not be sent")

    def fail(self, reason: str) -> None:
        """Finish with a fixed, non-sensitive diagnostic message."""
        if not self.done:
            self._error = reason
            self._packet = b""
            self._next_packet_factory = None
            self._send = None

    def expire(self) -> None:
        """End a silent request; does not send a retry or alter recordings."""
        if self.done:
            return
        if self._cancelled is not None and self._cancelled():
            if self.playback_active:
                if self.clip is not None:
                    self.clip.failed = True
                self.stop_playback()
            elif self._playback_state != "stopping":
                self.fail("SD media request cancelled")
            if self._playback_state != "stopping":
                return
        if self.playback_active and self.clip is not None and self._last_media_at is not None:
            idle = self._clock() - self._last_media_at
            if idle >= (1.5 if self.clip.complete else 12.0):
                self.stop_playback()
                return
        if self._deadline is not None and self._clock() >= self._deadline:
            if self._playback_state == "playing":
                self.stop_playback()
            elif self._playback_state == "stopping":
                self._playback_state = "finished"
                self._send = None
            else:
                self.fail("SD request timed out")

    def feed(self, payload: bytes) -> bool:
        """Accept only the matching response, ignoring unrelated data.

        The live-session transport already unwraps complete IVA data frames.
        """
        self.expire()
        if self.done or self._deadline is None:
            return False
        self._received += 1
        if len(payload) < 16:
            return False
        magic, _, seq, command = struct.unpack_from(">IIII", payload)
        if magic != VVP_MAGIC:
            return False
        self._vvp += 1
        if self._playback_state in ("playing", "stopping"):
            self._feed_playback_ack(payload, seq, command)
            return True
        if command != VVP_SD_HTTP_RESPONSE:
            return False
        self._http_responses += 1
        if seq != self._sequence:
            self._seq_mismatches += 1
            return False
        try:
            self._parse_stage = "vvp"
            body = parse_sd_vvp_response(payload, VVP_SD_HTTP_RESPONSE, self._sequence)
            self._parse_stage = "envelope"
            # Inspect only the bounded numeric HTTP code, never store the body.
            try:
                envelope = json.loads(body)
                status = envelope.get("http_code") if isinstance(envelope, dict) else None
                if type(status) is int and 100 <= status <= 599:
                    self._http_status = status
            except (ValueError, UnicodeError, RecursionError):
                pass
            self._parse_stage = "result"
            result = (
                parse_sd_month(body, self._day) if self._by_month else parse_sd_day(body)
            )
            if self._by_month and self._next_packet_factory is not None:
                # The second request belongs to the same authenticated P2P session.
                # A failed/malformed/expired month result never sends a day request.
                self._month_count = len(result)
                self._month_status = self._http_status
                self._day_listed = self._day in result
                if not self._day_listed and not self._fallback_to_latest:
                    # Explicit browser selection must never silently use another day.
                    self._result = ()
                    if self._playback:
                        self._playback_state = "no_recordings"
                    self._next_packet_factory = None
                    self._send = None
                    self._parse_stage = "complete"
                    return True
                if self._fallback_to_latest and not self._day_listed:
                    # Only select a recorded day at or before the requested day.
                    # Never fabricate an interval or probe unlisted dates.
                    eligible = [d for d in result if d <= self._day]
                    if not eligible:
                        self._result = ()
                        if self._playback:
                            self._playback_state = "no_recordings"
                        self._next_packet_factory = None
                        self._send = None
                        self._parse_stage = "complete"
                        return True
                    self._day = max(eligible)
                    self._fallback_used = True
                self._by_month = False
                self._sequence = 1
                self._parse_stage = "none"
                self._http_status = None
                factory, self._next_packet_factory = self._next_packet_factory, None
                self._send_packet(factory(self._day))
            else:
                self._result = result
                self._parse_stage = "complete"
                if self._playback and result:
                    self._begin_playback(result)
                else:
                    if self._playback:
                        self._playback_state = "no_recordings"
                    self._send = None
        except ValueError:
            self.fail("Invalid or rejected SD response")
        return True

    @property
    def playback_active(self) -> bool:
        """Whether the worker should route recording media into the parser."""
        return self._playback_state == "playing"

    @property
    def playback_keyframe_seen(self) -> bool:
        return self._keyframes > 0

    def _begin_playback(self, intervals: tuple[RecordingInterval, ...]) -> None:
        # Use the actual latest recorded interval, not an invented wall time.
        interval = self._selected_interval
        if interval is not None and interval not in intervals:
            self._playback_state = "recording_missing"
            self._send = None
            return
        if interval is None:
            interval = max(intervals, key=lambda value: value.start)
        send, signer = self._send, self._playback_signer
        if send is None or signer is None:
            self._playback_state = "send_failed"
            return
        self._playback_state = "playing"
        self._last_media_at = self._clock()
        self._deadline = self._clock() + (10.0 if self.clip is None else self.clip.duration + 15.0)
        try:
            send(build_sd_vvp_packet(
                VVP_SD_PLAYBACK, 2,
                build_playback_start(datetime.combine(self._day, interval.start)), signer,
            ))
        except (OSError, RuntimeError, ValueError):
            # Start might have reached the camera even if a partial send failed.
            self.stop_playback()

    def observe_playback_media(self, frames: int, size: int, keyframe: bool) -> None:
        """Count accepted elementary stream data; never retain the actual video."""
        if not self.playback_active:
            return
        if frames:
            self._last_media_at = self._clock()
        self._media_frames += frames
        self._media_bytes += size
        self._keyframes += int(keyframe)
        if self.clip is not None:
            if self.clip.done:
                self.stop_playback()
        elif self._keyframes and self._media_frames >= 10:
            self.stop_playback()

    def _feed_playback_ack(self, payload: bytes, seq: int, command: int) -> None:
        if command != VVP_SD_PLAYBACK_ACK or seq not in (2, 3):
            return
        try:
            body = parse_sd_vvp_response(payload, VVP_SD_PLAYBACK_ACK, seq)
            parse_playback_ack(body, PLAYBACK_START if seq == 2 else PLAYBACK_STOP)
        except ValueError:
            return
        if seq == 2:
            self._playback_ack = True
        elif self._playback_state == "stopping":
            self._stop_ack = True
            self._playback_state = "finished"
            self._send = None

    def stop_playback(self) -> None:
        """Best-effort native stop, once, on the transport worker thread."""
        if not self.playback_active:
            return
        self._playback_state = "stopping"
        self._deadline = self._clock() + 0.75
        send, signer = self._send, self._playback_signer
        if send is not None and signer is not None:
            try:
                send(build_sd_vvp_packet(
                    VVP_SD_PLAYBACK, 3, build_playback_stop(), signer,
                ))
                self._stop_sent = True
            except (OSError, RuntimeError, ValueError):
                self._playback_state = "stop_failed"
                self._send = None

    def result(self) -> SdResult:
        """Return the result, or raise a fixed error without raw packet data."""
        if self._error is not None:
            raise RuntimeError(self._error)
        if self._result is None or not self.done:
            raise RuntimeError("SD query has not completed")
        return self._result

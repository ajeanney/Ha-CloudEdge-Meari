"""Experimental, offline SD-recording protocol helpers for modern VVP.

No transport, authentication derivation or Home Assistant entities are provided
here. Callers must establish a separate, authenticated playback session first.
"""

from __future__ import annotations

import base64
import calendar
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
import json
import re
import struct

from .protocol import VVP_MAGIC

VVP_SD_HTTP_REQUEST = 0x8000
VVP_SD_HTTP_RESPONSE = 0x8001
VVP_SD_PLAYBACK = 0x131A
VVP_SD_PLAYBACK_ACK = 0x131B

PLAYBACK_START = 16
PLAYBACK_STOP = 1

_HEADER = struct.Struct(">IIII32sI")
_CONTROL = struct.Struct("<IIIHBBBBBB4s")
_ACK = struct.Struct("<III")
_MAX_BODY = 1024 * 1024
_TIME_RANGE = re.compile(r"([0-9]{6})-([0-9]{6})")
AuthSigner = Callable[[int, int, int], str]


@dataclass(frozen=True)
class RecordingInterval:
    """Camera-reported wall-clock interval, without a timezone assumption."""

    start: time
    end: time


def build_sd_search_request(day: date, *, by_month: bool, password: str) -> bytes:
    """Build the inner HTTP/1.0 request; password derivation is not assumed."""
    if not password or not password.isascii():
        raise ValueError("An ASCII camera HTTP credential is required")
    if any(ord(char) < 32 or ord(char) == 127 for char in password):
        raise ValueError("Invalid camera HTTP credential")
    path = "/devices/record/search_by_month" if by_month else (
        "/devices/record/search_by_day"
    )
    fields = {"action": "POST", "rec_type": 0, "videoid": 0}
    if by_month:
        fields["month"] = f"{day.year:04d}{day.month:02d}"
    else:
        fields["version"] = 1
        fields["day"] = f"{day.year:04d}{day.month:02d}{day.day:02d}"
    fields["deviceurl"] = f"http://127.0.0.1{path}"
    body = json.dumps(fields, separators=(",", ":")).replace("/", r"\/").encode("ascii")
    authorization = base64.b64encode(f"admin:{password}".encode("ascii")).decode("ascii")
    header = (
        f"POST {path} HTTP/1.0\r\n"
        "Host: 127.0.0.1\r\n"
        "User-Agent: Awesome HTTP Client\r\n"
        "Content-Type: text/plain, charset=us-ascii\r\n"
        "Connection: close\r\n"
        f"Authorization: Basic {authorization}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    )
    return header.encode("ascii") + body


def build_sd_vvp_packet(
    command: int, sequence: int, body: bytes, signer: AuthSigner
) -> bytes:
    """Frame a request using a caller-supplied VVP authentication method."""
    if command not in (VVP_SD_HTTP_REQUEST, VVP_SD_PLAYBACK):
        raise ValueError("Unsupported SD request command")
    if not 0 <= sequence <= 0xFFFFFFFF or len(body) > _MAX_BODY:
        raise ValueError("Invalid VVP sequence or body length")
    if command == VVP_SD_PLAYBACK and len(body) != _CONTROL.size:
        raise ValueError("Invalid SD playback command length")
    auth = signer(sequence, command, len(body))
    if not isinstance(auth, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", auth):
        raise ValueError("Invalid VVP authentication format")
    return _HEADER.pack(
        VVP_MAGIC, 1, sequence, command, auth.encode("ascii"), len(body)
    ) + body


def parse_sd_vvp_response(packet: bytes, command: int, sequence: int) -> bytes:
    """Extract one complete, correlated SD response from an authenticated transport.

    This validates framing, not the authenticity of the underlying session.
    The input must be a complete VVP packet after removing IVA framing.
    """
    if command not in (VVP_SD_HTTP_RESPONSE, VVP_SD_PLAYBACK_ACK):
        raise ValueError("Unsupported SD response command")
    if len(packet) < _HEADER.size:
        raise ValueError("Truncated VVP header")
    magic, version, received_seq, received_cmd, _, length = _HEADER.unpack_from(packet)
    if (magic, version, received_seq, received_cmd) != (
        VVP_MAGIC, 1, sequence, command
    ):
        raise ValueError("Unexpected VVP response")
    if length > _MAX_BODY or len(packet) != _HEADER.size + length:
        raise ValueError("Invalid VVP response length")
    return packet[_HEADER.size:]


def _parse_search_result(body: bytes) -> list:
    """Decode the nested JSON envelope without exposing credential-bearing data."""
    if len(body) > _MAX_BODY:
        raise ValueError("SD response too large")
    try:
        envelope = json.loads(body)
        if not isinstance(envelope, dict) or type(envelope.get("http_code")) is not int:
            raise ValueError("Invalid SD response envelope")
        if envelope["http_code"] != 200:
            raise ValueError("SD search returned an error")
        result = envelope.get("http_result")
        if not isinstance(result, str):
            raise ValueError("Invalid SD result")
        entries = json.loads(result)
    except (UnicodeError, RecursionError, json.JSONDecodeError):
        raise ValueError("Invalid SD response JSON") from None
    if not isinstance(entries, list):
        raise ValueError("SD result must be a list")
    return entries


def parse_sd_month(body: bytes, month: date) -> tuple[date, ...]:
    """Return recording days; accept calendar-sized or zero-padded 31-day lists."""
    flags = _parse_search_result(body)
    days = calendar.monthrange(month.year, month.month)[1]
    if len(flags) not in (days, 31):
        raise ValueError("Unexpected SD month result length")
    if any(type(flag) is not int or flag not in (0, 1) for flag in flags):
        raise ValueError("Invalid SD month flag")
    if any(flags[days:]):
        raise ValueError("SD result flags nonexistent calendar days")
    return tuple(
        date(month.year, month.month, index)
        for index, flag in enumerate(flags[:days], start=1) if flag
    )


def parse_sd_day(body: bytes) -> tuple[RecordingInterval, ...]:
    """Parse reported time ranges; preserve ordering and midnight semantics."""
    intervals = []
    for value in _parse_search_result(body):
        match = _TIME_RANGE.fullmatch(value) if isinstance(value, str) else None
        if not match:
            raise ValueError("Invalid SD recording interval")
        try:
            start, end = (
                time(int(item[:2]), int(item[2:4]), int(item[4:]))
                for item in match.groups()
            )
        except ValueError:
            raise ValueError("Invalid SD recording time") from None
        intervals.append(RecordingInterval(start, end))
    return tuple(intervals)


def build_playback_start(camera_time: datetime) -> bytes:
    """Encode the observed start command using explicit camera-local wall time.

    Timezone conversion is intentionally the caller's responsibility.
    """
    if camera_time.tzinfo is not None or camera_time.microsecond:
        raise ValueError("Provide camera-local wall time at whole-second precision")
    return _CONTROL.pack(
        0, PLAYBACK_START, 0,
        camera_time.year, camera_time.month, camera_time.day, 0,
        camera_time.hour, camera_time.minute, camera_time.second,
        b"\x01\x02\x00\x00",
    )


def build_playback_stop() -> bytes:
    """Encode the observed exit-playback command with zero datetime."""
    return _CONTROL.pack(0, PLAYBACK_STOP, 0, 0, 0, 0, 0, 0, 0, 0, bytes(4))


def parse_playback_ack(body: bytes, expected_subcommand: int) -> tuple[int, int]:
    """Validate the echoed subcommand; return the two not-yet-defined fields."""
    if len(body) != _ACK.size:
        raise ValueError("Invalid SD playback acknowledgement length")
    subcommand, field1, field2 = _ACK.unpack(body)
    if subcommand != expected_subcommand:
        raise ValueError("Unexpected SD playback acknowledgement")
    return field1, field2

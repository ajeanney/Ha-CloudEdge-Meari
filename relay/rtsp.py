"""A small RTSP client: the camera's own local video, with no vendor in between.

Why not let ffmpeg open the RTSP address itself: the address would have to
carry the camera password, and command-line arguments are visible to every
user of the machine. This client keeps the password in memory, receives the
stream over one TCP connection (RTP interleaved) and hands out complete video
frames and audio packets.

Everything read here comes from the camera, so it is treated as hostile:
sizes are bounded and a malformed packet is dropped, never trusted.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

START_CODE = b"\x00\x00\x00\x01"
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
KEEPALIVE_S = 15.0
SILENCE_TIMEOUT_S = 10.0

VideoCallback = Callable[[bytes, int, bool], None]  # (frame, rtp timestamp, is keyframe)
AudioCallback = Callable[[bytes], None]


class RtspError(Exception):
    """The stream could not be opened or broke."""


@dataclass
class Track:
    kind: str  # "video" or "audio"
    payload_type: int
    codec: str = ""
    clock: int = 90000
    control: str = ""
    fmtp: dict[str, str] = field(default_factory=dict)


def parse_sdp(text: str) -> list[Track]:
    """Read the media sections of a stream description."""
    tracks: list[Track] = []
    current: Track | None = None
    for raw in text.splitlines()[:400]:
        line = raw.strip()
        if line.startswith("m="):
            parts = line[2:].split()
            current = None
            if len(parts) >= 4 and parts[0] in {"video", "audio"} and parts[3].isdigit():
                current = Track(kind=parts[0], payload_type=int(parts[3]))
                if current.kind == "audio" and current.payload_type == 0:
                    current.codec, current.clock = "PCMU", 8000
                tracks.append(current)
        elif current is None:
            continue
        elif line.startswith("a=rtpmap:"):
            match = re.match(r"a=rtpmap:(\d+)\s+([A-Za-z0-9.-]+)/(\d+)", line)
            if match and int(match.group(1)) == current.payload_type:
                current.codec = match.group(2).upper()
                current.clock = int(match.group(3))
        elif line.startswith("a=fmtp:"):
            _, _, params = line.partition(" ")
            for item in params.split(";"):
                key, sep, value = item.strip().partition("=")
                if sep:
                    current.fmtp[key.strip().lower()] = value.strip()
        elif line.startswith("a=control:"):
            current.control = line[len("a=control:"):].strip()
    return tracks


def _decode_parameter_sets(text: str) -> list[bytes]:
    out = []
    for item in text.split(","):
        try:
            nal = base64.b64decode(item.strip(), validate=True)
        except (binascii.Error, ValueError):
            continue
        if 0 < len(nal) <= 4096:
            out.append(nal)
    return out


class H264Depacketizer:
    """Rebuilds H.264 frames from RTP payloads (RFC 6184: single, STAP-A, FU-A)."""

    codec = "h264"

    def __init__(self, fmtp: dict[str, str]) -> None:
        self._parameter_sets = _decode_parameter_sets(fmtp.get("sprop-parameter-sets", ""))
        self._nals: list[bytes] = []
        self._size = 0
        self._fragment: bytearray | None = None
        self._timestamp: int | None = None

    def _nal_type(self, nal: bytes) -> int:
        return nal[0] & 0x1F

    def _is_key(self, nal: bytes) -> bool:
        return self._nal_type(nal) == 5

    def _is_parameter(self, nal: bytes) -> bool:
        return self._nal_type(nal) in (7, 8)

    def _add(self, nal: bytes) -> None:
        if not nal:
            return
        self._size += len(nal)
        if self._size > MAX_FRAME_BYTES:
            self._nals, self._size, self._fragment = [], 0, None  # absurd frame: drop it
            return
        self._nals.append(bytes(nal))

    def _flush(self) -> list[tuple[bytes, int, bool]]:
        nals, timestamp = self._nals, self._timestamp
        self._nals, self._size, self._fragment = [], 0, None
        if not nals or timestamp is None:
            return []
        key = any(self._is_key(n) for n in nals)
        if key and not any(self._is_parameter(n) for n in nals):
            nals = [*self._parameter_sets, *nals]
        return [(b"".join(START_CODE + n for n in nals), timestamp, key)]

    def _unpack(self, payload: bytes) -> None:
        kind = payload[0] & 0x1F
        if 1 <= kind <= 23:
            self._add(payload)
        elif kind == 24:  # STAP-A: several small units in one packet
            offset = 1
            while offset + 2 <= len(payload):
                size = int.from_bytes(payload[offset:offset + 2], "big")
                offset += 2
                if size == 0 or offset + size > len(payload):
                    break
                self._add(payload[offset:offset + size])
                offset += size
        elif kind == 28 and len(payload) >= 2:  # FU-A: one unit over several packets
            header = payload[1]
            if header & 0x80:
                self._fragment = bytearray([(payload[0] & 0xE0) | (header & 0x1F)])
            if self._fragment is None:
                return  # middle of a unit whose start we never saw
            self._fragment += payload[2:]
            if len(self._fragment) > MAX_FRAME_BYTES:
                self._fragment = None
            elif header & 0x40:
                self._add(bytes(self._fragment))
                self._fragment = None

    def feed(self, payload: bytes, marker: bool, timestamp: int) -> list[tuple[bytes, int, bool]]:
        """Take one RTP payload; return the frames it completes."""
        frames: list[tuple[bytes, int, bool]] = []
        if not payload:
            return frames
        if self._timestamp is not None and timestamp != self._timestamp:
            frames += self._flush()
        self._timestamp = timestamp
        self._unpack(payload)
        if marker:
            frames += self._flush()
        return frames


class H265Depacketizer(H264Depacketizer):
    """Same job for H.265 (RFC 7798: single, AP, FU)."""

    codec = "hevc"

    def __init__(self, fmtp: dict[str, str]) -> None:
        super().__init__({})
        self._parameter_sets = [
            nal for key in ("sprop-vps", "sprop-sps", "sprop-pps")
            for nal in _decode_parameter_sets(fmtp.get(key, ""))
        ]

    def _nal_type(self, nal: bytes) -> int:
        return (nal[0] >> 1) & 0x3F

    def _is_key(self, nal: bytes) -> bool:
        return 16 <= self._nal_type(nal) <= 21

    def _is_parameter(self, nal: bytes) -> bool:
        return self._nal_type(nal) in (32, 33, 34)

    def _unpack(self, payload: bytes) -> None:
        if len(payload) < 3:
            return
        kind = (payload[0] >> 1) & 0x3F
        if kind == 48:  # aggregation packet
            offset = 2
            while offset + 2 <= len(payload):
                size = int.from_bytes(payload[offset:offset + 2], "big")
                offset += 2
                if size == 0 or offset + size > len(payload):
                    break
                self._add(payload[offset:offset + size])
                offset += size
        elif kind == 49:  # fragmentation unit
            header = payload[2]
            if header & 0x80:
                self._fragment = bytearray([(payload[0] & 0x81) | ((header & 0x3F) << 1), payload[1]])
            if self._fragment is None:
                return
            self._fragment += payload[3:]
            if len(self._fragment) > MAX_FRAME_BYTES:
                self._fragment = None
            elif header & 0x40:
                self._add(bytes(self._fragment))
                self._fragment = None
        else:
            self._add(payload)


def parse_rtp(packet: bytes) -> tuple[int, bool, int, bytes] | None:
    """Return (payload type, marker, timestamp, payload), or None if malformed."""
    if len(packet) < 12 or packet[0] >> 6 != 2:
        return None
    csrc = packet[0] & 0x0F
    offset = 12 + 4 * csrc
    if packet[0] & 0x10:  # header extension
        if len(packet) < offset + 4:
            return None
        offset += 4 + 4 * int.from_bytes(packet[offset + 2:offset + 4], "big")
    end = len(packet)
    if packet[0] & 0x20 and end > offset:  # padding
        end -= packet[-1]
    if offset > end:
        return None
    return packet[1] & 0x7F, bool(packet[1] & 0x80), int.from_bytes(packet[4:8], "big"), packet[offset:end]


def _quoted(header: str, name: str) -> str:
    match = re.search(name + r'="([^"]*)"', header)
    return match.group(1) if match else ""


class RtspClient:
    """Plays one RTSP address over a single TCP connection."""

    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        user: str,
        password: str,
        on_video: VideoCallback,
        on_audio: AudioCallback,
        timeout: float = 8.0,
    ) -> None:
        self._host, self._port = host, port
        self._url = f"rtsp://{host}:{port}{path}"
        self._user, self._password = user, password
        self._on_video, self._on_audio = on_video, on_audio
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._buffer = bytearray()
        self._cseq = 0
        self._session = ""
        self._challenge = ""
        self._nonce_count = 0
        self.codec = ""

    # --- wire -----------------------------------------------------------------

    def _fill(self, need: int) -> None:
        assert self._sock is not None
        while len(self._buffer) < need:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RtspError("connection closed")
            self._buffer += chunk

    def _take(self, count: int) -> bytes:
        self._fill(count)
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    def _read_response(self) -> tuple[int, dict[str, str], str]:
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > MAX_RESPONSE_BYTES:
                raise RtspError("oversized response")
            self._fill(len(self._buffer) + 1)
        head, _, _rest = bytes(self._buffer).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        match = re.match(r"RTSP/1\.\d (\d{3})", lines[0])
        if not match:
            raise RtspError("not an RTSP answer")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            key, sep, value = line.partition(":")
            if sep:
                headers[key.strip().lower()] = value.strip()
        length = headers.get("content-length", "0")
        size = int(length) if length.isdigit() else 0
        if size > MAX_RESPONSE_BYTES:
            raise RtspError("oversized response")
        del self._buffer[:len(head) + 4]
        return int(match.group(1)), headers, self._take(size).decode("latin-1") if size else ""

    def _authorization(self, method: str, url: str) -> str:
        challenge = self._challenge
        if not challenge:
            return ""
        if challenge.lower().startswith("basic"):
            token = base64.b64encode(f"{self._user}:{self._password}".encode()).decode()
            return f"Authorization: Basic {token}\r\n"
        realm, nonce = _quoted(challenge, "realm"), _quoted(challenge, "nonce")
        ha1 = hashlib.md5(f"{self._user}:{realm}:{self._password}".encode()).hexdigest()  # noqa: S324 - protocol
        ha2 = hashlib.md5(f"{method}:{url}".encode()).hexdigest()  # noqa: S324
        fields = f'username="{self._user}", realm="{realm}", nonce="{nonce}", uri="{url}"'
        if "auth" in _quoted(challenge, "qop").split(","):
            self._nonce_count += 1
            count, cnonce = f"{self._nonce_count:08x}", os.urandom(8).hex()
            digest = hashlib.md5(f"{ha1}:{nonce}:{count}:{cnonce}:auth:{ha2}".encode()).hexdigest()  # noqa: S324
            fields += f', qop=auth, nc={count}, cnonce="{cnonce}"'
        else:
            digest = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()  # noqa: S324
        opaque = _quoted(challenge, "opaque")
        if opaque:
            fields += f', opaque="{opaque}"'
        return f'Authorization: Digest {fields}, response="{digest}"\r\n'

    def _send(self, method: str, url: str, extra: str = "") -> None:
        assert self._sock is not None
        self._cseq += 1
        session = f"Session: {self._session}\r\n" if self._session else ""
        request = (
            f"{method} {url} RTSP/1.0\r\nCSeq: {self._cseq}\r\nUser-Agent: EyesEdge\r\n"
            f"{session}{self._authorization(method, url)}{extra}\r\n"
        )
        self._sock.sendall(request.encode("latin-1"))

    def _request(self, method: str, url: str, extra: str = "") -> tuple[int, dict[str, str], str]:
        self._send(method, url, extra)
        status, headers, body = self._read_response()
        if status == 401 and not self._challenge and "www-authenticate" in headers:
            self._challenge = headers["www-authenticate"]
            self._send(method, url, extra)
            status, headers, body = self._read_response()
        if status == 401:
            raise RtspError("camera refused the credentials")
        if status != 200:
            raise RtspError(f"{method} answered {status}")
        return status, headers, body

    def _track_url(self, control: str, base: str) -> str:
        """Address of one track. A full address from the camera only lends its path."""
        if control.startswith("rtsp://"):
            path = "/" + control.split("/", 3)[3] if control.count("/") >= 3 else "/"
            return f"rtsp://{self._host}:{self._port}{path}"
        return base.rstrip("/") + "/" + control.lstrip("/")

    # --- session --------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        """Play until ``stop`` is set. Raises :class:`RtspError` when the stream breaks."""
        try:
            self._sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
            self._sock.settimeout(self._timeout)
            _, _, sdp = self._request("DESCRIBE", self._url, "Accept: application/sdp\r\n")
            tracks = parse_sdp(sdp)
            video = next((t for t in tracks if t.kind == "video" and t.codec in {"H264", "H265", "HEVC"}), None)
            if video is None:
                raise RtspError("no supported video track")
            audio = next((t for t in tracks if t.kind == "audio" and t.codec == "PCMU"), None)
            depacketizer = H264Depacketizer(video.fmtp) if video.codec == "H264" else H265Depacketizer(video.fmtp)
            self.codec = depacketizer.codec
            _, headers, _ = self._request(
                "SETUP", self._track_url(video.control, self._url),
                "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n",
            )
            self._session = headers.get("session", "").split(";")[0].strip()
            if audio is not None:
                self._request(
                    "SETUP", self._track_url(audio.control, self._url),
                    "Transport: RTP/AVP/TCP;unicast;interleaved=2-3\r\n",
                )
            self._request("PLAY", self._url, "Range: npt=0.000-\r\n")
            self._pump(stop, depacketizer, video.payload_type, audio.payload_type if audio else -1)
        except (OSError, ValueError, IndexError) as exc:
            raise RtspError(type(exc).__name__) from exc
        finally:
            self.close()

    def _pump(self, stop: threading.Event, depacketizer: H264Depacketizer, video_pt: int, audio_pt: int) -> None:
        assert self._sock is not None
        self._sock.settimeout(2.0)
        last_data = last_keepalive = time.monotonic()
        while not stop.is_set():
            now = time.monotonic()
            if now - last_keepalive > KEEPALIVE_S:
                self._send("OPTIONS", self._url)  # its answer is skipped below
                last_keepalive = now
            try:
                first = self._take(1)
            except socket.timeout:
                if time.monotonic() - last_data > SILENCE_TIMEOUT_S:
                    raise RtspError("camera went silent") from None
                continue
            if first == b"$":
                header = self._take(3)
                packet = self._take(int.from_bytes(header[1:3], "big"))
                last_data = time.monotonic()
                if header[0] not in (0, 2):
                    continue  # RTCP reports
                parsed = parse_rtp(packet)
                if parsed is None:
                    continue
                payload_type, marker, timestamp, payload = parsed
                if header[0] == 0 and payload_type == video_pt:
                    for frame, stamp, key in depacketizer.feed(payload, marker, timestamp):
                        self._on_video(frame, stamp, key)
                elif header[0] == 2 and payload_type == audio_pt and payload:
                    self._on_audio(payload)
            elif first == b"R":
                self._buffer[:0] = first
                self._read_response()  # answer to a keep-alive
            else:
                raise RtspError("stream out of sync")

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            if self._session:
                self._cseq += 1
                sock.sendall(
                    f"TEARDOWN {self._url} RTSP/1.0\r\nCSeq: {self._cseq}\r\nSession: {self._session}\r\n"
                    f"{self._authorization('TEARDOWN', self._url)}\r\n".encode("latin-1")
                )
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

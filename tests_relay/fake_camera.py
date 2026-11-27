"""A simulated ONVIF + RTSP camera for the local backend tests.

It speaks just enough of both protocols to exercise the relay's real client
code over real sockets: WS-Security and RTSP Digest checks, two video
profiles, an interleaved RTP stream of genuine H.264 with G.711 audio,
movement, saved positions, restart and motion events.
"""

from __future__ import annotations

import base64
import hashlib
import re
import socket
import struct
import subprocess
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

REALM = "fake-camera"


@lru_cache(maxsize=1)
def access_units() -> tuple[tuple[bytes, ...], ...]:
    """Two seconds of real H.264 (20 frames a second, a key frame each second)."""
    done = subprocess.run(  # noqa: S603 - fixed arguments
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc2=size=320x240:rate=20", "-t", "2", "-c:v", "libx264",
         "-preset", "ultrafast", "-bf", "0", "-g", "20", "-pix_fmt", "yuv420p",
         "-x264-params", "aud=1:slices=1:repeat-headers=1", "-f", "h264", "pipe:1"],
        capture_output=True, check=True, timeout=60,
    )
    nals = [n for n in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", done.stdout) if n]
    units: list[list[bytes]] = []
    for nal in nals:
        if nal[0] & 0x1F == 9 or not units:  # an access-unit delimiter opens a frame
            units.append([])
        if nal[0] & 0x1F != 9:
            units[-1].append(nal)
    return tuple(tuple(u) for u in units if u)


def soap(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        f"<s:Body>{body}</s:Body></s:Envelope>"
    ).encode()


class FakeCamera:
    def __init__(self, password: str = "local-pass", user: str = "admin") -> None:
        self.user, self.password = user, password
        self.serial = "128565198"
        self.motion = False
        self.presets: dict[str, str] = {}  # token -> name
        self.moves: list[tuple[float, float]] = []
        self.stops = 0
        self.gotos: list[str] = []
        self.reboots = 0
        self.key_requests = 0
        self.stream_host = "127.0.0.1"  # tests replace it with a foreign address
        self.viewers = 0
        self._stop = threading.Event()
        self._nonce = hashlib.md5(str(time.time()).encode()).hexdigest()  # noqa: S324
        self._rtsp = socket.socket()
        self._rtsp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._rtsp.bind(("127.0.0.1", 0))
        self._rtsp.listen(8)
        self._rtsp.settimeout(0.3)
        self.rtsp_port = self._rtsp.getsockname()[1]
        camera = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return None

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8", "replace")
                status, answer = camera.answer(self.path, body)
                self.send_response(status)
                self.send_header("Content-Type", "application/soap+xml")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.onvif_port = self._http.server_address[1]
        self._threads = [
            threading.Thread(target=self._http.serve_forever, daemon=True),
            threading.Thread(target=self._accept, daemon=True),
        ]

    def start(self) -> "FakeCamera":
        access_units()
        for thread in self._threads:
            thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._http.shutdown()
        self._http.server_close()
        self._rtsp.close()

    # --- ONVIF ----------------------------------------------------------------

    def _authorised(self, body: str) -> bool:
        user = re.search(r"<Username>([^<]*)</Username>", body)
        digest = re.search(r"<Password[^>]*>([^<]*)</Password>", body)
        nonce = re.search(r"<Nonce[^>]*>([^<]*)</Nonce>", body)
        created = re.search(r"<Created[^>]*>([^<]*)</Created>", body)
        if not (user and digest and nonce and created) or user.group(1) != self.user:
            return False
        expected = base64.b64encode(
            hashlib.sha1(base64.b64decode(nonce.group(1)) + created.group(1).encode() + self.password.encode()).digest()  # noqa: S324
        ).decode()
        return expected == digest.group(1)

    def answer(self, path: str, body: str) -> tuple[int, bytes]:
        match = re.search(r"<s:Body><(\w+)", body)
        action = match.group(1) if match else ""
        if action == "GetSystemDateAndTime":
            return 200, soap("<GetSystemDateAndTimeResponse><Year>2026</Year></GetSystemDateAndTimeResponse>")
        if not self._authorised(body):
            return 400, soap("<s:Fault><s:Reason><s:Text>Sender not Authorized</s:Text></s:Reason></s:Fault>")
        token = (re.search(r"<PresetToken>([^<]*)</PresetToken>", body) or [None, ""])[1]
        if action == "GetDeviceInformation":
            return 200, soap(
                "<GetDeviceInformationResponse><Manufacturer>Fake</Manufacturer><Model>Sim B17T</Model>"
                f"<FirmwareVersion>sim-1</FirmwareVersion><SerialNumber>{self.serial}</SerialNumber>"
                "</GetDeviceInformationResponse>"
            )
        if action == "GetProfiles":
            profile = (
                '<Profiles token="{t}"><VideoEncoderConfiguration><Encoding>H264</Encoding>'
                "<Resolution><Width>{w}</Width><Height>{h}</Height></Resolution>"
                "</VideoEncoderConfiguration></Profiles>"
            )
            return 200, soap(
                "<GetProfilesResponse>" + profile.format(t="PROFILE_000", w=320, h=240)
                + profile.format(t="PROFILE_001", w=160, h=120) + "</GetProfilesResponse>"
            )
        if action == "GetStreamUri":
            channel = "102" if "PROFILE_001" in body else "101"
            return 200, soap(
                f"<GetStreamUriResponse><MediaUri><Uri>rtsp://{self.stream_host}:{self.rtsp_port}"
                f"/Streaming/Channels/{channel}</Uri></MediaUri></GetStreamUriResponse>"
            )
        if action == "SetSynchronizationPoint":
            self.key_requests += 1
            return 200, soap("<SetSynchronizationPointResponse/>")
        if action == "ContinuousMove":
            speed = re.search(r'x="(-?[\d.]+)" y="(-?[\d.]+)"', body)
            self.moves.append((float(speed.group(1)), float(speed.group(2))) if speed else (0.0, 0.0))
            return 200, soap("<ContinuousMoveResponse/>")
        if action == "Stop":
            self.stops += 1
            return 200, soap("<StopResponse/>")
        if action == "GetPresets":
            items = "".join(f'<Preset token="{t}"><Name>{n}</Name></Preset>' for t, n in self.presets.items())
            return 200, soap(f"<GetPresetsResponse>{items}</GetPresetsResponse>")
        if action == "SetPreset":
            name = (re.search(r"<PresetName>([^<]*)</PresetName>", body) or [None, ""])[1]
            token = token or f"PRESET_{len(self.presets)}"
            self.presets[token] = name
            return 200, soap(f"<SetPresetResponse><PresetToken>{token}</PresetToken></SetPresetResponse>")
        if action == "GotoPreset":
            if token not in self.presets:
                return 400, soap("<s:Fault><s:Reason><s:Text>NoToken</s:Text></s:Reason></s:Fault>")
            self.gotos.append(token)
            return 200, soap("<GotoPresetResponse/>")
        if action == "RemovePreset":
            self.presets.pop(token, None)
            return 200, soap("<RemovePresetResponse/>")
        if action == "SystemReboot":
            self.reboots += 1
            return 200, soap("<SystemRebootResponse><Message>Rebooting</Message></SystemRebootResponse>")
        if action == "CreatePullPointSubscription":
            return 200, soap(
                "<CreatePullPointSubscriptionResponse><SubscriptionReference>"
                f"<Address>http://127.0.0.1:{self.onvif_port}/event_service/Subscriber0</Address>"
                "</SubscriptionReference></CreatePullPointSubscriptionResponse>"
            )
        if action == "PullMessages":
            time.sleep(0.3)
            state = "true" if self.motion else "false"
            return 200, soap(
                "<PullMessagesResponse><NotificationMessage><Topic>tns1:VideoSource/MotionAlarm</Topic>"
                f'<Message><Data><SimpleItem Name="State" Value="{state}"/></Data></Message>'
                "</NotificationMessage></PullMessagesResponse>"
            )
        if action in {"Renew", "Unsubscribe"}:
            return 200, soap(f"<{action}Response/>")
        return 400, soap("<s:Fault><s:Reason><s:Text>Action Not Implemented</s:Text></s:Reason></s:Fault>")

    # --- RTSP -----------------------------------------------------------------

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._rtsp.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _digest_ok(self, method: str, header: str) -> bool:
        def field(name: str) -> str:
            match = re.search(name + r'="([^"]*)"', header)
            return match.group(1) if match else ""

        ha1 = hashlib.md5(f"{self.user}:{REALM}:{self.password}".encode()).hexdigest()  # noqa: S324
        ha2 = hashlib.md5(f"{method}:{field('uri')}".encode()).hexdigest()  # noqa: S324
        expected = hashlib.md5(f"{ha1}:{self._nonce}:{ha2}".encode()).hexdigest()  # noqa: S324
        return field("username") == self.user and field("response") == expected

    def _serve(self, client: socket.socket) -> None:
        lock = threading.Lock()
        playing = threading.Event()
        closed = threading.Event()
        buffer = b""

        def reply(cseq: str, status: str, extra: str = "", body: str = "") -> None:
            head = f"RTSP/1.0 {status}\r\nCSeq: {cseq}\r\n{extra}"
            if body:
                head += f"Content-Type: application/sdp\r\nContent-Length: {len(body)}\r\n"
            with lock:
                client.sendall((head + "\r\n" + body).encode())

        def stream() -> None:
            sequence = stamp = 0
            self.viewers += 1
            try:
                while not closed.is_set() and not self._stop.is_set():
                    for unit in access_units():
                        packets = []
                        for nal in unit:
                            if len(nal) <= 1200:
                                packets.append(nal)
                                continue
                            chunks = [nal[i:i + 1200] for i in range(1, len(nal), 1200)]
                            for index, chunk in enumerate(chunks):
                                flags = (0x80 if index == 0 else 0) | (0x40 if index == len(chunks) - 1 else 0)
                                packets.append(bytes([(nal[0] & 0xE0) | 28, flags | (nal[0] & 0x1F)]) + chunk)
                        for index, payload in enumerate(packets):
                            marker = 0x80 if index == len(packets) - 1 else 0
                            rtp = struct.pack("!BBHII", 0x80, marker | 96, sequence & 0xFFFF, stamp, 1) + payload
                            sequence += 1
                            with lock:
                                client.sendall(b"$\x00" + struct.pack("!H", len(rtp)) + rtp)
                        for _ in range(2):  # G.711 silence, 20 ms each
                            rtp = struct.pack("!BBHII", 0x80, 0, sequence & 0xFFFF, stamp, 2) + b"\xff" * 160
                            sequence += 1
                            with lock:
                                client.sendall(b"$\x02" + struct.pack("!H", len(rtp)) + rtp)
                        stamp = (stamp + 4500) & 0xFFFFFFFF
                        time.sleep(0.05)
                        if closed.is_set() or self._stop.is_set():
                            return
            except OSError:
                pass
            finally:
                self.viewers -= 1

        try:
            client.settimeout(1.0)
            while not self._stop.is_set():
                while b"\r\n\r\n" not in buffer:
                    try:
                        chunk = client.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        return
                    buffer += chunk
                head, _, buffer = buffer.partition(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                method = lines[0].split(" ")[0]
                headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
                cseq = headers.get("cseq", "0")
                if not self._digest_ok(method, headers.get("authorization", "")):
                    reply(cseq, "401 Unauthorized", f'WWW-Authenticate: Digest realm="{REALM}", nonce="{self._nonce}"\r\n')
                    continue
                if method == "DESCRIBE":
                    reply(cseq, "200 OK", body=(
                        "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=fake\r\nm=video 0 RTP/AVP 96\r\n"
                        "a=rtpmap:96 H264/90000\r\na=fmtp:96 packetization-mode=1\r\na=control:trackID=0\r\n"
                        "m=audio 0 RTP/AVP 97\r\na=rtpmap:97 PCMU/8000/1\r\na=control:trackID=1\r\n"
                    ).replace("RTP/AVP 97", "RTP/AVP 0").replace("a=rtpmap:97 PCMU/8000/1\r\n", ""))
                elif method == "SETUP":
                    reply(cseq, "200 OK", f"Session: 4242;timeout=60\r\nTransport: {headers.get('transport', '')}\r\n")
                elif method == "PLAY":
                    reply(cseq, "200 OK", "Session: 4242\r\n")
                    if not playing.is_set():
                        playing.set()
                        threading.Thread(target=stream, daemon=True).start()
                elif method == "TEARDOWN":
                    reply(cseq, "200 OK")
                    return
                else:
                    reply(cseq, "200 OK", "Public: DESCRIBE, SETUP, PLAY, TEARDOWN, OPTIONS\r\n")
        except OSError:
            pass
        finally:
            closed.set()
            try:
                client.close()
            except OSError:
                pass

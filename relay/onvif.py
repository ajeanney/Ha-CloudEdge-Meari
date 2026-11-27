"""ONVIF client: the camera's local control interface (no vendor cloud).

Covers exactly what the relay needs: identity, video profiles, the RTSP
address, key-frame requests, movement, saved positions, restart and motion
events.

The camera's answers are untrusted input:

* an answer is size-bounded and refused if it carries a DTD (which closes
  entity-expansion attacks on the XML parser);
* any address the camera hands back (stream, event subscription) only lends
  its **path**: the host and port stay the ones the relay was configured
  with, so a compromised camera cannot make the relay call another machine.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import os
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import requests

MAX_ANSWER_BYTES = 1024 * 1024
PATH_RE = re.compile(r"/[A-Za-z0-9_./~%?=&-]{0,255}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
#: Events asked for per request. Field test of 2026-11-27: asking the LC323 for 20
#: makes it restart on the spot; 10 is the value it answers reliably. Do not raise.
PULL_LIMIT = 10
NS_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
NS_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
NS_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
NS_EVENTS = "http://www.onvif.org/ver10/events/wsdl"
NS_SCHEMA = "http://www.onvif.org/ver10/schema"
NS_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
NS_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
B64 = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"
SERVICES = {
    "device": "/onvif/device_service",
    "media": "/onvif/media_service",
    "ptz": "/onvif/ptz_services",
    "events": "/onvif/event_services",
}


class OnvifError(Exception):
    """The camera refused, failed or sent something unusable."""


@dataclass(frozen=True)
class Profile:
    token: str
    width: int
    height: int
    encoding: str


def local(tag: str) -> str:
    """An XML tag without its namespace."""
    return tag.rsplit("}", 1)[-1]


def find_all(root: ET.Element, name: str) -> list[ET.Element]:
    return [el for el in root.iter() if local(el.tag) == name]


def find_text(root: ET.Element, name: str) -> str:
    for el in root.iter():
        if local(el.tag) == name and el.text:
            return el.text.strip()
    return ""


def parse_answer(raw: bytes) -> ET.Element:
    """Parse a SOAP answer defensively."""
    if len(raw) > MAX_ANSWER_BYTES:
        raise OnvifError("answer too large")
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise OnvifError("answer carries a DTD")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise OnvifError("answer is not XML") from exc


def safe_path(address: str) -> str:
    """The path (and query) of an address given by the camera, or raise."""
    try:
        parts = urlsplit(address.replace("&amp;", "&"))
    except ValueError as exc:
        raise OnvifError("bad address") from exc
    path = parts.path + ("?" + parts.query if parts.query else "")
    if not PATH_RE.fullmatch(path) or ".." in path:
        raise OnvifError("bad address")
    return path


def safe_token(token: str) -> str:
    if not TOKEN_RE.fullmatch(token):
        raise OnvifError("bad token")
    return token


class OnvifClient:
    """Talks to one camera at a fixed host and port."""

    def __init__(self, host: str, port: int, user: str, password: str, timeout: float = 8.0) -> None:
        self.host, self.port = host, port
        self._user, self._password = user, password
        self._timeout = timeout
        self._http = requests.Session()
        self._http.trust_env = False  # no proxy picked up from the environment
        # The LC323 serves one ONVIF request at a time (field test of 2026-11-27):
        # requests are sent one after the other, never in parallel.
        self._lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    def _security(self) -> str:
        nonce = os.urandom(16)
        created = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = base64.b64encode(
            hashlib.sha1(nonce + created.encode() + self._password.encode()).digest()  # noqa: S324 - WS-Security
        ).decode()
        return (
            f'<Security xmlns="{NS_WSSE}"><UsernameToken><Username>{escape(self._user)}</Username>'
            f'<Password Type="{DIGEST}">{digest}</Password>'
            f'<Nonce EncodingType="{B64}">{base64.b64encode(nonce).decode()}</Nonce>'
            f'<Created xmlns="{NS_WSU}">{created}</Created></UsernameToken></Security>'
        )

    def call(
        self, path: str, body: str, *, auth: bool = True, timeout: float | None = None, addressed: bool = False
    ) -> ET.Element:
        """Send one request to a path of the camera; return the parsed answer.

        ``addressed`` adds the WS-Addressing header that subscription calls need.
        Plain service calls go without it, exactly as validated on the camera.
        """
        to = (
            f'<a:To xmlns:a="http://www.w3.org/2005/08/addressing">http://{self.host}:{self.port}{escape(path)}</a:To>'
            if addressed else ""
        )
        header = f"<s:Header>{to}{self._security() if auth else ''}</s:Header>"
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:tt="{NS_SCHEMA}">'
            f"{header}<s:Body>{body}</s:Body></s:Envelope>"
        )
        try:
            with self._lock:
                response = self._http.post(
                    f"http://{self.host}:{self.port}{path}",
                    data=envelope.encode(),
                    headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                    timeout=timeout or self._timeout,
                    allow_redirects=False,
                    stream=True,
                )
                raw = response.raw.read(MAX_ANSWER_BYTES + 1, decode_content=True)
                response.close()
        except (requests.RequestException, OSError) as exc:
            raise OnvifError("camera unreachable") from exc
        root = parse_answer(raw)
        if find_all(root, "Fault"):
            reason = find_text(root, "Text") or find_text(root, "Value") or "fault"
            raise OnvifError(reason[:80])
        if response.status_code != 200:
            raise OnvifError(f"HTTP {response.status_code}")
        return root

    # --- identity and video -------------------------------------------------

    def ping(self) -> bool:
        """True when the camera answers on the local network."""
        try:
            self.call(SERVICES["device"], f'<GetSystemDateAndTime xmlns="{NS_DEVICE}"/>', auth=False, timeout=4)
        except OnvifError:
            return False
        return True

    def device_info(self) -> dict[str, str]:
        root = self.call(SERVICES["device"], f'<GetDeviceInformation xmlns="{NS_DEVICE}"/>')
        return {
            "serial": find_text(root, "SerialNumber")[:64],
            "model": find_text(root, "Model")[:64],
            "firmware": find_text(root, "FirmwareVersion")[:64],
            "manufacturer": find_text(root, "Manufacturer")[:64],
        }

    def profiles(self) -> list[Profile]:
        root = self.call(SERVICES["media"], f'<GetProfiles xmlns="{NS_MEDIA}"/>')
        out = []
        for el in find_all(root, "Profiles")[:8]:
            token = el.get("token", "")
            if not TOKEN_RE.fullmatch(token):
                continue
            try:
                width, height = int(find_text(el, "Width") or 0), int(find_text(el, "Height") or 0)
            except ValueError:
                width = height = 0
            out.append(Profile(token, width, height, find_text(el, "Encoding").lower()[:16]))
        return out

    def stream_location(self, profile: str) -> tuple[int, str]:
        """(RTSP port, path) of a profile's stream, on the configured host."""
        root = self.call(
            SERVICES["media"],
            f'<GetStreamUri xmlns="{NS_MEDIA}"><StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>'
            f"<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></StreamSetup>"
            f"<ProfileToken>{safe_token(profile)}</ProfileToken></GetStreamUri>",
        )
        uri = find_text(root, "Uri")
        if not uri.startswith("rtsp://"):
            raise OnvifError("no stream address")
        try:
            port = urlsplit(uri).port or 554
        except ValueError as exc:
            raise OnvifError("bad address") from exc
        return port, safe_path(uri)

    # --- movement and positions ---------------------------------------------

    def move(self, profile: str, pan: float, tilt: float) -> None:
        """Start moving; speeds are between -1 and 1. Call :meth:`stop` to end."""
        pan, tilt = max(-1.0, min(1.0, pan)), max(-1.0, min(1.0, tilt))
        self.call(
            SERVICES["ptz"],
            f'<ContinuousMove xmlns="{NS_PTZ}"><ProfileToken>{safe_token(profile)}</ProfileToken>'
            f'<Velocity><tt:PanTilt x="{pan:.2f}" y="{tilt:.2f}"/></Velocity></ContinuousMove>',
        )

    def stop(self, profile: str) -> None:
        self.call(
            SERVICES["ptz"],
            f'<Stop xmlns="{NS_PTZ}"><ProfileToken>{safe_token(profile)}</ProfileToken>'
            "<PanTilt>true</PanTilt><Zoom>true</Zoom></Stop>",
        )

    def presets(self, profile: str) -> dict[str, str]:
        """Saved positions as {name: token}."""
        root = self.call(
            SERVICES["ptz"],
            f'<GetPresets xmlns="{NS_PTZ}"><ProfileToken>{safe_token(profile)}</ProfileToken></GetPresets>',
        )
        out: dict[str, str] = {}
        for el in find_all(root, "Preset")[:128]:
            token = el.get("token", "")
            if TOKEN_RE.fullmatch(token):
                out[find_text(el, "Name")[:64]] = token
        return out

    def set_preset(self, profile: str, name: str, token: str | None = None) -> str:
        """Save the current orientation under ``name``; returns the position token."""
        existing = f"<PresetToken>{safe_token(token)}</PresetToken>" if token else ""
        root = self.call(
            SERVICES["ptz"],
            f'<SetPreset xmlns="{NS_PTZ}"><ProfileToken>{safe_token(profile)}</ProfileToken>'
            f"<PresetName>{escape(name)}</PresetName>{existing}</SetPreset>",
        )
        return safe_token(find_text(root, "PresetToken") or (token or ""))

    def goto_preset(self, profile: str, token: str) -> None:
        self.call(
            SERVICES["ptz"],
            f'<GotoPreset xmlns="{NS_PTZ}"><ProfileToken>{safe_token(profile)}</ProfileToken>'
            f"<PresetToken>{safe_token(token)}</PresetToken></GotoPreset>",
        )

    def remove_preset(self, profile: str, token: str) -> None:
        self.call(
            SERVICES["ptz"],
            f'<RemovePreset xmlns="{NS_PTZ}"><ProfileToken>{safe_token(profile)}</ProfileToken>'
            f"<PresetToken>{safe_token(token)}</PresetToken></RemovePreset>",
        )

    def reboot(self) -> None:
        self.call(SERVICES["device"], f'<SystemReboot xmlns="{NS_DEVICE}"/>')

    # --- motion events ------------------------------------------------------

    def subscribe(self, seconds: int = 120) -> str:
        """Open an event subscription; returns its path on the camera."""
        root = self.call(
            SERVICES["events"],
            f'<CreatePullPointSubscription xmlns="{NS_EVENTS}">'
            f"<InitialTerminationTime>PT{int(seconds)}S</InitialTerminationTime></CreatePullPointSubscription>",
        )
        return safe_path(find_text(root, "Address"))

    def pull(self, subscription: str, wait_seconds: int = 1) -> list[dict[str, Any]]:
        """Wait for events; each is ``{"topic": str, "data": {name: value}}``."""
        root = self.call(
            subscription,
            f'<PullMessages xmlns="{NS_EVENTS}"><Timeout>PT{int(wait_seconds)}S</Timeout>'
            f"<MessageLimit>{PULL_LIMIT}</MessageLimit></PullMessages>",
            timeout=wait_seconds + 8,
            addressed=True,
        )
        events = []
        for message in find_all(root, "NotificationMessage")[:PULL_LIMIT]:
            data = {
                item.get("Name", "")[:64]: item.get("Value", "")[:64]
                for item in find_all(message, "SimpleItem")[:16]
            }
            events.append({"topic": find_text(message, "Topic")[:128], "data": data})
        return events

    def renew(self, subscription: str, seconds: int = 120) -> None:
        self.call(
            subscription,
            f'<Renew xmlns="http://docs.oasis-open.org/wsn/b-2"><TerminationTime>PT{int(seconds)}S</TerminationTime></Renew>',
            addressed=True,
        )

    def unsubscribe(self, subscription: str) -> None:
        try:
            self.call(
                subscription, '<Unsubscribe xmlns="http://docs.oasis-open.org/wsn/b-2"/>', timeout=4, addressed=True
            )
        except OnvifError:
            pass


def motion_state(event: dict[str, Any]) -> bool | None:
    """True/False when the event is a motion alarm changing state, else None."""
    topic = str(event.get("topic", ""))
    if "Motion" not in topic:
        return None
    for key in ("State", "IsMotion"):
        value = str(event.get("data", {}).get(key, "")).lower()
        if value in {"true", "1"}:
            return True
        if value in {"false", "0"}:
            return False
    return None

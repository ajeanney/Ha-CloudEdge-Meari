"""API schemas. Every request model refuses unknown fields and bounds every string."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

HEX32 = r"^[0-9a-f]{32}$"
Id = Annotated[str, StringConstraints(pattern=HEX32)]
B64Key = Annotated[str, StringConstraints(min_length=80, max_length=96, pattern=r"^[A-Za-z0-9+/=]+$")]
DetectionType = Literal["person", "animal", "any_motion"]
ClipLength = Literal[30, 60, 120]
Quality = Literal["auto", "sd", "hd", "qhd"]
CameraStatus = Literal["connected", "disconnected", "needs_setup", "checking"]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Response(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorOut(Response):
    error: str = Field(description="Stable machine code, e.g. `camera_offline`.")


class HealthOut(Response):
    status: Literal["ok"] = "ok"


# --- pairing and login -------------------------------------------------------


class PairIn(Request):
    pairing_code: Annotated[str, StringConstraints(min_length=20, max_length=40)] = Field(
        description="One-time code shown by `python -m relay pair` (dashes and spaces allowed)."
    )
    device_name: Annotated[
        str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")
    ]
    signing_key: B64Key = Field(
        description="Base64 of the P-256 signing public key, X9.63 uncompressed (65 bytes)."
    )
    encryption_key: B64Key = Field(
        description="Base64 of the P-256 key-agreement public key, X9.63 uncompressed (65 bytes)."
    )


class PairOut(Response):
    device_id: Id
    server_time: int


class ChallengeIn(Request):
    device_id: Id


class ChallengeOut(Response):
    challenge: str
    expires_in: int


class TokenIn(Request):
    device_id: Id
    challenge: Annotated[str, StringConstraints(min_length=20, max_length=128)]
    signature: Annotated[
        str, StringConstraints(min_length=80, max_length=128, pattern=r"^[A-Za-z0-9+/=]+$")
    ] = Field(
        description=(
            "Base64 of the DER ECDSA-SHA256 signature over the UTF-8 bytes "
            "`EyesEdge-auth-v1\\n<device_id>\\n<challenge>`."
        )
    )


class TokenOut(Response):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int


class DeviceOut(Response):
    id: Id
    name: str
    created_at: int
    last_seen: int
    current: bool
    push_enabled: bool
    can_unpair: bool = Field(description="True for this device and for those paired after it.")


class DevicesOut(Response):
    devices: list[DeviceOut]


class PushIn(Request):
    apns_token: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64,200}$")]
    sandbox: bool = True


# --- cameras -----------------------------------------------------------------


class CapabilitiesOut(Response):
    live: bool
    audio: bool
    talk: bool
    ptz: bool
    positions: bool
    siren: bool
    warning: bool
    light: bool
    detection_types: list[DetectionType]
    qualities: list[Quality]
    wifi_setup: bool
    restart: bool
    factory_reset: bool


class CameraStateOut(Response):
    light_on: bool | None
    siren_on: bool | None
    detection_enabled: bool | None
    quality: str
    recording: bool


class CameraOut(Response):
    id: Id
    serial: str = Field(description="Serial to display, e.g. `128565198`.")
    name: str
    model: str
    firmware: str
    status: CameraStatus
    capabilities: CapabilitiesOut | None
    state: CameraStateOut | None


class CamerasOut(Response):
    cameras: list[CameraOut]


class AddCameraIn(Request):
    camera_id: Id


class OnOffIn(Request):
    on: bool


class PtzIn(Request):
    direction: Literal["left", "right", "up", "down"]
    duration_ms: Annotated[int, Field(ge=100, le=3000)] = 500


class PositionIn(Request):
    name: Annotated[str, StringConstraints(min_length=1, max_length=32, pattern=r"^[^\x00-\x1f\x7f]+$")]


class PositionOut(Response):
    slot: int
    name: str


class PositionsOut(Response):
    positions: list[PositionOut]
    max_positions: int


class SettingsOut(Response):
    detection_enabled: bool
    detection_type: DetectionType
    clip_length_seconds: ClipLength
    auto_siren: bool


class SettingsPatch(Request):
    detection_enabled: bool | None = None
    detection_type: DetectionType | None = None
    clip_length_seconds: ClipLength | None = None
    auto_siren: bool | None = None


class FactoryResetIn(Request):
    confirm_serial: Annotated[str, StringConstraints(min_length=1, max_length=64)] = Field(
        description="Must equal the camera's displayed serial."
    )


# --- Wi-Fi -------------------------------------------------------------------


class WifiNetworkOut(Response):
    ssid: str


class WifiScanOut(Response):
    networks: list[WifiNetworkOut] = Field(description="2.4 GHz networks, strongest first.")


class WifiConnectIn(Request):
    ssid: Annotated[str, StringConstraints(min_length=1, max_length=32, pattern=r"^[^\x00-\x1f\x7f]+$")]
    password: Annotated[str, StringConstraints(max_length=63, pattern=r"^[^\x00-\x1f\x7f]*$")]


class WifiStateOut(Response):
    state: Literal["idle", "connecting", "connected", "failed"]


# --- live --------------------------------------------------------------------


class LiveIn(Request):
    quality: Quality | None = None


class LiveOut(Response):
    session_id: str
    expires_in: int = Field(description="Seconds before the session ends unless renewed.")
    renew_every: int = Field(description="Call keepalive at least this often, in seconds.")
    hls_url: str = Field(description="Path of the HLS playlist (fragmented MP4).")
    ts_url: str = Field(description="Path of the low-latency MPEG-TS stream.")
    ready: bool = Field(description="True once the HLS playlist exists.")
    quality: str


class KeepaliveOut(Response):
    expires_in: int
    ready: bool


class QualityIn(Request):
    quality: Quality


# --- clips -------------------------------------------------------------------


class SealedOut(Response):
    algorithm: Literal["ECDH-P256+HKDF-SHA256+AES-256-GCM"] = "ECDH-P256+HKDF-SHA256+AES-256-GCM"
    ephemeral_key: str = Field(description="Base64 X9.63 ephemeral public key.")
    key_nonce: str
    wrapped_key: str = Field(description="Base64 of the wrapped 32-byte content key + 16-byte tag.")
    content_nonce: str
    thumbnail_nonce: str | None


class ClipOut(Response):
    id: Id
    camera_id: Id
    serial: str
    started_at: int = Field(description="Unix seconds.")
    day: str = Field(description="Local day of the relay, `YYYY-MM-DD`.")
    duration: float
    type: DetectionType
    size: int = Field(description="Size of the sealed file in bytes.")
    media_available: bool = Field(description="False once a device acknowledged the clip.")
    has_thumbnail: bool
    sealed: SealedOut | None = Field(
        description="Key material for the calling device; null when the media is gone "
        "or was sealed before this device was paired."
    )


class ClipsOut(Response):
    clips: list[ClipOut]
    next_before: int | None = Field(description="Pass as `before` to get the next page.")


class ClipDayOut(Response):
    day: str
    count: int


class ClipDaysOut(Response):
    days: list[ClipDayOut]


# --- events ------------------------------------------------------------------


class EventOut(Response):
    seq: int
    ts: int
    kind: str
    payload: dict[str, Any]


class EventsOut(Response):
    events: list[EventOut]
    next: int = Field(description="Pass as `after` on the next call.")

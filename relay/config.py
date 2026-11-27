"""Relay settings: read once at start, validated, never logged.

Every setting comes from the process environment or from the ``.env`` file at
the repository root (the environment wins). Secrets are only reachable through
:func:`Settings.secret`, so they never appear in ``repr`` or in a traceback.
"""

from __future__ import annotations

import ipaddress
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOTENV_PATH = REPO_ROOT / ".env"

#: Names whose values are secrets: masked in repr, read through ``secret()``.
SECRET_KEYS = frozenset(
    {
        "CLOUDEDGE_EMAIL",
        "CLOUDEDGE_PASSWORD",
        "CAMERA_PASSWORD",
        "RELAY_APNS_KEY_FILE",
        "RELAY_ONVIF_PASSWORD",
    }
)


class ConfigError(RuntimeError):
    """The relay refuses to start with this configuration."""


def parse_dotenv(path: Path) -> dict[str, str]:
    """Parse ``KEY=value`` lines; quotes are stripped, comments ignored."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def ensure_private(path: Path, what: str) -> None:
    """Refuse a secret file that the group or anyone else can read."""
    if not path.exists():
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise ConfigError(
            f"{what} ({path}) is readable by other users (mode {mode:o}). "
            f"Run: chmod 600 '{path}'"
        )


def make_private_dir(path: Path) -> Path:
    """Create a directory only this user can enter."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Settings:
    """Validated relay configuration."""

    data_dir: Path
    host: str = "127.0.0.1"
    port: int = 8443
    tls: bool = True
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None
    #: Names and addresses the app may use to reach the relay (TLS SAN + Host check).
    public_hosts: tuple[str, ...] = ()
    backend: str = "meari"
    access_token_ttl: int = 900
    challenge_ttl: int = 60
    pairing_ttl: int = 600
    max_devices: int = 5
    clip_retention_days: int = 30
    live_session_ttl: int = 60
    max_live_sessions: int = 3
    max_connections_per_address: int = 16
    clip_quota_mb: int = 2048
    allow_disk_scratch: bool = False
    preroll_seconds: int = 0
    fake_motion_interval: int = 0
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_bundle_id: str = ""
    apns_sandbox: bool = True
    onvif_host: str = ""
    onvif_port: int = 8000
    onvif_user: str = "admin"
    _secrets: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    def secret(self, name: str) -> str:
        """Return one secret by name; empty string when it is not set."""
        return self._secrets.get(name, "")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "relay.sqlite3"

    @property
    def clips_dir(self) -> Path:
        return self.data_dir / "clips"

    @property
    def run_dir(self) -> Path:
        return self.data_dir / "run"

    @property
    def tls_dir(self) -> Path:
        return self.data_dir / "tls"

    @property
    def audit_path(self) -> Path:
        return self.data_dir / "audit.log"

    @property
    def allowed_hosts(self) -> frozenset[str]:
        """Host header values the relay answers to (anti DNS-rebinding)."""
        names = {"127.0.0.1", "localhost", "[::1]", self.host, *self.public_hosts}
        names.discard("0.0.0.0")
        return frozenset(n.lower() for n in names if n)


def _flag(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(raw: str | None, default: int, low: int, high: int, name: str) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def load_settings(
    env: dict[str, str] | None = None, *, dotenv: Path | None = DOTENV_PATH
) -> Settings:
    """Build the settings; raise :class:`ConfigError` on an unsafe setup."""
    file_values: dict[str, str] = {}
    override = (os.environ if env is None else env).get("RELAY_ENV_FILE")
    if override:  # "none" runs without any secrets file (simulated camera)
        dotenv = None if override.lower() == "none" else Path(override).expanduser()
    if dotenv is not None and dotenv.exists():
        ensure_private(dotenv, "The secrets file")
        file_values = parse_dotenv(dotenv)
    merged = {**file_values, **(dict(os.environ) if env is None else env)}

    def get(name: str) -> str | None:
        return merged.get(name)

    host = (get("RELAY_HOST") or "127.0.0.1").strip()
    tls = _flag(get("RELAY_TLS"), True)
    if host in {"0.0.0.0", "::"} and not _flag(get("RELAY_ALLOW_ALL_INTERFACES"), False):
        raise ConfigError(
            "RELAY_HOST must be one precise address (the loopback or the VPN "
            "address), not every interface. Set RELAY_ALLOW_ALL_INTERFACES=1 "
            "to override on a machine whose firewall you control."
        )
    if not tls and not _is_loopback(host):
        raise ConfigError("RELAY_TLS=0 is only accepted on the loopback address")

    backend = (get("RELAY_BACKEND") or "meari").strip().lower()
    if backend not in {"meari", "hybrid", "onvif", "fake"}:
        raise ConfigError("RELAY_BACKEND must be 'meari', 'hybrid', 'onvif' or 'fake'")

    data_dir = Path(get("RELAY_DATA_DIR") or (REPO_ROOT / "relay_data")).expanduser()
    cert = get("RELAY_TLS_CERT_FILE")
    key = get("RELAY_TLS_KEY_FILE")
    if bool(cert) != bool(key):
        raise ConfigError("Set both RELAY_TLS_CERT_FILE and RELAY_TLS_KEY_FILE, or none")
    if key:
        ensure_private(Path(key).expanduser(), "The TLS private key")

    hosts = tuple(
        h.strip().lower() for h in (get("RELAY_PUBLIC_HOSTS") or "").split(",") if h.strip()
    )
    apns_key_file = get("RELAY_APNS_KEY_FILE") or ""
    if apns_key_file:
        ensure_private(Path(apns_key_file).expanduser(), "The APNs key")

    secrets_map = {name: merged.get(name, "") for name in SECRET_KEYS}
    return Settings(
        data_dir=data_dir,
        host=host,
        port=_int(get("RELAY_PORT"), 8443, 1024, 65535, "RELAY_PORT"),
        tls=tls,
        tls_cert_file=Path(cert).expanduser() if cert else None,
        tls_key_file=Path(key).expanduser() if key else None,
        public_hosts=hosts,
        backend=backend,
        access_token_ttl=_int(get("RELAY_TOKEN_TTL"), 900, 60, 3600, "RELAY_TOKEN_TTL"),
        max_devices=_int(get("RELAY_MAX_DEVICES"), 5, 1, 20, "RELAY_MAX_DEVICES"),
        clip_retention_days=_int(
            get("RELAY_CLIP_RETENTION_DAYS"), 30, 1, 365, "RELAY_CLIP_RETENTION_DAYS"
        ),
        max_live_sessions=_int(
            get("RELAY_MAX_LIVE_SESSIONS"), 3, 1, 10, "RELAY_MAX_LIVE_SESSIONS"
        ),
        max_connections_per_address=_int(
            get("RELAY_MAX_CONNECTIONS_PER_ADDRESS"), 16, 4, 256, "RELAY_MAX_CONNECTIONS_PER_ADDRESS"
        ),
        clip_quota_mb=_int(get("RELAY_CLIP_QUOTA_MB"), 2048, 64, 1048576, "RELAY_CLIP_QUOTA_MB"),
        allow_disk_scratch=_flag(get("RELAY_ALLOW_DISK_SCRATCH"), sys.platform == "darwin"),
        preroll_seconds=_int(get("RELAY_PREROLL_SECONDS"), 0, 0, 30, "RELAY_PREROLL_SECONDS"),
        fake_motion_interval=_int(
            get("RELAY_FAKE_MOTION_INTERVAL"), 0, 0, 86400, "RELAY_FAKE_MOTION_INTERVAL"
        ),
        apns_key_id=(get("RELAY_APNS_KEY_ID") or "").strip(),
        apns_team_id=(get("RELAY_APNS_TEAM_ID") or "").strip(),
        apns_bundle_id=(get("RELAY_APNS_BUNDLE_ID") or "").strip(),
        apns_sandbox=_flag(get("RELAY_APNS_SANDBOX"), True),
        onvif_host=(get("RELAY_ONVIF_HOST") or "").strip(),
        onvif_port=_int(get("RELAY_ONVIF_PORT"), 8000, 1, 65535, "RELAY_ONVIF_PORT"),
        onvif_user=(get("RELAY_ONVIF_USER") or "admin").strip()[:32],
        _secrets=secrets_map,
    )

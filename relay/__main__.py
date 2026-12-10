"""Relay command line: ``python -m relay <command>``.

    serve            run the API
    pair             print a one-time pairing code (run it on the relay itself)
    devices          list the paired devices
    revoke <id>      unpair a device
    check            validate the configuration without starting anything
    openapi <file>   write the OpenAPI description (.json or .yaml)
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import logging
import shutil
import sys
from pathlib import Path

import segno

from . import crypto
from .auth import AuditLog, AuthService
from .config import ConfigError, Settings, load_settings, make_private_dir
from .store import Store


def _auth(settings: Settings) -> tuple[Store, AuthService]:
    make_private_dir(settings.data_dir)
    store = Store(settings.db_path)
    return store, AuthService(
        store,
        AuditLog(settings.audit_path),
        token_ttl=settings.access_token_ttl,
        challenge_ttl=settings.challenge_ttl,
        pairing_ttl=settings.pairing_ttl,
        max_devices=settings.max_devices,
    )


def _tls_files(settings: Settings) -> tuple[Path, Path] | None:
    if not settings.tls:
        return None
    if settings.tls_cert_file and settings.tls_key_file:
        return settings.tls_cert_file, settings.tls_key_file
    return crypto.ensure_tls_certificate(settings.tls_dir, settings.public_hosts)


def cmd_serve(settings: Settings) -> int:
    import uvicorn

    from .app import create_app

    make_private_dir(settings.data_dir)
    tls = _tls_files(settings)
    scheme = "https" if tls else "http"
    print(f"EyesEdge relay on {scheme}://{settings.host}:{settings.port} (backend: {settings.backend})")
    if tls:
        print(f"Certificate pin (SPKI SHA-256): {crypto.spki_pin(tls[0].read_bytes())}")
    print("Pair a device with:  python -m relay pair")
    from .server import GuardedProtocol, set_connection_limit, shorten_tls_handshake

    set_connection_limit(settings.max_connections_per_address)
    shorten_tls_handshake()
    try:
        app = create_app(settings)
    except ConfigError as exc:
        print(f"Configuration refused: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        http=GuardedProtocol,  # closes silent connections, caps them per address
        loop="asyncio",
        proxy_headers=False,  # never believe X-Forwarded-For: the address must be the real one
        ssl_certfile=str(tls[0]) if tls else None,
        ssl_keyfile=str(tls[1]) if tls else None,
        access_log=False,  # request lines would carry media tickets
        server_header=False,
        log_level="warning",
        timeout_keep_alive=15,
        limit_concurrency=256,
        h11_max_incomplete_event_size=16 * 1024,
    )
    return 0


def cmd_pair(settings: Settings) -> int:
    store, auth = _auth(settings)
    code, expires_at = auth.new_pairing_code()
    store.close()
    grouped = "-".join(code[i : i + 4] for i in range(0, len(code), 4))
    tls = _tls_files(settings)
    payload = {
        "v": 1,
        "hosts": sorted({settings.host, *settings.public_hosts} - {"0.0.0.0"}),
        "port": settings.port,
        "tls": bool(tls),
        "pin": crypto.spki_pin(tls[0].read_bytes()) if tls else None,
        "code": grouped,
    }
    text = json.dumps(payload, separators=(",", ":"))
    until = dt.datetime.fromtimestamp(expires_at).strftime("%H:%M:%S")
    print(f"Pairing code (single use, valid until {until}):\n\n    {grouped}\n")
    print("QR code for the app (the same content as text, below it):\n")
    print(f"    {text}\n")
    print(qr_for_terminal(text, colour=sys.stdout.isatty()))
    return 0


def qr_for_terminal(text: str, *, colour: bool) -> str:
    """``text`` as a QR code in half blocks.

    Drawn in this process: the pairing code is never handed to another program,
    whose arguments other users of the machine could read.
    """
    plain = io.StringIO()
    segno.make(text, error="m", micro=False).terminal(out=plain, compact=True)
    if not colour:
        return plain.getvalue()
    # White on black whatever the terminal theme: a phone does not read an inverted code.
    return "".join(f"\x1b[97;40m{line}\x1b[0m\n" for line in plain.getvalue().splitlines())


def cmd_devices(settings: Settings) -> int:
    store, _ = _auth(settings)
    rows = store.devices()
    store.close()
    if not rows:
        print("No paired device.")
        return 0
    for row in rows:
        seen = dt.datetime.fromtimestamp(row["last_seen"]).isoformat(" ", "minutes") if row["last_seen"] else "never"
        print(f"{row['id']}  {row['name']!r}  last seen: {seen}")
    return 0


def cmd_revoke(settings: Settings, device_id: str) -> int:
    store, auth = _auth(settings)
    ok = auth.revoke(device_id, by="console")
    store.close()
    print("Device unpaired. Restart the relay to drop its open sessions." if ok else "No such device.")
    return 0 if ok else 1


def cmd_check(settings: Settings) -> int:
    print(f"host={settings.host} port={settings.port} tls={settings.tls} backend={settings.backend}")
    print(f"data_dir={settings.data_dir}")
    print(f"allowed hosts: {', '.join(sorted(settings.allowed_hosts))}")
    for name in ("CLOUDEDGE_EMAIL", "CLOUDEDGE_PASSWORD", "CAMERA_PASSWORD"):
        print(f"{name}: {'set' if settings.secret(name) else 'MISSING'}")
    print(f"ffmpeg: {'found' if shutil.which('ffmpeg') else 'MISSING'}")
    return 0


def cmd_openapi(settings: Settings, target: Path) -> int:
    from .app import create_app
    from .backend import FakeBackend

    schema = create_app(settings, FakeBackend()).openapi()
    if target.suffix in {".yaml", ".yml"}:
        import yaml

        target.write_text(yaml.safe_dump(schema, sort_keys=False, allow_unicode=True), encoding="utf-8")
    else:
        target.write_text(json.dumps(schema, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"OpenAPI written to {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m relay", description="EyesEdge relay")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "pair", "devices", "check"):
        sub.add_parser(name)
    sub.add_parser("revoke").add_argument("device_id")
    sub.add_parser("openapi").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration refused: {exc}", file=sys.stderr)
        return 2
    if args.command == "serve":
        return cmd_serve(settings)
    if args.command == "pair":
        return cmd_pair(settings)
    if args.command == "devices":
        return cmd_devices(settings)
    if args.command == "revoke":
        return cmd_revoke(settings, args.device_id)
    if args.command == "check":
        return cmd_check(settings)
    return cmd_openapi(settings, args.file)


if __name__ == "__main__":
    sys.exit(main())

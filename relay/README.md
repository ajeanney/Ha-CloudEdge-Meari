# EyesEdge relay

The local gateway between the EyesEdge iOS app and the camera. It is the only
component that talks to the camera; the app only talks to the relay.

| Document | For |
|---|---|
| [docs/INTEGRATION-iOS.md](docs/INTEGRATION-iOS.md) | the iOS team: every web service, when and why to call it |
| [docs/openapi.yaml](docs/openapi.yaml) | the exact contract (Swagger / OpenAPI 3.1) |
| [docs/vecteurs-de-test.json](docs/vecteurs-de-test.json) | test vectors for the clip decryption |
| [docs/CAHIER-DE-TESTS.md](docs/CAHIER-DE-TESTS.md) | functional tests to run on the real camera |
| [docs/SECURITE.md](docs/SECURITE.md) | security model, intrusion test results, hardening the Raspberry Pi |

## Install

Python 3.12 and `ffmpeg` are required.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r relay/requirements.txt
```

Copy `relay/env.example` to `.env` at the repository root, fill it, then:

```bash
chmod 600 .env
```

The relay refuses to start if the secrets file is readable by other users.

## Run

```bash
python -m relay check      # validate the configuration, show nothing secret
python -m relay serve      # start the API (HTTPS, port 8443)
python -m relay pair       # print a one-time pairing code and draw its QR code
python -m relay devices    # list paired devices
python -m relay revoke ID  # unpair one
```

The camera can be driven three ways, chosen with `RELAY_BACKEND`:

| Value | Video, movement, positions, motion, restart | Siren, light, Wi-Fi setup | Vendor cloud contacted |
|---|---|---|---|
| `onvif` | local network | not available | never |
| `hybrid` | local network | through the cloud | yes |
| `meari` | through the cloud (no saved positions) | through the cloud | yes |

With `RELAY_PREROLL_SECONDS=6` a local stream is kept open: live view starts
in about a second and clips begin a few seconds before the detection.

Without a camera (simulated cameras, for app development and tests):

```bash
RELAY_BACKEND=fake RELAY_ENV_FILE=none python -m relay serve
```

## Test

```bash
python -m pytest tests_relay            # functional, security and intrusion tests
python -m relay.fieldtest               # the same functions on the real camera
python -m relay openapi relay/docs/openapi.yaml   # regenerate the Swagger file
```

To read the Swagger in a browser (the relay itself serves no documentation):

```bash
python3 -m http.server 8765 --bind 127.0.0.1 --directory relay/docs
```

then open <http://127.0.0.1:8765/swagger.html>. The page is read-only: the
relay refuses browsers, so calls are made from the app.

## Layout

| File | Role |
|---|---|
| `config.py` | settings, refusal of unsafe setups |
| `crypto.py` | device keys, sealed clips, TLS certificate |
| `auth.py` | pairing, signed login, tokens, rate limiting, audit log |
| `store.py` | SQLite index (devices, cameras, clips, events) |
| `backend.py` | the closed list of camera operations + the simulated camera |
| `meari_backend.py` | the real camera, through the vendor cloud (forked library) |
| `local_backend.py`, `onvif.py`, `rtsp.py` | the real camera, over the home network |
| `live.py` | live sessions, HLS and MPEG-TS |
| `recorder.py` | detection clips: record, seal, erase on receipt |
| `events.py` | event log and Apple push notifications |
| `app.py`, `schemas.py` | the HTTP API |
| `server.py` | protection against held-open connections |
| `fieldtest.py` | guided functional test on the real camera |

"""The relay's HTTP API.

Design rules, enforced here rather than left to each route:

* every route except health, pairing, login and ticketed media needs a token;
* a request with an ``Origin`` header is refused (browsers send one, the app
  does not), and so is one whose ``Host`` is not a known name of the relay:
  that shuts out cross-site and DNS-rebinding attacks from a web page;
* bodies are small JSON objects, bounded in size, with unknown fields refused;
* errors are a stable code and nothing else: no stack trace, no echo of input;
* cameras are only reachable through the closed verb list of the backend.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from dataclasses import asdict
from typing import Any, AsyncIterator, Callable, get_args

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import crypto, schemas as s
from .auth import AuditLog, AuthError, AuthService, RateLimiter
from .backend import MAX_POSITIONS, BackendError, CameraBackend, FakeBackend
from .config import Settings, make_private_dir
from .events import EventBus, PushSender
from .live import CameraHubs, LiveError, LiveService
from .recorder import ClipService, Recorder
from .store import Store

_LOGGER = logging.getLogger(__name__)

MAX_BODY_BYTES = 16 * 1024
MAX_HEADER_BYTES = 8 * 1024
MAX_URL_BYTES = 2048
BACKEND_TIMEOUT_S = 25.0
WIFI_SCAN_TIMEOUT_S = 40.0
ID_RE = re.compile(r"[0-9a-f]{32}\Z")
TICKET_RE = re.compile(r"[A-Za-z0-9_-]{20,64}\Z")
DAY_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\Z")
MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])\Z")
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "x-frame-options": "DENY",
}
ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": s.ErrorOut}, 401: {"model": s.ErrorOut}, 404: {"model": s.ErrorOut},
    429: {"model": s.ErrorOut}, 503: {"model": s.ErrorOut},
}


class ApiError(Exception):
    def __init__(self, code: str, status: int, headers: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.headers = headers or {}


def _error(code: str, status: int, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers=headers)


class Relay:
    """Everything the routes share. Built once per application."""

    def __init__(self, settings: Settings, backend: CameraBackend | None) -> None:
        self.settings = settings
        make_private_dir(settings.data_dir)
        make_private_dir(settings.run_dir)
        self.store = Store(settings.db_path)
        self.audit = AuditLog(settings.audit_path)
        self.auth = AuthService(
            self.store,
            self.audit,
            token_ttl=settings.access_token_ttl,
            challenge_ttl=settings.challenge_ttl,
            pairing_ttl=settings.pairing_ttl,
            max_devices=settings.max_devices,
        )
        self.limiter = RateLimiter()
        self.bus = EventBus(self.store)
        self.backend = backend or self._make_backend()
        self.hubs = CameraHubs(self.backend, settings.preroll_seconds)
        self.live = LiveService(
            self.hubs,
            self.backend,
            settings.run_dir,
            session_ttl=settings.live_session_ttl,
            max_sessions=settings.max_live_sessions,
            allow_disk_scratch=settings.allow_disk_scratch,
        )
        self.clips = ClipService(self.store, settings.clips_dir, settings.clip_quota_mb * 1024 * 1024)
        self.recorder = Recorder(
            store=self.store, hubs=self.hubs, clips=self.clips, bus=self.bus, backend=self.backend,
        )
        self.push = PushSender(settings, self.store)
        self.backend_ready = False
        self._tasks: list[asyncio.Task[None]] = []

    def _make_backend(self) -> CameraBackend:
        if self.settings.backend == "fake":
            return FakeBackend(motion_interval=self.settings.fake_motion_interval)
        from .meari_backend import MeariBackend

        if self.settings.backend == "meari":
            return MeariBackend(self.settings)
        from .local_backend import LocalBackend

        cloud = MeariBackend(self.settings) if self.settings.backend == "hybrid" else None
        return LocalBackend(self.settings, cloud)

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.bus.bind(loop)
        self.recorder.bind(loop)
        self.bus.add_listener(self.push.on_event)
        if hasattr(self.backend, "loop"):
            self.backend.loop = loop  # type: ignore[attr-defined]
        self.clips.sweep_orphans()
        self._tasks = [
            asyncio.create_task(self._connect_backend()),
            asyncio.create_task(self._housekeeping()),
        ]

    async def _connect_backend(self) -> None:
        """Reach the cameras; keep trying, the API stays up meanwhile."""
        delay = 5.0
        while True:
            try:
                await asyncio.to_thread(self.backend.start, self.recorder.on_motion, self._on_status)
                for info in await asyncio.to_thread(self.backend.list_cameras):
                    self.store.upsert_camera(info.serial, info.name, info.display_serial or info.serial)
                self.backend_ready = True
                return
            except Exception as exc:  # network down, vendor refusal: retry later
                _LOGGER.warning("Camera backend not ready (%s); retrying", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300.0)

    async def _housekeeping(self) -> None:
        last_purge = 0.0
        while True:
            await asyncio.sleep(5)
            await asyncio.to_thread(self.live.reap)
            await asyncio.to_thread(self._keep_warm)
            if time.monotonic() - last_purge > 3600:
                last_purge = time.monotonic()
                await asyncio.to_thread(self.clips.purge, self.settings.clip_retention_days)

    def _keep_warm(self) -> None:
        """Hold open the streams that stay on the home network (when asked to)."""
        if self.settings.preroll_seconds <= 0 or not self.backend_ready:
            return
        wanted = {
            str(row["serial"]) for row in self.store.cameras(added=True)
            if self.backend.streams_locally(str(row["serial"]))
        }
        for serial in self.hubs.held():
            if serial not in wanted:
                self.hubs.release(serial)
        for serial in wanted:
            try:
                self.hubs.hold(serial)
            except BackendError:
                pass  # camera away: tried again in a few seconds

    def _on_status(self, serial: str, online: bool) -> None:
        camera = self.store.camera_by_serial(serial)
        if camera is None or not camera["added"]:
            return
        self.bus.publish(
            "camera.status",
            {
                "camera_id": camera["id"],
                "serial": camera["display_serial"] or serial,
                "status": "connected" if online else "disconnected",
            },
        )

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        with contextlib.suppress(Exception):
            await asyncio.to_thread(self.live.close)
            await asyncio.to_thread(self.hubs.close)
            await asyncio.to_thread(self.backend.stop)
        await self.push.close()
        self.store.close()

    # --- helpers ------------------------------------------------------------

    async def call(self, func: Callable[..., Any], *args: Any, timeout: float = BACKEND_TIMEOUT_S) -> Any:
        """Run one blocking camera operation with a deadline."""
        if not self.backend_ready:
            raise ApiError("cameras_unavailable", 503, {"retry-after": "10"})
        try:
            return await asyncio.wait_for(asyncio.to_thread(func, *args), timeout)
        except asyncio.TimeoutError as exc:
            raise ApiError("camera_timeout", 504) from exc
        except BackendError as exc:
            raise ApiError(exc.code, exc.status) from exc

    def camera(self, camera_id: str, *, added: bool = True) -> dict[str, Any]:
        row = self.store.camera(camera_id) if ID_RE.fullmatch(camera_id) else None
        if row is None or bool(row["added"]) != added:
            raise ApiError("camera_not_found", 404)
        return row

    def camera_out(self, row: dict[str, Any]) -> s.CameraOut:
        serial = str(row["serial"])
        caps = state = None
        status: s.CameraStatus = "checking"
        model = firmware = ""
        if self.backend_ready:
            try:
                st = self.backend.state(serial)
                cp = self.backend.capabilities(serial)
                for info in self.backend.list_cameras():
                    if info.serial == serial:
                        model, firmware = info.model, info.firmware
                caps = s.CapabilitiesOut(
                    **{**asdict(cp), "detection_types": list(cp.detection_types),
                       "qualities": [q for q in cp.qualities if q in ("auto", "sd", "hd", "qhd")]}
                )
                state = s.CameraStateOut(
                    light_on=st.light_on, siren_on=st.siren_on,
                    detection_enabled=st.detection_enabled, quality=st.quality,
                    recording=self.recorder.recording(serial),
                )
                if st.online is not None:
                    status = "connected" if st.online else "disconnected"
            except BackendError:
                status = "disconnected"
        if row["needs_setup"]:
            status = "needs_setup"
        return s.CameraOut(
            id=row["id"], serial=row["display_serial"] or serial, name=row["name"],
            model=model, firmware=firmware, status=status, capabilities=caps, state=state,
        )

    def clip_out(self, row: dict[str, Any], device_id: str) -> s.ClipOut:
        camera = self.store.camera(str(row["camera_id"])) or {}
        available = row["state"] == "ready"
        key = self.store.clip_key(str(row["id"]), device_id) if available else None
        sealed = None
        if key is not None:
            sealed = s.SealedOut(
                ephemeral_key=crypto.b64e(bytes(key["ephemeral"])),
                key_nonce=crypto.b64e(bytes(key["nonce"])),
                wrapped_key=crypto.b64e(bytes(key["wrapped"])),
                content_nonce=crypto.b64e(bytes(row["content_nonce"])),
                thumbnail_nonce=crypto.b64e(bytes(row["thumb_nonce"])) if row["thumb_nonce"] else None,
            )
        return s.ClipOut(
            id=row["id"], camera_id=row["camera_id"],
            serial=str(camera.get("display_serial") or camera.get("serial") or ""),
            started_at=row["started_at"], day=row["day"], duration=row["duration"],
            type=row["type"], size=row["size"], media_available=available,
            has_thumbnail=bool(available and row["thumb_nonce"]), sealed=sealed,
        )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def create_app(settings: Settings, backend: CameraBackend | None = None) -> FastAPI:
    """Build the application. ``backend`` is injected by the tests."""
    relay = Relay(settings, backend)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await relay.start()
        try:
            yield
        finally:
            await relay.stop()

    app = FastAPI(
        title="EyesEdge Relay API",
        version="1.0.0",
        description=(
            "Local gateway between the EyesEdge iOS app and the camera. "
            "All paths are served over TLS. Unless stated otherwise a route "
            "needs `Authorization: Bearer <access_token>`."
        ),
        lifespan=lifespan,
        docs_url=None, redoc_url=None, openapi_url=None,  # no live documentation endpoint
    )
    app.state.relay = relay
    app.router.redirect_slashes = False  # an unknown path is a 404, never a redirect

    # --- guards -------------------------------------------------------------

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[..., Any]) -> Response:
        ip = _client_ip(request)
        host = request.headers.get("host", "").lower()
        bare = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        if bare not in settings.allowed_hosts and host not in settings.allowed_hosts:
            response: Response = _error("unknown_host", 421)
        elif sum(len(k) + len(v) for k, v in request.scope["headers"]) > MAX_HEADER_BYTES:
            response = _error("headers_too_large", 431)
        elif len(request.scope.get("raw_path") or b"") + len(request.scope["query_string"]) > MAX_URL_BYTES:
            response = _error("url_too_long", 414)
        elif "origin" in request.headers:
            response = _error("browser_requests_refused", 403)
        elif request.method not in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
            response = _error("method_not_allowed", 405)
        elif not relay.limiter.allow("ip:" + ip, 600, 60.0):
            response = _error("too_many_requests", 429, {"retry-after": "30"})
        else:
            length = request.headers.get("content-length")
            if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
                response = _error("request_too_large", 413)
            elif "transfer-encoding" in request.headers:
                response = _error("length_required", 411)  # unbounded bodies are refused
            else:
                response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if settings.tls:
            response.headers.setdefault("strict-transport-security", "max-age=31536000")
        return response

    @app.exception_handler(ApiError)
    async def _api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.code, exc.status, exc.headers)

    @app.exception_handler(AuthError)
    async def _auth_error(_request: Request, exc: AuthError) -> JSONResponse:
        headers = {"www-authenticate": "Bearer"} if exc.status == 401 else None
        return _error(exc.code, exc.status, headers)

    @app.exception_handler(LiveError)
    async def _live_error(_request: Request, exc: LiveError) -> JSONResponse:
        return _error(exc.code, exc.status)

    @app.exception_handler(BackendError)
    async def _backend_error(_request: Request, exc: BackendError) -> JSONResponse:
        return _error(exc.code, exc.status)

    @app.exception_handler(crypto.CryptoError)
    async def _crypto_error(_request: Request, _exc: crypto.CryptoError) -> JSONResponse:
        return _error("invalid_request", 400)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return _error("invalid_request", 400)  # never echo what was sent

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "request_refused")
        return _error(code, exc.status_code)

    @app.exception_handler(Exception)
    async def _crash(_request: Request, exc: Exception) -> JSONResponse:
        _LOGGER.error("Unhandled error: %s", type(exc).__name__)
        return _error("internal_error", 500)

    def limited(scope: str, limit: int, window: float) -> Callable[[Request], None]:
        def check(request: Request) -> None:
            key = f"{scope}:{_client_ip(request)}"
            if not relay.limiter.allow(key, limit, window):
                raise ApiError(
                    "too_many_requests", 429,
                    {"retry-after": str(relay.limiter.retry_after(key, window))},
                )
        return check

    def device(request: Request) -> str:
        """The authenticated device id."""
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            raise AuthError("authentication_required", 401)
        device_id = relay.auth.authenticate(token.strip())
        if not relay.limiter.allow("dev:" + device_id, 300, 60.0):
            raise ApiError("too_many_requests", 429, {"retry-after": "30"})
        return device_id

    def command(device_id: str = Depends(device)) -> str:
        """Authenticated, and throttled as a camera command."""
        if not relay.limiter.allow("cmd:" + device_id, 60, 60.0):
            raise ApiError("too_many_requests", 429, {"retry-after": "30"})
        return device_id

    def audit(action: str, device_id: str, request: Request, **fields: Any) -> None:
        relay.audit.write(action, device=device_id, ip=_client_ip(request), **fields)

    # --- public -------------------------------------------------------------

    @app.get("/v1/health", response_model=s.HealthOut, tags=["Public"],
             summary="Is the relay reachable?")
    async def health() -> s.HealthOut:
        """No authentication. Tells nothing but that the relay answers."""
        return s.HealthOut()

    @app.post("/v1/pair", response_model=s.PairOut, status_code=201, tags=["Public"],
              summary="Pair this device with a one-time code", responses=ERRORS,
              dependencies=[Depends(limited("pair", 5, 60.0))])
    async def pair(body: s.PairIn, request: Request) -> s.PairOut:
        """No authentication, but needs the one-time code printed on the relay.

        The code is single-use and expires after 10 minutes. Five wrong
        guesses cancel every outstanding code. Errors: `invalid_pairing_code`
        (403), `too_many_devices` (409), `device_already_paired` (409).
        """
        device_id = relay.auth.pair(
            body.pairing_code, body.device_name,
            crypto.b64d(body.signing_key), crypto.b64d(body.encryption_key),
            _client_ip(request),
        )
        return s.PairOut(device_id=device_id, server_time=int(time.time()))

    @app.post("/v1/auth/challenge", response_model=s.ChallengeOut, tags=["Public"],
              summary="Ask for a login challenge", responses=ERRORS,
              dependencies=[Depends(limited("auth", 30, 60.0))])
    async def challenge(body: s.ChallengeIn) -> s.ChallengeOut:
        """Returns a random challenge valid 60 seconds, usable once."""
        value, ttl = relay.auth.challenge(body.device_id)
        return s.ChallengeOut(challenge=value, expires_in=ttl)

    @app.post("/v1/auth/token", response_model=s.TokenOut, tags=["Public"],
              summary="Trade a signed challenge for an access token", responses=ERRORS,
              dependencies=[Depends(limited("auth", 30, 60.0))])
    async def token(body: s.TokenIn, request: Request) -> s.TokenOut:
        """The device signs the challenge with its signing key. Error: `authentication_failed` (401)."""
        value, ttl = relay.auth.token(
            body.device_id, body.challenge, crypto.b64d(body.signature), _client_ip(request)
        )
        return s.TokenOut(access_token=value, expires_in=ttl)

    # --- this device --------------------------------------------------------

    @app.get("/v1/devices", response_model=s.DevicesOut, tags=["Devices"],
             summary="List the paired devices", responses=ERRORS)
    async def devices(device_id: str = Depends(device)) -> s.DevicesOut:
        rows = relay.store.devices()
        mine = next((d["seq"] for d in rows if d["id"] == device_id), 0)
        return s.DevicesOut(devices=[
            s.DeviceOut(id=d["id"], name=d["name"], created_at=d["created_at"],
                        last_seen=d["last_seen"], current=d["id"] == device_id,
                        push_enabled=bool(d["apns_token"]), can_unpair=d["seq"] >= mine)
            for d in rows
        ])

    @app.put("/v1/devices/me/push", status_code=204, tags=["Devices"],
             summary="Register this device's push token", responses=ERRORS)
    async def set_push(body: s.PushIn, device_id: str = Depends(device)) -> Response:
        relay.store.set_push_token(device_id, body.apns_token, body.sandbox)
        return Response(status_code=204)

    @app.delete("/v1/devices/me/push", status_code=204, tags=["Devices"],
                summary="Stop push notifications for this device", responses=ERRORS)
    async def clear_push(device_id: str = Depends(device)) -> Response:
        relay.store.set_push_token(device_id, "", True)
        return Response(status_code=204)

    @app.delete("/v1/devices/{target_id}", status_code=204, tags=["Devices"],
                summary="Unpair a device (this one or another)", responses=ERRORS)
    async def revoke(target_id: str, request: Request, device_id: str = Depends(device)) -> Response:
        """Its tokens die at once and its live sessions are closed. Use `me` for this device.

        A device may unpair itself and any device paired **after** it; an older
        device can only be unpaired from the relay's console. A stolen recent
        device therefore cannot lock the owner out. Error: `not_allowed` (403).
        """
        target = device_id if target_id == "me" else target_id
        victim = relay.store.device(target) if ID_RE.fullmatch(target) else None
        if victim is None:
            raise ApiError("device_not_found", 404)
        me = relay.store.device(device_id)
        senior = me is not None and me["seq"] < victim["seq"]  # pairing order, not the clock
        if target != device_id and not senior:
            audit("device.unpair_refused", device_id, request, target=target)
            raise ApiError("not_allowed", 403)
        if not relay.auth.revoke(target, by=device_id):
            raise ApiError("device_not_found", 404)
        await asyncio.to_thread(relay.live.stop_device, target)
        await asyncio.to_thread(relay.clips.sweep_orphans)  # clips only that device could read
        audit("device.unpaired", device_id, request, target=target)
        return Response(status_code=204)

    # --- cameras ------------------------------------------------------------

    @app.get("/v1/cameras", response_model=s.CamerasOut, tags=["Cameras"],
             summary="Cameras shown in the app", responses=ERRORS)
    async def cameras(_d: str = Depends(device)) -> s.CamerasOut:
        rows = relay.store.cameras(added=True)
        return s.CamerasOut(cameras=[await asyncio.to_thread(relay.camera_out, r) for r in rows])

    @app.get("/v1/cameras/available", response_model=s.CamerasOut, tags=["Cameras"],
             summary="Cameras of the account not yet added", responses=ERRORS)
    async def available(_d: str = Depends(device)) -> s.CamerasOut:
        rows = relay.store.cameras(added=False)
        return s.CamerasOut(cameras=[await asyncio.to_thread(relay.camera_out, r) for r in rows])

    @app.post("/v1/cameras", response_model=s.CameraOut, status_code=201, tags=["Cameras"],
              summary="Add a camera to the app", responses=ERRORS)
    async def add_camera(body: s.AddCameraIn, request: Request, device_id: str = Depends(command)) -> s.CameraOut:
        row = relay.camera(body.camera_id, added=False)
        relay.store.set_camera_added(row["id"], True)
        audit("camera.added", device_id, request, camera=row["id"])
        relay.bus.publish("camera.added", {"camera_id": row["id"]})
        return await asyncio.to_thread(relay.camera_out, relay.camera(row["id"]))

    @app.get("/v1/cameras/{camera_id}", response_model=s.CameraOut, tags=["Cameras"],
             summary="One camera with its capabilities and state", responses=ERRORS)
    async def camera(camera_id: str, _d: str = Depends(device)) -> s.CameraOut:
        return await asyncio.to_thread(relay.camera_out, relay.camera(camera_id))

    @app.delete("/v1/cameras/{camera_id}", status_code=204, tags=["Cameras"],
                summary="Remove a camera from the app", responses=ERRORS)
    async def remove_camera(camera_id: str, request: Request, device_id: str = Depends(command)) -> Response:
        """Hides the camera and erases its clips from the relay. It can be added again."""
        row = relay.camera(camera_id)
        relay.store.set_camera_added(row["id"], False)
        await asyncio.to_thread(relay.live.stop_camera, row["id"])
        for clip in relay.store.list_clips(day=None, camera_id=row["id"], clip_type=None, before=None, limit=10000):
            await asyncio.to_thread(relay.clips.delete, clip["id"])
        audit("camera.removed", device_id, request, camera=row["id"])
        relay.bus.publish("camera.removed", {"camera_id": row["id"]})
        return Response(status_code=204)

    @app.get("/v1/cameras/{camera_id}/snapshot", tags=["Cameras"],
             summary="Last still image (JPEG)", responses={**ERRORS, 200: {"content": {"image/jpeg": {}}}})
    async def snapshot(camera_id: str, _d: str = Depends(device)) -> Response:
        row = relay.camera(camera_id)
        image = await relay.call(relay.backend.snapshot, row["serial"])
        if not image:
            raise ApiError("no_snapshot", 404)
        return Response(image, media_type="image/jpeg")

    # --- commands -----------------------------------------------------------

    async def run(action: str, request: Request, device_id: str, camera_id: str,
                  func: Callable[..., Any], *args: Any, **fields: Any) -> dict[str, Any]:
        row = relay.camera(camera_id)
        try:
            await relay.call(func, row["serial"], *args)
        except ApiError as exc:
            audit(action, device_id, request, camera=row["id"], result=exc.code, **fields)
            raise
        audit(action, device_id, request, camera=row["id"], result="ok", **fields)
        return row

    @app.post("/v1/cameras/{camera_id}/siren", status_code=204, tags=["Commands"],
              summary="Sound or stop the siren", responses=ERRORS)
    async def siren(camera_id: str, body: s.OnOffIn, request: Request, device_id: str = Depends(command)) -> Response:
        row = await run("siren", request, device_id, camera_id, relay.backend.set_siren, body.on, on=body.on)
        relay.bus.publish("camera.siren", {"camera_id": row["id"], "on": body.on})
        return Response(status_code=204)

    @app.post("/v1/cameras/{camera_id}/warning", status_code=204, tags=["Commands"],
              summary="Warning and flash: a short deterrent burst", responses=ERRORS)
    async def warning(camera_id: str, request: Request, device_id: str = Depends(command)) -> Response:
        await run("warning", request, device_id, camera_id, relay.backend.warning)
        return Response(status_code=204)

    @app.post("/v1/cameras/{camera_id}/light", status_code=204, tags=["Commands"],
              summary="Turn the light on or off", responses=ERRORS)
    async def light(camera_id: str, body: s.OnOffIn, request: Request, device_id: str = Depends(command)) -> Response:
        row = await run("light", request, device_id, camera_id, relay.backend.set_light, body.on, on=body.on)
        relay.bus.publish("camera.light", {"camera_id": row["id"], "on": body.on})
        return Response(status_code=204)

    @app.post("/v1/cameras/{camera_id}/ptz", status_code=204, tags=["Commands"],
              summary="Turn the camera for a short moment", responses=ERRORS)
    async def ptz(camera_id: str, body: s.PtzIn, request: Request, device_id: str = Depends(command)) -> Response:
        """Moves in one direction for `duration_ms`, then stops by itself."""
        row = await run("ptz", request, device_id, camera_id, relay.backend.ptz, body.direction,
                        direction=body.direction)

        async def stop_later() -> None:
            await asyncio.sleep(body.duration_ms / 1000)
            with contextlib.suppress(ApiError):
                await relay.call(relay.backend.ptz_stop, row["serial"])

        asyncio.create_task(stop_later())
        return Response(status_code=204)

    @app.post("/v1/cameras/{camera_id}/ptz/stop", status_code=204, tags=["Commands"],
              summary="Stop the movement now", responses=ERRORS)
    async def ptz_stop(camera_id: str, request: Request, device_id: str = Depends(command)) -> Response:
        await run("ptz.stop", request, device_id, camera_id, relay.backend.ptz_stop)
        return Response(status_code=204)

    @app.get("/v1/cameras/{camera_id}/positions", response_model=s.PositionsOut, tags=["Commands"],
             summary="Saved positions", responses=ERRORS)
    async def positions(camera_id: str, _d: str = Depends(device)) -> s.PositionsOut:
        row = relay.camera(camera_id)
        return s.PositionsOut(
            positions=[s.PositionOut(**p) for p in relay.store.positions(row["id"])],
            max_positions=MAX_POSITIONS,
        )

    @app.put("/v1/cameras/{camera_id}/positions/{slot}", response_model=s.PositionOut, tags=["Commands"],
             summary="Save the current orientation in a slot", responses=ERRORS)
    async def save_position(camera_id: str, slot: int, body: s.PositionIn, request: Request,
                            device_id: str = Depends(command)) -> s.PositionOut:
        if not 1 <= slot <= MAX_POSITIONS:
            raise ApiError("invalid_position", 400)
        row = await run("position.save", request, device_id, camera_id,
                        relay.backend.save_position, slot, body.name, slot=slot)
        relay.store.save_position(row["id"], slot, body.name)
        return s.PositionOut(slot=slot, name=body.name)

    @app.post("/v1/cameras/{camera_id}/positions/{slot}/goto", status_code=204, tags=["Commands"],
              summary="Turn the camera to a saved position", responses=ERRORS)
    async def goto_position(camera_id: str, slot: int, request: Request, device_id: str = Depends(command)) -> Response:
        row = relay.camera(camera_id)
        if not any(p["slot"] == slot for p in relay.store.positions(row["id"])):
            raise ApiError("position_not_found", 404)
        await run("position.goto", request, device_id, camera_id, relay.backend.goto_position, slot, slot=slot)
        return Response(status_code=204)

    @app.delete("/v1/cameras/{camera_id}/positions/{slot}", status_code=204, tags=["Commands"],
                summary="Forget a saved position", responses=ERRORS)
    async def delete_position(camera_id: str, slot: int, request: Request, device_id: str = Depends(command)) -> Response:
        row = relay.camera(camera_id)
        if not relay.store.delete_position(row["id"], slot):
            raise ApiError("position_not_found", 404)
        with contextlib.suppress(ApiError):
            await relay.call(relay.backend.delete_position, row["serial"], slot)
        audit("position.delete", device_id, request, camera=row["id"], slot=slot)
        return Response(status_code=204)

    @app.post("/v1/cameras/{camera_id}/talk", status_code=501, tags=["Commands"],
              summary="Talk through the camera (not available)", responses={501: {"model": s.ErrorOut}})
    async def talk(camera_id: str, _d: str = Depends(device)) -> JSONResponse:
        """Two-way audio is not implemented by the relay. Always `talk_not_supported`."""
        relay.camera(camera_id)
        return _error("talk_not_supported", 501)

    @app.post("/v1/cameras/{camera_id}/restart", status_code=202, tags=["Commands"],
              summary="Restart the camera", responses=ERRORS)
    async def restart(camera_id: str, request: Request, device_id: str = Depends(command)) -> Response:
        """The camera goes `disconnected` then `connected` again within about 2 minutes."""
        row = await run("restart", request, device_id, camera_id, relay.backend.restart)
        relay.bus.publish("camera.restarting", {"camera_id": row["id"]})
        return Response(status_code=202)

    @app.post("/v1/cameras/{camera_id}/factory-reset", status_code=202, tags=["Commands"],
              summary="Reset the camera to factory settings", responses=ERRORS)
    async def factory_reset(camera_id: str, body: s.FactoryResetIn, request: Request,
                            device_id: str = Depends(command)) -> Response:
        """Needs the displayed serial as confirmation. The camera then shows `needs_setup`."""
        row = relay.camera(camera_id)
        if not crypto.constant_time_equal(body.confirm_serial, str(row["display_serial"] or row["serial"])):
            raise ApiError("confirmation_mismatch", 400)
        await run("factory_reset", request, device_id, camera_id, relay.backend.factory_reset)
        relay.store.set_camera_needs_setup(row["id"], True)
        relay.bus.publish("camera.status", {"camera_id": row["id"], "serial": row["display_serial"],
                                            "status": "needs_setup"})
        return Response(status_code=202)

    # --- settings -----------------------------------------------------------

    def settings_out(row: dict[str, Any]) -> s.SettingsOut:
        length = int(row["clip_length"])
        return s.SettingsOut(
            detection_enabled=bool(row["detection_enabled"]), detection_type=row["detection_type"],
            clip_length_seconds=length if length in get_args(s.ClipLength) else 30,
            auto_siren=bool(row["auto_siren"]),
        )

    @app.get("/v1/cameras/{camera_id}/settings", response_model=s.SettingsOut, tags=["Settings"],
             summary="Detection, clip length and automatic siren", responses=ERRORS)
    async def get_settings(camera_id: str, _d: str = Depends(device)) -> s.SettingsOut:
        """Refreshed from the camera when it answers; otherwise the last known values."""
        row = relay.camera(camera_id)
        if relay.backend_ready:
            with contextlib.suppress(BackendError):
                st = await asyncio.to_thread(relay.backend.state, row["serial"])
                fresh: dict[str, Any] = {}
                if st.detection_enabled is not None:
                    fresh["detection_enabled"] = int(st.detection_enabled)
                if st.detection_type in ("person", "animal", "any_motion"):
                    fresh["detection_type"] = st.detection_type
                if st.auto_siren is not None:
                    fresh["auto_siren"] = int(st.auto_siren)
                if fresh:
                    relay.store.update_camera_settings(row["id"], fresh)
                    row = relay.camera(camera_id)
        return settings_out(row)

    @app.patch("/v1/cameras/{camera_id}/settings", response_model=s.SettingsOut, tags=["Settings"],
               summary="Change one or several settings", responses=ERRORS)
    async def patch_settings(camera_id: str, body: s.SettingsPatch, request: Request,
                             device_id: str = Depends(command)) -> s.SettingsOut:
        """Each field sent is applied on the camera, in order; the first failure stops the rest."""
        row = relay.camera(camera_id)
        serial = row["serial"]
        steps: list[tuple[str, Any, Callable[..., Any] | None]] = []
        if body.detection_enabled is not None:
            steps.append(("detection_enabled", int(body.detection_enabled), relay.backend.set_detection))
        if body.detection_type is not None:
            steps.append(("detection_type", body.detection_type, relay.backend.set_detection_type))
        if body.auto_siren is not None:
            steps.append(("auto_siren", int(body.auto_siren), relay.backend.set_auto_siren))
        if body.clip_length_seconds is not None:
            steps.append(("clip_length", body.clip_length_seconds, None))
        if not steps:
            raise ApiError("invalid_request", 400)
        for column, value, func in steps:
            if func is not None:
                arg = bool(value) if column != "detection_type" else value
                try:
                    await relay.call(func, serial, arg)
                except ApiError as exc:
                    audit("settings", device_id, request, camera=row["id"], field=column, result=exc.code)
                    raise
            relay.store.update_camera_settings(row["id"], {column: value})
            audit("settings", device_id, request, camera=row["id"], field=column, result="ok")
        relay.bus.publish("camera.settings", {"camera_id": row["id"]})
        return settings_out(relay.camera(camera_id))

    # --- Wi-Fi --------------------------------------------------------------

    @app.post("/v1/cameras/{camera_id}/wifi/scan", response_model=s.WifiScanOut, tags=["Wi-Fi"],
              summary="Ask the camera which Wi-Fi networks it sees", responses=ERRORS)
    async def wifi_scan(camera_id: str, request: Request, device_id: str = Depends(command)) -> s.WifiScanOut:
        """Can take up to 15 seconds. An empty list means the camera found no 2.4 GHz network."""
        row = relay.store.camera(camera_id) if ID_RE.fullmatch(camera_id) else None
        if row is None:
            raise ApiError("camera_not_found", 404)
        names = await relay.call(relay.backend.wifi_scan, row["serial"], timeout=WIFI_SCAN_TIMEOUT_S)
        audit("wifi.scan", device_id, request, camera=row["id"], found=len(names))
        return s.WifiScanOut(networks=[s.WifiNetworkOut(ssid=n) for n in names])

    @app.post("/v1/cameras/{camera_id}/wifi", response_model=s.WifiStateOut, status_code=202, tags=["Wi-Fi"],
              summary="Send the chosen network and its password to the camera", responses=ERRORS)
    async def wifi_connect(camera_id: str, body: s.WifiConnectIn, request: Request,
                           device_id: str = Depends(command)) -> s.WifiStateOut:
        """The password goes to the camera and is neither stored nor logged by the relay."""
        row = relay.store.camera(camera_id) if ID_RE.fullmatch(camera_id) else None
        if row is None:
            raise ApiError("camera_not_found", 404)
        try:
            await relay.call(relay.backend.wifi_connect, row["serial"], body.ssid, body.password)
        except ApiError as exc:
            audit("wifi.connect", device_id, request, camera=row["id"], result=exc.code)
            raise
        audit("wifi.connect", device_id, request, camera=row["id"], result="sent")
        return s.WifiStateOut(state=await relay.call(relay.backend.wifi_state, row["serial"]))

    @app.get("/v1/cameras/{camera_id}/wifi", response_model=s.WifiStateOut, tags=["Wi-Fi"],
             summary="Did the camera join the network?", responses=ERRORS)
    async def wifi_state(camera_id: str, _d: str = Depends(device)) -> s.WifiStateOut:
        """Poll every 2 seconds after `POST .../wifi` until `connected` or `failed`."""
        row = relay.store.camera(camera_id) if ID_RE.fullmatch(camera_id) else None
        if row is None:
            raise ApiError("camera_not_found", 404)
        state = await relay.call(relay.backend.wifi_state, row["serial"])
        if state == "connected" and row["needs_setup"]:
            relay.store.set_camera_needs_setup(row["id"], False)
        return s.WifiStateOut(state=state)

    # --- live ---------------------------------------------------------------

    def live_out(session: Any, ticket: str, quality: str) -> s.LiveOut:
        return s.LiveOut(
            session_id=session.id, expires_in=settings.live_session_ttl,
            renew_every=max(5, settings.live_session_ttl // 3),
            hls_url=f"/v1/media/{ticket}/index.m3u8", ts_url=f"/v1/media/{ticket}/stream.ts",
            ready=relay.live.ready(session), quality=quality,
        )

    @app.post("/v1/cameras/{camera_id}/live", response_model=s.LiveOut, status_code=201, tags=["Live"],
              summary="Start watching a camera", responses=ERRORS)
    async def live_start(camera_id: str, request: Request, body: s.LiveIn | None = None,
                         device_id: str = Depends(command)) -> s.LiveOut:
        """Returns two media paths carrying a one-session ticket. Renew with keepalive."""
        row = relay.camera(camera_id)
        if body is not None and body.quality is not None:
            await relay.call(relay.backend.set_quality, row["serial"], body.quality)
        if not relay.backend_ready:
            raise ApiError("cameras_unavailable", 503, {"retry-after": "10"})
        try:
            session, ticket = await asyncio.to_thread(relay.live.start, device_id, row["id"], row["serial"])
        except BackendError as exc:
            audit("live.start", device_id, request, camera=row["id"], result=exc.code)
            raise
        audit("live.start", device_id, request, camera=row["id"], result="ok")
        state = await asyncio.to_thread(relay.backend.state, row["serial"])
        return live_out(session, ticket, state.quality)

    @app.post("/v1/cameras/{camera_id}/live/{session_id}/keepalive", response_model=s.KeepaliveOut,
              tags=["Live"], summary="Keep a live session open", responses=ERRORS)
    async def live_keepalive(camera_id: str, session_id: str, device_id: str = Depends(device)) -> s.KeepaliveOut:
        relay.camera(camera_id)
        ttl = relay.live.keepalive(session_id, device_id)
        return s.KeepaliveOut(expires_in=ttl, ready=relay.live.ready(relay.live.get(session_id, device_id)))

    @app.put("/v1/cameras/{camera_id}/live/quality", status_code=204, tags=["Live"],
             summary="Change the live quality", responses=ERRORS)
    async def live_quality(camera_id: str, body: s.QualityIn, request: Request,
                           device_id: str = Depends(command)) -> Response:
        """The stream restarts on the camera; the picture freezes for a few seconds."""
        await run("live.quality", request, device_id, camera_id, relay.backend.set_quality,
                  body.quality, quality=body.quality)
        return Response(status_code=204)

    @app.delete("/v1/cameras/{camera_id}/live/{session_id}", status_code=204, tags=["Live"],
                summary="Stop watching", responses=ERRORS)
    async def live_stop(camera_id: str, session_id: str, request: Request,
                        device_id: str = Depends(device)) -> Response:
        relay.camera(camera_id)
        await asyncio.to_thread(relay.live.stop, session_id, device_id)
        audit("live.stop", device_id, request, camera=camera_id)
        return Response(status_code=204)

    media_limit = Depends(limited("media", 1200, 60.0))

    @app.get("/v1/media/{ticket}/stream.ts", tags=["Media"], dependencies=[media_limit],
             summary="Low-latency MPEG-TS stream (ticket in the path, no token)",
             responses={200: {"content": {"video/mp2t": {}}}, 404: {"model": s.ErrorOut}})
    async def media_ts(ticket: str) -> StreamingResponse:
        if not TICKET_RE.fullmatch(ticket):
            raise LiveError("not_found", 404)
        session = relay.live.by_ticket(ticket)
        relay.live.claim_ts_slot(session)
        return StreamingResponse(relay.live.ts_stream(session), media_type="video/mp2t")

    @app.get("/v1/media/{ticket}/{name}", tags=["Media"], dependencies=[media_limit],
             summary="HLS playlist and segments (ticket in the path, no token)",
             responses={200: {"content": {"application/vnd.apple.mpegurl": {}}}, 404: {"model": s.ErrorOut}})
    async def media_hls(ticket: str, name: str) -> Response:
        """`name` is `index.m3u8`, `init.mp4` or `segN.m4s`; anything else is a 404."""
        if not TICKET_RE.fullmatch(ticket):
            raise LiveError("not_found", 404)
        data, content_type = await relay.live.hls_file(relay.live.by_ticket(ticket), name)
        return Response(data, media_type=content_type)

    # --- clips --------------------------------------------------------------

    def clip_row(clip_id: str) -> dict[str, Any]:
        row = relay.store.clip(clip_id) if ID_RE.fullmatch(clip_id) else None
        if row is None:
            raise ApiError("clip_not_found", 404)
        return row

    @app.get("/v1/clips", response_model=s.ClipsOut, tags=["Clips"],
             summary="Detection clips, newest first", responses=ERRORS)
    async def clips(
        device_id: str = Depends(device),
        day: str | None = Query(None, description="`YYYY-MM-DD`"),
        camera_id: str | None = Query(None),
        type: s.DetectionType | None = Query(None),  # noqa: A002 - public parameter name
        before: int | None = Query(None, ge=0, le=4102444800),
        limit: int = Query(50, ge=1, le=100),
    ) -> s.ClipsOut:
        if day is not None and not DAY_RE.fullmatch(day):
            raise ApiError("invalid_request", 400)
        if camera_id is not None and not ID_RE.fullmatch(camera_id):
            raise ApiError("invalid_request", 400)
        rows = relay.store.list_clips(day=day, camera_id=camera_id, clip_type=type, before=before, limit=limit)
        return s.ClipsOut(
            clips=[relay.clip_out(r, device_id) for r in rows],
            next_before=rows[-1]["started_at"] if len(rows) == limit else None,
        )

    @app.get("/v1/clips/days", response_model=s.ClipDaysOut, tags=["Clips"],
             summary="Days of a month that have clips (for the calendar)", responses=ERRORS)
    async def clip_days(
        _d: str = Depends(device),
        month: str = Query(..., description="`YYYY-MM`"),
        camera_id: str | None = Query(None),
    ) -> s.ClipDaysOut:
        if not MONTH_RE.fullmatch(month) or (camera_id is not None and not ID_RE.fullmatch(camera_id)):
            raise ApiError("invalid_request", 400)
        return s.ClipDaysOut(days=[s.ClipDayOut(**d) for d in relay.store.clip_days(month, camera_id)])

    @app.get("/v1/clips/{clip_id}", response_model=s.ClipOut, tags=["Clips"],
             summary="One clip, with the key material for this device", responses=ERRORS)
    async def clip(clip_id: str, device_id: str = Depends(device)) -> s.ClipOut:
        return relay.clip_out(clip_row(clip_id), device_id)

    async def sealed_file(clip_id: str, device_id: str, thumbnail: bool) -> Response:
        row = clip_row(clip_id)
        if row["state"] != "ready":
            raise ApiError("clip_media_gone", 410)
        if relay.store.clip_key(clip_id, device_id) is None:
            raise ApiError("clip_not_sealed_for_device", 403)
        path = relay.clips.thumbnail_path(clip_id) if thumbnail else relay.clips.content_path(clip_id)
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise ApiError("clip_media_gone", 410) from exc
        return Response(data, media_type="application/octet-stream")

    @app.get("/v1/clips/{clip_id}/content", tags=["Clips"],
             summary="The sealed video (AES-256-GCM ciphertext + tag)",
             responses={**ERRORS, 200: {"content": {"application/octet-stream": {}}}})
    async def clip_content(clip_id: str, request: Request, device_id: str = Depends(device)) -> Response:
        """Decrypt with the content key unwrapped from `sealed`. AAD: `<clip_id>|content`."""
        response = await sealed_file(clip_id, device_id, thumbnail=False)
        audit("clip.download", device_id, request, clip=clip_id)
        return response

    @app.get("/v1/clips/{clip_id}/thumbnail", tags=["Clips"],
             summary="The sealed preview image (JPEG once decrypted)",
             responses={**ERRORS, 200: {"content": {"application/octet-stream": {}}}})
    async def clip_thumbnail(clip_id: str, device_id: str = Depends(device)) -> Response:
        """Same content key as the video, nonce `thumbnail_nonce`. AAD: `<clip_id>|thumbnail`."""
        if not clip_row(clip_id)["thumb_nonce"]:
            raise ApiError("no_thumbnail", 404)
        return await sealed_file(clip_id, device_id, thumbnail=True)

    @app.post("/v1/clips/{clip_id}/ack", status_code=204, tags=["Clips"],
              summary="Confirm the clip is saved: the relay erases its copy", responses=ERRORS)
    async def clip_ack(clip_id: str, request: Request, device_id: str = Depends(device)) -> Response:
        """Call only after the video is safely written to iCloud. It cannot be undone.

        Only a device able to decrypt the clip may acknowledge it
        (`clip_not_sealed_for_device`, 403, otherwise).
        """
        row = clip_row(clip_id)
        if row["state"] == "ready" and relay.store.clip_key(clip_id, device_id) is None:
            raise ApiError("clip_not_sealed_for_device", 403)
        if row["state"] == "ready":
            await asyncio.to_thread(relay.clips.acknowledge, clip_id)
            relay.bus.publish("clip.delivered", {"clip_id": clip_id, "camera_id": row["camera_id"]})
        audit("clip.ack", device_id, request, clip=clip_id)
        return Response(status_code=204)

    @app.delete("/v1/clips/{clip_id}", status_code=204, tags=["Clips"],
                summary="Delete a clip from the relay", responses=ERRORS)
    async def clip_delete(clip_id: str, request: Request, device_id: str = Depends(device)) -> Response:
        """While the video is still on the relay, only a device able to decrypt it may delete it."""
        row = clip_row(clip_id)
        if row["state"] == "ready" and relay.store.clip_key(clip_id, device_id) is None:
            raise ApiError("clip_not_sealed_for_device", 403)
        await asyncio.to_thread(relay.clips.delete, clip_id)
        relay.bus.publish("clip.deleted", {"clip_id": clip_id, "camera_id": row["camera_id"]})
        audit("clip.delete", device_id, request, clip=clip_id)
        return Response(status_code=204)

    # --- events -------------------------------------------------------------

    @app.get("/v1/events", response_model=s.EventsOut, tags=["Events"],
             summary="What happened since the last call (long-poll)", responses=ERRORS)
    async def events(
        _d: str = Depends(device),
        after: int | None = Query(None, ge=0, description="Omit on the first call."),
        wait: int = Query(0, ge=0, le=25, description="Seconds to wait when nothing is new."),
    ) -> s.EventsOut:
        """Kinds: `camera.detection`, `clip.created`, `clip.delivered`, `clip.deleted`,
        `camera.status`, `camera.settings`, `camera.siren`, `camera.light`, `camera.restarting`,
        `camera.added`, `camera.removed`."""
        if after is None:
            return s.EventsOut(events=[], next=relay.store.last_event_seq())
        found = await relay.bus.wait(after, float(wait))
        return s.EventsOut(
            events=[s.EventOut(**e) for e in found],
            next=found[-1]["seq"] if found else after,
        )

    app.openapi_schema = None
    original_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = original_openapi()
        schema.setdefault("components", {})["securitySchemes"] = {
            "bearer": {"type": "http", "scheme": "bearer"}
        }
        for path, item in schema.get("paths", {}).items():
            for operation in item.values():
                if "Public" not in operation.get("tags", []) and "Media" not in operation.get("tags", []):
                    operation["security"] = [{"bearer": []}]
                operation.pop("x-path", None)
            _ = path
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
    return app

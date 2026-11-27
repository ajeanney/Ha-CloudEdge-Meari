"""Functional test run against the real camera: ``python -m relay.fieldtest``.

Run it on the relay machine while ``python -m relay serve`` is running and
the camera is powered. It pairs a temporary test device, walks through every
function of the API in order, asks you to confirm what only a person can see
or hear (light, siren, movement), then unpairs itself and prints a report.

    python -m relay.fieldtest                 everything except the noisy and risky steps
    python -m relay.fieldtest --siren         also sound the siren (loud)
    python -m relay.fieldtest --restart       also restart the camera (2 minutes offline)
    python -m relay.fieldtest --only T05,T06  run selected steps

Never run by this tool: Wi-Fi change and factory reset (see the test booklet).
"""

from __future__ import annotations

import argparse
import base64
import json
import ssl
import subprocess
import sys
import time
from typing import Any, Callable

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from . import crypto
from .__main__ import _auth, _tls_files
from .config import ConfigError, load_settings

OK, FAIL, SKIP = "OK", "ÉCHEC", "SAUTÉ"


class Tester:
    def __init__(self, base_url: str, verify: Any, interactive: bool) -> None:
        self.http = httpx.Client(base_url=base_url, verify=verify, timeout=60)
        self.signing = ec.generate_private_key(ec.SECP256R1())
        self.encryption = ec.generate_private_key(ec.SECP256R1())
        self.device_id = ""
        self.token = ""
        self.camera: dict[str, Any] = {}
        self.interactive = interactive
        self.results: list[dict[str, str]] = []

    # --- plumbing -----------------------------------------------------------

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def call(self, method: str, path: str, body: Any = None) -> httpx.Response:
        return self.http.request(method, path, json=body, headers=self.headers)

    def expect(self, response: httpx.Response, *statuses: int) -> Any:
        if response.status_code not in statuses:
            raise AssertionError(f"HTTP {response.status_code} {response.text[:120]}")
        return response.json() if response.content and "json" in response.headers.get("content-type", "") else None

    def ask(self, question: str) -> bool:
        if not self.interactive:
            return True
        return input(f"    → {question} [o/n] ").strip().lower().startswith("o")

    def pair_and_login(self, code: str) -> None:
        def pub(key: ec.EllipticCurvePrivateKey) -> str:
            return base64.b64encode(crypto.public_key_x963(key.public_key())).decode()

        paired = self.http.post("/v1/pair", json={
            "pairing_code": code, "device_name": "Test de terrain",
            "signing_key": pub(self.signing), "encryption_key": pub(self.encryption)})
        self.device_id = self.expect(paired, 201)["device_id"]
        self.login()

    def login(self) -> None:
        challenge = self.expect(
            self.http.post("/v1/auth/challenge", json={"device_id": self.device_id}), 200)["challenge"]
        signature = self.signing.sign(crypto.auth_message(self.device_id, challenge), ec.ECDSA(hashes.SHA256()))
        self.token = self.expect(self.http.post("/v1/auth/token", json={
            "device_id": self.device_id, "challenge": challenge,
            "signature": base64.b64encode(signature).decode()}), 200)["access_token"]

    def decrypt(self, clip: dict[str, Any], sealed_bytes: bytes) -> bytes:
        sealed = clip["sealed"]
        wrapped = crypto.WrappedKey(*(base64.b64decode(sealed[k]) for k in ("ephemeral_key", "key_nonce", "wrapped_key")))
        key = crypto.unwrap_key(wrapped, self.encryption, f"{clip['id']}|key|{self.device_id}".encode())
        return crypto.open_blob(key, base64.b64decode(sealed["content_nonce"]), sealed_bytes, f"{clip['id']}|content".encode())

    def step(self, code: str, title: str, func: Callable[[], str | None], *, enabled: bool = True) -> None:
        print(f"\n[{code}] {title}")
        if not enabled:
            self.results.append({"test": code, "titre": title, "résultat": SKIP, "détail": "non demandé"})
            print(f"    {SKIP}")
            return
        try:
            detail = func() or ""
            verdict = OK
        except AssertionError as exc:
            detail, verdict = str(exc), FAIL
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            detail, verdict = f"{type(exc).__name__}: {exc}"[:160], FAIL
        self.results.append({"test": code, "titre": title, "résultat": verdict, "détail": detail})
        print(f"    {verdict}  {detail}")

    @property
    def base(self) -> str:
        return f"/v1/cameras/{self.camera['id']}"

    # --- steps --------------------------------------------------------------

    def t01(self) -> str:
        cameras = self.expect(self.call("GET", "/v1/cameras"), 200)["cameras"]
        if not cameras:
            available = self.expect(self.call("GET", "/v1/cameras/available"), 200)["cameras"]
            assert available, "aucune caméra sur le compte"
            self.expect(self.call("POST", "/v1/cameras", {"camera_id": available[0]["id"]}), 201)
            cameras = self.expect(self.call("GET", "/v1/cameras"), 200)["cameras"]
        self.camera = cameras[0]
        deadline = time.monotonic() + 90  # just after start the relay is still reaching the camera
        while self.camera["status"] == "checking" and time.monotonic() < deadline:
            time.sleep(3)
            self.camera = self.expect(self.call("GET", f"/v1/cameras/{self.camera['id']}"), 200)
        assert self.camera["status"] == "connected", f"état = {self.camera['status']}"
        return f"série {self.camera['serial']}, micrologiciel {self.camera['firmware']}"

    def t02(self) -> str:
        caps = self.camera["capabilities"]
        return ", ".join(f"{k}={v}" for k, v in caps.items())

    def t03(self) -> str:
        live = self.expect(self.call("POST", f"{self.base}/live"), 201)
        try:
            playlist = self.http.get(live["hls_url"])
            assert playlist.status_code == 200 and "#EXTM3U" in playlist.text, "playlist HLS absente"
            root = live["hls_url"].rsplit("/", 1)[0]
            assert self.http.get(f"{root}/init.mp4").status_code == 200, "init.mp4 absent"
            with self.http.stream("GET", live["ts_url"]) as stream:
                first = next(stream.iter_bytes())
            assert first[:1] == b"\x47", "flux MPEG-TS invalide"
            seen = self.ask("Ouvrez l'adresse HLS dans un lecteur si vous voulez vérifier. L'image est-elle correcte ?")
            assert seen, "image jugée incorrecte"
            codec = self.expect(self.call("GET", self.base), 200)["state"]["quality"]
            return f"HLS et MPEG-TS servis, qualité {codec}"
        finally:
            self.call("DELETE", f"{self.base}/live/{live['session_id']}")

    def t04(self) -> str:
        done = []
        for quality in self.camera["capabilities"]["qualities"]:
            self.expect(self.call("PUT", f"{self.base}/live/quality", {"quality": quality}), 204)
            done.append(quality)
        return "qualités acceptées : " + ", ".join(done)

    def t05(self) -> str:
        self.expect(self.call("POST", f"{self.base}/light", {"on": True}), 204)
        lit = self.ask("La lumière est-elle allumée ?")
        self.expect(self.call("POST", f"{self.base}/light", {"on": False}), 204)
        off = self.ask("La lumière est-elle éteinte ?")
        assert lit and off, f"allumée={lit} éteinte={off}"
        return "allumage et extinction confirmés"

    def t06(self) -> str:
        self.expect(self.call("POST", f"{self.base}/siren", {"on": True}), 204)
        time.sleep(2)
        heard = self.ask("La sirène sonne-t-elle ?")
        self.expect(self.call("POST", f"{self.base}/siren", {"on": False}), 204)
        quiet = self.ask("La sirène s'est-elle arrêtée ?")
        assert heard and quiet, f"sonne={heard} arrêtée={quiet}"
        return "sirène confirmée"

    def t07(self) -> str:
        self.expect(self.call("POST", f"{self.base}/warning"), 204)
        time.sleep(4)
        assert self.ask("Un bref signal sonore avec la lumière a-t-il eu lieu, puis cessé ?"), "non constaté"
        return "avertissement confirmé"

    def t08(self) -> str:
        for direction in ("left", "right", "up", "down"):
            self.expect(self.call("POST", f"{self.base}/ptz", {"direction": direction, "duration_ms": 700}), 204)
            time.sleep(1.5)
        assert self.ask("La caméra a-t-elle tourné à gauche, à droite, en haut puis en bas ?"), "non constaté"
        return "quatre directions confirmées"

    def t09(self) -> str:
        self.expect(self.call("PUT", f"{self.base}/positions/1", {"name": "Test"}), 200)
        self.expect(self.call("POST", f"{self.base}/ptz", {"direction": "left", "duration_ms": 1500}), 204)
        time.sleep(3)
        self.expect(self.call("POST", f"{self.base}/positions/1/goto"), 204)
        time.sleep(4)
        back = self.ask("La caméra est-elle revenue à sa position de départ ?")
        self.expect(self.call("DELETE", f"{self.base}/positions/1"), 204)
        assert back, "retour non constaté"
        return "position mémorisée et retrouvée"

    def t10(self) -> str:
        url = f"{self.base}/settings"
        self.expect(self.call("PATCH", url, {"detection_enabled": False}), 200)
        time.sleep(3)
        off = self.expect(self.call("GET", url), 200)["detection_enabled"]
        self.expect(self.call("PATCH", url, {"detection_enabled": True}), 200)
        time.sleep(3)
        on = self.expect(self.call("GET", url), 200)["detection_enabled"]
        assert off is False and on is True, f"relu: coupé={off} remis={on}"
        return "réglage relu sur la caméra dans les deux sens"

    def t11(self) -> str:
        url = f"{self.base}/settings"
        seen = []
        for kind in self.camera["capabilities"]["detection_types"]:
            self.expect(self.call("PATCH", url, {"detection_type": kind}), 200)
            time.sleep(3)
            read = self.expect(self.call("GET", url), 200)["detection_type"]
            assert read == kind, f"demandé {kind}, relu {read}"
            seen.append(kind)
        self.call("PATCH", url, {"detection_type": "any_motion"})
        return "types relus : " + ", ".join(seen)

    def t12(self) -> str:
        url = f"{self.base}/settings"
        self.expect(self.call("PATCH", url, {"auto_siren": True}), 200)
        time.sleep(3)
        on = self.expect(self.call("GET", url), 200)["auto_siren"]
        self.expect(self.call("PATCH", url, {"auto_siren": False}), 200)
        assert on is True, "la caméra n'a pas gardé le réglage"
        return "sirène automatique activée puis coupée"

    def t13(self) -> str:
        cursor = self.expect(self.call("GET", "/v1/events"), 200)["next"]
        print("    Passez devant la caméra maintenant (attente : 3 minutes au plus).")
        deadline = time.monotonic() + 180
        clip_id = ""
        while time.monotonic() < deadline and not clip_id:
            self.login()  # long wait: keep the token fresh
            body = self.expect(self.call("GET", f"/v1/events?after={cursor}&wait=25"), 200)
            cursor = body["next"]
            clip_id = next((e["payload"]["clip_id"] for e in body["events"] if e["kind"] == "clip.created"), "")
        assert clip_id, "aucune séquence créée : la détection n'est pas remontée"
        clip = self.expect(self.call("GET", f"/v1/clips/{clip_id}"), 200)
        sealed = self.call("GET", f"/v1/clips/{clip_id}/content")
        assert sealed.status_code == 200, f"téléchargement HTTP {sealed.status_code}"
        video = self.decrypt(clip, sealed.content)
        assert video[4:8] == b"ftyp", "le fichier déchiffré n'est pas un MP4"
        self.expect(self.call("POST", f"/v1/clips/{clip_id}/ack"), 204)
        gone = self.call("GET", f"/v1/clips/{clip_id}/content").status_code
        assert gone == 410, f"après accusé, le relais répond {gone} au lieu de 410"
        return f"type {clip['type']}, {clip['duration']} s, {len(video) // 1024} Ko, effacée après accusé"

    def t14(self) -> str:
        networks = self.expect(self.call("POST", f"{self.base}/wifi/scan"), 200)["networks"]
        assert networks, "la caméra n'a renvoyé aucun réseau"
        return f"{len(networks)} réseaux, le plus fort : {networks[0]['ssid']}"

    def t15(self) -> str:
        self.expect(self.call("POST", f"{self.base}/restart"), 202)
        states: list[str] = []
        deadline = time.monotonic() + 200
        while time.monotonic() < deadline:
            time.sleep(10)
            self.login()
            status = self.expect(self.call("GET", self.base), 200)["status"]
            if not states or states[-1] != status:
                states.append(status)
            if "disconnected" in states and status == "connected":
                return "redémarrage vu : " + " → ".join(states)
        raise AssertionError("états observés : " + " → ".join(states))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m relay.fieldtest")
    parser.add_argument("--siren", action="store_true", help="also test the siren (loud)")
    parser.add_argument("--restart", action="store_true", help="also restart the camera")
    parser.add_argument("--only", default="", help="comma-separated steps, e.g. T05,T06")
    parser.add_argument("--yes", action="store_true", help="do not ask questions (answers yes)")
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration refusée : {exc}", file=sys.stderr)
        return 2
    tls = _tls_files(settings)
    verify: Any = ssl.create_default_context(cafile=str(tls[0])) if tls else False
    host = "127.0.0.1" if settings.host in {"0.0.0.0", "::"} else settings.host
    tester = Tester(f"{'https' if tls else 'http'}://{host}:{settings.port}", verify, not args.yes)
    store, auth = _auth(settings)
    code, _expires = auth.new_pairing_code()
    store.close()
    try:
        tester.pair_and_login(code)
    except (AssertionError, httpx.HTTPError) as exc:
        print(f"Le relais ne répond pas ou refuse l'appairage : {exc}", file=sys.stderr)
        return 1
    only = {name.strip().upper() for name in args.only.split(",") if name.strip()}
    caps: dict[str, Any] = {}
    plan: list[tuple[str, str, Callable[[], str | None], Callable[[], bool]]] = [
        ("T01", "La caméra est connectée", tester.t01, lambda: True),
        ("T02", "Capacités annoncées", tester.t02, lambda: True),
        ("T03", "Direct : HLS et MPEG-TS", tester.t03, lambda: True),
        ("T04", "Changement de qualité", tester.t04, lambda: True),
        ("T05", "Lumière", tester.t05, lambda: bool(caps.get("light"))),
        ("T06", "Sirène", tester.t06, lambda: args.siren and bool(caps.get("siren"))),
        ("T07", "Avertissement et flash", tester.t07, lambda: args.siren and bool(caps.get("warning"))),
        ("T08", "Orientation", tester.t08, lambda: bool(caps.get("ptz"))),
        ("T09", "Positions mémorisées", tester.t09, lambda: bool(caps.get("positions"))),
        ("T10", "Détection activée / coupée", tester.t10, lambda: True),
        ("T11", "Type de détection", tester.t11, lambda: True),
        ("T12", "Sirène automatique", tester.t12, lambda: args.siren),
        ("T13", "Détection → séquence chiffrée → effacement", tester.t13, lambda: True),
        ("T14", "Recherche des réseaux Wi-Fi", tester.t14, lambda: True),
        ("T15", "Redémarrage", tester.t15, lambda: args.restart),
    ]
    try:
        for code_, title, func, enabled in plan:
            if only and code_ not in only and code_ != "T01":
                continue
            tester.step(code_, title, func, enabled=enabled())
            if code_ == "T01":
                if tester.results[-1]["résultat"] != OK:
                    print("\nArrêt : sans caméra connectée, rien d'autre n'est testable.")
                    break
                caps.update(tester.camera.get("capabilities") or {})
    finally:
        tester.call("DELETE", "/v1/devices/me")
    report = settings.data_dir / "fieldtest-report.json"
    report.write_text(json.dumps(tester.results, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\n" + "=" * 60)
    for row in tester.results:
        print(f"{row['test']}  {row['résultat']:6s}  {row['titre']}  {row['détail'][:70]}")
    print(f"\nRapport : {report}")
    if any(r["résultat"] == FAIL for r in tester.results):
        try:
            version = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
        except OSError:
            version = "?"
        print(f"Des étapes ont échoué (version {version}) : voir la colonne « Si échec » du cahier de tests.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

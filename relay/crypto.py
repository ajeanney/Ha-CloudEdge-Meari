"""Relay cryptography: device keys, sealed clips, the TLS certificate.

Everything here matches what Apple CryptoKit does by default, so the iOS app
needs no third-party library:

* device keys are NIST P-256, exchanged as X9.63 uncompressed points (65 bytes);
* signatures are ECDSA over SHA-256, DER encoded;
* a clip is sealed with AES-256-GCM under a random content key;
* that content key is wrapped per device with ECDH + HKDF-SHA256 + AES-256-GCM.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import ipaddress
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import NameOID

AUTH_CONTEXT = b"EyesEdge-auth-v1"
WRAP_INFO = b"EyesEdge clip key v1"
X963_P256_LEN = 65
NONCE_LEN = 12
KEY_LEN = 32


class CryptoError(ValueError):
    """A key, a signature or a sealed payload is malformed."""


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str, *, max_len: int = 4096) -> bytes:
    """Strict standard base64 decode with a size bound."""
    if not isinstance(text, str) or len(text) > max_len:
        raise CryptoError("invalid base64")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CryptoError("invalid base64") from exc


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def token_urlsafe(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def load_p256_public_key(x963: bytes) -> ec.EllipticCurvePublicKey:
    """Load an uncompressed P-256 point; the library checks it is on the curve."""
    if len(x963) != X963_P256_LEN or x963[0] != 0x04:
        raise CryptoError("public key must be a 65-byte uncompressed P-256 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), x963)
    except ValueError as exc:
        raise CryptoError("public key is not a point of P-256") from exc


def public_key_x963(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def auth_message(device_id: str, challenge: str) -> bytes:
    """The exact bytes a device signs to prove it holds its private key."""
    return AUTH_CONTEXT + b"\n" + device_id.encode() + b"\n" + challenge.encode()


def verify_signature(public_x963: bytes, message: bytes, signature_der: bytes) -> bool:
    """Check an ECDSA P-256 / SHA-256 signature; never raises on bad input."""
    try:
        key = load_p256_public_key(public_x963)
        key.verify(signature_der, message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, CryptoError, ValueError, TypeError):
        return False
    return True


@dataclass(frozen=True)
class SealedBlob:
    """A payload encrypted under a fresh random key."""

    key: bytes
    nonce: bytes
    ciphertext: bytes  # ciphertext followed by the 16-byte GCM tag


def seal_blob(plaintext: bytes, aad: bytes) -> SealedBlob:
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(NONCE_LEN)
    return SealedBlob(key, nonce, AESGCM(key).encrypt(nonce, plaintext, aad))


def seal_with_key(key: bytes, plaintext: bytes, aad: bytes) -> tuple[bytes, bytes]:
    """Encrypt under an existing content key; returns (nonce, ciphertext+tag)."""
    nonce = os.urandom(NONCE_LEN)
    return nonce, AESGCM(key).encrypt(nonce, plaintext, aad)


def open_blob(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(nonce, ciphertext, aad)


@dataclass(frozen=True)
class WrappedKey:
    """A content key only one device can unwrap."""

    ephemeral_public: bytes  # X9.63, 65 bytes
    nonce: bytes
    wrapped: bytes  # 32-byte key + 16-byte tag


def _kek(shared: bytes, ephemeral_public: bytes, device_public: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_LEN,
        salt=ephemeral_public + device_public,
        info=WRAP_INFO,
    ).derive(shared)


def wrap_key_for_device(content_key: bytes, device_public_x963: bytes, aad: bytes) -> WrappedKey:
    """Wrap ``content_key`` so only the holder of the device private key reads it."""
    device_key = load_p256_public_key(device_public_x963)
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    eph_public = public_key_x963(ephemeral.public_key())
    shared = ephemeral.exchange(ec.ECDH(), device_key)
    nonce = os.urandom(NONCE_LEN)
    kek = _kek(shared, eph_public, device_public_x963)
    return WrappedKey(eph_public, nonce, AESGCM(kek).encrypt(nonce, content_key, aad))


def unwrap_key(
    wrapped: WrappedKey, device_private: ec.EllipticCurvePrivateKey, aad: bytes
) -> bytes:
    """Device-side unwrap; the relay only uses it in its own tests."""
    eph = load_p256_public_key(wrapped.ephemeral_public)
    shared = device_private.exchange(ec.ECDH(), eph)
    kek = _kek(shared, wrapped.ephemeral_public, public_key_x963(device_private.public_key()))
    return AESGCM(kek).decrypt(wrapped.nonce, wrapped.wrapped, aad)


# --- TLS -------------------------------------------------------------------


def _san_entries(hosts: tuple[str, ...]) -> list[x509.GeneralName]:
    entries: list[x509.GeneralName] = []
    for host in dict.fromkeys(("localhost", "127.0.0.1", *hosts)):
        try:
            entries.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            entries.append(x509.DNSName(host))
    return entries


def spki_pin(cert_pem: bytes) -> str:
    """Base64 SHA-256 of the certificate's public key: what the app pins."""
    cert = x509.load_pem_x509_certificate(cert_pem)
    spki = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return b64e(hashlib.sha256(spki).digest())


def ensure_tls_certificate(tls_dir: Path, hosts: tuple[str, ...]) -> tuple[Path, Path]:
    """Create the relay's own certificate once; reuse it afterwards.

    The key never changes unless the files are deleted, so the pin the app
    stored at pairing stays valid across restarts.
    """
    tls_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(tls_dir, 0o700)
    cert_path, key_path = tls_dir / "relay-cert.pem", tls_dir / "relay-key.pem"
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EyesEdge relay")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(_san_entries(hosts)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chmod(cert_path, 0o600)
    return cert_path, key_path

"""WebAuthn ES256 checks for passkey-signed decisions, parsed by hand (docs/decisions-spec/0000-core.md).

A registration (navigator.credentials.create) enrolls a passkey's public key; an assertion
(navigator.credentials.get) signs a challenge. Both are held to the relying party ``localhost``:
the SHA-256 of that id opens the authenticator data, and the client data names an origin on it.
The flags must say the user was present (UP) and verified (UV), which on a Mac is a Touch ID press.
Only ES256 (COSE -7) is accepted: an ECDSA signature over P-256 with SHA-256, in DER, over the
authenticator data followed by the SHA-256 of the client data JSON.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

RP_ID = "localhost"
RP_ID_HASH = hashlib.sha256(RP_ID.encode("ascii")).digest()
ALG_ES256 = -7
ALG_NAME = "ES256"
FLAG_UP = 0x01
FLAG_UV = 0x04
FLAG_AT = 0x40
# Any port of http://localhost: what a log is checked against, where the daemon's port is not known.
LOCAL_ORIGIN = re.compile(r"http://localhost(:[0-9]{1,5})?")
B64URL = re.compile(r"[A-Za-z0-9_-]*")
# Byte limits of what a page posts; a real credential, client data or signature is far smaller.
CREDENTIAL_ID_MAX = 1_023
CLIENT_DATA_MAX = 4_096
AUTHENTICATOR_DATA_MAX = 4_096
SIGNATURE_MAX = 128
PUBLIC_KEY_MAX = 512


class WebAuthnError(ValueError):
    """A check that failed; ``check`` names it (origin, rp_id_hash, user_present, …)."""

    def __init__(self, check: str, message: str):
        super().__init__(message)
        self.check = check


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: object, limit: int, what: str = "value") -> bytes:
    """Base64url without padding, as the page and the log write it."""
    if not isinstance(value, str) or not value or len(value) > (limit * 4 + 2) // 3 or not B64URL.fullmatch(value):
        raise WebAuthnError("encoding", f"{what} is base64url without padding")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise WebAuthnError("encoding", f"{what} is base64url without padding") from None
    if b64url_encode(decoded) != value:  # a non-canonical spelling decodes to the same bytes
        raise WebAuthnError("encoding", f"{what} is base64url without padding")
    return decoded


def key_id(spki: bytes) -> str:
    """A signer's id: the first 16 hexadecimal characters of the SHA-256 of its SPKI DER."""
    return hashlib.sha256(spki).hexdigest()[:16]


def load_public_key(spki: bytes) -> ec.EllipticCurvePublicKey:
    """A P-256 public key from its SubjectPublicKeyInfo DER."""
    try:
        key = serialization.load_der_public_key(spki)
    except (ValueError, TypeError):
        raise WebAuthnError("public_key", "the public key is not a SubjectPublicKeyInfo DER") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise WebAuthnError("public_key", "the public key is not on the P-256 curve")
    return key


def client_data(raw: bytes, *, kind: str, challenge: bytes | None, origin: str | None) -> dict:
    """The client data JSON, held to its type, challenge and origin. ``challenge`` None skips the
    challenge (a closed event read from an export); ``origin`` None accepts any port of
    http://localhost."""
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise WebAuthnError("client_data", "the client data is not JSON in UTF-8") from None
    if not isinstance(value, dict) or not all(isinstance(value.get(name), str) for name in ("type", "challenge", "origin")):
        raise WebAuthnError("client_data", "the client data has no type, challenge and origin")
    if value["type"] != kind:
        raise WebAuthnError("type", f"the client data type is not {kind}")
    if challenge is not None and value["challenge"] != b64url_encode(challenge):
        raise WebAuthnError("challenge", "the client data names another challenge")
    if origin is not None and value["origin"] != origin:
        raise WebAuthnError("origin", "the client data names another origin")
    if origin is None and not LOCAL_ORIGIN.fullmatch(value["origin"]):
        raise WebAuthnError("origin", "the client data names an origin that is not http://localhost")
    if value.get("crossOrigin") is True or "topOrigin" in value:
        raise WebAuthnError("origin", "the client data comes from a frame of another origin")
    return value


def authenticator_data(raw: bytes) -> tuple[int, int]:
    """The flags and the signature counter, after checking the relying party and the user."""
    if len(raw) < 37:
        raise WebAuthnError("authenticator_data", "the authenticator data is shorter than 37 bytes")
    if raw[:32] != RP_ID_HASH:
        raise WebAuthnError("rp_id_hash", "the authenticator data is for another relying party")
    flags = raw[32]
    if not flags & FLAG_UP:
        raise WebAuthnError("user_present", "the authenticator did not see the user present (UP)")
    if not flags & FLAG_UV:
        raise WebAuthnError("user_verified", "the authenticator did not verify the user (UV)")
    return flags, int.from_bytes(raw[33:37], "big")


def credential_of(raw: bytes) -> bytes:
    """The credential id inside a registration's attested credential data."""
    if len(raw) < 55 or not raw[32] & FLAG_AT:
        raise WebAuthnError("authenticator_data", "the authenticator data carries no attested credential")
    length = int.from_bytes(raw[53:55], "big")
    if length == 0 or len(raw) < 55 + length:
        raise WebAuthnError("authenticator_data", "the attested credential id is cut short")
    return raw[55:55 + length]


def verify_signature(spki: bytes, auth_data: bytes, client_data_json: bytes, signature: bytes) -> None:
    """ECDSA P-256 with SHA-256 over the authenticator data and the hash of the client data."""
    signed = auth_data + hashlib.sha256(client_data_json).digest()
    try:
        load_public_key(spki).verify(signature, signed, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise WebAuthnError("signature", "the signature does not verify with the signer's public key") from None


def check_assertion(spki: bytes, auth_data: bytes, client_data_json: bytes, signature: bytes, *,
                    challenge: bytes | None, origin: str | None, last_count: int | None) -> int:
    """An assertion's every check; returns its signature counter. ``last_count`` is the counter the
    signer last showed: a non-zero counter must exceed it, as WebAuthn asks (§7.2, step 21)."""
    client_data(client_data_json, kind="webauthn.get", challenge=challenge, origin=origin)
    _, count = authenticator_data(auth_data)
    if last_count is not None and (count or last_count) and count <= last_count:
        raise WebAuthnError("sign_count", "the signature counter did not increase: the passkey may be cloned")
    verify_signature(spki, auth_data, client_data_json, signature)
    return count


def check_registration(spki: bytes, algorithm: object, auth_data: bytes, client_data_json: bytes,
                       credential_id: bytes, *, challenge: bytes, origin: str) -> int:
    """A registration's checks; returns its signature counter."""
    if isinstance(algorithm, bool) or algorithm != ALG_ES256:
        raise WebAuthnError("algorithm", "the passkey's algorithm is not ES256 (-7)")
    load_public_key(spki)
    client_data(client_data_json, kind="webauthn.create", challenge=challenge, origin=origin)
    _, count = authenticator_data(auth_data)
    if credential_of(auth_data) != credential_id:
        raise WebAuthnError("credential", "the authenticator data names another credential")
    return count

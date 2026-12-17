"""WebAuthn ES256 checks for passkey-signed decisions, parsed by hand (docs/decisions-spec/0000-core.md).

A registration (navigator.credentials.create) enrolls a passkey's public key; an assertion
(navigator.credentials.get) signs a challenge. Both are held to the relying party ``localhost``:
the SHA-256 of that id opens the authenticator data, and the client data names an origin on it.
The flags must say the user was present (UP) and verified (UV), which on a Mac is a Touch ID press.
Only ES256 (COSE -7) is accepted: an ECDSA signature over P-256 with SHA-256, in DER, over the
authenticator data followed by the SHA-256 of the client data JSON.

The relying party ``localhost`` is shared by every port of the machine, so the origin in the client
data is what tells the daemon's own page from any other local page: the route holds it to the
daemon's origin, and a log's reader to the origins recorded for the signer.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from src.decisions.canonical import loads

RP_ID = "localhost"
RP_ID_HASH = hashlib.sha256(RP_ID.encode("ascii")).digest()
ALG_ES256 = -7
ALG_NAME = "ES256"
FLAG_UP = 0x01
FLAG_UV = 0x04
FLAG_AT = 0x40
# The form of an origin a passkey signs at: http://localhost, with a port or without.
LOCAL_ORIGIN = re.compile(r"http://localhost(:[0-9]{1,5})?")
# The hexadecimal characters of a key's fingerprint: 128 bits, what a person compares.
FINGERPRINT_HEX = 32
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


def fingerprint(spki: bytes) -> str:
    """What a person compares to tell one passkey from another: 128 bits of the SHA-256 of its SPKI DER,
    in groups of four hexadecimal characters."""
    found = hashlib.sha256(spki).hexdigest()[:FINGERPRINT_HEX]
    return " ".join(found[index:index + 4] for index in range(0, FINGERPRINT_HEX, 4))


def load_public_key(spki: bytes) -> ec.EllipticCurvePublicKey:
    """A P-256 public key from its SubjectPublicKeyInfo DER: only the uncompressed form that serialising
    the key gives back, so one key has one key id. Whatever the parser raises for bytes it cannot
    take is a WebAuthnError."""
    try:
        key = serialization.load_der_public_key(spki)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise WebAuthnError("public_key", "the public key is not a SubjectPublicKeyInfo DER") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise WebAuthnError("public_key", "the public key is not on the P-256 curve")
    if key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) != spki:
        raise WebAuthnError("public_key", "the public key is not the uncompressed SubjectPublicKeyInfo DER of its point")
    return key


def client_data(raw: bytes, *, kind: str, challenge: bytes | None, origin: str | tuple | None) -> dict:
    """The client data JSON, held to its type, challenge and origin. ``challenge`` None skips the
    challenge (a closed event read from an export); ``origin`` is the one origin a route takes, or
    the origins a log recorded for a signer; None takes any origin of the form http://localhost."""
    try:
        value = loads(raw.decode("utf-8"))  # by RFC 8259, as every line of the log: no NaN, no parser's own limits
    except ValueError:  # UnicodeDecodeError is a ValueError
        raise WebAuthnError("client_data", "the client data is not JSON in UTF-8") from None
    if not isinstance(value, dict) or not all(isinstance(value.get(name), str) for name in ("type", "challenge", "origin")):
        raise WebAuthnError("client_data", "the client data has no type, challenge and origin")
    if value["type"] != kind:
        raise WebAuthnError("type", f"the client data type is not {kind}")
    if challenge is not None and value["challenge"] != b64url_encode(challenge):
        raise WebAuthnError("challenge", "the client data names another challenge")
    if isinstance(origin, str) and value["origin"] != origin:
        raise WebAuthnError("origin", "the client data names another origin")
    if isinstance(origin, tuple) and value["origin"] not in origin:
        raise WebAuthnError("origin", "the client data names an origin not recorded for this signer")
    if not LOCAL_ORIGIN.fullmatch(value["origin"]):
        raise WebAuthnError("origin", "the client data names an origin that is not http://localhost")
    if value.get("crossOrigin") is True or "topOrigin" in value:
        raise WebAuthnError("origin", "the client data comes from a frame of another origin")
    return value


def challenge_of(raw: bytes) -> str | None:
    """The challenge a client data JSON names, as written; None when it names none."""
    try:
        value = loads(raw.decode("utf-8"))
    except ValueError:
        return None
    found = value.get("challenge") if isinstance(value, dict) else None
    return found if isinstance(found, str) else None


def origin_of(raw: bytes) -> str | None:
    """The origin a client data JSON names, as written; None when it names none."""
    try:
        value = loads(raw.decode("utf-8"))
    except ValueError:
        return None
    found = value.get("origin") if isinstance(value, dict) else None
    return found if isinstance(found, str) else None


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


def _cbor_head(raw: bytes, at: int) -> tuple[int, int, int]:
    """The major type and the argument of the CBOR item at ``at``, and where what follows its head starts. Only
    definite lengths: an indefinite or reserved one is refused, as is an item cut short."""
    if at >= len(raw):
        raise WebAuthnError("public_key", "the attested credential's public key is cut short")
    major, info = raw[at] >> 5, raw[at] & 0x1F
    if info < 24:
        return major, info, at + 1
    if info > 27:
        raise WebAuthnError("public_key", "the attested credential's public key is not COSE in definite-length CBOR")
    size = 1 << (info - 24)
    if at + 1 + size > len(raw):
        raise WebAuthnError("public_key", "the attested credential's public key is cut short")
    return major, int.from_bytes(raw[at + 1:at + 1 + size], "big"), at + 1 + size


def _cbor_value(raw: bytes, at: int) -> tuple[int | bytes, int]:
    """An integer or a byte string, what a COSE_Key of an EC2 key holds, and where the next item starts."""
    major, argument, at = _cbor_head(raw, at)
    if major == 0:
        return argument, at
    if major == 1:
        return -1 - argument, at
    if major == 2 and at + argument <= len(raw):
        return raw[at:at + argument], at + argument
    raise WebAuthnError("public_key", "the attested credential's public key holds what an ES256 COSE key does not")


def attested_point(raw: bytes) -> bytes:
    """The public key a registration's attested credential data carries after its credential id, a COSE_Key, as the
    uncompressed P-256 point 0x04 || x || y: an ES256 key of key type EC2 on the curve P-256, holding kty, alg, crv,
    x and y, each once, and nothing else, as WebAuthn asks of it (§6.5.1.1)."""
    at = 55 + len(credential_of(raw))
    major, count, at = _cbor_head(raw, at)
    if major != 5:
        raise WebAuthnError("public_key", "the attested credential carries no COSE key")
    found: dict = {}
    for _ in range(count):
        name, at = _cbor_value(raw, at)
        value, at = _cbor_value(raw, at)
        if not isinstance(name, int) or name in found:
            raise WebAuthnError("public_key", "the attested credential's COSE key names a member twice or by bytes")
        found[name] = value
    coordinates = (found.get(-2), found.get(-3))
    if (set(found) != {1, 3, -1, -2, -3} or found[1] != 2 or found[3] != ALG_ES256 or found[-1] != 1
            or not all(isinstance(part, bytes) and len(part) == 32 for part in coordinates)):
        raise WebAuthnError("public_key", "the attested credential's key is not an ES256 key on P-256")
    return b"\x04" + coordinates[0] + coordinates[1]


def verify_signature(spki: bytes, auth_data: bytes, client_data_json: bytes, signature: bytes) -> None:
    """ECDSA P-256 with SHA-256 over the authenticator data and the hash of the client data."""
    signed = auth_data + hashlib.sha256(client_data_json).digest()
    key = load_public_key(spki)
    try:
        key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        raise WebAuthnError("signature", "the signature does not verify with the signer's public key") from None


def check_assertion(spki: bytes, auth_data: bytes, client_data_json: bytes, signature: bytes, *,
                    challenge: bytes | None, origin: str | tuple | None, last_count: int | None) -> int:
    """An assertion's every check; returns its signature counter. ``last_count`` is the counter the
    signer last showed: a non-zero counter must exceed it, as WebAuthn asks (§7.2, step 21); None
    skips the counter."""
    client_data(client_data_json, kind="webauthn.get", challenge=challenge, origin=origin)
    _, count = authenticator_data(auth_data)
    if last_count is not None and (count or last_count) and count <= last_count:
        raise WebAuthnError("sign_count", "the signature counter did not increase: the passkey may be cloned")
    verify_signature(spki, auth_data, client_data_json, signature)
    return count


def check_registration(spki: bytes, algorithm: object, auth_data: bytes, client_data_json: bytes,
                       credential_id: bytes, *, challenge: bytes, origin: str) -> int:
    """A registration's checks; returns its signature counter. The public key posted beside the authenticator data
    (``getPublicKey()``) must be the one its attested credential data carries: a key put in its place is refused."""
    if isinstance(algorithm, bool) or algorithm != ALG_ES256:
        raise WebAuthnError("algorithm", "the passkey's algorithm is not ES256 (-7)")
    key = load_public_key(spki)
    client_data(client_data_json, kind="webauthn.create", challenge=challenge, origin=origin)
    _, count = authenticator_data(auth_data)
    if credential_of(auth_data) != credential_id:
        raise WebAuthnError("credential", "the authenticator data names another credential")
    if attested_point(auth_data) != key.public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint):
        raise WebAuthnError("public_key", "the public key is not the one the authenticator data attests")
    return count

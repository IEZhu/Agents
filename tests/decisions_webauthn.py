"""A software passkey for the decision tests: a P-256 key made with cryptography, and the client data
JSON and authenticator data a browser and an authenticator would produce for it, base64url without
padding as the page posts them. Every field can be bent to build a refused case."""
from __future__ import annotations

import hashlib
import json
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from src.decisions.webauthn import b64url_decode, b64url_encode

UP, UV, AT = 0x01, 0x04, 0x40
ORIGIN = "http://localhost:8765"


class Authenticator:
    """One passkey. ``counter`` False keeps the signature counter at zero, as Apple's passkeys do."""

    def __init__(self, *, counter: bool = True):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.spki = self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo)
        self.credential = os.urandom(16)
        self.count = 0
        self.counter = counter

    @property
    def credential_id(self) -> str:
        return b64url_encode(self.credential)

    @property
    def key_id(self) -> str:
        return hashlib.sha256(self.spki).hexdigest()[:16]

    @staticmethod
    def client_data(kind: str, challenge: str, origin: str = ORIGIN, **extra) -> bytes:
        """As Chrome writes it: type, challenge, origin and crossOrigin, compact."""
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False, **extra},
                          separators=(",", ":")).encode("utf-8")

    @property
    def cose_key(self) -> bytes:
        """The key as an authenticator's attested credential data carries it: a COSE_Key in CBOR, {1: 2 (kty EC2),
        3: -7 (alg ES256), -1: 1 (crv P-256), -2: x, -3: y}, in the order CTAP2 writes it."""
        numbers = self.key.public_key().public_numbers()
        return (b"\xa5\x01\x02\x03\x26\x20\x01\x21\x58\x20" + numbers.x.to_bytes(32, "big")
                + b"\x22\x58\x20" + numbers.y.to_bytes(32, "big"))

    def authenticator_data(self, *, flags: int = UP | UV, count: int | None = None, rp_id: str = "localhost",
                           attested: bool = False, cose: bytes | None = None) -> bytes:
        data = hashlib.sha256(rp_id.encode("ascii")).digest() + bytes([flags | (AT if attested else 0)])
        data += (self.count if count is None else count).to_bytes(4, "big")
        if attested:  # an AAGUID of zeros (attestation none), the credential id and the credential's COSE key
            data += (bytes(16) + len(self.credential).to_bytes(2, "big") + self.credential
                     + (self.cose_key if cose is None else cose))
        return data

    def sign(self, data: bytes) -> bytes:
        return self.key.sign(data, ec.ECDSA(hashes.SHA256()))

    def register(self, options: dict, *, label: str = "owner", origin: str = ORIGIN, flags: int = UP | UV,
                 algorithm: int = -7, rp_id: str = "localhost", public_key: bytes | None = None,
                 cose: bytes | None = None) -> dict:
        """The body the page posts to /enroll after navigator.credentials.create. ``public_key`` posts another SPKI
        than the attested one, and ``cose`` puts another COSE key in the attested credential data."""
        client = self.client_data("webauthn.create", options["challenge"], origin)
        auth = self.authenticator_data(flags=flags, rp_id=rp_id, attested=True, cose=cose)
        return {"challenge_id": options["challenge_id"], "label": label, "credential_id": self.credential_id,
                "public_key": b64url_encode(self.spki if public_key is None else public_key),
                "public_key_algorithm": algorithm,
                "client_data_json": b64url_encode(client), "authenticator_data": b64url_encode(auth)}

    def assertion(self, challenge: dict, *, origin: str = ORIGIN, flags: int = UP | UV, rp_id: str = "localhost",
                  count: int | None = None, signer: "Authenticator | None" = None, other_challenge: str | None = None,
                  kind: str = "webauthn.get") -> dict:
        """The ``signed`` object the page posts after navigator.credentials.get."""
        if count is None and self.counter:
            self.count += 1
        client = self.client_data(kind, other_challenge or challenge["challenge"], origin)
        auth = self.authenticator_data(flags=flags, count=count, rp_id=rp_id)
        signature = (signer or self).sign(auth + hashlib.sha256(client).digest())
        return {"challenge_id": challenge["challenge_id"], "credential_id": self.credential_id,
                "authenticator_data": b64url_encode(auth), "client_data_json": b64url_encode(client),
                "signature": b64url_encode(signature)}


def challenge_of(statement_challenge: str) -> bytes:
    return b64url_decode(statement_challenge, 64)

"""The passkeys enrolled to sign the user's decisions, kept in the daemon's private state directory.

``decision_signers.json`` in the service directory (``src/daemon/state.py``), never in a workspace:
the key id, the credential id, the public key (SPKI DER, base64url), the label the user typed, when
it was enrolled and the signature counter it last showed. The file is replaced whole and atomically
and is readable by this user only (0600). Each workspace log gets a ``signer`` event of its own the
first time a key signs there, so a log verifies without this file.

A passkey is enrolled through the web UI while none is: a second enrollment is refused, since an
enrolled signer is what makes the user's unsigned answers refused. To replace it, move the file
aside by hand (docs/decisions.md). A process of the same user can still write this file, so the key
id each signed answer shows is what the user compares with their own passkey.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading

from src.daemon.state import atomic_private
from src.decisions import validation as v
from src.decisions import webauthn
from src.safe_store import StoreError

FILE = "decision_signers.json"
VERSION = 1
LABEL_MAX = 80


def _valid(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    try:
        spki = webauthn.b64url_decode(record.get("public_key_spki"), webauthn.PUBLIC_KEY_MAX)
        webauthn.load_public_key(spki)
        webauthn.b64url_decode(record.get("credential_id"), webauthn.CREDENTIAL_ID_MAX)
    except webauthn.WebAuthnError:
        return False
    count = record.get("sign_count")
    label = record.get("label")
    return (record.get("key_id") == webauthn.key_id(spki) and isinstance(label, str) and 1 <= len(label) <= LABEL_MAX
            and v.is_stamp(record.get("created_at")) and isinstance(count, int) and not isinstance(count, bool)
            and 0 <= count < 2 ** 32)


class SignerBook:
    """The enrolled signers of one installation."""

    def __init__(self, directory: Path | str):
        self.path = Path(directory) / FILE
        self._lock = threading.Lock()

    def enrolled(self) -> bool:
        """Whether a signer is enrolled. A file that cannot be read counts as one: the user's answers
        stay refused unsigned rather than being taken without the passkey."""
        return self.path.exists() or self.path.is_symlink()

    def signers(self) -> list[dict]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError:
            raise StoreError("signers_unreadable", "the enrolled passkeys cannot be read") from None
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise StoreError("signers_unreadable", "the enrolled passkeys cannot be read") from None
        records = value.get("signers") if isinstance(value, dict) and value.get("v") == VERSION else None
        if not isinstance(records, list) or not all(_valid(record) for record in records):
            raise StoreError("signers_unreadable", "the enrolled passkeys cannot be read")
        return records

    def by_credential(self, credential_id: str) -> dict | None:
        return next((record for record in self.signers() if record["credential_id"] == credential_id), None)

    def _write(self, records: list[dict]) -> None:
        atomic_private(self.path, json.dumps({"v": VERSION, "signers": records}, indent=2) + "\n")
        self.path.chmod(0o600)

    def enroll(self, record: dict) -> None:
        """Keep a new signer, unless one is enrolled already."""
        if not _valid(record):
            raise ValueError("a signer record is malformed")
        with self._lock:
            if self.enrolled():
                raise StoreError("signer_enrolled", "a passkey is enrolled already; move its file aside by hand "
                                                    "to enroll another")
            self._write([record])

    def counted(self, key_id: str, count: int) -> None:
        """Keep the signature counter a signer showed last; a counter of zero changes nothing."""
        if not count:
            return
        with self._lock:
            records = self.signers()
            for record in records:
                if record["key_id"] == key_id and count > record["sign_count"]:
                    record["sign_count"] = count
            self._write(records)

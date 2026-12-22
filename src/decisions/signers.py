"""The passkeys enrolled to sign the user's decisions, kept in the daemon's private state directory.

``decision_signers.json`` in the service directory (``src/daemon/state.py``), never in a workspace:
the key id, the credential id, the public key (SPKI DER, base64url), the label the user typed, when
it was enrolled, the signature counter it last showed, and the origins it signs at: the daemon's
origin when it was enrolled, then each origin the passkey added with a signed statement in the
daemon's own page after the port moved. The file is replaced whole and atomically and is readable by
this user only (0600). Each workspace log gets a ``signer`` event of its own the first time a key
signs there, and an ``origin`` event the first time it signs there at an added origin, so a log
verifies without this file.

A passkey is enrolled through the web UI while none is: a second enrollment is refused, since an
enrolled signer is what makes the user's unsigned answers refused. To replace it, move the file
aside by hand (docs/decisions.md). A process of the same user can still write this file, so the
fingerprint the tab shows is what the user compares with their own passkey's.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading

from src.daemon.state import StateFileError, atomic_private, read_state_json
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.trust import key_digest
from src.safe_store import StoreError

FILE = "decision_signers.json"
VERSION = 1
LABEL_MAX = v.SIGNER_LABEL_MAX
# The origins one passkey signs at: the one it was enrolled at and those it added since.
ORIGINS_MAX = 16
# The file's bounds: a record's sixteen origins each carry a signed statement, far below the size; the deepest member is
# a statement or a signature inside an origin entry, six levels down.
FILE_MAX_BYTES = 1024 * 1024
FILE_DEPTH = 6
_NO_FILE = object()  # what reading the file gives while there is none


def origins(record: dict) -> list[str]:
    """The origins an enrolled passkey signs at, the enrollment's first."""
    return [entry["origin"] for entry in record["origins"]]


def _origin_entry(entry: object, index: int, key: str) -> bool:
    """The enrollment's origin is ``{origin}``; an added one carries the statement the passkey signed
    to add it and the public material of that signature as a log's origin event repeats it: what the
    assertion signs and the key id, never the credential id."""
    if not isinstance(entry, dict) or not isinstance(entry.get("origin"), str):
        return False
    if not webauthn.LOCAL_ORIGIN.fullmatch(entry["origin"]):
        return False
    if index == 0:
        return set(entry) == {"origin"}
    statement, signature = entry.get("statement"), entry.get("signature")
    return (set(entry) == {"origin", "statement", "signature"} and statements.well_formed(statement)
            and statement["kind"] == statements.ORIGIN and statement["key_id"] == key
            and statement["origin"] == entry["origin"] and isinstance(signature, dict)
            and set(signature) == {"alg", "authenticator_data", "client_data_json", "key_id", "signature"}
            and all(isinstance(value, str) for value in signature.values()) and signature["key_id"] == key)


def _valid(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    try:
        spki = webauthn.b64url_decode(record.get("public_key_spki"), webauthn.PUBLIC_KEY_MAX)
        webauthn.load_public_key(spki)
        webauthn.b64url_decode(record.get("credential_id"), webauthn.CREDENTIAL_ID_MAX)
    except webauthn.WebAuthnError:
        return False
    count, label, found = record.get("sign_count"), record.get("label"), record.get("origins")
    key = webauthn.key_id(spki)
    try:
        plain = isinstance(label, str) and v.signer_label("label", label) == label
    except v.DecisionError:
        plain = False
    return (record.get("key_id") == key and plain and v.is_stamp(record.get("created_at"))
            and isinstance(count, int) and not isinstance(count, bool) and 0 <= count < 2 ** 32
            and isinstance(found, list) and 1 <= len(found) <= ORIGINS_MAX
            and all(_origin_entry(entry, index, key) for index, entry in enumerate(found))
            and len({entry["origin"] for entry in found}) == len(found))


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
        """The enrolled signers; none while there is no file. The file is read as the daemon's other state files are,
        never through a link and never waiting, as a regular file within its bounds: a FIFO, a link (one that leads
        nowhere too), a directory, or a file too large, too deep or not JSON answers signers_unreadable at once."""
        try:
            value = read_state_json(self.path, _NO_FILE, limit=FILE_MAX_BYTES, depth=FILE_DEPTH)
        except (StateFileError, OSError):
            raise StoreError("signers_unreadable", "the enrolled passkeys cannot be read") from None
        if value is _NO_FILE:  # a file that holds JSON null is one to mend, never no file
            return []
        records = value.get("signers") if isinstance(value, dict) and value.get("v") == VERSION else None
        if not isinstance(records, list) or not all(_valid(record) for record in records):
            raise StoreError("signers_unreadable", "the enrolled passkeys cannot be read")
        return records

    def trusted(self, records: list[dict] | None = None) -> dict[str, dict]:
        """Each enrolled key id with the SHA-256 of its whole public key, the origins it signs at, its
        label and when it was enrolled, for a reader of the logs (``Trust.of``); none when the file cannot
        be read, so nothing counts as the enrolled passkey's then. ``records`` are signers already read, so a
        caller that said what it read describes the same records."""
        try:
            return {record["key_id"]: {"digest": key_digest(webauthn.b64url_decode(record["public_key_spki"],
                                                                                   webauthn.PUBLIC_KEY_MAX)),
                                       "origins": origins(record), "label": record["label"],
                                       "created_at": record["created_at"]}
                    for record in (self.signers() if records is None else records)}
        except StoreError:
            return {}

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

    def add_origin(self, key_id: str, entry: dict) -> None:
        """Keep an origin a signer added with a signed statement, and that statement for the logs."""
        with self._lock:
            records = self.signers()
            for record in records:
                if record["key_id"] != key_id:
                    continue
                if entry["origin"] in origins(record):
                    raise StoreError("invalid_request", "the passkey signs at this origin already")
                if len(record["origins"]) >= ORIGINS_MAX:
                    raise StoreError("invalid_request", f"a passkey signs at most at {ORIGINS_MAX} origins")
                updated = {**record, "origins": [*record["origins"], entry]}
                if not _valid(updated):
                    raise ValueError("an origin entry is malformed")
                record["origins"] = updated["origins"]
                self._write(records)
                return
            raise StoreError("no_signer", "no enrolled passkey has this key")

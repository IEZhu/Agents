"""The tamper-evident hash chain of a decision log, checked event by event.

A line of the log is ``{"header": …, "body": …, "salt": …}``. The header can be shared: it names
the event's place (``seq``), the hash of the header before it (``prev``), its time, kind, decision
(``uid``), visibility, the commitment to its body and, for a signed event, the public signature
material. The body and its salt are private until the decision is opened. ``Verifier.check`` holds
each line to docs/decisions-spec/0000-core.md: the chain link, the body against its commitment, the
signers and every signature, the statements a signature covers, visibility that never goes back to
closed, and addenda used only after a ``spec`` event introduced them. The first failure ends the
check; what comes after a break is not trusted. The fold (``fold.py``) then applies the events.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from src.decisions import spec
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import (GENESIS, SALT, UnknownAlgorithm, algorithm_of, canonical, commits, digest,
                                     is_digest, matches)

HEADER_VERSION = 1
KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")
VISIBILITIES = ("closed", "open")
KEY_ID = re.compile(r"[0-9a-f]{16}")
SIGNATURE_FIELDS = ("alg", "authenticator_data", "client_data_json", "credential_id", "key_id", "signature")
LABEL_MAX = 80
# The header fields every event has; ``critical`` is optional, and any other field is kept and hashed.
HEADER_FIELDS = ("v", "seq", "prev", "at", "kind", "uid", "visibility", "body_commitment", "signature", "uses",
                 "batch", "of")


class Failure(Exception):
    """The first event the chain does not hold: its place, a reason code and a sentence."""

    def __init__(self, seq: int, reason: str, message: str):
        super().__init__(message)
        self.seq, self.reason = seq, reason

    def as_dict(self) -> dict:
        return {"ok": False, "seq": self.seq, "reason": self.reason, "error": str(self)}


@dataclass
class Event:
    header: dict
    body: dict | None
    salt: str | None
    hash: str  # the sha256 digest of the header, which the next event's prev names

    @property
    def seq(self) -> int:
        return self.header["seq"]

    @property
    def kind(self) -> str:
        return self.header["kind"]

    @property
    def uid(self) -> str | None:
        return self.header["uid"]


def _int(value: object, low: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def header_problem(header: dict) -> str | None:
    """What makes a header's core fields malformed, or None."""
    missing = [name for name in HEADER_FIELDS if name not in header]
    if missing:
        return f"the header lacks {', '.join(missing)}"
    if not (_int(header["v"]) and _int(header["seq"], 1) and _int(header["batch"], 1) and _int(header["of"], 1)):
        return "v, seq, batch and of are whole numbers"
    if not header["batch"] <= header["seq"] < header["batch"] + header["of"]:
        return "seq lies outside its batch"
    if not v.is_stamp(header["at"]):
        return "at is a UTC time such as 2026-12-09T08:00:00Z"
    if not isinstance(header["kind"], str) or not KIND.fullmatch(header["kind"]):
        return "kind is 1 to 32 characters of a-z, 0-9 and _"
    uid = header["uid"]
    if uid is not None and not (isinstance(uid, str) and v.UID.fullmatch(uid)):
        return "uid is null or 32 lowercase hexadecimal characters"
    if header["visibility"] not in VISIBILITIES:
        return "visibility is closed or open"
    if not is_digest(header["prev"]) or not is_digest(header["body_commitment"]):
        return "prev and body_commitment are digests <algorithm>:<64 hex>"
    uses = header["uses"]
    if not (isinstance(uses, list) and all(isinstance(item, str) and spec.ADDENDUM_ID.fullmatch(item) for item in uses)
            and uses == sorted(set(uses)) and spec.CORE not in uses):
        return "uses is a sorted list of addendum ids beyond the core"
    if "critical" in header and not isinstance(header["critical"], bool):
        return "critical is true or false"
    signature = header["signature"]
    if signature is not None:
        if not isinstance(signature, dict) or set(signature) != set(SIGNATURE_FIELDS):
            return f"signature is null or {{{', '.join(SIGNATURE_FIELDS)}}}"
        if not all(isinstance(signature[name], str) for name in SIGNATURE_FIELDS):
            return "every signature field is text"
        if not KEY_ID.fullmatch(signature["key_id"]):
            return "signature.key_id is 16 lowercase hexadecimal characters"
    kind = header["kind"]
    if kind in spec.LOG_KINDS and (uid is not None or header["visibility"] != "open" or signature is not None):
        return f"a {kind} event has no uid and no signature and is always open"
    if kind in spec.DECISION_KINDS and uid is None:
        return f"a {kind} event names its decision's uid"
    return None


class Verifier:
    """Checks a log's lines in order. ``shared`` reads an export, where a closed event has no body."""

    def __init__(self, *, shared: bool = False):
        self.shared = shared
        self.seq = 0
        self.headers: list[bytes] = []  # the canonical bytes of every header, by seq - 1
        self.hashes: list[str] = [GENESIS]  # the sha256 digest of every header, by seq; 0 is the genesis
        self.signers: dict[str, dict] = {}
        self.addenda: dict[str, str] = {}  # the addenda a spec event introduced, with the hash it named
        self.opened: dict[str, int] = {}  # each opened decision's uid and the seq of its first open header
        self.counts: dict[str, int] = {}  # the last signature counter of each signer
        self.assertions: dict[str, int] = {}  # each signature value and the batch it belongs to
        self._last_assertion: tuple | None = None

    @property
    def head(self) -> dict:
        return {"seq": self.seq, "hash": self.hashes[-1]}

    def knows(self, addendum: str) -> bool:
        """An addendum this reader knows, introduced in this log under the hash this reader pins."""
        return spec.ADDENDA.get(addendum) is not None and self.addenda.get(addendum) == spec.ADDENDA[addendum]

    def fail(self, reason: str, message: str, seq: int | None = None) -> Failure:
        return Failure(self.seq + 1 if seq is None else seq, reason, message)

    def check(self, record: object) -> Event:
        if not isinstance(record, dict) or not isinstance(record.get("header"), dict):
            raise self.fail("line_shape", "the line is not an event: {header, body, salt}")
        if set(record) - {"header", "body", "salt"} or ("body" in record) != ("salt" in record):
            raise self.fail("line_shape", "an event line holds header, and body with salt or neither")
        header, body, salt = record["header"], record.get("body"), record.get("salt")
        if body is None and not self.shared:
            raise self.fail("body_missing", "the log holds every event's body and salt")
        if body is not None and (not isinstance(body, dict) or not isinstance(salt, str) or not SALT.fullmatch(salt)):
            raise self.fail("line_shape", "a body is an object and its salt 64 lowercase hexadecimal characters")
        problem = header_problem(header)
        if problem is not None:
            raise self.fail("header_shape", problem)
        if header["v"] != HEADER_VERSION:
            raise self.fail("unknown_version", f"header version {header['v']} needs a newer reader")
        if header["seq"] != self.seq + 1:
            raise self.fail("seq_gap", f"seq {header['seq']} follows {self.seq}")
        try:
            own = canonical(header)
            self._link(header)
            if body is not None and not commits(header["body_commitment"], salt, body):
                raise self.fail("commitment_mismatch", "the body does not match its commitment")
            algorithm_of(header["body_commitment"])
        except UnknownAlgorithm as error:
            raise self.fail("unknown_algorithm", f"the algorithm {error} needs a newer reader") from None
        except ValueError as error:
            raise self.fail("not_canonical", f"the event holds what canonical JSON cannot carry: {error}") from None
        self._uses(header)
        self._log_event(header, body)
        opens = self._visibility(header)
        try:
            self._signature(header, body)
        except UnknownAlgorithm as error:
            raise self.fail("unknown_algorithm", f"the algorithm {error} needs a newer reader") from None
        except ValueError as error:
            raise self.fail("not_canonical", f"the statement holds what canonical JSON cannot carry: {error}") from None
        if opens:
            self.opened[header["uid"]] = header["seq"]
        self.seq = header["seq"]
        self.headers.append(own)
        self.hashes.append(digest(own))
        return Event(header, body, salt, self.hashes[-1])

    def _link(self, header: dict) -> None:
        if self.seq == 0:
            if header["prev"] != GENESIS:
                raise self.fail("prev_mismatch", "the first event's prev is sha256: and 64 zeros")
        elif not matches(header["prev"], self.headers[-1]):
            raise self.fail("prev_mismatch", f"prev is not the hash of event {self.seq}'s header")

    def _uses(self, header: dict) -> None:
        for addendum in header["uses"]:
            if addendum not in self.addenda:
                raise self.fail("addendum_not_introduced", f"addendum {addendum} is used before a spec event "
                                                           "introduced it")

    def _log_event(self, header: dict, body: dict | None) -> None:
        """A spec or signer event, and the core spec event every log opens with."""
        kind = header["kind"]
        if self.seq == 0 and kind != "spec":
            raise self.fail("core_missing", "a log opens with the spec event of the core")
        if kind not in spec.LOG_KINDS:
            return
        if body is None:
            raise self.fail("body_missing", f"a {kind} event is always open and shared with its body")
        if kind == "spec":
            addendum, named = body.get("addendum"), body.get("hash")
            if not (isinstance(addendum, str) and spec.ADDENDUM_ID.fullmatch(addendum) and is_digest(named)):
                raise self.fail("spec_shape", "a spec event's body is {addendum, hash}")
            if self.seq == 0 and addendum != spec.CORE:
                raise self.fail("core_missing", "a log opens with the spec event of the core")
            if addendum == spec.CORE and named != spec.ADDENDA[spec.CORE]:
                raise self.fail("core_mismatch", "the log names another core specification than this reader's")
            if self.addenda.get(addendum, named) != named:
                raise self.fail("addendum_conflict", f"addendum {addendum} was introduced with another hash")
            self.addenda[addendum] = named
            return
        key, public = body.get("key_id"), body.get("public_key")
        try:
            spki = webauthn.b64url_decode(public, webauthn.PUBLIC_KEY_MAX, "public_key")
            webauthn.load_public_key(spki)
        except webauthn.WebAuthnError as error:
            raise self.fail("signer_invalid", str(error)) from None
        label = body.get("label")
        if (key != webauthn.key_id(spki) or body.get("alg") != webauthn.ALG_NAME or not v.is_stamp(body.get("created_at"))
                or not isinstance(label, str) or not 1 <= len(label) <= LABEL_MAX):
            raise self.fail("signer_invalid", "a signer event is {key_id of its key, public_key, label, created_at, "
                                              "alg ES256}")
        known = self.signers.get(key)
        if known is not None and known["public_key"] != public:
            raise self.fail("signer_invalid", "a key id names two public keys")
        self.signers.setdefault(key, {"key_id": key, "public_key": public, "spki": spki, "label": label,
                                      "created_at": body["created_at"], "seq": header["seq"]})

    def _visibility(self, header: dict) -> bool:
        """Once open, always open; a decision opens with a reveal or a kind this reader does not know.
        Whether this event opens its decision, which counts once the whole event holds."""
        uid = header["uid"]
        if uid is None:
            return False
        if uid in self.opened:
            if header["visibility"] != "open":
                raise self.fail("visibility_reverted", "an opened decision's event says closed")
            return False
        if header["visibility"] != "open":
            return False
        if header["kind"] in spec.KINDS and header["kind"] != "reveal":
            raise self.fail("visibility_without_reveal", "a decision opens only with a reveal")
        return True

    def _signature(self, header: dict, body: dict | None) -> None:
        signature = header["signature"]
        if signature is None:
            return
        if signature["alg"] != webauthn.ALG_NAME:
            raise UnknownAlgorithm(signature["alg"])
        signer = self.signers.get(signature["key_id"])
        if signer is None:
            raise self.fail("unknown_signer", "the signature names a key no earlier signer event holds")
        try:
            auth_data = webauthn.b64url_decode(signature["authenticator_data"], webauthn.AUTHENTICATOR_DATA_MAX)
            client_data = webauthn.b64url_decode(signature["client_data_json"], webauthn.CLIENT_DATA_MAX)
            signed = webauthn.b64url_decode(signature["signature"], webauthn.SIGNATURE_MAX)
            webauthn.b64url_decode(signature["credential_id"], webauthn.CREDENTIAL_ID_MAX)
        except webauthn.WebAuthnError as error:
            raise self.fail("signature_invalid", str(error)) from None
        statement = None if body is None else body.get("statement")
        if body is not None and not statements.well_formed(statement):
            raise self.fail("statement_invalid", "a signed event's body holds the statement it signs")
        challenge = None if statement is None else statements.challenge(statement)
        batch = self.assertions.get(signature["signature"])
        if batch is not None and batch != header["batch"]:
            raise self.fail("signature_reused", "a signature of another write is repeated here")
        assertion = (signature["key_id"], auth_data, client_data, signed)
        try:
            if assertion != self._last_assertion:
                self.counts[signature["key_id"]] = webauthn.check_assertion(
                    signer["spki"], auth_data, client_data, signed, challenge=challenge, origin=None,
                    last_count=self.counts.get(signature["key_id"]))
                self._last_assertion = assertion
            elif challenge is not None:
                webauthn.client_data(client_data, kind="webauthn.get", challenge=challenge, origin=None)
        except webauthn.WebAuthnError as error:
            raise self.fail("signature_invalid", f"{error.check}: {error}") from None
        self.assertions[signature["signature"]] = header["batch"]
        if statement is not None:
            self._statement(header, body, statement)

    def _statement(self, header: dict, body: dict, statement: dict) -> None:
        """What a statement says that the log alone can check: the head it names, its kind for this
        event, and this event's item among its items."""
        head = statement["chain_head"]
        if head["seq"] >= header["seq"]:
            raise self.fail("statement_mismatch", "the statement names a head at or after its own event")
        if head["seq"] == 0:
            if head["hash"] != GENESIS:
                raise self.fail("statement_mismatch", "the statement names another empty log")
        elif not matches(head["hash"], self.headers[head["seq"] - 1]):
            raise self.fail("statement_mismatch", "the statement names a head this log does not hold")
        kind = header["kind"]
        allowed = statements.EVENT_STATEMENTS.get(kind)
        if allowed is not None and statement["kind"] not in allowed:
            raise self.fail("statement_mismatch", f"a {kind} event is not signed with a {statement['kind']} statement")
        if kind == "reveal" and statement["kind"] == "answer" and statement.get("reveal") is not True:
            raise self.fail("statement_mismatch", "an answer statement opens a decision only with reveal: true")
        item = body.get("item")
        if kind not in spec.DECISION_KINDS and item is None:
            return
        if not statements.item_well_formed(item):
            raise self.fail("statement_mismatch", "a signed event's body holds its item of the statement")
        encoded = canonical(item)
        if not any(matches(entry, encoded) for entry in statement["items"]):
            raise self.fail("statement_mismatch", "the event's item is not among the statement's items")
        if item["decision_id"] != header["uid"]:
            raise self.fail("statement_mismatch", "the item names another decision")

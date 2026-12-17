"""The tamper-evident hash chain of a decision log, checked event by event.

A line of the log is ``{"header": …, "body": …, "salt": …}``. The header can be shared: it names
the event's place (``seq``), the hash of the header before it (``prev``), its time, kind, decision
(``uid``), whether its body may be shared (``visibility``), the commitment to its body and, for a
signed event, the public signature material. The body and its salt are private until the decision
is opened. ``Verifier.check`` holds each line to docs/decisions-spec/0000-core.md: the chain link,
the header's members (one the core does not define only beside an addendum the event uses), the
body against its commitment, the log events' bodies to exactly the members the core names, the
signers and the origins they sign at, every signature, the statement a signature covers, a signed
event's time and body to exactly what its statement and item sign, a signed challenge used in one
write only, one event per item of a statement in each write, no other event of a signed decision in
its write, and addenda used only after a ``spec`` event introduced them. A write is told by its
events, never by its batch number alone, and the signer, origin and spec events of a write that
breaks off or that the fold does not apply count for nothing; in an export such an event comes without
its body and is not read, and an event that comes without its body and whose signer, signing origin or
addendum is not counted in the file is held to nothing, its signature unchecked and no one's (``held``).
A signer event's and a signature object's ``alg`` are read first: one this reader does not know needs a
newer reader (unknown_algorithm), whatever the other members are. The first failure ends the check;
what comes after a break is not trusted. The fold (``fold.py``) then applies the events, which decides
what opened and what is shared.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from src.decisions import spec
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import (GENESIS, LINE_DEPTH, SALT, TooDeep, UnknownAlgorithm, algorithm_of, canonical,
                                     commits, digest, is_digest, matches, value_nesting)
from src.decisions.trust import UNKNOWN, Trust

HEADER_VERSION = 1
KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")
VISIBILITIES = ("closed", "open")
KEY_ID = re.compile(r"[0-9a-f]{16}")
# A signature object holds nothing its assertion does not sign, beside the key id of its signer: the
# credential id a page posts names the passkey to the route and stays in the daemon's signer file.
SIGNATURE_FIELDS = ("alg", "authenticator_data", "client_data_json", "key_id", "signature")
LABEL_MAX = v.SIGNER_LABEL_MAX
QUALITY = ("confidence", "expected", "review_at")
# The header fields every event has; ``critical`` is optional, and any other field is kept and hashed, on
# an event whose ``uses`` names the addendum that adds it.
HEADER_FIELDS = ("v", "seq", "prev", "at", "kind", "uid", "visibility", "body_commitment", "signature", "uses",
                 "batch", "of")
CORE_HEADER = (*HEADER_FIELDS, "critical")
# The bodies of the log's own events: exactly these members.
SPEC_BODY = ("addendum", "hash")
SIGNER_BODY = ("alg", "created_at", "key_id", "label", "origin", "public_key")
ORIGIN_BODY = ("key_id", "origin", "statement")
# What a signed event of a decision kind the core defines holds beside its statement and item: the members
# its item and statement sign, and ``by``, which is ``ui`` on every signed event that has it. Nothing else,
# whatever ``uses`` says; ``ext`` only when the item repeats it.
SIGNED_BODIES = {"answer": ("option", "text", "by", *QUALITY), "outcome": ("verdict", "note", "links", "by"),
                 "comment": ("text",), "reopen": (), "reveal": ("by", "entries"), "publish": ("by", "through", "entries")}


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
    signer_seen: bool = False  # a signer event comes before it in the chain
    origin: str | None = None  # the origin its assertion was made at, when it is signed
    public_key: bytes | None = None  # the SPKI DER of the signer whose key verified it, when it is signed
    challenge: str | None = None  # the challenge its client data names, when it is signed
    # In an export: why an event that comes without its body is held to nothing (its signer, the origin its signature
    # was made at or an addendum it uses is not counted in the file), else None.
    held: dict | None = None

    @property
    def seq(self) -> int:
        return self.header["seq"]

    @property
    def kind(self) -> str:
        return self.header["kind"]

    @property
    def uid(self) -> str | None:
        return self.header["uid"]

    @property
    def signer(self) -> str | None:
        signature = self.header["signature"]
        return signature["key_id"] if signature is not None else None


def _int(value: object, low: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def written_challenge(signature: dict | None) -> str | None:
    """The challenge a signature's client data names, as written; None for an unsigned event."""
    if not signature:
        return None
    try:
        return webauthn.challenge_of(webauthn.b64url_decode(signature["client_data_json"], webauthn.CLIENT_DATA_MAX))
    except webauthn.WebAuthnError:
        return None


def extra_members(header: dict) -> list[str]:
    """The header members the core does not define, which an addendum the event uses adds."""
    return sorted(name for name in header if name not in CORE_HEADER)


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
    if extra_members(header) and not uses:
        return "a header member the core does not define needs uses naming the addendum that adds it"
    signature = header["signature"]
    if signature is not None and not isinstance(signature, dict):
        return "signature is null or an object"
    kind = header["kind"]
    if kind in spec.LOG_KINDS:
        if uid is not None or header["visibility"] != "open":
            return f"a {kind} event has no uid and is always open"
        if (signature is not None) != (kind in spec.SIGNED_LOG_KINDS):
            return f"a {kind} event is {'always' if kind in spec.SIGNED_LOG_KINDS else 'never'} signed"
    if kind in spec.DECISION_KINDS and uid is None:
        return f"a {kind} event names its decision's uid"
    return None


def same_label(label: object) -> bool:
    """A signer's label as the one-line normaliser leaves it: 1 to 80 characters, no control character."""
    try:
        return isinstance(label, str) and v.signer_label("label", label) == label
    except v.DecisionError:
        return False


class Verifier:
    """Checks a log's lines in order. ``shared`` reads an export, where an event that is not shared has
    no body. ``trust`` is what the reader knows beyond the log: the workspace ids a statement may name."""

    def __init__(self, *, shared: bool = False, trust: Trust = UNKNOWN):
        self.shared = shared
        self.trust = trust
        self.seq = 0
        self.headers: list[bytes] = []  # the canonical bytes of every header, by seq - 1
        self.hashes: list[str] = [GENESIS]  # the sha256 digest of every header, by seq; 0 is the genesis
        self.signers: dict[str, dict] = {}
        self.addenda: dict[str, str] = {}  # the addenda a spec event introduced, with the hash it named
        self.counts: dict[str, int] = {}  # the last signature counter of each signer
        self.challenges: dict[str, tuple[int, dict]] = {}  # each signed challenge: its write and signature
        self.uids: list[str | None] = []  # the uid of every header, by seq - 1
        # In an export: the events that come without their body and are held to nothing, since their signer, the origin
        # their signature was made at or an addendum they use is not counted in the file.
        self.held: list[dict] = []
        self._write: list[Event] = []  # the events of the write being read, while it is not whole
        self._open = False  # a write is being read and is not whole yet
        self._write_id = 0  # the write the line being read belongs to, told by its events, never by its number
        # What the log events of the newest write registered (a signer, an origin, an addendum, a counter), taken
        # back when that write breaks off or does not apply: nothing in a write that does not apply counts.
        self._undo: list = []

    @property
    def head(self) -> dict:
        return {"seq": self.seq, "hash": self.hashes[-1]}

    def knows(self, addendum: str) -> bool:
        """An addendum this reader knows, introduced in this log under the hash this reader pins."""
        return spec.ADDENDA.get(addendum) is not None and self.addenda.get(addendum) == spec.ADDENDA[addendum]

    def fail(self, reason: str, message: str, seq: int | None = None) -> Failure:
        return Failure(self.seq + 1 if seq is None else seq, reason, message)

    def check(self, record: object) -> Event:
        if isinstance(record, TooDeep) or value_nesting(record) > LINE_DEPTH:
            raise self.fail("not_canonical", f"the line's arrays and objects go deeper than {LINE_DEPTH} levels")
        if not isinstance(record, dict) or not isinstance(record.get("header"), dict):
            raise self.fail("line_shape", "the line is not an event: {header, body, salt}")
        if set(record) - {"header", "body", "salt"} or ("body" in record) != ("salt" in record):
            raise self.fail("line_shape", "an event line holds header, and body with salt or neither")
        header, body, salt = record["header"], record.get("body"), record.get("salt")
        # A body that is there is an object with its salt, null included: only a line without both members omits it.
        if "body" in record and (not isinstance(body, dict) or not isinstance(salt, str) or not SALT.fullmatch(salt)):
            raise self.fail("line_shape", "a body is an object and its salt 64 lowercase hexadecimal characters")
        if body is None and not self.shared:
            raise self.fail("body_missing", "the log holds every event's body and salt")
        # The header's version comes before its shape: a later version may shape its header otherwise.
        if not (_int(header.get("v")) and header["v"] == HEADER_VERSION):
            raise self.fail("unknown_version", "the header's v is not 1: a newer reader may know it")
        problem = header_problem(header)
        if problem is not None:
            raise self.fail("header_shape", problem)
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
        # The write the line belongs to comes first: a write it shows broke off takes back what it registered,
        # before this line is held to the signers and addenda that count.
        member = self._join(header)
        uncounted_uses = self._uses(header, body)
        self._signature_object(header["signature"])
        signer_seen = bool(self.signers)
        # In an export, a spec, signer or origin event counts only when its body is there: an exporter shares the
        # bodies of those of writes that applied, and one of a write that did not apply counts for nothing.
        if self.seq == 0 and header["kind"] != "spec":
            raise self.fail("core_missing", "a log opens with the spec event of the core")
        uncounted = self.shared and body is None and header["kind"] in spec.LOG_KINDS
        if not uncounted:
            self._log_event(header, body)
        self._visibility(header)
        held = {"why": "addendum", "uses": uncounted_uses} if uncounted_uses else None
        try:
            origin, spki, written, held = (None, None, None, held) if uncounted else self._signature(header, body, held)
        except UnknownAlgorithm as error:
            raise self.fail("unknown_algorithm", f"the algorithm {error} needs a newer reader") from None
        except ValueError as error:
            raise self.fail("not_canonical", f"the statement holds what canonical JSON cannot carry: {error}") from None
        event = Event(header, body, salt, digest(own), signer_seen, origin, spki, written, held)
        self._track(event, member)
        self.seq = header["seq"]
        self.headers.append(own)
        self.hashes.append(event.hash)
        self.uids.append(header["uid"])
        if held is not None:
            self.held.append({"seq": header["seq"], "kind": header["kind"], "uid": header["uid"], **held})
        return event

    # --- writes ------------------------------------------------------------------------------------

    def _join(self, header: dict) -> bool:
        """Which write the line belongs to: a new one when its seq is its batch, the write being read when
        it continues that one, else a write of its own that broke off at once. A write that is not whole
        when another line begins breaks off, and what its log events registered is taken back. Returns
        whether the line belongs to a write that may still be whole."""
        continues = (self._open and self._write[0].header["batch"] == header["batch"]
                     and self._write[0].header["of"] == header["of"])
        if continues and header["seq"] != header["batch"]:
            return True
        self.break_off()
        self._write_id += 1
        self._undo = []
        if header["seq"] != header["batch"]:
            return False  # it continues no write: a write of its own that broke off
        self._open = True
        return True

    def break_off(self) -> None:
        """The write being read is not whole and never will be: nothing its log events registered counts.
        The fold calls it at the end of the log, whose last write may be torn."""
        if self._open:
            self._open = False
            self._write = []
            self._take_back()

    def settle(self, applied: bool) -> None:
        """The fold's verdict on the newest whole write: when it did not apply (a rule refused one of its
        events), what its log events registered is taken back, as for a write that broke off."""
        if not applied:
            self._take_back()
        self._undo = []

    def _take_back(self) -> None:
        for undo in reversed(self._undo):
            undo()
        self._undo = []

    def _keep(self, undo) -> None:
        self._undo.append(undo)

    def _link(self, header: dict) -> None:
        if self.seq == 0:
            if header["prev"] != GENESIS:
                raise self.fail("prev_mismatch", "the first event's prev is sha256: and 64 zeros")
        elif not matches(header["prev"], self.headers[-1]):
            raise self.fail("prev_mismatch", f"prev is not the hash of event {self.seq}'s header")

    def _uses(self, header: dict, body: dict | None) -> list[str]:
        """Every addendum an event uses was introduced by a spec event that counts. In an export, an event that comes
        without its body and uses one that no counted spec event introduced is held to nothing (its write did not
        apply, so its spec event came without its body): returns those addenda. With its body it fails."""
        missing = [addendum for addendum in header["uses"] if addendum not in self.addenda]
        if missing and not (self.shared and body is None):
            raise self.fail("addendum_not_introduced", f"addendum {missing[0]} is used before a spec event "
                                                       "introduced it")
        return missing

    # --- log events -------------------------------------------------------------------------------

    def _log_event(self, header: dict, body: dict | None) -> None:
        """A spec, signer or origin event, and the core spec event every log opens with."""
        kind = header["kind"]
        if kind not in spec.LOG_KINDS:
            return
        if body is None:  # the log holds every body; an export's log event without one is not read here
            raise self.fail("body_missing", f"a {kind} event is always open and holds its body")
        if kind == "spec":
            self._spec(body)
        elif kind == "signer":
            self._signer(header, body)
        else:
            self._origin(header, body)

    def _spec(self, body: dict) -> None:
        addendum, named = body.get("addendum"), body.get("hash")
        if (set(body) != set(SPEC_BODY) or not isinstance(addendum, str) or not spec.ADDENDUM_ID.fullmatch(addendum)
                or not is_digest(named)):
            raise self.fail("spec_invalid", "a spec event's body is {addendum, hash} and nothing else")
        if self.seq == 0 and addendum != spec.CORE:
            raise self.fail("core_missing", "a log opens with the spec event of the core")
        if addendum == spec.CORE and named != spec.ADDENDA[spec.CORE]:
            raise self.fail("core_mismatch", "the log names another core specification than this reader's")
        if self.addenda.get(addendum, named) != named:
            raise self.fail("addendum_conflict", f"addendum {addendum} was introduced with another hash")
        if addendum not in self.addenda:
            self.addenda[addendum] = named
            self._keep(lambda: self.addenda.pop(addendum, None))

    def _signer(self, header: dict, body: dict) -> None:
        self._known_algorithm(body.get("alg"))  # read first: another algorithm needs a newer reader, whatever else
        key, public = body.get("key_id"), body.get("public_key")
        try:
            spki = webauthn.b64url_decode(public, webauthn.PUBLIC_KEY_MAX, "public_key")
            webauthn.load_public_key(spki)
        except webauthn.WebAuthnError as error:
            raise self.fail("signer_invalid", str(error)) from None
        origin = body.get("origin")
        if (set(body) != set(SIGNER_BODY) or key != webauthn.key_id(spki) or body.get("alg") != webauthn.ALG_NAME
                or not v.is_stamp(body.get("created_at")) or not same_label(body.get("label"))
                or not isinstance(origin, str) or not webauthn.LOCAL_ORIGIN.fullmatch(origin)):
            raise self.fail("signer_invalid", "a signer event is {key_id of its key, public_key, label on one line, "
                                              "created_at, alg ES256, origin http://localhost:<port>} and nothing else")
        if key in self.signers:
            raise self.fail("signer_invalid", "a key has one signer event in a log")
        self.signers[key] = {"key_id": key, "public_key": public, "spki": spki, "label": body["label"],
                             "created_at": body["created_at"], "seq": header["seq"], "origins": [origin]}
        self._keep(lambda: self.signers.pop(key, None))

    def _origin(self, header: dict, body: dict) -> None:
        """An origin event's own fields: the signer it extends, an origin new to it and the statement
        that adds it; its signature is checked with the rest."""
        key, origin, statement = body.get("key_id"), body.get("origin"), body.get("statement")
        if set(body) != set(ORIGIN_BODY):
            raise self.fail("origin_invalid", "an origin event's body is {key_id, origin, statement} and nothing else")
        signer = self.signers.get(key) if isinstance(key, str) else None
        if signer is None:
            raise self.fail("unknown_signer", "an origin event names a key no earlier signer event holds")
        if header["signature"]["key_id"] != key:
            raise self.fail("signer_invalid", "an origin event is signed by the signer it adds the origin to")
        if not isinstance(origin, str) or not webauthn.LOCAL_ORIGIN.fullmatch(origin) or origin in signer["origins"]:
            raise self.fail("signer_invalid", "an origin event adds an origin http://localhost:<port> new to its signer")
        if not (statements.well_formed(statement) and statement["kind"] == statements.ORIGIN
                and statement["key_id"] == key and statement["origin"] == origin):
            raise self.fail("statement_mismatch", "an origin event holds the origin statement it signs")

    # --- visibility and signatures ----------------------------------------------------------------

    def _visibility(self, header: dict) -> None:
        """An event of a decision of a kind the core defines says open only when it is an opening or a
        publish, or is signed. The fold decides whether its decision is open, which the rest needs, and
        an event of a kind this reader does not know that says open on a decision that is not open
        marks it needs_newer_reader there."""
        if header["uid"] is None or header["visibility"] != "open" or header["kind"] not in spec.KINDS:
            return
        if header["kind"] in spec.SHARING_KINDS or header["signature"] is not None:
            return
        raise self.fail("visibility_without_reveal", "an unsigned event other than a reveal or a publish says open")

    def _known_algorithm(self, alg: object) -> None:
        """A signer event's or a signature object's alg, read before its other members: one this reader does not know
        stops the check (unknown_algorithm) whatever the other members are. One that is not text is a malformed
        member, which the rest of the checks name."""
        if isinstance(alg, str) and alg != webauthn.ALG_NAME:
            raise self.fail("unknown_algorithm", f"the signature algorithm {alg[:40]} needs a newer reader")

    def _signature_object(self, signature: object) -> None:
        """A signature object holds nothing its assertion does not sign, beside the key id of its signer:
        exactly key_id, authenticator_data, client_data_json, signature and alg, each text. Its alg is read first."""
        if signature is None:
            return
        self._known_algorithm(signature.get("alg"))
        if set(signature) != set(SIGNATURE_FIELDS) or not all(isinstance(signature[name], str)
                                                               for name in SIGNATURE_FIELDS):
            raise self.fail("signature_invalid", f"a signature object is {{{', '.join(SIGNATURE_FIELDS)}}}, each text, "
                                                 "and nothing else")
        if not KEY_ID.fullmatch(signature["key_id"]):
            raise self.fail("signature_invalid", "signature.key_id is 16 lowercase hexadecimal characters")

    def _signature(self, header: dict, body: dict | None,
                   held: dict | None) -> tuple[str | None, bytes | None, str | None, dict | None]:
        """The assertion of a signed event, the reuse of its challenge and the statement it signs; returns the origin
        it was made at, the signer's public key, the challenge as written and why the event is held to nothing.

        In an export, an event that comes without its body may be of a write that did not apply, whose signer and
        origin events came without their bodies too and count for nothing: one whose signature names a key no counted
        signer event holds, or was made at an origin no counted event recorded for that key (or that ``held`` already
        holds to nothing for an addendum it uses), is held to nothing. Its signature is not checked, but its signature
        object is held to its form all the same (its three byte members base64url within their caps, its client data
        JSON naming a challenge and an origin) and its challenge to its reuse, which spends it as every signed
        challenge is, and it is no one's. A signed event that comes without its body neither moves the signature
        counter of its key nor is held to it, since its write may not have applied; the events that come with their
        bodies are held to it among themselves."""
        signature = header["signature"]
        if signature is None:
            return None, None, None, held
        signer = self.signers.get(signature["key_id"])
        bodiless = self.shared and body is None
        if signer is None and not bodiless:
            raise self.fail("unknown_signer", "the signature names a key no earlier signer event holds")
        try:
            auth_data = webauthn.b64url_decode(signature["authenticator_data"], webauthn.AUTHENTICATOR_DATA_MAX)
            client_data = webauthn.b64url_decode(signature["client_data_json"], webauthn.CLIENT_DATA_MAX)
            signed = webauthn.b64url_decode(signature["signature"], webauthn.SIGNATURE_MAX)
        except webauthn.WebAuthnError as error:
            raise self.fail("signature_invalid", str(error)) from None
        statement = None if body is None else body.get("statement")
        if body is not None and not statements.well_formed(statement):
            raise self.fail("statement_invalid", "a signed event's body holds the statement it signs")
        challenge = None if statement is None else statements.challenge(statement)
        written, made_at = webauthn.challenge_of(client_data), webauthn.origin_of(client_data)
        if written is None or made_at is None:  # held to nothing or not, a signature object names both
            raise self.fail("signature_invalid", "client_data: the client data names no challenge and origin")
        origin_event = header["kind"] == statements.ORIGIN
        if held is None and bodiless:
            if signer is None:
                held = {"why": "signer", "key_id": signature["key_id"]}
            elif not origin_event and made_at not in signer["origins"]:
                held = {"why": "origin", "key_id": signature["key_id"], "origin": made_at}
        known = self.challenges.get(written)
        if known is not None:
            # A write is told by its events: once it is whole or has broken off, its challenges are spent.
            if known[0] != self._write_id:
                raise self.fail("signature_reused", "a challenge signed for another write is repeated here")
            if known[1] != signature:
                raise self.fail("signature_reused", "the events of one write signed with one touch carry one signature")
        if held is not None:
            if known is None:
                self.challenges[written] = (self._write_id, dict(signature))
            return made_at, None, written, held
        # An origin event is made at the origin it adds; every other assertion at an origin recorded for
        # its signer before it.
        allowed = (body["origin"],) if origin_event else tuple(signer["origins"])
        key = signature["key_id"]
        try:
            if known is None:
                # An origin event is written into a log when its signer first signs there at that origin,
                # long after it was signed: its counter is not compared with the log's. Nor is that of an event of an
                # export that comes without its body.
                held_to_count = not origin_event and not bodiless
                last = self.counts.get(key) if held_to_count else None
                count = webauthn.check_assertion(signer["spki"], auth_data, client_data, signed, challenge=challenge,
                                                 origin=allowed, last_count=last)
                if held_to_count:
                    self._count(key, count)
            else:
                webauthn.client_data(client_data, kind="webauthn.get", challenge=challenge, origin=allowed)
        except webauthn.WebAuthnError as error:
            raise self.fail("signature_invalid", f"{error.check}: {error}") from None
        if known is None:
            self.challenges[written] = (self._write_id, dict(signature))
            if origin_event:  # an origin event of a write that does not apply may be written again
                self._keep(lambda: self.challenges.pop(written, None))
        if statement is not None:
            self._statement(header, body, statement)
        if origin_event:
            signer["origins"].append(body["origin"])
            self._keep(lambda: signer["origins"].remove(body["origin"]))
        return made_at, signer["spki"], written, None

    def _count(self, key: str, count: int) -> None:
        missing = object()
        before = self.counts.get(key, missing)
        self.counts[key] = count
        self._keep(lambda: self.counts.pop(key, None) if before is missing else self.counts.__setitem__(key, before))

    def _statement(self, header: dict, body: dict, statement: dict) -> None:
        """What a statement says that the log alone can check: its kind for this event, the head and
        the workspace it names, the event's time, this event's item among its items, and that the
        event's body holds what the item signs and nothing else."""
        kind = header["kind"]
        allowed = statements.EVENT_STATEMENTS.get(kind)
        if allowed is not None and statement["kind"] not in allowed:
            raise self.fail("statement_mismatch", f"a {kind} event is not signed with a {statement['kind']} statement")
        if kind == statements.ORIGIN:
            # Held to its body with the origin event's fields, and to its statement's time as every signed event is:
            # a writer copies it into a log long after it was signed, with the time of the statement that added it.
            if header["at"] != statement["at"]:
                raise self.fail("statement_mismatch", "a signed event's time is not its statement's")
            return
        if statement["kind"] == statements.ORIGIN:
            raise self.fail("statement_mismatch", "an origin statement signs an origin event only")
        head = statement["chain_head"]
        if head["seq"] >= header["seq"]:
            raise self.fail("statement_mismatch", "the statement names a head at or after its own event")
        if head["seq"] == 0:
            if head["hash"] != GENESIS:
                raise self.fail("statement_mismatch", "the statement names another empty log")
        elif not matches(head["hash"], self.headers[head["seq"] - 1]):
            raise self.fail("statement_mismatch", "the statement names a head this log does not hold")
        if kind == "reveal" and statement["kind"] == "answer" and statement.get("reveal") is not True:
            raise self.fail("statement_mismatch", "an answer statement opens a decision only with reveal: true")
        if kind == "publish" and statement["kind"] == "answer" and statement.get("publish") is not True:
            raise self.fail("statement_mismatch", "an answer statement publishes a decision's entries only with "
                                                  "publish: true")
        # Like every digest, under the algorithm it names.
        if self.trust.workspaces and not any(matches(statement["workspace"], identity.encode("utf-8"))
                                             for identity in self.trust.workspaces):
            raise self.fail("statement_mismatch", "the statement was signed for another workspace")
        # A signed event's time is its statement's: the header's at is not signed, the statement's is.
        if header["at"] != statement["at"]:
            raise self.fail("statement_mismatch", "a signed event's time is not its statement's")
        if header["uid"] is None:
            return  # a signed event of the log itself, of a kind this reader does not know
        item = body.get("item")
        if not statements.item_well_formed(item):
            raise self.fail("statement_mismatch", "a signed event's body holds its item of the statement")
        if not statements.item_closed(item, statement):
            raise self.fail("statement_invalid", "an item holds a member its statement's kind does not sign")
        encoded = canonical(item)
        if not any(matches(entry, encoded) for entry in statement["items"]):
            raise self.fail("statement_mismatch", "the event's item is not among the statement's items")
        if item["decision_id"] != header["uid"]:
            raise self.fail("statement_mismatch", "the item names another decision")
        payload = statements.PAYLOADS.get(kind)
        if payload is not None:
            name, members = payload
            if item.get(name) != {member: body.get(member) for member in members}:
                raise self.fail("statement_mismatch", f"the event records another {name} than its statement signs")
        if kind == "answer":
            signed = {name: statement[name] for name in QUALITY if name in statement}
            given = {name: body[name] for name in QUALITY if name in body}
            if signed != given:
                raise self.fail("statement_mismatch", "the answer records another confidence, expectation or review "
                                                      "date than it signs")
        self._signed_body(kind, body, item)

    def _signed_body(self, kind: str, body: dict, item: dict) -> None:
        """A signed event of a kind the core defines holds its statement, its item and the members the
        item signs, and nothing else, whatever ``uses`` says: no ``ext`` unless the item repeats it."""
        members = SIGNED_BODIES.get(kind)
        if members is None:
            return  # a kind this reader does not know: never shared, and its members are not the core's
        extra = set(body) - {"statement", "item", *members}
        if item.get("ext") != body.get("ext"):  # absent from both, or the same in both: the body shows what is signed
            raise self.fail("statement_mismatch", f"a signed {kind} records another ext than its item signs")
        extra.discard("ext")
        if extra:
            raise self.fail("statement_mismatch", f"a signed {kind} holds a member its statement does not sign")
        if "by" in members and body.get("by") != "ui":
            raise self.fail("statement_mismatch", f"a signed {kind} is the web UI's own, by: ui")

    def _since_head(self, group: list[Event], signed: set) -> None:
        """Between the head a statement names and the first event signed with it, the log holds no event of
        a decision that statement signs: what the owner saw is what the decision was when the owner signed."""
        statement = next((event.body.get("statement") for event in group if event.body is not None), None)
        if not isinstance(statement, dict) or statement.get("kind") == statements.ORIGIN or not signed:
            return  # every body of it withheld in an export, or an origin statement, which signs no decision
        first = min(event.seq for event in group)
        for seq in range(statement["chain_head"]["seq"] + 1, first):
            if self.uids[seq - 1] in signed:
                raise self.fail("statement_mismatch", f"event {seq}, of a decision this statement signs, stands between "
                                                      "the head the statement names and the first event signed with it",
                                 first)

    def _track(self, event: Event, member: bool) -> None:
        """Gather the events of a write; a whole one is held to the statements it carries. A line that
        continues no write broke off at once: nothing it registered counts."""
        if not member:
            self._take_back()
            return
        self._write.append(event)
        if len(self._write) == event.header["of"]:
            events, self._write, self._open = self._write, [], False
            self._whole_write(events)

    def _whole_write(self, events: list[Event]) -> None:
        """In one write, the only events of a decision that a statement of that write signs are the
        events signed with that statement; between the head a statement names and the first event
        signed with it, the log holds no event of a decision it signs; and the events signed with one
        statement of a kind this reader knows are one per item of it: an answer, an outcome, an opening,
        a publish, a comment or a reopening each, or an answer and its opening for an answer signed with
        reveal: true; an origin statement signs one origin event. The decisions a statement signs are
        the uids of the events signed with it, which the headers show, and its head is in the body of
        any one of them: none of these rules needs a fold, so an export is held to them too."""
        groups: dict[str, list[Event]] = {}
        for event in events:
            if event.header["signature"] is not None:
                groups.setdefault(event.challenge, []).append(event)
        for challenge, group in groups.items():
            signed = {event.uid for event in group if event.uid is not None}
            for event in events:
                if event.uid in signed and event.challenge != challenge:
                    raise self.fail("statement_mismatch", "a write holds an event of a signed decision that its "
                                                          "statement does not sign", event.seq)
            self._since_head(group, signed)
        for group in groups.values():
            statement = next((event.body.get("statement") for event in group if event.body is not None), None)
            if not isinstance(statement, dict):
                continue  # every event of it is closed in an export: the headers alone are counted below
            if statement["kind"] == statements.ORIGIN:
                if len(group) != 1:
                    raise self.fail("statement_mismatch", "an origin statement signs one origin event")
                continue
            per_item = statements.write_events(statement)
            if per_item is None:
                continue
            items = statement["items"]
            if sorted(event.kind for event in group) != sorted(list(per_item) * len(items)):
                raise self.fail("statement_mismatch", f"a write signed with a {statement['kind']} statement holds "
                                                      f"{' and '.join(per_item)} once for each of its items")
            seen = set()
            for event in group:
                if event.body is None:
                    continue
                encoded = canonical(event.body["item"])
                place = (next(index for index, entry in enumerate(items) if matches(entry, encoded)), event.kind)
                if place in seen:
                    raise self.fail("statement_mismatch", "a write holds two events for one item of a statement")
                seen.add(place)

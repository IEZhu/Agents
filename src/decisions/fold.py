"""The queue's state, folded from its verified events on every read, and the views the readers take of it.

Every line is first held to the chain (``chain.Verifier``): its link to the header before it, its
body against its commitment, its signature and the statement the signature covers. The first line
that fails ends the fold: the state is what the events before it made, and ``integrity`` names the
failing seq, so reads still work while writes are refused (``store.py``). A line the reader cannot
check for a reason of its own is a failure at its seq too, never an exception, and the events of its
write that applied before it are taken back.

The events of one write share ``batch`` (the seq of the first) and ``of`` (how many): a batch applies
whole or not at all, so a write torn part-way applies none of its events. An event the writers would
refuse (a field no normaliser leaves as it is, a transition the rules forbid, an unsigned action of
the user once the log holds a signer event, a reopening of a signed answer by another key) is not
applied and neither is its batch; ``apply_event`` holds the writer and the fold to the same rules. A
signed event whose statement does not match the decision it was signed for (its key, its revision,
its question, the entries it names, as the decision was just before the first event of the write
signed with that statement) is not refused but a failure of the log, as a broken link is.

The folded state is the same for every reader of a log: a decision is open once a reveal of it applied,
whoever signed it, never from a header alone. What a reader shares depends on what it knows beyond the
log (``trust.py``): a reader that knows the enrolled passkey shares an applied event of an open
decision when an applied reveal or publish signed by that passkey names the event's header hash, signs
it with the same statement or is that event, or when the event is itself signed by that passkey, says
open and follows such a reveal or publish. An opening or a publish the enrolled passkey did not sign
shares nothing, and so does one this reader cannot show whole; a reader that knows no enrolled passkey
shares no decision's body. An event of a kind this reader does not know changes nothing; one that says
open on a decision that is not open, or one that is ``critical`` and relies on an addendum this reader
lacks, marks its decision ``needs_newer_reader``, whose bodies are then shared by no export of this
version. Only an ask every reader applies creates a decision: a critical event, or one of a kind this
reader does not know, that names a decision no earlier applied event created does not apply
(unknown_decision), so every reader holds every decision's key. Nothing in a write that does not apply
has any effect: its critical events mark nothing, and the verifier takes back the signer, origin and
spec events it held (``chain.Verifier.settle``).

A reader of an export (``shared``) applies nothing. It computes what the export may share from the
headers and the signed statements alone (``vouched``), holds a signed event that comes without its body
to no statement, holds to nothing an event without its body whose signer, signing origin or addendum the
file does not count (``held``: of a write that did not apply, whose log events came without their bodies),
names a body of a decision only a newer reader can vouch for (``newer_bodies``) instead of reading it as an
edit, and holds every shared signed item to the wording the file shows: when the events of its decision
before it that come with their bodies are as many as its revision and fold to its key and wording, an event
without a body there is one it does not count (``uncounted``); otherwise such an event is named
(``unshown``) and fails the file unless accepted, and with none the shared asks are folded and held to the
item (``_held_to_the_file``). So the writes of a log that did not apply, torn or refused, never make its
export fail its reader.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
import json
from typing import Callable, Iterable

from src.decisions import chain
from src.decisions import spec
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import GENESIS, UnknownAlgorithm, algorithm_of, canonical, is_digest, matches
from src.decisions.trust import UNKNOWN, Trust

ANSWER_BY = ("ui", "chat")
OUTCOME_BY = ("ui", "agent")
LIVE = ("open", "deferred")
GOOD_VERDICTS = ("better", "as_expected")
# The body fields of each kind; a field an addendum the reader lacks adds is let through.
BODY_FIELDS = {
    "ask": {"key", "fields", "ext"},
    "withdraw": {"reason", "ext"},
    "answer": {"option", "text", "by", "quote", "recorded_by", "confidence", "expected", "review_at", "statement",
               "item", "ext"},
    "defer": {"until"},
    "comment": {"text", "statement", "item"},
    "reopen": {"statement", "item"},
    "outcome": {"verdict", "note", "links", "by", "agent", "statement", "item", "ext"},
    "reveal": {"by", "entries", "statement", "item"},
    "publish": {"by", "through", "entries", "statement", "item"},
}
# The kinds a passkey signs; the others never carry a signature.
SIGNED_KINDS = ("answer", "outcome", "reveal", "publish", "comment", "reopen")
QUALITY = ("confidence", "expected", "review_at")
# Why an event of a write that applied changed nothing.
PASSED_UNKNOWN = "unknown_kind"
PASSED_NEWER = "needs_newer_reader"


class Refused(ValueError):
    """An event the writers would not write: it is not applied, and neither is its batch."""

    def __init__(self, message: str, code: str = "refused"):
        super().__init__(message)
        self.code = code


@dataclass
class Decision:
    """One decision as its applied events left it. ``fields``, ``answer`` and ``ext`` are replaced,
    never changed in place, and ``comments``, ``outcomes``, ``history``, ``entries`` and ``shared`` only
    grow, each by a new value: what ``_snapshot`` relies on."""

    key: str
    id: str
    fields: dict
    created_at: str
    status: str = "open"
    revision: int = 0
    updated_at: str = ""
    answer: dict | None = None
    deferred_until: str | None = None
    opened_at: str | None = None
    opening: dict | None = None  # the applied reveal: at, seq, signer, signer_enrolled
    ext: dict = field(default_factory=dict)
    comments: list = field(default_factory=list)
    outcomes: list = field(default_factory=list)
    history: list = field(default_factory=list)
    entries: tuple = ()  # (seq, header hash) of every event of it in a write that applied, any kind, in seq order
    private: frozenset = frozenset()  # the seqs of the entries this reader cannot show whole, never shared
    shared: frozenset = frozenset()  # the seqs of the entries this reader shares
    published: bool = False  # an applied reveal or publish signed by the enrolled passkey that this reader shows whole
    pending_keys: tuple = ()  # keys its applied asks named before a decision had them


@dataclass
class Folded:
    """What a fold found: the decisions by id in creation order, the key of each, the chain's head and
    integrity, the log's signers and addenda, the events that applied and those that did not, and
    what the reader knew beyond the log (``trust``)."""

    decisions: dict[str, Decision] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    head: dict = field(default_factory=lambda: {"seq": 0, "hash": GENESIS})
    integrity: dict = field(default_factory=lambda: {"ok": True})
    signers: dict[str, dict] = field(default_factory=dict)
    addenda: dict[str, str] = field(default_factory=dict)
    opened: dict[str, int] = field(default_factory=dict)  # each open decision and the seq of its reveal
    newer: set = field(default_factory=set)  # decisions this reader cannot read whole
    needs_newer_reader: bool = False  # a critical log event of an unknown addendum
    unknown: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # the writes that did not apply: seq, reason, events
    applied: set = field(default_factory=set)  # the seq of every event of a write that applied
    not_applied: dict = field(default_factory=dict)  # the seq of every event of a write that did not, and why
    passed: dict = field(default_factory=dict)  # events of writes that applied that changed nothing here, and why
    dropped: list = field(default_factory=list)  # the events of writes that did not apply: seq, kind, reason
    vouching: list = field(default_factory=list)  # what an export shares that no owner's opening covers, so far
    signed_by: dict = field(default_factory=dict)  # how many verified events each key id signed
    newer_events: list = field(default_factory=list)  # the critical events of an addendum it lacks
    withheld: list = field(default_factory=list)  # in an export: the events it may share, without their body
    newer_bodies: list = field(default_factory=list)  # in an export: bodies a newer reader vouches for, not this one
    # In an export: events without a body before a shared signed item that the file does not show, each once with the
    # first of the signed items after it (``signed``) and how many others there are (``more``).
    unshown: list = field(default_factory=list)
    # In an export: events without a body that the shared signed items after them do not count (their revision counts
    # exactly the events of its decision before them that come with their bodies), of writes that did not apply, each
    # once, as ``unshown`` holds its own.
    uncounted: list = field(default_factory=list)
    held: list = field(default_factory=list)  # in an export: events without a body whose signer, origin or addendum
    # is not counted in the file, held to nothing
    header_bytes: list = field(default_factory=list)  # the canonical bytes of every verified header, by seq - 1
    events: list = field(default_factory=list)  # every verified event, when the fold keeps them
    hashes: list = field(default_factory=lambda: [GENESIS])  # the hash of every verified header, by seq
    trust: Trust = UNKNOWN
    _led_to: dict | None = None

    @property
    def ok(self) -> bool:
        return bool(self.integrity.get("ok"))

    def get(self, key: str) -> Decision | None:
        uid = self.keys.get(key)
        return None if uid is None else self.decisions.get(uid)

    def visibility(self, decision: Decision) -> str:
        return "open" if decision.id in self.opened else "closed"

    def resolve(self, reference: dict) -> str:
        """The key a stored reference names: the key of the decision it names by id, or its own key."""
        if "id" in reference:
            found = self.decisions.get(reference["id"])
            return found.key if found is not None else reference["id"]
        return reference["key"]

    def references(self, decision: Decision, name: str) -> list[str]:
        return [self.resolve(reference) for reference in decision.fields[name]]

    def led_to(self, key: str) -> list[str]:
        """The keys of the decisions that follow from ``key``, in creation order."""
        if self._led_to is None:
            index: dict[str, list[str]] = {}
            for decision in self.decisions.values():
                for parent in self.references(decision, "follows_from"):
                    index.setdefault(parent, []).append(decision.key)
            self._led_to = index
        return list(self._led_to.get(key, []))

    def shared(self, event: chain.Event) -> bool:
        """Whether an export shares the event's body: a log event of a kind this reader knows of a write that
        applied (one of a write that did not apply counts for nothing, and a reader of the export counts a log
        event only with its body), and an applied event of an open decision that this reader shares
        (``Decision.shared``): one an applied reveal or publish signed by the enrolled passkey names, signs with
        its own statement or is, or one that passkey signed and that says open after such a reveal or publish."""
        if event.uid is None:
            return event.kind in spec.LOG_KINDS and event.seq in self.applied
        decision = self.decisions.get(event.uid)
        if decision is None or event.uid not in self.opened or event.uid in self.newer:
            return False
        return event.seq in self.applied and event.seq in decision.shared

    def unpublished(self, decision: Decision) -> int:
        """How many entries of an open decision this reader could share and does not yet: what a publish
        with the enrolled passkey would add. An entry it cannot show whole is never shared by it."""
        if decision.id not in self.opened:
            return 0
        return sum(1 for seq, _ in decision.entries if seq not in decision.shared and seq not in decision.private)

    def holds(self, head: dict) -> bool:
        """Whether the verified chain holds ``head``: the header at its seq has its hash."""
        seq = head.get("seq")
        return isinstance(seq, int) and 0 <= seq < len(self.hashes) and self.hashes[seq] == head.get("hash")

    def hash_at(self, seq: int) -> str | None:
        """The sha256 digest of the verified header at ``seq``, or None when the chain is shorter."""
        return self.hashes[seq] if 0 <= seq < len(self.hashes) else None


def addendum_known(state: Folded, addendum: str) -> bool:
    """An addendum this reader knows, introduced in this log under the hash this reader pins."""
    return spec.ADDENDA.get(addendum) is not None and state.addenda.get(addendum) == spec.ADDENDA[addendum]


def start_of(state: Folded, uid: str | None) -> tuple[int, dict, tuple] | None:
    """A decision's revision, fields and applied entries just before the first event of a write signed
    with one statement (or, unsigned, before the write's first unsigned event of it): what a statement
    names, and what an opening or a publish names its entries from."""
    if uid is None:
        return None
    found = state.decisions.get(uid)
    return (found.revision, found.fields, found.entries) if found else (0, dict(v.DEFAULTS), ())


def due(decision: Decision, now: float) -> bool:
    """A deferred decision whose time has come: it is listed with the open ones."""
    return (decision.status == "deferred" and decision.deferred_until is not None
            and v.seconds(decision.deferred_until) <= now)


def review_due(decision: Decision, now: float) -> bool:
    """An answered decision whose review date has come with no outcome recorded since that date."""
    answer = decision.answer
    if decision.status != "answered" or answer is None or not answer.get("review_at"):
        return False
    start = v.review_seconds(answer["review_at"])
    return start <= now and not any(v.seconds(item["at"]) >= start for item in decision.outcomes)


# --- the rules of each event ------------------------------------------------------------------------


def _same(normalise: Callable, value: object) -> bool:
    """Whether ``value`` is already what ``normalise`` makes of it."""
    try:
        return normalise(value) == value
    except (TypeError, ValueError):
        return False


def _require(condition: bool, message: str, code: str = "refused") -> None:
    if not condition:
        raise Refused(message, code)


def _require_live(decision: Decision, what: str) -> None:
    if decision.status not in LIVE:
        raise v.refuse("decision_closed", f"{what}: the decision is {decision.status}")


def _enrolled(state: Folded, event: chain.Event) -> bool | None:
    """Whether the event is signed by the enrolled passkey (its whole public key) at an origin it signs
    at; None when the reader does not know the enrolled passkeys."""
    return state.trust.signed_by_enrolled(event.signer, event.origin, event.public_key)


def _signed_item(event: chain.Event, decision: Decision, start: tuple[int, dict, tuple]) -> str:
    """A signed event's item against the decision it was signed for: its key, the revision and the
    content just before the first event of the write signed with its statement. A mismatch is a
    failure of the log; what the event records against its item is checked with the chain, whether
    the event applies or not."""
    item = event.body["item"]
    revision, fields, _ = start
    if (item["key"] != decision.key or item["revision"] != revision
            or not matches(item["content_hash"], canonical(v.content(fields)))):
        raise chain.Failure(event.seq, "statement_mismatch", "the statement was signed for another revision or "
                                                             "content of this decision")
    return event.header["signature"]["key_id"]


def _statement_first(state: Folded, event: chain.Event, start) -> None:
    """A signed event's statement is held to its decision before any rule may refuse the event: one that does
    not match the decision it was signed for (its key, revision and question, and an opening's or a publish's
    entries, as the decision was just before the first event of the write signed with it) fails the log,
    whatever else its write does."""
    decision = state.decisions.get(event.uid)
    if decision is None:
        raise chain.Failure(event.seq, "statement_mismatch", "the statement names a decision this log does not hold")
    start = start or (decision.revision, decision.fields, decision.entries)
    _signed_item(event, decision, start)
    entries = event.body.get("entries")
    if event.kind not in spec.SHARING_KINDS or not _entry_list(entries):
        return
    seqs = _places(state, event, start[2], entries)
    if event.kind == "reveal":
        _named(event, _in_order(seqs), "a reveal names entries of its decision before its write, in seq order, "
                                       "each once")
    else:
        _named(event, bool(seqs) and _in_order(seqs) and seqs[-1] == event.body.get("through"),
               "a publish names entries of its decision before its write, in seq order, each once, the last at "
               "through")


def _named(event: chain.Event, condition: bool, message: str) -> None:
    """An opening's or a publish's entries: a signed one that names others than the decision's is a
    failure of the log, as its revision would be; an unsigned one is refused."""
    if condition:
        return
    if event.header["signature"] is not None:
        raise chain.Failure(event.seq, "statement_mismatch", f"the statement was signed for other entries: {message}")
    raise Refused(message)


def _signature(event: chain.Event, decision: Decision, start, *, allowed: bool) -> str | None:
    body = event.body
    if event.header["signature"] is None:
        _require("statement" not in body and "item" not in body, "an unsigned event carries no statement")
        return None
    _require(allowed, f"a {event.kind} of this kind is never signed")
    return _signed_item(event, decision, start)


def _needs_signature(event: chain.Event, decision: Decision) -> bool:
    """The user's actions a log signs once it holds a signer event: an answer, an outcome, an opening
    and a publish from the web UI, a comment, and a reopening of a signed answer."""
    kind, body = event.kind, event.body
    if kind in ("answer", "outcome", "reveal", "publish"):
        return body.get("by") == "ui"
    if kind == "comment":
        return True
    if kind == "reopen":
        return decision.answer is not None and decision.answer.get("signer") is not None
    return False


def _ext(body: dict) -> dict | None:
    if "ext" not in body:
        return None
    _require(_same(lambda value: v.ext("ext", value), body["ext"]), "ext is not an ext object")
    return body["ext"]


def _references_known(state: Folded, given: dict) -> None:
    """A reference by id names a decision an earlier event made; one by key names a key no earlier
    event gave a decision, so a key a decision has is never written into another's body."""
    for name in v.REFERENCE_FIELDS:
        for reference in given.get(name, []):
            if "key" in reference:
                _require(reference["key"] not in state.keys,
                         f"{name} names by its key a decision an earlier event made", "reference_invalid")
            else:
                _require(reference["id"] in state.decisions, f"{name} names a decision by an id no earlier event made",
                         "reference_invalid")


def _asked(state: Folded, given: dict) -> dict:
    """What an ask set, as the history shows it: each field's own value, and the decisions it names by
    their keys, so an opening's dialog can draw an earlier wording before it shares it."""
    return {name: ([state.resolve(reference) for reference in value] if name in v.REFERENCE_FIELDS else value)
            for name, value in sorted(given.items())}


def _ask(state: Folded, event: chain.Event) -> tuple[Decision, dict]:
    body, uid, at = event.body, event.uid, event.header["at"]
    key, given = body.get("key"), body.get("fields")
    _require(_same(lambda value: v.key("key", value), key), "an ask names its decision's key")
    _require(isinstance(given, dict) and set(given) <= set(v.FIELDS)
             and all(_same(lambda value, name=name: v.STORED_NORMALISERS[name]("fields", value), given[name])
                     for name in given),
             "an ask's fields are the question fields, each as its normaliser leaves it")
    _require(event.header["signature"] is None, "an ask is never signed")
    _references_known(state, given)
    pending = {reference["key"] for name in v.REFERENCE_FIELDS for reference in given.get(name, [])
               if "key" in reference}
    entry = {"set": sorted(given), "fields": _asked(state, given), "pending_keys": sorted(pending)}
    decision = state.decisions.get(uid)
    if decision is None:
        _require(key not in state.keys, "the key belongs to another decision")
        if "title" not in given or "question" not in given:
            raise v.refuse("invalid_request", "a new decision needs a title and a question")
        fields = {**v.DEFAULTS, **given}
        v.check_decision("ask", key, fields, uid)
        decision = Decision(key=key, id=uid, fields=fields, created_at=at, pending_keys=tuple(sorted(pending)))
        state.decisions[uid] = decision
        state.keys[key] = uid
        return decision, {**entry, "created": True}
    _require(decision.key == key, "an ask names its decision's own key")
    _require_live(decision, "ask")
    fields = {**decision.fields, **given}
    v.check_decision("ask", key, fields, uid)
    _require(fields != decision.fields or "ext" in body, "an ask that changes nothing is never written")
    decision.fields = fields
    decision.pending_keys = tuple(sorted(set(decision.pending_keys) | pending))
    return decision, {**entry, "created": False}


def _answer(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    body, at = event.body, event.header["at"]
    by = body.get("by")
    _require(by in ANSWER_BY, "an answer is by ui or chat")
    chat = by == "chat"
    parts = {name: body[name] for name in ("option", "text", "quote", "recorded_by") if name in body}
    _require(_same(lambda value: v.answer_parts("answer", value, chat=chat), parts),
             "an answer's option and text, and from the chat its quote and who recorded it")
    quality = {name: body[name] for name in QUALITY if name in body}
    _require(not (chat and quality), "an answer from the chat carries no confidence, expectation or review date")
    _require(_same(lambda value: v.quality("answer", value), quality), "an answer's confidence, expectation "
                                                                       "and review date as their normalisers leave them")
    _require("review_at" not in quality or v.review_in_range(quality["review_at"], at),
             "a review date is after the answer and at most two years ahead")
    signer = _signature(event, decision, start, allowed=not chat)
    _require_live(decision, "answer")
    option = parts["option"]
    if option is not None and option not in {item["key"] for item in decision.fields["options"]}:
        raise v.refuse("unknown_option", "answer.option names no option of this decision")
    recommended = decision.fields["recommended"]
    answer = {"option": option, "text": parts["text"], "by": by, "at": at, "signer": signer,
              "signer_enrolled": _enrolled(state, event),
              "followed_recommendation": None if recommended is None else option == recommended, **quality}
    if chat:
        answer.update(quote=parts["quote"], recorded_by=parts["recorded_by"])
    decision.status, decision.answer, decision.deferred_until = "answered", answer, None
    return {name: value for name, value in answer.items()
            if name not in ("at", "followed_recommendation", "signer_enrolled")}


def _outcome(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    body, at = event.body, event.header["at"]
    by = body.get("by")
    _require(by in OUTCOME_BY, "an outcome is by ui or agent")
    parts = {name: body.get(name) for name in ("verdict", "note", "links")}
    _require(_same(lambda value: v.outcome_parts("outcome", value), parts), "an outcome's verdict, note and links")
    if by == "agent":
        _require(_same(lambda value: v.line("agent", value, v.AGENT_MAX, required=True), body.get("agent")),
                 "an agent's outcome names the agent")
    else:
        _require("agent" not in body, "the user's outcome names no agent")
    signer = _signature(event, decision, start, allowed=by == "ui")
    if decision.status != "answered":
        raise v.refuse("invalid_transition", f"outcome: the decision is {decision.status}, not answered")
    outcome = {**parts, "by": by, "at": at, "signer": signer, "signer_enrolled": _enrolled(state, event)}
    if by == "agent":
        outcome["agent"] = body["agent"]
    decision.outcomes = [*decision.outcomes, outcome]
    return {name: value for name, value in outcome.items() if name not in ("at", "signer_enrolled")}


def _entry_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and is_digest(item) for item in value)


def names(state: Folded, named: str, seq: int, sha256: str) -> bool:
    """Whether the digest ``named`` names the header at ``seq`` (whose sha256 digest is ``sha256``), under the
    algorithm it names: UnknownAlgorithm for one this reader cannot compute."""
    if named == sha256:
        return True
    return algorithm_of(named) != "sha256" and matches(named, state.header_bytes[seq - 1])


def _places(state: Folded, event: chain.Event, entries: tuple, named: list[str]) -> list[int | None]:
    """The seq of each entry ``named`` names among the decision's ``entries``, None for one it does not; a
    digest under an algorithm this reader cannot compute stops the check, as everywhere."""
    places = {digest: seq for seq, digest in entries}
    found = []
    try:
        for item in named:
            seq = places.get(item)
            if seq is None:
                seq = next((one for one, sha256 in entries if names(state, item, one, sha256)), None)
            found.append(seq)
    except UnknownAlgorithm as error:
        raise chain.Failure(event.seq, "unknown_algorithm", f"the algorithm {error} needs a newer reader") from None
    return found


def _in_order(seqs: list[int | None]) -> bool:
    """Entries of the decision, in seq order, each once."""
    return None not in seqs and seqs == sorted(set(seqs))


def _reveal(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    """An opening, whoever signed it: it names, by their header hashes in seq order, entries of the
    decision before its write, which is what it shares when the enrolled passkey signed it; naming fewer
    shares less. A writer names those it showed the signer whole."""
    body = event.body
    _require(body.get("by") == "ui", "only the user opens a decision")
    _require(event.header["visibility"] == "open", "a reveal's own header is open")
    _require(_entry_list(body.get("entries")), "a reveal names the entries it shares by their header hashes")
    if decision.id in state.opened:
        raise v.refuse("already_open", "reveal: the decision is open already, and opening is once")
    signer = _signature(event, decision, start, allowed=True)
    _named(event, _in_order(_places(state, event, start[2], body["entries"])),
           "a reveal names entries of its decision before its write, in seq order, each once")
    at = event.header["at"]
    state.opened[decision.id] = event.seq
    decision.opened_at = at
    decision.opening = {"at": at, "seq": event.seq, "signer": signer, "signer_enrolled": _enrolled(state, event)}
    return {"entries": len(body["entries"])}


def _publish(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    """A publish of an open decision, whoever signed it: it names, by their header hashes in seq order,
    applied entries of the decision before its write, the last of them at ``through``."""
    body = event.body
    _require(body.get("by") == "ui", "only the user publishes a decision's entries")
    _require(event.header["visibility"] == "open", "a publish's own header is open")
    _require(_entry_list(body.get("entries")) and body["entries"], "a publish names the entries it shares by their "
                                                                   "header hashes")
    if decision.id not in state.opened:
        raise v.refuse("invalid_transition", "publish: the decision is closed; open it first")
    through = body.get("through")
    _require(isinstance(through, int) and not isinstance(through, bool), "a publish's through is a seq")
    signer = _signature(event, decision, start, allowed=True)
    seqs = _places(state, event, start[2], body["entries"])
    _named(event, _in_order(seqs) and seqs[-1] == through,
           "a publish names entries of its decision before its write, in seq order, each once, the last at through")
    return {"through": through, "entries": len(seqs)}


def _reopen(event: chain.Event, decision: Decision, start) -> dict:
    """A reopening takes the answer away; one of a signed answer is signed by the key that signed it,
    which every reader of the log can check."""
    if decision.status != "answered":
        raise v.refuse("invalid_transition", f"reopen: the decision is {decision.status}, not answered")
    signer = _signature(event, decision, start, allowed=True)
    answered_by = decision.answer.get("signer") if decision.answer else None
    _require(answered_by is None or signer == answered_by,
             "a reopening of a signed answer is signed by the key that signed the answer", "signer_mismatch")
    return {"signer": signer}


def apply_event(state: Folded, event: chain.Event, start: tuple[int, dict, tuple] | None = None) -> str | None:
    """Apply one verified event, or raise before changing anything: Refused or a DecisionError (the
    writers' code) for an event the writers would refuse, chain.Failure for a statement that does not
    match. ``start`` is the decision's revision, fields and entries just before the first event of the
    write signed with this event's statement (unsigned: its first unsigned event of the decision).
    Returns why an event changed nothing (a kind this reader does not know, or a critical event it
    cannot read), else None."""
    header, body = event.header, event.body
    kind, at = header["kind"], header["at"]
    if event.uid is not None and event.uid in state.newer:
        # A decision this reader marked needs_newer_reader takes no later event, and none of its signed events is
        # held to this reader's fold of it: a newer reader folds it.
        return PASSED_NEWER
    if event.uid is not None and event.uid not in state.decisions and (header.get("critical") is True
                                                                        or kind not in spec.DECISION_KINDS):
        # Only an ask that every reader of this core applies creates a decision, so every reader holds every
        # decision's key: a critical event, or one of a kind this reader does not know, that names a decision no
        # earlier applied event created does not apply, for every reader of every version.
        raise Refused(f"a {'critical event' if header.get('critical') is True else 'event of a kind this reader does not know'} "
                      "creates no decision; an ask every reader applies does", "unknown_decision")
    lacking = [addendum for addendum in header["uses"] if not addendum_known(state, addendum)]
    if header.get("critical") and lacking:
        _counted(state, event)
        _mark_newer(state, event, lacking)  # its decision, or the log, needs a newer reader; nothing is guessed
        return PASSED_NEWER
    if kind in spec.LOG_KINDS:
        return None
    if kind not in spec.DECISION_KINDS:
        state.unknown.append({"seq": event.seq, "kind": kind, "uid": event.uid})
        _counted(state, event)
        if event.uid is not None and header["visibility"] == "open" and event.uid not in state.opened:
            state.newer.add(event.uid)  # an opening this reader cannot check
        return PASSED_UNKNOWN
    lenient = bool(lacking)
    if header["signature"] is not None:
        _statement_first(state, event, start)
    # The ask that creates a decision relies on an addendum for ext only, so every reader applies it alike.
    creates = kind == "ask" and event.uid not in state.decisions
    if not lenient or creates:
        _require(set(body) <= BODY_FIELDS[kind], f"a {kind} event holds a field no writer writes"
                 + ("; the ask that creates a decision holds its key, its fields and ext only" if creates else ""))
    ext = _ext(body)
    if kind == "ask":
        decision, entry = _ask(state, event)
    else:
        decision = state.decisions.get(event.uid)
        if decision is None:
            raise v.refuse("unknown_decision", f"{kind}: no decision has this id")
        start = start or (decision.revision, decision.fields, decision.entries)
        if kind not in SIGNED_KINDS:
            _require(header["signature"] is None, f"a {kind} is never signed")
        if header["signature"] is None and event.signer_seen and _needs_signature(event, decision):
            raise v.refuse("signature_required", f"{kind}: the log holds a signer event, so the user's {kind} is "
                                                 "signed with the passkey")
        if header["visibility"] == "open" and kind not in spec.SHARING_KINDS:
            _require(decision.id in state.opened, f"a {kind} of a closed decision says open", "visibility_without_reveal")
        if kind == "withdraw":
            _require(_same(lambda value: v.text("reason", value, v.REASON_MAX), body.get("reason")), "withdraw.reason")
            _require_live(decision, "withdraw")
            entry = {"reason": body["reason"]}
            decision.status, decision.deferred_until = "withdrawn", None
        elif kind == "answer":
            entry = _answer(state, event, decision, start)
        elif kind == "defer":
            until = body.get("until")
            _require(v.is_stamp(until), "defer.until is a UTC time")
            _require_live(decision, "defer")
            if not v.seconds(at) < v.seconds(until) <= v.seconds(at) + v.DEFER_MAX_SECONDS:
                raise v.refuse("invalid_request", "defer.until is in the future and at most 90 days ahead")
            entry = {"until": until}
            decision.status, decision.deferred_until = "deferred", until
        elif kind == "comment":
            _require(_same(lambda value: v.text("text", value, v.COMMENT_MAX, required=True), body.get("text")),
                     "comment.text")
            signer = _signature(event, decision, start, allowed=True)
            entry = {"text": body["text"], "signer": signer}
            decision.comments = [*decision.comments, {"text": body["text"], "at": at, "by": "ui", "signer": signer,
                                                      "signer_enrolled": _enrolled(state, event)}]
        elif kind == "reopen":
            entry = _reopen(event, decision, start)
            decision.status, decision.answer = "open", None
        elif kind == "outcome":
            entry = _outcome(state, event, decision, start)
        elif kind == "reveal":
            entry = _reveal(state, event, decision, start)
        else:
            entry = _publish(state, event, decision, start)
    if ext is not None:
        decision.ext = {**decision.ext, **ext}
        entry["ext"] = ext
    enrolled = _enrolled(state, event)
    statement = body.get("statement") if header["signature"] is not None else None
    if isinstance(statement, dict) and "ext" in statement:
        entry["statement_ext"] = statement["ext"]  # signed with it, so drawn with it
    decision.revision += 1
    decision.updated_at = at
    decision.history = [*decision.history, {"kind": kind, "at": at, "seq": event.seq, **entry,
                                            "signer": event.signer, "signer_enrolled": enrolled, "whole": not lenient}]
    decision.entries = (*decision.entries, (event.seq, event.hash))
    if lenient:
        # It uses an addendum this reader lacks, so its body may hold what this reader cannot show: it stays
        # private for this reader, as an event of a kind it does not know does.
        decision.private = decision.private | {event.seq}
    _share(state, decision, event, enrolled is True)
    return None


def _counted(state: Folded, event: chain.Event) -> None:
    """An event of its decision in a write that applies, which this reader does not know or cannot read: it
    counts in the decision's revision and entries, an opening may name it, and it changes nothing else. It is
    private for this reader."""
    decision = state.decisions.get(event.uid) if event.uid is not None else None
    if decision is None:
        return
    decision.revision += 1
    decision.entries = (*decision.entries, (event.seq, event.hash))
    decision.private = decision.private | {event.seq}
    decision.history = [*decision.history, {"kind": event.kind, "at": event.header["at"], "seq": event.seq,
                                            "signer": event.signer, "signer_enrolled": _enrolled(state, event),
                                            "whole": False}]


def _mark_newer(state: Folded, event: chain.Event, lacking: list[str]) -> None:
    """A critical event of an addendum this reader lacks, in a write that applies: its decision, or the
    whole log for an event of the log, needs a newer reader."""
    state.newer_events.append({"seq": event.seq, "kind": event.kind, "uid": event.uid, "uses": lacking})
    if event.uid is None:
        state.needs_newer_reader = True
    else:
        state.newer.add(event.uid)


def _share(state: Folded, decision: Decision, event: chain.Event, enrolled: bool) -> None:
    """What this reader shares of a decision after one of its events applied: the entries a reveal or a
    publish signed by the enrolled passkey names, and that event itself; the enrolled passkey's own
    events that say open once such a reveal or publish applied. The events signed with the same
    statement as such a reveal or publish are added when their write applied (``apply_batch``). An event this
    reader cannot show whole, one that uses an addendum it lacks, stays private for it, named or not, whatever
    else would share it: the enrolled passkey's own event that says open, say. A reveal or a publish it cannot
    show whole is no such reveal or publish for it, as the core says: it names nothing, shares nothing signed with
    its statement and lets no later event of the owner's share itself, so what it names is shared only by another
    opening or publish of the enrolled passkey, as an export's reader, which holds it without its body, reads it."""
    if not enrolled:
        return
    if event.kind in spec.SHARING_KINDS:
        if event.seq in decision.private:
            return
        named = set(_places(state, event, decision.entries, event.body["entries"]))
        decision.shared = decision.shared | {seq for seq, _ in decision.entries
                                             if seq in named and seq not in decision.private} | (
                                                 {event.seq} - decision.private)
        decision.published = True
    elif event.header["visibility"] == "open" and decision.published and event.seq not in decision.private:
        decision.shared = decision.shared | {event.seq}


def _snapshot(state: Folded, uid: str | None) -> Callable[[], None]:
    """What puts one decision back as it is now, for a batch that fails part-way."""
    decision = state.decisions.get(uid) if uid else None
    opened = state.opened.get(uid) if uid else None
    if decision is None:
        def forget() -> None:
            dropped = state.decisions.pop(uid, None) if uid else None
            if dropped is not None and state.keys.get(dropped.key) == uid:
                del state.keys[dropped.key]
        return forget
    kept = (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
            decision.deferred_until, decision.opened_at, decision.opening, decision.ext, decision.comments,
            decision.outcomes, decision.history, decision.entries, decision.private, decision.shared,
            decision.published, decision.pending_keys)

    def undo() -> None:
        (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
         decision.deferred_until, decision.opened_at, decision.opening, decision.ext, decision.comments,
         decision.outcomes, decision.history, decision.entries, decision.private, decision.shared,
         decision.published, decision.pending_keys) = kept
        if opened is None:
            state.opened.pop(decision.id, None)
        else:
            state.opened[decision.id] = opened
    return undo


def apply_batch(state: Folded, batch: list[chain.Event]) -> None:
    """Apply every event of a batch, or none of them: a refused event undoes the ones before it, and
    so does a chain.Failure, which then ends the fold with the state the earlier batches made, and so
    does any error of the reader's own. A signed event is held to its decision as it was just before
    the first event of the batch signed with the same statement."""
    undo: list[Callable[[], None]] = []
    starts: dict[tuple, tuple[int, dict, tuple]] = {}
    unknown, newer = len(state.unknown), set(state.newer)
    newer_events, needs_newer = len(state.newer_events), state.needs_newer_reader
    passed: dict[int, str] = {}
    try:
        for event in batch:
            uid, place = event.uid, (event.uid, event.challenge)
            if uid is not None and place not in starts:
                starts[place] = start_of(state, uid)
            undo.append(_snapshot(state, uid))  # before the event, so one that stops half-way is taken back too
            reason = apply_event(state, event, starts.get(place))
            if reason is not None:
                passed[event.seq] = reason
    except Exception:  # noqa: BLE001 - whatever stops a batch takes back what it applied
        for restore in reversed(undo):
            restore()
        del state.unknown[unknown:]
        state.newer.intersection_update(newer)
        del state.newer_events[newer_events:]
        state.needs_newer_reader = needs_newer
        raise
    for event in batch:  # what a reveal or a publish of the enrolled passkey signs with its own statement
        if (event.kind in spec.SHARING_KINDS and event.seq not in passed and event.challenge is not None
                and _enrolled(state, event) is True and event.seq not in state.decisions[event.uid].private):
            decision = state.decisions[event.uid]
            decision.shared = decision.shared | {other.seq for other in batch if other.uid == event.uid
                                                 and other.challenge == event.challenge and other.seq not in passed
                                                 and other.seq not in decision.private}
    state.applied.update(event.seq for event in batch)
    state.passed.update(passed)


def _passed_over(state: Folded, run: list[chain.Event], reason: str) -> None:
    state.skipped.append({"seq": run[0].seq, "reason": reason, "events": len(run)})
    state.not_applied.update((event.seq, reason) for event in run)
    state.dropped.extend({"seq": event.seq, "kind": event.kind, "reason": reason} for event in run)


def _reader_error(state: Folded, seq: int, error: BaseException) -> None:
    state.integrity = {"ok": False, "seq": seq, "reason": "reader_error",
                       "error": f"this reader could not check the event ({type(error).__name__})"}


def readable(state: Folded, event: chain.Event) -> bool:
    """An event this reader can show whole: of a kind the core defines, using no addendum it lacks. Any other
    stays private for it, named by an opening or not."""
    return event.kind in spec.DECISION_KINDS and all(addendum_known(state, addendum) for addendum in event.header["uses"])


def vouched(state: Folded, seen: list[chain.Event]) -> set[int]:
    """In an export: the events of a decision it may share for this reader, computed from the headers and the
    signed statements alone by the rule an export shares by. A reveal or a publish signed by the enrolled
    passkey that comes with its body (a signed event without its body is held to no statement, so it vouches for
    nothing), what it names, the events signed with its statement, and the enrolled passkey's events that come
    with their bodies and say open after it; never an event of a write that broke off, of a decision this reader
    cannot read, or one this reader cannot show whole. A reader that knows no enrolled passkey vouches for nothing."""
    named: dict[str, set] = {}
    signed: set = set()
    first: dict[str, int] = {}
    for event in seen:
        if (event.uid is None or event.body is None or event.seq in state.not_applied
                or event.kind not in spec.SHARING_KINDS or event.uid in state.newer
                or _enrolled(state, event) is not True):
            continue
        if _entry_list(event.body.get("entries")):
            named.setdefault(event.uid, set()).update(event.body["entries"])
        signed.add((event.uid, event.challenge))
        first.setdefault(event.uid, event.seq)
    found = set()
    for event in seen:
        if (event.uid is None or event.seq in state.not_applied or event.uid in state.newer
                or not readable(state, event)):
            continue
        owner_open = (event.uid in first and event.seq > first[event.uid] and event.header["visibility"] == "open"
                      and event.body is not None and _enrolled(state, event) is True)
        if _named_in(state, event, named.get(event.uid, ())) or (event.uid, event.challenge) in signed or owner_open:
            found.add(event.seq)
    return found


def _named_in(state: Folded, event: chain.Event, named) -> bool:
    """Whether a digest of ``named`` names the event's header; one under an algorithm this reader cannot
    compute vouches for nothing here."""
    for item in named:
        try:
            if names(state, item, event.seq, event.hash):
                return True
        except (UnknownAlgorithm, ValueError):
            continue
    return False


def _newer_bodies(state: Folded, seen: list[chain.Event]) -> None:
    """In an export: a body of an event this reader cannot show whole, or of a decision it marks needs_newer_reader,
    is neither vouched for nor a sign of an edit. Its decision needs a newer reader, which vouches for it: this
    reader names each such body by its seq and vouches for nothing of that decision, and the file is not intact for
    it (``Folded.newer_bodies``), which verify answers with a status of its own."""
    for event in seen:
        if event.uid is not None and event.body is not None and not readable(state, event):
            state.newer.add(event.uid)
    state.newer_bodies.extend({"seq": event.seq, "kind": event.kind, "uid": event.uid} for event in seen
                              if event.uid in state.newer and event.body is not None)


def _withheld(state: Folded, seen: list[chain.Event]) -> None:
    """In an export: every event it may share for this reader that comes without its body (withheld), and the
    first event that comes with a body it may not share, which fails the file (body_not_vouched), the mirror of
    withheld: an edited export can neither put a closed body back nor slip in a wording the owner never saw. An
    event of no decision shares its body only as a spec, signer or origin event; a body of a decision that needs a
    newer reader is that reader's to vouch for (``_newer_bodies``)."""
    _newer_bodies(state, seen)
    shareable = vouched(state, seen)
    for event in seen:
        if event.uid is not None and event.body is None and event.seq in shareable:
            state.withheld.append({"seq": event.seq, "kind": event.kind, "uid": event.uid})
    if not state.ok:
        return  # the first failure stands
    stray = next((event for event in seen if event.body is not None and (
        (event.uid is None and event.kind not in spec.LOG_KINDS)
        or (event.uid is not None and event.uid not in state.newer and event.seq not in shareable))), None)
    if stray is None:
        return
    why = ("an event of no decision shares its body only as a spec, signer or origin event" if stray.uid is None
           else "this reader knows no enrolled passkey, and only an opening or a publish of the enrolled passkey "
                "vouches for a decision's body: pass --signer with the owner's key"
           if state.trust.enrolled is None else "no opening or publish of the enrolled passkey shares it")
    state.integrity = {"ok": False, "seq": stray.seq, "reason": "body_not_vouched",
                       "error": f"the event comes with its body, which this export may not share: {why}"}


def _ask_step(folded: tuple[str | None, dict] | None, event: chain.Event) -> tuple[str | None, dict] | None:
    """One more shared ask folded onto ``folded``, the key and the question fields the asks before it fold to (None once
    one of them held what no writer writes), by this core's rules: the first sets the key and its fields over the
    defaults, each later one names the same key and replaces the fields it sets."""
    if folded is None:
        return None
    key, fields = folded
    body = event.body
    given, named = body.get("fields"), body.get("key")
    if not _same(lambda value: v.key("key", value), named) or (key is not None and named != key):
        return None
    if not (isinstance(given, dict) and set(given) <= set(v.FIELDS) and all(
            _same(lambda value, name=name: v.STORED_NORMALISERS[name]("fields", value), given[name])
            for name in given)):
        return None
    return named, {**fields, **given}


class _Prefix:
    """The first ``count`` events of a decision's list of events without their bodies, never a copy of them: the hidden
    events before one shared signed item. Many items of one decision share that one list."""

    __slots__ = ("events", "count")

    def __init__(self, events: list, count: int):
        self.events, self.count = events, count

    def __iter__(self):
        return iter(self.events[index] for index in range(self.count))

    def __len__(self) -> int:
        return self.count


def _signed_items(state: Folded, seen: list[chain.Event]) -> list[tuple]:
    """In an export: each shared signed item (a signed event of a decision that comes with its body and its item), with
    the events of its decision before the first event of its write signed with the same statement that come without
    their bodies, and whether those that come with theirs fold, by this core's rules, to the key, revision and wording
    the item names. Events of a write that broke off and events held to nothing are none of them. Each decision's
    events are walked once, in seq order, keeping for each place what the events before it hold (how many come with
    their bodies, what their asks fold to, which come without), so a decision with many signed items costs one walk
    and never a copy of its history per item: the events without a body before an item are the first ones of its
    decision's one list of them (``_Prefix``)."""
    events: dict[str, list[chain.Event]] = {}
    firsts: dict[tuple, int] = {}  # the first event of each decision signed with each challenge
    for event in seen:
        if event.uid is not None and event.seq not in state.not_applied and event.held is None:
            events.setdefault(event.uid, []).append(event)
            firsts.setdefault((event.uid, event.challenge), event.seq)
    walked: dict[str, tuple] = {}

    def walk(uid: str) -> tuple:
        if uid not in walked:
            seqs, counts, folds, hidden, places = [], [0], [(None, dict(v.DEFAULTS))], [], []
            for index, one in enumerate(events[uid]):
                seqs.append(one.seq)
                if one.body is None:
                    hidden.append(one)
                    places.append(index)
                    counts.append(counts[-1])
                    folds.append(folds[-1])
                else:
                    counts.append(counts[-1] + 1)
                    folds.append(_ask_step(folds[-1], one) if one.kind == "ask" else folds[-1])
            walked[uid] = (seqs, counts, folds, hidden, places)
        return walked[uid]

    found = []
    for event in seen:
        if (event.uid is None or event.body is None or event.header["signature"] is None or event.uid in state.newer
                or event.seq in state.not_applied or not isinstance(event.body.get("item"), dict)):
            continue
        seqs, counts, folds, hidden, places = walk(event.uid)
        place = bisect.bisect_left(seqs, firsts[(event.uid, event.challenge)])
        item, folded = event.body["item"], folds[place]
        whole = (folded is not None and item.get("key") == folded[0] and item.get("revision") == counts[place]
                 and _matches_wording(item.get("content_hash"), folded[1]))
        found.append((event, _Prefix(hidden, bisect.bisect_left(places, place)), whole))
    return found


# The signed items a report names for each event without a body before them; the others it counts.
SIGNED_NAMED = 20


def _named_after(hidden: list, items: list[tuple[int, int]]) -> list[tuple[list[int], int]]:
    """For each event of a decision's ``hidden`` list, in order: the seqs of the signed items, given as (how many of the
    list come before the item, its seq), that it comes before, the first ``SIGNED_NAMED`` of them by seq, and how many
    others there are. One pass over the items, by how many events come before them, keeping only the lowest seqs: many
    items after many events cost their sum, never their product."""
    by_reach = sorted(items, key=lambda item: -item[0])
    lowest: list[int] = []
    found: list = [None] * len(hidden)
    taken = index = 0
    for position in range(len(hidden) - 1, -1, -1):
        while index < len(by_reach) and by_reach[index][0] > position:
            bisect.insort(lowest, by_reach[index][1])
            del lowest[SIGNED_NAMED:]
            taken, index = taken + 1, index + 1
        found[position] = (list(lowest), taken - len(lowest))
    return found


def _held_to_the_file(state: Folded, seen: list[chain.Event], accepted) -> None:
    """In an export: every shared signed item held to the file. A signed event of a decision that comes with its body
    names, in its item, the decision's key, revision and wording just before the first event of its write signed with
    the same statement. The events of that decision before then that come with their bodies are counted: when they are
    as many as the item's revision and their asks fold, by this core's rules, to its key and wording, the file shows
    what was signed, and each event of it before then without a body is one the signature does not count, of a write
    that did not apply (``Folded.uncounted``); an event held to nothing is not one of them either. Otherwise an event
    of it before then without its body (closed or withheld) means the file does not show the wording the signature was
    given for: each such event is named (``Folded.unshown``), and the file fails (wording_not_shown) unless the person
    accepts every one of them by its seq after reading them. Where every one comes with its body, the item is held to
    the folded asks (statement_mismatch). A decision that needs a newer reader is that reader's to hold. Each event
    without a body is named once, with the signed items it comes before (``_named_after``), never once per pair of the
    two, so neither the check nor its report grows as their product."""
    failure = None
    decisions: dict[str, tuple[list, list, list, list]] = {}  # each decision's hidden events, whole and other items
    for event, before, whole in _signed_items(state, seen):
        hidden, count = before.events, before.count
        if event.uid not in decisions:
            unaccepted = [0]  # how many of its first events without a body the person did not accept
            for one in hidden:
                unaccepted.append(unaccepted[-1] + (one.seq not in accepted))
            decisions[event.uid] = (hidden, [], [], unaccepted)
        entry = decisions[event.uid]
        (entry[1] if whole else entry[2]).append((count, event.seq))
        if whole or failure is not None:
            continue
        if entry[3][count]:
            refused = [one.seq for one in before if one.seq not in accepted]
            one = len(refused) == 1
            failure = {"ok": False, "seq": event.seq, "reason": "wording_not_shown",
                       "error": f"the signature was given for a wording this file does not show: seq "
                                f"{', '.join(map(str, refused))} of its decision come{'s' if one else ''} without "
                                f"{'its body' if one else 'their bodies'}; read {'it' if one else 'them'}, then pass "
                                f"--accept-unshown {','.join(map(str, refused))} to accept {'it' if one else 'them'}"}
            continue
        if count:
            continue  # accepted: the person read that the file does not show what was signed
        failure = {"ok": False, "seq": event.seq, "reason": "statement_mismatch",
                   "error": "the signed item names another key, revision or wording of its decision than the "
                            "file's shared events of it fold to"}
    for hidden, counted, other, _ in decisions.values():
        # Every event the signature counts comes with its body: one without its body is not among them.
        for one, (named, more) in zip(hidden, _named_after(hidden, counted) if counted else ()):
            if named:
                state.uncounted.append({"seq": one.seq, "kind": one.kind, "uid": one.uid, "signed": named,
                                        "more": more})
        for one, (named, more) in zip(hidden, _named_after(hidden, other) if other else ()):
            if named:
                state.unshown.append({"seq": one.seq, "kind": one.kind, "uid": one.uid, "signed": named, "more": more,
                                      "accepted": one.seq in accepted})
    if failure is not None and state.ok:
        state.integrity = failure


def _matches_wording(content_hash: object, fields: dict) -> bool:
    """Whether a signed item's content hash is the digest of these question fields, under the algorithm it names."""
    try:
        return matches(content_hash, canonical(v.content(fields)))
    except ValueError:  # a malformed digest, or one under an algorithm this reader cannot compute
        return False


def _take_back(verifier: chain.Verifier) -> None:
    """The fold stops at a failure: the write the failing line is in applies none of its events, so what its log
    events registered (a signer, an origin, an addendum) counts for nothing, as the core says of a write that does not
    apply. A write still being read breaks off; a whole one, which failed its statements or the fold's rules, does not
    settle."""
    verifier.break_off()
    verifier.settle(False)


def fold(records: Iterable, *, shared: bool = False, keep_events: bool = False,
         verifier: chain.Verifier | None = None, trust: Trust = UNKNOWN, accepted_unshown=()) -> Folded:
    """Every decision by id, in the order they were created, from the verified batches that apply.
    ``shared`` reads an export, where an event that is not shared has no body: nothing is applied
    then, and only the chain, the bodies it holds, the signatures and what each signed body records
    are checked, with the events it shares without a body listed and every shared signed item held to
    the file (``accepted_unshown`` names the events without a body the person accepted before one).
    ``trust`` is what the reader knows beyond the log (``trust.py``). A writer passes its own ``verifier``
    and keeps it, to check its new lines after the ones read."""
    verifier = verifier or chain.Verifier(shared=shared, trust=trust)
    state = Folded(trust=verifier.trust)
    state.addenda = verifier.addenda
    state.header_bytes = verifier.headers  # grows as lines are checked: what a digest under another algorithm needs
    run: list[chain.Event] = []
    seen: list[chain.Event] = []
    for record in records:
        try:
            event = verifier.check(record)
        except chain.Failure as failure:
            state.integrity = failure.as_dict()
            _take_back(verifier)
            break
        except Exception as error:  # noqa: BLE001 - one line never takes the reader down
            _reader_error(state, verifier.seq + 1, error)
            _take_back(verifier)
            break
        if keep_events:
            state.events.append(event)
        if shared:
            seen.append(event)
        if event.signer is not None:
            state.signed_by[event.signer] = state.signed_by.get(event.signer, 0) + 1
        _note_vouching(state, event)
        header = event.header
        if header["seq"] == header["batch"]:
            if run:
                _passed_over(state, run, "torn")
            run = [event]
        elif run and run[0].header["batch"] == header["batch"] and run[0].header["of"] == header["of"]:
            run.append(event)
        else:
            _passed_over(state, [event], "batch_mismatch")
            run = []
            continue
        if len(run) == header["of"]:
            if shared:
                # A reader of an export applies nothing and cannot tell a write the rules refused: it takes
                # every whole write as one that applies, and marks what its critical events mark.
                for one in run:
                    lacking = [addendum for addendum in one.header["uses"] if not verifier.knows(addendum)]
                    if one.header.get("critical") and lacking and one.held is None:  # one held to nothing marks nothing
                        _mark_newer(state, one, lacking)
                verifier.settle(True)
            else:
                try:
                    apply_batch(state, run)
                    verifier.settle(True)
                except chain.Failure as failure:
                    state.integrity = failure.as_dict()
                    _take_back(verifier)
                    break
                except (KeyError, TypeError, ValueError) as error:
                    _passed_over(state, run, getattr(error, "code", "refused"))
                    verifier.settle(False)
                except Exception as error:  # noqa: BLE001 - one line never takes the reader down
                    _reader_error(state, run[-1].seq, error)
                    _take_back(verifier)
                    break
            run = []
    else:
        if run:
            _passed_over(state, run, "torn")
        verifier.break_off()  # a last write that is not whole counts for nothing, for a writer's next lines too
    if shared:
        _withheld(state, seen)
        _held_to_the_file(state, seen, frozenset(accepted_unshown))
    state.held = [dict(item) for item in verifier.held]
    state.head = verifier.head
    state.hashes = list(verifier.hashes)
    state.signers = {key: {**{name: signer[name] for name in ("key_id", "public_key", "label", "created_at", "seq")},
                           "origins": list(signer["origins"])}
                     for key, signer in verifier.signers.items()}
    state.addenda = dict(verifier.addenda)
    return state


# --- views ----------------------------------------------------------------------------------------


def listed(decision: Decision, status: str, now: float) -> bool:
    """Whether a listing for ``status`` shows the decision: ``open`` also shows the deferred ones
    that are due, ``review_due`` the answered ones whose review date has come, ``all`` everything."""
    if status == "all" or decision.status == status:
        return True
    if status == "review_due":
        return review_due(decision, now)
    return status == "open" and due(decision, now)


def ordered(decisions: Iterable[Decision]) -> list[Decision]:
    """Priority now first, then the decisions that block something, then the oldest."""
    return sorted(decisions, key=lambda item: (v.PRIORITIES.index(item.fields["priority"]),
                                               not item.fields["blocks"], item.created_at, item.key))


def _copied(answer: dict | None) -> dict | None:
    return None if answer is None else dict(answer)


def entries_hash(decision: Decision) -> str:
    """The digest of the list of the decision's applied entries' header hashes, in seq order."""
    return statements.entries_hash(digest for _, digest in decision.entries)


def history(state: Folded, decision: Decision) -> list[dict]:
    """The decision's entries, oldest first, each with its own text (an ask the fields it set, a
    withdrawal its reason, an answer, an outcome or a comment its text, ext as written), its signer,
    whether the enrolled passkey signed it, and whether this reader shares it."""
    opened = decision.id in state.opened
    return [{**entry, "shared": opened and entry["seq"] in decision.shared} for entry in decision.history]


def card(state: Folded, decision: Decision, now: float) -> dict:
    """A decision as the Decisions tab draws it: every field and its history. ``content_hash`` is the
    digest of the question as this card shows it and ``entries_hash`` the digest of its applied
    entries, both of which the page sends back with an action; ``published`` says whether a reveal or
    a publish signed by the enrolled passkey shares it."""
    fields = decision.fields
    return {"key": decision.key, "id": decision.id, "status": decision.status, "revision": decision.revision,
            "content_hash": statements.content_hash(fields), "entries_hash": entries_hash(decision),
            "due": due(decision, now), "review_due": review_due(decision, now),
            "visibility": state.visibility(decision), "opened_at": decision.opened_at,
            "opening": None if decision.opening is None else dict(decision.opening),
            "published": decision.published, "unpublished": state.unpublished(decision),
            "pending_keys": list(decision.pending_keys), "needs_newer_reader": decision.id in state.newer,
            "created_at": decision.created_at, "updated_at": decision.updated_at,
            "title": fields["title"], "question": fields["question"], "context": fields["context"],
            "options": [dict(item) for item in fields["options"]], "recommended": fields["recommended"],
            "recommendation": fields["recommendation"], "recommended_by": fields["recommended_by"],
            "group": fields["group"], "priority": fields["priority"], "blocks": list(fields["blocks"]),
            "depends_on": state.references(decision, "depends_on"),
            "follows_from": state.references(decision, "follows_from"),
            "led_to": state.led_to(decision.key), "links": [dict(item) for item in fields["links"]],
            "source": dict(fields["source"]), "answer": _copied(decision.answer),
            "deferred_until": decision.deferred_until,
            "comments": [dict(item) for item in decision.comments],
            "outcomes": [dict(item) for item in decision.outcomes], "ext": dict(decision.ext),
            "history": history(state, decision)}


def record(state: Folded, decision: Decision, now: float) -> dict:
    """The whole decision: its card, with its events oldest first (an ask names the fields it set)."""
    return card(state, decision, now)


def compact(state: Folded, decision: Decision, now: float) -> dict:
    """One line of decision_view's listing."""
    item = {"key": decision.key, "id": decision.id, "title": decision.fields["title"],
            "group": decision.fields["group"], "priority": decision.fields["priority"], "status": decision.status,
            "due": due(decision, now), "review_due": review_due(decision, now),
            "visibility": state.visibility(decision), "recommended": decision.fields["recommended"],
            "updated_at": decision.updated_at, "blocks": len(decision.fields["blocks"]),
            "outcomes": len(decision.outcomes)}
    if decision.answer is not None:
        item["answer"] = {name: decision.answer[name] for name in ("option", "by", "at", "signer", "signer_enrolled")}
    if decision.opening is not None:
        item["opening"] = {name: decision.opening[name] for name in ("at", "signer", "signer_enrolled")}
        item["published"] = decision.published
    if decision.id in state.newer:
        item["needs_newer_reader"] = True
    return item


# --- what an export shares that no owner's opening vouches for ----------------------------------------


def _vouched_signer(state: Folded, body: dict | None) -> bool:
    """A signer event the reader vouches for: the enrolled passkey's whole public key, at an origin it
    signs at, with the label the reader knows it by, and the time it was enrolled when the reader knows
    it (the enrolled record does)."""
    if body is None:
        return True  # an export that does not share it carries nothing of it
    try:
        spki = webauthn.b64url_decode(body.get("public_key"), webauthn.PUBLIC_KEY_MAX)
    except webauthn.WebAuthnError:
        return False
    found = state.trust.key(body.get("key_id"), spki)
    return (found is not None and found.signs_at(body.get("origin")) and found.label is not None
            and found.label == body.get("label")
            and (found.created_at is None or found.created_at == body.get("created_at")))


def _note_vouching(state: Folded, event: chain.Event) -> None:
    """What an export would share of one verified event that no owner's opening covers (``unvouched``)."""
    header, body, seq = event.header, event.body, event.seq
    found = state.vouching
    if event.kind not in spec.KINDS:
        found.append({"seq": seq, "what": "kind", "kind": event.kind})
    lacking = [addendum for addendum in header["uses"] if not addendum_known(state, addendum)]
    if lacking:
        found.append({"seq": seq, "what": "uses", "uses": lacking})
    extra = chain.extra_members(header)
    if extra:
        found.append({"seq": seq, "what": "header", "members": extra})
    if event.kind == "signer" and body is not None and not _vouched_signer(state, body):
        found.append({"seq": seq, "what": "signer", "key_id": body.get("key_id"), "label": body.get("label"),
                      "origin": body.get("origin"), "created_at": body.get("created_at")})
    elif event.kind == "origin" and body is not None:
        enrolled = state.trust.key(body.get("key_id"), event.public_key)
        if enrolled is None or not enrolled.signs_at(body.get("origin")):
            found.append({"seq": seq, "what": "origin", "key_id": body.get("key_id"), "origin": body.get("origin")})
    elif event.kind == "spec" and body is not None and not addendum_known(state, body.get("addendum")):
        found.append({"seq": seq, "what": "spec", "addendum": body.get("addendum"), "hash": body.get("hash")})


# How many hexadecimal characters of an item's header hash its token names: 128 bits, so a writer of the log that puts
# another line of its own at that place after the list was read is refused, since two of its own lines whose hashes
# share 128 bits take about 2**64 tries to find.
ACCEPT_HEX = 32


def accept_token(state: Folded, seq: int) -> str:
    """How a person names an item of the export's list to --include-unvouched: its seq and the first 32 hexadecimal
    characters (128 bits) of its header's hash, so an export refuses an item that is not what stood there when the list
    was read."""
    return f"{seq}:{state.hashes[seq].split(':', 1)[1][:ACCEPT_HEX]}"


def unvouched(state: Folded) -> list[dict]:
    """Everything an export of this log shares that no reveal or publish of the enrolled passkey covers
    and that the core cannot vouch for, in seq order: the headers of events of a kind this reader does not
    know or that use an addendum it lacks, header members it does not know, the bodies of signer and origin
    events of a key that is not the enrolled passkey (or at an origin it does not sign at, or with another
    label or enrollment time) and of spec events of an addendum it does not pin, and the headers of the
    events of writes that did not apply, which the product's own writers never write. Each item names its
    seq, the token that accepts it (``accept``: its seq and the first 32 hexadecimal characters of its header's
    hash) and what it is; a signer item names how many events that key signed, whose signature material an export
    then carries; ``label`` is the signer event's own text."""
    found = [{**item, "signed": state.signed_by.get(item["key_id"], 0)} if item["what"] == "signer" else dict(item)
             for item in state.vouching]
    found.extend({"seq": item["seq"], "what": "not_applied", "kind": item["kind"], "reason": item["reason"]}
                 for item in state.dropped)
    for item in found:
        item["accept"] = accept_token(state, item["seq"])
    return sorted(found, key=lambda item: item["seq"])


def _quoted(text: object) -> str:
    """A value of the log printed last on its line and quoted, its quotes and backslashes escaped."""
    return json.dumps(str(text), ensure_ascii=False)


def unvouched_text(item: dict) -> str:
    """One item of the export's list as a sentence, its token for --include-unvouched first, its free text last and
    quoted."""
    return f"seq {item['seq']} ({item['accept']}): {_unvouched_what(item)}"


def _unvouched_what(item: dict) -> str:
    what = item["what"]
    if what == "kind":
        return f"an event of a kind this reader does not know, kind {_quoted(item['kind'])}"
    if what == "uses":
        return f"an event that uses an addendum this reader lacks: {' '.join(item['uses'])}"
    if what == "header":
        return f"header members this reader does not know: {', '.join(_quoted(name) for name in item['members'])}"
    if what == "signer":
        signed = item.get("signed", 0)
        return (f"a signer event that is not the enrolled passkey's as it was enrolled: key {item['key_id']}, "
                f"origin {_quoted(item['origin'])}, enrolled {_quoted(item.get('created_at'))}, which signed {signed} "
                f"event{'s' if signed != 1 else ''} of this log whose signature material (client data and "
                f"authenticator data) the export then carries, label {_quoted(item['label'])}")
    if what == "origin":
        return (f"an origin event of a key or an origin the enrolled passkey does not sign with: key "
                f"{item['key_id']}, origin {_quoted(item['origin'])}")
    if what == "not_applied":
        return f"an event of a write that did not apply ({item['reason']}), kind {_quoted(item['kind'])}"
    return (f"a spec event of an addendum this reader does not pin: addendum {_quoted(item['addendum'])}, "
            f"hash {_quoted(item['hash'])}")


def counts(state: Folded, decisions: Iterable[Decision], now: float) -> dict[str, int]:
    """By status, with ``open`` counting the due ones too; ``now`` and ``blocking`` count what is open,
    ``review_due`` the answered decisions waiting for a look at their consequences, ``closed`` and
    ``opened`` each decision's visibility."""
    found = {status: 0 for status in v.STATUSES}
    found.update(due=0, now=0, blocking=0, review_due=0, closed=0, opened=0)
    for decision in decisions:
        found[decision.status] += 1
        waiting = decision.status == "open" or due(decision, now)
        if decision.status == "deferred" and waiting:
            found["due"] += 1
            found["open"] += 1
        if waiting:
            found["now"] += decision.fields["priority"] == "now"
            found["blocking"] += bool(decision.fields["blocks"])
        found["review_due"] += review_due(decision, now)
        found["opened" if decision.id in state.opened else "closed"] += 1
    return found


def _stats_group() -> dict:
    buckets = ("followed", "overridden", "no_recommendation")
    return {"answered": 0, **{bucket: 0 for bucket in buckets},
            "outcomes": {bucket: {verdict: 0 for verdict in v.VERDICTS} for bucket in buckets},
            "_confidence": 0, "_good": 0, "_measured": 0}


def _current_verdict(decision: Decision) -> str | None:
    """The verdict of the latest outcome recorded after the decision's current answer, by the order of the events, so an
    answer and its outcome written in one second still count; None when no outcome followed it. The outcomes of an
    answer a reopening took away stay in the history and judge no answer given after them."""
    answered = max((entry["seq"] for entry in decision.history if entry["kind"] == "answer" and "option" in entry),
                   default=None)
    after = [entry["verdict"] for entry in decision.history
             if answered is not None and entry["kind"] == "outcome" and "verdict" in entry and entry["seq"] > answered]
    return after[-1] if after else None


def stats(decisions: Iterable[Decision]) -> dict:
    """Counts of the answered decisions per signer key (``unsigned`` for the web UI's unsigned answers,
    ``chat`` for those recorded from the chat): how many, how many followed the recommendation, the
    verdict of the latest outcome of the current answer split by followed and overridden, and calibration:
    the mean confidence beside the share of better or as_expected outcomes, each answer held only to the
    outcomes recorded after it. Counts only, never a text."""
    groups: dict[str, dict] = {}
    for decision in decisions:
        answer = decision.answer
        if decision.status != "answered" or answer is None:
            continue
        signer = answer.get("signer") or ("chat" if answer["by"] == "chat" else "unsigned")
        group = groups.setdefault(signer, _stats_group())
        group["answered"] += 1
        followed = answer.get("followed_recommendation")
        bucket = "no_recommendation" if followed is None else "followed" if followed else "overridden"
        group[bucket] += 1
        verdict = _current_verdict(decision)
        if verdict is not None:
            group["outcomes"][bucket][verdict] += 1
        if verdict is not None and answer.get("confidence") is not None:
            group["_measured"] += 1
            group["_confidence"] += answer["confidence"]
            group["_good"] += verdict in GOOD_VERDICTS
    found = {}
    for signer in sorted(groups):
        group = groups[signer]
        chosen = group["followed"] + group["overridden"]
        measured = group.pop("_measured")
        confidence, good = group.pop("_confidence"), group.pop("_good")
        group["followed_share"] = round(group["followed"] / chosen, 3) if chosen else None
        group["calibration"] = {"measured": measured,
                                "mean_confidence": round(confidence / measured, 1) if measured else None,
                                "good_share": round(good / measured, 3) if measured else None}
        found[signer] = group
    return found

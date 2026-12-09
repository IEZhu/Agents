"""The queue's state, folded from its verified events on every read, and the views the readers take of it.

Every line is first held to the chain (``chain.Verifier``): its link to the header before it, its
body against its commitment, its signature and the statement the signature covers. The first line
that fails ends the fold: the state is what the events before it made, and ``integrity`` names the
failing seq, so reads still work while writes are refused (``store.py``). A line the reader cannot
check for a reason of its own is a failure at its seq too, never an exception.

The events of one write share ``batch`` (the seq of the first) and ``of`` (how many): a batch applies
whole or not at all, so a write torn part-way applies none of its events. An event the writers would
refuse (a field no normaliser leaves as it is, a transition the rules forbid, an unsigned action of
the user once the log holds a signer event, an opening signed by a key that is not the enrolled
passkey) is not applied and neither is its batch; ``apply_event`` holds the writer and the fold to
the same rules. A signed event whose statement does not match the decision it was signed for is not
refused but a failure of the log, as a broken link is.

A decision is open once a reveal of it applied, never from a header alone. Opening shares the
decision's applied events up to the opening; a later event is shared when it is itself signed in the
tab by the enrolled passkey, or once a publish covers it. An event of a kind this reader does not
know changes nothing; one that says open on a decision that is not open, or one that is ``critical``
and relies on an addendum this reader lacks, marks its decision ``needs_newer_reader``, whose bodies
are then shared by no export of this version.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from src.decisions import chain
from src.decisions import spec
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions.canonical import GENESIS, canonical, matches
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
    "reveal": {"by", "statement", "item"},
    "publish": {"by", "through", "statement", "item"},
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
    never changed in place, and ``comments``, ``outcomes``, ``history`` and ``entries`` only grow: what
    ``_snapshot`` relies on."""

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
    shared_through: int = 0  # the last seq an opening or a publish shares; 0 while closed
    ext: dict = field(default_factory=dict)
    comments: list = field(default_factory=list)
    outcomes: list = field(default_factory=list)
    history: list = field(default_factory=list)
    entries: list = field(default_factory=list)  # (seq, shared on its own) of every applied event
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
    applied: set = field(default_factory=set)  # the seq of every event that applied
    not_applied: dict = field(default_factory=dict)  # the seq of every event that did not, and why
    newer_events: list = field(default_factory=list)  # the critical events of an addendum it lacks
    withheld: list = field(default_factory=list)  # in an export: the events shared without their body
    events: list = field(default_factory=list)  # every verified event, when the fold keeps them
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
        """Whether an export shares the event's body: a log event of a kind this reader knows; an
        applied event of an open decision up to what its opening and its publishes cover; and an
        applied event after that which says open and is signed by the enrolled passkey."""
        if event.uid is None:
            return event.kind in spec.LOG_KINDS
        decision = self.decisions.get(event.uid)
        if decision is None or event.uid not in self.opened or event.uid in self.newer:
            return False
        if event.seq not in self.applied:
            return False
        return event.seq <= decision.shared_through or dict(decision.entries).get(event.seq, False)

    def unpublished(self, decision: Decision) -> int:
        """How many applied events of an open decision no export shares yet: what a publish would add."""
        if decision.id not in self.opened:
            return 0
        return sum(1 for seq, own in decision.entries if seq > decision.shared_through and not own)


def addendum_known(state: Folded, addendum: str) -> bool:
    """An addendum this reader knows, introduced in this log under the hash this reader pins."""
    return spec.ADDENDA.get(addendum) is not None and state.addenda.get(addendum) == spec.ADDENDA[addendum]


def start_of(state: Folded, uid: str | None) -> tuple[int, dict] | None:
    """A decision's revision and fields when a write begins: what a signed statement names."""
    if uid is None:
        return None
    found = state.decisions.get(uid)
    return (found.revision, found.fields) if found else (0, dict(v.DEFAULTS))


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
    """Whether the event is signed by the enrolled passkey at an origin it signs at; None when the
    reader does not know the enrolled passkeys."""
    return state.trust.signed_by_enrolled(event.signer, event.origin)


def _signed_item(event: chain.Event, decision: Decision, start: tuple[int, dict]) -> str:
    """A signed event's item against the decision it was signed for: its key, the revision and the
    content when the write began. A mismatch is a failure of the log; what the event records against
    its item is checked with the chain, whether the event applies or not."""
    item = event.body["item"]
    revision, fields = start
    if (item["key"] != decision.key or item["revision"] != revision
            or not matches(item["content_hash"], canonical(v.content(fields)))):
        raise chain.Failure(event.seq, "statement_mismatch", "the statement was signed for another revision or "
                                                             "content of this decision")
    return event.header["signature"]["key_id"]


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
    """A reference by id names a decision an earlier event made."""
    for name in v.REFERENCE_FIELDS:
        for reference in given.get(name, []):
            _require("key" in reference or reference["id"] in state.decisions,
                     f"{name} names a decision by an id no earlier event made")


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
        return decision, {"set": sorted(given), "created": True}
    _require(decision.key == key, "an ask names its decision's own key")
    _require_live(decision, "ask")
    fields = {**decision.fields, **given}
    v.check_decision("ask", key, fields, uid)
    _require(fields != decision.fields or "ext" in body, "an ask that changes nothing is never written")
    decision.fields = fields
    decision.pending_keys = tuple(sorted(set(decision.pending_keys) | pending))
    return decision, {"set": sorted(given), "created": False}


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


def _opening_signer(state: Folded, event: chain.Event) -> None:
    """An opening or a publish signed by a key that is not the enrolled passkey does not apply."""
    if event.signer is not None and _enrolled(state, event) is False:
        raise Refused(f"a {event.kind} is signed by a key that is not the enrolled passkey", "signer_not_enrolled")


def _reveal(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    _require(event.body.get("by") == "ui", "only the user opens a decision")
    _require(event.header["visibility"] == "open", "a reveal's own header is open")
    if decision.id in state.opened:
        raise v.refuse("already_open", "reveal: the decision is open already, and opening is once")
    signer = _signature(event, decision, start, allowed=True)
    _opening_signer(state, event)
    at = event.header["at"]
    state.opened[decision.id] = event.seq
    decision.opened_at = at
    decision.opening = {"at": at, "seq": event.seq, "signer": signer, "signer_enrolled": _enrolled(state, event)}
    decision.shared_through = event.seq
    return {"signer": signer}


def _publish(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    body = event.body
    _require(body.get("by") == "ui", "only the user publishes a decision's entries")
    _require(event.header["visibility"] == "open", "a publish's own header is open")
    if decision.id not in state.opened:
        raise v.refuse("invalid_transition", "publish: the decision is closed; open it first")
    through = body.get("through")
    _require(isinstance(through, int) and not isinstance(through, bool)
             and decision.shared_through < through < event.seq and through in dict(decision.entries),
             "a publish names the seq of an entry of its decision after what is shared already")
    signer = _signature(event, decision, start, allowed=True)
    _opening_signer(state, event)
    decision.shared_through = through
    return {"through": through, "signer": signer}


def apply_event(state: Folded, event: chain.Event, start: tuple[int, dict] | None = None) -> str | None:
    """Apply one verified event, or raise before changing anything: Refused or a DecisionError (the
    writers' code) for an event the writers would refuse, chain.Failure for a statement that does not
    match. ``start`` is the decision's revision and fields when its write began. Returns why an event
    changed nothing (a kind this reader does not know, or a critical event it cannot read), else None."""
    header, body = event.header, event.body
    kind, at = header["kind"], header["at"]
    if kind in spec.LOG_KINDS:
        return None
    if kind not in spec.DECISION_KINDS:
        state.unknown.append({"seq": event.seq, "kind": kind, "uid": event.uid})
        if event.uid is not None and header["visibility"] == "open" and event.uid not in state.opened:
            state.newer.add(event.uid)  # an opening this reader cannot check
        return PASSED_UNKNOWN
    lenient = any(not addendum_known(state, addendum) for addendum in header["uses"])
    if header.get("critical") and lenient:
        return PASSED_NEWER  # its decision is marked needs_newer_reader; nothing is guessed
    if not lenient:
        _require(set(body) <= BODY_FIELDS[kind], f"a {kind} event holds a field no writer writes")
    ext = _ext(body)
    if kind == "ask":
        decision, entry = _ask(state, event)
    else:
        decision = state.decisions.get(event.uid)
        if decision is None:
            raise v.refuse("unknown_decision", f"{kind}: no decision has this id")
        start = start or (decision.revision, decision.fields)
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
            if decision.status != "answered":
                raise v.refuse("invalid_transition", f"reopen: the decision is {decision.status}, not answered")
            entry = {"signer": _signature(event, decision, start, allowed=True)}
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
    own = header["visibility"] == "open" and (kind in spec.SHARING_KINDS or _enrolled(state, event) is True)
    decision.revision += 1
    decision.updated_at = at
    decision.history = [*decision.history, {"kind": kind, "at": at, "seq": event.seq, **entry}]
    decision.entries = [*decision.entries, (event.seq, own)]
    return None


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
            decision.deferred_until, decision.opened_at, decision.opening, decision.shared_through, decision.ext,
            decision.comments, decision.outcomes, decision.history, decision.entries, decision.pending_keys)

    def undo() -> None:
        (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
         decision.deferred_until, decision.opened_at, decision.opening, decision.shared_through, decision.ext,
         decision.comments, decision.outcomes, decision.history, decision.entries, decision.pending_keys) = kept
        if opened is None:
            state.opened.pop(decision.id, None)
        else:
            state.opened[decision.id] = opened
    return undo


def apply_batch(state: Folded, batch: list[chain.Event]) -> None:
    """Apply every event of a batch, or none of them: a refused event undoes the ones before it, and
    so does a chain.Failure, which then ends the fold with the state the earlier batches made."""
    undo: list[Callable[[], None]] = []
    starts: dict[str, tuple[int, dict]] = {}
    unknown, newer = len(state.unknown), set(state.newer)
    passed: dict[int, str] = {}
    try:
        for event in batch:
            uid = event.uid
            if uid is not None and uid not in starts:
                starts[uid] = start_of(state, uid)
            restore = _snapshot(state, uid)
            reason = apply_event(state, event, starts.get(uid))
            undo.append(restore)
            if reason is not None:
                passed[event.seq] = reason
    except (KeyError, TypeError, ValueError, chain.Failure):
        for restore in reversed(undo):
            restore()
        del state.unknown[unknown:]
        state.newer.intersection_update(newer)
        raise
    state.applied.update(event.seq for event in batch if event.seq not in passed)
    state.not_applied.update(passed)


def _passed_over(state: Folded, run: list[chain.Event], reason: str) -> None:
    state.skipped.append({"seq": run[0].seq, "reason": reason, "events": len(run)})
    state.not_applied.update((event.seq, reason) for event in run)


def _reader_error(state: Folded, seq: int, error: BaseException) -> None:
    state.integrity = {"ok": False, "seq": seq, "reason": "reader_error",
                       "error": f"this reader could not check the event ({type(error).__name__})"}


def _withheld(state: Folded, seen: list[chain.Event]) -> None:
    """In an export: the events of a decision that the export marks shareable (an event that says
    open, or one its opening or a publish covers) and that come without their body."""
    covered: dict[str, int] = {}
    for event in seen:
        if event.uid is None or event.body is None or event.seq in state.not_applied:
            continue
        if event.kind == "reveal":
            covered[event.uid] = max(covered.get(event.uid, 0), event.seq)
        elif event.kind == "publish" and isinstance(event.body.get("through"), int):
            covered[event.uid] = max(covered.get(event.uid, 0), event.body["through"])
    for event in seen:
        if event.uid is None or event.body is not None or event.seq in state.not_applied:
            continue
        if event.header["visibility"] == "open" or event.seq <= covered.get(event.uid, 0):
            state.withheld.append({"seq": event.seq, "kind": event.kind, "uid": event.uid})


def fold(records: Iterable, *, shared: bool = False, keep_events: bool = False,
         verifier: chain.Verifier | None = None, trust: Trust = UNKNOWN) -> Folded:
    """Every decision by id, in the order they were created, from the verified batches that apply.
    ``shared`` reads an export, where an event that is not shared has no body: nothing is applied
    then, and only the chain, the bodies it holds, the signatures and what each signed body records
    are checked, with the events it shares without a body listed. ``trust`` is what the reader knows
    beyond the log (``trust.py``). A writer passes its own ``verifier`` and keeps it, to check its new
    lines after the ones read."""
    verifier = verifier or chain.Verifier(shared=shared, trust=trust)
    state = Folded(trust=verifier.trust)
    state.addenda = verifier.addenda
    run: list[chain.Event] = []
    seen: list[chain.Event] = []
    for record in records:
        try:
            event = verifier.check(record)
        except chain.Failure as failure:
            state.integrity = failure.as_dict()
            break
        except Exception as error:  # noqa: BLE001 - one line never takes the reader down
            _reader_error(state, verifier.seq + 1, error)
            break
        if keep_events:
            state.events.append(event)
        if shared:
            seen.append(event)
        header = event.header
        lacking = [addendum for addendum in header["uses"] if not verifier.knows(addendum)]
        if header.get("critical") and lacking:
            state.newer_events.append({"seq": event.seq, "kind": event.kind, "uid": event.uid, "uses": lacking})
            if event.uid is None:
                state.needs_newer_reader = True
            else:
                state.newer.add(event.uid)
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
            if not shared:
                try:
                    apply_batch(state, run)
                except chain.Failure as failure:
                    state.integrity = failure.as_dict()
                    break
                except (KeyError, TypeError, ValueError) as error:
                    _passed_over(state, run, getattr(error, "code", "refused"))
                except Exception as error:  # noqa: BLE001 - one line never takes the reader down
                    _reader_error(state, run[-1].seq, error)
                    break
            run = []
    else:
        if run:
            _passed_over(state, run, "torn")
    if shared:
        _withheld(state, seen)
    state.head = verifier.head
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


def card(state: Folded, decision: Decision, now: float) -> dict:
    """A decision as the Decisions tab draws it: every field, without the history. ``content_hash`` is
    the digest of the question as this card shows it, which the page sends back with an action."""
    fields = decision.fields
    return {"key": decision.key, "id": decision.id, "status": decision.status, "revision": decision.revision,
            "content_hash": statements.content_hash(fields),
            "due": due(decision, now), "review_due": review_due(decision, now),
            "visibility": state.visibility(decision), "opened_at": decision.opened_at,
            "opening": None if decision.opening is None else dict(decision.opening),
            "unpublished": state.unpublished(decision), "pending_keys": list(decision.pending_keys),
            "needs_newer_reader": decision.id in state.newer,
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
            "outcomes": [dict(item) for item in decision.outcomes], "ext": dict(decision.ext)}


def record(state: Folded, decision: Decision, now: float) -> dict:
    """The whole decision: its card and its events, oldest first (an ask names the fields it set)."""
    return {**card(state, decision, now), "history": [dict(item) for item in decision.history]}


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
    if decision.id in state.newer:
        item["needs_newer_reader"] = True
    return item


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


def stats(decisions: Iterable[Decision]) -> dict:
    """Counts of the answered decisions per signer key (``unsigned`` for the web UI's unsigned answers,
    ``chat`` for those recorded from the chat): how many, how many followed the recommendation, the
    latest outcome's verdict split by followed and overridden, and calibration: the mean confidence
    beside the share of better or as_expected outcomes. Counts only, never a text."""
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
        verdict = decision.outcomes[-1]["verdict"] if decision.outcomes else None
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

"""The queue's state, folded from its verified events on every read, and the views the readers take of it.

Every line is first held to the chain (``chain.Verifier``): its link to the header before it, its
body against its commitment, its signature and the statement the signature covers. The first line
that fails ends the fold: the state is what the events before it made, and ``integrity`` names the
failing seq, so reads still work while writes are refused (``store.py``).

The events of one write share ``batch`` (the seq of the first) and ``of`` (how many): a batch applies
whole or not at all, so a write torn part-way applies none of its events. An event the writers would
refuse (a field no normaliser leaves as it is, a transition the rules forbid) is not applied and
neither is its batch; ``apply_event`` holds the writer and the fold to the same rules. A signed event
whose statement does not match the decision it was signed for is not refused but a failure of the
log, as a broken link is. An event of a kind this reader does not know changes nothing, and one that
is ``critical`` and relies on an addendum this reader lacks marks its decision ``needs_newer_reader``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from src.decisions import chain
from src.decisions import spec
from src.decisions import validation as v
from src.decisions.canonical import GENESIS, canonical, matches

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
    "comment": {"text"},
    "reopen": set(),
    "outcome": {"verdict", "note", "links", "by", "agent", "statement", "item", "ext"},
    "reveal": {"by", "statement", "item"},
}
QUALITY = ("confidence", "expected", "review_at")


class Refused(ValueError):
    """An event the writers would not write: it is not applied, and neither is its batch."""


@dataclass
class Decision:
    """One decision as its applied events left it. ``fields``, ``answer`` and ``ext`` are replaced,
    never changed in place, and ``comments``, ``outcomes`` and ``history`` only grow: what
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
    ext: dict = field(default_factory=dict)
    comments: list = field(default_factory=list)
    outcomes: list = field(default_factory=list)
    history: list = field(default_factory=list)


@dataclass
class Folded:
    """What a fold found: the decisions by id in creation order, the key of each, the chain's head and
    integrity, the log's signers and addenda, and the events it did not apply."""

    decisions: dict[str, Decision] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    head: dict = field(default_factory=lambda: {"seq": 0, "hash": GENESIS})
    integrity: dict = field(default_factory=lambda: {"ok": True})
    signers: dict[str, dict] = field(default_factory=dict)
    addenda: dict[str, str] = field(default_factory=dict)
    opened: dict[str, int] = field(default_factory=dict)
    newer: set = field(default_factory=set)  # decisions a critical event of an unknown addendum marks
    needs_newer_reader: bool = False  # a critical log event of an unknown addendum
    unknown: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    events: list = field(default_factory=list)  # every verified event, when the fold keeps them
    _led_to: dict | None = None

    @property
    def ok(self) -> bool:
        return bool(self.integrity.get("ok"))

    def get(self, key: str) -> Decision | None:
        uid = self.keys.get(key)
        return None if uid is None else self.decisions.get(uid)

    def visibility(self, decision: Decision) -> str:
        return "open" if decision.id in self.opened else "closed"

    def led_to(self, key: str) -> list[str]:
        """The keys of the decisions that follow from ``key``, in creation order."""
        if self._led_to is None:
            index: dict[str, list[str]] = {}
            for decision in self.decisions.values():
                for parent in decision.fields["follows_from"]:
                    index.setdefault(parent, []).append(decision.key)
            self._led_to = index
        return list(self._led_to.get(key, []))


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


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise Refused(message)


def _require_live(decision: Decision, what: str) -> None:
    if decision.status not in LIVE:
        raise v.refuse("decision_closed", f"{what}: the decision is {decision.status}")


def _signed_item(event: chain.Event, decision: Decision, start: tuple[int, dict], payload: dict | None) -> str:
    """A signed event's item against the decision it was signed for: its key, the revision and the
    content when the write began, and what the event records. A mismatch is a failure of the log."""
    body, header = event.body, event.header
    item, statement = body["item"], body["statement"]
    revision, fields = start
    if (item["key"] != decision.key or item["revision"] != revision
            or not matches(item["content_hash"], canonical(v.content(fields)))):
        raise chain.Failure(event.seq, "statement_mismatch", "the statement was signed for another revision or "
                                                             "content of this decision")
    for name, value in (payload or {}).items():
        if item.get(name) != value:
            raise chain.Failure(event.seq, "statement_mismatch", f"the event records another {name} than its "
                                                                 "statement signs")
    if header["kind"] == "answer":
        signed = {name: statement[name] for name in QUALITY if name in statement}
        given = {name: body[name] for name in QUALITY if name in body}
        if signed != given:
            raise chain.Failure(event.seq, "statement_mismatch", "the answer records another confidence, "
                                                                 "expectation or review date than it signs")
    return header["signature"]["key_id"]


def _signature(state: Folded, event: chain.Event, decision: Decision, start, payload, *, allowed: bool) -> str | None:
    body = event.body
    if event.header["signature"] is None:
        _require("statement" not in body and "item" not in body, "an unsigned event carries no statement")
        return None
    _require(allowed, f"a {event.kind} of this kind is never signed")
    return _signed_item(event, decision, start, payload)


def _ext(body: dict) -> dict | None:
    if "ext" not in body:
        return None
    _require(_same(lambda value: v.ext("ext", value), body["ext"]), "ext is not an ext object")
    return body["ext"]


def _ask(state: Folded, event: chain.Event) -> tuple[Decision, dict]:
    body, uid, at = event.body, event.uid, event.header["at"]
    key, given = body.get("key"), body.get("fields")
    _require(_same(lambda value: v.key("key", value), key), "an ask names its decision's key")
    _require(isinstance(given, dict) and set(given) <= set(v.FIELDS)
             and all(_same(lambda value, name=name: v.NORMALISERS[name]("fields", value), given[name]) for name in given),
             "an ask's fields are the question fields, each as its normaliser leaves it")
    _require(event.header["signature"] is None, "an ask is never signed")
    decision = state.decisions.get(uid)
    if decision is None:
        _require(key not in state.keys, "the key belongs to another decision")
        if "title" not in given or "question" not in given:
            raise v.refuse("invalid_request", "a new decision needs a title and a question")
        fields = {**v.DEFAULTS, **given}
        v.check_decision("ask", key, fields)
        decision = Decision(key=key, id=uid, fields=fields, created_at=at)
        state.decisions[uid] = decision
        state.keys[key] = uid
        return decision, {"set": sorted(given), "created": True}
    _require(decision.key == key, "an ask names its decision's own key")
    _require_live(decision, "ask")
    fields = {**decision.fields, **given}
    v.check_decision("ask", key, fields)
    _require(fields != decision.fields or "ext" in body, "an ask that changes nothing is never written")
    decision.fields = fields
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
    signer = _signature(state, event, decision, start, {"answer": {"option": parts["option"], "text": parts["text"]}},
                        allowed=not chat)
    _require_live(decision, "answer")
    option = parts["option"]
    if option is not None and option not in {item["key"] for item in decision.fields["options"]}:
        raise v.refuse("unknown_option", "answer.option names no option of this decision")
    recommended = decision.fields["recommended"]
    answer = {"option": option, "text": parts["text"], "by": by, "at": at, "signer": signer,
              "followed_recommendation": None if recommended is None else option == recommended, **quality}
    if chat:
        answer.update(quote=parts["quote"], recorded_by=parts["recorded_by"])
    decision.status, decision.answer, decision.deferred_until = "answered", answer, None
    return {name: value for name, value in answer.items() if name not in ("at", "followed_recommendation")}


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
    signer = _signature(state, event, decision, start, {"outcome": parts}, allowed=by == "ui")
    if decision.status != "answered":
        raise v.refuse("invalid_transition", f"outcome: the decision is {decision.status}, not answered")
    outcome = {**parts, "by": by, "at": at, "signer": signer}
    if by == "agent":
        outcome["agent"] = body["agent"]
    decision.outcomes = [*decision.outcomes, outcome]
    return {name: value for name, value in outcome.items() if name != "at"}


def _reveal(state: Folded, event: chain.Event, decision: Decision, start) -> dict:
    _require(event.body.get("by") == "ui", "only the user opens a decision")
    _require(event.header["visibility"] == "open", "a reveal's own header is open")
    if state.opened.get(decision.id, event.seq) < event.seq:
        raise v.refuse("already_open", "reveal: the decision is open already, and opening is once")
    signer = _signature(state, event, decision, start, None, allowed=True)
    state.opened.setdefault(decision.id, event.seq)  # a writer's draft learns it here, the fold from the header
    decision.opened_at = event.header["at"]
    return {"signer": signer}


def apply_event(state: Folded, event: chain.Event, start: tuple[int, dict] | None = None) -> None:
    """Apply one verified event, or raise before changing anything: Refused or a DecisionError (the
    writers' code) for an event the writers would refuse, chain.Failure for a statement that does not
    match. ``start`` is the decision's revision and fields when its write began."""
    header, body = event.header, event.body
    kind, at = header["kind"], header["at"]
    if kind in spec.LOG_KINDS:
        return
    if kind not in spec.DECISION_KINDS:
        state.unknown.append({"seq": event.seq, "kind": kind, "uid": event.uid})
        return
    lenient = any(not addendum_known(state, addendum) for addendum in header["uses"])
    if header.get("critical") and lenient:
        return  # its decision is marked needs_newer_reader; nothing is guessed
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
        if kind not in ("answer", "outcome", "reveal"):
            _require(header["signature"] is None, f"a {kind} is never signed")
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
            entry = {"text": body["text"]}
            decision.comments = [*decision.comments, {"text": body["text"], "at": at}]
        elif kind == "reopen":
            if decision.status != "answered":
                raise v.refuse("invalid_transition", f"reopen: the decision is {decision.status}, not answered")
            entry = {}
            decision.status, decision.answer = "open", None
        elif kind == "outcome":
            entry = _outcome(state, event, decision, start)
        else:
            entry = _reveal(state, event, decision, start)
    if ext is not None:
        decision.ext = {**decision.ext, **ext}
        entry["ext"] = ext
    decision.revision += 1
    decision.updated_at = at
    decision.history = [*decision.history, {"kind": kind, "at": at, "seq": event.seq, **entry}]


def _snapshot(state: Folded, uid: str | None) -> Callable[[], None]:
    """What puts one decision back as it is now, for a batch that fails part-way."""
    decision = state.decisions.get(uid) if uid else None
    if decision is None:
        def forget() -> None:
            dropped = state.decisions.pop(uid, None) if uid else None
            if dropped is not None and state.keys.get(dropped.key) == uid:
                del state.keys[dropped.key]
        return forget
    kept = (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
            decision.deferred_until, decision.opened_at, decision.ext, decision.comments, decision.outcomes,
            decision.history)

    def undo() -> None:
        (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
         decision.deferred_until, decision.opened_at, decision.ext, decision.comments, decision.outcomes,
         decision.history) = kept
    return undo


def apply_batch(state: Folded, batch: list[chain.Event]) -> None:
    """Apply every event of a batch, or none of them: a refused event undoes the ones before it, and
    so does a chain.Failure, which then ends the fold with the state the earlier batches made."""
    undo: list[Callable[[], None]] = []
    starts: dict[str, tuple[int, dict]] = {}
    unknown = len(state.unknown)
    try:
        for event in batch:
            uid = event.uid
            if uid is not None and uid not in starts:
                starts[uid] = start_of(state, uid)
            restore = _snapshot(state, uid)
            apply_event(state, event, starts.get(uid))
            undo.append(restore)
        _revealed_as_signed(state, batch)
    except (KeyError, TypeError, ValueError, chain.Failure):
        for restore in reversed(undo):
            restore()
        del state.unknown[unknown:]
        raise


def _revealed_as_signed(state: Folded, batch: list[chain.Event]) -> None:
    """An answer signed with reveal: true opens its decision in the same write."""
    revealed = {event.uid for event in batch if event.kind == "reveal"}
    for event in batch:
        statement = event.body.get("statement") if event.body else None
        if (event.kind == "answer" and isinstance(statement, dict) and statement.get("reveal") is True
                and event.uid not in revealed):
            raise chain.Failure(event.seq, "statement_mismatch", "an answer signed to open its decision is not "
                                                                 "opened in the same write")


def fold(records: Iterable, *, shared: bool = False, keep_events: bool = False,
         verifier: chain.Verifier | None = None) -> Folded:
    """Every decision by id, in the order they were created, from the verified batches that apply.
    ``shared`` reads an export, where closed events have no body: nothing is applied then, and only
    the chain, the commitments of the bodies it holds and the signatures are checked. A writer passes
    its own ``verifier`` and keeps it, to check its new lines after the ones read."""
    verifier = verifier or chain.Verifier(shared=shared)
    state = Folded()
    state.opened = verifier.opened  # header facts, kept by the verifier as it goes
    state.addenda = verifier.addenda
    run: list[chain.Event] = []
    for record in records:
        try:
            event = verifier.check(record)
        except chain.Failure as failure:
            state.integrity = failure.as_dict()
            break
        if keep_events:
            state.events.append(event)
        header = event.header
        if header.get("critical") and any(not verifier.knows(addendum) for addendum in header["uses"]):
            if event.uid is None:
                state.needs_newer_reader = True
            else:
                state.newer.add(event.uid)
        if shared:
            continue
        if header["seq"] == header["batch"]:
            if run:
                state.skipped.append({"seq": run[0].seq, "reason": "torn", "events": len(run)})
            run = [event]
        elif run and run[0].header["batch"] == header["batch"] and run[0].header["of"] == header["of"]:
            run.append(event)
        else:
            state.skipped.append({"seq": event.seq, "reason": "batch_mismatch", "events": 1})
            run = []
            continue
        if len(run) == header["of"]:
            try:
                apply_batch(state, run)
            except chain.Failure as failure:
                state.integrity = failure.as_dict()
                break
            except (KeyError, TypeError, ValueError) as error:
                state.skipped.append({"seq": run[0].seq, "reason": getattr(error, "code", "refused"),
                                      "events": len(run)})
            run = []
    state.head = verifier.head
    state.signers = {key: {name: signer[name] for name in ("key_id", "public_key", "label", "created_at", "seq")}
                     for key, signer in verifier.signers.items()}
    state.opened, state.addenda = dict(verifier.opened), dict(verifier.addenda)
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
    """A decision as the Decisions tab draws it: every field, without the history."""
    fields = decision.fields
    return {"key": decision.key, "id": decision.id, "status": decision.status, "revision": decision.revision,
            "due": due(decision, now), "review_due": review_due(decision, now),
            "visibility": state.visibility(decision), "opened_at": decision.opened_at,
            "needs_newer_reader": decision.id in state.newer,
            "created_at": decision.created_at, "updated_at": decision.updated_at,
            "title": fields["title"], "question": fields["question"], "context": fields["context"],
            "options": [dict(item) for item in fields["options"]], "recommended": fields["recommended"],
            "recommendation": fields["recommendation"], "recommended_by": fields["recommended_by"],
            "group": fields["group"], "priority": fields["priority"], "blocks": list(fields["blocks"]),
            "depends_on": list(fields["depends_on"]), "follows_from": list(fields["follows_from"]),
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
        item["answer"] = {name: decision.answer[name] for name in ("option", "by", "at", "signer")}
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

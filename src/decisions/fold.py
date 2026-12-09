"""The queue's state, folded from its events on every read, and the views the readers take of it.

The events of one write share a ``batch`` id and are numbered ``seq`` 0 to ``of`` - 1: a batch applies
whole or not at all, so a write torn part-way, a batch whose head was lost and one holding an event
the writers would refuse apply none of their events. A line that is not one of the writers' events (a
hand edit, a torn write, a foreign record) is skipped, and so is the rest of its batch. The rules an
event is held to here are the ones ``store.py`` checks before writing it: ``apply_event`` is the same
function for both.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from src.decisions import validation as v

# The kinds of event; an accepted recommendation is an answer, and so is one recorded from the chat.
EVENT_OPS = ("ask", "withdraw", "answer", "defer", "comment", "reopen")
ANSWER_BY = ("ui", "chat")
LIVE = ("open", "deferred")


@dataclass
class Decision:
    """One decision as its applied events left it. ``fields`` and ``answer`` are replaced, never
    changed in place, and ``comments`` and ``history`` only grow: what ``_snapshot`` relies on."""

    key: str
    id: str
    fields: dict
    created_at: str
    status: str = "open"
    revision: int = 0
    updated_at: str = ""
    answer: dict | None = None
    deferred_until: str | None = None
    comments: list = field(default_factory=list)
    history: list = field(default_factory=list)


def due(decision: Decision, now: float) -> bool:
    """A deferred decision whose time has come: it is listed with the open ones."""
    return (decision.status == "deferred" and decision.deferred_until is not None
            and v.seconds(decision.deferred_until) <= now)


# --- well-formed events ---------------------------------------------------------------------------


def _same(normalise: Callable, value: object) -> bool:
    """Whether ``value`` is already what ``normalise`` makes of it."""
    try:
        return normalise(value) == value
    except (TypeError, ValueError):
        return False


def _payload_ok(event: dict) -> bool:
    op = event["op"]
    if op == "ask":
        fields = event.get("fields")
        return (isinstance(fields, dict) and set(fields) <= set(v.FIELDS)
                and all(_same(lambda value, name=name: v.NORMALISERS[name]("fields", value), fields[name])
                        for name in fields))
    if op == "withdraw":
        return _same(lambda value: v.text("reason", value, v.REASON_MAX), event.get("reason"))
    if op == "answer":
        chat = event.get("by") == "chat"
        if event.get("by") not in ANSWER_BY:
            return False
        if not chat and ("quote" in event or "recorded_by" in event):
            return False
        parts = {name: event.get(name) for name in ("option", "text", "quote", "recorded_by") if name in event}
        try:
            return v.answer_parts("answer", parts, chat=chat) == parts
        except ValueError:
            return False
    if op == "defer":
        return v.is_stamp(event.get("until"))
    if op == "comment":
        return _same(lambda value: v.text("text", value, v.COMMENT_MAX, required=True), event.get("text"))
    return True  # reopen carries nothing more


def well_formed(record: object) -> bool:
    """A line one of the writers could have written: its header, and a payload each normaliser leaves
    as it is. The key is never trusted alone: a line whose id is not its key's would attach an event to
    another decision."""
    if not isinstance(record, dict) or record.get("v") != v.FORMAT_VERSION or record.get("op") not in EVENT_OPS:
        return False
    header = (isinstance(record.get("id"), str) and v.ID.fullmatch(record["id"])
              and isinstance(record.get("key"), str) and v.KEY.fullmatch(record["key"])
              and isinstance(record.get("event"), str) and v.EVENT_ID.fullmatch(record["event"])
              and isinstance(record.get("batch"), str) and v.EVENT_ID.fullmatch(record["batch"])
              and v.is_stamp(record.get("at")))
    if not header or record["id"] != v.decision_id(record["key"]):
        return False
    seq, of = record.get("seq"), record.get("of")
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in (seq, of)):
        return False
    return 0 <= seq < of <= v.IMPORT_MAX_OPS and _payload_ok(record)


def batches(records: Iterable) -> Iterable[list[dict]]:
    """The complete batches, each as its events in order. A run that breaks off (a torn write, a
    foreign line in between, the next batch starting) is dropped; so is a tail without its head."""
    run: list[dict] = []
    for record in records:
        if not well_formed(record):
            run = []
            continue
        if run and (record["batch"] != run[0]["batch"] or record["of"] != run[0]["of"]
                    or record["seq"] != len(run)):
            run = []
        if not run and record["seq"] != 0:
            continue
        run.append(record)
        if len(run) == record["of"]:
            yield run
            run = []


# --- applying an event ------------------------------------------------------------------------------


def _require_live(decision: Decision, what: str) -> None:
    if decision.status not in LIVE:
        raise v.refuse("decision_closed", f"{what}: the decision is {decision.status}")


def apply_event(decisions: dict[str, Decision], event: dict) -> None:
    """Apply one well-formed event, or raise a ValueError before changing anything (a DecisionError,
    with the writers' code, is one)."""
    op, at = event["op"], event["at"]
    decision = decisions.get(event["id"])
    entry = {"op": op, "at": at, "event": event["event"]}
    if op == "ask":
        given = event["fields"]
        if decision is None:
            if "title" not in given or "question" not in given:
                raise v.refuse("invalid_request", "a new decision needs a title and a question")
            fields = {**v.DEFAULTS, **given}
            v.check_decision("ask", event["key"], fields)
        else:
            _require_live(decision, "ask")
            fields = {**decision.fields, **given}
            v.check_decision("ask", event["key"], fields)
            if fields == decision.fields:
                raise ValueError("an ask that changes nothing is never written")
        entry.update(set=sorted(given), created=decision is None)
        if decision is None:
            decision = decisions[event["id"]] = Decision(key=event["key"], id=event["id"], fields=fields, created_at=at)
        else:
            decision.fields = fields
    elif decision is None:
        raise v.refuse("unknown_decision", f"{op}: no decision has this key")
    elif op == "withdraw":
        _require_live(decision, "withdraw")
        entry["reason"] = event["reason"]
        decision.status, decision.deferred_until = "withdrawn", None
    elif op == "answer":
        _require_live(decision, "answer")
        option = event.get("option")
        if option is not None and option not in {item["key"] for item in decision.fields["options"]}:
            raise v.refuse("unknown_option", "answer.option names no option of this decision")
        answer = {"option": option, "text": event["text"], "by": event["by"], "at": at}
        if event["by"] == "chat":
            answer.update(quote=event["quote"], recorded_by=event["recorded_by"])
        entry.update({name: value for name, value in answer.items() if name != "at"})
        decision.status, decision.answer, decision.deferred_until = "answered", answer, None
    elif op == "defer":
        _require_live(decision, "defer")
        until = event["until"]
        if not v.seconds(at) < v.seconds(until) <= v.seconds(at) + v.DEFER_MAX_SECONDS:
            raise v.refuse("invalid_request", "defer.until is in the future and at most 90 days ahead")
        entry["until"] = until
        decision.status, decision.deferred_until = "deferred", until
    elif op == "comment":
        entry["text"] = event["text"]
        decision.comments.append({"text": event["text"], "at": at})
    elif op == "reopen":
        if decision.status != "answered":
            raise v.refuse("invalid_transition", f"reopen: the decision is {decision.status}, not answered")
        decision.status, decision.answer = "open", None
    else:
        raise ValueError(op)
    decision.revision += 1
    decision.updated_at = at
    decision.history.append(entry)


def _snapshot(decisions: dict[str, Decision], decision_id: str) -> Callable[[], None]:
    """What puts one decision back as it is now, for a batch that fails part-way."""
    decision = decisions.get(decision_id)
    if decision is None:
        return lambda: decisions.pop(decision_id, None)
    kept = (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
            decision.deferred_until, len(decision.comments), len(decision.history))

    def undo() -> None:
        (decision.fields, decision.status, decision.revision, decision.updated_at, decision.answer,
         decision.deferred_until, comments, history) = kept
        del decision.comments[comments:]
        del decision.history[history:]
    return undo


def apply_batch(decisions: dict[str, Decision], batch: list[dict]) -> None:
    """Apply every event of a batch, or none of them: a failing event undoes the ones before it."""
    undo: list[Callable[[], None]] = []
    try:
        for event in batch:
            restore = _snapshot(decisions, event["id"])
            apply_event(decisions, event)
            undo.append(restore)
    except (KeyError, TypeError, ValueError):
        for restore in reversed(undo):
            restore()
        raise


def fold(records: Iterable) -> dict[str, Decision]:
    """Every decision by id, in the order they were created, from the batches that apply."""
    decisions: dict[str, Decision] = {}
    for batch in batches(records):
        try:
            apply_batch(decisions, batch)
        except (KeyError, TypeError, ValueError):
            continue
    return decisions


# --- views ----------------------------------------------------------------------------------------


def listed(decision: Decision, status: str, now: float) -> bool:
    """Whether a listing for ``status`` shows the decision: ``open`` also shows the deferred ones
    that are due, ``all`` shows everything."""
    if status == "all" or decision.status == status:
        return True
    return status == "open" and due(decision, now)


def ordered(decisions: Iterable[Decision]) -> list[Decision]:
    """Priority now first, then the decisions that block something, then the oldest."""
    return sorted(decisions, key=lambda item: (v.PRIORITIES.index(item.fields["priority"]),
                                               not item.fields["blocks"], item.created_at, item.key))


def _answer(answer: dict | None) -> dict | None:
    return None if answer is None else dict(answer)


def card(decision: Decision, now: float) -> dict:
    """A decision as the Decisions tab draws it: every field, without the history."""
    fields = decision.fields
    return {"key": decision.key, "id": decision.id, "status": decision.status, "revision": decision.revision,
            "due": due(decision, now), "created_at": decision.created_at, "updated_at": decision.updated_at,
            "title": fields["title"], "question": fields["question"], "context": fields["context"],
            "options": [dict(item) for item in fields["options"]], "recommended": fields["recommended"],
            "recommendation": fields["recommendation"], "recommended_by": fields["recommended_by"],
            "group": fields["group"], "priority": fields["priority"], "blocks": list(fields["blocks"]),
            "depends_on": list(fields["depends_on"]), "links": [dict(item) for item in fields["links"]],
            "source": dict(fields["source"]), "answer": _answer(decision.answer),
            "deferred_until": decision.deferred_until,
            "comments": [dict(item) for item in decision.comments]}


def record(decision: Decision, now: float) -> dict:
    """The whole decision: its card and its events, oldest first (an ask names the fields it set)."""
    return {**card(decision, now), "history": [dict(item) for item in decision.history]}


def compact(decision: Decision, now: float) -> dict:
    """One line of decision_view's listing."""
    item = {"key": decision.key, "id": decision.id, "title": decision.fields["title"],
            "group": decision.fields["group"], "priority": decision.fields["priority"], "status": decision.status,
            "due": due(decision, now), "recommended": decision.fields["recommended"],
            "updated_at": decision.updated_at, "blocks": len(decision.fields["blocks"])}
    if decision.answer is not None:
        item["answer"] = {name: decision.answer[name] for name in ("option", "by", "at")}
    return item


def counts(decisions: Iterable[Decision], now: float) -> dict[str, int]:
    """By status, with ``open`` counting the due ones too; ``now`` and ``blocking`` count what is open."""
    found = {status: 0 for status in v.STATUSES}
    found.update(due=0, now=0, blocking=0)
    for decision in decisions:
        found[decision.status] += 1
        waiting = decision.status == "open" or due(decision, now)
        if decision.status == "deferred" and waiting:
            found["due"] += 1
            found["open"] += 1
        if waiting:
            found["now"] += decision.fields["priority"] == "now"
            found["blocking"] += bool(decision.fields["blocks"])
    return found

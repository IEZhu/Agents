"""Append-only per-task work maps: the parent's top-down view of delegated stages.

One JSON line per event in ``<workspace>/data/workmap/<key>.jsonl``, where ``key`` is the
first 16 hexadecimal characters of the SHA-256 of the task ID, and the exact text of each
submitted result in ``<key>.results.jsonl`` beside it. The map's state is never stored: it
is folded from the events on every read. The events of one change are written together and
each carries the change's last revision (``commit``), so a write torn part-way applies none
of them. The parent writes structure and its own statuses through ``apply``; only the server
records preparation, results and verdicts.

Beside the events the log holds usage records (#893): what the server counted of a recorded
submission, the usage counters of the worker's transcript it was read from, with the codes an
invalid one was rejected with. A usage record is a line without a revision. It is no event, so
it changes no status, level or revision, and a server that predates it skips the line as it
skips any other line that is no event; the fold gives it to its node as ``usage``. Of an
attempt's records the node shows a valid submission's before any invalid one's, and of those
the one read furthest into the transcript (``_usage_rank``); a record that would not be shown
is not written, so an attempt's usage never moves backwards.

The whole log stays within ``MAX_STORE_BYTES``, which is all a read accepts, as before usage
records: a server that predates them reads every log this one writes. Of that cap the usage
records may hold ``USAGE_MAX_BYTES`` and everything else the rest (``_events_budget``). An
event is charged only for what is no usage record, so it is taken or refused whatever the
usage records hold, and none of them ever takes room from an event.
"""
from __future__ import annotations

import contextlib
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import time
from typing import Callable
from urllib.parse import urlsplit

from src import safe_store, transcript_usage
from src.safe_store import StoreError

FORMAT_VERSION = 1
# All a file of the store may hold, and all a read accepts. It bounds a map's log whole, usage
# records included, as it did before there were any, so a server that predates them still
# reads every log (#1048).
MAX_STORE_BYTES = 20 * 1024 * 1024
# The share of MAX_STORE_BYTES that the usage records of a log may hold. Everything else the log
# holds has the rest (``_events_budget``) and is charged only for the bytes that are no usage
# record, so an event fits or not whatever the usage records hold.
USAGE_MAX_BYTES = 1024 * 1024
# No usage record is longer than this: the longest the writer admits takes just over 10,000
# bytes (twenty codes of eighty characters that each take six bytes). A record is written only
# while the budget has room for one of this size, so whether the budget is spent never depends
# on which record asks, and a view can say so from the log alone.
USAGE_RECORD_MAX = 16 * 1024
DIRECTORY = ("data", "workmap")
MAX_OPS = 50
LIST_LIMIT = 20  # maps the list view reads, the most recently written first
TITLE_MAX = 120
SUMMARY_MAX = 300
QUESTION_MAX = 300
REASON_MAX = 300
REF_MAX = 300
INVALID_LIMIT = 5
NODE_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAP_FILE = re.compile(r"[0-9a-f]{16}\.jsonl")
# The time _iso stamps on every event, and who may write one: the views take no other value.
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
AUTHORS = ("parent", "server")
NODE_KINDS = ("goal", "stage", "decision", "question")
RISKS = ("routine", "load_bearing", "critical")
EDGE_TYPES = ("depends_on", "verifies", "supersedes", "contradicts")
PARENT_STATUSES = ("planned", "accepted", "done", "refuted", "superseded", "blocked")
SERVER_STATUSES = ("prepared", "validated", "needs_attention", "verified", "disputed")
REASONED = ("done", "refuted", "superseded", "blocked")
PREPARABLE = ("planned", "prepared", "needs_attention", "disputed")
SETTLED = ("validated", "verified", "accepted")
# What a dependant may build on, at the level settled() asks for: a settled node, or work done before
# the map or outside it (done), which the parent records with a reason and a reference. No worker of
# the map made a done node, so it holds no result: it is never validated or verified, never a
# package's input and never what a verifier checks.
BUILDS_ON = SETTLED + ("done",)
# What a done node points to, in a form someone can check: an https link (a GitHub issue or pull
# request, or any other page), which _is_https reads with urllib.parse, owner/repo#12 for an issue or
# pull request, or a commit or a journal entry id (7 to 40 lowercase hex digits; an entry id has 12).
REF = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*|[0-9a-f]{7,40}")
# The host name of an https ref: labels of letters and digits, with hyphens or underscores inside
# them, joined by dots, with a dot at the end allowed. An address in brackets is read by ipaddress.
_LABEL = r"[^\W_](?:[\w-]*[^\W_])?"
HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.?")
# The files the shared service's update keeps in its state directory until it commits
# (src/daemon/update.py): written before the service stops, removed once the new version passed its
# probation. That version serves meanwhile, and until the files go, a failed probation or recover
# puts the previous version back over the same logs.
UPDATE_FILES = ("maintenance.json", "transaction.json")
# What a package's input may be: a settled node, or a disputed one, whose second verifier
# needs the disputed result itself.
INPUT_STATUSES = SETTLED + ("disputed",)
VERDICT_TARGETS = ("validated", "verified", "disputed")
UNSETTLING = ("refuted", "superseded", "disputed")
LEVELS = ("V0", "V1", "V2", "V3", "V4")
COMPLEXITIES = ("low", "standard", "high")
# Why a node's work failed, as its parent tags it with update_node: triage for the frequency report
# (failure_report.py) and never a gate. The set is closed, so shares compare from period to period.
FAILURE_CLASSES = ("specification_violation", "step_repetition", "context_loss", "no_clarification", "task_drift",
                   "reasoning_action_mismatch", "premature_stop", "no_verification", "wrong_verification",
                   "infrastructure")
OPERATIONS = {
    "add_node": {"op", "id", "kind", "title", "summary", "risk"},
    "update_node": {"op", "id", "title", "summary", "risk", "status", "reason", "ref", "level", "failure_class"},
    "add_edge": {"op", "from", "to", "type"},
    "remove_edge": {"op", "from", "to", "type"},
    "carry": {"op", "from", "except"},
    "set_title": {"op", "title"},
    "close": {"op"},
}
# What a carry leaves in the map it copies from, in the order its answer names them; the answer
# counts every id of a list and names at most CARRY_LISTED of them.
LEFT_OUT = ("except", "settled", "refuted", "superseded")
CARRY_LISTED = 50
# The most bytes the one write of a call that carries may hold, its commit and the newline that ends
# a torn last line before it: a twentieth of the log's cap. The parent's other operations write at
# most one event each, MAX_OPS to a call, while a carry writes one per copied node and edge, and one
# more for each node that arrives blocked. A write torn part-way applies none of its events but
# leaves its bytes in the log, so this bounds what one carry, written or torn, takes from the room
# the map's running attempts record their results in.
CARRY_MAX_BYTES = MAX_STORE_BYTES // 20
CARRY_NAMED = 10  # the ids a carry's refusal names before it counts the rest
# The statuses that wait for a decision. A carry copies such a node blocked, with a reason that names
# where it was, so that no view offers it as ready before the parent has looked. A done node is copied
# only while it waits for the user's V4 (settled()): as planned, its finished work would be done again.
CARRY_BLOCKED = ("needs_attention", "disputed", "done")
# The statuses a carry's answer names its copied nodes by: each one the copy replaces.
CARRY_WAS = ("prepared", "validated", "needs_attention", "verified", "disputed", "accepted", "done")
# The keys of a carried node's origin: the map it came from, that map's revision, and the node's
# status and complexity there.
ORIGIN_KEYS = ("from", "revision", "status", "complexity")
# Above any revision a map reaches, since each one is a line of a log of at most MAX_STORE_BYTES. A
# bound of its own, so that lowering that cap never unreads an origin already written.
ORIGIN_REVISION_MAX = 10 ** 9

# One error type for the tools and the binding to catch; codes tell the cases apart.
WorkmapError = StoreError


def map_key(task_id: str) -> str:
    """The file name stem: a hash, so a task ID's dots and colons never reach the file system."""
    return hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _task_id(value: object) -> str:
    if not isinstance(value, str) or not TASK_ID.fullmatch(value):
        raise WorkmapError("invalid_request", "task_id is 1 to 128 letters, digits, '_', '.', ':' or '-', "
                                              "starting with a letter or digit")
    return value


def _node_id(value: object, where: str) -> str:
    if not isinstance(value, str) or not NODE_ID.fullmatch(value):
        raise WorkmapError("invalid_request", f"{where}: a node id is 1 to 40 characters of a-z, 0-9 and "
                                              "'-', starting and ending with a letter or digit")
    return value


def _text(where: str, value: object, limit: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise WorkmapError("invalid_request", f"{where} is required text")
    value = " ".join(value.split())
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate: the record could not be written
        raise WorkmapError("invalid_request", f"{where} holds a character UTF-8 cannot encode") from None
    if len(value) > limit:
        raise WorkmapError("invalid_request", f"{where} is {len(value)} characters; at most {limit}")
    return value


def _choice(where: str, value: object, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise WorkmapError("invalid_request", f"{where} must be one of {', '.join(allowed)}; got {value!r}")
    return value


def _ref(where: str, value: object) -> str:
    """The reference of a done node, as _is_ref reads it; the reason carries the words."""
    value = _text(where, value, REF_MAX)
    if not _is_ref(value):
        raise WorkmapError("invalid_request", f"{where} is one reference someone can check: a commit (7 to 40 hex "
                                              "digits), a journal entry id (12 hex digits), owner/repo#12, or an "
                                              "https link such as a GitHub issue or pull request")
    return value


@dataclass
class WorkMap:
    """A map's state, folded from its events; ``nodes`` keeps creation order.

    ``edges`` keeps the order the edges were added in. ``add_edge`` and ``remove_edge`` change it
    together with an index beside it, so ``has_edge``, ``targets`` and ``sources`` scan no edge list:
    the fold checks every new depends_on edge for a cycle, which would otherwise walk the whole list
    once per node it reaches, and a log of a few thousand edges took seconds to fold.
    """

    task_id: str
    revision: int = 0
    closed: bool = False
    title: str | None = None  # what set_title called the map last; view.map_title names one without it
    nodes: dict[str, dict] = field(default_factory=dict)
    edges: list[tuple[str, str, str]] = field(default_factory=list)
    invalid: dict[str, int] = field(default_factory=dict)
    # The codes of each contract's last invalid submission.
    invalid_codes: dict[str, list[str]] = field(default_factory=dict)
    # The contracts that have a result: neither a second result nor an invalid count follows one.
    resulted: set[str] = field(default_factory=set)
    updated: str = ""  # when the last applied event was written, as the store stamps it
    # Every contract prepared on the map, in order: its revision -> (node id, attempt id). The node
    # keeps only its current attempt in ``refs``; a usage record names any attempt it ever ran.
    contracts: dict[str, tuple[str, str]] = field(default_factory=dict)
    # The bytes the log's usage records hold, which their budget is measured by (``usage_spent``).
    usage_bytes: int = 0
    # The index of ``edges``: the set, targets by (source, type) and sources by (target, type), each in
    # edge order. ``_indexed`` is how many edges it covers; a map built with an edge list rebuilds it.
    _set: set = field(default_factory=set, init=False, repr=False, compare=False)
    _out: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _in: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _indexed: int = field(default=0, init=False, repr=False, compare=False)

    def _index(self) -> None:
        if self._indexed == len(self.edges) and len(self._set) == len(self.edges):
            return
        self._set, self._out, self._in = set(), {}, {}
        for source, target, kind in self.edges:
            self._set.add((source, target, kind))
            self._out.setdefault((source, kind), []).append(target)
            self._in.setdefault((target, kind), []).append(source)
        self._indexed = len(self.edges)

    def has_edge(self, edge: tuple[str, str, str]) -> bool:
        self._index()
        return edge in self._set

    def add_edge(self, edge: tuple[str, str, str]) -> None:
        self._index()
        source, target, kind = edge
        self.edges.append(edge)
        self._set.add(edge)
        self._out.setdefault((source, kind), []).append(target)
        self._in.setdefault((target, kind), []).append(source)
        self._indexed += 1

    def remove_edge(self, edge: tuple[str, str, str]) -> None:
        self._index()
        source, target, kind = edge
        self.edges.remove(edge)
        self._set.discard(edge)
        self._out[(source, kind)].remove(target)
        self._in[(target, kind)].remove(source)
        self._indexed -= 1

    def _pop_edge(self, edge: tuple[str, str, str]) -> None:
        """Take back the edge ``add_edge`` added last (an undone commit)."""
        self._index()
        if not self.edges or self.edges[-1] != edge:
            self.remove_edge(edge)
            return
        source, target, kind = self.edges.pop()
        self._set.discard(edge)
        self._out[(source, kind)].pop()
        self._in[(target, kind)].pop()
        self._indexed -= 1

    def _set_edges(self, edges: list[tuple[str, str, str]]) -> None:
        """Put back an edge list exactly as it was, order included (an undone commit); reindexes."""
        self.edges[:] = edges
        self._indexed = -1

    def targets(self, node_id: str, edge_type: str) -> list[str]:
        self._index()
        return list(self._out.get((node_id, edge_type), ()))

    def sources(self, node_id: str, edge_type: str) -> list[str]:
        self._index()
        return list(self._in.get((node_id, edge_type), ()))


class EdgeIndex:
    """A map's edges by node and type, built in one pass: what a view asks of every node.

    It answers the same lists as ``WorkMap.targets`` and ``sources``, in edge order, from the
    snapshot it was built from, and never writes to the map: a map rebuilds its own index in place
    when it is out of date, and the web views read maps that ``web.FoldCache`` shares between
    threads.
    """

    def __init__(self, workmap: WorkMap):
        self._targets: dict[tuple[str, str], list[str]] = {}
        self._sources: dict[tuple[str, str], list[str]] = {}
        for source, target, kind in workmap.edges:
            self._targets.setdefault((source, kind), []).append(target)
            self._sources.setdefault((target, kind), []).append(source)

    def targets(self, node_id: str, edge_type: str) -> list[str]:
        return self._targets.get((node_id, edge_type), [])

    def sources(self, node_id: str, edge_type: str) -> list[str]:
        return self._sources.get((node_id, edge_type), [])


# What a node holds of its attempt: the result's fields, and the failure class its parent tagged the
# attempt with. A new preparation sets them back to these values.
NO_RESULT = {"checks": None, "findings": None, "limitations": 0, "handback": None, "result_status": None,
             "question": None, "escalation": None, "failure_class": None}


def _new_node(event: dict) -> dict:
    # planned_summary is the parent's own summary: a result replaces summary, a new attempt restores it.
    # carried is where a carry copied the node from, None for a node the parent added here. A carried
    # node keeps the complexity it was prepared with there: once high, it still needs V3. ref is a done
    # node's reference, kept apart from the attempt's refs.
    origin = dict(event["carried"]) if "carried" in event else None
    return {"id": event["id"], "kind": event["kind"], "title": event["title"], "summary": event["summary"],
            "planned_summary": event["summary"], "risk": event["risk"], "status": "planned", "level": "V0",
            "reason": None, "ref": None, "complexity": origin["complexity"] if origin else None, "refs": {},
            **NO_RESULT, "changed": event["rev"], "carried": origin}


def _higher(kept: str | None, prepared: object) -> str | None:
    """The higher of two complexities: a node once prepared as high keeps needing V3."""
    def rank(value: object) -> int:
        return COMPLEXITIES.index(value) if value in COMPLEXITIES else -1
    return prepared if rank(prepared) > rank(kept) else kept


_VALUES = {"kind": NODE_KINDS, "risk": RISKS, "type": EDGE_TYPES, "level": LEVELS,
           "status": PARENT_STATUSES + SERVER_STATUSES, "failure_class": FAILURE_CLASSES}
# The only enum fields an event may carry as null: an invalid count that changes no status, a
# verdict that leaves the level alone, a package prepared without a complexity.
_NULLABLE = {("invalid", "status"), ("verdict", "level"), ("prepared", "complexity")}


def _is_text(value: object, *, optional: bool = False) -> bool:
    return isinstance(value, str) or (optional and value is None)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_line(value: object, limit: int, *, allow_empty: bool = False) -> bool:
    """Text as the writers leave it (_text, and the binding's _cut): one line of single spaces, at
    most ``limit`` characters, encodable as UTF-8, and not empty unless the field may be. A view
    renders each such field on one line, so anything else would break or forge the lines around it."""
    if not isinstance(value, str) or value != " ".join(value.split()) or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return allow_empty or bool(value)


# The status and level a result gives its node, as outcome_of chooses them.
_RESULT_OUTCOMES = {("validated", "V1"), ("validated", "V2"), ("needs_attention", "V0")}
# What workmap_submit records as the way a result came back: the full hand-back or the one line.
HANDBACKS = ("full", "line")
# An invalid submission keeps at most this many validation codes, each as long as
# ValidationError.code allows (src/schemas/subagent.py); the node view joins them on one line.
CODES_KEPT = 20
CODE_MAX = 80


# A contract revision and a result hash are 64 lowercase hex digits (Revision in
# src/schemas/subagent.py); an attempt id has a task id's form; a review's findings count the
# severities a finding may carry.
REVISION = re.compile(r"[a-f0-9]{64}")
SEVERITIES = ("critical", "high", "medium", "low", "info")


def _is_revision(value: object) -> bool:
    return isinstance(value, str) and REVISION.fullmatch(value) is not None


def _is_identifier(value: object) -> bool:
    return isinstance(value, str) and TASK_ID.fullmatch(value) is not None


def _package_problem(contract_revision: object, attempt_id: object, inputs: object) -> str | None:
    """Why a prepared package's references are not what get_subagent_context gives, or None: a
    contract revision of 64 hex digits, an attempt id of a task id's form, and inputs that pin
    node ids to result hashes."""
    if not _is_revision(contract_revision):
        return "a contract revision is 64 lowercase hex digits"
    if not _is_identifier(attempt_id):
        return "an attempt id has a task id's form"
    if inputs is not None and not (isinstance(inputs, dict) and all(
            isinstance(key, str) and NODE_ID.fullmatch(key) and _is_revision(value) for key, value in inputs.items())):
        return "inputs pin node ids to 64-hex result hashes"
    return None


def _text_sha256(text: object) -> str | None:
    """The SHA-256 the validator gives a result text (its UTF-8 bytes), or None for no text."""
    if not isinstance(text, str):
        return None
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return None


def _codes_ok(codes: object) -> bool:
    return (isinstance(codes, list) and len(codes) <= CODES_KEPT
            and all(_is_line(code, CODE_MAX) for code in codes))


# What marks a line of the log as a usage record instead of an event.
USAGE_OP = "usage"


def _is_usage_record(record: object) -> bool:
    """Whether a line is a usage record as ``record_usage`` writes one: no revision, a node id, a
    contract revision, a verdict with rejection codes only when it is invalid, and usage counters
    of the counted form."""
    return (isinstance(record, dict) and record.get("op") == USAGE_OP and "rev" not in record
            and isinstance(record.get("id"), str) and _is_revision(record.get("contract_revision"))
            and isinstance(record.get("valid"), bool) and _codes_ok(record.get("rejection_codes"))
            and not (record["valid"] and record["rejection_codes"])
            and transcript_usage.is_usage(record.get("counters")))


def _usage_rank(valid: bool, counters: dict) -> tuple:
    """Which of two usage records of one contract a node shows: a valid submission's before any
    invalid one's, and of two alike the one further on, by its counters as a later read of the
    same transcript raises them: the responses first, then the other counts in the order they
    are stored, then the duration.

    A record names no transcript, so the counters alone cannot tell a later read of one
    transcript from another worker's. Validity can: a contract holds at most one result, so
    its valid records are all reads of a transcript that ends in that result, while an invalid
    submission may come from any transcript, with more responses than the accepted one
    (#1048). Among invalid records the counters still decide, whichever transcript they are of.
    """
    duration = counters["duration_s"]
    return (valid, *(counters[name] for name in transcript_usage.COUNT_FIELDS), -1 if duration is None else duration)


def _line(record: dict) -> str:
    """One record as a line of the log."""
    return json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"


def _usage_bytes(records: list) -> int:
    """The bytes the usage records among ``records`` hold in their log, each counted as the line
    the writer wrote for it; a line of another spelling counts as its record written that way."""
    total = 0
    for record in records:
        if _is_usage_record(record):
            try:
                total += len(_line(record).encode("utf-8", "surrogatepass"))
            except RecursionError:  # a foreign line nested too deep to write again: it counts nothing
                continue
    return total


def _events_budget() -> int:
    """The most of a map's log that is no usage record: what ``MAX_STORE_BYTES`` leaves beside
    the usage records' ``USAGE_MAX_BYTES``, so the two budgets together never pass the cap."""
    return MAX_STORE_BYTES - USAGE_MAX_BYTES


def usage_spent(workmap: WorkMap) -> bool:
    """Whether the map's usage records have spent their budget, so that it keeps no further one."""
    return workmap.usage_bytes + USAGE_RECORD_MAX > USAGE_MAX_BYTES


# The worker's own status a result keeps (Report.status in src/schemas/subagent.py), and the keys
# of the escalation the validation names (the binding's _escalation).
RESULT_STATUSES = ("completed", "input_required", "partial", "failed")
ESCALATION_KEYS = ("complexity", "tier", "reason")


def _escalation_ok(value: object) -> bool:
    return value is None or (isinstance(value, dict) and set(value) <= set(ESCALATION_KEYS)
                             and all(item is None or _is_line(item, CODE_MAX) for item in value.values()))


def _result_fields(summary: object, question: object, handback: object, result_status: object,
                   escalation: object) -> str | None:
    """Why a result's fields are not the writers' own, or None: a summary of up to SUMMARY_MAX and a
    question of up to QUESTION_MAX, both cut to one line, one of HANDBACKS, the worker's status as
    one of RESULT_STATUSES, and an escalation of ESCALATION_KEYS with one-line values."""
    if not _is_line(summary, SUMMARY_MAX, allow_empty=True):
        return f"a result summary is one line of at most {SUMMARY_MAX} characters"
    if question is not None and not _is_line(question, QUESTION_MAX):
        return f"a result question is one line of at most {QUESTION_MAX} characters"
    if handback not in HANDBACKS:
        return f"a result hand-back is one of {', '.join(HANDBACKS)}"
    if result_status is not None and result_status not in RESULT_STATUSES:
        return f"a result's worker status is one of {', '.join(RESULT_STATUSES)}"
    if not _escalation_ok(escalation):
        return f"an escalation has only {', '.join(ESCALATION_KEYS)}, each one line"
    return None


def _origin_ok(value: object) -> bool:
    """A carried node's origin as a carry writes it: a task id, a revision a map can have reached, a
    status a carried node can have had, which a refuted or superseded one never was, and the
    complexity a prepared event leaves."""
    return (isinstance(value, dict) and set(value) == set(ORIGIN_KEYS) and _is_identifier(value["from"])
            and _is_count(value["revision"]) and 1 <= value["revision"] <= ORIGIN_REVISION_MAX
            and value["status"] in PARENT_STATUSES + SERVER_STATUSES
            and value["status"] not in ("refuted", "superseded")
            and value["complexity"] in (None, *COMPLEXITIES))


def _takes_submission(workmap: WorkMap, node: dict, contract_revision: object) -> bool:
    """What _require_open and the writers' duplicate checks let through: the node's current
    contract, while the node is prepared or needs_attention, before that contract has a result."""
    return (_is_text(contract_revision) and node["refs"].get("contract_revision") == contract_revision
            and node["status"] in ("prepared", "needs_attention") and contract_revision not in workmap.resulted)


def _is_https(value: str) -> bool:
    """An https link to a host and a port a link can reach, with nothing else in its authority: one
    token, a host of HOST's form or an IPv6 address in brackets without a zone (%eth0 names an
    interface of one machine), then no port or one from 1 to 65535 written as its number. urlsplit
    finds the parts, and the authority must be the one they rebuild: a user name before '@', text
    before or after the brackets, a colon without a port and a port with a leading zero are refused
    whether this Python's urlsplit raises for them or reads past them, so the answer, which the fold
    applies to every committed ref, depends on the text alone. A backslash is refused anywhere, since
    a browser reads it as '/' and urlsplit does not. https://:443 names no host, and https://[broken
    an address that never closes."""
    if not value.startswith("https://") or "\\" in value or any(character.isspace() for character in value):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port  # raises for a port that is no number from 0 to 65535
    except ValueError:  # urlsplit raises for brackets that never close, and some versions for more
        return False
    host = parts.hostname
    if not host or port == 0:
        return False
    bracketed = parts.netloc.startswith("[")
    if bracketed:
        try:  # a host in brackets must be an IPv6 address, checked here rather than left to urlsplit
            if ipaddress.IPv6Address(host).scope_id is not None:
                return False
        except ValueError:
            return False
    elif HOST.fullmatch(host) is None:
        return False
    # urlsplit returns the host in lowercase, so the authority is compared in lowercase.
    return parts.netloc.lower() == (f"[{host}]" if bracketed else host) + ("" if port is None else f":{port}")


def _is_ref(value: object) -> bool:
    """A done node's reference as _ref leaves it: one printable token within REF_MAX, of REF's forms or
    an https link _is_https takes."""
    return (_is_line(value, REF_MAX) and value.isprintable()
            and (REF.fullmatch(value) is not None or _is_https(value)))


def _accepts_attention(node: dict, status: object) -> bool:
    """Whether ``status`` is the parent's acceptance of a result that did not validate: the node needs
    attention and holds one, since five invalid submissions send a node there without any. The parent
    judged that the result stands as recorded, for example because its failed check is the finding, so
    the acceptance carries the reason, and the node keeps V0: no check or verifier brought it further."""
    return status == "accepted" and node["status"] == "needs_attention" and "result_sha256" in node["refs"]


def _ways_on(node: dict) -> str:
    """The ways on for ``node``, as the refusals of a spent one name them. The first valid result of a
    contract is final, so a corrected one goes under the contract of a new attempt; one that stands as
    recorded is accepted. A worker reads this too, in the receipt of its submission, so the text says
    whose step each is."""
    first = "" if node["status"] in PREPARABLE else "set the node back to planned, "
    stands = ("; a result that stands as recorded is accepted by the parent instead, with a reason"
              if _accepts_attention(node, "accepted") else "")
    return (f"a corrected result goes under a new attempt, which the parent prepares: {first}call "
            "get_subagent_context for the node with a new attempt_id, then have the result submitted under "
            f"that contract{stands}")


def _done_problem(workmap: WorkMap, node: dict) -> str | None:
    """Why ``node`` cannot be marked done, or None. done records work no worker of the map did, so it
    goes only on a node that holds no result and that no worker may still submit to: a stage,
    decision or question in a parent status (planned, blocked, refuted, superseded or done). Every
    validated, verified, disputed or accepted node holds a result. A node that verifies others is a
    check, and a check that never ran is set aside, never done outside the map."""
    if node["kind"] == "goal":
        return "a goal is not marked done; close the map when it is reached"
    if workmap.targets(node["id"], "verifies"):
        return ("the node verifies others: a check that never ran is set aside (refuted, superseded or "
                "blocked), never marked done")
    if "result_sha256" in node["refs"]:
        if node["status"] in SETTLED:
            return "the node holds a worker's result: accept it, verify it or attempt it again instead"
        return f"the node holds a worker's result, so it is not work done outside the map; {_ways_on(node)}"
    if node["status"] not in PARENT_STATUSES:
        return "a worker may still submit to the node: set it aside (blocked) first, once that worker stopped"
    return None


# What the version an update may put back does with a write, for the refusal that names it.
UPDATE_REFUSED = {"done": "cannot read done; mark the node done", "carry": "lets a dependant of a carried node "
                  "start at V2 where this one asks for V3; carry the map",
                  "accepted": "cannot read an acceptance with a reason; accept the node"}


def _refuse_during_update(where: str, write: str) -> None:
    """Refuse done, carry and an acceptance with a reason while the shared service's update has not
    committed (UPDATE_FILES).

    A version before done or that acceptance cannot read a map that holds one: its fold stops at the
    revision before, and what it writes to that map afterwards reuses revisions this version holds, so
    this version skips it (docs/workmap-plan.md, "Rollout of done"). A version before carry reads a
    carried node without the complexity it was prepared with elsewhere, so it readies a dependant at V2
    that needs V3 here, and work launched then is not undone when this version returns. Every other
    write keeps its meaning there. The daemon names its state directory in AGENTS_SERVICE_DIR
    (src/daemon/bootstrap.py); no stdio server of the installation serves beside an update, since one
    refuses to start while these files exist (src/startup.py) and a running one holds the session lease
    the update takes exclusively."""
    directory = os.environ.get("AGENTS_SERVICE_DIR")
    if directory and any(os.path.lexists(os.path.join(directory, name)) for name in UPDATE_FILES):
        raise WorkmapError("update_in_progress", f"{where}: the shared service is in an update that has not "
                                                 "committed, and until it commits a failed update puts back a "
                                                 f"version that {UPDATE_REFUSED[write]} once the update has "
                                                 "finished (an interrupted one needs "
                                                 "`python -m src.daemon recover`)")


def ends_failure(event: dict) -> bool:
    """Whether an applied event ends what a node's failure class describes: a package starts a new
    attempt, or the parent accepts the node or marks it done. The fold clears the class there, and the frequency
    report closes its count of that failure at the same event."""
    op = event.get("op")
    return op == "prepared" or (op == "update_node" and event.get("status") in ("accepted", "done"))


def _check_update(workmap: WorkMap, event: dict) -> None:
    """The rules of workmap_update's update_node: text as _text leaves it, parent statuses only,
    accepted only from a settled node or over a result that needs attention (_accepts_attention), a
    critical node accepted below V3 only with V4, done only on a node _done_problem lets through, a
    reason exactly with the statuses that need one and with that second acceptance, a reference exactly
    with done, level V4 only together with accepted or done, and a failure class only on a
    node the event leaves in another status than accepted or done."""
    node = workmap.nodes[event["id"]]
    if ("title" in event and not _is_line(event["title"], TITLE_MAX)) or (
            "summary" in event and not _is_line(event["summary"], SUMMARY_MAX, allow_empty=True)) or (
            "map_title" in event and not _is_line(event["map_title"], TITLE_MAX)):
        raise ValueError("update_node text fields")
    if "status" in event:
        status = event["status"]
        if status not in PARENT_STATUSES:
            raise ValueError(f"update_node status {status!r} is the server's")
        over_attention = _accepts_attention(node, status)
        if status == "accepted" and node["status"] not in SETTLED and not over_attention:
            raise ValueError("update_node accepts a node that is not settled")
        if (status == "accepted" and event.get("risk", node["risk"]) == "critical" and event.get("level") != "V4"
                and LEVELS.index(node["level"]) < LEVELS.index("V3")):
            raise ValueError("update_node accepts a critical node below V3")
        if status == "done" and _done_problem(workmap, node):
            raise ValueError("update_node marks done a node that cannot be done")
        reason = event.get("reason")
        if not (_is_line(reason, REASON_MAX) if status in REASONED or over_attention else reason is None):
            raise ValueError("update_node reason")
        ref = event.get("ref")
        if not (_is_ref(ref) if status == "done" else ref is None):
            raise ValueError("update_node ref")
    elif "reason" in event or "ref" in event:
        raise ValueError("update_node reason or ref without a status")
    if "level" in event and (event["level"] != "V4" or event.get("status") not in ("accepted", "done")):
        raise ValueError("update_node level")
    if "failure_class" in event and event.get("status", node["status"]) in ("accepted", "done"):
        raise ValueError("update_node failure class on an accepted or done node")


def _check_event(workmap: WorkMap, event: dict) -> None:
    """Raise ValueError for an event the writers would never commit, before it changes anything.

    A damaged or foreign line must not reach the state the views and the readiness rules read, so
    a persisted event is held to what workmap_update and the server's own writes enforce: allowed
    values (null only where the event may leave a field unset), the shapes of a result, the edge
    rules (no duplicate, no self or goal dependency, no cycle), the parent's status rules, the
    statuses and levels each server event writes, and the node states it needs. Nothing follows a
    close. fold then skips the event with the rest of its commit."""
    op = event["op"]
    if workmap.closed:
        raise ValueError(f"{op} after close")
    for key, allowed in _VALUES.items():
        if key in event and not (event[key] is None and (op, key) in _NULLABLE) and event[key] not in allowed:
            raise ValueError(f"{op} {key} {event[key]!r}")
    if op == "add_node":
        # _parent_event's rules: an id of NODE_ID's form, a title and a summary as _text leaves them.
        if not (isinstance(event.get("id"), str) and NODE_ID.fullmatch(event["id"])
                and _is_line(event.get("title"), TITLE_MAX)
                and _is_line(event.get("summary"), SUMMARY_MAX, allow_empty=True)):
            raise ValueError("add_node id, title or summary the writer refuses")
        if "carried" in event and not _origin_ok(event["carried"]):
            raise ValueError("add_node origin no carry writes")
    elif op == "update_node":
        _check_update(workmap, event)
    elif op in ("add_edge", "remove_edge"):
        source, target, kind = event["from"], event["to"], event["type"]
        if not (_is_text(source) and _is_text(target)) or source not in workmap.nodes or target not in workmap.nodes:
            raise ValueError(f"{op} between unknown nodes")
        edge = (source, target, kind)
        if op == "remove_edge":
            if not workmap.has_edge(edge):
                raise ValueError("remove_edge of a missing edge")
        # _parent_event's rules for add_edge: no edge from a node to itself, of any type; no
        # duplicate; a depends_on edge neither onto a goal nor closing a cycle; no verifies edge from a
        # done node.
        elif source == target:
            raise ValueError(f"{kind} edge from a node to itself")
        elif workmap.has_edge(edge):
            raise ValueError("duplicate edge")
        elif kind == "depends_on" and (workmap.nodes[target]["kind"] == "goal" or _reaches(workmap, target, source)):
            raise ValueError("depends_on edge the writer refuses")
        elif kind == "verifies" and workmap.nodes[source]["status"] == "done":
            raise ValueError("verifies edge from a done node")
    elif op == "prepared":
        node = workmap.nodes[event["id"]]
        if node["kind"] == "goal" or node["status"] not in PREPARABLE:
            raise ValueError("prepared event for a node that takes no package")
        contract, attempt = event.get("contract_revision"), event.get("attempt_id")
        problem = _package_problem(contract, attempt, event.get("inputs"))
        if problem is not None:
            raise ValueError(problem)
        # record_prepared's refusals: a spent contract, another contract for the attempt the node holds.
        if contract in workmap.resulted or workmap.invalid.get(contract, 0) >= INVALID_LIMIT:
            raise ValueError("prepared event for a spent contract")
        if node["refs"].get("attempt_id") == attempt and node["refs"].get("contract_revision") not in (None, contract):
            raise ValueError("prepared event reusing an attempt")
        if event.get("complexity") not in (None, *COMPLEXITIES):
            raise ValueError(f"complexity {event.get('complexity')!r}")
    elif op == "result":
        if not _takes_submission(workmap, workmap.nodes[event["id"]], event.get("contract_revision")):
            raise ValueError("result event for a node that takes no result")
        if (event.get("status"), event.get("level")) not in _RESULT_OUTCOMES:
            raise ValueError("result status and level")
        checks, findings = event.get("checks"), event.get("findings")
        problem = _result_fields(event.get("summary"), event.get("question"), event.get("handback"),
                                 event.get("result_status"), event.get("escalation"))
        if problem is not None:
            raise ValueError(problem)
        # The result belongs to the node's current attempt, under the hash of its stored text.
        if event.get("attempt_id") != workmap.nodes[event["id"]]["refs"].get("attempt_id"):
            raise ValueError("result event for another attempt")
        if not (_is_revision(event.get("result_sha256"))
                and (event.get("limitations") is None or _is_count(event.get("limitations")))):
            raise ValueError("result event text and counts")
        if checks is not None and not (isinstance(checks, dict) and set(checks) == {"passed", "failed", "not_run"}
                                       and all(_is_count(value) for value in checks.values())):
            raise ValueError("result checks")
        if findings is not None and not (isinstance(findings, dict)
                                         and all(key in SEVERITIES and _is_count(value) for key, value in findings.items())):
            raise ValueError("result findings")
    elif op == "invalid":
        node, contract = workmap.nodes[event["id"]], event.get("contract_revision")
        if (not _codes_ok(event.get("codes", [])) or not _escalation_ok(event.get("escalation"))
                or not _takes_submission(workmap, node, contract)):
            raise ValueError("invalid event for a node that takes no submission")
        # record_invalid sends the node to needs_attention exactly when this count reaches the limit.
        limit_reached = node["status"] == "prepared" and workmap.invalid.get(contract, 0) + 1 >= INVALID_LIMIT
        if event.get("status") != ("needs_attention" if limit_reached else None):
            raise ValueError("invalid event status")
    elif op == "verdict":
        target = workmap.nodes[event["id"]]
        verifier = workmap.nodes.get(event.get("verifier")) if _is_text(event.get("verifier")) else None
        if target["status"] not in VERDICT_TARGETS or verifier is None or verifier["status"] != "validated":
            raise ValueError("verdict for a node that takes none")
        # record_result's rule: a validated review verifies a target that still holds the result it was given.
        findings = verifier["findings"]
        if (not isinstance(findings, dict) or event["id"] not in workmap.targets(verifier["id"], "verifies")
                or target["refs"].get("result_sha256") != event.get("result_sha256")
                or (verifier["refs"].get("inputs") or {}).get(event["id"]) != event.get("result_sha256")):
            raise ValueError("verdict without its review")
        severe = sum(findings.get(level, 0) for level in ("critical", "high"))
        if (event.get("status"), event.get("level")) != (("disputed", None) if severe else ("verified", "V3")):
            raise ValueError("verdict status and level")


def _would_apply(workmap: WorkMap, events: list[dict]) -> None:
    """Refuse a server write the fold would skip: apply its events to a copy of the map, so every
    rule replay holds an event to is also a rule its writer holds it to before committing."""
    trial = copy.deepcopy(workmap)
    try:
        for event in events:
            _apply_event(trial, event)
    except (KeyError, TypeError, ValueError) as error:
        raise WorkmapError("invalid_request", f"the map would skip this write: {error}") from None


def _apply_event(workmap: WorkMap, event: dict) -> None:
    """Apply one event, or raise before changing anything: fold skips an event that raises, so a
    damaged one must not leave half its change behind (an edge to a missing node, a count)."""
    op, rev = event["op"], event["rev"]
    _check_event(workmap, event)
    if op == "add_node":
        if event["id"] in workmap.nodes:  # a second add_node would erase the node and its work
            raise KeyError(event["id"])
        workmap.nodes[event["id"]] = _new_node(event)
        return
    if op in ("add_edge", "remove_edge"):
        edge = (event["from"], event["to"], event["type"])
        ends = [workmap.nodes[node_id] for node_id in edge[:2]]
        if op == "add_edge":
            workmap.add_edge(edge)
        else:
            workmap.remove_edge(edge)
        for node in ends:
            node["changed"] = rev
        return
    if op == "close":
        workmap.closed = True
        return
    if op == "invalid":
        if event["id"] not in workmap.nodes:  # a count for a missing node is a damaged event
            raise KeyError(event["id"])
        revision = event["contract_revision"]
        codes = event.get("codes")
        workmap.invalid[revision] = workmap.invalid.get(revision, 0) + 1
        workmap.invalid_codes[revision] = ([code for code in codes if isinstance(code, str)]
                                           if isinstance(codes, list) else [])
        if event.get("status") is None:
            # The count and codes changed: a delta view since the last revision must show the node.
            workmap.nodes[event["id"]]["changed"] = rev
            return
    node = workmap.nodes[event["id"]]
    if op == "update_node":
        was_done = node["status"] == "done"  # read before the node changes
        # Accepted again, as when the user's V4 comes later, a node keeps why its result was accepted.
        kept_reason = node["reason"] if node["status"] == event.get("status") == "accepted" else None
        for key in ("title", "summary", "risk", "status", "reason", "level", "failure_class"):
            if key in event:
                node[key] = event[key]
        if "status" in event:
            # A reference goes with done and leaves with it. A done node is at V0, or at the user's V4
            # when this call carries it: a V4 given to earlier work never passes to new work. Nor does it
            # stay when the node leaves done: no result of the node ever reached it.
            node["ref"] = event.get("ref")
            if kept_reason is not None:
                node["reason"] = kept_reason
            if (event["status"] == "done" or was_done) and "level" not in event:
                node["level"] = "V0"
        if "summary" in event:
            node["planned_summary"] = event["summary"]
        if "map_title" in event:
            workmap.title = event["map_title"]
    elif op == "prepared":
        # A new attempt shows nothing of the previous attempt's result.
        node.update(NO_RESULT, status="prepared", level="V0", reason=None, summary=node["planned_summary"],
                    complexity=_higher(node["complexity"], event["complexity"]),
                    refs={"contract_revision": event["contract_revision"], "attempt_id": event["attempt_id"],
                          # Optional: the {node: result sha256} the worker was given; none for older events.
                          **({"inputs": dict(event["inputs"])} if isinstance(event.get("inputs"), dict) else {})})
    elif op == "result":
        sha256 = event["result_sha256"]  # read before the node changes
        node.update(status=event["status"], level=event["level"], summary=event["summary"],
                    checks=event["checks"], findings=event["findings"], limitations=event["limitations"],
                    handback=event["handback"],
                    # Optional: older result events do not carry them.
                    **{key: event.get(key) for key in ("result_status", "question", "escalation")})
        node["refs"] = {**node["refs"], "result_sha256": sha256}
        workmap.resulted.add(event["contract_revision"])
    elif op == "invalid":
        node["status"] = event["status"]
        node["escalation"] = event.get("escalation")
    elif op == "verdict":
        node["status"] = event["status"]
        if event.get("level") is not None:
            node["level"] = event["level"]
    else:
        raise ValueError(op)
    if ends_failure(event):
        node["failure_class"] = None
    node["changed"] = rev


def _revision(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _commits(events: list):
    """The complete commits, each as the list of its well-formed events, in order.

    A commit is one write of consecutive revisions, each event stamped with the last of them.
    A torn write leaves a run that stops short of that revision, and none of the run applies;
    the next commit reuses its revisions, so a run also ends where the revisions do not follow
    on. An event without a stamp is a commit of its own. A run that reaches its stamp can still
    have lost its first lines; ``_applied`` refuses it by where it starts.
    """
    run: list[dict] = []
    for event in events:
        if not isinstance(event, dict) or not _revision(event.get("rev")):
            continue
        last = event.get("commit", event["rev"])
        if run and (last != run[-1].get("commit", run[-1]["rev"]) or event["rev"] != run[-1]["rev"] + 1):
            run = []
        run.append(event)
        if event["rev"] == last:
            yield run
            run = []


def _is_stamp(value: object) -> bool:
    """A time as ``_iso`` writes it. The fold takes no other: a log's ``at`` is never checked when an
    event is applied, and a value a JSON answer cannot encode, or a date and time no clock shows
    (month 99, February 30), must not reach the views."""
    if not (isinstance(value, str) and STAMP.fullmatch(value) is not None):
        return False
    try:
        datetime.fromisoformat(value[:-1])  # the shape is checked, so this only checks the fields
    except ValueError:
        return False
    return True


def _undo(workmap: WorkMap, event: dict) -> Callable[[], None]:
    """What puts back everything ``_apply_event(workmap, event)`` changes, taken before it runs.

    The nodes an event names are copied shallowly (an event replaces ``refs``, never edits it), and
    only the parts of the map it can touch are kept. An event too damaged to describe needs nothing:
    ``_apply_event`` raises before it changes anything.
    """
    steps: list[Callable[[], None]] = []
    for key in ("id", "from", "to"):
        value = event.get(key)
        node = workmap.nodes.get(value) if isinstance(value, str) else None
        if node is not None:
            before = dict(node)
            steps.append(lambda node=node, before=before: (node.clear(), node.update(before)))
    op, revision = event.get("op"), event.get("contract_revision")
    if op == "add_node" and isinstance(event.get("id"), str) and event["id"] not in workmap.nodes:
        steps.append(lambda node_id=event["id"]: workmap.nodes.pop(node_id, None))
    elif op == "add_edge":
        # Only an event that applied is undone, so its edge is the last one added.
        steps.append(lambda: workmap._pop_edge((event["from"], event["to"], event["type"])))
    elif op == "remove_edge":
        edges = list(workmap.edges)  # put back in its place, so the edges keep their order
        steps.append(lambda: workmap._set_edges(edges))
    elif op == "update_node" and "map_title" in event:
        steps.append(lambda title=workmap.title: setattr(workmap, "title", title))
    elif op == "close":
        steps.append(lambda closed=workmap.closed: setattr(workmap, "closed", closed))
    elif op == "invalid" and isinstance(revision, str):
        count, codes = workmap.invalid.get(revision), workmap.invalid_codes.get(revision)
        steps.append(lambda: (_put_back(workmap.invalid, revision, count),
                              _put_back(workmap.invalid_codes, revision, codes)))
    elif op == "result" and isinstance(revision, str) and revision not in workmap.resulted:
        steps.append(lambda: workmap.resulted.discard(revision))
    return lambda: [step() for step in reversed(steps)]


def _put_back(values: dict, key: str, value: object) -> None:
    if value is None:
        values.pop(key, None)
    else:
        values[key] = value


def _apply_commit(workmap: WorkMap, events: list,
                  observe: Callable[[WorkMap, dict], None] | None = None) -> WorkMap | None:
    """The map after every event of one commit, or None when any of them fails to apply.

    The events apply in place. Each raises before it changes anything, and when one fails the
    events before it are undone, so a failing commit leaves none of its events behind. Undoing
    instead of applying a commit to a copy keeps a fold linear in the log: a copy of the whole map
    per commit made a log of two-event commits cost seconds per hundred kilobytes. ``observe`` sees
    the map right after each event applies, before the next one; a commit that fails later has
    still been observed up to its failing event.
    """
    undo: list[Callable[[], None]] = []
    try:
        for event in events:
            restore = _undo(workmap, event) if len(events) > 1 else None
            _apply_event(workmap, event)
            if restore is not None:
                undo.append(restore)
            if observe is not None:
                observe(workmap, event)
    except (KeyError, TypeError, ValueError):
        for restore in reversed(undo):
            restore()
        return None
    if events:
        workmap.revision = events[-1]["rev"]
        stamps = [event["at"] for event in events if _is_stamp(event.get("at"))]
        if stamps:
            workmap.updated = stamps[-1]
    return workmap


def _applied(events: list, observe: Callable[[WorkMap, dict], None] | None = None):
    """The map after each commit that applies, with that commit's events.

    A commit applies whole or not at all. It must start at the revision after the one already
    applied, so the tail of a commit whose first or middle lines were lost does not apply on its
    own, and an event that fails to apply discards every other event of its commit. ``observe``
    goes to ``_apply_commit``, so it also sees the events of commits that do not apply.
    """
    workmap = None
    for commit in _commits(events):
        if workmap is None:
            head = commit[0]
            # A map opens at revision 1 with a task id of TASK_ID's form, as apply writes it.
            if head.get("op") != "open" or head.get("rev") != 1 or not _is_identifier(head.get("task_id")):
                continue
            opened = WorkMap(task_id=head["task_id"], revision=head["rev"])
            opened.updated = head["at"] if _is_stamp(head.get("at")) else ""
            trial = _apply_commit(opened, commit[1:], observe)
        elif commit[0]["rev"] != workmap.revision + 1:
            continue
        else:
            trial = _apply_commit(workmap, commit, observe)
        if trial is None:
            continue
        workmap = trial
        yield workmap, commit


def _note_contracts(workmap: WorkMap, commit: list[dict]) -> None:
    """Remember the node and attempt of each contract an applied commit prepared; the same
    package issued again keeps its first entry."""
    for event in commit:
        if event.get("op") == "prepared":
            workmap.contracts.setdefault(event["contract_revision"], (event["id"], event["attempt_id"]))


def _attach_usage(workmap: WorkMap, records: list) -> None:
    """Give each node the usage its records hold, as ``usage``: one entry per attempt that has a
    record, in the order the attempts were prepared.

    An entry is {attempt_id, contract_revision, valid, rejection_codes, counters}: of the
    attempt's records the one ``_usage_rank`` puts first, a valid submission's before any invalid
    one's and of two alike the one further on, since a later read of the same transcript holds
    everything an earlier one did; among equals the first. The order of the lines does not
    decide: two submissions write their usage apart from their events, so an invalid
    submission's record can land after the result's, and an earlier read after a later one,
    and neither must take the other's place.
    ``counters`` are that transcript's usage counters; ``valid`` and ``rejection_codes`` describe
    the submission they were recorded with, not the node's result. A record for a contract its
    node never ran is a damaged or foreign line and is skipped. A node without a record gets no
    ``usage`` at all, so none is never read as zero. The map also learns how many bytes its
    usage records hold (``usage_bytes``).
    """
    workmap.usage_bytes = _usage_bytes(records)
    found: dict[str, dict[str, dict]] = {}
    for record in records:
        if not _is_usage_record(record):
            continue
        contract = record["contract_revision"]
        node_id, attempt_id = workmap.contracts.get(contract, (None, None))
        if node_id != record["id"]:
            continue
        entries = found.setdefault(node_id, {})
        kept = entries.get(contract)
        if kept is not None and _usage_rank(record["valid"], record["counters"]) <= _usage_rank(
                kept["valid"], kept["counters"]):
            continue
        entries[contract] = {
            "attempt_id": attempt_id, "contract_revision": contract, "valid": record["valid"],
            "rejection_codes": list(record["rejection_codes"]), "counters": dict(record["counters"])}
    if not found:
        return
    order = {contract: index for index, contract in enumerate(workmap.contracts)}
    for node_id, entries in found.items():
        workmap.nodes[node_id]["usage"] = sorted(entries.values(),
                                                 key=lambda entry: order[entry["contract_revision"]])


def fold(events: list) -> WorkMap | None:
    """The state after every committed event, in order; a damaged or foreign line is skipped,
    and with it the rest of its commit. The usage records are read once the events are applied."""
    workmap = None
    for workmap, commit in _applied(events):
        _note_contracts(workmap, commit)
    if workmap is not None:
        _attach_usage(workmap, events)
    return workmap


def required_level(node: dict) -> str:
    """What a dependant needs from this node: V3 when it is critical or was ever prepared as high complexity."""
    return "V3" if node["risk"] == "critical" or node["complexity"] == "high" else "V2"


def settled(node: dict) -> bool:
    """Whether a dependant may build on this node.

    The parent's acceptance settles a routine or load_bearing node whatever its level, since a
    completed stage without a passed check stays V1; a critical node still needs V3 or V4. Work the
    parent marked done outside the map stays V0 and settles a node that needs V2; one that needs V3
    (critical, or ever prepared with complexity high) takes no verdict, so only the user's V4 settles
    it.
    """
    if node["status"] not in BUILDS_ON:
        return False
    if node["status"] == "done":
        return required_level(node) == "V2" or node["level"] == "V4"
    if node["status"] == "accepted" and node["risk"] != "critical":
        return True
    return LEVELS.index(node["level"]) >= LEVELS.index(required_level(node))


def is_ready(workmap: WorkMap, node: dict, edges: EdgeIndex | None = None) -> bool:
    """A planned non-goal node whose dependencies are settled and whose verified targets each hold a
    result that workmap_inputs would take: one in INPUT_STATUSES. ``edges`` is an index a caller
    asking about every node built once; without it the map's own index answers."""
    edges = workmap if edges is None else edges
    if node["kind"] == "goal" or node["status"] != "planned":
        return False
    return (all(settled(workmap.nodes[target]) for target in edges.targets(node["id"], "depends_on"))
            and all(workmap.nodes[target]["status"] in INPUT_STATUSES
                    and "result_sha256" in workmap.nodes[target]["refs"]
                    for target in edges.targets(node["id"], "verifies")))


def is_stale(workmap: WorkMap, node: dict, edges: EdgeIndex | None = None) -> bool:
    edges = workmap if edges is None else edges
    return any(workmap.nodes[target]["status"] in UNSETTLING
               for target in edges.targets(node["id"], "depends_on"))


def _existing(workmap: WorkMap, node_id: object, where: str) -> dict:
    node = workmap.nodes.get(_node_id(node_id, where))
    if node is None:
        raise WorkmapError("unknown_node", f"{where}: the map has no node {node_id}")
    return node


def _reaches(workmap: WorkMap, start: str, goal: str) -> bool:
    """Whether ``start`` depends on ``goal``, directly or through other nodes."""
    seen, stack = set(), [start]
    while stack:
        node_id = stack.pop()
        if node_id == goal:
            return True
        if node_id not in seen:
            seen.add(node_id)
            stack.extend(workmap.targets(node_id, "depends_on"))
    return False


def _operation(workmap: WorkMap, op: object, where: str) -> str:
    """The kind of one parent operation, once it is an operation the draft state takes."""
    if not isinstance(op, dict) or not isinstance(op.get("op"), str) or op["op"] not in OPERATIONS:
        raise WorkmapError("invalid_request", f"{where} is an object whose op is one of {', '.join(OPERATIONS)}")
    if workmap.closed:
        raise WorkmapError("map_closed", "the map is closed")
    kind = op["op"]
    unknown = set(op) - OPERATIONS[kind]
    if unknown:
        raise WorkmapError("invalid_request", f"{where} has unknown fields: {', '.join(sorted(unknown))}")
    return kind


def _parent_event(workmap: WorkMap, kind: str, op: dict, where: str) -> dict:
    """One parent operation other than a carry, checked against the draft state, as the event that
    records it."""
    if kind == "add_node":
        node_id = _node_id(op.get("id"), f"{where}.id")
        if node_id in workmap.nodes:
            raise WorkmapError("invalid_request", f"{where}: node {node_id} exists")
        return {"op": kind, "by": "parent", "id": node_id,
                "kind": _choice(f"{where}.kind", op.get("kind", "stage"), NODE_KINDS),
                "title": _text(f"{where}.title", op.get("title"), TITLE_MAX),
                "summary": _text(f"{where}.summary", op.get("summary", ""), SUMMARY_MAX, allow_empty=True),
                "risk": _choice(f"{where}.risk", op.get("risk", "load_bearing"), RISKS)}
    if kind == "update_node":
        node = _existing(workmap, op.get("id"), f"{where}.id")
        event = {"op": kind, "by": "parent", "id": node["id"]}
        if "title" in op:
            event["title"] = _text(f"{where}.title", op["title"], TITLE_MAX)
        if "summary" in op:
            event["summary"] = _text(f"{where}.summary", op["summary"], SUMMARY_MAX, allow_empty=True)
        if "risk" in op:
            event["risk"] = _choice(f"{where}.risk", op["risk"], RISKS)
        if "status" in op:
            if op["status"] in SERVER_STATUSES:
                raise WorkmapError("status_reserved", f"{where}: only the server sets {op['status']}")
            status = _choice(f"{where}.status", op["status"], PARENT_STATUSES)
            over_attention = _accepts_attention(node, status)
            if status == "accepted" and node["status"] not in SETTLED and not over_attention:
                spent = node["status"] == "needs_attention" or "result_sha256" in node["refs"]
                raise WorkmapError("invalid_transition",
                                   f"{where}: only a validated, verified or accepted node can be accepted, or a "
                                   "needs_attention one that holds a result" + (f"; {_ways_on(node)}" if spent else ""))
            # An accepted node takes no verdict, so a critical one accepted below V3 would never settle.
            if (status == "accepted" and event.get("risk", node["risk"]) == "critical"
                    and op.get("level") != "V4" and LEVELS.index(node["level"]) < LEVELS.index("V3")):
                raise WorkmapError("invalid_transition",
                                   f"{where}: a critical node is accepted at V3, after a verifier, or with level "
                                   "V4 when the user accepted it")
            problem = _done_problem(workmap, node) if status == "done" else None
            if problem is not None:
                raise WorkmapError("invalid_transition", f"{where}: {problem}")
            event["status"] = status
            if over_attention and op.get("reason") is None:
                raise WorkmapError("invalid_request",
                                   f"{where}.reason is required text: a needs_attention node is accepted only with "
                                   "why its recorded result stands; a corrected result goes under a new attempt")
            event["reason"] = (_text(f"{where}.reason", op.get("reason"), REASON_MAX)
                               if status in REASONED or over_attention else None)
            if status == "done":
                event["ref"] = _ref(f"{where}.ref", op.get("ref"))
            elif "ref" in op:
                raise WorkmapError("invalid_request", f"{where}: a ref goes with status done")
        elif "reason" in op:
            raise WorkmapError("invalid_request", f"{where}: a reason goes with a status")
        elif "ref" in op:
            raise WorkmapError("invalid_request", f"{where}: a ref goes with status done")
        if "level" in op:
            if op["level"] != "V4" or event.get("status") not in ("accepted", "done"):
                raise WorkmapError("invalid_request",
                                   f"{where}: the parent sets only level V4, together with status accepted or done")
            event["level"] = "V4"
        if "failure_class" in op:
            event["failure_class"] = _choice(f"{where}.failure_class", op["failure_class"], FAILURE_CLASSES)
            if event.get("status", node["status"]) in ("accepted", "done"):
                raise WorkmapError("invalid_transition",
                                   f"{where}: a failure class tags a node that is neither accepted nor done")
        if len(event) == 3:
            raise WorkmapError("invalid_request", f"{where} changes nothing")
        return event
    if kind in ("add_edge", "remove_edge"):
        source = _existing(workmap, op.get("from"), f"{where}.from")["id"]
        target = _existing(workmap, op.get("to"), f"{where}.to")["id"]
        edge_type = _choice(f"{where}.type", op.get("type"), EDGE_TYPES)
        edge = (source, target, edge_type)
        if kind == "add_edge":
            if source == target:
                raise WorkmapError("invalid_request", f"{where}: a node cannot point to itself")
            if workmap.has_edge(edge):
                raise WorkmapError("invalid_request", f"{where}: the edge exists")
            if edge_type == "depends_on" and workmap.nodes[target]["kind"] == "goal":
                raise WorkmapError("invalid_request", f"{where}: {target} is a goal, which never settles; "
                                                      "nothing can depend_on it")
            if edge_type == "depends_on" and _reaches(workmap, target, source):
                raise WorkmapError("cycle", f"{where}: {source} depends_on {target} would close a cycle")
            if edge_type == "verifies" and workmap.nodes[source]["status"] == "done":
                raise WorkmapError("invalid_request", f"{where}: {source} was done outside the map, and a done node "
                                                      "checks nothing; set it back to planned first")
        elif not workmap.has_edge(edge):
            raise WorkmapError("invalid_request", f"{where}: no such edge")
        return {"op": kind, "by": "parent", "from": source, "to": target, "type": edge_type}
    if kind == "set_title":
        title = _text(f"{where}.title", op.get("title"), TITLE_MAX)
        nodes = list(workmap.nodes.values())
        if not nodes:
            raise WorkmapError("invalid_request", f"{where}: a title is kept with a node, and the map has none; add "
                                                  "its first node in the same call")
        # Recorded as an update of the goal, or of the first node where there is none, that changes no field
        # of it. A version before titles applies such an event and passes over map_title, so it reads the map
        # on and what it writes stays in step. An operation it does not know would end the map there for it,
        # as done does (docs/workmap-plan.md, "Rollback").
        node = next((node for node in nodes if node["kind"] == "goal"), nodes[0])
        return {"op": "update_node", "by": "parent", "id": node["id"], "map_title": title}
    if kind == "close":
        return {"op": "close", "by": "parent"}
    raise ValueError(kind)  # a carry is many events, which apply writes itself


def _carry_plan(source: WorkMap, skip: set[str]) -> tuple[list[dict], list[tuple[str, str, str]],
                                                         dict[str, list[str]], dict[str, list[str]]]:
    """What a carry copies from ``source``: the nodes a dependant cannot build on yet, in creation
    order, and every edge between two of them; the ids it leaves out, by reason, a node named in
    ``skip`` counting as ``except`` whatever its status; and the copied nodes to plan again, each
    with the ids it loses, because the copy takes from them something they still need: a dependency
    that was not settled, so that they no longer wait for work that is not done, or a node they
    verify."""
    left_out: dict[str, list[str]] = {reason: [] for reason in LEFT_OUT}
    kept = []
    for node in source.nodes.values():
        if node["id"] in skip:
            left_out["except"].append(node["id"])
        elif node["status"] in ("refuted", "superseded"):
            left_out[node["status"]].append(node["id"])
        elif settled(node):
            left_out["settled"].append(node["id"])
        else:
            kept.append(node)
    ids = {node["id"] for node in kept}
    replan = {}
    for node in kept:
        lost = [target for target in source.targets(node["id"], "depends_on")
                if target not in ids and not settled(source.nodes[target])]
        lost += [target for target in source.targets(node["id"], "verifies") if target not in ids]
        if lost:
            replan[node["id"]] = list(dict.fromkeys(lost))
    return kept, [edge for edge in source.edges if edge[0] in ids and edge[1] in ids], left_out, replan


def _naming(head: str, lost: list[str], tail: str) -> str:
    """``head``, the ids in ``lost`` and ``tail`` as one reason within REASON_MAX: every id when they
    fit, else as many as fit with the rest counted, else only their count.

    Below the last id, each id named adds at least three characters while the count of the rest loses
    at most one, so the first count that does not fit ends the search: it tries at most as many counts
    as fit in the reason, however many ids a node lost."""
    def reason(count: int) -> str:
        more = f" and {len(lost) - count} more" if count < len(lost) else ""
        return f"{head}{', '.join(lost[:count])}{more}{tail}"
    if len(every := reason(len(lost))) <= REASON_MAX:
        return every
    fitting = None
    for count in range(1, len(lost)):
        if len(candidate := reason(count)) > REASON_MAX:
            break
        fitting = candidate
    return fitting or f"{head}{len(lost)} node{'s' if len(lost) > 1 else ''}{tail}"


def _carry_reason(source: WorkMap, node: dict, lost: list[str]) -> str | None:
    """The reason a copied node arrives blocked with, or None when it arrives planned.

    A node the parent blocked keeps its reason, one that waited for the parent's decision gets one
    that names where it was, and one that loses what it needs gets one that names what it lost. A
    node with two of these gets one reason that names both, the lost ids first: the parent's reason
    is cut to the room they leave, and the map it came from keeps it whole. Each form fits in
    REASON_MAX for any task id, revision and node id a map can hold."""
    where = f"Carried from {source.task_id} at revision {source.revision}"
    if node["status"] in CARRY_BLOCKED:
        if not lost:
            return f"{where}, where it was {node['status']}: decide there, then set it to planned"
        return _naming(f"{where}, where it was {node['status']}, without ", lost,
                       ": decide there, plan it again, then set it to planned")
    if node["status"] != "blocked":
        return _naming(f"{where} without ", lost, ", which it needed there: plan it again, then set it to "
                                                  "planned") if lost else None
    if not lost:
        return node["reason"]
    head, joint = f"{where} without ", ", which it needed there, and blocked there: "
    # The parent's reason gets the room the first lost id leaves, with the rest counted: at least 27
    # characters for the longest task id, revision and node id.
    first = lost[0] + (f" and {len(lost) - 1} more" if len(lost) > 1 else "")
    room = REASON_MAX - len(head) - len(first) - len(joint)
    own = node["reason"] if len(node["reason"]) <= room else node["reason"][:room - 1].rstrip() + "…"
    return _naming(head, lost, joint + own)


def _carry_events(source: WorkMap, kept: list[dict], edges: list[tuple[str, str, str]],
                  replan: dict[str, list[str]]) -> list[dict]:
    """The events that write a carry's nodes and edges into another map.

    They are the events the parent's own operations write, so a reader that knows no carry folds
    them all the same. A node arrives as the parent planned it: no contract, no result and none of
    a result's fields, since its worker belongs to the map it came from, and the summary is the
    parent's own. A blocked node stays blocked. One that waited for the parent's decision
    (CARRY_BLOCKED) arrives blocked too: copied as planned it would be offered as ready, and a new
    worker would be launched in place of that decision. So does one that loses a dependency that was
    not settled or a node it verifies (``replan``): without the edge it would be offered as ready.
    The reason says why (_carry_reason), so the map itself, not only the answer, keeps every node to
    plan again. Every other status becomes planned. What the node needs stays: its risk, and in its
    origin the complexity it was prepared with."""
    events: list[dict] = []
    for node in kept:
        events.append({"op": "add_node", "by": "parent", "id": node["id"], "kind": node["kind"],
                       "title": node["title"], "summary": node["planned_summary"], "risk": node["risk"],
                       "carried": {"from": source.task_id, "revision": source.revision, "status": node["status"],
                                   "complexity": node["complexity"]}})
        reason = _carry_reason(source, node, replan.get(node["id"], []))
        if reason is None:
            continue
        events.append({"op": "update_node", "by": "parent", "id": node["id"], "status": "blocked",
                       "reason": reason})
    events.extend({"op": "add_edge", "by": "parent", "from": start, "to": end, "type": edge_type}
                  for start, end, edge_type in edges)
    return events


def _listed(ids: list[str]) -> dict:
    """How a carry's answer gives a list of node ids: all counted, the first CARRY_LISTED named."""
    return {"count": len(ids), "ids": ids[:CARRY_LISTED]}


def _in_order(ops: list) -> list[int]:
    """The indexes of a call's operations in the order they apply: as given, but a title after everything
    else that comes before a close, so that it may stand before the node it is kept with."""
    kinds = [op.get("op") if isinstance(op, dict) else None for op in ops]
    end = kinds.index("close") if "close" in kinds else len(ops)
    return sorted(range(end), key=lambda index: kinds[index] == "set_title") + list(range(end, len(ops)))


def _result_of(records: list, contract_revision: str) -> dict | None:
    """The result event a contract already has on the map, if any.

    Only a committed event counts, as in the fold: a result whose commit was torn never applied,
    so the node still waits for it and its contract stays open.
    """
    found = None
    for _, commit in _applied(records):
        for event in commit:
            if event.get("op") == "result" and event.get("contract_revision") == contract_revision:
                found = event
    return found


def _require_open(workmap: WorkMap, node: dict, contract_revision: str) -> None:
    """Refuse a submission the node no longer takes: a prepared node, or one sent to
    needs_attention by this contract's own invalid results, and only from its current contract."""
    current = node["refs"].get("contract_revision") == contract_revision
    if workmap.closed or not (node["status"] == "prepared" or (node["status"] == "needs_attention" and current)):
        raise WorkmapError("node_not_open", f"node {node['id']} no longer takes this result: the map "
                                            "is closed or the node was settled or set aside")
    if not current:
        raise WorkmapError("stale_contract", f"node {node['id']} was prepared again; this contract is "
                                             "no longer its current attempt")


@dataclass
class History:
    """A map file as the views read it (``WorkmapStore.fold_file``); empty when it holds no map."""

    workmap: WorkMap | None = None
    steps: dict[str, list[dict]] = field(default_factory=dict)
    touched: list[str] = field(default_factory=list)
    verdicts: dict[tuple[str, str], dict] = field(default_factory=dict)
    # Per node, each invalid submission in order as (its contract, its codes): a step dates a change
    # of status, and an invalid submission below the limit changes none.
    invalid: dict[str, list[tuple[str, tuple[str, ...]]]] = field(default_factory=dict)
    # Per node, each verdict given on it in order as (the result hash it judged, disputed or
    # verified), whichever verifier gave it and whatever that verifier did afterwards.
    judged: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    # The revisions of the ``prepared`` steps that issued the contract their node last ran once more
    # after a change of status: a step, since the status changed, but the same attempt.
    reissued: set[int] = field(default_factory=set)


class WorkmapStore:
    """The work maps of one workspace."""

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.directory = self.root.joinpath(*DIRECTORY)
        self.clock = clock

    # --- files ---------------------------------------------------------------------

    def _read(self, name: str) -> list:
        """The records of one file, refused above ``MAX_STORE_BYTES``: the usage records of a
        map's log have their budget inside that cap, so they widen no read."""
        with safe_store.store_directory(self.root, DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return []
            with safe_store.store_file(directory, name, os.O_RDONLY, "rb", private=False) as handle:
                if handle is None:
                    return []
                return safe_store.read_records(handle.read(MAX_STORE_BYTES + 1), MAX_STORE_BYTES,
                                               self.directory / name)

    @contextlib.contextmanager
    def _locked(self, name: str):
        """The open file under its exclusive lock."""
        with safe_store.store_directory(self.root, DIRECTORY, create=True, private=True) as directory, \
                safe_store.store_file(directory, name, os.O_RDWR | os.O_CREAT | os.O_APPEND, "r+b",
                                      private=True) as handle, \
                safe_store.exclusive(handle, self.directory / name):
            yield handle

    def _held(self, handle, name: str) -> list:
        """The records a map's log holds, read through its open handle as ``_read`` reads them."""
        handle.seek(0)
        return safe_store.read_records(handle.read(MAX_STORE_BYTES + 1), MAX_STORE_BYTES, self.directory / name)

    @contextlib.contextmanager
    def _writing(self, name: str):
        """A map's log, open under its exclusive lock, and the records it held when the lock was taken."""
        with self._locked(name) as handle:
            yield handle, self._held(handle, name)

    @staticmethod
    def _encode(records: list[dict]) -> bytes:
        return "".join(_line(record) for record in records).encode("utf-8")

    def _append(self, handle, name: str, records: list[dict]) -> None:
        safe_store.append_line(handle, self._encode(records), MAX_STORE_BYTES, self.directory / name)

    def _commit(self, handle, name: str, events: list[dict], *, records: list | None = None,
                first: Callable[[], None] | None = None, check: Callable[[int], None] | None = None) -> int:
        """Stamp numbered events and append them in one write; returns the last revision.

        The events are charged only for what is no usage record: with everything else the log
        holds they may fill ``_events_budget``, the bytes of its usage records apart, so they are
        taken or refused exactly as on a log without those records and no usage record takes
        room from an event. The log never passes ``MAX_STORE_BYTES`` this way: usage records are
        credited up to their own budget only, and what a foreign hand put past it the events
        pay for. What is no usage record includes a line a crash cut short, of either kind: the
        fragment of a usage record is charged here too, at most one record's length for each
        interrupted write. ``records`` is what the log held when its lock was taken
        (``_writing``), read here when the caller does not pass it.
        ``check`` gets the length of that write in bytes before anything is written, the newline
        that ends a torn last line included, and refuses it by raising.
        ``first`` runs once the map is known to have room for the events, so what it writes
        elsewhere is never left without the events that refer to it.
        """
        now = _iso(self.clock())
        for event in events:
            event.update(v=FORMAT_VERSION, at=now, commit=events[-1]["rev"])
        data = self._encode(events)
        if check is not None:
            check(safe_store.appended_length(handle, len(data)))
        held = _usage_bytes(self._held(handle, name) if records is None else records)
        limit = _events_budget() + min(held, USAGE_MAX_BYTES)
        if first is not None:
            safe_store.require_room(handle, len(data), limit, self.directory / name)
            first()
        safe_store.append_line(handle, data, limit, self.directory / name)
        return events[-1]["rev"]

    @staticmethod
    def _state(records: list, task_id: str) -> WorkMap | None:
        workmap = fold(records)
        if workmap is not None and workmap.task_id != task_id:
            raise WorkmapError("key_collision", "another task's map holds this file; choose another task_id")
        return workmap

    def _existing_map(self, records: list, task_id: str) -> WorkMap:
        workmap = self._state(records, task_id)
        if workmap is None:
            raise WorkmapError("unknown_map", f"no work map for task {task_id}; create it with workmap_update")
        return workmap

    # --- reading -------------------------------------------------------------------

    def load(self, task_id: object) -> WorkMap | None:
        task_id = _task_id(task_id)
        return self._state(self._read(f"{map_key(task_id)}.jsonl"), task_id)

    def _stat(self, directory, name: str) -> os.stat_result:
        if isinstance(directory, int):
            return os.stat(name, dir_fd=directory, follow_symlinks=False)
        return os.lstat(Path(directory) / name)

    def newest(self, limit: int = LIST_LIMIT) -> tuple[list[str], int]:
        """The names of the ``limit`` most recently written map files, newest first, and how many
        map files there are."""
        with safe_store.store_directory(self.root, DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return [], 0
            names = [name for name in os.listdir(directory) if MAP_FILE.fullmatch(name)]

            def written(name: str) -> float:
                try:
                    return self._stat(directory, name).st_mtime
                except OSError:
                    return 0.0
            return sorted(names, key=lambda name: (written(name), name), reverse=True)[:limit], len(names)

    def stamp(self, name: str) -> tuple[int, int, int, int] | None:
        """What tells one state of a map file from another without reading it: device, inode, size
        and modification time, the file itself and not what a link names; None when it does not
        exist. The writers only append, so every write changes the size."""
        if not MAP_FILE.fullmatch(name):
            raise WorkmapError("invalid_request", f"{name!r} is not a work map file")
        with safe_store.store_directory(self.root, DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return None
            try:
                info = self._stat(directory, name)
            except FileNotFoundError:
                return None
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def list_maps(self, limit: int = LIST_LIMIT) -> tuple[list[WorkMap], int]:
        """The ``limit`` most recently written maps, folded, and how many map files there are.

        Each log may hold up to the store's size cap and closed maps stay, so the list reads only
        the newest files instead of folding every log of the workspace for a few lines of view."""
        newest, total = self.newest(limit)
        folded = [(name, fold(self._read(name))) for name in newest]
        # A file holds the map of the task id it is named after; a foreign log is not listed under it.
        return [workmap for name, workmap in folded
                if workmap is not None and f"{map_key(workmap.task_id)}.jsonl" == name], total

    def fold_file(self, name: str) -> History:
        """One map file folded for the views: the map, each node's committed changes of status or
        level, the nodes its last commit touched, the verdicts of each verifier's current attempt, and
        each node's invalid submissions and the verdicts given on it.

        A change is {rev, at, op, by, status, level}: the revision and time of the event that made
        it and the node's status and level right after that event, even when the same commit
        changes the node again, as the fold applied it, so a skipped or torn commit shows no step
        either; ``at`` and
        ``by`` only in the form the writers give them, else None. A ``prepared`` event is a step even
        when it leaves a prepared node prepared, since it starts a new attempt, so the prepared steps
        outside ``reissued`` count the attempts and date the current one; the same package issued
        again under the contract the node already runs is no new attempt and no step. Issued again
        after a change of status, as when the parent set the node back to ``planned``, it is a step,
        since the status changed, but still no new attempt, and ``reissued`` holds its revision.
        A verdict counts while its verifier still
        runs the attempt that gave it: {verdict: clean or found, result_sha256: the result it judged}.
        An invalid submission is (contract revision, codes) and a verdict on a node (result_sha256,
        status), every one the fold applied, in order, also when its verifier was prepared again.
        A file whose map is another task's is folded all the same; ``history`` refuses it.
        """
        if not MAP_FILE.fullmatch(name):
            raise WorkmapError("invalid_request", f"{name!r} is not a work map file")
        history = History()
        running: dict[str, object] = {}  # per node, the contract of its last prepared step
        verdicts: dict[tuple[str, str], dict] = {}
        # Each event's node as that event left it, not as its whole commit did: one workmap_update
        # can change a node more than once. A commit that does not apply leaves its observations
        # here too, so a commit reads only the observations of its own events.
        after: list[tuple[dict, str, str]] = []

        def observe(workmap: WorkMap, event: dict) -> None:
            value = event.get("id")
            node = workmap.nodes.get(value) if isinstance(value, str) else None
            if node is not None:
                after.append((event, node["status"], node["level"]))

        records = self._read(name)
        for workmap, commit in _applied(records, observe):
            _note_contracts(workmap, commit)
            mine = {id(event) for event in commit}
            states = {id(event): (status, level) for event, status, level in after if id(event) in mine}
            after.clear()
            history.workmap, touched, seen = workmap, [], set()
            for event in commit:
                for key in ("id", "from", "to"):
                    value = event.get(key)
                    if isinstance(value, str) and value in workmap.nodes and value not in seen:
                        seen.add(value)  # a carry's commit can touch thousands of nodes
                        touched.append(value)
                if event.get("op") == "verdict":  # checked when it applied: its verifier is a node
                    verifier = workmap.nodes[event["verifier"]]
                    verdicts[(event["verifier"], event["id"])] = {
                        "verdict": "found" if event.get("status") == "disputed" else "clean",
                        "result_sha256": event.get("result_sha256"),
                        "contract": verifier["refs"].get("contract_revision")}
                node = workmap.nodes.get(event.get("id")) if isinstance(event.get("id"), str) else None
                if node is None:
                    continue
                if event.get("op") == "invalid":  # checked when it applied: a contract, and codes if any
                    history.invalid.setdefault(node["id"], []).append(
                        (event["contract_revision"], tuple(event.get("codes", ()))))
                elif event.get("op") == "verdict":  # checked too: the hash its target holds, and a status
                    history.judged.setdefault(node["id"], []).append((event["result_sha256"], event["status"]))
                status, level = states.get(id(event), (node["status"], node["level"]))
                steps = history.steps.setdefault(node["id"], [])
                if event.get("op") == "prepared":
                    contract = event.get("contract_revision")
                    if running.get(node["id"]) == contract:
                        if steps and steps[-1]["status"] == "prepared":
                            continue
                        history.reissued.add(event["rev"])
                    running[node["id"]] = contract
                elif steps and (steps[-1]["status"], steps[-1]["level"]) == (status, level):
                    continue
                steps.append({"rev": event["rev"], "at": event["at"] if _is_stamp(event.get("at")) else None,
                              "op": event.get("op"), "by": event.get("by") if event.get("by") in AUTHORS else None,
                              "status": status, "level": level})
            history.touched = touched
        if history.workmap is not None:
            nodes = history.workmap.nodes
            history.verdicts = {pair: verdict for pair, verdict in verdicts.items()
                                if nodes[pair[0]]["refs"].get("contract_revision") == verdict["contract"]}
            _attach_usage(history.workmap, records)
        return history

    def history(self, task_id: object) -> History:
        """``fold_file`` for the map of ``task_id``."""
        task_id = _task_id(task_id)
        history = self.fold_file(f"{map_key(task_id)}.jsonl")
        if history.workmap is not None and history.workmap.task_id != task_id:
            raise WorkmapError("key_collision", "another task's map holds this file; choose another task_id")
        return history

    def applied_commits(self, name: str) -> tuple[str | None, list[list[dict]]]:
        """One map file's task id and the commits that applied, oldest first, each as its events;
        ``(None, [])`` for a file that holds no map. A report over the log reads these: a commit
        the fold skips is in none of them, as it is in no view."""
        if not MAP_FILE.fullmatch(name):
            raise WorkmapError("invalid_request", f"{name!r} is not a work map file")
        task_id, commits = None, []
        for workmap, commit in _applied(self._read(name)):
            task_id = workmap.task_id
            commits.append(commit)
        return task_id, commits

    def stored_result(self, task_id: object, node: dict) -> str | None:
        """The stored text of the result ``node`` holds, from a map already read."""
        return self._result(_task_id(task_id), node)

    def _result(self, task_id: str, node: dict) -> str | None:
        sha256 = node["refs"].get("result_sha256")
        if sha256 is None:
            return None
        for record in reversed(self._read(f"{map_key(task_id)}.results.jsonl")):
            if (isinstance(record, dict) and record.get("sha256") == sha256
                    and record.get("node") == node["id"] and _text_sha256(record.get("text")) == sha256):
                return record["text"]  # only a text that still hashes to what the map recorded
        return None

    def result_text(self, task_id: object, node_id: object) -> str | None:
        task_id = _task_id(task_id)
        workmap = self._existing_map(self._read(f"{map_key(task_id)}.jsonl"), task_id)
        return self._result(task_id, _existing(workmap, node_id, "node"))

    # --- parent writes -------------------------------------------------------------

    def _carry(self, draft: WorkMap, op: dict, where: str) -> tuple[list[dict], dict]:
        """One carry operation checked against the draft state: the events that copy the open nodes
        of another map of this workspace, and what the answer says of them. Only the map being
        written is locked; the other one is read as any reader reads it and never written."""
        source_id = op.get("from")
        if not _is_identifier(source_id):
            raise WorkmapError("invalid_request", f"{where}.from is the task ID of the map to carry from")
        if source_id == draft.task_id:
            raise WorkmapError("invalid_request", f"{where}: a map does not carry from itself")
        source = self._state(self._read(f"{map_key(source_id)}.jsonl"), source_id)
        if source is None:
            raise WorkmapError("unknown_map", f"{where}: no work map for task {source_id}")
        skip = op.get("except", [])
        if not isinstance(skip, list):
            raise WorkmapError("invalid_request", f"{where}.except is a list of node ids")
        for index, node_id in enumerate(skip):
            if _node_id(node_id, f"{where}.except[{index}]") not in source.nodes:
                raise WorkmapError("unknown_node", f"{where}.except[{index}]: map {source_id} has no node {node_id}")
        kept, edges, left_out, replan = _carry_plan(source, set(skip))
        if not kept:
            tally = ", ".join(f"{len(ids)} {reason}" for reason, ids in left_out.items())
            raise WorkmapError("invalid_request", f"{where}: map {source_id} has no node to carry ({tally})")
        taken = [node["id"] for node in kept if node["id"] in draft.nodes]
        if taken:
            more = f" and {len(taken) - CARRY_NAMED} more" if len(taken) > CARRY_NAMED else ""
            # A carry whose answer was lost is sent again: its nodes are here and hold the revision to close at.
            origins = [(draft.nodes[node_id].get("carried") or {}) for node_id in taken]
            earlier = sorted(origin["revision"] for origin in origins if origin.get("from") == source_id)
            told = (f"; an earlier carry copied {len(earlier)} of them from revision {earlier[0]}, so if its answer was "
                    f"lost, close {source_id} with expected_revision={earlier[0]}") if earlier else ""
            raise WorkmapError("invalid_request", f"{where}: this map already has {', '.join(taken[:CARRY_NAMED])}"
                                                  f"{more}; name them in except to carry the others{told}")
        was = {status: [node["id"] for node in kept if node["status"] == status] for status in CARRY_WAS}
        report = {"from": source_id, "revision": source.revision, "closed": source.closed,
                  "nodes": len(kept), "edges": len(edges), "edges_left_out": len(source.edges) - len(edges),
                  "left_out": {reason: _listed(ids) for reason, ids in left_out.items()},
                  "replan": _listed(list(replan)),
                  "was": {status: _listed(ids) for status, ids in was.items() if ids}}
        return _carry_events(source, kept, edges, replan), report

    def apply(self, task_id: object, ops: object, expected_revision: object = None) -> dict:
        """Apply parent operations together, or none of them; the first call creates the map.

        A carry adds ``carried`` to the answer: whether the map it read is closed, counts, the ids
        it left out by reason, the copied nodes to plan again (``replan``) and the copied nodes by
        the status the copy replaced (``was``). Its nodes are not listed in ``changed``. A call that
        carries writes at most CARRY_MAX_BYTES; a longer one is refused before anything is written."""
        task_id = _task_id(task_id)
        if not isinstance(ops, list) or not 1 <= len(ops) <= MAX_OPS:
            raise WorkmapError("invalid_request", f"ops is a list of 1 to {MAX_OPS} operations")
        if expected_revision is not None and (isinstance(expected_revision, bool)
                                              or not isinstance(expected_revision, int)):
            raise WorkmapError("invalid_request", "expected_revision is an integer")
        name = f"{map_key(task_id)}.jsonl"
        with self._writing(name) as (handle, records):
            current = self._state(records, task_id)
            revision = current.revision if current is not None else 0
            if expected_revision is not None and expected_revision != revision:
                raise WorkmapError("revision_conflict", f"the map is at revision {revision}, not {expected_revision}")
            draft = copy.deepcopy(current) if current is not None else WorkMap(task_id=task_id)
            events = []
            if current is None:
                revision += 1
                events.append({"op": "open", "by": "parent", "task_id": task_id, "rev": revision})
            named: list[dict] = []  # the events of the operations that name their nodes
            carried = carry_at = None
            for index in _in_order(ops):
                op, where = ops[index], f"ops[{index}]"
                kind = _operation(draft, op, where)
                if kind == "carry":
                    if carried is not None:
                        raise WorkmapError("invalid_request", f"{where}: one call carries from one map")
                    _refuse_during_update(where, "carry")
                    written, carried = self._carry(draft, op, where)
                    carry_at = where
                else:
                    written = [_parent_event(draft, kind, op, where)]
                    status = written[0].get("status")
                    if status == "done" or (status == "accepted" and written[0]["reason"] is not None):
                        _refuse_during_update(where, status)
                    named.extend(written)
                for event in written:
                    revision += 1
                    event["rev"] = revision
                    _apply_event(draft, event)
                    events.append(event)

            def bounded(length: int) -> None:
                if length > CARRY_MAX_BYTES:
                    raise WorkmapError("invalid_request", f"{carry_at}: this call would write {length} bytes, more "
                                                          f"than the {CARRY_MAX_BYTES} a call that carries may write; "
                                                          "carry part of the map, naming the rest in except, then "
                                                          "the rest in another call that names this part in except")
            self._commit(handle, name, events, records=records, check=bounded if carried is not None else None)
        changed = sorted({value for event in named for key in ("id", "from", "to")
                          if isinstance(value := event.get(key), str)})
        return {"status": "applied", "task_id": task_id, "revision": revision, "changed": changed,
                **({"carried": carried} if carried is not None else {})}

    # --- server writes -------------------------------------------------------------

    @staticmethod
    def _refuse_spent(workmap: WorkMap, records: list, node: dict, contract_revision: str | None) -> None:
        """A contract that has a result, or reached the invalid limit, is not prepared again.

        An identical request yields the same revision, so re-preparing it would reopen a finished
        attempt; the worker's next submission would then be taken or refused as the first one was.
        """
        if contract_revision is None:
            return
        spent = (workmap.invalid.get(contract_revision, 0) >= INVALID_LIMIT
                 or _result_of(records, contract_revision) is not None)
        if spent:
            raise WorkmapError("attempt_reused", f"this contract already has a result or reached the limit of "
                                                 f"invalid results on node {node['id']}; prepare a new attempt "
                                                 "with a new attempt_id")

    def check_preparable(self, task_id: object, node_id: object, inputs: list, *,
                         contract_revision: str | None = None,
                         result_type: str | None = None) -> list[tuple[str, str]]:
        """Refuse a node that cannot take a package; return the stored text of each input node.

        With the contract's revision, also refuse one that was already used up: the server knows
        the revision only once the package is assembled, so record_prepared checks it again. With the
        request's result_type, also refuse a node that verifies others unless it is a review.
        """
        task_id = _task_id(task_id)
        records = self._read(f"{map_key(task_id)}.jsonl")
        workmap = self._existing_map(records, task_id)
        if workmap.closed:
            raise WorkmapError("map_closed", "the map is closed")
        node = _existing(workmap, node_id, "workmap_node")
        if result_type is not None and result_type != "review" and workmap.targets(node["id"], "verifies"):
            raise WorkmapError("invalid_request", f"node {node['id']} verifies other nodes, so it is prepared "
                                                  f"only with result_type review, not {result_type}")
        if node["kind"] == "goal" or node["status"] not in PREPARABLE:
            raise WorkmapError("node_not_preparable",
                               f"node {node['id']} is a {node['kind']} in status {node['status']}; only a "
                               "planned, prepared, needs_attention or disputed non-goal node takes a package")
        self._refuse_spent(workmap, records, node, contract_revision)
        texts = []
        for index, input_id in enumerate(inputs):
            source = _existing(workmap, input_id, f"workmap_inputs[{index}]")
            text = self._result(task_id, source) if source["status"] in INPUT_STATUSES else None
            if text is None and source["status"] == "done":
                raise WorkmapError("input_not_ready", f"node {source['id']} was done outside the map and holds no "
                                                      f"result to pass on; name its ref ({source['ref']}) in the "
                                                      "task instead")
            if text is None:
                spent = source["status"] == "needs_attention"
                raise WorkmapError("input_not_ready", f"node {source['id']} has no validated result yet"
                                                      + (f"; {_ways_on(source)}" if spent else ""))
            texts.append((source["id"], text))
        return texts

    def record_prepared(self, task_id: object, node_id: object, *, contract_revision: str,
                        attempt_id: str, complexity: str | None, inputs: dict[str, str] | None = None) -> int:
        """Mark the node prepared; ``inputs`` are the pinned {node: result sha256} the worker was given."""
        task_id = _task_id(task_id)
        problem = _package_problem(contract_revision, attempt_id, inputs or None)
        if problem is not None:  # the fold would skip such an event, so it is never written
            raise WorkmapError("invalid_request", problem)
        name = f"{map_key(task_id)}.jsonl"
        with self._writing(name) as (handle, records):
            workmap = self._existing_map(records, task_id)
            node = _existing(workmap, node_id, "workmap_node")
            if workmap.closed or node["kind"] == "goal" or node["status"] not in PREPARABLE:
                raise WorkmapError("node_not_preparable", f"node {node['id']} no longer takes a package")
            self._refuse_spent(workmap, records, node, contract_revision)
            current = node["refs"]
            if current.get("attempt_id") == attempt_id and current.get("contract_revision") not in (
                    None, contract_revision):
                raise WorkmapError("attempt_reused", f"node {node['id']} already holds another contract for "
                                                     f"attempt {attempt_id}; a changed package needs a new attempt_id")
            event = {"op": "prepared", "by": "server", "id": node["id"], "rev": workmap.revision + 1,
                     "contract_revision": contract_revision, "attempt_id": attempt_id,
                     "complexity": complexity}
            if inputs:
                event["inputs"] = dict(inputs)
            _would_apply(workmap, [event])
            return self._commit(handle, name, [event], records=records)

    def _keep_text(self, task_id: str, node_id: str, contract_revision: str, sha256: str, text: str) -> None:
        name = f"{map_key(task_id)}.results.jsonl"
        with self._locked(name) as handle:  # appending needs no parse of what the file holds
            self._append(handle, name, [{"v": FORMAT_VERSION, "task_id": task_id, "node": node_id,
                                         "contract_revision": contract_revision, "sha256": sha256,
                                         "text": text}])
            # On disk before the map's event names it: a crash between the two writes must not
            # leave a result event whose text was still only in the page cache.
            os.fsync(handle.fileno())

    def record_result(self, task_id: object, node_id: object, *, contract_revision: str, attempt_id: str,
                      text: str, sha256: str, outcome: dict, handback: str) -> dict:
        """Keep a valid result and record it on its node; the first result of a contract is final.

        Only a prepared node takes a result, or one sent to needs_attention by this contract's own
        invalid results: a worker may still submit a valid one after them.
        """
        task_id = _task_id(task_id)
        # The fold would skip such an event, so it is never written.
        if (outcome.get("status"), outcome.get("level")) not in _RESULT_OUTCOMES:
            raise WorkmapError("invalid_request", "a result is validated at V1 or V2, or needs_attention at V0")
        problem = _result_fields(outcome.get("summary"), outcome.get("question"), handback,
                                 outcome.get("result_status"), outcome.get("escalation"))
        findings = outcome.get("findings")
        if problem is None and not _is_revision(sha256):
            problem = "a result hash is 64 lowercase hex digits"
        if problem is None and _text_sha256(text) != sha256:
            # The text is served only under its own hash, so a node validated under another hash
            # would hold a result that neither workmap_view nor a dependant's inputs could read.
            problem = "a result hash is the SHA-256 of the result text's UTF-8 bytes"
        if problem is None and isinstance(findings, dict) and any(key not in SEVERITIES for key in findings):
            problem = f"findings count the severities {', '.join(SEVERITIES)}"
        if problem is not None:
            raise WorkmapError("invalid_request", problem)
        name = f"{map_key(task_id)}.jsonl"
        with self._writing(name) as (handle, records):
            workmap = self._existing_map(records, task_id)
            node = _existing(workmap, node_id, "workmap.node")
            earlier = _result_of(records, contract_revision)
            if earlier is not None:
                if node["refs"].get("contract_revision") != contract_revision:
                    # The node was prepared again: the old contract's result, even repeated, is stale.
                    raise WorkmapError("stale_contract", f"node {node['id']} was prepared again; this "
                                                         "contract is no longer its current attempt")
                if earlier.get("result_sha256") != sha256:
                    # A closed map takes neither a new package nor an acceptance: there is no way on to name.
                    way = "the map is closed, so the node takes no other" if workmap.closed else _ways_on(node)
                    raise WorkmapError("already_submitted", "a different result is already recorded for this "
                                                            f"contract, and the first is final; {way}")
                return {"task_id": task_id, "node": node["id"], "status": node["status"],
                        "level": node["level"], "revision": workmap.revision, "duplicate": True}
            _require_open(workmap, node, contract_revision)
            if node["refs"].get("attempt_id") != attempt_id:
                raise WorkmapError("stale_contract", f"node {node['id']} holds attempt "
                                                     f"{node['refs'].get('attempt_id')}, not {attempt_id}")
            event = {"op": "result", "by": "server", "id": node["id"], "rev": workmap.revision + 1,
                     "contract_revision": contract_revision, "attempt_id": attempt_id,
                     "result_sha256": sha256, "handback": handback,
                     **{key: outcome.get(key) for key in ("status", "level", "summary", "checks", "findings",
                                                          "limitations", "result_status", "question",
                                                          "escalation")}}
            events = [event]
            # Only a review gives a verdict: its outcome carries findings, {} when it found none. Any
            # other result's findings are None, even when a verifies edge was added after its node
            # was prepared.
            if event["status"] == "validated" and event["findings"] is not None:
                severe = sum(event["findings"].get(level, 0) for level in ("critical", "high"))
                # A verdict certifies the text the verifier was given: only a target that still holds
                # the result pinned in the verifier's own prepared event takes one, and accepted
                # (the user's V4 decision), needs_attention and planned targets never do.
                pinned = node["refs"].get("inputs") or {}
                for target in workmap.targets(node["id"], "verifies"):
                    held = workmap.nodes[target]
                    if (held["status"] not in VERDICT_TARGETS or pinned.get(target) is None
                            or held["refs"].get("result_sha256") != pinned[target]):
                        continue
                    events.append({"op": "verdict", "by": "server", "id": target, "verifier": node["id"],
                                   "rev": events[-1]["rev"] + 1, "result_sha256": pinned[target],
                                   "status": "disputed" if severe else "verified",
                                   "level": None if severe else "V3"})
            _would_apply(workmap, events)  # before the text is kept: a refused write leaves no orphan
            # The text is kept first, so the event never names a missing text, and only once the
            # map has room for the events, so a full map leaves no orphan text either.
            revision = self._commit(handle, name, events, records=records, first=lambda: self._keep_text(
                task_id, node["id"], contract_revision, sha256, text))
        return {"task_id": task_id, "node": node["id"], "status": event["status"], "level": event["level"],
                "revision": revision, "duplicate": False}

    def record_invalid(self, task_id: object, node_id: object, *, contract_revision: str,
                       codes: list[str], escalation: dict | None = None) -> int:
        """Count an invalid submission; the limit sends the node's current attempt to needs_attention.

        Only a submission the node could still take is counted: once the contract has a result, or
        the node was prepared again, settled or set aside, an invalid one (such as the worker's own
        one-line hand-back, validated by mistake) is refused and the map is left alone.
        """
        task_id = _task_id(task_id)
        if not _escalation_ok(escalation):  # the fold would skip such an event, so it is never written
            raise WorkmapError("invalid_request", f"an escalation has only {', '.join(ESCALATION_KEYS)}, each one line")
        name = f"{map_key(task_id)}.jsonl"
        with self._writing(name) as (handle, records):
            workmap = self._existing_map(records, task_id)
            node = _existing(workmap, node_id, "workmap.node")
            if _result_of(records, contract_revision) is not None:
                raise WorkmapError("already_submitted", "this contract already has a result; an invalid "
                                                        "submission is not counted")
            _require_open(workmap, node, contract_revision)
            count = workmap.invalid.get(contract_revision, 0) + 1
            # Each code as one line of at most CODE_MAX characters, which is what the fold accepts.
            kept = [" ".join(code.split())[:CODE_MAX].rstrip() for code in codes if isinstance(code, str)]
            kept = [code for code in kept if _is_line(code, CODE_MAX)][:CODES_KEPT]
            # At the limit a prepared node goes to needs_attention; a later invalid submission only
            # counts, with no status, and the fold leaves the node's status as it is.
            event = {"op": "invalid", "by": "server", "id": node["id"], "rev": workmap.revision + 1,
                     "contract_revision": contract_revision, "codes": kept, "escalation": escalation,
                     "status": "needs_attention" if node["status"] == "prepared" and count >= INVALID_LIMIT
                     else None}
            _would_apply(workmap, [event])
            self._commit(handle, name, [event], records=records)
        return count

    def record_usage(self, task_id: object, node_id: object, *, contract_revision: str, valid: bool,
                     rejection_codes: list[str], counters: dict) -> bool:
        """Keep what the server counted of one submission of a contract this node ran: its
        transcript's usage counters, whether it was valid and the codes it was rejected with.

        The record is a line without a revision: it changes no status, level, count or revision,
        so the attempt's ``usage`` entry is all it moves, and it moves it forwards only. A record
        that would not take the place of the one the node shows (``_usage_rank``) is not written:
        the same one again, an invalid submission's once the node shows the result's, or a read
        of the transcript from before the one shown. A submission that wrote its event first can
        deliver either of the last two last. So the call is safe to repeat. It is kept for any
        attempt the node ever ran while the map is open; returns whether a line was written.

        The records have their own budget inside the log's cap and take no room from the events
        (``_commit``). Once it has no room left for a record of the longest kind, the map takes
        no further one: ``usage_full``, which ``usage_spent`` tells a view from the log alone.
        The cap itself holds for this write as for any other. Where everything else already
        fills more than its share of the log, as a server without usage records may have left
        it or torn lines a full one, a record that would take the file past
        ``MAX_STORE_BYTES`` is refused with ``store_full``.
        """
        task_id = _task_id(task_id)
        # Each code as one line of at most CODE_MAX characters, as record_invalid keeps them.
        kept = [" ".join(code.split())[:CODE_MAX].rstrip() for code in rejection_codes if isinstance(code, str)]
        record = {"op": USAGE_OP, "by": "server", "id": node_id, "contract_revision": contract_revision,
                  "valid": valid, "rejection_codes": [code for code in kept if _is_line(code, CODE_MAX)][:CODES_KEPT],
                  "counters": counters}
        if not _is_usage_record(record):  # the fold would skip such a line, so it is never written
            raise WorkmapError("invalid_request", "a usage record names a node and a contract revision, is "
                                                  "valid or carries rejection codes, and holds counted usage")
        name = f"{map_key(task_id)}.jsonl"
        if self.stamp(name) is None:  # a record never creates the log it would be kept in
            raise WorkmapError("unknown_map", f"no work map for task {task_id}")
        with self._writing(name) as (handle, records):
            workmap = self._existing_map(records, task_id)
            node = _existing(workmap, node_id, "workmap.node")
            if workmap.closed:
                raise WorkmapError("map_closed", "the map is closed")
            if workmap.contracts.get(contract_revision, (None, None))[0] != node["id"]:
                raise WorkmapError("invalid_request", f"node {node['id']} never ran this contract")
            shown = next((entry for entry in node.get("usage", ())
                          if entry["contract_revision"] == contract_revision), None)
            if shown is not None and _usage_rank(valid, counters) <= _usage_rank(shown["valid"], shown["counters"]):
                return False
            data = self._encode([{**record, "v": FORMAT_VERSION, "at": _iso(self.clock())}])
            if len(data) > USAGE_RECORD_MAX:  # the room the budget keeps is for the longest record there is
                raise WorkmapError("invalid_request", f"a usage record is at most {USAGE_RECORD_MAX} bytes")
            if usage_spent(workmap):
                raise WorkmapError("usage_full", f"the usage records of this map fill their {USAGE_MAX_BYTES} "
                                                 "bytes; it keeps no further counters")
            safe_store.append_line(handle, data, MAX_STORE_BYTES, self.directory / name)
        return True

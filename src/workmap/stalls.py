"""Loops and stalls of a work map's nodes, read from its event history when a view is rendered.

Nothing here is stored: every signal comes from what ``WorkmapStore.fold_file`` keeps of the
committed events, so a map written before this module shows its signals too. The thresholds are
starting values that no run of Agents-Core has measured.

The signals say how old a node's state is and how often it came back, never whether a worker still
runs: the map holds no lease and no heartbeat, so a node prepared long ago may have a worker at
work. An identical result submitted again under its contract is answered as a duplicate and leaves
no event, so the history cannot count it; what it does hold of a result coming back is each
verdict a verifier's submission gave on it, and the disputing ones are what a signal counts.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re

from src.workmap.store import SETTLED, History, WorkMap, done_problem

# An attempt's last invalid submissions carry the same validation codes this many times in a row.
SAME_CODES = 3
# This many attempts in a row ended without a settled result, in one of FAILED or prepared again
# before any outcome: six alternations between prepared and that end.
FAILED_ATTEMPTS = 3
# One unchanged result was disputed this many times, by one verifier run again or by several.
SAME_DISPUTES = 4
# How long a node may stay prepared, in seconds.
PREPARED_SECONDS = 60 * 60
FAILED = ("needs_attention", "disputed")
# What an attempt can end in: one of FAILED, or a result the map holds as settled.
OUTCOMES = FAILED + SETTLED
# A node whose attempts can still loop: it takes a new package, or runs one.
LOOPING = ("planned", "prepared") + FAILED
CODES_SHOWN = 3
# What the reasons of a node that is still prepared open with: a signal dates a state, the worker
# of that attempt may still be at work, and a new attempt would make its result stale.
CHECK_WORKER = "check its worker before a new attempt"
# English completion phrasing in a parent-authored summary of a planned node that can be marked done.
_COMPLETE_SUMMARY = re.compile(
    r"\b(?:completed|merged|closed|shipped|finished|resolved|landed)\b",
    re.IGNORECASE,
)
_NEGATED_COMPLETE = re.compile(
    r"\b(?:not(?:\s+yet)?|never|[a-z]+n['’]t)\s+(?:(?:been|be)\s+)?"
    r"(?:completed|merged|closed|shipped|finished|resolved|landed)\b",
    re.IGNORECASE,
)
UNMARKED_LIMIT = 5


def _span(seconds: float) -> str:
    """An age as its two largest units: 2d 3h, 2h 5m, 12m. Minutes alone show only under a
    ``PREPARED_SECONDS`` below an hour, which is a value to tune and not a fixed one."""
    minutes = int(seconds // 60)
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _seconds(stamp: object) -> float | None:
    """The time of a step's ``at``, which is a stamp as the store writes it or None."""
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _starts_attempt(step: dict, reissued: set[int]) -> bool:
    """A ``prepared`` step starts an attempt unless it issued the node's last contract once more."""
    return step["op"] == "prepared" and step["rev"] not in reissued


def _failed_attempts(node: dict, steps: list[dict], reissued: set[int]) -> str | None:
    """The node's last attempts each ended without a settled result, ``FAILED_ATTEMPTS`` or more.

    An attempt is a ``prepared`` step that starts one, and its outcome the last status of OUTCOMES
    the node took before the next one. The same contract issued again after a change of status
    is a step but the same attempt (``History.reissued``). An attempt counts when its outcome is
    one of FAILED, and when it has none because the node was prepared again first, as after a
    worker that never answered. One that ended settled ends the run; the last attempt neither
    counts nor ends it while it has no outcome.
    """
    if node["status"] not in LOOPING:
        return None
    run, outcome, attempted = 0, None, False
    for step in steps:
        if _starts_attempt(step, reissued):
            if attempted:
                run = 0 if outcome in SETTLED else run + 1
            outcome, attempted = None, True
        elif step["status"] in OUTCOMES:
            outcome = step["status"]
    if outcome is not None:
        run = 0 if outcome in SETTLED else run + 1
    if run < FAILED_ATTEMPTS:
        return None
    return f"{run} attempts in a row without a settled result"


def _same_codes(workmap: WorkMap, node: dict, invalid: list[tuple[str, tuple[str, ...]]]) -> str | None:
    """The current attempt's last invalid submissions carry the same codes, ``SAME_CODES`` times or
    more, and no result has followed them."""
    contract = node["refs"].get("contract_revision")
    if node["status"] not in ("prepared", "needs_attention") or contract in workmap.resulted or not invalid:
        return None
    last = frozenset(invalid[-1][1])
    count = 0
    for revision, codes in reversed(invalid):
        if revision != contract or frozenset(codes) != last:
            break
        count += 1
    if not last or count < SAME_CODES:
        return None
    names = list(dict.fromkeys(invalid[-1][1]))
    shown = ", ".join(names[:CODES_SHOWN])
    more = f" and {len(names) - CODES_SHOWN} more" if len(names) > CODES_SHOWN else ""
    return f"the same invalid codes {count} times in a row ({shown}{more})"


def _same_disputes(node: dict, judged: list[tuple[str, str]]) -> str | None:
    """The result a still disputed node holds was disputed ``SAME_DISPUTES`` times or more.

    Every verdict event counts, so one verifier run again on the unchanged result adds to it as
    another verifier does. A clean verdict is no repeat of a failure: four verifiers that found
    nothing are a fan-out, not a loop.
    """
    if node["status"] != "disputed":
        return None
    held = node["refs"].get("result_sha256")
    count = sum(1 for judged_hash, status in judged if judged_hash == held and status == "disputed")
    if count < SAME_DISPUTES:
        return None
    return f"the same result disputed {count} times"


def _prepared_age(node: dict, steps: list[dict], reissued: set[int], now: float) -> str | None:
    """The node's current attempt was first prepared ``PREPARED_SECONDS`` ago or earlier: issuing
    its contract again keeps the time the attempt started."""
    if node["status"] != "prepared":
        return None
    started = next((_seconds(step["at"]) for step in reversed(steps) if _starts_attempt(step, reissued)), None)
    if started is None or now - started < PREPARED_SECONDS:
        return None
    return f"prepared {_span(now - started)} ago"


def signals(history: History, now: float) -> dict[str, list[str]]:
    """Why each looping or stalled node of an open map needs the parent.

    Urgent loop and failure signals (repeated disputes, failed attempts, repeated invalid codes)
    precede pure prepared-age warnings so tight map budgets never crowd out active loops, keeping
    creation order within each tier. ``now`` is the clock the ages are taken against, in seconds
    since the epoch. A node that the parent settled or set aside shows nothing, and neither does a
    closed map: nothing more happens to either. The reasons of a node that is still prepared open
    with CHECK_WORKER.
    """
    workmap = history.workmap
    if workmap is None or workmap.closed:
        return {}
    urgent: dict[str, list[str]] = {}
    aged: dict[str, list[str]] = {}
    for node_id, node in workmap.nodes.items():
        steps = history.steps.get(node_id, [])
        loop_reasons = [reason for reason in (_failed_attempts(node, steps, history.reissued),
                                              _same_codes(workmap, node, history.invalid.get(node_id, [])),
                                              _same_disputes(node, history.judged.get(node_id, [])))
                        if reason is not None]
        age_reason = _prepared_age(node, steps, history.reissued, now)
        reasons = loop_reasons + ([age_reason] if age_reason is not None else [])
        if not reasons:
            continue
        full = ([CHECK_WORKER] if node["status"] == "prepared" else []) + reasons
        (urgent if loop_reasons else aged)[node_id] = full
    return {**urgent, **aged}


def _has_completion_language(text: str) -> bool:
    """Whether ``text`` states completion in English without simple preceding negation."""
    cleaned = _NEGATED_COMPLETE.sub("", text)
    return _COMPLETE_SUMMARY.search(cleaned) is not None


def unmarked_nodes(history: History, *, limit: int = UNMARKED_LIMIT) -> list[dict]:
    """Planned parent-authored nodes eligible for ``done`` whose summary already reads complete.

    Advisory only: skips goals, verifiers, nodes that hold results, and non-parent states by
    reusing ``done_problem``.
    """
    workmap = history.workmap
    if workmap is None or workmap.closed or limit <= 0:
        return []
    found: list[dict] = []
    for node_id, node in workmap.nodes.items():
        if node["status"] != "planned" or done_problem(workmap, node) is not None:
            continue
        steps = history.steps.get(node_id, [])
        if steps and steps[-1].get("by") != "parent":
            continue
        summary = node.get("summary") or ""
        if not _has_completion_language(summary):
            continue
        found.append({"id": node_id, "summary": summary})
        if len(found) >= limit:
            break
    return found

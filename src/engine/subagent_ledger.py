"""Private ledger of tiered worker outcomes: routing facts and counters only, never task text.

On by default (``ENABLED_BY_DEFAULT``, the owner's decision of 2026-12-23 in #893), and
``AGENTS_SUBAGENT_LEDGER=0`` turns it off. It is the installation's own local file and the only
thing validate_subagent_result writes: that tool never writes workspace or work-map state, which
is what its read-only annotation stands for. One JSON line per prepared package with an
execution and per validation of such a contract, in the installation's
``data/subagent-tiers/ledger.jsonl``. Task IDs are stored hashed, and a validation names its
contract by the first 16 characters of its revision.
A validation also keeps the codes an invalid result was rejected with and, when the result was
read from a worker's transcript, that transcript's usage counters (``src/transcript_usage.py``,
#893): numbers and a model id, never the text they were counted from. The server passes none
for a result that named another task, attempt or contract, so a transcript that is not known
to be this contract's worker's is never counted under it. A write failure is logged
and never fails the tool call. ``summarize`` shows per client, tier and model how often light
workers were accepted without escalation, counting one outcome per contract (its last
validation, so a worker's own self-checks before the parent's do not count again), both as
all-time counts and as a recent rate: the outcomes filtered in time order with fading memory
(``src/estimation/rate.py``), so a model or client change shows up instead of being averaged
away by months of history.
"""
from __future__ import annotations

from collections import Counter
import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import threading

from src.estimation import rate

logger = logging.getLogger(__name__)

LEDGER_MAX_BYTES = 5 * 1024 * 1024
# How much of a contract revision a validation entry keeps: enough to tell contracts apart.
CONTRACT_CHARS = 16
# How fast old outcomes stop counting in the recent acceptance rate: an outcome weighs
# half as much after this many days. A chosen setting, not a measurement.
ACCEPTANCE_HALF_LIFE_DAYS = 14.0
# Whether the ledger records when AGENTS_SUBAGENT_LEDGER is not set: this one constant is the
# default. The owner decided it on 2026-12-23 (#893): on, counters and hashes only, in the
# installation's local JSONL. AGENTS_SUBAGENT_LEDGER=0 turns it off.
ENABLED_BY_DEFAULT = True
_lock = threading.Lock()


def ledger_path() -> Path:
    from src.engine import config  # lazy: the report script reads a given path without it

    return Path(config.INSTALL_DATA_DIR) / "subagent-tiers" / "ledger.jsonl"


def _task(task_id: str) -> str:
    return hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]


def _execution(execution) -> dict:
    return {"client": execution.client, "complexity": execution.complexity, "tier": execution.tier,
            "model": execution.model, "reasoning_effort": execution.reasoning_effort}


def enabled() -> bool:
    """Whether the ledger records. A value that is set decides: 1, true, on or yes turn it on,
    anything else, such as 0, off. Without one the default does."""
    value = os.environ.get("AGENTS_SUBAGENT_LEDGER", "").strip().lower()
    return value in ("1", "true", "on", "yes") if value else ENABLED_BY_DEFAULT


def append(entry: dict) -> None:
    """Append one line when the ledger is enabled, rotating to ``ledger.jsonl.1`` past the size cap."""
    if not enabled():
        return
    path = ledger_path()
    line = json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **entry},
                      ensure_ascii=False, sort_keys=True) + "\n"
    try:
        with _lock:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size + len(line.encode("utf-8")) > LEDGER_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError as error:
        logger.warning("Subagent tier ledger write failed for %s: %s", path, error)


def record_prepared(package) -> None:
    execution = package.execution
    if execution is None:
        return
    append({"event": "prepared", "task": _task(package.task_id), "attempt_id": package.attempt_id,
            **_execution(execution), "requested_tier": execution.requested_tier,
            "source": execution.source, "floor_reasons": list(execution.floor_reasons)})


def record_validation(outcome, *, usage: dict | None = None) -> None:
    """One line for a validation of a tiered contract. ``usage`` is the usage counters of the
    transcript the result was read from, None when it came from no transcript or the server
    withheld them from a result that named another contract; ``model`` beside it stays the model
    the tier planned, ``usage.model`` the one the transcript names."""
    if outcome is None:
        return
    escalation = outcome.escalation
    append({"event": "validated", "task": _task(outcome.task_id), "attempt_id": outcome.attempt_id,
            **({"contract": outcome.contract_revision[:CONTRACT_CHARS]} if outcome.contract_revision else {}),
            **_execution(outcome.execution), "valid": outcome.valid, "status": outcome.status,
            "failed_checks": outcome.failed_checks,
            "escalation": escalation.tier if escalation else None,
            "escalation_reason": escalation.reason if escalation else None,
            "rejection_codes": list(outcome.rejection_codes), "usage": usage})


def read_entries(path: Path | str | None = None) -> list[dict]:
    """Entries of the rotated copy, then the current file; malformed lines are skipped."""
    path = Path(path) if path is not None else ledger_path()
    entries = []
    for source in (path.with_name(path.name + ".1"), path):
        try:
            text = source.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                entries.append(value)
    return entries


def _timestamp(entry: dict) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(entry["at"])).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _accepted(entry: dict) -> bool:
    return bool(entry.get("valid")) and entry.get("status") == "completed" and not entry.get("escalation")


def _recent(estimate, now: float) -> dict:
    current = rate.forward(estimate, max(now, estimate.at), ACCEPTANCE_HALF_LIFE_DAYS)
    low, high = rate.band(current)
    return {"rate": round(current.mean, 3), "low": round(low, 3), "high": round(high, 3)}


def summarize(entries: list[dict], now: float | None = None) -> list[dict]:
    """Counts per (client, tier, model), in first-seen order, plus the recent acceptance rate.

    A contract counts once, by its last validation: a worker that checks its own draft before
    the parent validates it leaves several entries for one outcome. Entries without a
    ``contract`` (written before it was recorded) count one each.
    ``recent_acceptance`` filters the timed validations in file order (the ledger is
    append-only, so that is time order) and is carried to ``now``; it is ``None`` for a
    row without one. Untimed entries still count but do not move the rate.
    """
    now = dt.datetime.now(dt.timezone.utc).timestamp() if now is None else now
    last = {entry["contract"]: index for index, entry in enumerate(entries)
            if entry.get("event") == "validated" and isinstance(entry.get("contract"), str)}
    rows: dict[tuple, dict] = {}
    estimates: dict[tuple, object] = {}
    for index, entry in enumerate(entries):
        key = (entry.get("client") or "unknown", entry.get("tier"), entry.get("model") or "inherit")
        row = rows.setdefault(key, {"client": key[0], "tier": key[1], "model": key[2], "prepared": 0,
                                    "validated": 0, "accepted": 0, "invalid": 0, "escalations": Counter()})
        if entry.get("event") == "prepared":
            row["prepared"] += 1
        elif entry.get("event") == "validated":
            contract = entry.get("contract")
            if isinstance(contract, str) and last[contract] != index:
                continue  # a later validation of the same contract stands for it
            row["validated"] += 1
            if entry.get("valid") is False:
                row["invalid"] += 1
            if entry.get("escalation"):
                row["escalations"][entry["escalation"]] += 1
            elif _accepted(entry):
                row["accepted"] += 1
            at = _timestamp(entry)
            if at is not None:
                estimate = estimates.get(key) or rate.prior(at)
                estimates[key] = rate.observe(estimate, _accepted(entry), at, ACCEPTANCE_HALF_LIFE_DAYS)
    return [{**row, "escalations": dict(row["escalations"]),
             "recent_acceptance": _recent(estimates[key], now) if key in estimates else None}
            for key, row in rows.items()]


def _recent_cell(recent: dict | None) -> str:
    if not recent:
        return "-"
    return f"{recent['rate']:.0%} ({recent['low']:.0%}-{recent['high']:.0%})"


def format_table(rows: list[dict]) -> str:
    header = ("client", "tier", "model", "prepared", "validated", "accepted", "recent", "invalid", "escalations")
    table = [header] + [(row["client"], row["tier"], row["model"], str(row["prepared"]), str(row["validated"]),
                         str(row["accepted"]), _recent_cell(row.get("recent_acceptance")), str(row["invalid"]),
                         ", ".join(f"{tier}={count}" for tier, count in row["escalations"].items()) or "-")
                        for row in rows]
    widths = [max(len(line[column]) for line in table) for column in range(len(header))]
    return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip()
                     for line in table)

"""What a watch is, how a request for one is read and how an answer shows it. No I/O."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import uuid

from src.cooperation.store import CooperationError

#: A timer's life: it waits, fires once, and stays open until somebody has handled it. A cancelled one never fired.
WAITING, FIRED, HANDLED, CANCELLED = STATES = ("waiting", "fired", "handled", "cancelled")
#: What a listing can keep: one state, the ones that still need somebody (the default), or all of them.
VIEWS = {**{state: (state,) for state in STATES}, "open": (WAITING, FIRED), "all": STATES}

MIN_SECONDS = 1
MAX_SECONDS = 366 * 24 * 60 * 60  # a year, so that a yearly date fits
MAX_PURPOSE = 500
MAX_LABEL = 200
MAX_IDS = 20
LIST_DEFAULT, LIST_MAX = 30, 100


class WatchError(CooperationError):
    """A refusal with a code for the caller. The store under it raises its base class."""


def invalid(message: str) -> WatchError:
    return WatchError("invalid_request", message)


def iso(moment: float) -> str:
    """UTC and whole seconds. A time is cut, never rounded up, so no answer names a moment that is still to come."""
    return datetime.fromtimestamp(math.floor(moment), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(value, name: str, limit: int, *, required: bool = False) -> str | None:
    """One line of printable text, or None for an absent or blank optional value."""
    if value is not None and not isinstance(value, str):
        raise invalid(f"{name} must be text")
    line = " ".join((value or "").split())
    if not line:
        if required:
            raise invalid(f"{name} is required")
        return None
    if len(line) > limit:
        raise invalid(f"{name} takes at most {limit} characters, this one has {len(line)}")
    if not line.isprintable():
        raise invalid(f"{name} holds a character that cannot be printed")
    return line


def due(now: float, due_at=None, due_in_seconds=None) -> float:
    """When the timer fires, on the service's clock: from a time with its offset, or from a number of seconds."""
    if (due_at is None) == (due_in_seconds is None):
        raise invalid("give exactly one of due_at and due_in_seconds")
    if due_in_seconds is not None:
        if isinstance(due_in_seconds, bool) or not isinstance(due_in_seconds, (int, float)):
            raise invalid("due_in_seconds must be a number")
        moment = now + due_in_seconds
    else:
        try:
            parsed = datetime.fromisoformat(due_at.strip())
            if parsed.utcoffset() is None:
                raise invalid("due_at needs its UTC offset, as in 2027-01-05T06:00:00+01:00")
            moment = parsed.timestamp()
        except WatchError:
            raise
        except (AttributeError, ValueError, OverflowError):
            raise invalid("due_at must be an ISO 8601 time, as in 2027-01-05T06:00:00+01:00") from None
    # Not "moment < ...": a NaN compares false with everything and would pass.
    if not now + MIN_SECONDS <= moment:
        raise invalid(f"the time has passed or is less than {MIN_SECONDS} second ahead; the service's clock says {iso(now)}")
    if moment > now + MAX_SECONDS:
        raise invalid(f"a timer reaches at most {MAX_SECONDS // 86400} days ahead")
    return moment


def identifiers(values) -> list[str]:
    """The ids a call names, each once and in its order."""
    values = [values] if isinstance(values, str) else values
    if not isinstance(values, (list, tuple)) or not values or len(values) > MAX_IDS:
        raise invalid(f"name 1 to {MAX_IDS} watch ids")
    found = []
    for value in values:
        try:
            found.append(str(uuid.UUID(value)))
        except (AttributeError, TypeError, ValueError):
            raise invalid("a watch id is the watch_id that watch_create returned") from None
    return list(dict.fromkeys(found))


def view(row: dict, now: float, *, waited_on: bool | None = None) -> dict:
    """One watch as the tools and the waiter show it, without the fields that are empty."""
    shown = {"watch_id": row["id"], "kind": "timer", "state": row["state"], "purpose": row["purpose"],
             "due_at": iso(row["due_at"])}
    if row["state"] == WAITING:
        shown["due_in_seconds"] = max(0, math.ceil(row["due_at"] - now))
        if waited_on is not None:
            shown["waited_on"] = waited_on
    for name in ("task_id", "node", "session_id", "note"):
        if row[name] is not None:
            shown[name] = row[name]
    for name in ("created_at", "fired_at", "told_at", "ended_at"):
        if row[name] is not None:
            shown[name] = iso(row[name])
    if row["fired_at"] is not None:
        shown["late_seconds"] = max(0, math.floor(row["fired_at"] - row["due_at"]))
    return shown


def line(shown: dict) -> str:
    """The one line a waiter ends with. Everything but the purpose comes from the service, and the purpose is quoted."""
    purpose = json.dumps(shown["purpose"], ensure_ascii=False)
    if shown["state"] == FIRED:
        return (f"Timer {shown['watch_id']} fired at {shown['fired_at']} (due {shown['due_at']}): {purpose}. "
                "When this is done, close it with watch_cancel.")
    return f"Timer {shown['watch_id']} is {shown['state']} and no longer waits: {purpose}."

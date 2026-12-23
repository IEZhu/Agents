"""Dates a reader can reason with (#867): the server's clock and each row's ``as_of``.

A model has no clock and subtracts dates badly, so a timestamp alone does not tell it how
old a row is. Every answer of ``read_history``, ``read_shared_memory`` and ``claim_lookup``
therefore carries ``now``, and every row of theirs three keys:

- ``as_of``: the moment the row's content speaks of;
- ``as_of_source``: where that moment comes from, one of ``SOURCES``;
- ``age_days``: how long before ``now`` that was.

Both moments are UTC, to the second, with a ``Z``. A row whose moment is unknown (a journal
heading edited by hand, a time no calendar holds) carries None for all three: it is undated,
never guessed.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Dict, Optional, Union

SECONDS_PER_DAY = 86_400.0

# Where a row's ``as_of`` comes from.
ENTRY_TIME = "entry_time"  # a journal entry's heading: when the turn was logged
FRONTMATTER_MODIFIED = "frontmatter_modified"  # a memory file's own ``modified`` field
FILE_MTIME = "file_mtime"  # the newest modification time among a memory file's copies
LAST_VERDICT = "last_verdict"  # a claim's newest verdict
SOURCES = (ENTRY_TIME, FRONTMATTER_MODIFIED, FILE_MTIME, LAST_VERDICT)

RowDates = Dict[str, Union[str, float, None]]


def clock() -> float:
    """The server's clock as a POSIX time; a tool reads it once per answer."""
    return time.time()


def utc(seconds: Optional[float]) -> Optional[str]:
    """``seconds`` as ``YYYY-MM-DDTHH:MM:SSZ``, or None for a time no calendar holds."""
    if seconds is None:
        return None
    try:
        moment = datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def age_days(moment: float, now: float) -> float:
    """Days from ``moment`` to ``now``, to one decimal; 0.0 for a moment that is not in the past."""
    return round(max(0.0, now - moment) / SECONDS_PER_DAY, 1)


def dates(moment: Optional[float], source: str, now: float) -> RowDates:
    """The three keys of a row whose content speaks of ``moment``; all None when it has none."""
    as_of = utc(moment)
    if as_of is None:
        return {"as_of": None, "as_of_source": None, "age_days": None}
    return {"as_of": as_of, "as_of_source": source, "age_days": age_days(moment, now)}


__all__ = ["ENTRY_TIME", "FILE_MTIME", "FRONTMATTER_MODIFIED", "LAST_VERDICT", "SOURCES", "age_days", "clock",
           "dates", "utc"]

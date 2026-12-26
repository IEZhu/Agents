"""The server's date, as a persona answer and a worker package state it (#869).

Neither a persona bundle nor a worker package told the model what day it is: the only time the
server gave was the timestamp ``log_interaction`` returns at the end of a turn, which a session
logged by a Stop hook never sees. Both surfaces now carry the server's local date with its UTC
offset. It is a date and not a time, because a worker contract hashes it: equal requests
prepared on one day, at one UTC offset, still yield one contract.
"""
from __future__ import annotations

from datetime import datetime, timedelta


def now() -> datetime:
    """The server's local time with its UTC offset: the one place the clock is read."""
    return datetime.now().astimezone()


def today() -> str:
    """The server's local date and UTC offset, as ``2026-12-24 (UTC+01:00)``.

    ``PreparedAt`` in ``src/schemas/subagent.py`` holds a worker contract to this form. The offset
    is composed by hand: ``strftime("%z")`` gives ``+0100``, without the colon. An offset with
    seconds is cut to whole minutes.
    """
    moment = now()
    offset = moment.utcoffset()
    if offset is None:
        raise ValueError("The server clock returned a time without a UTC offset.")
    sign = "-" if offset < timedelta(0) else "+"
    hours, minutes = divmod(int(abs(offset).total_seconds()) // 60, 60)
    return f"{moment.date().isoformat()} (UTC{sign}{hours:02d}:{minutes:02d})"

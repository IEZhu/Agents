"""Scan the transcripts into saved days, and check the store against a second count (#916).

``scan`` reads every transcript modified since the start of its first day once, sorts the rows into
the days up to today and merges each day into its file (``store.save``). ``coverage`` counts the
prompted threads of each day by a second, simpler method and compares them with the store. The
service's loop (#917) passes a ``Memory`` of the last completed scan and a stop event.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path

from src.environments import is_link
from src.thread_status import managed_status

from . import records, settings as settings_module, store
from .settings import SettingsError
from .transcripts import EARLIEST, Reader, _rows, parse_time

MAX_DAYS = 30


def _config_dirs(state: Path, config_dirs):
    if config_dirs is not None:
        return list(config_dirs)
    from src.daemon.client_dirs import claude_config_dirs
    return claude_config_dirs(state)


def _days(current, now: datetime, count: int) -> list:
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_DAYS:
        raise SettingsError(f"--days takes a number from 1 to {MAX_DAYS}")
    today = current.day_of(now)
    return [today - timedelta(days=offset) for offset in range(count - 1, -1, -1)]


def _spans(state: Path, current, days) -> list:
    """``(day, start, end)`` per day: a day that has a file keeps the bounds stored in it."""
    saved = store.load_days(state, days)
    return [(day, *(store.bounds(saved[day]) if day in saved else current.bounds(day))) for day in days]


def scan(state: Path, days: int = 1, now: datetime | None = None, *, config_dirs=None, git=None,
         link_check=is_link, memory=None, stop=None, settings=None, earliest: date | None = None) -> list:
    """Scan the last ``days`` days, today included, and save them; returns the saved day files
    (``store.Saved``, whose ``left`` holds the days another scan saved meanwhile with other bounds).

    With ``memory`` (``transcripts.Memory``) a session whose files are unchanged since the last
    completed scan is not opened, and what this scan took becomes the memory once its days are saved.
    With ``stop`` set the scan raises ``Stopped`` within ``STOP_EVERY`` lines and saves nothing, also
    when it is set while the save waits for the lock. ``settings`` is the snapshot the caller planned
    the days with, read again otherwise; ``earliest`` is the oldest day the caller may write, so the
    unfinished earlier day is read again only when it is not before it; a caller that gives it (the
    service's scan) is also bound by ``enabled_on`` as the save reads it under its lock, so a day map
    enabled again meanwhile on a later day saves nothing (``store.save``'s ``enabled_only``)."""
    now = now or datetime.now(timezone.utc)
    current = settings if settings is not None else settings_module.load(state)
    if not current.enabled:
        raise SettingsError("the day map is disabled; run enable first")
    wanted = _days(current, now, days)
    previous = store.newest_before(state, wanted[0])
    start = current.bounds(wanted[0])[0]
    if (previous is not None
            and (store.moment(previous["scanned"]) < store.bounds(previous)[1] or previous["unreadable"])
            and store.bounds(previous)[1] >= start - timedelta(days=store.CARRY_DAYS)
            and (earliest is None or date.fromisoformat(previous["day"]) >= earliest)):
        # Its last scan ended before the day did, or could not read a file of it, and it can still
        # feed the carry: read it again first, so its records and the status carried from it include
        # the rest of that day. An older day is never rewritten, since its transcripts may already be gone.
        wanted.insert(0, date.fromisoformat(previous["day"]))
    spans = _spans(state, current, wanted)
    key = settings_module.digest_key(state)
    results = Reader(current, _config_dirs(state, config_dirs), key, git=git, link_check=link_check,
                     memory=memory, stop=stop).read_days(spans)
    saved = store.save(state, results, spans, now, key, stop=stop, enabled_only=earliest is not None)
    if memory is not None:
        memory.commit()
    return saved


def _human(row) -> bool:
    """The second method's prompt: a human ``turnOrigin``, or a human ``queued_command``."""
    if row.get("turnOrigin") == "human":
        return True
    attachment = row.get("attachment")
    if row.get("type") != "attachment" or not isinstance(attachment, dict):
        return False
    origin = attachment.get("origin")
    return attachment.get("type") == "queued_command" and isinstance(origin, dict) and origin.get("kind") == "human"


def _listing(folder: Path, link_check) -> list:
    """A directory's entries, or none when it is a link or cannot be listed."""
    if link_check(folder):
        return []
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def _transcripts(config_dirs, since: float, link_check):
    """``(thread, path, mtime)`` of every main transcript modified since ``since``; links are not followed."""
    for config in config_dirs:
        projects = Path(config) / "projects"
        for project in _listing(projects, link_check):
            if link_check(project) or not project.is_dir():
                continue
            for path in _listing(project, link_check):
                thread = records.thread_id(path.stem) if path.suffix == ".jsonl" else None
                if thread is None or link_check(path):
                    continue
                try:
                    modified = os.lstat(path).st_mtime
                except OSError:
                    continue
                if modified >= since:
                    yield thread, path, modified


def coverage(state: Path, days: int = 1, now: datetime | None = None, *, config_dirs=None,
             link_check=is_link) -> dict:
    """Per day the prompted threads by the second method against the stored ones, and the waiting threads.

    A thread ends waiting when its latest ``custom-title`` row, by time across all its transcripts as
    the reader orders them, carries ``needs_user`` or ``review``; the threads with a transcript
    modified within the newest saved day's carry window are compared, by thread, with the records of
    that day that show the same."""
    from src.memory.native import Refused
    now = now or datetime.now(timezone.utc)
    current = settings_module.load(state)
    spans = _spans(state, current, _days(current, now, days))
    saved = store.load_days(state, [day for day, _, _ in spans])
    newest = store.newest(state)
    since = min(start for _, start, _ in spans)
    waiting_since = store.bounds(newest)[0] - timedelta(days=store.CARRY_DAYS) if newest else since
    prompted = {day: set() for day, _, _ in spans}
    titles, newest_change, unreadable = {}, {}, 0  # thread -> (order, status); thread -> newest mtime
    for thread, path, modified in _transcripts(_config_dirs(state, config_dirs), min(since, waiting_since).timestamp(),
                                     link_check):
        session_id = path.stem
        newest_change[thread] = max(newest_change.get(thread, modified), modified)
        try:
            for row, moment in _rows(path, link_check):
                if row.get("sessionId") != session_id:
                    continue
                if row.get("type") == "custom-title" and isinstance(row.get("customTitle"), str):
                    order = moment or EARLIEST
                    if thread not in titles or order >= titles[thread][0]:
                        titles[thread] = (order, managed_status(row["customTitle"]))
                at = parse_time(row.get("timestamp"))
                if at is None or not _human(row):
                    continue
                for day, start, end in spans:
                    if start <= at < end:
                        prompted[day].add(thread)
        except (OSError, Refused):
            unreadable += 1
    waiting = {thread for thread, (_, status) in titles.items()
               if status in store.WAITING and newest_change[thread] >= waiting_since.timestamp()}
    days_out = []
    for day, _, _ in spans:
        # A carried record (first null) shows no activity in the day, so it does not count as stored.
        stored = {r["thread"] for r in saved[day]["records"] if r["first"] is not None} if day in saved else set()
        days_out.append({"day": day.isoformat(), "saved": day in saved, "prompted": len(prompted[day]),
                         "stored": len(prompted[day] & stored), "missing": sorted(prompted[day] - stored)})
    shown = {r["thread"] for r in newest["records"] if r["status"] in store.WAITING} if newest else set()
    return {"days": days_out, "unreadable": unreadable,
            "waiting": {"newest_day": newest["day"] if newest else None, "transcripts": len(waiting),
                        "stored": len(shown), "missing": sorted(waiting - shown), "extra": sorted(shown - waiting)}}

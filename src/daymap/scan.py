"""Scan the transcripts into saved days, and check the store against a second count (#916).

``scan`` reads every transcript modified since the start of its first day once, sorts the rows into
the days up to today and merges each day into its file (``store.save``). ``coverage`` counts the
prompted threads of each day by a second, simpler method and compares them with the store.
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


def _spans(current, days, saved: dict) -> list:
    """``(day, start, end)`` per day: a day that has a file in ``saved`` (``store.load_days``) keeps the
    bounds stored in it."""
    return [(day, *(store.bounds(saved[day]) if day in saved else current.bounds(day))) for day in days]


def _filled(current, skipped, saved: dict, low: datetime, high: datetime) -> list:
    """``(day, start, end)`` of the skipped days a scan fills in, oldest first.

    ``low`` is the end stored in the earlier day's file and ``high`` the start of the scan's first day,
    the one stored in its file when it has one. The days take the settings' bounds held between the
    two, the first one starting at ``low`` and the last one ending at ``high``, so after a change of the
    start hour or the time zone a filled day neither overlaps a saved one beside it nor leaves time
    between them in no day; a day with no time left between the two is not filled in. A day another
    scan saved meanwhile keeps the bounds stored in its file and holds the days on each side of it the
    same way: the one before ends where it starts and the one after starts where it ends, both edges
    held between the two as well, so no filled day reaches before ``low`` or past ``high`` even when
    that scan's start hour and time zone put the day more than 24 hours from where these settings do."""
    filled, missing = [], []
    for day in [*skipped, None]:
        if day is not None and day not in saved:
            missing.append(day)
            continue
        top = high if day is None else min(max(store.bounds(saved[day])[0], low), high)
        edges = [low, *(min(max(current.bounds(d)[1], low), top) for d in missing[:-1]), top]
        filled += [(d, start, end) for d, start, end in zip(missing, edges, edges[1:]) if start < end]
        if day is not None:
            filled.append((day, *store.bounds(saved[day])))
            low, missing = max(low, min(store.bounds(saved[day])[1], high)), []
    return filled


def scan(state: Path, days: int = 1, now: datetime | None = None, *, config_dirs=None, git=None,
         link_check=is_link) -> list:
    """Scan the last ``days`` days, today included, and save them, with the days between them and the
    newest earlier saved day that no scan saved while that day can feed the carry; returns the saved
    day files (``store.Saved``, whose ``left`` holds the days another scan saved meanwhile with other
    bounds, ``beside`` the days from one after those on when they were not saved for that reason, ``refused`` the days whose file would have been too large to read back, and ``blocked``
    the days between whose name holds an entry that is not a regular file, which kept this scan from
    filling in any of them)."""
    now = now or datetime.now(timezone.utc)
    current = settings_module.load(state)
    if not current.enabled:
        raise SettingsError("the day map is disabled; run enable first")
    wanted = _days(current, now, days)
    # One read of the days decides the window below and gives their spans: the first day's file, when
    # it has one, keeps the start its span uses, whatever the settings give that day now.
    spans = _spans(current, wanted, store.load_days(state, wanted))
    previous = store.newest_before(state, wanted[0])
    blocked = []
    if previous is not None and store.bounds(previous)[1] >= spans[0][1] - timedelta(days=store.CARRY_DAYS):
        # It can still feed the carry. Save the days after it that no scan saved, so each day carries
        # from the day before it and a title set on a skipped day reaches the carry; and when its last
        # scan ended before the day did, or could not read a file of it, read it again first, so its
        # records and the status carried from it include the rest of that day. An older day is never
        # rewritten or filled in, since its transcripts may already be gone.
        earlier = date.fromisoformat(previous["day"])
        skipped = [earlier + timedelta(days=offset) for offset in range(1, (wanted[0] - earlier).days)]
        again = store.moment(previous["scanned"]) < store.bounds(previous)[1] or previous["unreadable"]
        # The skipped days are read before the transcripts too, as each day a scan saves. While one's
        # name holds an entry that is not a regular file, which no scan can save, this scan fills in
        # none of them, as scans did before the days were filled in: it still reads the earlier day
        # again when due, the days it was asked for carry from that day, and ``blocked`` names the
        # entry's day.
        added, blocked = store.load_skipped(state, skipped)
        filled = [] if blocked else _filled(current, skipped, added, store.bounds(previous)[1], spans[0][1])
        spans = ([(earlier, *store.bounds(previous))] if again else []) + filled + spans
    key = settings_module.digest_key(state)
    results = Reader(current, _config_dirs(state, config_dirs), key, git=git,
                     link_check=link_check).read_days(spans)
    saved = store.save(state, results, spans, now, key)
    return store.Saved(saved, saved.left, blocked, saved.refused, saved.beside)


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
    """``(thread, path, mtime, config dir)`` of every main transcript modified since ``since``; links are not followed."""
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
                    yield thread, path, modified, Path(config)


def coverage(state: Path, days: int = 1, now: datetime | None = None, *, config_dirs=None,
             link_check=is_link) -> dict:
    """Per day the prompted threads by the second method against the stored ones, and the waiting threads.

    A thread ends waiting when its latest ``custom-title`` row, by time across all its transcripts as
    the reader orders them, carries ``needs_user`` or ``review``; the threads with a transcript
    modified within the newest saved day's carry window are compared, by thread, with the records of
    that day that show the same. Each day's bounds and records come from one read of the saved days,
    so a day another scan saves meanwhile with other bounds counts as not saved until the next run."""
    from src.memory.native import Refused
    now = now or datetime.now(timezone.utc)
    current = settings_module.load(state)
    wanted = _days(current, now, days)
    saved = store.load_days(state, wanted)
    spans = _spans(current, wanted, saved)
    newest = store.newest(state)
    since = min(start for _, start, _ in spans)
    waiting_since = store.bounds(newest)[0] - timedelta(days=store.CARRY_DAYS) if newest else since
    prompted = {day: set() for day, _, _ in spans}
    titles, newest_change, unreadable = {}, {}, 0  # thread -> (order, status); thread -> newest mtime
    for thread, path, modified, config in _transcripts(_config_dirs(state, config_dirs),
                                                       min(since, waiting_since).timestamp(), link_check):
        session_id = path.stem
        newest_change[thread] = max(newest_change.get(thread, modified), modified)
        try:
            for row, moment in _rows(path, config, link_check):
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

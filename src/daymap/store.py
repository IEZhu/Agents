"""Saved days of the day map (#916): one closed-form file per day under ``<state dir>/daymap/days/``.

A day file holds the schema version, the day's UTC bounds, the time of the last scan, the day's
records, the ``scheduled`` and ``headless`` counts and ``unreadable``, a count of files a scan could
not read. ``validate_day`` refuses any other key or value, and every record passes
``records.validate`` before a file is written. Files are written only with ``private_dir`` and
``atomic_private`` (``src/daemon/state.py``) under the day map's ``file_lock`` and read only through
``open_regular``; a linked directory or file is refused.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

from src.environments import is_link

from . import records
from .settings import SettingsError, _locked, _load_unlocked, _reading, _refuse_link, directory

SCHEMA = 1
DAYS = "days"
RETENTION_DAYS = 400
CARRY_DAYS = 7
MAX_DAY_BYTES = 16 << 20
DAY_NAME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.json")
#: A temporary file ``atomic_private`` leaves behind when a write is killed before its replace.
LEFTOVER = re.compile(r"\.[0-9]{4}-[0-9]{2}-[0-9]{2}\.json.+")
DAY_FIELDS = ("schema", "day", "start", "end", "scanned", "records", "scheduled", "headless", "unreadable")
BUCKETS = ("scheduled", "headless")
BUCKET_FIELDS = ("sessions", "out_tokens")
WAITING = ("needs_user", "review")


class InvalidDay(SettingsError):
    """A day file without the closed form; the message names the day or the field, never a value."""


def _counter(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_day(text) -> date | None:
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def moment(text: str) -> datetime:
    """The aware UTC time of a record or day-file time."""
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def validate_day(value) -> dict:
    """``value`` itself when it has exactly the closed form, else ``InvalidDay`` naming a field."""
    if not isinstance(value, dict) or set(value) != set(DAY_FIELDS):
        raise InvalidDay("a saved day has unknown or missing fields")
    if value["schema"] != SCHEMA or _parse_day(value["day"]) is None:
        raise InvalidDay("a saved day has an unknown schema or day")
    for name in ("start", "end", "scanned"):
        if not records.is_time(value[name]):
            raise InvalidDay(f"a saved day has an invalid {name}")
    if moment(value["start"]) >= moment(value["end"]):
        raise InvalidDay("a saved day has invalid bounds")
    for name in BUCKETS:
        bucket = value[name]
        if not isinstance(bucket, dict) or set(bucket) != set(BUCKET_FIELDS) or not all(
                _counter(bucket[key]) for key in BUCKET_FIELDS):
            raise InvalidDay(f"a saved day has an invalid {name}")
    if not _counter(value["unreadable"]) or not isinstance(value["records"], list):
        raise InvalidDay("a saved day has invalid records")
    threads = set()
    for record in value["records"]:
        records.validate(record)
        if record["thread"] in threads:
            raise InvalidDay("a saved day lists a thread twice")
        threads.add(record["thread"])
    return value


def _folder(state: Path) -> Path:
    return directory(state) / DAYS


def _read(path: Path) -> dict | None:
    """The validated day file, None when it does not exist."""
    from src.memory.native import Refused, open_regular
    _refuse_link(path.parent)
    try:
        with open_regular(path) as stream:
            data = stream.read(MAX_DAY_BYTES + 1)
    except FileNotFoundError:
        return None
    except Refused:
        raise SettingsError("a saved day is a link or not a regular file; it is not used") from None
    if len(data) > MAX_DAY_BYTES:
        raise InvalidDay(f"the saved day {path.stem} is too large")
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise InvalidDay(f"the saved day {path.stem} is not valid JSON") from None
    try:
        validated = validate_day(value)
    except records.InvalidRecord as error:
        raise InvalidDay(f"the saved day {path.stem} has an {error}") from None
    except InvalidDay as error:
        raise InvalidDay(f"the saved day {path.stem}: {error}") from None
    if validated["day"] != path.stem:
        raise InvalidDay(f"the saved day {path.stem} names another day")
    return validated


def _saved(folder: Path) -> list:
    """The dates of the saved day files, oldest first; a link or a directory is not a saved day."""
    if is_link(folder) or not folder.is_dir():
        return []
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            match = DAY_NAME.fullmatch(entry.name)
            day = _parse_day(match.group(1)) if match else None
            if day is not None and not is_link(Path(entry.path)) and entry.is_file(follow_symlinks=False):
                found.append(day)
    return sorted(found)


def load_days(state: Path, days) -> dict:
    """``{day: file}`` for each of ``days`` that has a saved file."""
    with _reading(state) as present:
        if not present:
            return {}
        folder = _folder(state)
        loaded = {day: _read(folder / f"{day.isoformat()}.json") for day in days}
    return {day: value for day, value in loaded.items() if value is not None}


def newest(state: Path) -> dict | None:
    """The newest saved day file, or None."""
    with _reading(state) as present:
        if not present:
            return None
        folder = _folder(state)
        saved = _saved(folder)
        return _read(folder / f"{saved[-1].isoformat()}.json") if saved else None


def _readable(path: Path) -> dict | None:
    """The saved day, or None when it cannot be read: an earlier day only feeds the carry."""
    try:
        return _read(path)
    except SettingsError:
        return None


def newest_before(state: Path, day: date) -> dict | None:
    """The newest saved day file of a day before ``day``, or None, also when that file cannot be read."""
    with _reading(state) as present:
        if not present:
            return None
        folder = _folder(state)
        earlier = [d for d in _saved(folder) if d < day]
        return _readable(folder / f"{earlier[-1].isoformat()}.json") if earlier else None


def bounds(saved: dict) -> tuple:
    """The UTC bounds stored with a saved day: a day that has a file keeps them."""
    return moment(saved["start"]), moment(saved["end"])


def _carried(record: dict) -> dict:
    return {**record, "first": None, "prompts": 0, "responses": 0, "out_tokens": 0, "models": [],
            "messages_from": {}}


def _private(place: dict | None, open_repositories, key: bytes) -> dict | None:
    """An open place whose repository is no longer on the open list, replaced by its digest."""
    if place is None or place["class"] != "open" or place["repo"] in open_repositories:
        return place
    extra = {"number": place["number"]} if "number" in place else {}
    return {**records.private_place(key, place["repo"]), **extra}


def _privatized(record: dict, open_repositories, key: bytes) -> dict:
    return {**record, "workspace": _private(record["workspace"], open_repositories, key),
            "prs": [_private(pr, open_repositories, key) for pr in record["prs"]]}


def merge(day: date, start: datetime, end: datetime, old: dict | None, previous: dict | None, result,
          scanned: datetime, open_repositories, key: bytes) -> dict:
    """The day file after a scan.

    ``old`` is the day's saved file, ``previous`` the newest saved file of an earlier day and
    ``result`` the reader's ``Result`` for the day. A thread the scan found replaces its record; one
    it did not find stays. Records of ``previous`` that are not ``closed`` and were last active at
    most ``CARRY_DAYS`` before the day are carried with their counters at zero, and take the status
    the transcript carries by the day's end. A record saved with an open repository keeps it while
    the repository is still open and the scan finds none, as when the folder can no longer be read.
    A scan that read the transcripts before the saved file's last scan (two scans that overlap) only
    adds the threads the file lacks, so it never replaces newer records, counts or ``scanned``."""
    stale = old is not None and moment(old["scanned"]) > scanned
    by_thread: dict = {}
    if previous is not None:
        horizon = start - timedelta(days=CARRY_DAYS)
        for record in previous["records"]:
            if record["status"] != "closed" and moment(record["last"]) >= horizon:
                by_thread[record["thread"]] = _carried(record)
    if old is not None:
        by_thread.update((record["thread"], record) for record in old["records"])
    for thread, (status, status_at) in ({} if stale else result.statuses).items():
        record = by_thread.get(thread)
        if record is not None and record["first"] is None:
            by_thread[thread] = {**record, "status": status, "status_at": status_at}
    for record in result.threads:
        prior = by_thread.get(record["thread"])
        if stale and prior is not None:
            continue
        if (prior is not None and prior["workspace"] is not None and prior["workspace"]["class"] == "open"
                and prior["workspace"]["repo"] in open_repositories
                and (record["workspace"] is None or record["workspace"]["class"] != "open")):
            record = {**record, "workspace": prior["workspace"]}
        by_thread[record["thread"]] = record
    saved = sorted((records.validate(_privatized(r, open_repositories, key)) for r in by_thread.values()),
                   key=lambda r: (r["first"] is not None, r["first"] or "", r["thread"]))
    if stale:
        return validate_day({**old, "records": saved})
    return validate_day({
        "schema": SCHEMA,
        "day": day.isoformat(),
        "start": records.time_text(start),
        "end": records.time_text(end),
        "scanned": records.time_text(scanned),
        "records": saved,
        "scheduled": {"sessions": result.counted["scheduled"]["threads"],
                      "out_tokens": result.counted["scheduled"]["out_tokens"]},
        "headless": {"sessions": result.counted["headless"]["threads"],
                     "out_tokens": result.counted["headless"]["out_tokens"]},
        "unreadable": result.skipped_files,
    })


def _days_folder(folder: Path) -> Path:
    from src.daemon.state import private_dir
    days = folder / DAYS
    _refuse_link(days)
    try:
        private_dir(days)
    except ValueError:
        raise SettingsError("the saved days directory is a link; it is not used") from None
    return days


def _write(days: Path, value: dict) -> None:
    from src.daemon.state import atomic_private
    path = days / f"{value['day']}.json"
    _refuse_link(path)
    # The bytes measured are the bytes written: as text, Windows would turn every newline into two.
    data = (json.dumps(validate_day(value), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(data) > MAX_DAY_BYTES:
        raise InvalidDay(f"the saved day {value['day']} would be too large to read back; it is not written")
    atomic_private(path, data)


def save(state: Path, results, spans, scanned: datetime, key: bytes) -> list:
    """Merge each day's ``Result`` into its file, oldest day first, under one lock; returns the files.

    The lock is held only here, never while transcripts are read. The open list is read again
    under the lock, so a repository removed meanwhile is saved only as a digest."""
    written = []
    with _locked(state) as folder:
        open_repositories = _load_unlocked(state).open_repositories
        days = _days_folder(folder)
        for result, (day, start, end) in zip(results, spans):
            old = _read(days / f"{day.isoformat()}.json")
            earlier = [d for d in _saved(days) if d < day]
            # An earlier file that cannot be read is left as it is and carries nothing, so it never
            # stops later days from being saved; the day's own file is still never overwritten.
            previous = _readable(days / f"{earlier[-1].isoformat()}.json") if earlier else None
            value = merge(day, start, end, old, previous, result, scanned, open_repositories, key)
            _write(days, value)
            written.append(value)
        if written:
            _prune(days, date.fromisoformat(written[-1]["day"]))
    return written


def _remove_leftovers(days: Path) -> None:
    """Delete temporary files a killed write left; under the lock no write is running."""
    with os.scandir(days) as entries:
        leftovers = [Path(e.path) for e in entries if LEFTOVER.fullmatch(e.name) and e.is_file(follow_symlinks=False)]
    for path in leftovers:
        if not is_link(path):
            path.unlink()


def _prune(days: Path, newest_day: date) -> None:
    """Delete saved days more than ``RETENTION_DAYS`` before ``newest_day``, and a killed write's
    temporary files; a link is never followed."""
    _remove_leftovers(days)
    for day in _saved(days):
        if day < newest_day - timedelta(days=RETENTION_DAYS):
            path = days / f"{day.isoformat()}.json"
            if not is_link(path):
                path.unlink()


def forget_repository(state: Path, key: bytes) -> tuple:
    """Replace every repository no longer on the open list by its digest in every saved day.

    Returns ``(rewritten, refused)``: the number of files rewritten, and the days whose file could not
    be read or written, which keep their content; every other file is rewritten all the same."""
    rewritten, refused = 0, []
    with _locked(state) as folder:
        open_repositories = _load_unlocked(state).open_repositories
        days = folder / DAYS
        _refuse_link(days)
        if days.is_dir():
            _remove_leftovers(days)
        for day in _saved(days):
            try:
                value = _read(days / f"{day.isoformat()}.json")
                changed = {**value, "records": [_privatized(r, open_repositories, key) for r in value["records"]]}
                if changed != value:
                    _write(days, changed)
                    rewritten += 1
            except (SettingsError, records.InvalidRecord, OSError):
                refused.append(day.isoformat())
    return rewritten, refused

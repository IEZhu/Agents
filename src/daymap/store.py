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
import stat

from src.environments import is_link

from . import records
from .settings import SettingsError, _locked, _load_unlocked, _reading, _refuse_link, directory

SCHEMA = 1
DAYS = "days"
RETENTION_DAYS = 400
CARRY_DAYS = 7
MAX_DAY_BYTES = 16 << 20
DAY_NAME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.json")
#: A temporary file ``atomic_private`` leaves behind when a write is killed before its replace: of a
#: saved day in the days directory, and of ``settings.json`` in the day-map directory above it.
LEFTOVER = re.compile(r"\.[0-9]{4}-[0-9]{2}-[0-9]{2}\.json.+")
SETTINGS_LEFTOVER = re.compile(r"\.settings\.json.+")
DAY_FIELDS = ("schema", "day", "start", "end", "scanned", "records", "scheduled", "headless", "unreadable")
BUCKETS = ("scheduled", "headless")
BUCKET_FIELDS = ("sessions", "out_tokens")
WAITING = ("needs_user", "review")


class InvalidDay(SettingsError):
    """A day file without the closed form; the message names the day or the field, never a value."""


class NotRegular(SettingsError):
    """A link, a directory or another entry that is not a regular file under a saved day's name; the
    message names the day."""

    def __init__(self, day: str):
        super().__init__(f"the saved day {day} is a link or not a regular file; it is not used")


class Unreadable(SettingsError):
    """A saved day's regular file that cannot be opened or read (another program holds it, for example);
    the message names the day and the kind of error, never the path the error's own message holds."""

    def __init__(self, day: str, error: OSError):
        super().__init__(f"the saved day {day} could not be opened or read ({type(error).__name__})")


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
    # ``type`` is exact: JSON ``true`` and ``1.0`` compare equal to 1 but are not the version.
    if type(value["schema"]) is not int or value["schema"] != SCHEMA or _parse_day(value["day"]) is None:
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


def _irregular(path: Path) -> bool:
    """Whether an entry that is not a regular file holds ``path``'s name; a link is examined, never followed."""
    try:
        return not stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _read(path: Path) -> dict | None:
    """The validated day file, None when it does not exist; ``NotRegular`` when a link, a directory or
    another entry that is not a regular file holds its name, and ``Unreadable`` when a regular file
    cannot be opened or read."""
    from src.memory.native import Refused, open_regular
    _refuse_link(path.parent)
    try:
        with open_regular(path) as stream:
            data = stream.read(MAX_DAY_BYTES + 1)
    except FileNotFoundError:
        return None
    except Refused:
        raise NotRegular(path.stem) from None
    except OSError as error:
        if _irregular(path):  # Windows cannot open a directory: the open fails before the check refuses it
            raise NotRegular(path.stem) from None
        raise Unreadable(path.stem, error) from None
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


def _same_entry(path: Path, other: Path) -> bool:
    """Whether ``path`` opens what ``other`` names, as a name that differs only in case does on a
    case-insensitive volume; a link is compared, never followed."""
    try:
        return os.path.samestat(os.lstat(path), os.lstat(other))
    except OSError:
        return False


def _named(folder: Path) -> list:
    """``(day, regular)`` for each entry named as a saved day, oldest first, ``regular`` false for a
    link, a directory or another non-regular entry; none in a linked or missing folder.

    An entry whose name differs from the day's own only in case (``2026-12-08.JSON``) counts when the
    day's own name opens it, as on a case-insensitive volume, so the listing agrees with the reads by
    that name; on a volume that tells the two apart nothing reads it, and it is not listed."""
    if is_link(folder) or not folder.is_dir():
        return []
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            match = DAY_NAME.fullmatch(entry.name.casefold())
            day = _parse_day(match.group(1)) if match else None
            if day is None or (entry.name != f"{day.isoformat()}.json"
                               and not _same_entry(folder / f"{day.isoformat()}.json", Path(entry.path))):
                continue
            found.append((day, not is_link(Path(entry.path)) and entry.is_file(follow_symlinks=False)))
    return sorted(found)


def _saved(folder: Path) -> list:
    """The dates of the saved day files, oldest first; a link or a directory is not a saved day."""
    return [day for day, regular in _named(folder) if regular]


def load_days(state: Path, days) -> dict:
    """``{day: file}`` for each of ``days`` that has a saved file."""
    with _reading(state) as present:
        if not present:
            return {}
        folder = _folder(state)
        loaded = {day: _read(folder / f"{day.isoformat()}.json") for day in days}
    return {day: value for day, value in loaded.items() if value is not None}


def load_skipped(state: Path, days) -> tuple:
    """``({day: file}, blocked)`` for the days a scan would fill in, read as ``load_days`` reads them,
    except that a day whose name holds a link, a directory or another entry that is not a regular
    file, which no scan can save, is listed in ``blocked`` instead of stopping the read."""
    loaded, blocked = {}, []
    with _reading(state) as present:
        if not present:
            return loaded, blocked
        folder = _folder(state)
        for day in days:
            try:
                value = _read(folder / f"{day.isoformat()}.json")
            except NotRegular:
                blocked.append(day)
                continue
            if value is not None:
                loaded[day] = value
    return loaded, blocked


def newest(state: Path) -> dict | None:
    """The newest saved day file, or None."""
    with _reading(state) as present:
        if not present:
            return None
        folder = _folder(state)
        saved = _saved(folder)
        return _read(folder / f"{saved[-1].isoformat()}.json") if saved else None


def _readable(path: Path) -> dict | None:
    """The saved day, or None when it cannot be read or opened: an earlier day only feeds the carry."""
    try:
        return _read(path)
    except (SettingsError, OSError):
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


def _with_later_status(record: dict, status: str | None, status_at: str | None, start: datetime) -> dict:
    """``record``, which shows activity of the day that begins at ``start``, with the status of another
    reading when that status was set in the day and after the record's own.

    A status carried from an earlier day was set before the day, so it never takes the place of one
    read with the day's activity. Neither does a status without a time, which cannot be told from it."""
    if status_at is None or moment(status_at) < start:
        return record
    if record["status_at"] is not None and moment(record["status_at"]) >= moment(status_at):
        return record
    return {**record, "status": status, "status_at": status_at}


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
    adds the threads the file lacks or holds only as carried (``first`` null), so it never replaces
    newer records of the day's activity, counts or ``scanned``; such a thread takes the scan's record
    also where the file carries it or it is now carried from ``previous``. Of two readings of one
    thread, one with its activity and one with only a title from another file, the activity is kept
    with the status set later in the day, whichever of the two saves first. The file keeps whole
    seconds, so a scan that started in the same second as its last one counts as older: which of the
    two read later cannot be told, and the next scan replaces both."""
    stale = old is not None and moment(old["scanned"]) >= scanned.replace(microsecond=0)
    held = {record["thread"] for record in old["records"] if record["first"] is not None} if stale else set()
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
        if record is None:
            continue
        by_thread[thread] = ({**record, "status": status, "status_at": status_at} if record["first"] is None
                             else _with_later_status(record, status, status_at, start))
    for record in result.threads:
        prior = by_thread.get(record["thread"])
        if record["thread"] in held:  # the file's record of the day's activity is newer; a carry is not
            continue
        if stale and prior is not None:  # but the carry can hold a status set after this scan read the thread
            record = _with_later_status(record, prior["status"], prior["status_at"], start)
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


class TooLarge(InvalidDay):
    """A day whose file would be too large to read back, now or once ``forget_repository`` replaced its
    open repositories by their digests; it is not written. The message names the day."""


def _spare(value: dict) -> int:
    """The bytes ``forget_repository`` could add to the day's file by replacing each open repository it
    names by its digest: a name shorter than the digest's place grows its place, a longer one does not.

    Both forms of a place have the same number of keys at the same depth (``class`` with ``repo`` or
    with ``digest``, and ``number`` in a pull request's place), so separators and indentation match and
    only the lengths of keys and values differ, in the file as in a compact dump. The digest is 16
    characters whatever the installation's key, so the stand-in key measures it."""
    grown = 0
    for record in value["records"]:
        for place in (record["workspace"], *record["prs"]):
            if place is not None and place["class"] == "open":
                grown += max(0, len(json.dumps(_private(place, (), b"\0"))) - len(json.dumps(place)))
    return grown


def _write(days: Path, value: dict, spare: int = 0) -> None:
    """Write the day's file, or refuse it (``TooLarge``) when it and ``spare`` more bytes would not read back."""
    from src.daemon.state import atomic_private
    path = days / f"{value['day']}.json"
    _refuse_link(path)
    # The bytes measured are the bytes written: as text, Windows would turn every newline into two.
    data = (json.dumps(validate_day(value), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(data) + spare > MAX_DAY_BYTES:
        once = "" if len(data) > MAX_DAY_BYTES else " once its open repositories are replaced by their digests"
        raise TooLarge(f"the saved day {value['day']} would be too large to read back{once}; it is not written")
    atomic_private(path, data)


class Saved(list):
    """The day files a save wrote, oldest first; ``left`` holds the days it left as they were, ``beside``
    the days it did not save because another scan gave the day before the first of them other bounds, ``refused``
    the days whose file would have been too large to read back, now or once ``forget_repository``
    replaced its open repositories by their digests, which it left as they were too, and ``blocked``
    the days a scan would have filled in whose name holds an entry that is not a regular file, which
    kept it from filling in any (``scan``)."""

    def __init__(self, written=(), left=(), blocked=(), refused=(), beside=()):
        super().__init__(written)
        self.left = list(left)
        self.blocked = list(blocked)
        self.refused = list(refused)
        self.beside = list(beside)


def save(state: Path, results, spans, scanned: datetime, key: bytes) -> Saved:
    """Merge each day's ``Result`` into its file, oldest day first, under one lock; returns the files.

    The lock is held only here, never while transcripts are read. The settings are read again under
    the lock: a day map that is disabled then saves nothing (``SettingsError``), so no save writes a
    file from the moment ``disable`` returns until ``enable`` runs, while one enabled again by then
    saves what the scan read; a repository removed from the open list meanwhile is saved only as a
    digest.
    A day whose file
    another scan saved meanwhile with other bounds (the time zone changed between the two) is left
    as it is and listed in ``left`` instead: its result was read for another window, and the next
    scan reads the day with the bounds stored in its file. When the day after it has no file yet and
    does not start where the stored day ends, the two would overlap or leave time between them in no
    day: that day is not saved and is listed in ``beside``, and the next scan fills it in from the
    stored end. The days after it wait with it, with a file or without one: each carries from the day
    before it, and a record carried past the day that waits would stay when that day, saved later,
    closes the thread. A day whose merged file would be too
    large to read back, now or once ``forget_repository`` replaced its open repositories by their
    digests, is not written and is listed in ``refused``, so every saved day can lose those names;
    its file stays as it was, and the later days are still saved, each carrying from the file it
    finds before it."""
    written = Saved()
    with _locked(state) as folder:
        current = _load_unlocked(state)
        if not current.enabled:
            raise SettingsError("the day map was disabled while the transcripts were read; nothing was saved")
        open_repositories = current.open_repositories
        days = _days_folder(folder)
        ends = {}  # the stored end of each day left as it was
        for result, (day, start, end) in zip(results, spans):
            old = _read(days / f"{day.isoformat()}.json")
            if old is not None and (old["start"], old["end"]) != (records.time_text(start), records.time_text(end)):
                written.left.append(day)
                ends[day] = moment(old["end"])
                continue
            if written.beside or (old is None and ends.get(day - timedelta(days=1), start) != start):
                written.beside.append(day)
                continue
            earlier = [d for d in _saved(days) if d < day]
            # An earlier file that cannot be read is left as it is and carries nothing, so it never
            # stops later days from being saved; the day's own file is still never overwritten.
            previous = _readable(days / f"{earlier[-1].isoformat()}.json") if earlier else None
            value = merge(day, start, end, old, previous, result, scanned, open_repositories, key)
            try:
                _write(days, value, _spare(value))
            except TooLarge:
                # The same result would be refused again, so it must not stop the days after it.
                written.refused.append(day)
                continue
            written.append(value)
        if written:
            _prune(days, date.fromisoformat(written[-1]["day"]))
        _remove_leftovers(folder)
    return written


def _leftover_name(path: Path) -> str:
    """What a temporary file was a copy of, never its path: ``settings.json`` or the saved day."""
    return "settings.json" if SETTINGS_LEFTOVER.fullmatch(path.name) else path.name[1:11]


def _remove_leftovers(folder: Path) -> list:
    """Delete the temporary files killed writes left in the day-map directory and its days directory.

    Under the lock no write is running. A file that cannot be listed or deleted (another program
    holds it open on Windows) stays for the next sweep and never stops the caller; its copy is
    returned (``_leftover_name``), and an unlistable directory as ``settings.json`` or ``days``. A
    link is never followed."""
    kept = []
    days = folder / DAYS
    for place, pattern, label in ((folder, SETTINGS_LEFTOVER, "settings.json"), (days, LEFTOVER, DAYS)):
        if is_link(place) or not place.is_dir():
            continue
        try:
            with os.scandir(place) as entries:
                leftovers = [Path(e.path) for e in entries
                             if pattern.fullmatch(e.name) and e.is_file(follow_symlinks=False)]
        except OSError:
            kept.append(label)
            continue
        for path in leftovers:
            if is_link(path):
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                kept.append(_leftover_name(path))
    return sorted(set(kept))


def _prune(days: Path, newest_day: date) -> None:
    """Delete saved days more than ``RETENTION_DAYS`` before ``newest_day``; a link is never followed.

    A file that cannot be deleted (another program holds it open on Windows) stays for the next
    scan and never stops this one, whose days are already written."""
    for day in _saved(days):
        if day < newest_day - timedelta(days=RETENTION_DAYS):
            path = days / f"{day.isoformat()}.json"
            if not is_link(path):
                try:
                    path.unlink()
                except OSError:
                    pass


def forget_repository(state: Path, key: bytes, repo: str) -> tuple:
    """Replace every repository no longer on the open list by its digest in every saved day.

    Returns ``(rewritten, refused, superseded)``: the number of files rewritten; the days whose file
    could not be read or written, which keep their content (every other file is rewritten all the
    same), the days whose name a link, a directory or another non-regular entry holds, which are
    never opened or followed, together with the copies whose temporary file of a killed write could
    not be deleted (``_remove_leftovers``), since any of them may still name the repository; and
    whether ``repo``, the repository removed, is on the open list again, added back since its
    removal, so the saved days still name it. A day whose file was deleted after the listing names
    nothing any more and is passed over."""
    rewritten, refused = 0, []
    with _locked(state) as folder:
        open_repositories = _load_unlocked(state).open_repositories
        days = folder / DAYS
        _refuse_link(days)
        for day, regular in _named(days):
            if not regular:
                refused.append(day.isoformat())
                continue
            try:
                value = _read(days / f"{day.isoformat()}.json")
                if value is None:
                    continue
                changed = {**value, "records": [_privatized(r, open_repositories, key) for r in value["records"]]}
                if changed != value:
                    # Only the reader's limit: a save left room to replace every open name
                    # (``_spare``), so this rewrite fits, and so does a later one of the names it keeps.
                    _write(days, changed)
                    rewritten += 1
            except (SettingsError, records.InvalidRecord, OSError):
                refused.append(day.isoformat())
        refused += [name for name in _remove_leftovers(folder) if name not in refused]
    return rewritten, refused, repo in open_repositories

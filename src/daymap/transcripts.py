"""Read the day's Claude Code threads from local transcripts into closed records (#915).

Input: ``<config dir>/projects/<project>/<session id>.jsonl`` of every Claude Code configuration
directory, and ``<project>/<session id>/**/*.jsonl`` (subagents) for output tokens only. Files are
opened with ``open_regular``; no linked directory is listed and nothing else in a configuration
directory is opened. The transcript format is internal to Claude Code: a row that is missing,
changed or odd leaves a field empty and never drops the thread or aborts the read.

Only identifiers, counters, times, model ids, open repositories and keyed digests leave this
module. Titles, prompts, answers, folders, branches, file and project names, pull request URLs,
unlisted repositories and peer messages are never kept, returned, raised or logged.

The service's loop (#917) passes a ``Memory``, which lets a session whose files are unchanged since
the last completed scan be taken from that scan instead of being opened, and a stop event, which a
read checks at least every ``STOP_EVERY`` lines.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import functools
import itertools
import json
import os
from pathlib import Path
import stat
import subprocess
from urllib.parse import urlsplit

from src.environments import is_link
from src.thread_status import managed_status

from . import records
from .settings import Settings

GET_SESSION_SUFFIX = "ccd_session_mgmt__get_session"
STARTED_VIA = ("launch", "fork", "subprocess")
ENTRYPOINTS = {"claude-desktop": "desktop", "cli": "cli"}
MAX_LINE_BYTES = 8 << 20
#: A read asked to stop ends before it reads this many more lines of a transcript.
STOP_EVERY = 1000
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
ODD = (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, OverflowError,
       UnicodeError)


@dataclass
class _Session:
    """What one session's own rows say, split into the day and everything up to the day's end."""

    uuids: set = field(default_factory=set)
    day_times: list = field(default_factory=list)
    day_activity: bool = False
    prompts: int = 0
    prompted: bool = False
    responses: dict = field(default_factory=dict)  # message.id -> largest output_tokens in the day
    models: set = field(default_factory=set)
    messages_from: dict = field(default_factory=dict)
    entrypoints: list = field(default_factory=list)
    first_entry: tuple | None = None  # (time, entrypoint) of the earliest own row that has one
    first_cwd: tuple | None = None  # (time, folder) of the earliest own row that has one
    status: str | None = None
    status_at: datetime | None = None
    title_key: datetime | None = None
    prs: dict = field(default_factory=dict)
    started_by: str | None = None
    continues: str | None = None
    app_results: dict = field(default_factory=dict)  # tool_use_id -> app id its result named, in reading order
    get_session_calls: set = field(default_factory=set)
    subagent_tokens: dict = field(default_factory=dict)


#: What ``_git_origin`` answers when git did not answer within its limit. The folder is saved as a
#: private digest for now, and the service's memory keeps no session that needed the lookup (#917), so
#: the next scan asks again instead of reusing an answer that never came.
TIMED_OUT = object()


class Stopped(Exception):
    """A scan was asked to stop (the service drains or shuts down); it saves nothing."""


@dataclass(frozen=True)
class _Share:
    """What one session adds to one day's ``Result``: a record, or a count, and its title's status."""

    record: dict | None = None
    bucket: str | None = None  # "headless" or "scheduled" for a session counted without a record
    tokens: int = 0
    title: tuple | None = None  # (status, status_at) once a title was seen by the day's end


@dataclass
class _Entry:
    fingerprint: tuple
    shares: dict  # (day, start, end) -> _Share


class Memory:
    """What the last completed scan took from each session, kept in memory only (#917).

    A session is taken from here only when every file listed for it has the size and modification
    time it had then (``fingerprint``) and each day of the scan is either one that scan read with the
    same bounds or one that starts after the session's newest file, which a read of that day alone
    would not list. Anything else, and every session after the open repositories or the digest key
    changed, is read again. A scan stages what it took, and ``commit`` makes that the memory only
    once the scan saved its days; a session whose file could not be opened is never kept, so it is
    read, and counted as unreadable, every time, and neither is one whose folder git did not answer
    for in time (``TIMED_OUT``), so its workspace is looked up again.

    A session that is read again still takes each unchanged subagent file from here: such a file
    adds only the largest output count per ``message.id`` in each day, merged by maximum, so its map
    for a day it was listed for is all a read of it would give (``subagent``)."""

    def __init__(self):
        self._context = None
        self._entries: dict = {}
        self._staged: dict = {}
        self._subagents: dict = {}  # (path, size, mtime_ns) -> {span: {message.id: tokens}}
        self._staged_subagents: dict = {}

    def begin(self, context) -> None:
        if context != self._context:
            self._context, self._entries, self._subagents = context, {}, {}
        self._staged, self._staged_subagents = {}, {}

    def reuse(self, session_id: str, fingerprint: tuple, spans, newest: float) -> list | None:
        entry = self._entries.get(session_id)
        if entry is None or entry.fingerprint != fingerprint:
            return None
        shares = []
        for span in spans:
            if span in entry.shares:
                shares.append(copy.deepcopy(entry.shares[span]))
            elif newest < span[1].timestamp():
                shares.append(_Share())
            else:
                return None
        return shares

    def stage(self, session_id: str, fingerprint: tuple, spans, shares) -> None:
        self._staged[session_id] = _Entry(fingerprint, dict(zip(spans, shares)))

    def subagent(self, key: tuple, spans) -> list | None:
        """The token maps of an unchanged subagent file for the days it is listed for, or None."""
        maps = self._subagents.get(key, {})
        return [dict(maps[span]) for span in spans] if all(span in maps for span in spans) else None

    def stage_subagent(self, key: tuple, spans, maps) -> None:
        self._staged_subagents[key] = {**self._staged_subagents.get(key, {}), **dict(zip(spans, maps))}

    def keep_subagent(self, key: tuple) -> None:
        """Carry an unchanged subagent file of a session taken from memory into the next memory."""
        if key in self._subagents:
            self._staged_subagents[key] = self._subagents[key]

    def commit(self) -> None:
        self._entries, self._staged = self._staged, {}
        self._subagents, self._staged_subagents = self._staged_subagents, {}


@dataclass
class Result:
    day: date
    threads: list
    counted: dict
    skipped_files: int = 0
    #: ``thread -> (status, status_at)`` of every session read that has a title by the day's end, with or
    #: without activity in the day (status None when the title has no managed prefix); a saved day
    #: updates its carried records from it (#916).
    statuses: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {"day": self.day.isoformat(), "threads": self.threads, "counted": self.counted,
                "skipped_files": self.skipped_files}


def parse_time(value) -> datetime | None:
    """An aware UTC time from an ISO 8601 string, or None for anything else."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            return None
        moment = moment.astimezone(timezone.utc)
    except ODD:
        return None
    return moment if 1000 <= moment.year <= 9999 else None


def _rows(path: Path, link_check=is_link, stop=None):
    """Each JSON object row of a transcript with its time, or the nearest earlier row's time.

    Lines that do not parse (a torn last line, a line nested deeper than the parser allows, bytes
    that are not UTF-8) are skipped. ``OSError`` and ``Refused`` from opening reach the caller, and
    ``Stopped`` once ``stop`` is set, checked before the first line and every ``STOP_EVERY`` lines,
    each part of an over-long line counted as one."""
    from src.memory.native import open_regular
    last_time = None
    skipping = False  # inside a line longer than MAX_LINE_BYTES, read in parts until its end
    with open_regular(path, link_check) as stream:
        for count in itertools.count():
            if stop is not None and count % STOP_EVERY == 0 and stop.is_set():
                raise Stopped()
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                return
            if skipping or len(line) > MAX_LINE_BYTES:
                skipping = not line.endswith(b"\n")
                continue
            try:
                row = json.loads(line.decode("utf-8"))
            except ODD:
                continue
            if not isinstance(row, dict):
                continue
            moment = parse_time(row.get("timestamp"))
            if moment is not None:
                last_time = moment
            yield row, last_time


def _kind(row) -> str | None:
    value = row.get("type")
    return value if isinstance(value, str) else None


def _origin(row) -> dict:
    origin = row.get("origin")
    return origin if isinstance(origin, dict) else {}


def _human_user(row) -> bool:
    """A prompt the user typed: ``turnOrigin`` human, or none and ``origin.kind`` human; never meta or a tool result."""
    if row.get("isMeta") is True:
        return False
    content = (row.get("message") or {}).get("content") if isinstance(row.get("message"), dict) else None
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return False
    if "turnOrigin" in row:
        return row["turnOrigin"] == "human"
    return _origin(row).get("kind") == "human"


def _peer(origin: dict) -> str | None:
    """The sending thread's app id for a message from another thread, never a hand-back."""
    if origin.get("kind") != "peer" or "handback" in origin:
        return None
    return records.app_id(origin.get("from"))


class Reader:
    """Reads one day for the given configuration directories and settings."""

    def __init__(self, settings: Settings, config_dirs, key: bytes, *, git=None, link_check=is_link,
                 memory: Memory | None = None, stop=None):
        self.settings = settings
        self.config_dirs = [Path(d) for d in config_dirs]
        self.key = key
        self.git = git or _git_origin
        self.link_check = link_check
        self.memory = memory
        self.stop = stop
        self._skipped_at: list = []  # per skipped path its modification time, None when it is not known
        #: Per listed file the latest moment a daily read would still list it from: a main file's
        #: modification time, and a subagent file's capped at its session's newest main file (#950).
        self._mtimes: dict = {}
        self._stats: dict = {}  # per listed file (size, modification time in ns), for ``Memory``
        self._timed_out = 0  # folder lookups git did not answer in time, for ``Memory``

    @property
    def skipped(self) -> int:
        return len(self._skipped_at)

    def _skip(self, path: Path | None = None, at: float | None = None) -> None:
        self._skipped_at.append(self._mtimes.get(path) if path is not None else at)

    def _skipped_since(self, start: float) -> int:
        """Skips a read of the day alone would have made: a file modified before the day is not listed then."""
        return sum(1 for moment in self._skipped_at if moment is None or moment >= start)

    # -- listing --------------------------------------------------------------------------------

    def _directory(self, path: Path) -> bool:
        """A real directory, not a link; a path that cannot be examined counts as skipped, never raises."""
        if self.link_check(path):
            return False
        try:
            return stat.S_ISDIR(os.lstat(path).st_mode)
        except FileNotFoundError:
            return False
        except OSError:
            self._skip()
            return False

    def _children(self, folder: Path):
        """Entries of a directory that is not a link, without following links; an unreadable one counts as skipped."""
        if self.link_check(folder):
            return []
        try:
            with os.scandir(folder) as entries:
                return sorted((Path(entry.path) for entry in entries), key=lambda p: p.name)
        except FileNotFoundError:
            return []
        except OSError:
            self._skip()
            return []

    def _transcripts(self, since: float):
        """``(session id, main files, subagent files)`` for every session id, merged across directories.

        A session with a main file modified in the day gets the subagent files of every project
        directory that holds its main file, a main file too old to open included: a subagent can
        write in the day under a directory whose main file did not."""
        places: dict[str, list[tuple[Path, Path, bool]]] = {}
        for config in self.config_dirs:
            for project in self._children(config / "projects"):
                if not self._directory(project):
                    continue
                for item in self._children(project):
                    if item.suffix != ".jsonl" or records.thread_id(item.stem) is None:
                        continue
                    if self.link_check(item):
                        continue
                    try:
                        info = os.lstat(item)
                    except OSError:
                        self._skip()
                        continue
                    modified = info.st_mtime
                    fresh = modified >= since
                    if fresh:
                        self._mtimes[item] = modified
                        self._stats[item] = (info.st_size, info.st_mtime_ns)
                    places.setdefault(item.stem, []).append((project, item, fresh))
        sessions: dict[str, tuple[list, list]] = {}
        for session_id, found in places.items():
            main = [item for _, item, fresh in found if fresh]
            if main:
                # A daily read lists a subagent file only for a day its session has a main file from.
                newest = max(self._mtimes[item] for item in main)
                sessions[session_id] = (main, [path for project, _, _ in found
                                               for path in self._subagent_files(project / session_id, since, newest)])
        return sessions

    def _subagent_files(self, folder: Path, since: float, newest: float):
        """The subagent files modified since ``since``, each listed until ``newest`` at the latest.

        A directory or file that cannot be examined counts as skipped for the days up to ``newest``,
        the days a daily read would have walked it; a vanished one does not count."""
        def walk_error(error: OSError) -> None:
            if not isinstance(error, FileNotFoundError):
                self._skip(at=newest)

        if self.link_check(folder):
            return []
        try:
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                return []
        except FileNotFoundError:
            return []
        except OSError:
            self._skip(at=newest)
            return []
        found = []
        for root, dirs, files in os.walk(folder, onerror=walk_error, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not self.link_check(Path(root) / d))
            for name in sorted(files):
                path = Path(root) / name
                if name.endswith(".jsonl") and not self.link_check(path):
                    try:
                        info = os.lstat(path)
                    except OSError:
                        self._skip(at=newest)
                        continue
                    if info.st_mtime >= since:
                        self._mtimes[path] = min(info.st_mtime, newest)
                        self._stats[path] = (info.st_size, info.st_mtime_ns)
                        found.append(path)
        return found

    # -- reading --------------------------------------------------------------------------------

    def read(self, day: date) -> Result:
        start, end = self.settings.bounds(day)
        return self.read_days([(day, start, end)])[0]

    def read_days(self, spans) -> list:
        """One ``Result`` per ``(day, start, end)``, reading each transcript once (#916).

        ``start`` and ``end`` are the day's UTC bounds; a saved day passes the bounds stored with it.
        A file's rows reach only the days a read of that day alone would list the file for, so each
        result equals a read of that day alone."""
        spans = list(spans)
        if not spans:
            return []
        self._skipped_at, self._mtimes, self._stats = [], {}, {}
        if self.memory is not None:
            self.memory.begin((self.settings.open_repositories, self.key))
        since = min(start for _, start, _ in spans)
        outputs = [([], {"headless": {"threads": 0, "out_tokens": 0},
                         "scheduled": {"threads": 0, "out_tokens": 0}}, {}) for _ in spans]
        for session_id, (main, sub) in sorted(self._transcripts(since.timestamp()).items()):
            if self.stop is not None and self.stop.is_set():
                raise Stopped()
            shares = self._session(session_id, main, sub, spans)
            for share, (records_out, counted, statuses) in zip(shares, outputs):
                self._add(session_id, share, records_out, counted, statuses)
        results = []
        for (day, start, _), (records_out, counted, statuses) in zip(spans, outputs):
            records_out.sort(key=lambda r: (r["first"], r["thread"]))
            results.append(Result(day, records_out, counted, self._skipped_since(start.timestamp()), statuses))
        return results

    def _session(self, session_id: str, main, sub, spans) -> list:
        """One ``_Share`` per span: taken from ``memory`` when its files are unchanged, otherwise read."""
        files = main + sub
        fingerprint = tuple(sorted((str(path), *self._stats[path]) for path in files))
        newest = max(self._mtimes[path] for path in files)
        shares = self.memory.reuse(session_id, fingerprint, spans, newest) if self.memory is not None else None
        if shares is not None:
            self.memory.stage(session_id, fingerprint, spans, shares)
            for path in sub:
                self.memory.keep_subagent(self._subagent_key(path))
            return shares
        skipped, timed_out = self.skipped, self._timed_out
        states = [_Session() for _ in spans]
        for path in main:
            listed = self._listed(path, states, spans)
            for row, moment in self._open(path):
                for state, (_, start, end) in listed:
                    try:
                        self._own_row(row, moment, session_id, state, start, end)
                    except ODD:
                        continue
        for path in sub:
            self._subagent_file(path, states, spans)
        shares = [self._share(session_id, state) for state in states]
        if self.memory is not None and self.skipped == skipped and self._timed_out == timed_out:
            self.memory.stage(session_id, fingerprint, spans, shares)
        return shares

    def _subagent_key(self, path: Path) -> tuple:
        """What a subagent file's token map for a day depends on: the file alone. The days it is
        listed for move with its session's newest main file and are looked up apart (``subagent``)."""
        return (str(path), *self._stats[path])

    def _subagent_file(self, path: Path, states, spans) -> None:
        """Merge the file's largest output count per ``message.id`` into each day it is listed for,
        from ``memory`` when the file is unchanged; a file that could not be opened is never kept."""
        listed = self._listed(path, states, spans)
        days = [span for _, span in listed]
        key = self._subagent_key(path)
        maps = self.memory.subagent(key, days) if self.memory is not None else None
        if maps is None:
            skipped = self.skipped
            maps = [{} for _ in listed]
            for row, moment in self._open(path):
                for tokens, (_, start, end) in zip(maps, days):
                    self._subagent_row(row, moment, tokens, start, end)
            if self.memory is not None and self.skipped == skipped:
                self.memory.stage_subagent(key, days, maps)
        elif self.memory is not None:
            self.memory.stage_subagent(key, days, maps)
        for tokens, (state, _) in zip(maps, listed):
            for message_id, count in tokens.items():
                state.subagent_tokens[message_id] = max(state.subagent_tokens.get(message_id, 0), count)

    def _listed(self, path: Path, states, spans) -> list:
        """``(state, span)`` of each day a read of that day alone would list ``path`` for."""
        moment = self._mtimes[path]
        return [(state, span) for state, span in zip(states, spans) if moment >= span[1].timestamp()]

    def _share(self, session_id, state: _Session) -> _Share:
        title = None
        if state.title_key is not None:  # a title was seen: its status, None when it carries none now
            title = (state.status, records.time_text(state.status_at)
                     if state.status is not None and state.status_at else None)
        if not state.day_activity:
            return _Share(title=title)
        if state.prompted or state.status is not None:
            return _Share(record=records.validate(self._record(session_id, state)), title=title)
        bucket = "headless" if state.entrypoints and all(e.startswith("sdk") for e in state.entrypoints) else "scheduled"
        return _Share(bucket=bucket, tokens=self._tokens(state), title=title)

    @staticmethod
    def _add(session_id, share: _Share, records_out, counted, statuses):
        if share.title is not None:
            statuses[records.thread_id(session_id)] = share.title
        if share.record is not None:
            records_out.append(share.record)
        elif share.bucket is not None:
            counted[share.bucket]["threads"] += 1
            counted[share.bucket]["out_tokens"] += share.tokens

    def _open(self, path: Path):
        from src.memory.native import Refused
        try:
            yield from _rows(path, self.link_check, self.stop)
        except (OSError, Refused):
            self._skip(path)

    def _own_row(self, row, moment, session_id, state: _Session, start, end):
        if row.get("sessionId") != session_id or row.get("isSidechain") is True or row.get("isCompactSummary") is True:
            return
        if moment is not None and moment >= end:
            return
        uuid = row.get("uuid")
        if isinstance(uuid, str):
            if uuid in state.uuids:
                return
            state.uuids.add(uuid)
        in_day = moment is not None and start <= moment < end
        kind = _kind(row)
        order = moment or EARLIEST
        entry = row.get("entrypoint")
        if isinstance(entry, str):
            state.entrypoints.append(entry)
            if state.first_entry is None or order < state.first_entry[0]:
                state.first_entry = (order, entry)
        if isinstance(row.get("cwd"), str) and row["cwd"] and (state.first_cwd is None or order < state.first_cwd[0]):
            state.first_cwd = (order, row["cwd"])
        if in_day:
            state.day_times.append(moment)
        if kind == "user":
            self._user(row, state, in_day)
        elif kind == "attachment":
            self._attachment(row, state, in_day)
        elif kind == "assistant":
            self._assistant(row, state, in_day)
        elif kind == "custom-title":
            title = row.get("customTitle")
            if isinstance(title, str) and (state.title_key is None or order >= state.title_key):
                state.status, state.status_at, state.title_key = managed_status(title), moment, order
        elif kind == "pr-link":
            self._pr(row, state)
        elif kind == "derived-from":
            self._derived(row, session_id, state)

    def _user(self, row, state, in_day):
        peer = _peer(_origin(row))
        if peer is not None:
            if in_day:
                state.day_activity = True
                state.messages_from[peer] = state.messages_from.get(peer, 0) + 1
            return
        if in_day:
            state.day_activity = True
        if _human_user(row):
            state.prompted = True
            if in_day:
                state.prompts += 1
        self._app_from_result(row, state)

    def _attachment(self, row, state, in_day):
        attachment = row.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return
        origin = attachment.get("origin") if isinstance(attachment.get("origin"), dict) else {}
        peer = _peer(origin)
        if peer is not None:
            if in_day:
                state.messages_from[peer] = state.messages_from.get(peer, 0) + 1
        elif origin.get("kind") == "human":
            state.prompted = True
            if in_day:
                state.day_activity = True
                state.prompts += 1

    def _assistant(self, row, state, in_day):
        if in_day:  # an unusable message still leaves the session active; only its response stays empty
            state.day_activity = True
        message = row.get("message")
        if not isinstance(message, dict):
            return
        content = message.get("content")
        for block in content if isinstance(content, list) else ():
            if (isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("name"), str)
                    and block["name"].endswith(GET_SESSION_SUFFIX) and isinstance(block.get("input"), dict)
                    and block["input"].get("session_id") == "self" and isinstance(block.get("id"), str)):
                state.get_session_calls.add(block["id"])
        if not in_day:
            return
        message_id = message.get("id")
        if not isinstance(message_id, str):
            return
        usage = message.get("usage")
        tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
        tokens = tokens if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0 else 0
        state.responses[message_id] = max(state.responses.get(message_id, 0), tokens)
        state.models.add(records.model_name(message.get("model")))

    def _app_from_result(self, row, state):
        """A tool result's ``sessionId`` that is an app id, kept by ``tool_use_id`` and nothing else of it.

        It counts only once the record is built, and only for a ``get_session(session_id="self")`` call
        of the session (``_app``): the call can be read after its result when the session's rows are
        split across project directories, and the result's ``uuid`` then counts only once."""
        content = row["message"].get("content") if isinstance(row.get("message"), dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_result"
                    and isinstance(block.get("tool_use_id"), str)):
                continue
            parts = block.get("content")
            if isinstance(parts, str):
                texts = [parts]
            elif isinstance(parts, list):
                texts = [p.get("text") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
            else:
                texts = []
            for text in texts:
                if not (isinstance(text, str) and len(text) < 65536 and "sessionId" in text):
                    continue
                try:
                    value = json.loads(text)
                except ODD:
                    continue
                app = records.app_id(value.get("sessionId")) if isinstance(value, dict) else None
                if app is not None:
                    state.app_results.pop(block["tool_use_id"], None)
                    state.app_results[block["tool_use_id"]] = app

    @staticmethod
    def _app(state: _Session) -> str | None:
        """The app id of the last result read for one of the session's own ``get_session("self")`` calls."""
        found = None
        for call, app in state.app_results.items():
            if call in state.get_session_calls:
                found = app
        return found

    def _pr(self, row, state):
        number, name, url = row.get("prNumber"), row.get("prRepository"), row.get("prUrl")
        if not (isinstance(number, int) and not isinstance(number, bool) and number >= 0):
            return
        if not (isinstance(name, str) and isinstance(url, str)):
            return
        host = urlsplit(url).hostname
        repo = records.repository(f"{host}/{name}") if host else None
        if repo is not None:
            state.prs[(repo, number)] = self._place(repo)

    def _derived(self, row, session_id, state):
        for source in row.get("sessions") or ():
            if not isinstance(source, dict) or source.get("type") != "claude_code_session":
                continue
            other = source.get("id")
            thread = records.thread_id(other)
            if thread is None or other == session_id:
                continue
            via = source.get("via")
            if via in STARTED_VIA:
                state.started_by = thread
            elif via in ("clear", "resume"):
                state.continues = thread

    def _subagent_row(self, row, moment, seen: dict, start, end):
        """Output tokens only: one response per ``message.id`` with its largest count, in the day, into ``seen``."""
        try:
            if _kind(row) != "assistant" or moment is None or not start <= moment < end:
                return
            message = row["message"]
            usage = message.get("usage")
            tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
            if isinstance(message.get("id"), str) and isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                key = message["id"]  # the same subagent file in two project directories counts once
                seen[key] = max(seen.get(key, 0), tokens)
        except ODD:
            return

    # -- the record -----------------------------------------------------------------------------

    def _place(self, repo: str) -> dict:
        if repo in self.settings.open_repositories:
            return {"class": "open", "repo": repo}
        return records.private_place(self.key, repo)

    def _workspace(self, folder: str | None) -> dict | None:
        if folder is None:
            return None
        origin = self.git(folder)
        if origin is TIMED_OUT:
            self._timed_out += 1
            origin = None
        repo = records.repository(origin or "")
        return self._place(repo) if repo else records.private_place(self.key, folder)

    @staticmethod
    def _tokens(state: _Session) -> int:
        """Output tokens with one count per ``message.id``, the largest, across the session and its subagents."""
        merged = dict(state.subagent_tokens)
        for message_id, tokens in state.responses.items():
            merged[message_id] = max(merged.get(message_id, 0), tokens)
        return sum(merged.values())

    def _record(self, session_id: str, state: _Session) -> dict:
        prs = [{**place, "number": number} for (repo, number), place in sorted(state.prs.items())]
        return {
            "thread": records.thread_id(session_id),
            "app": self._app(state),
            "entry": ENTRYPOINTS.get(state.first_entry[1], "other") if state.first_entry else "other",
            "prompted": state.prompted,
            "status": state.status,
            "status_at": records.time_text(state.status_at) if state.status is not None and state.status_at else None,
            "workspace": self._workspace(state.first_cwd[1] if state.first_cwd else None),
            "prs": prs,
            "started_by": state.started_by,
            "continues": state.continues,
            "first": records.time_text(min(state.day_times)),
            "last": records.time_text(max(state.day_times)),
            "prompts": state.prompts,
            "responses": len(state.responses),
            "out_tokens": self._tokens(state),
            "models": sorted(state.models),
            "messages_from": dict(sorted(state.messages_from.items())),
        }


# What `git rev-parse --local-env-vars` prints (git 2.43): an inherited one would make git read another
# repository than the folder's own, so none of them reaches the lookup.
GIT_REPOSITORY_VARIABLES = frozenset((
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR"))


def _git_environment() -> dict:
    return {name: value for name, value in os.environ.items() if name.upper() not in GIT_REPOSITORY_VARIABLES}


@functools.lru_cache(maxsize=256)
def _git_origin(folder: str):
    """``host/owner/name`` of the folder's ``origin`` remote, asked once per folder and process (5 seconds);
    the service's loop clears the cache at every tick, so there it is asked once per folder and tick.
    None when the folder has no such remote or git cannot run there; ``TIMED_OUT`` when git did not
    answer within the limit, which the next scan asks again.

    The folder is git's working directory, never an argument, so a process listing does not show it,
    and the variables that select another repository are left out of git's environment."""
    from src import executables
    from src.user_flows import normalize_origin
    try:
        result = subprocess.run([executables.path("git"), "config", "--local", "--get", "remote.origin.url"],
                                cwd=folder, env=_git_environment(), capture_output=True, text=True, timeout=5,
                                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return TIMED_OUT
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return normalize_origin(result.stdout) if result.returncode == 0 and result.stdout.strip() else None

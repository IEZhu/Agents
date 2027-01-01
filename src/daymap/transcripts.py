"""Read the day's Claude Code threads from local transcripts into closed records (#915).

Input: ``<config dir>/projects/<project>/<session id>.jsonl`` of every Claude Code configuration
directory, and ``<project>/<session id>/**/*.jsonl`` (subagents) for output tokens only. A directory
found to be a link is not listed, and files are opened with ``open_in_store`` from their
configuration directory, so a file is never read through a directory that became a link after it
was checked. On POSIX ``projects`` and each project directory are listed the same way, through a
descriptor (``_names_below``), so neither is listed through such a link; Windows lists them by path,
and the subagents' directories are walked by path. Nothing else in a configuration directory is
opened. The transcript format is internal to Claude Code: a row that is missing, changed or odd
leaves a field empty and never drops the thread or aborts the read.

Only identifiers, counters, times, model ids, open repositories and keyed digests leave this
module. Titles, prompts, answers, folders, branches, file and project names, pull request URLs,
unlisted repositories and peer messages are never kept, returned, raised or logged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import functools
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlsplit

from src.environments import is_link
from src.safe_store import plain_directory
from src.thread_status import managed_status

from . import records
from .settings import Settings

GET_SESSION_SUFFIX = "ccd_session_mgmt__get_session"
STARTED_VIA = ("launch", "fork", "subprocess")
ENTRYPOINTS = {"claude-desktop": "desktop", "cli": "cli"}
MAX_LINE_BYTES = 8 << 20
#: Far more output tokens than any one response has: a larger count is malformed and counts as missing,
#: so no sum of counts comes near the 4300 digits that ``str`` and ``json.dumps`` refuse to write.
MAX_OUTPUT_TOKENS = 10**9
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
# The explicit port of a URL-form remote, which ``normalize_origin`` drops: any decimal digits, as it
# reads them, so that ``origin_identity`` sees every port it dropped.
REMOTE_PORT = re.compile(r"[a-z][a-z0-9+.-]*://(?:[^@/]*@)?[^/:]+:(\d+)/", re.I)
ODD = (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError, OverflowError,
       UnicodeError)
#: Whether ``_children`` lists a directory through a descriptor (``_names_below``), as POSIX allows; where
#: ``os.open`` takes no ``dir_fd`` and ``os.scandir`` no descriptor (Windows), it lists by path right after
#: the check. A module flag, so tests can take either branch.
_LIST_BY_HANDLE = (os.open in os.supports_dir_fd and os.scandir in os.supports_fd
                   and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"))


@dataclass
class _Session:
    """What one session's own rows say, split into the day and everything up to the day's end."""

    uuids: dict = field(default_factory=dict)  # uuid -> rank of the copy applied so far (``_own_row``)
    day_times: list = field(default_factory=list)
    day_activity: bool = False
    prompts: int = 0
    prompted: bool = False
    responses: dict = field(default_factory=dict)  # message.id -> largest output_tokens in the day
    models: set = field(default_factory=set)
    messages_from: dict = field(default_factory=dict)
    entrypoints: list = field(default_factory=list)
    entries: dict = field(default_factory=dict)  # row -> (time, entrypoint) of the copy applied (``_earliest``)
    cwds: dict = field(default_factory=dict)  # row -> (time, folder) of the copy applied
    status: str | None = None
    status_at: datetime | None = None
    title_key: datetime | None = None
    prs: dict = field(default_factory=dict)
    started_by: str | None = None
    continues: str | None = None
    app_results: dict = field(default_factory=dict)  # tool_use_id -> app id its result named, in reading order
    get_session_calls: set = field(default_factory=set)
    subagent_tokens: dict = field(default_factory=dict)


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


def _rows(path: Path, root: Path, link_check=is_link):
    """Each JSON object row of a transcript with its time, or the nearest earlier row's time.

    The file is opened by ``open_in_store`` from ``root``, the configuration directory it was listed
    under: on POSIX one component at a time without following a link, on Windows only if the opened
    handle is the listed file, so a directory between them that was swapped for a link after the
    listing checked it is refused, not followed. Lines that do not parse (a torn last line, a line
    nested deeper than the parser allows, bytes that are not UTF-8) are skipped. ``OSError`` and
    ``Refused`` from opening reach the caller."""
    from src.memory.native import Refused, Store, open_in_store
    if link_check(path):
        raise Refused("symlink_refused", f"{path.name} is a symlink")
    last_time = None
    with open_in_store(Store(root, "claude", "the configuration directory"), path) as stream:
        while True:
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                return
            if len(line) > MAX_LINE_BYTES:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(MAX_LINE_BYTES + 1)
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


def _output_tokens(message) -> int | None:
    """``usage.output_tokens`` of a response when it is a count from 0 to ``MAX_OUTPUT_TOKENS``, else None."""
    usage = message.get("usage")
    tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    if isinstance(tokens, int) and not isinstance(tokens, bool) and 0 <= tokens <= MAX_OUTPUT_TOKENS:
        return tokens
    return None


def _peer(origin: dict) -> str | None:
    """The sending thread's app id for a message from another thread, never a hand-back."""
    if origin.get("kind") != "peer" or "handback" in origin:
        return None
    return records.app_id(origin.get("from"))


def _names_by_path(root: Path, folder: Path) -> list[str]:
    """The names in ``folder``, a directory at or below ``root``, listed by path, where a directory cannot
    be opened without following a link (Windows): the identity of each directory from ``root`` down to
    ``folder`` is read before and after the listing, and a listing for which one of them was a link or a
    junction either time, or another directory the second time, is refused. ``plain_directory`` tells a
    junction, which Windows' ``lstat`` reports as a directory, by its reparse point. A swap there and
    back while the listing runs is not caught this way, nor, on a file system that reports no file IDs,
    a swap for another directory."""
    directories = [root]
    for part in folder.relative_to(root).parts:
        directories.append(directories[-1] / part)
    before = _identities(directories)
    with os.scandir(folder) as entries:
        names = [entry.name for entry in entries]
    if _identities(directories) != before:
        raise OSError(f"{folder.name} changed while it was listed")
    return names


def _identities(directories: list[Path]) -> list[tuple[int, int]]:
    """``(st_dev, st_ino)`` of each of ``directories`` by ``lstat``; one that is no plain directory raises
    ``NotADirectoryError``."""
    found = []
    for directory in directories:
        info = os.lstat(directory)
        if not plain_directory(info):
            raise NotADirectoryError(f"{directory.name} is not a plain directory")
        found.append((info.st_dev, info.st_ino))
    return found


def _names_below(root: Path, folder: Path) -> list[str]:
    """The names in ``folder``, a directory at or below ``root``, listed through a descriptor that each
    directory from ``root`` down was opened into without following a link, as ``open_in_store`` opens a
    file. A link on the way fails with ``OSError`` (``ENOTDIR`` or ``ELOOP``, as the platform reports it),
    so a directory swapped for one after its check is never listed through it. POSIX only (``_LIST_BY_HANDLE``)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for part in folder.relative_to(root).parts:
            below = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = below
        with os.scandir(descriptor) as entries:  # it lists a duplicate of the descriptor, closed below
            return [entry.name for entry in entries]
    finally:
        os.close(descriptor)


def _keep(found: dict, key, order: datetime, value) -> None:
    """``value`` at ``order`` as what row ``key`` gives, in place of what an earlier copy gave; None gives nothing."""
    if value is None:
        found.pop(key, None)
    else:
        found[key] = (order, value)


def _earliest(found: dict):
    """The value of the earliest time among ``_keep``'s, the row found first among equal times, or None."""
    best = None
    for order, value in found.values():
        if best is None or order < best[0]:
            best = (order, value)
    return None if best is None else best[1]


class Reader:
    """Reads one day for the given configuration directories and settings."""

    def __init__(self, settings: Settings, config_dirs, key: bytes, *, git=None, link_check=is_link):
        self.settings = settings
        self.config_dirs = [Path(d) for d in config_dirs]
        self.key = key
        self.git = git or _git_origin
        self.link_check = link_check
        self._skipped_at: list = []  # per skipped path its modification time, None when it is not known
        #: Per listed file the latest moment a daily read would still list it from: a main file's
        #: modification time, and a subagent file's capped at its session's newest main file (#950).
        self._mtimes: dict = {}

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
        """Entries of a directory that is not a link, without following links; an unreadable one counts as skipped.

        With ``_LIST_BY_HANDLE`` the listing goes through ``_names_below`` from the configuration directory,
        so a directory swapped for a link after this check, or one above it, is not listed through the link
        and counts as skipped; without it ``_names_by_path`` lists the directory by path and refuses the
        listing when a directory from the configuration directory down to it was a link or a junction, or
        changed its identity while the listing ran."""
        if self.link_check(folder):
            return []
        try:
            if _LIST_BY_HANDLE:
                names = _names_below(self._root(folder), folder)
            else:
                names = _names_by_path(self._root(folder), folder)
        except FileNotFoundError:
            return []
        except OSError:
            self._skip()
            return []
        return [folder / name for name in sorted(names)]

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
                        modified = os.lstat(item).st_mtime
                    except OSError:
                        self._skip()
                        continue
                    fresh = modified >= since
                    if fresh:
                        self._mtimes[item] = modified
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
                        modified = os.lstat(path).st_mtime
                    except OSError:
                        self._skip(at=newest)
                        continue
                    if modified >= since:
                        self._mtimes[path] = min(modified, newest)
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
        self._skipped_at, self._mtimes = [], {}
        since = min(start for _, start, _ in spans)
        outputs = [([], {"headless": {"threads": 0, "out_tokens": 0},
                         "scheduled": {"threads": 0, "out_tokens": 0}}, {}) for _ in spans]
        for session_id, (main, sub) in sorted(self._transcripts(since.timestamp()).items()):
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
                listed = self._listed(path, states, spans)
                for row, moment in self._open(path):
                    for state, (_, start, end) in listed:
                        self._subagent_row(row, moment, state, start, end)
            for state, (records_out, counted, statuses) in zip(states, outputs):
                self._collect(session_id, state, records_out, counted, statuses)
        results = []
        for (day, start, _), (records_out, counted, statuses) in zip(spans, outputs):
            records_out.sort(key=lambda r: (r["first"], r["thread"]))
            results.append(Result(day, records_out, counted, self._skipped_since(start.timestamp()), statuses))
        return results

    def _listed(self, path: Path, states, spans) -> list:
        """``(state, span)`` of each day a read of that day alone would list ``path`` for."""
        moment = self._mtimes[path]
        return [(state, span) for state, span in zip(states, spans) if moment >= span[1].timestamp()]

    def _collect(self, session_id, state: _Session, records_out, counted, statuses):
        thread = records.thread_id(session_id)
        if state.title_key is not None:  # a title was seen: its status, None when it carries none now
            statuses[thread] = (state.status, records.time_text(state.status_at)
                                if state.status is not None and state.status_at else None)
        if not state.day_activity:
            return
        if state.prompted or state.status is not None:
            records_out.append(records.validate(self._record(session_id, state)))
        else:
            bucket = "headless" if state.entrypoints and all(
                e.startswith("sdk") for e in state.entrypoints) else "scheduled"
            counted[bucket]["threads"] += 1
            counted[bucket]["out_tokens"] += self._tokens(state)

    def _root(self, path: Path) -> Path:
        """The configuration directory ``path`` was listed under, the deepest one that holds it."""
        return max((config for config in self.config_dirs if path.is_relative_to(config)),
                   key=lambda config: len(config.parts))

    def _open(self, path: Path):
        from src.memory.native import Refused
        try:
            yield from _rows(path, self._root(path), self.link_check)
        except (OSError, Refused):
            self._skip(path)

    def _own_row(self, row, moment, session_id, state: _Session, start, end):
        if row.get("sessionId") != session_id or row.get("isSidechain") is True or row.get("isCompactSummary") is True:
            return
        if moment is not None and moment >= end:
            return
        in_day = moment is not None and start <= moment < end
        uuid = row.get("uuid")
        if isinstance(uuid, str):
            # A row counts once, but a later copy that ranks higher applies it again, as if it were the copy
            # read: 2 with a time in the day, 1 with a time before it, 0 with no time at all. So the row
            # counts in the day whichever project directory is read first, and its folder and entry point
            # count with that copy's time, which replaces the time an earlier copy gave them.
            rank = 2 if in_day else 0 if moment is None else 1
            applied = state.uuids.get(uuid)
            if applied is not None and applied >= rank:
                return
            state.uuids[uuid] = rank
        key = uuid if isinstance(uuid, str) else object()  # a row without a uuid is never applied again
        kind = _kind(row)
        order = moment or EARLIEST
        entry = row.get("entrypoint")
        if isinstance(entry, str):
            state.entrypoints.append(entry)
        _keep(state.entries, key, order, entry if isinstance(entry, str) else None)
        cwd = row.get("cwd")
        _keep(state.cwds, key, order, cwd if isinstance(cwd, str) and cwd else None)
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
        tokens = _output_tokens(message) or 0  # a missing or implausible count: the response, no tokens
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
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:  # a port that is not a number in range
            return
        host = parts.hostname if port is None else f"{parts.hostname}:{port}"
        repo = records.repository(f"{host}/{name}") if parts.hostname else None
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

    def _subagent_row(self, row, moment, state: _Session, start, end):
        """Output tokens only: one response per ``message.id`` with its largest count, in the day."""
        try:
            if _kind(row) != "assistant" or moment is None or not start <= moment < end:
                return
            message = row["message"]
            tokens = _output_tokens(message)
            if isinstance(message.get("id"), str) and tokens is not None:
                key = message["id"]  # the same subagent file in two project directories counts once
                state.subagent_tokens[key] = max(state.subagent_tokens.get(key, 0), tokens)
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
        repo = records.repository(self.git(folder) or "")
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
            "entry": ENTRYPOINTS.get(_earliest(state.entries), "other"),
            "prompted": state.prompted,
            "status": state.status,
            "status_at": records.time_text(state.status_at) if state.status is not None and state.status_at else None,
            "workspace": self._workspace(_earliest(state.cwds)),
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
def _git_origin(folder: str) -> str | None:
    """``host/owner/name`` of the folder's ``origin`` remote, asked once per folder and process (5 seconds).

    The folder is git's working directory, never an argument, so a process listing does not show it,
    and the variables that select another repository are left out of git's environment."""
    from src import executables
    try:
        result = subprocess.run([executables.path("git"), "config", "--local", "--get", "remote.origin.url"],
                                cwd=folder, env=_git_environment(), capture_output=True, text=True, timeout=5,
                                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return origin_identity(result.stdout) if result.returncode == 0 and result.stdout.strip() else None


def origin_identity(url: str) -> str | None:
    """``host[:port]/owner/name`` of a remote URL: ``normalize_origin`` with an explicit port kept.

    Two repositories that differ only by port must not share an identity, or one would be shown under
    the other's open name. ``normalize_origin`` itself drops the port, because repository flow
    directories are named after what it returns. A port that ``urlsplit`` refuses in a pull request's
    URL (``_pr``) names no repository here either: digits that are not ASCII, more digits than ``int``
    converts, or a number above ``records.MAX_PORT``."""
    from src.user_flows import normalize_origin
    origin = normalize_origin(url)
    port = REMOTE_PORT.match(url.strip())
    if origin is None or port is None:
        return origin
    digits = port.group(1)
    try:
        number = int(digits) if digits.isascii() else None
    except ValueError:  # more digits than int() converts
        number = None
    if number is None or number > records.MAX_PORT:
        return None
    host, _, path = origin.partition("/")
    return f"{host}:{number}/{path}"

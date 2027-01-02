#!/usr/bin/env python3
"""Stopped status for Claude desktop Code tabs after the user presses stop.

Only the model can rename a desktop chat, and no hook on a user interrupt can start a
model turn: Claude Code's Stop event skips the interrupt, and its Interrupt event ignores
the hook's output and exit code. The UserPromptSubmit handler ``--watch`` therefore
runs as an ``asyncRewake`` background hook. It follows the turn's transcript and exits 2
when Claude Code records the interrupt of this prompt. That exit wakes Claude for a
turn whose first job is setting the stopped title.

The Stop handler ``--done`` only records where the turn stopped. Another Stop hook can
block that stop and continue the same prompt, so the watcher keeps following the turn:
it retires when no record of the prompt follows the stop within ``STOP_LINGER_SECONDS``.

One locked record per session (``flock`` on POSIX, ``msvcrt.locking`` on Windows)
serializes registration, Stop records and the wake claim. A watcher that starts after
a newer prompt registered, or after the transcript moved on to a newer prompt, neither
replaces it nor wakes, and each prompt wakes at most once, however many watchers run. When
the transcript cannot show the order yet, a watcher registers only once the first record
of its prompt follows, which a late watcher never sees.

Every other path exits 0, because exit 2 is the wake-up signal. The watcher acts only
in the desktop app, from the Claude Code version whose asyncRewake handling is
verified, and never for subagents. Claude Code gives the bundled CLI path that names
its version, ``CLAUDE_CODE_EXECPATH``, to its Bash tool's shell but not to hooks, so
the version is otherwise read from the ``version`` field of the watched prompt's own
records, which the Claude Code serving that prompt writes. It reads only the
transcript's user records.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

DESKTOP_ENTRYPOINT = "claude-desktop"
# asyncRewake exists before this release; 2.1.287 stops a missing hook script from
# waking Claude repeatedly. Older or unrecognized clients are skipped.
MIN_CLAUDE_CODE = (2, 1, 287)
_VERSION = re.compile(r"claude-code[\\/](\d+)\.(\d+)\.(\d+)(?:[\\/]|$)")
# A transcript record's own "version" field: a semantic version such as "2.1.335", in the
# grammar of semver.org 2.0.0 (numeric identifiers without a leading zero, nonempty
# prerelease and build identifiers). Anything else names no version.
_NUMBER = r"(0|[1-9][0-9]*)"
_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_BUILD_ID = r"[0-9A-Za-z-]+"
_RELEASE = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(-{_PRERELEASE_ID}(?:\.{_PRERELEASE_ID})*)?"
                      rf"(?:\+{_BUILD_ID}(?:\.{_BUILD_ID})*)?\Z")
# A version is (major, minor, patch, final), and a prerelease (final 0) sorts below its
# release: no prerelease of MIN_CLAUDE_CODE is known to carry its fix.
_MINIMUM = (*MIN_CLAUDE_CODE, 1)
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
INTERRUPT_MARKER = "[Request interrupted by user"
STATE_NAME = "agents-core-thread-status-interrupt-state"
MAX_EVENT_BYTES = 16 * 1024 * 1024  # the same as in scripts/thread_status.py
# The installed handler's timeout is six hours; finish before Claude Code cancels it.
WATCH_SECONDS = 6 * 3600 - 60
POLL_SECONDS = 0.5
# A prompt typed right after stop supersedes the watcher and keeps the turn working.
SETTLE_SECONDS = 1.0
# After a Stop, wait this long for the turn to continue (another Stop hook blocked the
# stop and may itself run for minutes) before treating the stop as the turn's end.
STOP_LINGER_SECONDS = 600.0
# The hook can start before Claude Code writes the prompt's first record, and in a chat's
# first turn before it creates the transcript.
TRANSCRIPT_WAIT_SECONDS = 120.0
# The Stop handler's own timeout is five seconds; registration and claims are short.
LOCK_SECONDS = 2.0
# Superseded prompts kept so that a late watcher of one can never become current again.
HISTORY = 32
STOPS = 8
MAX_RECORD_BYTES = 65536
# An immediate stop can precede the watcher's start, so begin slightly before the end.
LOOKBACK_BYTES = 65536
MAX_READ_BYTES = 1 << 20
# Longer unterminated text cannot be the short interrupt record (a large tool result).
MAX_PARTIAL_BYTES = 4 << 20
# What the parts of a longer record show: whose it is, a tool's result in it, a subagent's, and its prompt. A quotation
# mark inside a text is escaped, so words in a prompt never match.
_USER = re.compile(rb'"type":\s*"user"')
_RESULT = re.compile(rb'"type":\s*"tool_result"')
_SIDECHAIN = re.compile(rb'"isSidechain":\s*true')
_PROMPT = re.compile(rb'"promptId":\s*"([A-Za-z0-9_.:-]{1,128})"')
MARK_BYTES = 256  # longer than any of them
WAKE = 2
REMINDER = (
    "Agents-Core thread status: the user stopped the previous turn (a confirmed interrupt). "
    "The interrupt hook started this turn; it is not a user request. First set the stopped title: "
    "read the current title with mcp__ccd_session_mgmt__get_session (session_id \"self\"), then make "
    "one mcp__ccd_session_mgmt__set_session_title call with session_id \"self\" and that title's body "
    "prefixed by 🛑, replacing only a recognized status emoji (load the tools with ToolSearch first "
    "only if they are deferred). If the title cannot be read, make no rename rather than guess it, "
    "and go on. If this turn "
    "also carries a user message, for example one sent right after stop, handle that message "
    "normally after the title call, as you would any user request, including its thread status. "
    "Otherwise end the turn after the title call with no text at all: no reply, summary, footer or "
    "log_interaction, and ignore guidance to mark this turn working."
)


class _Busy(Exception):
    """Another hook held the session record for longer than this one waits."""


def _desktop(environ) -> bool:
    return environ.get("CLAUDE_CODE_ENTRYPOINT") == DESKTOP_ENTRYPOINT


def _claude_code(environ, release: object = None) -> tuple[int, ...] | None:
    """The Claude Code version as (major, minor, patch, final): the bundled CLI path names
    it, else a transcript record's ``release`` does; None when neither does."""
    match = _VERSION.search(environ.get("CLAUDE_CODE_EXECPATH", ""))
    if match is not None:
        return (*map(int, match.groups()), 1)
    match = _RELEASE.match(release) if isinstance(release, str) else None
    if match is None:
        return None
    major, minor, patch, prerelease = match.groups()
    return int(major), int(minor), int(patch), 0 if prerelease else 1


def supported(environ, release: object = None) -> bool:
    """The desktop Code tab, on a Claude Code version whose asyncRewake handling is verified."""
    version = _claude_code(environ, release)
    return _desktop(environ) and version is not None and version >= _MINIMUM


def _older(environ, release: object = None) -> bool:
    """Whether the path or the record names a Claude Code version before MIN_CLAUDE_CODE."""
    version = _claude_code(environ, release)
    return version is not None and version < _MINIMUM


def _identities(event: object) -> tuple[str, str] | None:
    if not isinstance(event, dict) or event.get("agent_id") or event.get("is_sidechain"):
        return None
    session, prompt = event.get("session_id"), event.get("prompt_id")
    if not all(isinstance(value, str) and _IDENTITY.fullmatch(value) for value in (session, prompt)):
        return None
    return session, prompt


def _transcript(event: dict) -> Path | None:
    value = event.get("transcript_path")
    if not isinstance(value, str) or not Path(value).is_absolute():
        return None
    return Path(value)


def _interrupted(record: dict) -> bool:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    # A typed prompt is a string; the interrupt record is a single text block.
    return (isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
            and content[0].get("type") == "text"
            and str(content[0].get("text", "")).startswith(INTERRUPT_MARKER))


def _opens(record: dict) -> bool:
    """Whether the record can be its prompt's first: an interrupt or a tool result always follows another."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return not _interrupted(record) and not (isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content))


class _Follower:
    """Complete transcript records from a byte offset, and what they say about one prompt.

    Claude Code stamps every main-thread user record with the current prompt's ID, so the
    transcript also orders prompts: another prompt's record after ours means a newer one.
    Prompts in ``older``, which the session record already superseded, never count as newer.
    They are judged when ``newer`` is read, so widening ``older`` reconsiders the records
    already consumed.
    """

    def __init__(self, path: Path, prompt: str, offset: int = 0, older=()):
        self.path, self.prompt, self.older = path, prompt, frozenset(older)
        self._reset(offset)

    def _reset(self, offset: int) -> None:
        # From the byte before the offset: a newline there ends an empty rest, and dropping that
        # keeps a record that starts on the offset itself.
        self.offset, self.partial, self.skip = max(0, offset - 1), b"", offset > 0
        self.seen = None      # a huge record whose beginning was read: its start, its marks and its last bytes
        self.first_end = None  # end of the first of this prompt's user records from the offset on
        self.opened = False   # whether that record can be the prompt's very first
        self.own_end = None   # end of this prompt's latest user record
        self.activity = -1    # start of its latest user record other than an interrupt
        self.interrupt = None  # end of its latest interrupt record
        self.after = set()    # other prompts whose user records followed one of ours
        self.release = None   # the "version" field of this prompt's latest user record

    @property
    def newer(self) -> bool:
        """Whether a prompt outside ``older`` wrote a user record after one of ours."""
        return any(prompt not in self.older for prompt in self.after)

    def read(self, until: int | None = None) -> bool:
        """Consume up to ``MAX_READ_BYTES`` of new records, none past the byte offset ``until``;
        return whether any bytes arrived."""
        size = self.path.stat().st_size
        if size < self.offset:
            # A rewritten, shorter transcript: rescan it; matches are bound to this prompt.
            self._reset(0)
        end = size if until is None else min(size, until)
        if end <= self.offset:
            return False
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            chunk = stream.read(min(MAX_READ_BYTES, end - self.offset))
        if not chunk:
            return False
        position = self.offset - len(self.partial)
        self.offset += len(chunk)
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()
        for line in lines:
            start, position = position, position + len(line) + 1
            if self.skip:
                # The lookback began inside a record, or this is the end of a dropped one.
                self._mark(line)
                if self.seen:
                    self._judge(*self.seen[:2], position)
                self.skip, self.seen = False, None
            else:
                self._consume(line, start, position)
        if len(self.partial) > MAX_PARTIAL_BYTES:
            # Drop a huge record up to its newline instead of buffering it whole. A prompt with
            # several pictures opens with such a record, so what its parts show still counts.
            if not self.skip:
                self.seen = self.offset - len(self.partial), frozenset(), b""
            self._mark(self.partial)
            self.partial, self.skip = b"", True
        return True

    def _mark(self, part: bytes) -> None:
        """Note what the next part of a huge record shows, also across the edge to the part before."""
        if self.seen:
            start, marks, before = self.seen
            part = before + part
            marks |= {mark for mark in (_USER, _RESULT, _SIDECHAIN) if mark.search(part)}
            self.seen = start, marks | {found.decode() for found in _PROMPT.findall(part)}, part[-MARK_BYTES:]

    def _judge(self, start: int, marks: frozenset, end: int) -> None:
        """Count a huge record by its marks as ``_consume`` counts a whole one. It is never an interrupt: that is short."""
        if _USER not in marks or _SIDECHAIN in marks:
            return
        if self.prompt in marks:
            if self.first_end is None:
                self.first_end, self.opened = end, _RESULT not in marks
            self.own_end, self.activity = end, start
        elif self.own_end is not None:
            self.after |= {mark for mark in marks if isinstance(mark, str)}

    def _consume(self, line: bytes, start: int, end: int) -> None:
        if b"promptId" not in line:
            return  # assistant and system records carry no prompt ID
        try:
            record = json.loads(line)
        except ValueError:
            return
        if not isinstance(record, dict) or record.get("type") != "user" or record.get("isSidechain"):
            return
        prompt = record.get("promptId")
        if prompt == self.prompt:
            if isinstance(record.get("version"), str):
                # The Claude Code serving this prompt wrote it; another prompt's record may
                # come from an earlier or later one, so it never decides.
                self.release = record["version"]
            if self.first_end is None:
                self.first_end, self.opened = end, _opens(record)
            self.own_end = end
            if _interrupted(record):
                self.interrupt = end
            else:
                self.activity = start
        elif isinstance(prompt, str) and self.own_end is not None:
            self.after.add(prompt)


def _state(directory: Path) -> Path | None:
    if any(path.is_symlink() for path in (directory, *directory.parents)):
        return None
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory if directory.is_dir() else None


def _lock(stream, *, release: bool = False) -> None:
    stream.seek(0)  # msvcrt locks bytes from the current position
    if fcntl is not None:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN if release else fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif msvcrt is not None:
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK if release else msvcrt.LK_NBLCK, 1)
    else:
        raise OSError("No file locking on this platform")


@contextmanager
def _locked(state: Path, session: str, *, create: bool = True, timeout: float | None = None):
    """Hold the session record's OS lock; yield its JSON object and write it back if changed.

    Every reader takes the lock too: Windows byte-range locks block other handles' reads.
    """
    path = state / f"{session}.json"
    if path.is_symlink():
        raise OSError(f"Refusing a linked session record: {path}")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags | (os.O_CREAT if create else 0), 0o600), "r+b") as stream:
        deadline = time.monotonic() + (LOCK_SECONDS if timeout is None else timeout)
        while True:
            try:
                _lock(stream)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise _Busy from None
                time.sleep(0.01)
        try:
            stream.seek(0)
            try:
                record = json.loads(stream.read(MAX_RECORD_BYTES) or b"{}")
            except ValueError:
                record = {}
            record = record if isinstance(record, dict) else {}
            before = json.dumps(record, sort_keys=True)
            yield record
            if json.dumps(record, sort_keys=True) != before:
                stream.seek(0)
                stream.truncate()
                stream.write(json.dumps(record).encode("utf-8"))
                stream.flush()
        finally:
            try:
                _lock(stream, release=True)
            except OSError:
                pass  # closing the file releases the lock as well


def _current(record: dict) -> tuple[str | None, int]:
    """The registered prompt and the transcript size when it registered."""
    prompt, size = record.get("prompt"), record.get("size")
    return (prompt if isinstance(prompt, str) else None), (size if type(size) is int else 0)


def _history(record: dict) -> list[str]:
    history = record.get("history")
    return [item for item in history if isinstance(item, str)] if isinstance(history, list) else []


def _superseded(record: dict) -> list[str]:
    """Prompts whose records never count as newer than a registering one: the superseded
    prompts, and the current prompt once it woke Claude, whose woken turn keeps its ID."""
    older = _history(record)
    current = _current(record)[0]
    if record.get("woken") and current is not None:
        older.append(current)
    return older


def _stops(record: dict) -> dict[str, int]:
    stops = record.get("stops")
    if not isinstance(stops, dict):
        return {}
    return {key: value for key, value in stops.items() if isinstance(key, str) and type(value) is int}


def _written_before(follower: _Follower, registered: int, size: int) -> bool | None:
    """Whether the follower's prompt opened before ``registered``; None when the transcript
    cannot tell yet.

    Only the prompt's first record settles it: a stopped prompt's interrupt record can reach
    the transcript after the next prompt registered. The registration scan covers the
    transcript's last ``LOOKBACK_BYTES``. When the first record is not among them, everything
    from ``LOOKBACK_BYTES`` before the registration on is read: a late watcher's records
    usually lie just before the registration, however long the current turn has run since, and
    a new prompt's lie after it, however long the prompt is. A later record without the first
    one means that the prompt opened further back. Without any, unless the scan reached the
    transcript's start, a new prompt whose first record is not written yet and a late watcher
    whose records lie further back look the same.
    """
    if follower.first_end is not None and (follower.opened or follower.first_end <= registered):
        return follower.first_end <= registered
    begin = max(0, min(size, registered) - LOOKBACK_BYTES)
    since = _Follower(follower.path, follower.prompt, begin)
    while since.read(until=size):
        pass
    if since.first_end is None:
        return None if begin else False
    return since.first_end <= registered or not since.opened


def _register(record: dict, prompt: str, size: int, follower: _Follower) -> bool | None:
    """Make the prompt current unless the record or the transcript shows a newer one.

    None leaves the record unchanged: the transcript cannot show the order yet.
    """
    current, registered = _current(record)
    if current == prompt:
        return True  # another watcher of this prompt: they share its single wake
    history = _history(record)
    if prompt in history:
        return False
    # Our records followed by another prompt's, or written before the current prompt
    # registered: that prompt is newer and this watcher started late.
    older = follower.newer or (current is not None and _written_before(follower, registered, size))
    if older:
        record["history"] = (history + [prompt])[-HISTORY:]
        return False
    if older is None:
        return None
    if current is not None:
        history.append(current)
    # Keep a Stop that arrived before this watcher did; drop the older prompts' stops.
    pending = {key: value for key, value in _stops(record).items() if key == prompt}
    record.update(prompt=prompt, size=size, woken=False, history=history[-HISTORY:], stops=pending)
    return True


def _wake() -> int:
    # UTF-8 bytes, whatever the platform's pipe encoding (the emoji matters).
    sys.stderr.buffer.write(REMINDER.encode("utf-8") + b"\n")
    sys.stderr.flush()
    return WAKE


def done(event: object, state_directory: Path, *, environ=os.environ) -> int:
    """Record where the prompt's turn stopped; another Stop hook may still continue it.

    The record wakes nothing, so only a bundled CLI path naming an older Claude Code skips
    it. The transcript's version is the watcher's to judge: the newest records may name
    none (a first turn, a final record longer than the lookback) or another version than
    the records the watcher follows, and a dropped Stop would let it wake on a turn that
    ended normally."""
    identities = _identities(event)
    path = _transcript(event)
    if identities is None or path is None or not _desktop(environ):
        return 0
    session, prompt = identities
    try:
        if not path.is_file() or _older(environ):
            return 0
        size = path.stat().st_size
        # A short turn can end before its watcher registers, even the session's first
        # watched turn, so create the record: the watcher keeps a Stop of its own prompt.
        state = _state(state_directory)
        if state is None:
            return 0
        with _locked(state, session) as record:
            if prompt not in _history(record):
                stops = _stops(record)
                stops.pop(prompt, None)
                stops[prompt] = size
                record["stops"] = dict(list(stops.items())[-STOPS:])
    except (OSError, _Busy):
        pass
    return 0


def watch(event: object, state_directory: Path, *, environ=os.environ, poll: float = POLL_SECONDS,
          settle: float = SETTLE_SECONDS, seconds: float = WATCH_SECONDS,
          linger: float = STOP_LINGER_SECONDS, appear: float = TRANSCRIPT_WAIT_SECONDS,
          sleep=time.sleep, clock=time.monotonic) -> int:
    identities = _identities(event)
    if identities is None or not _desktop(environ):
        return 0
    path = _transcript(event)
    if path is None or (path.exists() and not path.is_file()):
        return 0
    if _older(environ):
        return 0  # the bundled CLI path names a Claude Code older than the minimum
    # Without that path, this prompt's own records name the version: the wake below waits
    # for one that names a supported version, and an older one retires the watcher.
    session, prompt = identities
    started = clock()
    try:
        state = _state(state_directory)
        if state is None:
            return 0
        # Register against a snapshot of the transcript's end, under the session lock.
        with _locked(state, session) as record:
            size = path.stat().st_size if path.is_file() else 0
            # A woken current prompt's records can follow ours before this watcher registers.
            older = _superseded(record)
            current = _current(record)[0]
            follower = _Follower(path, prompt, max(0, size - LOOKBACK_BYTES), older)
            if size:
                follower.read()
            registered = _register(record, prompt, size, follower)
            if registered is False:
                return 0
            # The prompt this one replaced, or would replace, is older too. A stopped prompt's
            # woken turn keeps its ID, so its records can follow ours without any newer prompt.
            follower.older = frozenset(_history(record) if registered else (*older, current))
        while registered is None:
            # The transcript did not show whether this prompt is older than the current one. Its
            # first record written from now on shows it is newer; a late watcher sees none, or
            # only a later one, and leaves the current prompt, with its Stop, in place.
            if clock() >= started + min(appear, seconds):
                return 0
            if not follower.read():
                sleep(poll)
            if follower.first_end is None:
                continue
            while follower.read():
                pass  # catch up first, so that the lock covers only the newest bytes
            try:
                with _locked(state, session) as record:
                    size = path.stat().st_size
                    while follower.read(until=size):
                        pass  # every record before the size this registration saves decides it
                    # Another prompt may have registered or woken while this watcher waited.
                    follower.older = frozenset((*_superseded(record), current))
                    registered = _register(record, prompt, size, follower)
                    if registered:
                        follower.older = frozenset(_history(record))
            except _Busy:
                sleep(poll)
                continue
            if registered is False:
                return 0
        settled = noticed = None
        while clock() < started + seconds:
            if not path.is_file():
                if clock() >= started + appear:
                    return 0  # the first turn's transcript never appeared
                try:
                    with _locked(state, session) as record:
                        if _current(record)[0] != prompt:
                            return 0
                except _Busy:
                    pass
                sleep(poll)
                continue
            progressed = follower.read()
            if follower.newer:
                return 0  # a newer prompt's records follow ours
            # A version a followed record names, even an empty or invalid one, replaces the
            # snapshot taken at the start; only a turn whose records name none falls back to it.
            if _older(environ, follower.release) or (
                    follower.interrupt is not None and not supported(environ, follower.release)):
                return 0  # no record of this prompt names a version whose asyncRewake may wake Claude
            claimed = wake = False
            stop = None
            try:
                with _locked(state, session) as record:
                    if _current(record)[0] != prompt or record.get("woken"):
                        return 0  # a newer prompt started, or this prompt already woke
                    stop = _stops(record).get(prompt)
                    # An interrupt counts unless a Stop recorded after it ended the turn normally.
                    wake = follower.interrupt is not None and (stop is None or stop < follower.interrupt)
                    if wake and settled == follower.interrupt:
                        record["woken"] = True  # the one-shot claim, written before the wake
                        claimed = True
            except _Busy:
                sleep(poll)
                continue
            if claimed:
                return _wake()
            if wake:
                # Let a prompt typed right after stop supersede this watcher first.
                sleep(settle)
                settled = follower.interrupt
                continue
            if stop is not None and follower.activity < stop:
                # Stopped, and nothing of this prompt followed yet: wait whether it continues.
                if noticed is None or noticed[0] != stop:
                    noticed = (stop, clock())
                elif clock() - noticed[1] >= linger:
                    return 0  # the turn ended normally
            else:
                noticed = None
            if not progressed:
                sleep(poll)
        return 0
    except (OSError, _Busy):
        return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    mode = argv[0] if len(argv) == 1 else None
    if mode not in ("--watch", "--done"):
        return 0  # never answer a usage error with the wake-up code
    raw = sys.stdin.buffer.read(MAX_EVENT_BYTES + 1)
    if len(raw) > MAX_EVENT_BYTES:
        return 0
    event = json.loads(raw.decode("utf-8"))
    state = Path(__file__).resolve().parent / STATE_NAME
    return watch(event, state) if mode == "--watch" else done(event, state)


if __name__ == "__main__":
    try:
        code = main()
    except Exception:  # noqa: BLE001 - any failure must stay silent; exit 2 would wake Claude
        code = 0
    raise SystemExit(code)

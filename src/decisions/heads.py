"""The newest head the daemon has seen of each workspace's decision log, so that a rewritten tail is seen.

A rewritten and re-linked tail verifies on its own: its hashes agree again. What the log no longer
holds is a head a reader noted earlier. ``decision_heads.json`` in the service directory
(``src/daemon/state.py``), never in a workspace, keeps the newest ``{seq, hash, at, n}`` the daemon has
seen or written of each directory a registered workspace's log was read in, under the directory's mark
(``dirs``: its device, inode and, where the platform keeps one, birth time, ``src/daemon/workspaces.py``),
and of each workspace's registry id, that is of its path, with the mark of the directory it was seen in
(``heads``), ``n`` numbering the notes in the order they were written: the Decisions tab's reads note
the head they read (decision_view, a read-only tool, and the command line's verify and export read the
memory without changing it), and every write notes the head it will produce before its append, while
its writer holds the log's lock, so a tail cut between a write and the next read is seen too.

A reader is held to the entry of the directory it reads, whose mark it reads at that moment and whose log it
then reads through that directory or not at all (``DecisionStore._bound``; on Windows, which opens by path, as far
as comparisons by path go: docs/decisions.md, The store), so a checkout
moved to another path, registered there or not, and moved back is held to the newest head seen of it at any
of them, with nothing copied between ids; and to its path's entry when that was noted of the same directory or
of one the memory cannot name (noted without a mark, or by the version before ``dirs``). A note or an
acceptance of another directory at a path the checkout left changes nothing it is held to. A directory with no
entry of its own, a new one or the same one with another mark (restored from a backup, copied in place, moved
across file systems), is held to its path's entry, whatever directory was seen there, so a log put back at a
path from an older copy is warned of, and a new directory at a path another left has its log accepted once.
A read of a log that still holds the head it is held to moves it forward to the log's head now, as the
directory's and its path's; a read of a log that no longer holds it (another hash at that seq, or fewer events)
keeps it and answers a warning instead (``head_lost``), until the log holds it again or the owner accepts the
log as it is now (``accept``, the tab's **Accept the current log**, which a touch of the passkey signs once one
is enrolled).

A memory that cannot be used is never silent: when its lock cannot be taken within ``LOCK_SECONDS``
(another process holds it, or it is a link), or the file cannot be read or written (a link, a FIFO,
another kind of file, one too large or nested too deep, one that does not parse), every check answers
a warning that says so (``memory_unavailable``), and no route waits on it any longer. A write holds the
memory's lock from before its append, inside the log's lock, through the note and the append (``held``),
and notes the head it will produce first: when the lock cannot be taken in time or the file cannot be
read or written, the write is refused with ``memory_unavailable`` and nothing is appended, so no write
stands that the memory does not hold, and none is answered as applied with its head unnoted. The two files
cannot change as one: an append that fails after the note takes the note back (``Held.undo``) unless the
write's bytes are in the log, and a process stopped between the note and the append leaves a head the log
never held, which the next read warns of as a cut until the owner accepts the log, never a write that
stands unprotected.

The file is the daemon's own state: the log's format says nothing of it, and a process of the same
user that rewrites both the log and this file is a limit it does not lift. The file is replaced
whole and atomically and is readable by this user only (0600).
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import threading
import time

from src.daemon.state import StateFileError, atomic_private, read_state_json
from src.decisions import validation as v
from src.file_lock import file_lock
from src.safe_store import StoreError

FILE = "decision_heads.json"
VERSION = 2
# The version before the directories' entries, whose entries are keyed by registry id alone: read as the paths'.
PATHS_ONLY = 1
# The longest a read or a write waits for the memory's lock before it answers that the memory is unavailable.
LOCK_SECONDS = 0.25
_POLL_SECONDS = 0.02
LOST = "head_lost"
UNAVAILABLE = "memory_unavailable"
# The file's bounds: one small entry per workspace and per directory, three levels of objects.
FILE_MAX_BYTES = 1024 * 1024
FILE_DEPTH = 4


class Unavailable(Exception):
    """The memory cannot be used now: its sentence says why."""


def _whole(value: object, low: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def _valid(entry: object, *, path: bool = False) -> bool:
    """An entry as this version writes it, ``{seq, hash, at, n}``, a path's with ``dir``, the mark of the directory
    it was seen in, when that is known; or as the versions before ``n`` wrote it."""
    members = {"seq", "hash", "at", "n", "dir"} if path else {"seq", "hash", "at", "n"}
    return (isinstance(entry, dict) and {"seq", "hash", "at"} <= set(entry) <= members and _whole(entry["seq"], 0)
            and isinstance(entry["hash"], str) and v.is_stamp(entry["at"]) and _whole(entry.get("n", 1), 1)
            and isinstance(entry.get("dir", ""), str))


def _entry(head: dict, at: str, memory: dict) -> dict:
    """The entry a note or an acceptance writes: the head, the time, and ``n``, one more than every ``n`` the file
    holds, which orders the notes and acceptances where their times, whole seconds, are the same."""
    numbers = [entry["n"] for table in (memory["heads"], memory["dirs"]) for entry in table.values()
               if isinstance(entry, dict) and _whole(entry.get("n"), 1)]
    return {"seq": head["seq"], "hash": head["hash"], "at": at, "n": max(numbers, default=0) + 1}


def _order(entry: dict) -> tuple:
    """The order in which entries were noted: by ``n``, which an entry of a version before it lacks and every later
    note has; between two such older entries, by their time, then the longer head, the cautious reading."""
    return (entry.get("n", 0), entry["at"], entry["seq"])


def _plain(entry: dict) -> dict:
    """An entry without the mark a path's entry names."""
    return {name: value for name, value in entry.items() if name != "dir"}


def _copy(memory: dict) -> dict:
    """The memory's two tables as they are now: ``_put`` replaces an entry, never changes one in place."""
    return {"heads": dict(memory["heads"]), "dirs": dict(memory["dirs"])}


def _put(memory: dict, workspace: str, directory: str | None, entry: dict) -> bool:
    """``entry`` as the directory's own and as its path's, which names that directory (with no mark known, as the
    path's only); whether either changed."""
    path = dict(entry) if directory is None else {**entry, "dir": directory}
    changed = memory["heads"].get(workspace) != path
    memory["heads"][workspace] = path
    if directory is not None:
        changed = changed or memory["dirs"].get(directory) != entry
        memory["dirs"][directory] = dict(entry)
    return changed


def lost(seen: dict, state) -> dict:
    """The warning for a log that no longer holds the head the daemon saw: that head, and what the log holds
    at its seq now (None when the log is shorter)."""
    return {"reason": LOST, "seq": seen["seq"], "hash": seen["hash"], "at": seen["at"],
            "now": state.hash_at(seen["seq"])}


def unavailable(why: str) -> dict:
    return {"reason": UNAVAILABLE, "error": f"the daemon's memory of the heads it saw cannot be used: {why}"}


def _refused(error: Exception) -> StoreError:
    """The refusal of a write whose head the memory cannot hold, before anything of it is appended."""
    return StoreError(UNAVAILABLE, f"the daemon's memory of the heads it saw cannot be used: {error}; nothing was "
                                   "written, since the head of this write could not be noted; mend "
                                   "decision_heads.json in its state directory by hand")


def words(warning: dict) -> str:
    """A warning as a sentence, for the command line and a refusal."""
    if warning.get("reason") == UNAVAILABLE:
        return f"{warning['error']}, so whether this log's end was rewritten cannot be told"
    now = warning.get("now")
    found = f"it now holds {now} there" if now else "the log is shorter now"
    return (f"the daemon saw event {warning['seq']} of this log ({warning['hash']}) on {warning['at']}, and the log "
            f"no longer holds it ({found}): its end was rewritten, cut or replaced. Unless you moved it aside or cut "
            "it yourself, do not trust what follows it; once you have checked it, accept the log as it is now in the "
            "Decisions tab")


class Held:
    """The memory held for one write (``HeadBook.held``): called before the append with the head the write will
    produce (``Written``), it notes that head and answers the warning the write's answer carries, or refuses the write
    (memory_unavailable) when the note cannot be written; ``undo`` takes the note back when the append then fails;
    ``refuse_lost`` refuses a signed write before its append when the log, with the write, would no longer hold the
    head remembered for it."""

    def __init__(self, book: "HeadBook | None" = None, memory: dict | None = None, workspace: str | None = None,
                 directory: str | None = None):
        self.book, self.workspace, self.directory = book, workspace, directory
        self.memory = memory or {"heads": {}, "dirs": {}}
        self.before: dict | None = None  # the memory as it was before this write's note, while that note stands

    def __call__(self, written) -> dict | None:
        if self.book is None:
            return None
        before = _copy(self.memory)
        warning = self.book._note(self.memory, self.workspace, written, self.directory)
        if self.memory != before:
            self.before = before
        return warning

    def undo(self) -> None:
        """The note taken back, the memory written as it was before it, after an append that failed: the next read is
        then not warned of a head no write produced. When that write fails too the note stays, and the next read warns
        of a head the log never held, which the owner checks and accepts as after any cut: never the other way round."""
        if self.book is None or self.before is None:
            return
        with contextlib.suppress(Unavailable):
            self.book._write(self.before)
            self.memory.update(self.before)
            self.before = None

    def refuse_lost(self, written) -> None:
        """A signature vouches for the log up to its statement's head, so none is written onto a log that no longer
        holds the remembered head: a challenge given before an unrelated write and a cut back to its head would
        otherwise be taken, and the loss said only after the append."""
        seen = self.book._seen(self.memory, self.workspace, self.directory) if self.book is not None else None
        if seen is not None and not written.holds(seen):
            raise StoreError("head_warning", f"{words(lost(seen, written))}; nothing was written, since your "
                                             "signature would vouch for that log")


class HeadBook:
    """The heads the daemon saw, per directory and per workspace registry id."""

    def __init__(self, directory: Path | str, clock=time.time):
        self.directory = Path(directory)
        self.path = self.directory / FILE
        self.clock = clock
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _locked(self):
        """This process's lock and the file's, each waited for at most ``LOCK_SECONDS``: a holder that keeps
        them longer, or a lock file that is a link, makes the memory unavailable instead of a wait."""
        if not self._lock.acquire(timeout=LOCK_SECONDS):
            raise Unavailable("another reader of this daemon holds it")
        try:
            deadline = time.monotonic() + LOCK_SECONDS
            with contextlib.ExitStack() as held:
                while True:
                    try:
                        held.enter_context(file_lock(self.directory / (FILE + ".lock"), blocking=False))
                        break
                    except BlockingIOError:  # as safe_store's lock: no sleep past the deadline, no try after it
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            time.sleep(min(_POLL_SECONDS, remaining))
                        if time.monotonic() >= deadline:
                            raise Unavailable("another process holds its lock") from None
                    except OSError:
                        raise Unavailable("its lock file cannot be opened (is it a link?)") from None
                yield
        finally:
            self._lock.release()

    def _read(self) -> dict:
        """Every entry as the file keeps it, ``{heads, dirs}``; both empty while there is no file, and ``dirs`` empty
        for a file of the version before it. Unavailable when the file cannot be read: opened without following a link
        and without waiting, as a regular file of a bounded size, and parsed within a bound of nesting, so neither a
        link, a FIFO nor a deep file stalls or raises."""
        try:
            value = read_state_json(self.path, {"v": VERSION, "heads": {}, "dirs": {}}, limit=FILE_MAX_BYTES,
                                    depth=FILE_DEPTH)
        except StateFileError as error:
            raise Unavailable(f"its file cannot be read ({error})") from None
        except OSError:
            raise Unavailable("its file cannot be read") from None
        version = value.get("v") if isinstance(value, dict) else None
        heads = value.get("heads") if version in (VERSION, PATHS_ONLY) else None
        dirs = value.get("dirs") if version == VERSION else {}
        if not isinstance(heads, dict) or not isinstance(dirs, dict):
            raise Unavailable("its file is not one this version wrote")
        return {"heads": heads, "dirs": dirs}

    def _write(self, memory: dict) -> None:
        """Replace the file with ``memory``, never with one its next read would refuse: a file that would be larger
        than the bound reads take is not written, and the file stays as it was."""
        text = json.dumps({"v": VERSION, "heads": memory["heads"], "dirs": memory["dirs"]}, indent=2) + "\n"
        if len(text.encode("utf-8")) > FILE_MAX_BYTES:
            raise Unavailable(f"its file would be larger than {FILE_MAX_BYTES} bytes, which its reads refuse, so it "
                              "was kept as it was")
        try:
            atomic_private(self.path, text)
            self.path.chmod(0o600)
        except (OSError, ValueError):  # ValueError: atomic_private refuses to replace a link
            raise Unavailable("its file cannot be written") from None

    def _seen(self, memory: dict, workspace: str, directory: str | None) -> dict | None:
        """The head remembered for the directory with the mark ``directory`` at the workspace's path: its own entry,
        or its path's when that was noted of it or of a directory the memory cannot name, the more recently noted of
        the two (by ``n``). While it has no entry of its own, its path's, whatever directory was seen there: a
        directory the memory has not seen, at a path that had a head, is held to that head, so a log put back there
        from an older copy is never taken as a new start. Another directory's note at its path never holds a
        directory that has an entry of its own."""
        own = memory["dirs"].get(directory) if directory is not None else None
        path = memory["heads"].get(workspace)
        if own is not None and not _valid(own):
            raise Unavailable("its entry for this directory is not one this version wrote")
        if path is not None and not _valid(path, path=True):
            raise Unavailable("its entry for this workspace is not one this version wrote")
        if own is None:
            return path
        if path is None or path.get("dir", directory) != directory:
            return own
        return max((own, path), key=_order)

    def check(self, workspace: str | None, state, *, note: bool = True, reread=None,
              directory: str | None = None) -> dict | None:
        """The warning for the workspace's log as ``state`` holds it (a fold, or the head a write produced):
        the head this installation saw before when the log no longer holds it, or why the memory cannot be
        used; else None, after keeping the log's head when it is newer, or when the directory has no entry of its
        own yet (unless ``note`` is false, as for the command line, which only reads). ``reread`` folds the log
        again: a reader whose fold a write overtook checks once more before it warns. ``directory`` is the mark of
        the directory the log was read in (``_seen``)."""
        if not workspace:
            return None
        found = self._check(workspace, state, note, directory)
        if found is not None and found["reason"] == LOST and reread is not None:
            fresh = reread()
            if fresh is not state:
                found = self._check(workspace, fresh, note, directory)
        return found

    def _check(self, workspace: str, state, note: bool, directory: str | None) -> dict | None:
        try:
            with self._locked():
                memory = self._read()
                seen = self._seen(memory, workspace, directory)
                if seen is not None and not state.holds(seen):
                    return lost(seen, state)
                head = state.head
                if not note:
                    return None
                first = directory is not None and directory not in memory["dirs"]
                if seen is None or head["seq"] > seen["seq"] or first:
                    entry = _entry(head, v.iso(self.clock()), memory)  # newer, or the directory's first of its own
                elif directory is None:
                    return None
                else:  # the head it is held to, as the directory's and its path's, which names who was read there
                    entry = _plain(seen)
                if _put(memory, workspace, directory, entry):
                    self._write(memory)
                return None
        except Unavailable as error:
            return unavailable(str(error))

    @contextlib.contextmanager
    def held(self, workspace: str | None, *, directory: str | None = None):
        """The memory held for one write: its lock taken before the append, inside the log's lock, and held through
        the note and the append. StoreError memory_unavailable when it cannot be taken within ``LOCK_SECONDS`` or
        the file cannot be read, so the write is refused and nothing stands that the memory does not hold; otherwise
        it yields what notes, before the append, the head the write will produce (``Written``) and answers its
        warning, if any, takes that note back after an append that failed, and refuses a signed write that the log
        no longer holding the remembered head would take (``Held``)."""
        if not workspace:
            yield Held()
            return
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(self._locked())
                memory = self._read()
                self._seen(memory, workspace, directory)
            except Unavailable as error:
                raise _refused(error) from None
            yield Held(self, memory, workspace, directory)

    def _note(self, memory: dict, workspace: str, written, directory: str | None) -> dict | None:
        """The head a write will produce, noted before its append under the lock ``held`` keeps; the warning when the
        log, with the write, no longer holds the remembered head, which then stays as it is. A note that cannot be
        written refuses the write (StoreError memory_unavailable), with the file put back as it was when it was
        replaced before the failure (its directory's sync failed, say), so no write stands that the memory does not
        hold and a refused one leaves no head behind."""
        try:
            seen = self._seen(memory, workspace, directory)
        except Unavailable as error:
            raise _refused(error) from None
        if seen is not None and not written.holds(seen):
            return lost(seen, written)
        if seen is not None and seen["seq"] >= written.head["seq"]:
            return None
        before = _copy(memory)
        _put(memory, workspace, directory, _entry(written.head, v.iso(self.clock()), memory))
        try:
            self._write(memory)
        except Unavailable as error:
            memory.update(before)
            with contextlib.suppress(Unavailable):
                self._write(before)
            raise _refused(error) from None
        return None

    def accept(self, workspace: str, seen: dict, state, *, directory: str | None = None, reread=None) -> dict:
        """The owner accepts the log as it is now: the head remembered for the directory at the workspace's path,
        which must still be ``seen``, is replaced by the log's head, as the directory's and its path's. Refused while
        the memory cannot be used. ``reread`` folds the log again under the memory's lock, which every write of a
        registered workspace holds through its append: a log whose head is no longer ``state``'s is refused
        (content_changed), so an acceptance of a log that was not there, which no log lock can hold, never takes in
        a write that created it meanwhile."""
        try:
            with self._locked():
                memory = self._read()
                current = self._seen(memory, workspace, directory)
                if current is None or {name: current[name] for name in ("seq", "hash")} != seen:
                    raise StoreError("content_changed", "the remembered head is not the one the page showed; nothing "
                                                        "was changed")
                if reread is not None and dict(reread().head) != dict(state.head):
                    raise StoreError("content_changed", "the log changed after the page showed it; nothing was "
                                                        "changed")
                entry = _entry(state.head, v.iso(self.clock()), memory)
                _put(memory, workspace, directory, entry)
                self._write(memory)
                return dict(entry)
        except Unavailable as error:
            raise StoreError(UNAVAILABLE, f"the daemon's memory of the heads it saw cannot be used: {error}; mend "
                                          "decision_heads.json in its state directory by hand") from None

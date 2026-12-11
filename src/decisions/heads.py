"""The newest head the daemon has seen of each workspace's decision log, so that a rewritten tail is seen.

A rewritten and re-linked tail verifies on its own: its hashes agree again. What the log no longer
holds is a head a reader noted earlier. ``decision_heads.json`` in the service directory
(``src/daemon/state.py``), never in a workspace, keeps for each workspace's registry id the newest
``{seq, hash, at, n}`` the daemon has seen or written, ``n`` numbering the notes in the order they were
written: the Decisions tab's reads note the head they read
(decision_view, a read-only tool, and the command line's verify and export read the memory without
changing it), and every write notes the head it produced while its writer still holds the log's
lock, so a tail cut between a write and the next read is seen too. A read of a log that still holds
the remembered head moves it forward to the log's head now; a read of a log that no longer holds it
(another hash at that seq, or fewer events) keeps it and answers a warning instead (``head_lost``),
until the log holds it again or the owner accepts the log as it is now (``accept``, the tab's
**Accept the current log**, which a touch of the passkey signs once one is enrolled). A workspace
registered again under another path keeps its earlier ids in the registry's lineage, and that
registration gives its new id an entry of its own (``adopt``): a copy of the most recently noted entry,
by ``n``, of the ids the lineage ties to its directory then, so a tail its log lost before the move is
seen at the first read at the new path, and an acceptance or a note under its old path's id, which
another directory at that path may make, changes nothing it is held to. While it has no entry (the
memory could not be used at that registration), it is held to the newest entry of its earlier ids, and
its first read that finds its log still holding that head gives it its own.

A memory that cannot be used is never silent: when its lock cannot be taken within ``LOCK_SECONDS``
(another process holds it, or it is a link), or the file cannot be read or written (a link, a FIFO,
another kind of file, one too large or nested too deep, one that does not parse), every check answers
a warning that says so (``memory_unavailable``), and no route waits on it any longer. A write holds the
memory's lock from before its append, inside the log's lock, through the append and the note
(``held``): when the lock cannot be taken in time or the file cannot be read, the write is refused
with ``memory_unavailable`` and nothing is appended, so no write stands that the memory did not see.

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
VERSION = 1
# The longest a read or a write waits for the memory's lock before it answers that the memory is unavailable.
LOCK_SECONDS = 0.25
_POLL_SECONDS = 0.02
LOST = "head_lost"
UNAVAILABLE = "memory_unavailable"
# The file's bounds: one small entry per workspace, three levels of objects.
FILE_MAX_BYTES = 1024 * 1024
FILE_DEPTH = 4


class Unavailable(Exception):
    """The memory cannot be used now: its sentence says why."""


def _whole(value: object, low: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def _valid(entry: object) -> bool:
    """An entry as this version writes it, ``{seq, hash, at, n}``, or as the versions before ``n`` wrote it."""
    return (isinstance(entry, dict) and set(entry) - {"n"} == {"seq", "hash", "at"} and _whole(entry["seq"], 0)
            and isinstance(entry["hash"], str) and v.is_stamp(entry["at"]) and _whole(entry.get("n", 1), 1))


def _entry(head: dict, at: str, heads: dict) -> dict:
    """The entry a note or an acceptance writes: the head, the time, and ``n``, one more than every ``n`` the file
    holds, which orders the notes and acceptances where their times, whole seconds, are the same."""
    numbers = [entry["n"] for entry in heads.values() if _valid(entry) and "n" in entry]
    return {"seq": head["seq"], "hash": head["hash"], "at": at, "n": max(numbers, default=0) + 1}


def _order(entry: dict) -> tuple:
    """The order in which entries were noted: by ``n``, which an entry of a version before it lacks and every later
    note has; between two such older entries, by their time, then the longer head, the cautious reading."""
    return (entry.get("n", 0), entry["at"], entry["seq"])


def lost(seen: dict, state) -> dict:
    """The warning for a log that no longer holds the head the daemon saw: that head, and what the log holds
    at its seq now (None when the log is shorter)."""
    return {"reason": LOST, "seq": seen["seq"], "hash": seen["hash"], "at": seen["at"],
            "now": state.hash_at(seen["seq"])}


def unavailable(why: str) -> dict:
    return {"reason": UNAVAILABLE, "error": f"the daemon's memory of the heads it saw cannot be used: {why}"}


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
    """The memory held for one write (``HeadBook.held``): called with the head the write produced (``Written``), it
    notes that head and answers its warning; ``refuse_lost`` refuses a signed write before its append when the log,
    with the write, would no longer hold the head remembered for it."""

    def __init__(self, book: "HeadBook | None" = None, heads: dict | None = None, workspace: str | None = None,
                 earlier: tuple[str, ...] = ()):
        self.book, self.heads, self.workspace, self.earlier = book, heads or {}, workspace, tuple(earlier)

    def __call__(self, written) -> dict | None:
        return None if self.book is None else self.book._note(self.heads, self.workspace, written, self.earlier)

    def refuse_lost(self, written) -> None:
        """A signature vouches for the log up to its statement's head, so none is written onto a log that no longer
        holds the remembered head: a challenge given before an unrelated write and a cut back to its head would
        otherwise be taken, and the loss said only after the append."""
        seen = self.book._seen(self.heads, self.workspace, self.earlier) if self.book is not None else None
        if seen is not None and not written.holds(seen):
            raise StoreError("head_warning", f"{words(lost(seen, written))}; nothing was written, since your "
                                             "signature would vouch for that log")


class HeadBook:
    """The heads the daemon saw, per workspace registry id."""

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
        """Every workspace's entry as the file keeps it; {} while there is no file. Unavailable when the file
        cannot be read: opened without following a link and without waiting, as a regular file of a bounded size,
        and parsed within a bound of nesting, so neither a link, a FIFO nor a deep file stalls or raises."""
        try:
            value = read_state_json(self.path, {"v": VERSION, "heads": {}}, limit=FILE_MAX_BYTES, depth=FILE_DEPTH)
        except StateFileError as error:
            raise Unavailable(f"its file cannot be read ({error})") from None
        except OSError:
            raise Unavailable("its file cannot be read") from None
        heads = value.get("heads") if isinstance(value, dict) and value.get("v") == VERSION else None
        if not isinstance(heads, dict):
            raise Unavailable("its file is not one this version wrote")
        return heads

    def _write(self, heads: dict) -> None:
        """Replace the file with ``heads``, never with one its next read would refuse: a file that would be larger than
        the bound reads take is not written, and the file stays as it was."""
        text = json.dumps({"v": VERSION, "heads": heads}, indent=2) + "\n"
        if len(text.encode("utf-8")) > FILE_MAX_BYTES:
            raise Unavailable(f"its file would be larger than {FILE_MAX_BYTES} bytes, which its reads refuse, so it "
                              "was kept as it was")
        try:
            atomic_private(self.path, text)
            self.path.chmod(0o600)
        except (OSError, ValueError):  # ValueError: atomic_private refuses to replace a link
            raise Unavailable("its file cannot be written") from None

    def _seen(self, heads: dict, workspace: str, earlier: tuple[str, ...] = ()) -> dict | None:
        """The head remembered for the workspace: its own entry, or, while it has none, the most recently noted of
        the entries of its earlier registry ids, which the registry's lineage ties to the same directory registered
        again under another path. So a moved checkout's first read at its new path is held to the head its log was
        seen at before the move, never taken as a new start; an unrelated checkout, a copy, has no such ids. Its
        registration gives it an entry of its own (``adopt``), so this fallback holds only while that could not."""
        for identity in (workspace, *earlier):
            entry = heads.get(identity)
            if entry is not None and not _valid(entry):
                raise Unavailable("its entry for this workspace is not one this version wrote")
        if heads.get(workspace) is not None:
            return heads[workspace]
        found = [heads[identity] for identity in earlier if heads.get(identity) is not None]
        return max(found, key=_order) if found else None

    def check(self, workspace: str | None, state, *, note: bool = True, reread=None,
              earlier: tuple[str, ...] = ()) -> dict | None:
        """The warning for the workspace's log as ``state`` holds it (a fold, or the head a write produced):
        the head this installation saw before when the log no longer holds it, or why the memory cannot be
        used; else None, after keeping the log's head when it is newer, or when the workspace has no entry of its
        own yet (unless ``note`` is false, as for the command line, which only reads). ``reread`` folds the log
        again: a reader whose fold a write overtook checks once more before it warns. ``earlier`` are the
        workspace's earlier registry ids (``_seen``)."""
        if not workspace:
            return None
        found = self._check(workspace, state, note, earlier)
        if found is not None and found["reason"] == LOST and reread is not None:
            fresh = reread()
            if fresh is not state:
                found = self._check(workspace, fresh, note, earlier)
        return found

    def _check(self, workspace: str, state, note: bool, earlier: tuple[str, ...] = ()) -> dict | None:
        try:
            with self._locked():
                heads = self._read()
                seen = self._seen(heads, workspace, earlier)
                if seen is not None and not state.holds(seen):
                    return lost(seen, state)
                head = state.head
                # A head held by a workspace's earlier ids is noted as its own even when the log has not moved past it.
                if not note or (heads.get(workspace) is not None and seen["seq"] >= head["seq"]):
                    return None
                heads[workspace] = _entry(head, v.iso(self.clock()), heads)
                self._write(heads)
                return None
        except Unavailable as error:
            return unavailable(str(error))

    def adopt(self, workspace: str, earlier: tuple[str, ...]) -> dict | None:
        """The entry a checkout registered again under another path takes at that registration (the registry's
        ``register``): while the workspace has no entry of its own, a copy of the most recently noted entry of
        ``earlier``, the ids the lineage ties to its directory then, with its time and an ``n`` of its own, under the
        memory's lock. From then on what it is held to no longer follows theirs, which another directory at such a
        path may note or accept. Returns the entry written, or None when there is nothing to copy or it has an entry
        already; Unavailable when the memory cannot be used."""
        with self._locked():
            heads = self._read()
            seen = self._seen(heads, workspace, tuple(earlier))
            if seen is None or heads.get(workspace) is not None:
                return None
            heads[workspace] = _entry(seen, seen["at"], heads)
            self._write(heads)
            return dict(heads[workspace])

    @contextlib.contextmanager
    def held(self, workspace: str | None, earlier: tuple[str, ...] = ()):
        """The memory held for one write: its lock taken before the append, inside the log's lock, and held through
        the append and the note. StoreError memory_unavailable when it cannot be taken within ``LOCK_SECONDS`` or
        the file cannot be read, so the write is refused and nothing stands that the memory did not see; otherwise
        it yields what notes the head the write produced (``Written``) and answers its warning, if any, and refuses
        a signed write that the log no longer holding the remembered head would take (``Held``)."""
        if not workspace:
            yield Held()
            return
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(self._locked())
                heads = self._read()
                self._seen(heads, workspace, earlier)
            except Unavailable as error:
                raise StoreError(UNAVAILABLE, f"the daemon's memory of the heads it saw cannot be used: {error}; "
                                              "nothing was written, since the head of this write could not be noted; "
                                              "mend decision_heads.json in its state directory by hand") from None
            yield Held(self, heads, workspace, earlier)

    def _note(self, heads: dict, workspace: str, written, earlier: tuple[str, ...] = ()) -> dict | None:
        """The head a write produced, noted under the lock ``held`` keeps; a warning when the log no longer holds the
        remembered head, or when the file cannot be written now."""
        try:
            seen = self._seen(heads, workspace, earlier)
        except Unavailable as error:
            return unavailable(str(error))
        if seen is not None and not written.holds(seen):
            return lost(seen, written)
        if seen is not None and seen["seq"] >= written.head["seq"]:
            return None
        heads[workspace] = _entry(written.head, v.iso(self.clock()), heads)
        try:
            self._write(heads)
        except Unavailable as error:
            return unavailable(str(error))
        return None

    def accept(self, workspace: str, seen: dict, state, earlier: tuple[str, ...] = (), reread=None) -> dict:
        """The owner accepts the log as it is now: the head remembered for the workspace, which must still be
        ``seen``, is replaced by the log's head. Refused while the memory cannot be used. ``reread`` folds the log
        again under the memory's lock, which every write of a registered workspace holds through its append: a log
        whose head is no longer ``state``'s is refused (content_changed), so an acceptance of a log that was not
        there, which no log lock can hold, never takes in a write that created it meanwhile."""
        try:
            with self._locked():
                heads = self._read()
                current = self._seen(heads, workspace, earlier)
                if current is None or {name: current[name] for name in ("seq", "hash")} != seen:
                    raise StoreError("content_changed", "the remembered head is not the one the page showed; nothing "
                                                        "was changed")
                if reread is not None and dict(reread().head) != dict(state.head):
                    raise StoreError("content_changed", "the log changed after the page showed it; nothing was "
                                                        "changed")
                heads[workspace] = _entry(state.head, v.iso(self.clock()), heads)
                self._write(heads)
                return dict(heads[workspace])
        except Unavailable as error:
            raise StoreError(UNAVAILABLE, f"the daemon's memory of the heads it saw cannot be used: {error}; mend "
                                          "decision_heads.json in its state directory by hand") from None

"""Append-only per-workspace storage of the decision queue, as a tamper-evident hash chain.

One JSON line per event in ``<workspace>/data/decisions/decisions.jsonl`` (directory 0700, file 0600,
a ``.gitignore`` holding ``*`` beside it), written only through ``src.safe_store`` while the writer
holds an exclusive lock on the file, and never rewritten or deleted. A line is a header that can be
shared, chained to the header before it, and a private body with a fresh salt that the header commits
to (``chain.py``, docs/decisions-spec/0000-core.md). The state is not stored: it is folded from the
verified events on every read, through ``FoldCache`` when nothing changed.

The operations of one call are checked in order against the state the earlier ones leave and are
written together in one append, under the lock, or the call is refused and nothing is written. A log
whose chain does not verify takes no new event (``chain_broken``); the first write into an empty log
opens it with the ``spec`` event of the core, the first write that relies on another addendum adds
its ``spec`` event, the first signature of a passkey in this log adds its ``signer`` event, and the
first signature at an origin the log has not recorded for that passkey adds the ``origin`` event that
the passkey signed when the origin was added, all in the same append. Before appending, the new lines
are checked as a reader will check them.

A store reads with ``trust``, what its reader knows beyond the log (``trust.py``): which passkey is
enrolled and which workspace the log belongs to. It decides which events an export shares and what
``signer_enrolled`` says, never the folded state. A writer waits for the file's lock at most
``LOCK_SECONDS`` and then refuses with ``store_busy``.
"""
from __future__ import annotations

from collections import OrderedDict
import contextlib
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from src import safe_store
from src.decisions import chain
from src.decisions import fold as decisions_fold
from src.decisions import spec
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import LINE_DEPTH, TooDeep, canonical, commitment, digest, loads, nesting, new_salt
from src.decisions.fold import Decision, Folded
from src.decisions.trust import UNKNOWN, Trust

DIRECTORY = ("data", "decisions")
STORE_FILE = "decisions.jsonl"
# Above this size the store refuses new events with store_full instead of growing without bound.
MAX_STORE_BYTES = 8 * 1024 * 1024
ORIGINS = ("agent", "ui")
# How long a writer waits for the log's lock, which another process may hold, before store_busy.
LOCK_SECONDS = 10.0
# The part of an item's header hash its --include-unvouched token names: 128 bits, as the list prints it.
_TOKEN_HASH = re.compile(f"[0-9a-f]{{{decisions_fold.ACCEPT_HEX}}}")


class Unvouched(v.DecisionError):
    """An export that would share what no reveal or publish of the enrolled passkey vouches for
    (``fold.unvouched``) and that the person did not accept by its seq and header hash; ``items`` lists it."""

    def __init__(self, items: list[dict]):
        tokens = ",".join(dict.fromkeys(item["accept"] for item in items))
        super().__init__("unvouched", f"the export would share {len(items)} item{'s' if len(items) != 1 else ''} "
                                      "the owner did not open; check them with verify, then pass --include-unvouched "
                                      f"{tokens} to share them anyway")
        self.items = items


@dataclass
class Written:
    """The chain as one write left it, under its writer's lock: what the daemon's memory of heads notes."""

    head: dict
    hashes: list

    def holds(self, head: dict) -> bool:
        seq = head.get("seq")
        return isinstance(seq, int) and 0 <= seq < len(self.hashes) and self.hashes[seq] == head.get("hash")

    def hash_at(self, seq: int) -> str | None:
        return self.hashes[seq] if 0 <= seq < len(self.hashes) else None


@dataclass
class Signed:
    """A passkey's signature over a statement, already checked by the route that received it: the
    public material for the headers, the statement and each decision's item for the bodies, the signer
    for the log's signer event (with the ``origin`` it was enrolled at), the origin this assertion was
    made at, and, when that origin was added later, the signed statement that added it."""

    signature: dict
    statement: dict
    items: dict[str, dict]
    signer: dict
    origin: str = ""
    origin_proof: dict | None = None  # {origin, statement, signature}


def parse_lines(raw: bytes, *, tail_complete: bool) -> list:
    """Every line of ``raw`` that parses as JSON, in order, read alike by every reader: a line is UTF-8,
    then its nesting is counted outside its strings (one deeper than 32 levels is kept as
    ``canonical.TooDeep``, which the chain fails as not canonical), then it is parsed by RFC 8259 (no NaN
    or Infinity). An empty line, or one that is not UTF-8 or does not parse, is a write that was torn and
    is skipped. What follows the last newline is a line still being written, unless ``tail_complete``
    says no writer is at work (the writer's own lock)."""
    if len(raw) > MAX_STORE_BYTES:
        raise safe_store.UnsafeStore(f"the decision log is larger than {MAX_STORE_BYTES} bytes; archive it by hand")
    chunks = raw.split(b"\n")
    tail = chunks.pop()
    if tail and tail_complete:
        chunks.append(tail)
    records = []
    for chunk in chunks:
        if not chunk.strip(b" \t\r"):
            continue
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError:
            continue
        depth = nesting(text)
        if depth > LINE_DEPTH:
            records.append(TooDeep(depth))
            continue
        try:
            records.append(loads(text))
        except ValueError:
            continue
    return records


def unterminated(raw: bytes) -> bool:
    """Whether the file ends with a record that lost only its newline: text after the last newline that parses as a
    line does, which an ordinary reader takes for a line still being written and the writer, under its lock, reads."""
    tail = raw[raw.rfind(b"\n") + 1:]
    return bool(tail.strip(b" \t\r")) and bool(parse_lines(tail, tail_complete=True))


class FoldCache:
    """Each store's folded state for each trust it is read with, kept while its file's stamp (device,
    inode, size, modification and change time, and the SHA-256 of its bytes) stays the same, so a read of
    an unchanged queue costs one stat, one read of the file (at most the store's cap) and one hash instead
    of a fold. The digest is what no timestamp gives on every platform: an edit in place that keeps the size
    and falls within one tick of a file system's timestamps, or puts them back, or a change time that is the
    creation time (Windows), leaves every field of the stat as it was, while its bytes change. A fold is
    always of the bytes its stamp hashed. The values are shared between threads and only read; the writers
    fold their own copy under the lock."""

    def __init__(self, limit: int = 32):
        self.limit = limit
        self._entries: OrderedDict[tuple, tuple[tuple, Folded]] = OrderedDict()
        self._lock = threading.Lock()

    def state(self, store: "DecisionStore") -> Folded:
        stamp = store.stamp()
        if stamp is None:
            return Folded(trust=store.trust)
        raw = store.raw()
        stamp = (*stamp, hashlib.sha256(raw).digest())
        key = (str(store.root), store.trust)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] == stamp:
                self._entries.move_to_end(key)
                return entry[1]
        records = parse_lines(raw, tail_complete=False)
        folded = decisions_fold.fold(records, trust=store.trust)  # a write meanwhile folds again next read
        with self._lock:
            self._entries[key] = (stamp, folded)
            self._entries.move_to_end(key)
            while len(self._entries) > self.limit:
                self._entries.popitem(last=False)
        return folded


CACHE = FoldCache()


class DecisionStore:
    """The decision queue of one workspace."""

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time,
                 cache: FoldCache | None = CACHE, trust: Trust = UNKNOWN):
        self.root = Path(root)
        self.directory = self.root.joinpath(*DIRECTORY)
        self.path = self.directory / STORE_FILE
        self.clock = clock
        self.cache = cache
        self.trust = trust

    # --- reading -------------------------------------------------------------------------------

    def _directory(self, *, create: bool, private: bool):
        """The log's directory, opened from the workspace root this store is held to (``_bound``)."""
        return safe_store.store_directory(self.root, DIRECTORY, create=create, private=private, check=self._bound)

    def _bound(self, root: int | Path) -> None:
        """Refuses (content_changed), before anything in it is read or made, a workspace root other than the directory
        whose mark ``trust`` was read with: ``root`` is the root a read or a write opened, its descriptor on POSIX,
        from which every file it reads or writes is then opened, so the fold, the head noted of it and the earlier ids
        its statements are held to describe one directory, whatever stands at the path before or after. Windows opens
        by path: there ``root`` is the path, compared before anything is opened, and ``_still`` compares again once the
        log is open. A root that is gone or no directory has no mark and is refused too. A trust without a mark holds
        nothing."""
        if self.trust.directory is None:
            return
        from src.daemon import workspaces  # looked up at each call: the registry's own mark, as it reads it
        if workspaces.directory_mark(root) != self.trust.directory:
            raise directory_changed()

    def _still(self, handle=None, info: os.stat_result | None = None) -> None:
        """Where the log is opened by path (Windows, or a host without descriptor-relative opens), what was opened (the
        open log ``handle``, or ``info``, the stat a look by path gave, or neither when nothing was there) is held to the
        bound directory once more before it is used: the directory at the path still has the trust's mark, and the log
        the path names now is that same file, or still nothing. A directory put at the path after ``_bound``'s check is
        refused (content_changed) whether it is still there or was swapped back. Called after every path-based step of
        the read or the write, the lock included, and before a byte is read or written. Where every open is relative to
        the checked root's descriptor (POSIX) there is nothing to compare. Comparisons by path cannot rule out a
        process that swaps directories at the path back and forth, each swap timed between two of them."""
        if self.trust.directory is None or safe_store.ANCHORED:
            return
        found = os.fstat(handle.fileno()) if handle is not None else info
        self._bound(self.root)
        try:
            now = os.lstat(self.path)
        except (FileNotFoundError, NotADirectoryError):
            now = None
        if (now is None) != (found is None) or (found is not None and not os.path.samestat(found, now)):
            raise directory_changed()

    def raw(self) -> bytes:
        """The file's bytes; empty while there is none."""
        with self._directory(create=False, private=False) as directory:
            if directory is None:
                self._still()
                return b""
            with safe_store.store_file(directory, STORE_FILE, os.O_RDONLY, "rb", private=False) as handle:
                self._still(handle)
                return b"" if handle is None else handle.read(MAX_STORE_BYTES + 1)

    def read(self) -> list:
        """Every complete record of the file that parses as JSON, in order; [] while there is no file."""
        return parse_lines(self.raw(), tail_complete=False)

    def stamp(self) -> tuple[int, int, int, int, int] | None:
        """Device, inode, size, modification and change time of the file itself, never what a link
        names; None when there is none. The writers only append, so every write changes the size."""
        with self._directory(create=False, private=False) as directory:
            if directory is None:
                self._still()
                return None
            try:
                if isinstance(directory, int):
                    info = os.stat(STORE_FILE, dir_fd=directory, follow_symlinks=False)
                else:
                    info = os.lstat(Path(directory) / STORE_FILE)
            except FileNotFoundError:
                info = None
            self._still(info=info)
            return None if info is None else (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                                              info.st_ctime_ns)

    def state(self) -> Folded:
        """The folded queue. Through the cache it is shared: read it, never change it."""
        if self.cache is None:
            return decisions_fold.fold(self.read(), trust=self.trust)
        return self.cache.state(self)

    def decisions(self) -> dict[str, Decision]:
        return self.state().decisions

    def get(self, key: object) -> Decision | None:
        return self.state().get(v.key("key", key))

    def export(self, *, include_unvouched=(), guard: Callable[[Folded], None] | None = None) -> list[dict]:
        """The shareable projection: every header, and the body and salt of the events the fold shares
        (``Folded.shared``): the log's own spec, signer and origin events of writes that applied, and the
        applied events of the open decisions that a reveal or a publish signed by the enrolled passkey shares.
        A log whose chain does not verify, or that holds a critical event of the log this version cannot
        read, is not exported; nor is one that would share what the owner did not open
        (``fold.unvouched``), unless ``include_unvouched`` names every item of that list as ``(seq, the first 32
        hexadecimal characters of its header hash)``, the token the list prints, which binds 128 bits of the hash
        (``fold.ACCEPT_HEX``): the person accepts each item as it stood when the list was read, never all at once, a
        token of another form is refused (invalid_request) and an item that changed since too (content_changed).
        ``guard`` may refuse the folded log before anything is written (the command line's check of the daemon's
        remembered head)."""
        state = decisions_fold.fold(self.read(), keep_events=True, trust=self.trust)
        if not state.ok:
            raise v.refuse("chain_broken", f"the decision log fails its check at event {state.integrity['seq']}: "
                                           f"{state.integrity['reason']}")
        if guard is not None:
            guard(state)
        if state.needs_newer_reader:
            raise v.refuse("needs_newer_reader", "the decision log holds a critical event of a specification addendum "
                                                 "this version does not know; export it with a newer version")
        found = decisions_fold.unvouched(state)
        if not all(isinstance(header, str) and _TOKEN_HASH.fullmatch(header) for _, header in include_unvouched):
            raise v.refuse("invalid_request", f"--include-unvouched names each item by its seq and the first "
                                              f"{decisions_fold.ACCEPT_HEX} hexadecimal characters of its header hash, "
                                              "as the list prints it")
        accepted = {seq: header for seq, header in include_unvouched}
        stray = sorted(set(accepted) - {item["seq"] for item in found})
        if stray:
            raise v.refuse("invalid_request", f"--include-unvouched names seq {', '.join(map(str, stray))}, which "
                                              "the list of what the owner did not open does not hold")
        changed = sorted({item["seq"] for item in found
                          if item["seq"] in accepted and item["accept"] != f"{item['seq']}:{accepted[item['seq']]}"})
        if changed:
            raise v.refuse("content_changed", f"--include-unvouched names seq {', '.join(map(str, changed))} with "
                                              "another header hash than the event there has now: it is not what the "
                                              "list showed, so nothing was written; read the list again")
        missing = [item for item in found if item["seq"] not in accepted]
        if missing:
            raise Unvouched(missing)
        lines = []
        for event in state.events:
            line = {"header": event.header}
            if state.shared(event):
                line.update(body=event.body, salt=event.salt)
            lines.append(line)
        return lines

    # --- writing -------------------------------------------------------------------------------

    def _locked(self, handle):
        """The file's exclusive lock, waited for at most ``LOCK_SECONDS``: a process that holds it
        longer gets store_busy, never a writer stuck behind it."""
        return safe_store.exclusive(handle, self.path, timeout=LOCK_SECONDS)

    @contextlib.contextmanager
    def _writing(self):
        """The open file under its exclusive lock, the state it held when the lock was taken, the
        verifier that checked it, ready to check what comes next, and whether the file ends with a
        record that lost only its newline."""
        with self._directory(create=True, private=True) as directory, \
                safe_store.store_file(directory, STORE_FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND, "r+b",
                                      private=True) as handle, \
                self._locked(handle):
            self._still(handle)
            if not os.fstat(handle.fileno()).st_size:
                self._synchronize_names(directory)
            handle.seek(0)
            raw = handle.read(MAX_STORE_BYTES + 1)
            verifier = chain.Verifier(trust=self.trust)
            state = decisions_fold.fold(parse_lines(raw, tail_complete=True), verifier=verifier)
            yield handle, state, verifier, unterminated(raw)

    @contextlib.contextmanager
    def holding(self):
        """The log's state, folded as a reader folds it, while the writer's lock is held, so no write lands before the
        caller is done: what a change of the daemon's own state decided on the log as it is (an acceptance of its head)
        runs under. A log that is not there gives its empty state, with nothing locked or created."""
        with self._directory(create=False, private=False) as directory:
            if directory is None:
                self._still()
                yield Folded(trust=self.trust)
                return
            with safe_store.store_file(directory, STORE_FILE, os.O_RDONLY, "rb", private=False) as handle:
                if handle is None:
                    self._still()
                    yield Folded(trust=self.trust)
                    return
                with self._locked(handle):
                    self._still(handle)
                    handle.seek(0)
                    yield decisions_fold.fold(parse_lines(handle.read(MAX_STORE_BYTES + 1), tail_complete=False),
                                              trust=self.trust)

    def apply(self, ops: object, *, origin: str, max_ops: int = v.MAX_OPS, signed: Signed | None = None,
              signature_required: bool = False, memory: Callable[[], Any] | None = None) -> dict:
        """Apply the operations of one call together, or none of them.

        ``origin`` is ``agent`` for decision_update and the import command, ``ui`` for the web UI;
        each takes only its own operations. A ``revision`` an operation names is the decision's
        revision as the caller read it, before this call. An ask that changes nothing writes nothing
        and answers ``unchanged``. The user's answers, outcomes, openings, publishes, comments and
        reopenings of a signed answer carry ``signed`` when a passkey signed them; one without it is
        refused with signature_required when ``signature_required`` says a passkey is enrolled, or when
        the log holds a signer event already. ``memory`` gives the daemon's memory of heads held for this
        write (``heads.HeadBook.held``): it is entered before the append, while the writer holds the log's
        lock, and refuses the write (memory_unavailable) when it cannot be held, so the write is never
        appended unseen; a signed write it also refuses there (head_warning) when the log no longer holds
        the remembered head; held, it notes the head the write will produce before the append (``_append``),
        refusing the write when that note cannot be written, and what it answers, the warning that the log
        no longer holds the remembered head, comes back as ``head_warning``, beside ``chain_head``.
        """
        if origin not in ORIGINS:
            raise ValueError(origin)
        if not isinstance(ops, list) or not 1 <= len(ops) <= max_ops:
            raise v.refuse("invalid_request", f"ops is a list of 1 to {max_ops} operations")
        parsed = [v.parse_op(op, f"ops[{index}]", origin) for index, op in enumerate(ops)]
        if signed is not None and origin != "ui":
            raise ValueError("only the web UI's operations are signed")
        with self._writing() as (handle, state, verifier, torn_newline):
            if not state.ok:
                raise v.refuse("chain_broken", f"the decision log fails its check at event {state.integrity['seq']} "
                                               f"({state.integrity['reason']}); nothing is written until it is "
                                               "recovered by hand")
            if state.needs_newer_reader:
                raise v.refuse("needs_newer_reader", "the decision log holds a critical event of a specification "
                                                     "addendum this version does not know")
            now = int(self.clock())
            writer = _Writer(state, now, signed)
            required = signature_required or bool(state.signers)
            results = []
            for op in parsed:
                results.append(writer.plan(op, signature_required=required))
            if not writer.events:
                if not torn_newline:
                    return {"status": "unchanged", "results": results}
                # The log's last record lost only its newline: this writer reads it, its lock saying that no writer is
                # at work, and an ordinary reader does not. A call that finds nothing to change finishes it, as any
                # write's separator would, so the retry of an ask that stood is read; nothing is appended twice, and a
                # record that failed its check was refused above. The newline is the one byte appended.
                with memory() if memory is not None else contextlib.nullcontext(None) as note:
                    warning = self._append(handle, b"", Written(dict(verifier.head), list(verifier.hashes)), note,
                                           grows=1)
                result = {"status": "unchanged", "results": results}
                if warning is not None:
                    result["head_warning"] = warning
                return result
            lines = writer.lines(state.head)
            for line in lines:
                try:
                    verifier.check(line)
                except chain.Failure as failure:  # never written: a reader would stop at it
                    # A statement the log no longer matches (an event of its decision since the head it names):
                    # the decision changed after the page showed it.
                    code = "content_changed" if failure.reason == "statement_mismatch" else "invalid_request"
                    raise v.refuse(code, f"the log would not verify this write ({failure.reason})") from None
            data = b"".join(canonical(line) + b"\n" for line in lines)
            written = Written(dict(verifier.head), list(verifier.hashes))  # the chain with this write, checked above
            with memory() if memory is not None else contextlib.nullcontext(None) as note:
                if signed is not None and note is not None:
                    # Checked under the log's lock, before the append: a signed write is never taken onto a log that
                    # no longer holds the head the daemon remembers, which would then be said only after the fact.
                    note.refuse_lost(written)
                warning = self._append(handle, data, written, note, grows=len(data))
        result = {"status": "applied", "results": results, "chain_head": written.head}
        if warning is not None:
            result["head_warning"] = warning
        return result

    def _synchronize_names(self, directory: int | Path) -> None:
        """Before a first write is answered, the names it depends on, which this open may have just made: the log's in
        its directory, and each directory's in its parent up to the workspace root, or a crash could take the whole
        log and the write with it. Run again while the log is empty, so a first write after an interrupted one
        synchronizes them too. Windows has no directory descriptor to synchronize."""
        if not isinstance(directory, int):
            return
        synchronize(directory)
        for depth in range(len(DIRECTORY) - 1, -1, -1):  # data, then the workspace root
            parent = os.open(self.root.joinpath(*DIRECTORY[:depth]), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                synchronize(parent)
            finally:
                os.close(parent)

    def _append(self, handle, data: bytes, written: Written, note, *, grows: int) -> dict | None:
        """``data`` appended under the writer's lock once the daemon's memory of heads holds the head it produces
        (``note``, held for this write): the note comes first, so a write whose head cannot be noted is refused before
        its append (memory_unavailable), and no interruption or failure between the two leaves an appended write the
        memory does not hold, or one answered as applied while it does not. A full log is refused before the note. An
        append that fails with fewer than ``grows`` new bytes in the file (the write's lines, or the one newline that
        finishes a record; a newline put before the lines is not counted, so a doubt keeps the note) takes the note
        back (``Held.undo``): what it put in the file is a torn write that counts for nothing. The appended bytes are
        synchronized to storage before the write is answered, as the memory of heads synchronizes its own file, so a
        write answered as applied survives a machine or storage crash; a failed synchronization is a failed append,
        whose bytes are already in the file and keep the note. Answers the note's warning: the log, with this write,
        no longer holds the remembered head."""
        safe_store.require_room(handle, len(data), MAX_STORE_BYTES, self.path)
        size = os.fstat(handle.fileno()).st_size
        warning = note(written) if note is not None else None
        try:
            safe_store.append_line(handle, data, MAX_STORE_BYTES, self.path)
            synchronize(handle.fileno())
        except BaseException:
            if note is not None and not _grown(handle, size + grows):
                note.undo()
            raise
        return warning


def synchronize(descriptor: int) -> None:
    """Flush ``descriptor`` to permanent storage. On macOS ``fsync`` can return while the drive still holds the bytes
    in its volatile cache, so ``F_FULLFSYNC`` asks the drive itself; a file system that refuses it gets ``fsync``."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(descriptor, full)
            return
        except OSError:
            pass
    os.fsync(descriptor)


def _grown(handle, size: int) -> bool:
    """Whether the file holds at least ``size`` bytes; True when that cannot be told, so a note is kept rather than
    taken back for a write that may stand."""
    try:
        return os.fstat(handle.fileno()).st_size >= size
    except OSError:
        return True


class _Writer:
    """The events one call writes, planned against a private draft of the folded state."""

    def __init__(self, state: Folded, now: int, signed: Signed | None):
        # A signed write takes its time from its statement: a reader holds a signed event's header to it.
        self.state, self.now, self.signed = state, now, signed
        self.at = signed.statement["at"] if signed is not None else v.iso(now)
        self.public_key = None if signed is None else webauthn.b64url_decode(signed.signer["public_key"],
                                                                             webauthn.PUBLIC_KEY_MAX)
        self.challenge = None if signed is None else chain.written_challenge(signed.signature)
        self.before = {uid: decision.revision for uid, decision in state.decisions.items()}
        self.starts: dict[str, tuple[int, dict] | None] = {}
        self.events: list[tuple[dict, dict]] = []  # (the header's own fields, the body)
        self.new_addenda: list[str] = []

    # --- one operation -------------------------------------------------------------------------

    def plan(self, op: dict, *, signature_required: bool) -> dict:
        state, where = self.state, op["where"]
        uid = op["id"] if "id" in op else state.keys.get(op["key"])
        # The question as the page showed it, then what was signed, then the revision, then the entries.
        self._content(op, uid, where)
        signed_item = self._signed(op, uid, where, signature_required)
        expected = op["revision"]
        if signed_item is None and expected is not None and expected != self.before.get(uid, 0):
            raise v.refuse("stale_revision", f"{where}: the decision is at revision {self.before.get(uid, 0)}, "
                                             f"not {expected}")
        self._entries(op, uid, where)
        if uid is not None and uid in state.newer:
            raise v.refuse("needs_newer_reader", f"{where}: the decision holds a critical event of a specification "
                                                 "addendum this version does not know")
        uses = self._uses(op)
        planned, change = self._plan(op, uid)
        for kind, event_uid, body in planned:
            if event_uid not in self.starts:
                self.starts[event_uid] = decisions_fold.start_of(state, event_uid)
            signature = None
            if signed_item is not None:
                signature = dict(self.signed.signature)
                body = {**body, "statement": self.signed.statement, "item": signed_item}
            # An opening and a publish say open; so does what the enrolled passkey signs on a decision it
            # opened or published, which is then shared at once, but only while every entry of it before is
            # shared: a signed event never shows in an export under a wording the export does not share.
            current = state.decisions.get(event_uid)
            visible = kind in spec.SHARING_KINDS or (signature is not None and current is not None
                                                     and all_shared(state, current))
            # The place is the draft's own; the lines get their final seq when they are chained.
            header = {"v": chain.HEADER_VERSION, "seq": state.head["seq"] + len(self.events) + 1, "at": self.at,
                      "kind": kind, "uid": event_uid, "visibility": "open" if visible else "closed",
                      "signature": signature, "uses": uses}
            draft = chain.Event(header, body, None, "", signer_seen=bool(state.signers) or self.signed is not None,
                                origin=self.signed.origin if signature is not None else None,
                                public_key=self.public_key if signature is not None else None,
                                challenge=self.challenge if signature is not None else None)
            try:
                decisions_fold.apply_event(state, draft, self.starts[event_uid])
            except v.DecisionError:
                raise
            except chain.Failure:
                raise v.refuse("statement_mismatch", f"{where}: the signed statement does not match this "
                                                     "action") from None
            except decisions_fold.Refused as error:  # the fold would skip it: never written
                code = error.code if error.code in ("signer_mismatch", "visibility_without_reveal",
                                                    "reference_invalid") else "invalid_request"
                raise v.refuse(code, f"{where}: the queue would skip this write ({error})") from None
            except (KeyError, TypeError, ValueError) as error:
                raise v.refuse("invalid_request", f"{where}: the queue would skip this write ({error})") from None
            self.events.append((header, body))
        decision = state.decisions[uid if uid is not None else state.keys[op["key"]]]
        return {"key": decision.key, "id": decision.id, "revision": decision.revision, "status": decision.status,
                "change": change}

    def _content(self, op: dict, uid: str | None, where: str) -> None:
        """The content hash an action of the page names is the question's as it is now."""
        decision = self.state.decisions.get(uid)
        given = op.get("content_hash")
        if given is not None and decision is not None and given != statements.content_hash(decision.fields):
            raise v.refuse("content_changed", f"{where}: the question changed after the page showed it; nothing was "
                                              "saved")

    def _entries(self, op: dict, uid: str | None, where: str) -> None:
        """The entries hash an action of the page names is the digest of the decision's applied entries
        as they are now: an entry rewritten in place leaves the revision and the question as they were."""
        decision = self.state.decisions.get(uid)
        given = op.get("entries_hash")
        if given is not None and decision is not None and given != decisions_fold.entries_hash(decision):
            raise v.refuse("content_changed", f"{where}: the decision's entries changed after the page showed them; "
                                              "nothing was saved")

    def _signed(self, op: dict, uid: str | None, where: str, required: bool) -> dict | None:
        """The item of a signed action, after checking that the decision is still what was signed:
        first its content, then its revision. A reopening needs a signature when the answer it takes
        away is signed."""
        decision = self.state.decisions.get(uid)
        if op["op"] not in (*v.SIGNED_OPS, v.REOPEN) or "id" not in op or decision is None:
            return None  # an unknown decision is refused as such when the operation is planned
        if self.signed is None:
            signed_answer = decision.answer is not None and decision.answer.get("signer") is not None
            if required and (op["op"] in v.SIGNED_OPS or signed_answer):
                raise v.refuse("signature_required", f"{where}: a passkey is enrolled, so the user's "
                                                     f"{op['op']} is signed with it")
            return None
        item = self.signed.items.get(uid)
        if item is None:
            raise v.refuse("statement_mismatch", f"{where}: the signed statement does not name this decision")
        if item["content_hash"] != statements.content_hash(decision.fields):
            raise v.refuse("content_changed", f"{where}: the question changed after it was signed; nothing was saved")
        if item["revision"] != self.before.get(uid, 0) or op["revision"] != item["revision"]:
            raise v.refuse("stale_revision", f"{where}: the decision is at revision {self.before.get(uid, 0)}, "
                                             f"not {item['revision']}")
        return item

    def _uses(self, op: dict) -> list[str]:
        """The addenda an operation's ext relies on that this writer knows; one new to the log gets
        its spec event in this write."""
        found = []
        for addendum in v.addenda_of(op.get("ext") or {}):
            if addendum not in spec.ADDENDA:
                continue  # passed through untouched; this writer does not rely on it
            introduced = self.state.addenda.get(addendum)
            if introduced is not None and introduced != spec.ADDENDA[addendum]:
                raise v.refuse("addendum_conflict", f"{op['where']}.ext: this log introduced addendum {addendum} "
                                                    "with another hash")
            if introduced is None:
                self.state.addenda[addendum] = spec.ADDENDA[addendum]
                self.new_addenda.append(addendum)
            found.append(addendum)
        return found

    def _prefix(self) -> list[tuple[str, dict, dict | None]]:
        """The log events this call writes before its own: the core's spec event in a log where none counts (an empty
        one, or one whose first write broke off, which counts for nothing: the core asks a writer to write such a
        write's log events again), a spec event per addendum used here first, the signer event of a passkey new to
        this log, and the origin event of an origin the log has not recorded for it."""
        found: list[tuple[str, dict, dict | None]] = []
        if spec.CORE not in self.state.addenda:
            found.append(("spec", {"addendum": spec.CORE, "hash": spec.ADDENDA[spec.CORE]}, None))
        found.extend(("spec", {"addendum": addendum, "hash": spec.ADDENDA[addendum]}, None)
                     for addendum in self.new_addenda)
        if self.signed is None:
            return found
        signer = self.signed.signer
        known = self.state.signers.get(signer["key_id"])
        if known is None:
            found.append(("signer", {"key_id": signer["key_id"], "public_key": signer["public_key"],
                                     "label": signer["label"], "created_at": signer["created_at"], "alg": "ES256",
                                     "origin": signer["origin"]}, None))
        recorded = known["origins"] if known is not None else [signer["origin"]]
        if self.signed.origin not in recorded:
            proof = self.signed.origin_proof
            if known is not None and self.signed.origin == signer["origin"]:
                raise origin_conflict()
            if proof is None or proof["origin"] != self.signed.origin:
                raise v.refuse("origin_unrecorded", "the passkey has not added this page's origin; add it first")
            found.append(("origin", {"key_id": signer["key_id"], "origin": proof["origin"],
                                     "statement": proof["statement"]}, dict(proof["signature"])))
        return found

    def _reference(self, key: str) -> dict:
        """How an ask's reference to ``key`` is kept: by the id of the decision it names when there is
        one, else by the key, which a decision asked later takes."""
        uid = self.state.keys.get(key)
        return {"id": uid} if uid is not None else {"key": key}

    def _plan(self, op: dict, uid: str | None) -> tuple[list[tuple[str, str | None, dict]], str]:
        """The events one operation writes against the draft state, and what it changes. Each event
        is then applied by ``fold.apply_event``, which holds it to the same rules the fold does."""
        state, where, name = self.state, op["where"], op["op"]
        decision = state.decisions.get(uid) if uid is not None else None
        ext = {"ext": op["ext"]} if "ext" in op else {}
        if name == "ask":
            given = {field: ([self._reference(key) for key in value] if field in v.REFERENCE_FIELDS else value)
                     for field, value in op["fields"].items()}
            if decision is None:
                for required in ("title", "question"):
                    if required not in given:
                        raise v.refuse("invalid_request", f"{where}.{required} is required to create a decision")
                fields = {**v.DEFAULTS, **given}
                uid = secrets.token_hex(16)
            else:
                if decision.status not in decisions_fold.LIVE:
                    raise v.refuse("decision_closed", f"{where}: the decision is {decision.status}; read its "
                                                      "answer with decision_view, or ask under a new key")
                fields = {**decision.fields, **given}
            v.check_decision(where, op["key"], fields, uid)
            if decision is not None and fields == decision.fields and not ext:
                return [], "unchanged"
            return [("ask", uid, {"key": op["key"], "fields": given, **ext})], (
                "created" if decision is None else "revised")
        if decision is None:
            raise v.refuse("unknown_decision", f"{where}: no decision has this {'key' if 'key' in op else 'id'}")
        if name == "comment":
            return [("comment", uid, {"text": op["text"]})], "commented"
        if name == "reopen":
            if decision.status != "answered":
                raise v.refuse("invalid_transition", f"{where}: only an answered decision is reopened; "
                                                     f"this one is {decision.status}")
            return [("reopen", uid, {})], "reopened"
        if name == "reveal":  # the fold refuses a second opening with already_open
            return [("reveal", uid, {"by": "ui", "entries": opening_entries(decision, where)})], "opened"
        if name == "publish":
            through, entries = publish_entries(state, decision, where)
            return [("publish", uid, {"by": "ui", "through": through, "entries": entries})], "published"
        if name == "outcome":
            if decision.status != "answered":
                raise v.refuse("invalid_transition", f"{where}: an outcome follows an answer; this decision is "
                                                     f"{decision.status}")
            body = {"verdict": op["verdict"], "note": op["note"], "links": op["links"]}
            body.update({"by": "agent", "agent": op["agent"], **ext} if "agent" in op else {"by": "ui"})
            return [("outcome", uid, body)], "outcome"
        # Withdrawing, answering and deferring take an open or deferred decision only.
        if decision.status not in decisions_fold.LIVE:
            raise v.refuse("decision_closed", f"{where}: the decision is {decision.status}")
        if name == "withdraw":
            return [("withdraw", uid, {"reason": op["reason"], **ext})], "withdrawn"
        if name == "defer":
            if not self.now < op["until"] <= self.now + v.DEFER_MAX_SECONDS:
                raise v.refuse("invalid_request", f"{where}.until is in the future and at most 90 days ahead")
            return [("defer", uid, {"until": v.iso(op["until"])})], "deferred"
        if name == "accept_recommended":
            if decision.status == "deferred" and not decisions_fold.due(decision, self.now):
                raise v.refuse("invalid_transition", f"{where}: the decision is deferred and not yet due")
            if decision.fields["recommended"] is None:
                raise v.refuse("invalid_transition", f"{where}: the decision has no recommended option")
            return [("answer", uid, {"option": decision.fields["recommended"], "text": "", "by": "ui"})], "answered"
        if op["option"] is not None and op["option"] not in {item["key"] for item in decision.fields["options"]}:
            raise v.refuse("unknown_option", f"{where}.option names no option of this decision")
        if name == "answer_from_chat":
            return [("answer", uid, {"option": op["option"], "text": op["text"], "by": "chat", "quote": op["quote"],
                                     "recorded_by": op["recorded_by"], **ext})], "answered"
        quality = {name: op[name] for name in decisions_fold.QUALITY if name in op}
        if "review_at" in quality and not v.review_in_range(quality["review_at"], self.at):
            raise v.refuse("invalid_request", f"{where}.review_at is after today and at most two years ahead")
        events = [("answer", uid, {"option": op["option"], "text": op["text"], "by": "ui", **quality})]
        if op.get("reveal"):
            events.append(("reveal", uid, {"by": "ui", "entries": opening_entries(decision, where)}))
        elif op.get("publish"):  # the entries not shared yet, named before the answer joins them
            through, entries = publish_entries(state, decision, where)
            events.append(("publish", uid, {"by": "ui", "through": through, "entries": entries}))
        return events, "answered"

    # --- the lines -----------------------------------------------------------------------------

    def lines(self, head: dict) -> list[dict]:
        """Every event of the call, after its log events, chained to ``head`` as one batch. Each signed event takes
        its statement's time: the origin event the time of the statement that added its origin, which was signed
        before this write, and the others this write's."""
        events = [({"kind": kind, "uid": None, "visibility": "open", "signature": signature, "uses": [],
                    **({"at": body["statement"]["at"]} if signature is not None else {})}, body)
                  for kind, body, signature in self._prefix()]
        events.extend(self.events)
        first, count = head["seq"] + 1, len(events)
        prev, found = head["hash"], []
        for index, (partial, body) in enumerate(events):
            salt = new_salt()
            header = {"v": chain.HEADER_VERSION, "seq": first + index, "prev": prev, "at": partial.get("at", self.at),
                      "kind": partial["kind"], "uid": partial["uid"], "visibility": partial["visibility"],
                      "body_commitment": commitment(salt, body), "signature": partial["signature"],
                      "uses": partial["uses"], "batch": first, "of": count}
            found.append({"header": header, "body": body, "salt": salt})
            prev = digest(canonical(header))
        return found


def all_shared(state: Folded, decision: Decision) -> bool:
    """Whether an open decision shares, for this reader, every entry of it this version shows whole: only then does
    a signed event of it say open, so an export never shows the owner's signature under an earlier wording while a
    later one stays private. Otherwise the event is written closed, and a later publish shares it with the rest."""
    return (decision.id in state.opened and decision.published
            and all(seq in decision.shared for seq, _ in decision.entries if seq not in decision.private))


def _written(decision: Decision, where: str) -> list[tuple[int, str]]:
    """The decision's applied entries; one this call drafted has no header hash yet, and an opening or
    a publish names entries written before its own write."""
    if any(not digest for _, digest in decision.entries):
        raise v.refuse("invalid_request", f"{where}: an opening or a publish names entries written before it; "
                                          "send it on its own")
    return list(decision.entries)


def opening_entries(decision: Decision, where: str = "reveal") -> list[str]:
    """What an opening names: the header hash of every entry of the decision this version shows whole, in seq
    order. One it cannot show whole (of a kind it does not know, or using an addendum it lacks) is left out,
    and the page's dialog lists it so."""
    return [digest for seq, digest in _written(decision, where) if seq not in decision.private]


def publish_entries(state: Folded, decision: Decision, where: str = "publish") -> tuple[int, list[str]]:
    """What a publish of an open decision names: the seq of the last entry it names, and the header hashes
    of the entries this reader shows whole and does not share yet, in seq order."""
    if decision.id not in state.opened:
        raise v.refuse("invalid_transition", f"{where}: the decision is closed; open it first")
    unshared = [(seq, digest) for seq, digest in _written(decision, where)
                if seq not in decision.shared and seq not in decision.private]
    if not unshared:
        raise v.refuse("invalid_transition", f"{where}: every entry of the decision this version shows whole is "
                                             "shared already")
    return unshared[-1][0], [digest for _, digest in unshared]


def directory_changed() -> v.DecisionError:
    """The refusal of a read or a write of a registered workspace whose log is not, or cannot be shown to be, in the
    directory whose mark its earlier ids and remembered heads were read with: another took its path, it went, or its
    mark could not be read with them. Nothing was read or written."""
    return v.refuse("content_changed", "the directory at the workspace's path is not the one its earlier ids and "
                                       "remembered heads were read for: it was moved or replaced meanwhile; nothing "
                                       "was read or written, so read the workspace again")


def origin_conflict() -> v.DecisionError:
    """The log's signer event for the enrolled passkey records other origins than the one it was
    enrolled at: no signature here can be written into it, and it is mended by hand."""
    return v.refuse("origin_conflict", "this workspace's decision log holds a signer event for your passkey that "
                                       "records another address than the one it was enrolled at, so nothing signed "
                                       "here can be written into it; the log must be mended by hand (see the "
                                       "decision queue's documentation, The store)")

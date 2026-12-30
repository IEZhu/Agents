"""Append-only intent/action/outcome history with optional semantic recall.

Three classes:

* ``HistoryWriter`` — stdlib-only. Writes deduplicated, content-hashed entries
  to ``history.md`` under an exclusive file lock. Rotates to
  ``history/YYYY-MM.md`` when the file grows past
  ``HISTORY_ROTATION_THRESHOLD_KB``.

* ``HistoryReader`` — stdlib-only. Parses entries from disk and serves
  recency queries, optionally between ``since`` and ``until``.

* ``HistoryStore`` — lazy ``NumpyVectorStore`` wrapper. Built only on the
  first ``read_history(query=...)`` call; rebuilds when the content of the
  markdown file or the embedding fingerprint changes, re-embedding only new
  or edited entries while the fingerprint is unchanged. The embedder is
  imported lazily so ``HistoryWriter``/``HistoryReader`` users never pay the
  numpy cost.

With the user library sync installed (``set_sync``; the MCP servers do it at
startup), each append tells the sync's worker that the checkout changed (it
never waits for it), and reads merge the checkout's journal (``history.md`` and
``history/*.md``) with the entries the user's machines shared for the same
repository (``src/user_sync/history.py``), newest month first. This module
never imports the sync itself.
"""

from __future__ import annotations

from src.file_lock import file_lock

import calendar
import contextlib
import datetime as _dt
from datetime import datetime as _datetime, timedelta as _timedelta  # reading times; _dt.datetime.now gives them
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from src.memory import config as _memory_config
from src.memory.config import (
    HISTORY_DEDUP_TAIL_SIZE,
    HISTORY_FORMAT_VERSION,
    HISTORY_ROTATION_THRESHOLD_KB,
    HISTORY_VECTOR_STORE_NAME,
)

logger = logging.getLogger(__name__)

# (path, errno) of rotation failures already logged: a persistent failure warns once.
_ROTATION_WARNED: set = set()


# A lock on history.md itself — fcntl on POSIX, a no-op shim on Windows. Appends
# also take the sidecar lock (src.file_lock), which excludes other processes on both.
try:  # pragma: no cover - exercised via integration only
    import fcntl as _fcntl

    def _lock_exclusive(fh) -> None:
        _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)

    def _unlock(fh) -> None:
        _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)

except ImportError:  # pragma: no cover - Windows
    def _lock_exclusive(fh) -> None:
        return None

    def _unlock(fh) -> None:
        return None

# Process-local mutex — fcntl.flock is advisory and per-process on Linux,
# so concurrent threads (e.g. multiple run_in_executor calls) can bypass it.
_WRITE_LOCK = threading.Lock()
# How often a write with a lock deadline tries the sidecar lock again.
_LOCK_POLL_SECONDS = 0.05


# An entry's id: the first 12 hex digits of its content hash (HistoryWriter._compute_entry_hash).
ENTRY_ID = re.compile(r"[0-9a-f]{12}")
_HEADER_RE = re.compile(
    rf"^##\s+(?P<ts>\S+)\s+\|\s+(?P<id>{ENTRY_ID.pattern})\s*$",
    re.MULTILINE,
)
_FIELD_RE = re.compile(r"^\*\*(?P<name>[A-Za-z]+):\*\*\s*(?P<value>.*)$")
# Monthly archives that rotation writes into history/.
_ARCHIVE_NAME = re.compile(r"[0-9]{4}-[0-9]{2}\.md")


@dataclass
class HistoryEntry:
    """In-memory representation of a single history entry.

    ``machine`` tells where a merged read found it: None for this checkout's
    own journal, this machine's label for an entry it wrote in another
    checkout of the repository, another machine's label for that machine's
    entries. A block parsed alone takes it from its ``**Machine:**`` line.
    """
    id: str
    timestamp: str
    intent: str
    action: str
    outcome: str
    files: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    metadata: Optional[Dict[str, Any]] = None
    machine: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _sidecar(history_path: str) -> str:
    """The stable lock file of a history file (``.history.md.lock`` beside it)."""
    return os.path.join(os.path.dirname(history_path), "." + os.path.basename(history_path) + ".lock")


@contextlib.contextmanager
def _reading(history_path: str):
    """The history lock, shared. Readers take it so a rotation is never seen half way and,
    on Windows, never fails on a file a reader holds open; a reader that may not open the
    lock file (a read-only checkout) reads without it, as before."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(file_lock(_sidecar(history_path), shared=True))
        except OSError:
            pass
        yield


def _archive_names(archive_dir: str, *, strict=False) -> List[str]:
    try:
        info = os.lstat(archive_dir)
        if _is_link(info):
            raise PermissionError("journal archive directory must not be a link")
        if not stat.S_ISDIR(info.st_mode):
            if strict:
                raise NotADirectoryError("journal archive path is not a directory")
            return []
        return sorted(name for name in os.listdir(archive_dir) if _ARCHIVE_NAME.fullmatch(name))
    except FileNotFoundError:
        return []


def _is_link(info):
    """Classify an lstat result, including Windows name-surrogate reparse tags."""
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    tag = getattr(info, "st_reparse_tag", 0)
    # CPython lstat traverses non-name-surrogate reparse points and may return
    # their attributes with tag 0. Symlinks and junctions retain their link tag.
    return stat.S_ISLNK(info.st_mode) or bool(reparse and tag & 0x20000000)


def _regular_kind(info, *, directory=False):
    """Reject links, Windows name-surrogate reparse points and special files."""
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if _is_link(info) or not expected(info.st_mode):
        raise PermissionError("journal artifact must be a regular directory" if directory
                              else "journal artifact must be a regular file")


def _windows_final_path(fd):
    """Resolve the opened handle, never the pathname that may have been swapped."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    final_path = kernel.GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = final_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
    if not length or length >= len(buffer):
        raise OSError("cannot validate journal file handle")
    return _normalized_windows_path(buffer.value)


def _normalized_windows_path(value):
    """Compare DOS and extended-length DOS/UNC names in the same namespace."""
    import ntpath

    if value[:8].upper() == "\\\\?\\UNC\\":
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return ntpath.normcase(ntpath.normpath(value))


def _windows_directory_path(path):
    """The real path of a directory, read from a handle that refuses a reparse point.

    ``os.path.realpath`` resolves the name a second time, so a junction put in
    place after the caller checked the name would be resolved to its target and
    every later comparison would match the substituted directory instead.
    ``FILE_FLAG_OPEN_REPARSE_POINT`` is the Windows counterpart of ``O_NOFOLLOW``:
    a junction or symlink opens as itself and is refused here, so the path
    returned always belongs to a directory that was not substituted.
    """
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    # No access requested, every share mode, OPEN_EXISTING, and
    # BACKUP_SEMANTICS | OPEN_REPARSE_POINT so a directory opens and a link does
    # not resolve.
    handle = create(path, 0, 0x7, None, 3, 0x02000000 | 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # The attributes and reparse tag come from the handle just opened, not
        # from the name again. Only a name-surrogate tag (a symlink or junction)
        # is a link: a cloud-backed directory carries a reparse point with a
        # non-link tag, which `_regular_kind` accepts and this has to accept too.
        class AttributeTagInfo(ctypes.Structure):
            _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

        info = AttributeTagInfo()
        query = kernel.GetFileInformationByHandleEx
        query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        query.restype = wintypes.BOOL
        if not query(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):  # FileAttributeTagInfo
            raise ctypes.WinError(ctypes.get_last_error())
        if not info.FileAttributes & 0x10:  # FILE_ATTRIBUTE_DIRECTORY
            raise PermissionError("journal artifact must be a regular directory")
        if info.FileAttributes & 0x400 and info.ReparseTag & 0x20000000:  # a name surrogate
            raise PermissionError("journal artifact must be a regular directory")
        final_path = kernel.GetFinalPathNameByHandleW
        final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        final_path.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = final_path(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise OSError("cannot validate journal directory handle")
        # Raw, like GetFinalPathNameByHandleW gives it: the caller joins the
        # relative part and normalizes the whole once, as before.
        return buffer.value
    finally:
        kernel.CloseHandle(handle)


@contextlib.contextmanager
def _open_regular(path, mode="r", *, root=None, **kwargs):
    """Open a journal artifact without following a substituted file or directory.

    The caller selects a trusted root; its ancestors are trusted. Descendants
    and the file must not be links. POSIX traverses from a directory descriptor.
    Windows additionally checks the final handle path before exposing any bytes,
    since it has no O_NOFOLLOW.
    """
    path = os.path.abspath(path)
    parent, name = os.path.split(path)
    root = os.path.abspath(root or parent)
    relative = os.path.relpath(path, root)
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        raise PermissionError("journal file is outside its authorized root")
    root_info = os.lstat(root)
    _regular_kind(root_info, directory=True)
    expected_path = None
    directory_fd = None
    anchored = hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
    try:
        if anchored:
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if not os.path.samestat(root_info, os.fstat(directory_fd)):
                raise PermissionError("journal directory changed while opening")
            for component in relative.split(os.sep)[:-1]:
                next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                  dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = next_fd
        else:
            # The expected root comes from a handle that refuses a reparse
            # point, not from resolving the name again: a junction put over the
            # root between the lstat above and this call is refused here
            # instead of becoming the path the final-path check below accepts.
            expected_path = _normalized_windows_path(
                os.path.join(_windows_directory_path(root), relative))
            directory = root
            for component in relative.split(os.sep)[:-1]:
                directory = os.path.join(directory, component)
                _regular_kind(os.lstat(directory), directory=True)

        def opener(filename, flags):
            before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False) if anchored else os.lstat(path)
            _regular_kind(before)
            # No truncation or data access until the actual descriptor is checked.
            if flags & (os.O_TRUNC | os.O_CREAT):
                raise ValueError("journal guarded open requires an existing file")
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(name, flags, dir_fd=directory_fd) if anchored else os.open(filename, flags)
            try:
                opened = os.fstat(fd)
                # Windows fstat omits the reparse tag even for ordinary cloud
                # files. Link classification belongs to lstat above; identity
                # and final handle path still verify the object actually opened.
                if not stat.S_ISREG(opened.st_mode):
                    raise PermissionError("journal artifact must be a regular file")
                if not os.path.samestat(before, opened):
                    raise PermissionError("journal file changed while opening")
                if not anchored and _windows_final_path(fd) != expected_path:
                    raise PermissionError("journal file escaped its directory")
                return fd
            except BaseException:
                os.close(fd)
                raise

        with open(path, mode, opener=opener, **kwargs) as stream:
            yield stream
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


def _month_after(month: str) -> str:
    """``YYYY-MM-01T00:00:00`` of the month after ``month``: no entry of a ``month`` file is that late."""
    year, number = int(month[:4]), int(month[5:7])
    year, number = (year + 1, 1) if number == 12 else (year, number + 1)
    return f"{year:04d}-{number:02d}-01T00:00:00"


# --- Parsed files ------------------------------------------------------------

class _ParsedFiles:
    """Entries of history files by path, kept while a file's size and mtime stay the same.

    Archives and other machines' segments rarely change, so repeated reads and
    index checks parse only what changed. Bounded by file count and bytes.
    """

    def __init__(self, max_files: int = 256, max_bytes: int = 64 * 1024 * 1024):
        self._items: "OrderedDict[str, tuple]" = OrderedDict()
        self._bytes = 0
        self._max_files, self._max_bytes = max_files, max_bytes
        self._lock = threading.Lock()

    def load(self, path: str, *, root=None) -> Optional[Tuple[str, Tuple[HistoryEntry, ...]]]:
        """``(sha256 of the bytes, entries)``, or None when ``path`` is missing.

        Other read errors propagate; entries are shared, so callers copy before changing them.
        """
        try:
            with _open_regular(path, "rb", root=root) as stream:
                info = os.fstat(stream.fileno())
                key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                with self._lock:
                    cached = self._items.get(path)
                    if cached is not None and cached[0] == key:
                        self._items.move_to_end(path)
                        return cached[1], cached[2]
                data = stream.read()
                info = os.fstat(stream.fileno())
        except FileNotFoundError:
            return None
        digest = hashlib.sha256(data).hexdigest()
        entries = tuple(HistoryReader._parse(data.decode("utf-8", "replace")))
        with self._lock:
            previous = self._items.pop(path, None)
            if previous is not None:
                self._bytes -= previous[3]
            if len(data) == info.st_size and key == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                self._items[path] = (key, digest, entries, len(data))
                self._bytes += len(data)
                while self._items and (len(self._items) > self._max_files or self._bytes > self._max_bytes):
                    _, dropped = self._items.popitem(last=False)
                    self._bytes -= dropped[3]
        return digest, entries


_PARSED = _ParsedFiles()


def parsed_file(path: str, *, root=None) -> Optional[Tuple[str, Tuple[HistoryEntry, ...]]]:
    """``(sha256, entries)`` of a history file through the shared parse cache; see ``_ParsedFiles``."""
    return _PARSED.load(path, root=root)


def _archive_root(history_path, archive_dir):
    """Keep local archives below the workspace; explicit external roots stay supported."""
    root, archive = os.path.dirname(os.path.abspath(history_path)), os.path.abspath(archive_dir)
    try:
        if os.path.normcase(os.path.commonpath((root, archive))) == os.path.normcase(root):
            return root
    except ValueError:  # An explicitly selected archive on another Windows drive.
        pass
    return archive


# --- Sync with the user's other machines (optional) -------------------------

@dataclass(frozen=True)
class MachineHistory:
    """The synced history of one repository, as the user library sync finds it.

    ``label`` names this machine. ``files`` holds ``(label, path)`` of history
    segments of the same repository: other machines', and this machine's own
    from its other checkouts of the repository (their label is ``label``).
    ``deleted`` holds ``(id, time)`` of entries deleted from a journal here: a
    segment's copy of one is left out, also before sync takes it out.
    """
    label: str
    files: Tuple[Tuple[str, str], ...] = ()
    deleted: FrozenSet[Tuple[str, str]] = frozenset()


_sync = None


def set_sync(integration):
    """Install the user library sync integration, or remove it with None; returns the previous one.

    ``integration.appended(history_path, entry_id)`` is called after each append, once
    every history lock is released, and must return at once;
    ``integration.machines(history_path)`` returns a ``MachineHistory``, or None
    while the repository's history does not take part in sync; an optional
    ``integration.deleted(history_path, entry_id, timestamp)`` hears of an entry
    ``delete_entry`` removed, also once the locks are released; an optional
    ``integration.deleting(history_path, entry_id, timestamp)`` hears of an entry a
    keyed write (``supersede``, ``withdraw``) is about to remove, under the
    journal's locks and before the journal changes, so a process ended right
    after the change still leaves its record (#701 review), and when it raises
    the keyed write fails and the journal keeps the entry (#773 review); an optional
    ``integration.not_deleting(history_path, entry_id, timestamp)`` hears, under
    the same locks, of such an entry still in the journal after the change
    raised, so the record is taken back, unless an optional
    ``integration.recorded(history_path, entry_id, timestamp)`` said before the
    write that the record was already there (#773 review). Without an integration the history is
    this machine's journal only.
    ``src.user_sync.history.install`` sets it.
    """
    global _sync
    previous, _sync = _sync, integration
    return previous


def _machines(history_path: str) -> Optional[MachineHistory]:
    """The other machines' history as the sync lists it; None without a sync, or when the repository
    takes no part in it. A listing that fails raises: that is not the answer None is."""
    integration = _sync
    return integration.machines(history_path) if integration is not None else None


def _machine_history(history_path: str) -> Optional[MachineHistory]:
    """``_machines`` for a reader of the journal, which shows this machine's when the listing fails."""
    try:
        return _machines(history_path)
    except Exception:
        logger.warning("could not list other machines' history for %s", history_path, exc_info=True)
        return None


def _appended(history_path: str, entry_id: Optional[str]) -> None:
    """Tell the sync that an entry was appended; its failure never fails the append."""
    integration = _sync
    if integration is None:
        return
    try:
        integration.appended(history_path, entry_id)
    except Exception:
        logger.warning("could not schedule sharing the history of %s", history_path, exc_info=True)


def _deleting(history_path: str, entries) -> None:
    """Tell the sync, under the journal's locks and before the journal changes, which entries a
    keyed write is about to remove (#701 review). A record that cannot be stored raises, so the
    keyed write fails before the journal changes and `_removing` takes back what was recorded: the
    entry stays both in this journal and in what other machines pulled, instead of leaving this
    journal with nothing left to take it out of theirs (#773 review). Without sync set up the hook
    records nothing and returns, and the write goes on; an interruption (``KeyboardInterrupt``)
    also ends it before the journal changes."""
    hook = getattr(_sync, "deleting", None)
    if hook is None:
        return
    for entry in entries:
        try:
            hook(history_path, entry.id, entry.timestamp)
        except Exception:
            logger.warning("could not record a removal of %s for sync; the journal is left as it was",
                           history_path, exc_info=True)
            raise


def _recorded(history_path: str, entries) -> set:
    """The ``(id, timestamp)`` of ``entries`` whose removal the sync already keeps before a keyed
    write records it, as a write interrupted inside its journal change leaves it: a failed change of
    this write leaves those records in place (#773 review). One that cannot be read counts as kept,
    so a failed change leaves its record too: the entry then leaves the shared history at the next run
    while this journal keeps it, the window docs/user-sync.md names, instead of staying shared."""
    hook = getattr(_sync, "recorded", None)
    if hook is None:
        return set()
    kept = set()
    for entry in entries:
        try:
            if hook(history_path, entry.id, entry.timestamp):
                kept.add((entry.id, entry.timestamp))
        except Exception:
            logger.warning("could not read the removals recorded for sync of %s; kept", history_path, exc_info=True)
            kept.add((entry.id, entry.timestamp))
    return kept


def _not_deleting(history_path: str, entries) -> None:
    """Take back, best effort, what ``_deleting`` recorded for ``entries``: a journal change that
    raised after the record left them in the journal (#701 review: with a full disk the turn left
    the shared history while this journal kept it). A process killed inside the change itself
    cannot do this; docs/user-sync.md names that window."""
    hook = getattr(_sync, "not_deleting", None)
    if hook is None:
        return
    for entry in entries:
        try:
            hook(history_path, entry.id, entry.timestamp)
        except Exception:
            logger.warning("could not take back a removal of %s recorded for sync", history_path, exc_info=True)


def _unchanged(path: str, identity) -> bool:
    """Whether the file at ``path`` is still the one ``identity`` (an ``fstat`` result) describes, by
    its size and modification time, which ``os.stat`` and ``os.fstat`` report alike on every system
    (their ctimes differ on Windows). False when it cannot be told."""
    if identity is None:
        return False
    try:
        now = os.stat(path)
    except OSError:
        return False
    return (now.st_size, now.st_mtime_ns) == (identity.st_size, identity.st_mtime_ns)


def _later_than(timestamp: str, earlier) -> str:
    """``timestamp``, or one second after the latest of ``earlier`` when that is not before it: a
    replacement keeps the id of the entry it replaces, so only its time tells the two apart, for
    sync's record of the removed one too (#701 review: both in one second dropped the turn)."""
    try:
        now = _datetime.fromisoformat(timestamp)
        latest = max(_datetime.fromisoformat(value) for value in earlier)
        if latest < now:
            return timestamp
    except (TypeError, ValueError):  # a time without a zone, or none at all: nothing to compare
        return timestamp
    return (latest + _timedelta(seconds=1)).isoformat(timespec="seconds")


def _deleted(history_path: str, entry_id: str, timestamp: str) -> None:
    """Tell the sync that an entry was deleted; called once every history lock is released."""
    integration = _sync
    hook = getattr(integration, "deleted", None)
    if hook is None:
        return
    try:
        hook(history_path, entry_id, timestamp)
    except Exception:
        logger.warning("could not schedule removing a deleted entry of %s from sync", history_path, exc_info=True)


class EntryChanged(Exception):
    """The entry to delete is not there as it was shown."""


class MemoryWriteRejected(ValueError):
    """A write was rejected before mutation, rather than failing in storage."""


class JournalBusy(MemoryWriteRejected):
    """Another writer held the journal past the caller's ``lock_timeout``; nothing was written."""


@contextlib.contextmanager
def _write_locks(history_path: str, timeout: Optional[float] = None):
    """The locks every journal write holds: this process's mutex, then the sidecar lock.

    Without ``timeout`` both are waited for as long as it takes. With it, both must be held within
    that many seconds, or ``JournalBusy`` is raised and nothing is written (a zero timeout makes one
    immediate attempt), so a caller with a deadline of its own, such as a Stop hook under its
    client's hook timeout (#701), fails visibly instead of being killed while it waits.
    """
    if timeout is None:
        with _WRITE_LOCK, file_lock(_sidecar(history_path)):
            yield
        return
    deadline = time.monotonic() + max(timeout, 0.0)
    if not _WRITE_LOCK.acquire(timeout=max(timeout, 0.0)):
        raise JournalBusy("journal_busy")
    try:
        with contextlib.ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(file_lock(_sidecar(history_path), blocking=False))
                    break
                except BlockingIOError:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise JournalBusy("journal_busy") from None
                    # The last sleep ends at the deadline, so a lock freed in it starts no late write
                    # (#773 review: a whole poll interval could pass after the timeout).
                    time.sleep(min(_LOCK_POLL_SECONDS, left))
            if timeout > 0 and time.monotonic() > deadline:
                # Both locks came only after the deadline, after a late wake or a mutex held that
                # long: no write starts past the timeout, and the stack lets the sidecar lock go
                # (#773 review).
                raise JournalBusy("journal_busy")
            yield
    finally:
        _WRITE_LOCK.release()


def entry_metadata(entry: "HistoryEntry") -> Dict[str, Any]:
    """An entry's metadata as a mapping: a ``**Meta:**`` line holding other JSON (a list, a
    number) carries none, so a reader never fails on it (#701 review)."""
    return entry.metadata if isinstance(entry.metadata, dict) else {}


_MARKER = re.compile(r"\s*(?:<!--|>)")  # a rotation's merge comment or the archive pointer
_RECEIPT_RE = re.compile(r"^<!-- agents-write-receipt (.+) -->\r?$", re.MULTILINE)
# What _temp_beside names a replacement's temporary file: "." + the file's name + 16 hex digits.
_TEMP_NAME = re.compile(r"\.(?P<name>.+)\.[0-9a-f]{16}\.tmp")


def _comment_receipts(text: str, *, strict: bool = False) -> List[Dict[str, Any]]:
    """The receipts ``text`` keeps as comments, where a removal left them without their entry.

    A comment that is not JSON, cut short by an edit or a merge, may have been the receipt a
    write is looking for: ``strict``, as ``log_interaction``'s keyed retries read them, it raises,
    so the write fails as a storage failure instead of writing twice (MEM-01). Otherwise, as the
    turn-log hook's writes read them, it is skipped, as ``entry_metadata`` skips a ``**Meta:**``
    line that is no object: one bad line must not stop every later turn (#701 review). A comment
    holding other JSON than an object is no receipt either way.
    """
    receipts = []
    for match in _RECEIPT_RE.findall(text):
        try:
            receipt = json.loads(match)
        except ValueError:
            if strict:
                raise
            continue
        if isinstance(receipt, dict):
            receipts.append(receipt)
    return receipts


def _receipt_comment(receipt: Dict[str, Any]) -> str:
    """The comment that keeps a removed entry's receipt, so no later write under its key brings it back."""
    return "\n<!-- agents-write-receipt " + json.dumps(receipt, sort_keys=True) + " -->\n"


def _remove_stale_temps(directory: str, info, wanted) -> None:
    """Remove the temporary files that writes killed before their move left in ``directory`` (#701 review).

    Called under the journal's write locks, when no writer of this journal is between creating
    such a file and moving it into place. Only regular files named as ``_temp_beside`` names
    them, for a file ``wanted`` accepts, go; any failure is ignored, since a leftover is waste,
    not damage.
    """
    message = "journal directory changed before its leftovers were removed"
    try:
        with _anchored_dir(directory, info, message) as dir_fd:
            listed = os.listdir(dir_fd if dir_fd is not None and os.listdir in os.supports_fd else directory)
            for name in listed:
                match = _TEMP_NAME.fullmatch(name)
                if match is None or not wanted(match.group("name")):
                    continue
                with contextlib.suppress(OSError):
                    if dir_fd is None:
                        _refuse_swapped_dir(directory, info, message)
                        if stat.S_ISREG(os.lstat(os.path.join(directory, name)).st_mode):
                            os.unlink(os.path.join(directory, name))
                    elif stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def without_entry(content: str, entry_id: str, timestamp: str) -> str:
    """``content`` without the entry headed ``## <timestamp> | <entry_id>``: everything up to the next
    heading, as the parser reads an entry, except a rotation's markers and the blank lines at its end.
    ``EntryChanged`` when no such heading is there."""
    lines = content.splitlines(keepends=True)
    for index, line in enumerate(lines):
        header = _HEADER_RE.match(line)
        if not header or header.group("id") != entry_id or header.group("ts") != timestamp:
            continue
        end = index + 1
        while end < len(lines) and not _HEADER_RE.match(lines[end]):
            end += 1
        last = end - 1  # the entry's last line: markers and blank lines after it are no part of it
        while last > index and (not lines[last].strip() or _MARKER.match(lines[last])):
            last -= 1
        tail = lines[last + 1:end]
        kept = tail if any(_MARKER.match(line) for line in tail) else []
        return "".join(lines[:index] + kept + lines[end:])
    raise EntryChanged("the entry is no longer there as shown")


_ANCHORED_DIR = (hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
                 and os.rename in os.supports_dir_fd)


def _checked_directory(directory):
    """The identity of ``directory``, refused as ``_open_regular`` refuses it: a link or a non-directory."""
    info = os.lstat(directory)
    _regular_kind(info, directory=True)
    return info


def _journal_directory(path):
    """The checked identity of the directory holding ``path``, taken before it is read.

    Every replacement, move and sync compares the directory it reaches with
    this, so the trust a guarded read earned reaches the write instead of
    ending at the read.
    """
    return _checked_directory(os.path.dirname(path) or ".")


def _refuse_swapped_dir(directory, info, message):
    """Re-identify ``directory`` by name where no descriptor can hold it.

    Windows accepts no directory descriptor, so a create or a move there reaches
    the directory by name. Each one is preceded by this comparison with the
    caller's check, and a swap is refused rather than followed. The window left
    is this comparison to the call that follows it.
    """
    current = os.lstat(directory)
    swapped = _is_link(current) or not stat.S_ISDIR(current.st_mode)
    if info.st_ino and current.st_ino:
        # A file system that numbers no entry cannot tell two apart.
        swapped = swapped or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
    if swapped:
        raise PermissionError(message)


@contextlib.contextmanager
def _anchored_dir(path, info, message="journal directory changed before it was written"):
    """A descriptor for ``path`` that the steps below use instead of its name.

    The trust a pathname carries has to be earned again at every call, because
    the kernel resolves the name afresh each time. A descriptor holds the
    directory object itself, so a name swapped afterwards cannot redirect a
    create, a move or a sync made through it. Windows accepts no directory
    descriptor anywhere (``os.supports_dir_fd`` is empty there), so it yields
    ``None`` and the caller re-identifies the directory by name with
    ``_refuse_swapped_dir`` before each step instead.

    ``O_NOFOLLOW`` is deliberately not used: a trusted root may legitimately be
    reached through a link, which is what ``_open_regular`` means by trusting a
    selected root's ancestors, and refusing one here would stop a working
    installation rather than an attack. Which directory the descriptor holds is
    established instead by ``info``, the caller's own check of it taken before
    its read: a name substituted between that check and this open has another
    identity and is refused with ``message``.
    """
    if not _ANCHORED_DIR:
        yield None
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISDIR(opened.st_mode):
            raise PermissionError("journal artifact must be a regular directory")
        if not os.path.samestat(info, opened):
            raise PermissionError(message)
        yield fd
    finally:
        os.close(fd)


def _temp_beside(directory, name, dir_fd):
    """``(descriptor, name)`` of a fresh temporary file for a replacement of ``name``."""
    prefix, suffix = "." + name + ".", ".tmp"
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for _attempt in range(100):
        candidate = prefix + os.urandom(8).hex() + suffix
        try:
            if dir_fd is None:
                return os.open(os.path.join(directory, candidate), flags, 0o600), candidate
            return os.open(candidate, flags, 0o600, dir_fd=dir_fd), candidate
        except FileExistsError:
            continue
    raise FileExistsError("no free temporary name in the journal directory")


def _move_onto(directory, temporary, name, dir_fd):
    """Put ``temporary`` at ``name`` in one step, through ``dir_fd`` where there is one.

    ``os.replace`` takes no directory descriptor on any platform, but
    ``os.rename`` does and overwrites atomically on POSIX, which is exactly what
    a replacement needs.
    """
    if dir_fd is None:
        os.replace(os.path.join(directory, temporary), os.path.join(directory, name))
    else:
        os.rename(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _discard_temp(directory, temporary, dir_fd):
    with contextlib.suppress(OSError):
        if dir_fd is None:
            os.unlink(os.path.join(directory, temporary))
        else:
            os.unlink(temporary, dir_fd=dir_fd)


def _sync_moved(directory, dir_fd) -> None:
    """Persist the entry a move just made, through the descriptor the move used.

    Opening the directory by name again here would sync whatever the name holds
    now: after a swap, a decoy, while the directory that received the entry
    stayed unsynced and the call still reported it durable.
    """
    if dir_fd is None:
        _sync_directory(directory)
    else:
        os.fsync(dir_fd)


def _sync_recorded(path: str, info, *, root=None, expected=None) -> None:
    """Persist a file that is already written, and the entry that names it, in the directory ``info`` checked.

    A replay answers with a receipt as durable, so it syncs what holds the
    receipt again, and both syncs have to reach what its read checked: opened by
    name, a swapped directory would be synced while the one holding the receipt
    stayed as it was. ``expected`` is the identity of the file that read, so a
    file replaced since (an editor's save, say) is refused instead of synced in
    its place. With a descriptor the file is opened relative to it, without
    following a link; without one (Windows) the directory is re-identified first
    and the file goes through ``_sync_file``.
    """
    directory, name = os.path.dirname(path) or ".", os.path.basename(path)
    message = "journal directory changed before its receipt was synced"
    with _anchored_dir(directory, info, message) as dir_fd:
        if dir_fd is None:
            _refuse_swapped_dir(directory, info, message)
            _sync_file(path, root=root, expected=expected)
            _sync_directory(directory)
            return
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(name, flags, dir_fd=dir_fd)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise PermissionError("journal artifact must be a regular file")
            if expected is not None and not os.path.samestat(expected, opened):
                raise PermissionError("journal file changed before its receipt was synced")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(dir_fd)


def _replace(path: str, text: str, *, info) -> None:
    """Write ``text`` beside ``path`` and replace it in one step, synced first, keeping its mode.

    ``surrogateescape`` writes back exactly the bytes a read with it decoded, invalid ones included.
    ``info`` is ``_journal_directory(path)``, taken before the caller read the
    file it replaces. The temporary file, the move and the directory sync all go
    through one descriptor for that directory, so none reaches it by a name that
    may have been substituted since; without a descriptor, the directory is
    re-identified before the temporary file is created and again before the move.
    """
    directory, name = os.path.dirname(path) or ".", os.path.basename(path)
    message = "journal directory changed before it was written"
    with _anchored_dir(directory, info, message) as dir_fd:
        if dir_fd is None:
            _refuse_swapped_dir(directory, info, message)
        fd, temp = _temp_beside(directory, name, dir_fd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
                with contextlib.suppress(OSError):
                    # os.fchmod is POSIX only, and AttributeError is not an
                    # OSError, so reaching for it on Windows would not be
                    # suppressed: it would fail the second write to a journal,
                    # the first one having raised FileNotFoundError here first.
                    if dir_fd is not None:
                        os.fchmod(stream.fileno(), stat.S_IMODE(os.stat(name, dir_fd=dir_fd).st_mode))
                    else:
                        os.chmod(os.path.join(directory, temp), stat.S_IMODE(os.stat(path).st_mode))
            if dir_fd is None:
                _refuse_swapped_dir(directory, info, message)
            _move_onto(directory, temp, name, dir_fd)
            _sync_moved(directory, dir_fd)
        except BaseException:
            _discard_temp(directory, temp, dir_fd)
            raise


def _sync_file(path: str, *, root=None, expected=None) -> None:
    # Windows _commit/FlushFileBuffers requires a writable handle, even when
    # replay only confirms an existing record and does not modify its bytes.
    with _open_regular(path, "r+b" if os.name == "nt" else "rb", root=root) as stream:
        if expected is not None and not os.path.samestat(expected, os.fstat(stream.fileno())):
            raise PermissionError("journal file changed before its receipt was synced")
        os.fsync(stream.fileno())


_LINE_BREAKS_JSON_KEEPS = {"\x85": "\\u0085", "\u2028": "\\u2028", "\u2029": "\\u2029"}


def _one_line_json(value) -> str:
    """JSON that stays on one line of the journal.

    ``json.dumps`` escapes only C0 controls, and ``ensure_ascii=False`` keeps
    the rest as written; ``str.splitlines``, which the reader uses, also breaks
    at NEL, LINE SEPARATOR and PARAGRAPH SEPARATOR. One of those in metadata
    split the **Meta:** line, the reader kept the truncated JSON, and a keyed
    retry found the entry without its receipt and answered
    ``idempotency_collision``. Escaped here, they read back as the same text.
    """
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    for char, escaped in _LINE_BREAKS_JSON_KEEPS.items():
        text = text.replace(char, escaped)
    return text


def _sync_directory(path: str) -> None:
    """Persist a directory entry on POSIX; Windows only promises process-crash recovery."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def delete_entry(history_path: str, month: Optional[str], entry_id: str, timestamp: str,
                 archive_dir: Optional[str] = None) -> None:
    """Delete one entry from ``history.md`` (``month`` None) or the archive ``history/<month>.md``.

    The file is rewritten under the locks ``HistoryWriter.append_entry`` takes, so an append or a
    rotation waits for it and then sees the rest unchanged; it is replaced in one step, as rotation
    replaces archives. ``EntryChanged`` when the entry is not there as shown, or while a rotation
    is pending. The sync then removes the entry from what this machine shared (``_deleted``).
    """
    archive_dir = archive_dir or os.path.join(os.path.dirname(history_path), "history")
    path = history_path if month is None else os.path.join(archive_dir, f"{month}.md")
    with _WRITE_LOCK, file_lock(_sidecar(history_path)):
        pending = history_path + ".rotating"
        try:
            with _open_regular(pending, "rb") as stream:
                if os.fstat(stream.fileno()).st_size > 0:  # an emptied leftover holds nothing
                    raise EntryChanged("a rotation of history.md is pending; try again in a moment")
        except FileNotFoundError:
            pass
        # Taken before the guarded read, so the replacement writes into the
        # directory that read checked and refuses one swapped in since.
        try:
            directory_info = _journal_directory(path)
        except FileNotFoundError:
            raise EntryChanged("the file is gone") from None
        try:
            with _open_regular(path, "r", root=_archive_root(history_path, archive_dir) if month else None,
                               encoding="utf-8", errors="surrogateescape", newline="") as stream:
                content = stream.read()
        except FileNotFoundError:
            raise EntryChanged("the file is gone") from None
        updated = without_entry(content, entry_id, timestamp)
        for entry in HistoryReader._parse(content):
            if entry.id == entry_id and entry.timestamp == timestamp:
                receipt = entry_metadata(entry).get("_agents_write")
                if receipt:
                    # Keep only the acceptance receipt, not the deleted content.
                    # A delayed retry must not resurrect a deliberately removed entry.
                    updated += "\n<!-- agents-write-receipt " + json.dumps(receipt, sort_keys=True) + " -->\n"
        _replace(path, updated, info=directory_info)
    _deleted(history_path, entry_id, timestamp)


def entry_blocks(content: str) -> List[Tuple[HistoryEntry, str]]:
    """Each entry of ``content`` with its block: the heading and its field lines.

    Text between entries that is not a field (an archive's separator or
    header) is left out, so a block holds exactly what the writer rendered.
    """
    out: List[Tuple[HistoryEntry, str]] = []
    positions = [m.start() for m in _HEADER_RE.finditer(content)]
    positions.append(len(content))
    for start, end in zip(positions, positions[1:]):
        lines = content[start:end].splitlines()
        entry = HistoryReader._parse_block(content[start:end])
        if entry is None:
            continue
        kept = [lines[0].rstrip()] + [line.rstrip() for line in lines[1:] if _FIELD_RE.match(line)]
        out.append((entry, "\n".join(kept)))
    return out


def _journal_texts(history_path: str, archive_dir: Optional[str], since_month: Optional[str]) -> List[str]:
    """This machine's journal, oldest first: archives from ``since_month`` on, a pending rotation, history.md.

    ``history.md`` and the pending file are read under the shared history lock;
    the archives after it, without the lock: rotation replaces or creates them
    whole, so an entry that moved meanwhile is read twice (and deduplicated),
    never missed, and a reader never keeps an archive open while rotation runs.
    """
    archive_dir = archive_dir or os.path.join(os.path.dirname(history_path), "history")
    pending = history_path + ".rotating"
    live: List[str] = []
    if os.path.lexists(history_path) or os.path.lexists(pending):
        with _reading(history_path):
            for path in (pending, history_path):
                try:
                    with _open_regular(path, "r", encoding="utf-8", errors="replace") as fh:
                        live.append(fh.read())
                except FileNotFoundError:
                    continue
    older = []
    for name in _archive_names(archive_dir):
        if since_month and name[:7] < since_month:
            continue
        try:
            with _open_regular(os.path.join(archive_dir, name), "r", root=_archive_root(history_path, archive_dir),
                               encoding="utf-8", errors="replace") as fh:
                older.append(fh.read())
        except FileNotFoundError:
            continue
    return older + live


def journal_blocks(
    history_path: str,
    archive_dir: Optional[str] = None,
    since_month: Optional[str] = None,
) -> List[Tuple[HistoryEntry, str]]:
    """Entries of this machine's journal with their blocks (see ``entry_blocks``), oldest file first.

    ``since_month`` (``YYYY-MM``) skips archives of earlier months, which hold
    no entry from that month on.
    """
    out: List[Tuple[HistoryEntry, str]] = []
    for text in _journal_texts(history_path, archive_dir, since_month):
        out.extend(entry_blocks(text))
    return out


def _older_sources(archive_dir: str, machines: MachineHistory):
    """``(bound, side, machine, path)`` of the archives and segments, newest month first.

    ``bound`` is a time no entry of the file reaches: an archive or segment of
    a month holds nothing later than that month (None when the name tells
    nothing, read first). This machine's archives (side 0) come before
    segments (side 1) of the same month.
    """
    out = []
    for name in _archive_names(archive_dir):
        out.append((_month_after(name[:7]), 0, None, os.path.join(archive_dir, name)))
    for label, path in machines.files:
        month = os.path.basename(path)[:7]
        bound = _month_after(month) if re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month) else None
        out.append((bound, 1, label, path))
    out.sort(key=lambda source: source[1])
    out.sort(key=lambda source: source[0] or "~", reverse=True)  # stable: archives stay first
    return out


def _merge_into(chosen: Dict[str, HistoryEntry], machine: Optional[str], entries) -> None:
    """Add entries to a union by id: this machine's journal (machine None) wins, then the later copy."""
    for entry in entries:
        current = chosen.get(entry.id)
        if current is not None:
            if (current.machine is None) != (machine is None):
                if machine is not None:
                    continue
            elif entry.timestamp <= current.timestamp:
                continue
        chosen[entry.id] = replace(entry, machine=machine)


def merge_entries(files) -> List[HistoryEntry]:
    """A union by entry id of ``(machine, entries)`` pairs, oldest first.

    This machine's journal (machine None) wins over a segment; between copies
    from the same side, the later one wins.
    """
    chosen: Dict[str, HistoryEntry] = {}
    for machine, entries in files:
        _merge_into(chosen, machine, entries)
    return sorted(chosen.values(), key=lambda e: (e.timestamp, e.id))


def _machine_filter(machine: Optional[str], machines: Optional[MachineHistory]):
    """A predicate for ``read_history(machine=...)``, or None for every entry.

    ``local`` keeps this workspace's journal; this machine's label also keeps
    what this machine wrote in its other checkouts; another label, that machine's.
    """
    machine = (machine or "").strip()
    if not machine:
        return None
    if machine == "local":
        return lambda entry: entry.machine is None
    if machines is not None and machine == machines.label:
        return lambda entry: entry.machine in (None, machine)
    return lambda entry: entry.machine == machine


def _bare_tag(tag: str) -> str:
    """A tag without its one leading ``#``: the writer adds it, a caller may or may not."""
    return tag[1:] if tag.startswith("#") else tag


def _tag_filter(tag: Optional[str]):
    """A predicate for ``read_history(tag=...)``: entries carrying exactly that tag, or None for every entry."""
    wanted = _bare_tag((tag or "").strip())
    if not wanted:
        return None
    return lambda tags: any(_bare_tag(t) == wanted for t in tags or ())


def _both(first, second):
    """Two optional entry predicates as one, or None when neither filters."""
    if first is None or second is None:
        return first or second
    return lambda entry: first(entry) and second(entry)


class RangeError(ValueError):
    """A ``since`` or ``until`` of ``read_history`` that names no date or time."""


# A date or a time of ISO 8601 in its extended form, whole or cut after any of its parts: a year,
# a month, a day, an hour, a minute or a second. Only a time can name its zone. ASCII digits only:
# without the flag ``\d`` also takes the digits of other scripts, which ``int`` would then read.
_PERIOD = re.compile(
    r"(?P<year>\d{4})(?:-(?P<month>\d{2})(?:-(?P<day>\d{2})"
    r"(?:[Tt ](?P<hour>\d{2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2})(?:\.\d+)?)?)?"
    r"(?P<zone>[Zz]|[+-]\d{2}(?::?[0-5]\d)?)?)?)?)?", re.ASCII)
_SHOWN_BOUND = 40  # characters of a refused bound that its error repeats


def _period(name: str, value: str) -> Tuple[_datetime, _datetime]:
    """The first and the last second, in UTC, of the period that the bound ``value`` names.

    ``2026-12`` is a month, ``2026-12-07`` a day, ``2026-12-07T10`` an hour and a time to the
    second is that second; a fraction of a second is dropped. Without a zone the period is
    UTC's, as the journal's times are; with ``Z`` or an offset it is that zone's. ``name`` is
    the argument, for the error of a value that is no such date or time.
    """
    match = _PERIOD.fullmatch(value)
    try:
        if match is None:
            raise ValueError(value)
        year, month, day, hour, minute, second = (
            None if match[part] is None else int(match[part])
            for part in ("year", "month", "day", "hour", "minute", "second"))
        zone = match["zone"]
        if zone is None or zone in "Zz":
            tzinfo = _dt.timezone.utc
        else:
            offset = _timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]) if len(zone) > 3 else 0)
            tzinfo = _dt.timezone(-offset if zone[0] == "-" else offset)
        # A part that is absent starts its period; one that is written 00 is no month or day,
        # and the constructor refuses it.
        first = _datetime(year, 1 if month is None else month, 1 if day is None else day,
                          hour or 0, minute or 0, second or 0, tzinfo=tzinfo)
        if month is None:
            last = first.replace(month=12, day=31, hour=23, minute=59, second=59)
        elif day is None:
            last = first.replace(day=calendar.monthrange(year, month)[1], hour=23, minute=59, second=59)
        elif hour is None:
            last = first.replace(hour=23, minute=59, second=59)
        elif minute is None:
            last = first.replace(minute=59, second=59)
        elif second is None:
            last = first.replace(second=59)
        else:
            last = first
        return first.astimezone(_dt.timezone.utc), last.astimezone(_dt.timezone.utc)
    except (ValueError, OverflowError):  # no such date, or one its offset moves off the calendar
        shown = value if len(value) <= _SHOWN_BOUND else value[:_SHOWN_BOUND] + "..."
        raise RangeError(f"{name} is an ISO 8601 date or time, whole or cut after a part of it, such as 2026-12, "
                         f"2026-12-07 or 2026-12-07T10:00:00Z; got {shown!r}") from None


def range_bounds(since: Optional[str], until: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """The two bounds of ``read_history(since=..., until=...)`` as the journal's clock reads them.

    ``since`` becomes the first second of the period it names and ``until`` the last second of
    its own, each as the 19 characters ``YYYY-MM-DDTHH:MM:SS`` in UTC that every timestamp the
    writer spells starts with; a blank bound is None. So ``until="2026-12-07"`` reaches the end
    of that day, and ``13:00+03:00`` and ``10:00Z`` are one moment. A bound that names no date
    or time raises ``RangeError``: it is refused, never compared as the text it happens to be.
    """
    since, until = (since or "").strip(), (until or "").strip()
    first = _period("since", since)[0] if since else None
    last = _period("until", until)[1] if until else None
    return (None if first is None else first.isoformat(timespec="seconds")[:19],
            None if last is None else last.isoformat(timespec="seconds")[:19])


def _range_filter(since: Optional[str], until: Optional[str]):
    """A predicate on an entry's timestamp for the bounds ``range_bounds`` returned, or None for every entry.

    Both bounds are inclusive and are compared with the timestamp's own first 19 characters, its
    clock reading without the zone the writer appends.
    """
    if not since and not until:
        return None

    def within(timestamp: str) -> bool:
        clock = timestamp[:19]
        return (not since or clock >= since) and (not until or clock <= until)
    return within


# --- Writer ------------------------------------------------------------------

class HistoryWriter:
    """Append-only writer for ``history.md``."""

    def __init__(
        self,
        history_path: Optional[str] = None,
        archive_dir: Optional[str] = None,
        rotation_kb: int = HISTORY_ROTATION_THRESHOLD_KB,
        dedup_tail: int = HISTORY_DEDUP_TAIL_SIZE,
    ):
        # Resolve defaults lazily via module attribute access so PEP 562 picks
        # up the current client repo root each time (see src/memory/config.py).
        self.history_path = history_path or _memory_config.HISTORY_FILE
        self.archive_dir = archive_dir or (
            os.path.join(os.path.dirname(history_path), "history") if history_path else _memory_config.HISTORY_ARCHIVE_DIR
        )
        self.rotation_kb = rotation_kb
        self.dedup_tail = dedup_tail

    # ------------------------------------------------------------------ public
    def append_entry(
        self,
        intent: str,
        action: str,
        outcome: str,
        files: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        dedupe_action: Optional[str] = None,
        *,
        idempotency_key: Optional[str] = None,
        payload_fingerprint: Optional[str] = None,
        supersede: Optional[Callable[["HistoryEntry"], bool]] = None,
        lock_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Append a single entry; returns a JSON-friendly status dict.

        ``dedupe_action`` replaces ``action`` in the content hash, so a retry that
        differs only in an appended attribution line is still a duplicate.

        ``supersede`` lets a keyed write replace what an earlier write under the same
        ``idempotency_key`` left, instead of answering ``idempotency_conflict`` (#701): it
        gets the newest entry that write left, wherever it is now (``history.md`` or an
        archive), and True replaces every entry under the key with this one under the same
        locks (``replaced`` names the newest); False keeps them and writes nothing (``kept``).
        The new entry goes into ``history.md`` in the same replacement that removes the copies
        there, and archived copies go after it, so a write killed between the two leaves the new
        entry and an older copy, which readers show as the later one and the next write under
        the key removes, never neither. An entry removed on purpose under the key (``withdraw``
        or ``delete_entry``) stays removed: ``withdrawn``. ``lock_timeout`` bounds the wait for
        the journal's locks (``JournalBusy``).
        """
        if supersede is not None and idempotency_key is None:
            raise ValueError("supersede needs an idempotency_key")
        if idempotency_key is not None and (not isinstance(idempotency_key, str)
                                             or not 1 <= len(idempotency_key) <= 256
                                             or not idempotency_key.strip()):
            raise MemoryWriteRejected("invalid_idempotency_key")
        intent = (intent or "").strip()
        action = (action or "").strip()
        outcome = (outcome or "").strip()
        if not (intent and action and outcome):
            return {
                "status": "error",
                "state": "rejected",
                "error": "intent, action, and outcome are all required",
            }

        entry_id = self._compute_entry_hash(intent, (dedupe_action or action).strip(), outcome)

        os.makedirs(os.path.dirname(self.history_path) or ".", exist_ok=True)

        # Commit the entry and its retry receipt in the SAME atomic replacement.
        # The journal is also the recoverable source for indexing and Git export.
        rotated_to: Optional[str] = None
        with _write_locks(self.history_path, lock_timeout):
            if os.path.islink(self.history_path):
                raise MemoryWriteRejected("journal_symlink_unsupported")
            # The journal's directory as the read in _append_locked finds it.
            # The replacement that commits the entry and the rotation after it
            # both reach this directory or refuse.
            directory_info = _journal_directory(self.history_path)
            self._remove_stale_temps_locked(directory_info)
            result, fresh, removed = self._append_locked(
                entry_id, intent, action, outcome, files, tags, metadata,
                idempotency_key, payload_fingerprint, directory_info, supersede,
            )

            # Rotate after the append handle is closed (Windows cannot move an
            # open file) but still inside both locks, so the move/merge cannot
            # race a second writer. The entry is already written: a rotation
            # failure is logged and never turns it into an error.
            try:
                rotated_to = self._maybe_rotate_locked(directory_info)
            except Exception as err:
                key = (self.history_path, getattr(err, "errno", None))
                if key not in _ROTATION_WARNED:
                    _ROTATION_WARNED.add(key)
                    logger.warning("history rotation failed for %s: %s", self.history_path, err)

        # Outside every history lock, and it only schedules the work: sharing the
        # entry waits for the library lock in the sync's own worker, never here.
        for gone in removed:
            _deleted(self.history_path, gone.id, gone.timestamp)
        if fresh:
            _appended(self.history_path, result["entry_id"])
        elif idempotency_key is not None:
            # Reconcile after a lost commit notification, but do not classify an
            # old/replayed (possibly deleted) entry as newly approved for sharing.
            _appended(self.history_path, None)
        if rotated_to and idempotency_key is None:
            result["rotated_to"] = rotated_to
        return result

    def _key_digest(self, idempotency_key: str) -> str:
        """The digest a keyed write's receipt carries: the key within this journal."""
        scope = os.path.normcase(os.path.realpath(self.history_path))
        return hashlib.sha256(json.dumps(
            ["log_interaction/v1", scope, idempotency_key], ensure_ascii=False,
        ).encode("utf-8")).hexdigest()

    def _keyed_texts(self, content: str, journal_info, needle: Optional[str] = None):
        """``([(path, text, identity)], archive_info)``: ``history.md`` as read (``content``), a
        pending rotation and the archives, which a keyed write searches for its receipt; with
        ``needle`` (a keyed write's entry id, which begins its key digest), only those that hold it.

        A file without ``needle`` holds neither an entry with that id nor an intact receipt of that
        key, so it is not decoded or parsed: a substring search of its bytes keeps the turn-log
        hook's write and withdrawal under the journal's locks near the time of an unkeyed append,
        however many archives there are (#701 review). ``log_interaction``'s keyed retries search
        without it, since a receipt cut short before its digest fails them (MEM-01). Synced
        segments are another writer's data, not this acceptance scope. ``archive_info`` is the
        archive directory's identity, checked before the archives are read, so a receipt replayed
        from one is synced, and an archive rewritten, in the directory that read checked.
        """
        texts = [(self.history_path, content, journal_info)] if needle is None or needle in content else []
        archives = _archive_names(self.archive_dir, strict=True)
        archive_info = _checked_directory(self.archive_dir) if archives else None
        pending = self.history_path + ".rotating"
        wanted = needle.encode("utf-8") if needle is not None else b""
        for path in [pending] + [os.path.join(self.archive_dir, name) for name in archives]:
            try:
                with _open_regular(path, "rb", root=(None if path == pending
                                                     else _archive_root(self.history_path, self.archive_dir))) as fh:
                    data = fh.read()
                    if wanted in data:
                        texts.append((path, data.decode("utf-8", "surrogateescape"), os.fstat(fh.fileno())))
            except FileNotFoundError:
                continue
        return texts, archive_info

    @staticmethod
    def _keyed_entries(texts, key_digest: str, entry_id: str, *, strict: bool = False):
        """``(holders, keyed, bare)`` in ``texts``: ``(index, entry)`` of every entry with
        ``entry_id``, ``(index, entry, receipt)`` of every entry that carries the receipt of
        ``key_digest``, and ``(index, receipt)`` of that key's receipts kept without their entry
        (``strict``: see ``_comment_receipts``)."""
        holders, keyed, bare = [], [], []
        for index, (_path, text, _info) in enumerate(texts):
            for entry in HistoryReader._parse(text):
                if entry.id == entry_id:
                    holders.append((index, entry))
                receipt = entry_metadata(entry).get("_agents_write")
                if isinstance(receipt, dict) and receipt.get("key_digest") == key_digest:
                    keyed.append((index, entry, receipt))
            bare.extend((index, receipt) for receipt in _comment_receipts(text, strict=strict)
                        if receipt.get("key_digest") == key_digest)
        return holders, keyed, bare

    def _removing(self, texts, items, change):
        """``change()``, the journal change that removes ``items`` (``(index, entry, ...)`` of entries
        parsed from ``texts``), after sync heard of them (``_deleting``). When the record or the
        change raises, sync hears again of those their file still holds (``_not_deleting``), so a
        write that failed, such as one on a full disk, or an interruption inside the record, takes no
        entry out of the shared history while this journal keeps it (#701 reviews); the error goes on.
        A record that was there before this write, left by one interrupted inside its change, stays:
        taking it back would leave that entry shared (#773 review)."""
        earlier = _recorded(self.history_path, [item[1] for item in items])
        try:
            _deleting(self.history_path, [item[1] for item in items])
            return change()
        except BaseException:
            _not_deleting(self.history_path, [item[1] for item in items
                                              if (item[1].id, item[1].timestamp) not in earlier
                                              and self._holds(texts[item[0]][0], item[1], texts[item[0]][2])])
            raise

    def _holds(self, path: str, entry: "HistoryEntry", identity=None) -> bool:
        """Whether the file at ``path`` still holds ``entry``'s heading. A file that cannot be read
        holds it only while it is the file the entry was read from (``identity``, its ``fstat``): a
        change that failed after its new file was moved in removed the entry, so its record stays
        (#701 review: taking it back left the first answer shared for good)."""
        live = path in (self.history_path, self.history_path + ".rotating")
        try:
            with _open_regular(path, encoding="utf-8", errors="surrogateescape", newline="",
                               root=None if live else _archive_root(self.history_path, self.archive_dir)) as fh:
                content = fh.read()
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return _unchanged(path, identity)
        return any(header.group("id") == entry.id and header.group("ts") == entry.timestamp
                   for header in _HEADER_RE.finditer(content))

    def _remove_keyed(self, texts, keyed, directory_info, archive_info) -> List["HistoryEntry"]:
        """Remove the ``keyed`` entries from their files, keeping each one's receipt in its place,
        and return them. ``texts`` are those the entries were parsed from."""
        by_file: Dict[int, List[Tuple["HistoryEntry", Dict[str, Any]]]] = {}
        for index, entry, receipt in keyed:
            by_file.setdefault(index, []).append((entry, receipt))
        removed = []
        for index, pairs in by_file.items():
            path, text, _ = texts[index]
            for entry, receipt in pairs:
                text = without_entry(text, entry.id, entry.timestamp) + _receipt_comment(receipt)
            _replace(path, text, info=directory_info if path == self.history_path else archive_info)
            removed.extend(entry for entry, _ in pairs)
        return removed

    def _merge_pending_first(self) -> None:
        """Merge a rotation an interruption left pending into its archive, as the next rotation
        would; only that merge may change the pending file (``delete_entry`` refuses it)."""
        pending = self.history_path + ".rotating"
        if os.path.lexists(pending):
            self._merge_pending_locked(pending)

    def _remove_stale_temps_locked(self, directory_info) -> None:
        """Remove what killed writes left beside ``history.md`` and in the archive directory:
        ``.history.md.<16 hex digits>.tmp`` and ``history/.<month>.md.<16 hex digits>.tmp``. The
        caller holds the journal's write locks."""
        name = os.path.basename(self.history_path)
        _remove_stale_temps(os.path.dirname(self.history_path) or ".", directory_info,
                            lambda target: target == name)
        try:
            archive_info = _checked_directory(self.archive_dir)
        except OSError:
            return
        _remove_stale_temps(self.archive_dir, archive_info, lambda target: bool(_ARCHIVE_NAME.fullmatch(target)))

    def _append_locked(self, entry_id, intent, action, outcome, files, tags, metadata,
                       idempotency_key, payload_fingerprint, directory_info, supersede=None):
        """``(result, fresh, removed)``: what ``append_entry`` answers, whether an entry was
        written, and the entries removed under its key, which the sync hears of."""
        # The identity of each file read here goes with its text, so a replay
        # syncs the very file whose bytes held the receipt or refuses.
        journal_info = None
        try:
            with _open_regular(self.history_path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
                content = fh.read()
                journal_info = os.fstat(fh.fileno())
        except FileNotFoundError:
            content = self._render_header()
        if not content:
            content = self._render_header()
        metadata = dict(metadata or {})
        key_digest = None
        replacing: List[Tuple[int, "HistoryEntry", Dict[str, Any]]] = []
        texts: List[Tuple[str, str, Any]] = []
        archive_info = None
        if idempotency_key is not None:
            key_digest = self._key_digest(idempotency_key)
            payload_digest = payload_fingerprint or hashlib.sha256(json.dumps(
                [intent, action, outcome, files or [], tags or [], metadata],
                sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            if supersede is not None:
                # What this write may replace must sit in a file it may rewrite.
                self._merge_pending_first()
            entry_id = key_digest[:12]  # Preserve the v1 Personal/Git id format.
            texts, archive_info = self._keyed_texts(content, journal_info,
                                                    entry_id if supersede is not None else None)
            # A write that may replace reads leniently: it is the turn-log hook's (#701 review).
            holders, keyed, bare = self._keyed_entries(texts, key_digest, entry_id, strict=supersede is None)
            found = [(index, entry, receipt) for index, entry, receipt in keyed] + [
                (index, None, receipt) for index, receipt in bare]
            if supersede is not None and bare:
                # Withdrawn on purpose: a retry of an earlier write whose archived copy still holds its
                # receipt finishes the withdrawal instead of replaying that copy (#773 review).
                found = []
            newest = max(keyed, key=lambda item: item[1].timestamp)[1] if keyed else None
            for index, entry, receipt in found:
                if receipt.get("payload_digest") == payload_digest and isinstance(receipt.get("result"), dict):
                    # A prior call could have died between replace and directory
                    # sync. Establish durability again before replaying its receipt.
                    path, _text, file_info = texts[index]
                    live = path in (self.history_path, self.history_path + ".rotating")
                    _sync_recorded(path, directory_info if live else archive_info,
                                   root=None if live else _archive_root(self.history_path, self.archive_dir),
                                   expected=file_info)
                    removed = []
                    others = [item for item in keyed if item[1] is not entry]
                    if supersede is not None and others and entry is newest:
                        # A write killed between its new entry and the removal of the copy it
                        # replaced left that copy: this write under the key removes it, keeping
                        # receipts only where the key was withdrawn. Only a retry of the newest
                        # entry does: a retry of an older one replays its receipt and removes
                        # nothing (#773 review: it deleted the corrected answer).
                        removed = self._removing(texts, others, lambda: (
                            self._remove_keyed(texts, others, directory_info, archive_info) if entry is None
                            else self._remove_copies(texts, others, directory_info, archive_info)))
                    return {**receipt["result"], "path": self.history_path}, False, removed
            if found and supersede is None:
                raise MemoryWriteRejected("idempotency_conflict")
            if bare:
                # Removed on purpose: a later write under the key must not bring it back, and a
                # copy that an interrupted removal left goes as well.
                removed = self._removing(
                    texts, keyed, lambda: self._remove_keyed(texts, keyed, directory_info, archive_info))
                return {"status": "withdrawn", "entry_id": entry_id, "path": self.history_path,
                        "state": "durably_accepted"}, False, removed
            if keyed:
                newest = max(keyed, key=lambda item: item[1].timestamp)[1]
                if not supersede(newest):
                    return {"status": "kept", "entry_id": newest.id, "timestamp": newest.timestamp,
                            "path": self.history_path, "state": "durably_accepted"}, False, []
                replacing = keyed
                for index, entry, _receipt in keyed:
                    if texts[index][0] == self.history_path:
                        # Without its receipt: the entry written below carries the key's receipt now.
                        content = without_entry(content, entry.id, entry.timestamp)
            replaced = {(index, entry.id, entry.timestamp) for index, entry, _receipt in replacing}
            if any((index, entry.id, entry.timestamp) not in replaced for index, entry in holders):
                raise MemoryWriteRejected("idempotency_collision")
        else:
            entries = HistoryReader._parse(content)
            complete_duplicate = False
            for entry in entries[-self.dedup_tail:]:
                if entry.id != entry_id:
                    continue
                if (entry.action and entry.intent == " ".join(intent.split())
                        and entry.outcome == " ".join(outcome.split())):
                    complete_duplicate = True
                elif (not entry.intent or not entry.action or not entry.outcome
                      or (entry.intent == " ".join(intent.split())
                          and " ".join(outcome.split()).startswith(entry.outcome))):
                    # Old append-in-place versions could leave a valid heading
                    # with missing/truncated fields. Do not acknowledge that as
                    # the complete write the caller is retrying.
                    content = without_entry(content, entry.id, entry.timestamp)
                else:
                    # A complete different entry is not evidence of a torn append.
                    raise MemoryWriteRejected("history_entry_conflict")
            if complete_duplicate:
                _sync_recorded(self.history_path, directory_info, expected=journal_info)
                return {"status": "duplicate", "entry_id": entry_id, "path": self.history_path,
                        "state": "durably_accepted"}, False, []

        timestamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        if replacing:
            timestamp = _later_than(timestamp, [entry.timestamp for _index, entry, _receipt in replacing])
        result = {"status": "recorded", "entry_id": entry_id, "path": self.history_path,
                  "timestamp": timestamp, "state": "durably_accepted"}
        if "answer_timestamp" in metadata:
            result["answer_timestamp"] = metadata["answer_timestamp"]
        if key_digest is not None:
            metadata["_agents_write"] = {"version": 1, "key_digest": key_digest,
                                        "payload_digest": payload_digest,
                                        "result": {key: value for key, value in result.items() if key != "path"}}
        block = self._render_entry(entry_id, timestamp, intent, action, outcome, files, tags, metadata)
        # Sync hears of what goes before anything changes, so the record survives a kill after it.
        # The new entry first, in the replacement that also drops history.md's older copies.
        self._removing(texts, replacing, lambda: _replace(self.history_path, content + block, info=directory_info))
        removed = [entry for _index, entry, _receipt in replacing]
        if replacing:  # after the receipt: a replay must not report it again
            newest = max(removed, key=lambda entry: entry.timestamp)
            result["replaced"] = {"entry_id": newest.id, "timestamp": newest.timestamp}
            archived = [(index, entry, {}) for index, entry, _receipt in replacing
                        if texts[index][0] != self.history_path]
            try:
                # Then the archived copies, without their receipts. A failure here leaves an older
                # copy that readers rank below the new entry and the next write under the key removes.
                self._remove_copies(texts, archived, None, archive_info)
            except OSError as error:
                logger.warning("an older copy of a replaced entry stays in an archive of %s: %s",
                               self.history_path, error)
        return result, True, removed

    def _remove_copies(self, texts, copies, directory_info, archive_info) -> List["HistoryEntry"]:
        """Remove superseded ``copies`` (``(index, entry, receipt)``) from their files without
        keeping receipts, since the entry that replaced them carries the key's receipt; return them."""
        by_file: Dict[int, List["HistoryEntry"]] = {}
        for index, entry, _ in copies:
            by_file.setdefault(index, []).append(entry)
        for index, entries in by_file.items():
            path, text, _ = texts[index]
            for entry in entries:
                text = without_entry(text, entry.id, entry.timestamp)
            _replace(path, text, info=directory_info if path == self.history_path else archive_info)
        return [entry for _, entry, _ in copies]

    def withdraw(self, idempotency_key: str, *, lock_timeout: Optional[float] = None) -> Dict[str, Any]:
        """Remove every entry a keyed append wrote under ``idempotency_key`` (#701).

        Each one's receipt stays in its file, as ``delete_entry`` keeps it, so no later append
        under the key writes the entry again (``withdrawn``, naming the newest). ``absent`` when
        no entry holds the key's receipt. ``lock_timeout`` bounds the wait for the journal's
        locks (``JournalBusy``).
        """
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise MemoryWriteRejected("invalid_idempotency_key")
        # Nothing to search, and no lock file to create, in a directory that never held a journal.
        # A first rotation moves history.md to the pending file before the archive directory
        # exists, so the pending file counts too (#701 review).
        if not (os.path.lexists(self.history_path) or os.path.lexists(self.history_path + ".rotating")
                or os.path.isdir(self.archive_dir)):
            return {"status": "absent"}
        key_digest = self._key_digest(idempotency_key)
        with _write_locks(self.history_path, lock_timeout):
            directory_info = _journal_directory(self.history_path)
            self._remove_stale_temps_locked(directory_info)
            self._merge_pending_first()
            try:
                with _open_regular(self.history_path, encoding="utf-8", errors="surrogateescape",
                                   newline="") as fh:
                    content, journal_info = fh.read(), os.fstat(fh.fileno())
            except FileNotFoundError:
                content, journal_info = "", None
            texts, archive_info = self._keyed_texts(content, journal_info, key_digest[:12])
            _holders, keyed, _bare = self._keyed_entries(texts, key_digest, key_digest[:12])
            removed = self._removing(
                texts, keyed, lambda: self._remove_keyed(texts, keyed, directory_info, archive_info))
        if not removed:
            return {"status": "absent"}
        for entry in removed:
            _deleted(self.history_path, entry.id, entry.timestamp)
        newest = max(removed, key=lambda entry: entry.timestamp)
        return {"status": "withdrawn", "entry_id": newest.id, "timestamp": newest.timestamp}

    def append_existing(self, entry: "HistoryEntry") -> Dict[str, Any]:
        """Append an entry kept elsewhere as it is: its id, time, fields and metadata (#292).

        Moving the fallback journal's entries into a project uses it. A journal that already
        holds the id, in ``history.md`` or an archive, keeps its own copy: ``duplicate``.
        """
        if entry.id in {known.id for known in HistoryReader(self.history_path, self.archive_dir).journal_entries()}:
            return {"status": "duplicate", "entry_id": entry.id, "path": self.history_path}
        os.makedirs(os.path.dirname(self.history_path) or ".", exist_ok=True)
        with _WRITE_LOCK, file_lock(_sidecar(self.history_path)):
            directory_info = _journal_directory(self.history_path)
            if not os.path.lexists(self.history_path):
                _replace(self.history_path, self._render_header(), info=directory_info)
            with _open_regular(self.history_path, "r+", encoding="utf-8", newline="") as fh:
                try:
                    _lock_exclusive(fh)
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(self._render_header())
                        fh.flush()
                    if self._is_duplicate_from_handle(fh, entry.id):
                        return {"status": "duplicate", "entry_id": entry.id, "path": self.history_path}
                    fh.write(self._render_entry(entry.id, entry.timestamp, entry.intent, entry.action,
                                                entry.outcome, entry.files, entry.tags, entry.metadata))
                    fh.flush()
                    os.fsync(fh.fileno())
                finally:
                    _unlock(fh)
            try:
                self._maybe_rotate_locked(directory_info)
            except Exception as err:
                logger.warning("history rotation failed for %s: %s", self.history_path, err)
        _appended(self.history_path, entry.id)
        return {"status": "recorded", "entry_id": entry.id, "path": self.history_path, "timestamp": entry.timestamp}

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _compute_entry_hash(intent: str, action: str, outcome: str) -> str:
        h = hashlib.sha256()
        h.update(intent.encode("utf-8"))
        h.update(b"\x1f")
        h.update(action.encode("utf-8"))
        h.update(b"\x1f")
        h.update(outcome.encode("utf-8"))
        return h.hexdigest()[:12]

    def _render_header(self) -> str:
        repo_name = os.path.basename(os.path.dirname(os.path.abspath(self.history_path))) or "repo"
        timestamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        return (
            "---\n"
            f"repo: {repo_name}\n"
            f"created: {timestamp}\n"
            f"format_version: {HISTORY_FORMAT_VERSION}\n"
            "---\n"
        )

    @staticmethod
    def _render_entry(
        entry_id: str,
        timestamp: str,
        intent: str,
        action: str,
        outcome: str,
        files: Optional[List[str]],
        tags: Optional[List[str]],
        metadata: Optional[Dict[str, Any]],
    ) -> str:
        # Collapse newlines to spaces so multi-line raw query/response
        # doesn't break the single-line **Field:** format that the parser expects.
        def _oneline(s: str) -> str:
            return " ".join(s.split())

        lines = [
            "",  # blank separator before the heading
            f"## {timestamp} | {entry_id}",
            f"**Intent:** {_oneline(intent)}",
            f"**Action:** {_oneline(action)}",
            f"**Outcome:** {_oneline(outcome)}",
        ]
        if files:
            lines.append(f"**Files:** {', '.join(_oneline(f) for f in files)}")
        if tags:
            normalized = [_oneline(t) for t in tags]
            normalized = [t if t.startswith("#") else f"#{t}" for t in normalized]
            lines.append(f"**Tags:** {' '.join(normalized)}")
        if metadata:
            lines.append(f"**Meta:** {_one_line_json(metadata)}")
        lines.append("")  # trailing newline
        return "\n".join(lines) + "\n"

    def _is_duplicate_from_handle(self, fh, entry_id: str) -> bool:
        """Tail-scan the last ``self.dedup_tail`` entry IDs using the
        already-open file handle (avoids opening a second fd under the lock)."""
        pos = fh.tell()
        fh.seek(0)
        content = fh.read()
        fh.seek(pos)
        ids = _HEADER_RE.findall(content)
        recent = [match[1] for match in ids[-self.dedup_tail:]]
        return entry_id in recent

    def _maybe_rotate_locked(self, directory_info) -> Optional[str]:
        """Move ``history.md`` to ``history/YYYY-MM.md`` if it is too large.

        MUST be called while the caller still holds the exclusive lock on
        ``history.md`` — otherwise concurrent writers could race with the
        move/merge step. ``directory_info`` is the identity the caller took of
        the journal's directory before its own read and write; the move to
        ``.rotating`` and the fresh journal both reach that directory or refuse.

        Returns the archive path if rotation happened, else ``None``.
        """
        # A pending file left by an interrupted rotation is merged first, before
        # any early return, so its entries never stay hidden or get overwritten.
        pending = self.history_path + ".rotating"
        if os.path.lexists(pending):
            self._merge_pending_locked(pending)
        if not os.path.lexists(self.history_path):
            return None
        size_kb = os.path.getsize(self.history_path) / 1024
        if size_kb < self.rotation_kb:
            return None

        # Keep a durable recovery source until even a first archive is synced.
        # A failed merge may already have replaced the archive. Do not restore
        # pending to live and append to it: that would defeat suffix recovery.
        # Readers include pending, and the next rotation recovers it first.
        # The move goes through the directory the append checked, not its name:
        # by name, a directory swapped in after the append's commit would have
        # its own journal moved aside and merged instead.
        directory = os.path.dirname(self.history_path) or "."
        message = "journal directory changed before it was rotated"
        with _anchored_dir(directory, directory_info, message) as dir_fd:
            if dir_fd is None:
                _refuse_swapped_dir(directory, directory_info, message)
            _move_onto(directory, os.path.basename(self.history_path), os.path.basename(pending), dir_fd)
            _sync_moved(directory, dir_fd)
        archive_path = self._merge_pending_locked(pending)

        # Recreate fresh history.md with header pointing at the archive.
        _replace(self.history_path, self._render_header() + (
                f"\n> Previous entries archived to "
                f"`{os.path.relpath(archive_path, os.path.dirname(self.history_path))}` "
                f"on {_dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds')}.\n"
            ), info=directory_info)

        return archive_path

    @staticmethod
    def _discard_pending(pending: str) -> None:
        """Remove or safely empty an already-archived pending file, never raising.

        The archive holds the payload at this point, so a cleanup failure must
        not look like a failed merge: a leftover payload is recognized by
        `_archive_ends_with` and skipped on the next recovery.
        """
        try:
            os.unlink(pending)
            _sync_directory(os.path.dirname(pending) or ".")
            return
        except OSError:
            pass
        try:
            with _open_regular(pending, "r+b") as stream:
                stream.truncate(0)
                stream.flush()
                os.fsync(stream.fileno())
        except FileNotFoundError:
            pass  # The unlink succeeded but syncing the directory failed.
        except OSError as err:
            key = (pending, getattr(err, "errno", None))
            if key not in _ROTATION_WARNED:
                _ROTATION_WARNED.add(key)
                logger.warning("could not clear archived pending file %s: %s", pending, err)

    @staticmethod
    def _archive_ends_with(archive_path: str, payload: str, *, root=None):
        """The archive's identity when it already ends with ``payload``, else None.

        A read that fails is not a mismatch: answering "not archived" for it
        would append the payload a second time once the merge's own copy
        succeeds, so the error propagates and the pending file waits for the
        next attempt. The identity lets the sync that follows refuse a file
        replaced since this read.
        """
        data = payload.encode("utf-8", errors="surrogateescape")
        with _open_regular(archive_path, "rb", root=root) as fh:
            size = fh.seek(0, os.SEEK_END)
            if size < len(data):
                return None
            fh.seek(size - len(data))
            return os.fstat(fh.fileno()) if fh.read() == data else None

    def _merge_pending_locked(self, pending: str) -> str:
        """Append the pending file to its month's archive, then empty it.

        The archive is rebuilt in a temporary file and replaced atomically, so a
        failure or crash cannot leave partial content. Returns the archive path.
        """
        # Suffix recovery compares bytes; universal newline conversion would
        # turn an already archived CRLF payload into a second, different copy.
        with _open_regular(pending, "r", encoding="utf-8", errors="surrogateescape", newline="") as src:
            payload = src.read()
        if not payload:
            # Emptied after an archived merge: nothing to add to the archive.
            try:
                os.unlink(pending)
            except OSError:
                pass
            return ""
        matches = _HEADER_RE.findall(payload)
        month = (max(match[0] for match in matches) if matches else _dt.datetime.now(_dt.timezone.utc).isoformat())[:7]
        os.makedirs(self.archive_dir, exist_ok=True)
        archive_dir_info = os.lstat(self.archive_dir)
        _regular_kind(archive_dir_info, directory=True)
        _sync_directory(os.path.dirname(self.archive_dir) or ".")
        archive_path = os.path.join(self.archive_dir, f"{month}.md")
        # os.path.exists follows the link, so a dangling archive symlink reads as
        # absent: the replace below would overwrite the link itself while this
        # append reports the entry as recorded. Decide from the entry instead,
        # and let a link or a special file raise rather than be replaced.
        try:
            _regular_kind(os.lstat(archive_path))
        except FileNotFoundError:
            existed = False
        else:
            existed = True
        archive_root = _archive_root(self.history_path, self.archive_dir)
        archived = self._archive_ends_with(archive_path, payload, root=archive_root) if existed else None
        if archived is not None:
            # A crash after the append but before the unlink: already archived.
            # Synced in the directory checked above, as the file that read showed,
            # as a replayed receipt is.
            _sync_recorded(archive_path, archive_dir_info, root=archive_root, expected=archived)
            self._discard_pending(pending)
            return archive_path
        # Build the merged archive beside the real one and replace it in one
        # step: a crash or error at any point leaves the archive as it was, and
        # the pending file is only emptied after the replace.
        archive_name = os.path.basename(archive_path)
        moved = "journal archive directory changed while rotating"
        with _anchored_dir(self.archive_dir, archive_dir_info, moved) as dir_fd:
            if dir_fd is None:
                # Windows takes no directory descriptor, so the temporary file is
                # created by name: re-identify the directory first, or the whole
                # merged archive would be written into a substituted target
                # before the check at the move refused it.
                _refuse_swapped_dir(self.archive_dir, archive_dir_info, moved)
            fd, temp = _temp_beside(self.archive_dir, archive_name, dir_fd)
            try:
                stream = os.fdopen(fd, "wb")
                fd = None  # stream owns the descriptor, including on a later write failure.
                with stream as dst:
                    if existed:
                        with _open_regular(archive_path, "rb", root=archive_root) as old:
                            shutil.copyfileobj(old, dst)
                        dst.write(b"\n\n<!-- merged on rotation -->\n\n")
                    dst.write(payload.encode("utf-8", errors="surrogateescape"))
                    dst.flush()
                    os.fsync(dst.fileno())
                if dir_fd is None:
                    # The move reaches the directory by name too: re-identify it
                    # immediately before, and refuse a swap rather than send the
                    # archive to the link's target. Elsewhere the descriptor above
                    # holds the directory itself and there is no window.
                    _refuse_swapped_dir(self.archive_dir, archive_dir_info, moved)
                _move_onto(self.archive_dir, temp, archive_name, dir_fd)
                _sync_moved(self.archive_dir, dir_fd)
            except Exception:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                _discard_temp(self.archive_dir, temp, dir_fd)
                raise
        self._discard_pending(pending)
        return archive_path

    def _read_newest_timestamp(self) -> Optional[str]:
        try:
            with _open_regular(self.history_path, "r", encoding="utf-8") as fh:
                content = fh.read()
        except FileNotFoundError:
            return None
        matches = _HEADER_RE.findall(content)
        if not matches:
            return None
        return max(match[0] for match in matches)  # the newest, wherever it is in the file


# --- Reader ------------------------------------------------------------------

class HistoryReader:
    """Parses ``history.md`` and serves recency/since/until/tag queries."""

    def __init__(self, history_path: Optional[str] = None, archive_dir: Optional[str] = None):
        self.history_path = history_path or _memory_config.HISTORY_FILE
        self.archive_dir = archive_dir or os.path.join(os.path.dirname(self.history_path), "history")

    def read_all(self) -> List[HistoryEntry]:
        """The entries of ``history.md`` alone, in file order.

        Reads under the shared history lock (``_reading``).
        """
        if not os.path.lexists(self.history_path):
            return []
        with _reading(self.history_path):
            return self._read_unlocked()

    def _read_unlocked(self) -> List[HistoryEntry]:
        """``read_all`` for a caller that already holds the history lock."""
        try:
            with _open_regular(self.history_path, "r", encoding="utf-8") as fh:
                content = fh.read()
        except FileNotFoundError:
            return []
        return self._parse(content)

    def _live_files(self) -> List[Tuple[str, str, Tuple[HistoryEntry, ...]]]:
        """``(path, sha256, entries)`` of a pending rotation and ``history.md``, under the shared lock."""
        pending = self.history_path + ".rotating"
        if not (os.path.lexists(self.history_path) or os.path.lexists(pending)):
            return []
        out = []
        with _reading(self.history_path):
            for path in (pending, self.history_path):
                parsed = parsed_file(path)
                if parsed is not None:
                    out.append((path, parsed[0], parsed[1]))
        return out

    def _older_file(self, machine: Optional[str], path: str, deleted: FrozenSet[Tuple[str, str]] = frozenset()):
        """``(sha256, entries)`` of an archive or segment; an unreadable segment is skipped, an archive is not.

        A segment's last block without its ``**Machine:**`` line was cut short by a crash or a full
        disk on the machine that writes it; it is left out until that machine writes it again whole.
        A segment's copy of a ``deleted`` entry is left out as well.
        """
        if machine is None:
            return parsed_file(path, root=_archive_root(self.history_path, self.archive_dir))
        try:
            parsed = parsed_file(path)
        except OSError:
            return None
        if parsed is not None and parsed[1] and parsed[1][-1].machine is None:
            parsed = parsed[0], parsed[1][:-1]
        if parsed is not None and deleted:
            parsed = parsed[0], tuple(e for e in parsed[1] if (e.id, e.timestamp) not in deleted)
        return parsed

    def merged_files(self, machines: MachineHistory) -> List[Tuple[Optional[str], str, str, Tuple[HistoryEntry, ...]]]:
        """``(machine, path, sha256, entries)`` of every file of the merged history.

        ``history.md`` and a pending rotation are read under the shared history
        lock, the archives after it (rotation replaces or creates them whole, so
        an entry that moved meanwhile is read twice and deduplicated, never
        missed) and the segments without any history lock.
        """
        files = [(None, path, digest, entries) for path, digest, entries in self._live_files()]
        for _bound, _side, machine, path in _older_sources(self.archive_dir, machines):
            parsed = self._older_file(machine, path, machines.deleted)
            if parsed is not None:
                files.append((machine, path, parsed[0], parsed[1]))
        return files

    def journal_entries(self) -> List[HistoryEntry]:
        """This checkout's whole journal (``history.md``, a pending rotation, ``history/*.md``), parsed once per change."""
        entries = [entry for _, _, items in self._live_files() for entry in items]
        for name in _archive_names(self.archive_dir):
            parsed = parsed_file(os.path.join(self.archive_dir, name), root=_archive_root(self.history_path, self.archive_dir))
            if parsed is not None:
                entries.extend(parsed[1])
        return entries

    def search_entries(self) -> List[HistoryEntry]:
        """The entries a ``HistoryStore`` search ranks, with their metadata, which its rows lack.

        With the user library sync set up for the repository that is the merged history, else
        ``history.md`` (with a pending rotation, which the index does not hold). Read through the
        parse cache, as the index's own check reads them.
        """
        machines = _machine_history(self.history_path)
        if machines is not None:
            return self.read_merged(machines)
        return [entry for _path, _digest, entries in self._live_files() for entry in entries]

    def read_merged(self, machines: MachineHistory) -> List[HistoryEntry]:
        """Every entry of the merged history, oldest first; see ``merge_entries``."""
        return merge_entries((machine, entries) for machine, _, _, entries in self.merged_files(machines))

    def read_recent(
        self,
        limit: int = 20,
        since: Optional[str] = None,
        machine: Optional[str] = None,
        tag: Optional[str] = None,
        until: Optional[str] = None,
    ) -> List[HistoryEntry]:
        """Newest-first list, optionally within ``since`` and ``until`` (ISO timestamp prefixes).

        The list is this checkout's journal (``history.md``, a pending rotation and
        ``history/*.md``) and, with the user library sync set up for this repository,
        the synced segments too, one entry per id (see ``merge_entries``), read
        newest month first until ``limit`` is filled. ``machine`` filters as
        ``_machine_filter`` says, ``tag`` as ``_tag_filter``, and the two bounds as
        ``range_bounds`` reads them, which raises ``RangeError`` for one that is no date.
        """
        limit = max(1, limit) if limit > 0 else 20
        machines = _machine_history(self.history_path)
        tags = _tag_filter(tag)
        since, until = range_bounds(since, until)
        within = _range_filter(since, until)
        keep = _both(_both(_machine_filter(machine, machines), tags and (lambda entry: tags(entry.tags))),
                     within and (lambda entry: within(entry.timestamp)))
        # Without sync, the archives alone: a record a later run looks for may have been rotated (#584).
        entries = self._recent_merged(machines or MachineHistory(""), limit, since, keep)
        if keep is not None:
            entries = [e for e in entries if keep(e)]
        entries.sort(key=lambda e: e.timestamp, reverse=True)
        return entries[:limit]

    def find(self, entry_id: str) -> Optional[HistoryEntry]:
        """The entry with ``entry_id`` as a merged read shows it (see ``merge_entries``), or None.

        Looks through this checkout's whole journal (``history.md``, a pending rotation and
        ``history/*.md``), so an entry that rotation archived is still found, and with the user
        library sync set up for this repository through the synced segments too. Files are read
        newest month first, and the search stops at this checkout's own copy, which wins over a
        segment's. A segment that cannot be read is skipped; an archive of this checkout that
        cannot be read raises, so a refused read is never reported as "no such entry".
        """
        chosen: Dict[str, HistoryEntry] = {}
        for _path, _digest, entries in self._live_files():
            _merge_into(chosen, None, [e for e in entries if e.id == entry_id])
        machines = _machine_history(self.history_path) or MachineHistory("")
        for bound, side, machine, path in _older_sources(self.archive_dir, machines):
            found = chosen.get(entry_id)
            if found is not None and bound is not None and bound <= found.timestamp:
                # Neither this file nor an older one holds a later copy: this checkout's copy is
                # final, and a segment's can still lose only to this checkout's (an archive's).
                if found.machine is None:
                    break
                if side == 1:
                    continue
            # _older_file already skips an unreadable synced segment and
            # returns None, so the only error that reaches here belongs to this
            # checkout's own archive. Swallowing it would answer a lookup with
            # an empty success, or with a segment's older copy, exactly when a
            # guarded read refused a substituted archive. It is raised instead.
            parsed = self._older_file(machine, path, machines.deleted)
            if parsed is not None:
                _merge_into(chosen, machine, [e for e in parsed[1] if e.id == entry_id])
        return chosen.get(entry_id)

    def _recent_merged(self, machines: MachineHistory, limit: int, since: Optional[str], keep) -> List[HistoryEntry]:
        """The merged entries that can be among the ``limit`` newest kept ones.

        Months are read newest first; once ``limit`` kept entries are newer than
        everything an older file can hold, the older files are not read. (An
        entry in both this machine's journal and a newer segment may then show
        the segment's copy: the journal copy is older than every entry shown.)
        ``keep`` already holds the caller's ``since`` and ``until``; ``since`` is
        passed as well because no file older than it needs reading.
        """
        chosen: Dict[str, HistoryEntry] = {}
        for _path, _digest, entries in self._live_files():
            _merge_into(chosen, None, entries)

        def enough(bound: str) -> bool:
            if since and bound <= since:
                return True
            times = sorted((e.timestamp for e in chosen.values() if keep is None or keep(e)), reverse=True)
            return len(times) >= limit and bound <= times[limit - 1]

        sources = _older_sources(self.archive_dir, machines)
        index = 0
        while index < len(sources):
            bound = sources[index][0]
            if bound is not None and enough(bound):
                break
            while index < len(sources) and sources[index][0] == bound:
                _bound, _side, source_machine, path = sources[index]
                parsed = self._older_file(source_machine, path, machines.deleted)
                if parsed is not None:
                    _merge_into(chosen, source_machine, parsed[1])
                index += 1
        return list(chosen.values())

    # ------------------------------------------------------------------ parser
    @staticmethod
    def _parse(content: str) -> List[HistoryEntry]:
        # Split content on heading boundaries while keeping the headings.
        positions = [m.start() for m in _HEADER_RE.finditer(content)]
        if not positions:
            return []
        positions.append(len(content))
        out: List[HistoryEntry] = []
        for i in range(len(positions) - 1):
            block = content[positions[i] : positions[i + 1]]
            entry = HistoryReader._parse_block(block)
            if entry:
                out.append(entry)
        return out

    @staticmethod
    def _parse_block(block: str) -> Optional[HistoryEntry]:
        lines = block.splitlines()
        if not lines:
            return None
        header = _HEADER_RE.match(lines[0])
        if not header:
            return None
        ts = header.group("ts")
        eid = header.group("id")
        fields: Dict[str, str] = {}
        for line in lines[1:]:
            m = _FIELD_RE.match(line)
            if m:
                fields[m.group("name").lower()] = m.group("value").strip()
        intent = fields.get("intent", "")
        action = fields.get("action", "")
        outcome = fields.get("outcome", "")
        files_raw = fields.get("files", "")
        files = [f.strip() for f in files_raw.split(",") if f.strip()] if files_raw else []
        tags_raw = fields.get("tags", "")
        tags = [t.strip() for t in tags_raw.split() if t.strip()] if tags_raw else []
        meta_raw = fields.get("meta", "")
        metadata = None
        if meta_raw:
            try:
                metadata = json.loads(meta_raw)
            except json.JSONDecodeError:
                metadata = {"_raw": meta_raw}
        return HistoryEntry(
            id=eid,
            timestamp=ts,
            intent=intent,
            action=action,
            outcome=outcome,
            files=files,
            tags=tags,
            metadata=metadata,
            # Only a synced segment carries it; a merged read sets it from the file instead.
            machine=fields.get("machine") or None,
        )


# --- Lazy semantic store -----------------------------------------------------

UNFINISHED = "unfinished"  # stands for the content hash in the marker of an index still being refreshed
CHECKPOINT_SECONDS = 60.0  # how much embedding an interrupted refresh loses at most, and one more part
EMBED_AT_ONCE = 32  # entries


class IndexRefreshing(RuntimeError):
    """The index is still being refreshed when a search has waited as long as its caller allows.

    ``embedded`` of ``total`` entries have a vector so far; ``total`` is 0 before they are counted.
    """

    def __init__(self, embedded: int, total: int):
        super().__init__(f"the history index is being refreshed: {embedded} of {total} entries are embedded")
        self.embedded, self.total = embedded, total


class _Refresh:
    """One refresh that runs beside the searches waiting for it."""

    def __init__(self):
        self.begun = time.monotonic()
        self.done = threading.Event()
        self.result = None  # what ``HistoryStore._indexed`` returns
        # Holds until there is a result: a thread can also end by something that is no ``Exception``.
        self.error: Optional[Exception] = RuntimeError("the history index refresh ended without a result")


class HistoryStore:
    """Lazy semantic recall over history entries.

    Wrapping ``NumpyVectorStore`` so callers don't pay numpy/embedder import
    costs unless they actually run a semantic query. With the user library
    sync set up for the repository, the index covers the merged history of
    every machine (see ``HistoryReader.read_recent``).
    """

    def __init__(
        self,
        history_path: Optional[str] = None,
        data_dir: Optional[str] = None,
        store_name: str = HISTORY_VECTOR_STORE_NAME,
        archive_dir: Optional[str] = None,
    ):
        self.history_path = history_path or _memory_config.HISTORY_FILE
        self.data_dir = data_dir or _memory_config.MEMORY_DATA_DIR
        self.store_name = store_name
        self.archive_dir = archive_dir or os.path.join(os.path.dirname(self.history_path), "history")
        self._store = None  # lazy
        self._stamp: Optional[Tuple[int, int, int]] = None  # of the files that ``_store`` was read from or saved to
        self._save_lock = os.path.join(self.data_dir, f".{store_name}.save.lock")
        self._index_lock = threading.RLock()
        self._refreshing: Optional[_Refresh] = None
        self._refreshing_guard = threading.Lock()
        self._embedded = (0, 0)  # entries with a vector, and all of them, in the refresh that runs

    # ------------------------------------------------------------------ public
    @property
    def refreshing(self) -> bool:
        """Whether a refresh that a search with ``wait`` began still runs."""
        return self._refreshing is not None

    def search(
        self,
        query: str,
        limit: int = 5,
        embed_query=None,
        embed_texts=None,
        machine: Optional[str] = None,
        tag: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        counts: Optional[Dict[str, Any]] = None,
        wait: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Return top-``limit`` entries with semantic distance.

        The index is refreshed first. With ``wait`` that runs on a thread of
        its own, and a search that has waited ``wait`` seconds raises
        ``IndexRefreshing`` while the refresh goes on (#582); without it the
        caller embeds whatever is missing itself.

        ``embed_query`` / ``embed_texts`` are injectable so tests can swap in
        deterministic fakes; production callers leave them None and the
        ONNX-backed defaults are loaded lazily. ``machine``, ``tag``, ``since``
        and ``until`` filter as in ``HistoryReader.read_recent``. With a bound,
        ``counts`` (when given) receives ``range_excluded``: how many entries
        that ``machine`` and ``tag`` keep lie outside the range. It also
        receives ``unsearched_before`` when entries in the range may lie in
        archives or a pending rotation this index does not hold: without a
        merged history the index is ``history.md`` alone, and the value is the
        clock reading of its oldest entry, or "" when it holds none.
        ``counts`` receives ``not_refreshed``, the reason, when the other machines'
        history could not be listed and the search ran on the index as it was
        last stored (see ``_ensure``).
        """
        from src.engine.embedder import model_fingerprint
        first, last = range_bounds(since, until)
        within = _range_filter(first, last)
        if within is not None and counts is not None:
            counts["range_excluded"] = 0  # an empty index excludes nothing
        deadline = None if wait is None else time.monotonic() + wait

        def index():
            return self._indexed(embed_texts) if deadline is None else self._refreshed(embed_texts, deadline)

        # A search beside the refreshes takes no part in their lock: each works on a store of its own.
        with self._index_lock if deadline is None else contextlib.nullcontext():
            checked = model_fingerprint()
            store, machines = index()

            def unsearched(oldest: str) -> None:
                # Called only after ``_ensure`` read history.md: a rotation that finished before that
                # read has written its archive or pending file by then, so the check sees it. One that
                # finishes after the read is seen too, although the index already holds its entries:
                # the note then asks for a repeat that was not needed, which is the safe side.
                local = within is not None and counts is not None and machines is None
                if local and self._unindexed_may_reach(first):
                    counts["unsearched_before"] = oldest

            if store.count() == 0:
                unsearched("")
                return []
            if embed_query is None:
                from src.engine.embedder import embed_query as _eq
                embed_query = _eq
            vec = embed_query(query)
            if model_fingerprint() != checked:
                # Loading the model changed the fingerprint the index was
                # checked against: check it again for the loaded snapshot.
                store, machines = index()
                if store.count() == 0:
                    unsearched("")
                    return []
            if isinstance(machines, Exception) and counts is not None:
                counts["not_refreshed"] = str(machines) or type(machines).__name__
            keep = _machine_filter(machine, machines if isinstance(machines, MachineHistory) else None)
            tags = _tag_filter(tag)
            result = store.query(vec, n_results=store.count() if keep or tags or within else limit)
            out: List[Dict[str, Any]] = []
            excluded = 0
            oldest = ""  # the earliest clock reading in the index; a bounded search sees every entry
            for i, eid in enumerate(result.ids):
                meta = result.metadatas[i] or {}
                clock = (meta.get("timestamp") or "")[:19]
                if clock and (not oldest or clock < oldest):
                    oldest = clock
                if keep is not None and not keep(HistoryEntry(eid, "", "", "", "", machine=meta.get("machine"))):
                    continue
                if tags is not None and not tags(meta.get("tags")):
                    continue
                if within is not None and not within(meta.get("timestamp") or ""):
                    excluded += 1
                    continue
                if len(out) < limit:
                    out.append({
                        "id": eid,
                        "distance": float(result.distances[i]),
                        "timestamp": meta.get("timestamp", ""),
                        "intent": meta.get("intent", ""),
                        **self._document_fields(result.documents[i]),
                        "tags": meta.get("tags", []),
                        "machine": meta.get("machine"),
                    })
                if len(out) >= limit and within is None:
                    break  # with a range the loop goes on, to count what the range left out
            if within is not None and counts is not None:
                counts["range_excluded"] = excluded
                unsearched(oldest)
            return out

    def _unindexed_may_reach(self, first: Optional[str]) -> bool:
        """Whether entries at or after ``first`` (None: from the start) may lie where rotation moved
        them out of ``history.md``, beyond this index.

        An archive ``history/YYYY-MM.md`` holds nothing later than its month, so the archives of
        earlier months end before the newest archive's month begins, and that archive's own
        newest entry bounds the rest; it is read through the shared parse cache only when
        ``first`` falls inside that month. The index's oldest entry bounds nothing: adoption from
        the fallback journal appends entries to ``history.md`` with their earlier times. Coverage
        that cannot be read reaches every range: the pending ``history.md.rotating`` that an
        interrupted rotation leaves, possibly before the first archive exists, and an archive
        directory that cannot be listed, which a recency read reports as an error. A newest
        archive that cannot be read reaches every range that starts before the month after it,
        since no archive holds anything later. The pending file is checked first, because
        rotation moves the archive into place before it discards the pending file: in that order,
        once history.md has been moved aside, no step of a rotation hides its entries."""
        if os.path.lexists(self.history_path + ".rotating"):
            return True
        try:
            names = _archive_names(self.archive_dir)
            if not names:
                return False
            month = names[-1][:7]
            if first is None or first < f"{month}-01T00:00:00":
                return True
            if first >= _month_after(month):
                return False
            parsed = parsed_file(os.path.join(self.archive_dir, names[-1]),
                                 root=_archive_root(self.history_path, self.archive_dir))
        except OSError:
            return True
        clocks = [entry.timestamp[:19] for entry in parsed[1] if entry.timestamp] if parsed else []
        return not clocks or first <= max(clocks)

    def ensure_index(self, embed_texts=None):
        """Build / refresh the vector index when its content fingerprint changes.

        The fingerprint is sha256(history.md) plus the embedding fingerprint of
        the loaded model (``src.engine.embedder.model_fingerprint``: model,
        revision, index schema, preprocessing, embedding contract and ONNX Runtime version), compared with
        ``.history_fingerprint`` in ``data_dir``; a missing index file also
        triggers a rebuild. For a merged history, the first part hashes every
        file of it instead (``HistoryReader.merged_files``).

        Thread-safe: serialized via ``_index_lock`` so concurrent
        ``read_history(query=...)`` calls don't race on rebuild.

        Returns the underlying ``NumpyVectorStore``.
        """
        return self._indexed(embed_texts)[0]

    # ------------------------------------------------------------------ helpers
    def _indexed(self, embed_texts=None):
        """The refreshed store and what ``_listed`` said of the machines whose history it covers."""
        with self._index_lock:
            machines = self._listed()
            return self._ensure(machines, embed_texts), machines

    def _refreshed(self, embed_texts, deadline: float):
        """``_indexed`` from a refresh that began after this call, waited for until ``deadline``.

        Searches share the one refresh that runs. A long one held the request that started it, every
        other search of the repository and, through the inference queue, persona routing, until the
        shared service had no thread left to answer with.
        """
        arrived = time.monotonic()
        while True:
            with self._refreshing_guard:
                refresh = self._refreshing
                if refresh is None:
                    refresh, self._embedded = _Refresh(), (0, 0)
                    # Assigned once the thread runs: one that cannot start leaves nothing to wait for.
                    threading.Thread(target=self._run, args=(refresh, embed_texts), name="history-index",
                                     daemon=True).start()
                    self._refreshing = refresh
            if not refresh.done.wait(max(0.0, deadline - time.monotonic())):
                raise IndexRefreshing(*self._embedded)
            if refresh.begun >= arrived:  # an earlier one may have read the journal before its last entry
                if refresh.error is not None:
                    raise refresh.error
                return refresh.result

    def _run(self, refresh: _Refresh, embed_texts) -> None:
        try:
            refresh.result = self._indexed(embed_texts)
            refresh.error = None
        except Exception as error:  # for the searches that wait; one that left finds it in the log
            logger.warning("could not refresh the history index of %s: %s", self.history_path, error)
            refresh.error = error
        finally:
            with self._refreshing_guard:
                self._refreshing = None
            refresh.done.set()

    def _listed(self) -> "MachineHistory | Exception | None":
        """The machines whose history the index covers, or the error that kept them from being listed
        while a stored index can still be searched. Without one, the error leaves the local journal."""
        try:
            return _machines(self.history_path)
        except Exception as error:
            stored = self._searchable()
            logger.warning("could not list other machines' history for %s; %s", self.history_path,
                           "its index stays as it is" if stored else "its index covers this machine's journal",
                           exc_info=True)
            return error if stored else None

    def _searchable(self) -> bool:
        """Whether the stored index loads and holds vectors of the current embedding configuration."""
        from src.engine.embedder import model_fingerprint
        # The marker goes before vectors of another model are saved and comes back after, so one that is
        # read while no save can run describes the files that are read with it.
        with self._no_save():
            try:
                with open(os.path.join(self.data_dir, ".history_fingerprint")) as stream:
                    saved = stream.read()
            except FileNotFoundError:
                return False
            if saved.partition(":")[2] != model_fingerprint():
                return False
            self._load()
        return self._store.count() > 0  # files that do not belong together load as an empty store

    def _no_save(self):
        """No save runs in this block: it shares the save lock, which a save holds alone.

        A save replaces two files one after the other, and a load that meets half of one takes it for
        damage and removes both. The lock of the index does not serve for this: a rebuild holds it for
        as long as it embeds. Without the directory there is nothing to load and nothing is created.
        """
        return file_lock(self._save_lock, shared=True) if os.path.isdir(self.data_dir) else contextlib.nullcontext()

    def _load(self, again: bool = False) -> None:
        """Read the stored index, inside ``_no_save``, unless ``_store`` holds what was saved last."""
        from src.engine.vector_store import NumpyVectorStore  # heavy import — defer
        stamp = self._saved_stamp()
        if again or self._store is None or stamp != self._stamp:
            self._store, self._stamp = NumpyVectorStore(name=self.store_name, data_dir=self.data_dir), stamp

    def _save(self) -> None:
        with file_lock(self._save_lock):
            self._store.save()
            self._stamp = self._saved_stamp()

    def _saved_stamp(self) -> Optional[Tuple[int, int, int]]:
        """What tells one save from the next, or None when nothing is stored."""
        try:
            info = os.stat(os.path.join(self.data_dir, f"{self.store_name}.json"))
        except FileNotFoundError:
            return None
        return info.st_mtime_ns, info.st_ino, info.st_size

    def _ensure(self, machines: "MachineHistory | Exception | None", embed_texts=None):
        """The index of the history that ``machines`` describes, see ``_listed``.

        An error in place of the machines leaves the stored index alone. Taken for "no other
        machine", one failed listing replaced the vectors of a merged history with those of the
        local journal, and the next search embedded thousands of entries again.
        """
        with self._index_lock:
            if isinstance(machines, Exception):
                return self._store  # ``_searchable`` has loaded it
            with self._no_save():
                self._load()
            if machines is not None:
                return self._ensure_merged(machines, embed_texts)

            with _reading(self.history_path):
                # Content-based invalidation catches edits that preserve mtimes.
                try:
                    with _open_regular(self.history_path, "rb") as source:
                        data = source.read()
                except FileNotFoundError:
                    # Missing history clears stale vectors without loading an
                    # embedding model. Unsafe artifacts remain storage errors.
                    if self._store.count() > 0:
                        self._store.clear()
                        self._save()
                    return self._store
            from src.engine.embedder import model_fingerprint
            digest = hashlib.sha256(data).hexdigest() + ":" + model_fingerprint()
            # Embedding runs under the index's own lock, never the history lock:
            # appends and readers do not wait for the model.
            with file_lock(os.path.join(self.data_dir, f".{self.store_name}.lock")):
                self._refresh(digest, embed_texts, load=lambda: HistoryReader._parse(data.decode("utf-8")))
            return self._store

    def _ensure_merged(self, machines: MachineHistory, embed_texts=None):
        """The index of the merged history; embeds only entries it has not embedded yet.

        The files are read once (``HistoryReader.merged_files``; unchanged ones
        come from the parse cache) and the shared history lock is released
        before any embedding, so appends and readers never wait for the model;
        the digest and the entries come from the same reading.
        """
        files = HistoryReader(self.history_path, self.archive_dir).merged_files(machines)
        if not files:
            if self._store.count() > 0:
                self._store.clear()
                self._save()
            # Content that comes back must be indexed again, not matched with an empty store.
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(self.data_dir, ".history_fingerprint"))
            return self._store
        from src.engine.embedder import model_fingerprint
        digest = hashlib.sha256(b"merged history\0")
        for machine, path, sha, _entries in files:
            digest.update(f"{machine or ''}\0{os.path.basename(path)}\0{sha}\0".encode("utf-8"))
        for entry_id, timestamp in sorted(machines.deleted):  # a deletion changes the merged entries too
            digest.update(f"deleted\0{entry_id}\0{timestamp}\0".encode("utf-8"))
        # Rebuilds of one index from several processes take turns.
        with file_lock(os.path.join(self.data_dir, f".{self.store_name}.lock")):
            self._refresh(digest.hexdigest() + ":" + model_fingerprint(), embed_texts,
                          load=lambda: merge_entries((machine, entries) for machine, _, _, entries in files))
        return self._store

    def _refresh(self, digest: str, embed_texts=None, load=None) -> None:
        """Rebuild the index unless ``.history_fingerprint`` already vouches for ``digest``.

        ``load`` returns the entries to index (default: those of ``history.md``);
        it runs only when a rebuild is needed.
        """
        from src.daemon.state import atomic_private
        marker = os.path.join(self.data_dir, ".history_fingerprint")
        try:
            with open(marker) as stream: saved = stream.read()
        except FileNotFoundError:
            saved = None
        vectors = os.path.join(self.data_dir, f"{self.store_name}.npz")
        with self._no_save():
            # Another process may have rebuilt the index while this one waited for its lock. A rebuild
            # here takes a store of its own, since searches may still read the one before.
            self._load(again=saved != digest or not os.path.exists(vectors))
        if saved != digest or not os.path.exists(vectors):  # a load removes files that are damaged
            # Stored vectors stay valid only for the embedding
            # configuration that produced them.
            reuse = saved is not None and saved.partition(":")[2] == digest.partition(":")[2]

            def unfinished():
                # Vouches for the model of every stored vector and for no
                # content: a refresh that ends here goes on from them.
                atomic_private(marker, UNFINISHED + ":" + digest.partition(":")[2])

            if reuse:
                unfinished()
            elif saved is not None:
                # A rebuild that saves the store but dies before the
                # new marker must not leave the old marker vouching
                # for vectors from another configuration.
                with contextlib.suppress(FileNotFoundError):
                    os.remove(marker)
            self._rebuild(embed_texts=embed_texts, reuse_vectors=reuse, entries=load() if load else None,
                          saved=unfinished)
            atomic_private(marker, digest)

    def _rebuild(self, embed_texts=None, reuse_vectors: bool = False,
                 entries: Optional[List[HistoryEntry]] = None, saved: Callable[[], None] = lambda: None) -> None:
        """Replace the index with every current entry.

        A long rebuild stores what it has embedded every ``CHECKPOINT_SECONDS``
        and calls ``saved`` after it, so an interrupted one does not start over.

        ``entries`` defaults to those of ``history.md``; the callers pass the
        entries they hashed. With *reuse_vectors*, an entry
        whose id and formatted document are already stored keeps its vector,
        so only new or edited entries are embedded; the caller passes it only
        when the stored vectors come from the current embedding fingerprint.
        """
        if entries is None:
            entries = HistoryReader(self.history_path).read_all()
        if not entries:
            self._store.clear()
            self._save()
            return

        if embed_texts is None:
            from src.engine.embedder import embed_texts as _et
            embed_texts = _et

        # Deduplicate by id — entries outside the dedup_tail window can share
        # the same content hash. Keep the latest (last) entry for each id.
        seen: dict[str, int] = {}
        for i, e in enumerate(entries):
            seen[e.id] = i
        unique_indices = sorted(seen.values())
        entries = [entries[i] for i in unique_indices]

        import numpy as np  # heavy import — defer

        ids = [e.id for e in entries]
        documents = [self._format_for_embedding(e) for e in entries]
        vectors = self._reusable_vectors(dict(zip(ids, documents))) if reuse_vectors else {}

        def store() -> None:
            held = [i for i, id_ in enumerate(ids) if id_ in vectors]
            self._store.replace(
                ids=[ids[i] for i in held],
                embeddings=np.stack([np.asarray(vectors[ids[i]], dtype=np.float32) for i in held]),
                documents=[documents[i] for i in held],
                metadatas=[
                    {
                        "timestamp": entries[i].timestamp,
                        "intent": entries[i].intent,
                        "tags": entries[i].tags,
                        "files": entries[i].files,
                        "machine": entries[i].machine,
                    }
                    for i in held
                ])
            self._save()

        # Documents of similar length share a batch, which is padded to its longest one.
        missing = sorted((i for i, id_ in enumerate(ids) if id_ not in vectors), key=lambda i: len(documents[i]))
        stored = time.monotonic()
        for start in range(0, len(missing), EMBED_AT_ONCE):
            self._embedded = (len(vectors), len(ids))
            if start and time.monotonic() - stored >= CHECKPOINT_SECONDS:
                store()
                saved()
                stored = time.monotonic()
            part = missing[start:start + EMBED_AT_ONCE]
            fresh = list(embed_texts([documents[i] for i in part]))
            if len(fresh) != len(part):
                raise ValueError(f"Embedder returned {len(fresh)} vectors for {len(part)} history entries")
            vectors.update((ids[i], vector) for i, vector in zip(part, fresh))
        store()

    def _reusable_vectors(self, documents: dict[str, str]) -> dict:
        """Map each id whose stored document equals ``documents[id]`` to its stored vector."""
        stored = self._store.get(list(documents))
        unchanged = [id_ for id_, document in zip(stored.ids, stored.documents)
                     if document == documents[id_]]
        return self._store.get_embeddings(unchanged)

    @staticmethod
    def _format_for_embedding(entry: HistoryEntry) -> str:
        parts = [
            f"Intent: {entry.intent}",
            f"Action: {entry.action}",
            f"Outcome: {entry.outcome}",
        ]
        if entry.tags:
            parts.append("Tags: " + " ".join(entry.tags))
        return "\n".join(parts)

    @staticmethod
    def _document_fields(document: str) -> Dict[str, str]:
        """``action`` and ``outcome`` back from a ``_format_for_embedding`` document.

        Each of its fields is one line: the writer collapses an entry's newlines.
        """
        fields = {"action": "", "outcome": ""}
        for line in document.split("\n"):
            name, _, value = line.partition(": ")
            if name in ("Action", "Outcome"):
                fields[name.lower()] = value
        return fields


__all__ = [
    "ENTRY_ID",
    "EntryChanged",
    "HistoryEntry",
    "HistoryReader",
    "HistoryStore",
    "HistoryWriter",
    "MachineHistory",
    "RangeError",
    "delete_entry",
    "entry_blocks",
    "journal_blocks",
    "merge_entries",
    "parsed_file",
    "range_bounds",
    "set_sync",
    "without_entry",
]

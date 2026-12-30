"""Private append-only JSON-lines files inside a workspace.

The validated-claims store and the work map keep their records the same way: a file under
``<workspace>/data/<name>/`` (directory 0700, file 0600), opened without following links,
appended under an exclusive lock, a torn last line never glued to the next record, and a
size cap above which writes are refused. This module holds that mechanism; each store keeps
its own record format.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
from pathlib import Path
import stat
import time
from typing import Any, Callable
import uuid

from src.file_lock import file_lock

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

# Opening flags that refuse a symbolic link and never block on a FIFO, where the platform has them.
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
# POSIX opens every component from its parent's descriptor, so neither a link nor a directory
# swapped in between a check and an open can redirect the store. Windows has no dir_fd and checks
# each component with lstat instead, which leaves that swap window open; a caller that must hold
# its files to one directory there checks again once they are open (the decision store does).
ANCHORED = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
            and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd)
# What opening a link with O_NOFOLLOW, or a non-directory with O_DIRECTORY, answers.
REFUSED_KINDS = {errno.ELOOP, errno.ENOTDIR, errno.EISDIR, getattr(errno, "EMLINK", errno.ELOOP),
                 getattr(errno, "EFTYPE", errno.ELOOP)}
# Attempts at a creating open. macOS answers a creating open with ENOENT now and then while
# another thread creates the same name in the same directory (measured: hundreds of times in
# 200 rounds of 8 threads, with plain flags too), so a creating open is retried.
CREATE_ATTEMPTS = 20
# How often a writer that waits with a time limit asks for a lock another holder keeps.
LOCK_POLL_SECONDS = 0.05
# What a creating open writes into the store's own directory, so a repository that does not
# ignore data/ never stages the records (a work map keeps whole worker results).
IGNORE_FILE = ".gitignore"
IGNORE_TEXT = b"*\n"
# Windows' lstat reports a directory junction as a directory; only this attribute tells it apart.
REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
# Reparse tags under which a directory stands for another path: a symbolic link, a junction or
# mount point, and any tag carrying the name-surrogate bit (winnt.h's IsReparseTagNameSurrogate).
# Other tags, such as a cloud-files placeholder, leave the directory where it is. The stat module
# defines the two tags on Windows only, where lstat reports them; the fallbacks are never compared
# against a real tag elsewhere.
NAME_SURROGATE_TAGS = frozenset({getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
                                 getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)})
NAME_SURROGATE_BIT = 0x20000000


class StoreError(ValueError):
    """A request a store refuses, with a stable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class UnsafeStore(StoreError):
    def __init__(self, message: str):
        super().__init__("unsafe_store", message)


def owned_by_caller(info: os.stat_result) -> bool:
    """POSIX: the file belongs to this process's user. Windows reports no owner here."""
    return os.name == "nt" or info.st_uid == os.geteuid()


def plain_directory(info) -> bool:
    """A directory (from lstat) that is neither a symbolic link nor, on Windows, a reparse point
    standing for another path: a junction, a mount point or another name surrogate.

    A reparse point whose tag is no name surrogate, such as a synced folder's placeholder, is a
    plain directory. Without a tag to tell them apart, every reparse point is refused.
    """
    if not stat.S_ISDIR(info.st_mode):
        return False
    if not getattr(info, "st_file_attributes", 0) & REPARSE_POINT:
        return True
    tag = getattr(info, "st_reparse_tag", 0)
    if not isinstance(tag, int) or not tag:
        return False
    return tag not in NAME_SURROGATE_TAGS and not tag & NAME_SURROGATE_BIT


def real_directory(path: Path, *, private: bool = False) -> None:
    """``path`` exists as a directory and is not a symbolic link or a Windows junction.

    With ``private`` it must also belong to this user, and group and other permissions
    are removed: ``mkdir``'s mode does nothing for a directory that already exists.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(mode=0o700 if private else 0o755, exist_ok=True)  # another process may create it first; checked below
        info = os.lstat(path)
    if not plain_directory(info):
        raise UnsafeStore(f"{path} is not a plain directory; the store does not follow links")
    if os.name == "nt":
        return
    if not private:
        return
    if not owned_by_caller(info):
        raise UnsafeStore(f"{path} belongs to another user; the store keeps only its own files")
    if info.st_mode & 0o077:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NO_FOLLOW)
        try:
            if not os.path.samestat(info, os.fstat(descriptor)):
                raise UnsafeStore(f"{path} changed while it was opened")
            os.fchmod(descriptor, 0o700)
        finally:
            os.close(descriptor)


def open_store(path: Path, flags: int, *, private: bool = False, _retry: bool = True) -> int:
    """Open the store file itself, never through a link, and only as a regular file.

    With ``private`` (the writer) the file must belong to this user and loses group and
    other permissions; the mode passed to ``open`` applies only to a file it creates.
    A missing file is created exclusively: Windows has no no-follow flag, so a link put
    at the name after the ``lstat`` would otherwise be followed. When the name appeared
    meanwhile, it is opened again as an existing file, with that file's checks.
    """
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        before = None
        if not flags & os.O_CREAT:
            raise
    if before is not None and not stat.S_ISREG(before.st_mode):
        raise UnsafeStore(f"{path} is not a regular file; the store does not follow links")
    file_mode = 0o600 if private else 0o644
    try:
        descriptor = os.open(path, flags | NO_FOLLOW | (os.O_EXCL if before is None else 0), file_mode)
    except FileExistsError:
        if not _retry:
            raise UnsafeStore(f"{path} changed while it was opened") from None
        return open_store(path, flags, private=private, _retry=False)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (before is not None and not os.path.samestat(before, opened)):
            raise UnsafeStore(f"{path} changed while it was opened")
        writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT))
        if (private or writing) and os.name != "nt":
            if not owned_by_caller(opened):
                raise UnsafeStore(f"{path} belongs to another user; the store keeps only its own files")
            if private and opened.st_mode & 0o077:
                os.fchmod(descriptor, 0o600)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def not_plain(path: Path) -> UnsafeStore:
    return UnsafeStore(f"{path} is not a plain directory or file; the store does not follow links")


def private_descriptor(descriptor: int, path: Path, mode: int) -> None:
    """The open object belongs to this user and loses group and other permissions."""
    info = os.fstat(descriptor)
    if not owned_by_caller(info):
        raise UnsafeStore(f"{path} belongs to another user; the store keeps only its own files")
    if info.st_mode & 0o077:
        os.fchmod(descriptor, mode)


def one_name(name: str) -> None:
    """Refuse a name that is not one entry of its directory, before anything is opened."""
    if name in ("", ".", "..") or os.sep in name or (os.altsep is not None and os.altsep in name):
        raise ValueError(f"{name!r} is not a single file or directory name")


@contextlib.contextmanager
def store_directory(root: Path, parts: tuple[str, ...], *, create: bool, private: bool,
                    check: Callable[[int | Path], None] | None = None, above: list[int] | None = None,
                    git_ignore: bytes | None = IGNORE_TEXT):
    """Yield ``root/<parts…>``: a descriptor on POSIX, the path on Windows, None when missing.

    On POSIX each component is opened from its parent's descriptor with ``O_NOFOLLOW``; the
    workspace root itself is trusted. With ``create`` missing components are made (0700 when
    ``private``, 0755 otherwise) and the last one gets a ``.gitignore`` holding ``git_ignore``
    (default ``*``; pass ``None`` for Git-tracked directories) unless it already has one; with
    ``private`` the last component must be this user's and loses group and other permissions,
    which ``mkdir``'s mode does not do for a directory that already exists.
    A part that is empty, ``.``, ``..`` or holds a path separator raises ValueError.
    ``check`` is called with the root as it was opened (its descriptor on POSIX, so every component
    after it is of that directory; its path on Windows) before any component is opened or made, and
    what it raises propagates. When opening or making the root or a component fails because something
    on the way is not found or is not a directory (FileNotFoundError, NotADirectoryError), ``check`` is
    called once more with the root's path before that error propagates: a root that is gone or was
    replaced is the check's to refuse, never an I/O error of the store's own. Without ``check`` every
    error propagates as it is.
    ``above``, when given, receives on POSIX the descriptors of the root and of every component but the
    last, as this walk opened them and open while the context is: a caller that must make the names
    below them durable synchronizes these, never their paths.
    """
    for name in parts:
        one_name(name)
    opened: list[int] = []
    try:
        try:
            found = _descend(root, parts, create=create, private=private, check=check, opened=opened,
                             git_ignore=git_ignore)
        except (FileNotFoundError, NotADirectoryError):
            if check is not None:
                check(root)
            raise
        if above is not None and isinstance(found, int):
            above.extend(opened[:-1])
        yield found
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)


def _descend(root: Path, parts: tuple[str, ...], *, create: bool, private: bool,
             check: Callable[[int | Path], None] | None, opened: list[int],
             git_ignore: bytes | None = IGNORE_TEXT) -> int | Path | None:
    """``root/<parts…>`` as ``store_directory`` yields it, every descriptor it opens kept in ``opened`` for the caller
    to close; None for a reader that finds a component missing."""
    last = len(parts) - 1
    if not ANCHORED:
        if check is not None:
            check(root)
        path = root
        for index, name in enumerate(parts):
            path = path / name
            if create:
                real_directory(path, private=private and index == last)
            else:
                try:
                    if not plain_directory(os.lstat(path)):
                        raise not_plain(path)
                except FileNotFoundError:
                    return None
        if create and git_ignore is not None:
            ensure_file_once(path, IGNORE_FILE, git_ignore, mode=0o600 if private else 0o644)
        return path
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    opened.append(current)
    if check is not None:
        check(current)
    path = root
    dir_mode = 0o700 if private else 0o755
    for index, name in enumerate(parts):
        path = path / name
        try:
            current = os.open(name, flags, dir_fd=current)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(name, dir_mode, dir_fd=current)
            except FileExistsError:  # another process may create it first
                pass
            else:
                # The new name, synchronized through the descriptor it was made in: a write later answered
                # inside it must not be stranded by a crash that loses the directory itself.
                synchronize(current)
            try:
                current = os.open(name, flags, dir_fd=current)
            except OSError as error:
                if error.errno in REFUSED_KINDS:
                    raise not_plain(path) from None
                raise
        except OSError as error:
            if error.errno in REFUSED_KINDS:
                raise not_plain(path) from None
            raise
        opened.append(current)
        if index == last:
            if private:
                private_descriptor(current, path, 0o700)
            elif create and os.name != "nt" and not owned_by_caller(os.fstat(current)):
                raise UnsafeStore(f"{path} belongs to another user; the store keeps only its own files")
    if create and git_ignore is not None:
        ensure_file_once(current, IGNORE_FILE, git_ignore, mode=0o600 if private else 0o644)
    return current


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


def open_relative(directory: int | Path, name: str, flags: int, *, mode: int = 0o600) -> int:
    """Open ``name`` inside ``directory`` (a descriptor, or a path on Windows) without following a link."""
    for attempt in range(CREATE_ATTEMPTS):
        try:
            if isinstance(directory, Path):
                return os.open(directory / name, flags | NO_FOLLOW, mode)
            return os.open(name, flags | NO_FOLLOW, mode, dir_fd=directory)
        except FileNotFoundError:
            if not flags & os.O_CREAT or attempt == CREATE_ATTEMPTS - 1:
                raise
            time.sleep(0.001 * (attempt + 1))
    raise AssertionError("unreachable")


def write_all(descriptor: int, data: bytes) -> None:
    """Write every byte of ``data`` to ``descriptor``, retrying short writes."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        chunk = os.write(descriptor, view[written:])
        if chunk <= 0:
            raise OSError("short write: wrote 0 bytes")
        written += chunk


def ensure_file_once(directory: int | Path, name: str, content: bytes, *, mode: int = 0o644) -> bool:
    """Write ``content`` to ``name`` in ``directory`` unless an entry (file or link) already exists.

    ``O_EXCL`` never opens what is already there, so user-edited files and links stay untouched.
    """
    one_name(name)
    try:
        descriptor = open_relative(directory, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=mode)
    except FileExistsError:
        return False
    try:
        write_all(descriptor, content)
    finally:
        os.close(descriptor)
    return True


def sync_managed_file(directory: int | Path, name: str, content: bytes, *,
                      known_variants: tuple[bytes, ...], mode: int = 0o644) -> bool:
    """Create ``name`` with ``content``, or update it atomically only if its current content
    exactly matches one of ``known_variants`` (never overwriting user-edited files or links)."""
    if ensure_file_once(directory, name, content, mode=mode):
        return True
    # On Windows, NO_FOLLOW is 0, so inspect the directory entry without following links first.
    if not isinstance(directory, int):
        try:
            linfo = os.lstat(directory / name)
        except OSError:
            return False
        if not stat.S_ISREG(linfo.st_mode):
            return False
    max_len = max((len(v) for v in known_variants), default=0)
    try:
        fd = open_relative(directory, name, os.O_RDONLY)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not owned_by_caller(info):
            return False
        if info.st_size > max_len:
            return False
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            existing = handle.read(max_len + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if existing == content or existing not in known_variants:
        return False
    tmp_name = f".{name}.{uuid.uuid4().hex[:8]}.tmp"
    wfd = open_relative(directory, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=mode)
    try:
        write_all(wfd, content)
        if isinstance(directory, int):
            synchronize(wfd)
        else:
            os.fsync(wfd)
    except BaseException:
        os.close(wfd)
        try:
            if isinstance(directory, int):
                os.unlink(tmp_name, dir_fd=directory)
            else:
                (directory / tmp_name).unlink()
        except OSError:
            pass
        raise
    os.close(wfd)
    if isinstance(directory, int):
        os.replace(tmp_name, name, src_dir_fd=directory, dst_dir_fd=directory)
        synchronize(directory)
    else:
        os.replace(directory / tmp_name, directory / name)
    return True


def ignore_in_git(directory: int | Path) -> None:
    """Write ``IGNORE_TEXT`` to ``IGNORE_FILE`` in ``directory`` unless a file or link of that name exists.

    ``O_EXCL`` never opens what is there, a link included, so an existing file stays the user's.
    """
    ensure_file_once(directory, IGNORE_FILE, IGNORE_TEXT, mode=0o600)


def not_created(name) -> UnsafeStore:
    return UnsafeStore(f"{name} could not be created; its directory was removed or replaced meanwhile")


@contextlib.contextmanager
def store_file(directory, name: str, flags: int, mode: str, *, private: bool):
    """Yield the file ``name`` inside ``directory`` (from ``store_directory``), or None when missing.

    Only a reader gets None: a creating open (``os.O_CREAT``) that still finds nothing has
    lost its directory, and that is refused instead of handing a writer no file. A ``name``
    that is empty, ``.``, ``..`` or holds a path separator raises ValueError.
    """
    one_name(name)
    if isinstance(directory, Path):
        try:
            descriptor = open_store(directory / name, flags, private=private)
        except FileNotFoundError:
            if flags & os.O_CREAT:
                raise not_created(directory / name) from None
            yield None
            return
    else:
        file_mode = 0o600 if private else 0o644
        try:
            descriptor = open_relative(directory, name, flags, mode=file_mode)
        except FileNotFoundError:
            if flags & os.O_CREAT:
                raise not_created(name) from None
            yield None
            return
        except OSError as error:
            if error.errno in REFUSED_KINDS:
                raise UnsafeStore(f"{name} is not a regular file; the store does not follow links") from None
            raise
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise UnsafeStore(f"{name} is not a regular file; the store does not follow links")
            writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT))
            if private:
                private_descriptor(descriptor, Path(name), 0o600)
            elif writing and os.name != "nt" and not owned_by_caller(info):
                raise UnsafeStore(f"{name} belongs to another user; the store keeps only its own files")
        except BaseException:
            os.close(descriptor)
            raise
    with os.fdopen(descriptor, mode) as handle:
        yield handle


@contextlib.contextmanager
def exclusive(handle, path: Path, *, timeout: float | None = None):
    """Serialize writers. POSIX locks the open file itself, so no path is resolved again;
    Windows, which opened the file by name anyway, locks a sidecar file beside it. With
    ``timeout``, a lock another holder keeps longer than that many seconds is refused with
    ``store_busy`` instead of waited for."""
    deadline = None if timeout is None else time.monotonic() + timeout
    if fcntl is not None and ANCHORED:
        if deadline is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            _retry_until(deadline, lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    lock = path.with_name(path.name + ".lock")
    if deadline is None:
        with file_lock(lock):
            yield
        return
    with contextlib.ExitStack() as held:
        _retry_until(deadline, lambda: held.enter_context(file_lock(lock, blocking=False)))
        yield


def _retry_until(deadline: float, attempt) -> None:
    """``attempt`` until it does not raise BlockingIOError, or store_busy once ``deadline`` passed: the first attempt
    never waits, no sleep runs past the deadline, and no attempt is made once it has passed, so a holder that lets go
    just after it is never taken for one that let go in time."""
    while True:
        try:
            attempt()
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(LOCK_POLL_SECONDS, remaining))
            if time.monotonic() >= deadline:
                raise StoreError("store_busy", "another process holds the store's lock; try again shortly") from None


def read_records(raw: bytes, max_bytes: int, path: Path, *,
                 keep: Callable[[Any], bool] | None = None) -> list[Any]:
    """Every line of ``raw`` that parses as JSON, in order; a torn or foreign line is skipped.

    Lines end at ``\\n`` only: ``json.dumps(..., ensure_ascii=False)`` leaves U+2028, U+2029
    and U+0085 raw inside a record, and ``str.splitlines`` would cut the record there.
    With ``keep``, a record it refuses is dropped as soon as it is parsed, so a file of
    lines the store cannot use is never held in memory whole.
    """
    if len(raw) > max_bytes:
        raise UnsafeStore(f"{path} is larger than {max_bytes} bytes; archive it by hand")
    records = []
    # Split the bytes first and decode each line strictly: a damaged UTF-8 sequence skips its
    # line instead of turning into U+FFFD inside a record that still parses.
    for chunk in raw.split(b"\n"):
        if not chunk:
            continue  # the end of the last record, or a blank line
        try:
            record = json.loads(chunk.decode("utf-8"))
        except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
            continue
        if keep is None or keep(record):
            records.append(record)
    return records


def _separator(handle) -> bytes:
    """A newline when the file does not end with one: an earlier write was torn, and a record
    must never be glued onto it."""
    size = os.fstat(handle.fileno()).st_size
    if size:
        handle.seek(size - 1)
        if handle.read(1) != b"\n":
            return b"\n"
    return b""


def require_room(handle, length: int, max_bytes: int, path: Path) -> None:
    """Refuse with ``store_full`` when appending ``length`` bytes would take the file past
    ``max_bytes``; a store writing two files checks the second before it writes the first."""
    if os.fstat(handle.fileno()).st_size + len(_separator(handle)) + length > max_bytes:
        raise StoreError("store_full", f"{path} would exceed {max_bytes} bytes; "
                                       "archive it by hand to start a new store")


def append_line(handle, line: bytes, max_bytes: int, path: Path) -> None:
    """Append ``line`` (one or more newline-terminated records) to a file opened ``r+b`` with
    ``O_APPEND`` while ``exclusive`` holds its lock."""
    require_room(handle, len(line), max_bytes, path)
    handle.write(_separator(handle) + line)
    handle.flush()

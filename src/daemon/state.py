"""Private service state, usable by the stdlib-only controller and bootstrap."""
from pathlib import Path
import hashlib
import json
import os
import re
import stat
import tempfile
from src.runtime_paths import installation_root


def state_dir(installation=None):
    """``AGENTS_SERVICE_DIR`` when set, else ``default_state_dir``."""
    override = os.environ.get("AGENTS_SERVICE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return default_state_dir(installation)


def default_state_dir(installation=None):
    """The service's private state: ``~/Library/Application Support/Agents-Core/<id>`` on macOS,
    ``%USERPROFILE%\\.agents-core\\<id>`` on Windows.

    Not ``%LOCALAPPDATA%`` on Windows: the Claude desktop app is an MSIX package, and every
    process it starts (Code sessions, their terminals, stdio servers) writes new files under
    AppData into the package's private copy, which the Task Scheduler task never sees.
    """
    root = Path(installation or installation_root()).resolve()
    identity = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    if os.name == "nt":
        return Path(os.environ.get("USERPROFILE") or Path.home()) / ".agents-core" / identity
    return Path.home() / "Library/Application Support/Agents-Core" / identity


def private_dir(path):
    """``path`` created if needed and readable by this user only: mode 0700 on POSIX, a protected
    owner-only DACL on Windows (`src.daemon.acl`), which files created inside it inherit."""
    path = Path(path)
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():  # Path.is_junction: Python 3.12+
        raise ValueError("Service directory must not be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "nt":
        from . import acl
        if not acl.owned_by_user_or_admins(path):  # its owner could rewrite the DACL at any time
            raise PermissionError("Service directory belongs to another user")
        # Restricting walks the whole tree, so only a directory that needs it is restricted.
        if not acl.is_private(path, inherited_below=True):
            acl.restrict(path)
        return path
    if path.stat().st_uid != os.getuid():
        raise PermissionError("Service directory belongs to another user")
    path.chmod(0o700)
    return path


def atomic_private(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Refusing to replace a symlink")
    fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "wb" if isinstance(content, bytes) else "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":  # Windows cannot open a directory to fsync it
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path, value):
    atomic_private(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


# Opening flags that refuse a symbolic link and never wait on a FIFO, where the platform has them.
_NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"?', re.S)
_BRACKETS = re.compile(r"[\[\]{}]")
_OPEN_TRIES = 5  # a writer that replaces the file between its check and its opening is met again only by another one


class StateFileError(ValueError):
    """A state file that is not a regular file of a bounded size holding JSON nested within a bound: a link, a
    FIFO or another kind of file, one too large, or one that does not parse."""


def read_state_json(path, default=None, *, limit, depth):
    """A JSON state file read as the decision log is read: never through a link and never waiting (a FIFO answers
    at once), only as a regular file of at most ``limit`` bytes, its arrays and objects counted outside its strings
    before it is parsed and refused deeper than ``depth``, so no reader stalls or meets a RecursionError. ``default``
    while there is no file; StateFileError for any other form, OSError when it cannot be read. A writer replaces the
    file, so one that comes between the check and the opening is no other form: the file is looked at again."""
    path = Path(path)
    for remaining in reversed(range(_OPEN_TRIES)):
        try:
            before = os.lstat(path)
        except FileNotFoundError:
            return default
        if not stat.S_ISREG(before.st_mode):
            raise StateFileError(f"{path.name} is not a regular file")
        try:
            descriptor = os.open(path, os.O_RDONLY | _NO_FOLLOW)
        except FileNotFoundError:
            return default
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if stat.S_ISREG(opened.st_mode) and os.path.samestat(before, opened):
                raw = handle.read(limit + 1)
                break
        if not (remaining and stat.S_ISREG(opened.st_mode)):
            raise StateFileError(f"{path.name} changed while it was opened")
    if len(raw) > limit:
        raise StateFileError(f"{path.name} is larger than {limit} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise StateFileError(f"{path.name} is not UTF-8") from None
    deepest = level = 0
    for bracket in _BRACKETS.findall(_STRING.sub("", text)):
        level += 1 if bracket in "[{" else -1
        deepest = max(deepest, level)
    if deepest > depth:
        raise StateFileError(f"{path.name} nests deeper than {depth} levels")
    try:
        return json.loads(text)
    except ValueError:
        raise StateFileError(f"{path.name} is not JSON") from None

"""Each repository's ``history.md`` merged across the user's machines through the synced library (#172).

Every checkout keeps its own append-only ``history.md`` (``src.memory.history``); nothing from other
machines is ever written into it. A repository's entries are shared only after the owner has seen
them (or chose ``history share all``, below): ``python -m src.user_sync history export`` lists every
entry not shared yet, and ``--confirm`` records the repository's key as approved on this machine
(``history_repositories`` in the settings) and exports exactly the entries it listed. Approval
covers the repository's future entries on this machine and the past entries the owner saw. A
checkout that joins an approved key later (another clone, or a checkout whose origin changed) brings
a past nobody reviewed: its entries from before it was first seen wait as unreviewed until a preview
lists them and a confirmation releases them. ``history revoke`` stops sharing a key; what was shared
stays. Approval is per machine; another machine's approval never shares this one's entries.
``history share all`` (``history_share`` in the settings) replaces the approval on this machine:
every repository's entries are shared without a preview, past entries included, except keys
``history revoke`` took out (``history_revoked``), which a confirmed export approves again; nothing
waits as unreviewed. ``history share approved`` returns to approval one repository at a time. Shared
entries live in this machine's segments of the library::

    repos/<key>/history/<label>/<YYYY-MM>.md     this machine's entries of that month (UTC)
    repos/<key>/history/<label>/<YYYY-MM>-2.md   the continuation once a part would pass 4 MiB

``<key>`` is ``src.user_flows.repo_key`` of the repository and ``<label>`` the machine label of the
sync settings. Only the machine with that label writes its files, so segments never conflict. Only
a checkout's top level (``git rev-parse --show-toplevel``) with an ``origin`` takes part; a workspace
in a subfolder keeps its history local. Exclusions apply on top: the ``history`` group,
``repos/<key>`` and single segment files. A segment holds the entry blocks of ``history.md`` with
one more field line, ``**Machine:** <label>``; the heading, and with it the content hash, is the
same on every machine. An entry the secret scanner would flag stays on this machine, because one
hit would keep the whole month's segment out of every commit.

Exporting is a reconcile, never fire-and-forget: for each approved repository and each of its
checkouts this machine has seen (a registry in the sync state directory, never in the library),
the journal entries missing from this machine's segment are appended, deduplicated by entry id. It
does not depend on the clock: ``history.md`` is read whole every time, and a per-checkout watermark
(the newest entry handled, never later than now) only skips archive months before it. It runs in
one worker thread per process after appends, when a server starts, on resume and right after
approval. It takes the library's ``.lock`` without waiting: a held lock is retried with backoff
for about 30 seconds (a few seconds in total from the command line) and then left to the next run,
so ``log_interaction`` never waits for sync. The last failure is kept in the state and shown by
``status`` as ``history_error``.

``read_history`` merges this checkout's journal with the segments of the same key
(``src.memory.history``): other machines', and this machine's own entries from its other checkouts.
Parts whose header or group names another ``origin`` are skipped and reported as ``other_origin``.

Writes append to the current part under the library's ``.lock`` (one write and one ``fsync`` per
part and run), never while a history lock is held; a new part is written whole. A crash or a full
disk can leave the last block of a part cut short. Such a block counts as missing here, so it is
removed and appended again whole by the next run, and readers on other machines ignore a last block
without its ``**Machine:**`` line meanwhile. Reading a segment needs no lock. Segments grow by one
file per machine and month; the only removal is an entry deleted from a journal: by the web UI's
History tab (``src.memory.history.delete_entry``), or replaced or withdrawn by the turn-log hook
(``record_deletion``, written before the journal changes). The newest ``DELETED_KEEP`` deletions of
a key are kept in the state: a run takes such an entry, by its id and time, out of this machine's
part (a part left without entries is removed), so other machines lose it with their next pull, and
never shares it again, also from another checkout that still holds it. A record whose id and time no
part of this machine holds any more costs a run nothing. Merged reads here leave it out at once, while
sync is paused or the repository is not approved here too. The library's git history keeps it.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time

from src import executables, user_library
from src.file_lock import file_lock
from src.memory import fallback, history as journal
from src.user_library import REPO_META
from src.user_sync import engine, scope
from src.user_sync.engine import HISTORY_STATE_FILE, SETTINGS_FILE, Settings, SyncError

logger = logging.getLogger(__name__)

SEGMENTS = "history"              # repos/<key>/history/<label>/
PART_BYTES = 4 * 1024 * 1024      # a part that would pass this continues in the next one
FORMAT = 1
LOCK_WAIT_SECONDS = 30.0          # how long a background run retries a held library lock
CLI_WAIT_SECONDS = 5.0            # what a command waits in total before leaving the rest to a later run
WORKSPACE_SECONDS = 30.0          # how long a checkout's origin and top level are remembered
DELETED_KEEP = 1000               # the newest deletions kept per repository
INTENT_CHARACTERS = 80
_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")   # what the engine accepts as a machine label
_PART = re.compile(r"(?P<month>[0-9]{4}-(?:0[1-9]|1[0-2]))(?:-(?P<number>[2-9]|[1-9][0-9]+))?\.md")
_MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
_TOKEN = re.compile(r"(?P<digest>[0-9a-f]{64})-(?P<cutoff>[0-9]{8}T[0-9]{6})")
SHARE_APPROVED, SHARE_ALL = "approved", "all"   # Settings.history_share
_MACHINE_LINE = "**Machine:**"
# The fallback journal's repository (#292): `repo_key` never makes a key without "-", and the
# pseudo-origin is the same on every machine, since parts and .repo.json are compared by origin.
FALLBACK_KEY = "_unresolved"
FALLBACK_ORIGIN = "agents-core:unresolved"
_STATE_LOCK = "history-state.lock"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- this machine: settings and the history state ----------------------------------------------


@dataclass(frozen=True)
class _Machine:
    state_dir: Path
    settings: Settings
    library: Path

    @property
    def label(self) -> str:
        return self.settings.label

    @property
    def share_all(self) -> bool:
        return _share_all(self.settings)

    def shares(self, key: str) -> bool:
        return _shares(self.settings, key)


def _keys(value) -> frozenset[str]:
    """A list of repository keys from the settings; anything malformed counts as none."""
    return frozenset(key for key in value if isinstance(key, str)) if isinstance(value, list) else frozenset()


def _approved(settings: Settings | None) -> frozenset[str]:
    """The keys the owner approved one by one (``history export --confirm``)."""
    return _keys(settings.history_repositories if settings is not None else None)


def _share_all(settings: Settings | None) -> bool:
    """``history share all``: every repository is shared without a preview, except revoked keys."""
    return settings is not None and settings.history_share == SHARE_ALL


def _revoked(settings: Settings | None) -> frozenset[str]:
    """The keys ``history revoke`` took out of ``history share all``."""
    return _keys(settings.history_revoked if settings is not None else None)


def _shares(settings: Settings | None, key: str) -> bool:
    """Whether this machine shares ``key``'s history: approved, or every key but the revoked ones."""
    return key in _approved(settings) or (_share_all(settings) and key not in _revoked(settings))


def _machine(state_dir=None, library=None) -> _Machine | None:
    """This machine's sync settings and library; None while sync is not set up here."""
    state_dir = Path(state_dir or engine.default_state_dir()).expanduser().resolve()
    settings = Settings.load(state_dir / SETTINGS_FILE)
    if settings is None:
        return None
    configured = library or settings.library or engine.default_library()
    return _Machine(state_dir, settings, Path(configured).expanduser().resolve())


def _read_state(state_dir: Path) -> dict:
    try:
        value = json.loads((state_dir / HISTORY_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _change_state(state_dir: Path, change) -> dict:
    """Read, change and write ``user-sync-history.json`` under its lock; returns the new state."""
    with file_lock(state_dir / _STATE_LOCK):
        state = _read_state(state_dir)
        before = json.dumps(state, sort_keys=True)
        change(state)
        if json.dumps(state, sort_keys=True) != before:
            user_library.atomic_write(state_dir / HISTORY_STATE_FILE,
                                      json.dumps(state, indent=2, ensure_ascii=False).encode() + b"\n")
        return state


def _record_error(machine: _Machine, reason: str, message: str, key: str | None) -> None:
    def change(state):
        state["error"] = {"reason": reason, "message": message, "key": key, "time": _now()}
    try:
        _change_state(machine.state_dir, change)
    except OSError:
        logger.warning("could not record a history sync failure: %s: %s", reason, message)


def _clear_error(state: dict, key: str) -> None:
    """Forget the failure recorded for ``key``: status must not show it once nothing is exported."""
    if isinstance(state.get("error"), dict) and state["error"].get("key") == key:
        state["error"] = None


def _clear_key(state: dict, key: str) -> None:
    """Forget the failure and the other origin recorded for a revoked ``key``."""
    _clear_error(state, key)
    if isinstance(state.get("other_origin"), dict):
        state["other_origin"].pop(key, None)


# --- a checkout ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Workspace:
    root: str
    top: bool        # the checkout's top level, not a folder inside it
    key: str
    origin: str | None


# root -> (when git was last asked, what it last answered, whether it answered that time)
_WORKSPACES: dict[str, tuple[float, _Workspace, bool]] = {}
_WORKSPACES_GUARD = threading.Lock()


def _root_key(path) -> str:
    """The one spelling of a checkout's root that the registry and every lookup use.

    Links resolved, and on Windows also short names (``RUNNER~1``), forward slashes and case:
    ``git`` prints ``C:/Users/...`` where Python spells ``C:\\Users\\...``.
    """
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))


def _top_level(root: str) -> bool:
    """Whether git names ``root`` itself as the checkout; raises ``GitUnanswered`` like ``ask_git``."""
    top = (executables.ask_git(root, "rev-parse", "--show-toplevel") or "").strip()
    try:
        return bool(top) and _root_key(top) == _root_key(root)
    except OSError:
        return False


def _journal_roots(machine: "_Machine | None") -> set[str]:
    """Where this machine's fallback journal lives: next to its sync state, or a test's override."""
    if machine is None:
        return set()
    roots = {_root_key(Path(machine.state_dir).parent / "unresolved")}
    if fallback.ROOT_OVERRIDE is not None:
        roots.add(_root_key(fallback.ROOT_OVERRIDE))
    return roots


def _workspace(root, machine: "_Machine | None" = None, *, last_known: bool = False) -> _Workspace:
    """A checkout's key, origin and whether it is the top level; remembered for a few seconds.

    When git does not answer, that is no answer about the checkout: read as "no origin", one slow
    git took a repository out of sync, and its history index shrank to the local journal. The
    call then raises ``GitUnanswered``; with ``last_known`` it returns what git last said of the
    checkout, here or when this machine registered it, and raises only when nothing is known.
    Readers and the records of deletions pass it; what shares entries asks git again next time.

    This machine's fallback journal (#292) is a repository of its own: ``FALLBACK_KEY`` with
    ``FALLBACK_ORIGIN``, the same on every machine. Only its own path next to the sync state
    counts, with the marker the journal writes, and never git: a dotfiles repository around the
    state directory lends it no origin, and a marker planted elsewhere names nothing.
    """
    root = _root_key(root)
    if root in _journal_roots(machine) and fallback.is_journal_root(root):
        return _Workspace(root, True, FALLBACK_KEY, FALLBACK_ORIGIN)
    now = time.monotonic()
    with _WORKSPACES_GUARD:
        cached = _WORKSPACES.get(root)
    if cached is not None and now - cached[0] < WORKSPACE_SECONDS and (cached[2] or last_known):
        return cached[1]
    from src.user_flows import repo_key
    try:
        key, origin = repo_key(Path(root), strict=True)
        workspace, answered = _Workspace(root, _top_level(root), key, origin), True
    except executables.GitUnanswered as error:
        workspace, answered = cached[1] if cached is not None else _registered(machine, root), False
        if not last_known or workspace is None:
            raise
        logger.warning("%s; using its last known origin", error)
    with _WORKSPACES_GUARD:
        _WORKSPACES[root] = (now, workspace, answered)
    return workspace


def _record(registry: dict[str, dict], root: str) -> dict | None:
    """The registry's record of a checkout, also one kept under another spelling of its root
    (an older version, another platform's form)."""
    if root in registry:
        return registry[root]
    return next((record for kept, record in registry.items() if _root_key(kept) == root), None)


def _registered(machine: "_Machine | None", root: str) -> _Workspace | None:
    """The checkout as this machine's registry knows it; only top levels with an origin are there."""
    record = _record(_roots(machine), root) if machine is not None else None
    if not isinstance(record, dict) or not all(isinstance(record.get(name), str) for name in ("key", "origin")):
        return None
    return _Workspace(root, True, record["key"], record["origin"])


def _shared(workspace: _Workspace) -> bool:
    return workspace.top and bool(workspace.origin) and scope.is_group(f"repos/{workspace.key}")


def _journal_ids(root: str) -> set[str]:
    reader = journal.HistoryReader(os.path.join(root, "history.md"), os.path.join(root, "history"))
    return {entry.id for entry in reader.journal_entries()}


def _register(machine: _Machine, workspace: _Workspace, fresh=frozenset()) -> dict:
    """Remember a checkout in the registry; returns its record (key, origin, watermark, unreviewed).

    A checkout that joins an approved key (first seen, or its origin changed) keeps its existing
    entries as ``unreviewed``: approval covered what the owner saw, not this checkout's past.
    Under ``history share all`` the marks are kept but not applied (``_unreviewed``), so they
    hold again for anything still unshared once ``history share approved`` returns to the review.
    ``fresh`` are ids this process appended through sync in that checkout: new turns, not past.
    """
    current = _record(_roots(machine), workspace.root)
    joins = current is None or current.get("key") != workspace.key or current.get("origin") != workspace.origin
    unreviewed = sorted(_journal_ids(workspace.root) - set(fresh)) \
        if joins and workspace.key in _approved(machine.settings) else []

    def change(state):
        roots = state.setdefault("roots", {})
        for root in [root for root in roots if root != workspace.root and _root_key(root) == workspace.root]:
            moved = roots.pop(root)
            kept = roots.setdefault(workspace.root, moved)
            if kept is not moved and moved.get("unreviewed"):
                kept["unreviewed"] = sorted(set(kept.get("unreviewed") or ()) | set(moved["unreviewed"]))
        record = roots.setdefault(workspace.root, {})
        if record.get("key") != workspace.key or record.get("origin") != workspace.origin:
            record.clear()
            record.update(key=workspace.key, origin=workspace.origin, watermark=None)
            if unreviewed:
                record["unreviewed"] = unreviewed
    return _change_state(machine.state_dir, change)["roots"][workspace.root]


def _roots(machine: _Machine) -> dict[str, dict]:
    roots = _read_state(machine.state_dir).get("roots", {})
    return roots if isinstance(roots, dict) else {}


# --- the library --------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Repository:
    machine: _Machine
    key: str
    origin: str

    @property
    def group(self) -> str:
        return f"repos/{self.key}"

    @property
    def label(self) -> str:
        return self.machine.label

    @property
    def library(self) -> Path:
        return self.machine.library

    def relative(self, label: str) -> str:
        return f"{self.group}/{SEGMENTS}/{label}"


def _scopes(library: Path) -> scope.Scopes:
    """The working tree's exclusions; a malformed file raises, because "exclude nothing" could leak."""
    path = library / scope.SCOPES_PATH
    if path.is_symlink():
        raise scope.ScopeError(f"{scope.SCOPES_PATH} must not be a symlink")
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = None
    return scope.parse_scopes(data)


def _excluded(repo: _Repository, scopes: scope.Scopes) -> bool:
    return repo.group in scopes.exclude or "history" in scopes.exclude


def _directory(base: Path, relative: str, *, create: bool) -> Path | None:
    """``base/relative`` with every part a real directory (created when ``create``); None if unsafe."""
    current = base
    for part in relative.split("/"):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(current, 0o700)
            except OSError:
                return None
            continue
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode) or scope.is_link(info, current):
            return None
    return current


def _regular(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not scope.is_link(info, path)


def _parts(directory: Path, month: str | None = None) -> list[tuple[str, int, Path]]:
    """``(month, number, path)`` of the segment parts in ``directory``, oldest first."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    parts = []
    for name in names:
        match = _PART.fullmatch(name)
        if match and (month is None or match["month"] == month) and _regular(directory / name):
            parts.append((match["month"], int(match["number"] or 1), directory / name))
    return sorted(parts)


def _part_name(month: str, number: int) -> str:
    return f"{month}.md" if number == 1 else f"{month}-{number}.md"


def _stored_origin(repo: _Repository) -> tuple[bool, str | None]:
    """``(usable, origin)`` of the group's ``.repo.json``; not usable when it is a link or not a file."""
    meta = repo.library / repo.group / REPO_META
    if meta.is_symlink() or (meta.exists() and not _regular(meta)):
        return False, None
    try:
        value = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, None
    origin = value.get("origin") if isinstance(value, dict) else None
    return True, origin if isinstance(origin, str) and origin else None


class _Recent(OrderedDict):
    """A small least-recently-used map: a long-running server keeps only what it touches often."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
            return self[key]
        return default

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.limit:
            self.popitem(last=False)


_HEADERS: _Recent = _Recent(1024)    # path -> (stat key, origin named in the header)
_KNOWN: _Recent = _Recent(128)       # path -> (stat key, ids of the part's complete blocks)
_TIMED: _Recent = _Recent(128)       # path -> (stat key, (id, time) of the part's complete blocks)
_VERDICTS: _Recent = _Recent(16384)  # (label, origin, id) -> why the entry stays here, or None
_CACHE_GUARD = threading.Lock()
_MISSING = object()


def _stat_key(path: Path) -> tuple[int, int, int] | None:
    """Inode, size and mtime: a file replaced by another of the same size and time still differs."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def _header_origin(path: Path) -> str | None:
    """The ``repo:`` line of a part's header, read once per inode, size and mtime."""
    key = _stat_key(path)
    if key is None:
        return None
    with _CACHE_GUARD:
        cached = _HEADERS.get(str(path))
        if cached is not None and cached[0] == key:
            return cached[1]
    try:
        with open(path, "rb") as stream:
            head = stream.read(2048).decode("utf-8", "replace")
    except OSError:
        return None
    origin = None
    lines = head.lstrip("\ufeff").splitlines()  # CRLF from a Windows text-mode write, or a BOM
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            line = line.strip()
            if line == "---":
                break
            if line.startswith("repo:"):
                origin = line[len("repo:"):].strip() or None
                break
    with _CACHE_GUARD:
        _HEADERS[str(path)] = (key, origin)
    return origin


def _block_end(label: str) -> bytes:
    """How every complete block of ``label`` ends: its machine line and a blank line."""
    return f"\n{_MACHINE_LINE} {label}\n\n".encode("utf-8")


def _known_ids(path: Path) -> frozenset[str]:
    """Ids of a part's complete blocks, read once per inode, size and mtime.

    Only blocks up to the last ``\\n**Machine:** <label>\\n\\n`` count: a block a crash or a full
    disk cut short, or one that lost its final blank line, is missing, so the next run removes it
    and appends the entry again whole.
    """
    return _complete(path, _KNOWN, lambda entries: frozenset(entry.id for entry in entries))


def _known_times(path: Path) -> frozenset[tuple[str, str]]:
    """``(id, time)`` of a part's complete blocks, read once per inode, size and mtime: a deletion
    record names an entry by both, and a replacement keeps the id of the entry it replaced."""
    return _complete(path, _TIMED, lambda entries: frozenset((entry.id, entry.timestamp) for entry in entries))


def _complete(path: Path, cache: "_Recent", summary):
    """``summary`` of a part's complete blocks, cached in ``cache`` by inode, size and mtime."""
    try:
        with open(path, "rb") as stream:
            info = os.fstat(stream.fileno())
            key = (info.st_ino, info.st_size, info.st_mtime_ns)
            with _CACHE_GUARD:
                cached = cache.get(str(path))
                if cached is not None and cached[0] == key:
                    return cached[1]
            data = stream.read()
    except OSError:
        return frozenset()
    end = _block_end(path.parent.name)
    cut = data.rfind(end)
    data = data[:cut + len(end)] if cut >= 0 else b""
    value = summary(journal.HistoryReader._parse(data.decode("utf-8", "replace")))
    with _CACHE_GUARD:
        cache[str(path)] = (key, value)
    return value


def _segments(repo: _Repository, scopes: scope.Scopes | None = None, *, own: bool = True,
              others: bool = True) -> tuple[list[tuple[str, Path]], list[str]]:
    """``(label, path)`` of the key's segment parts that belong to this repository, and the
    origins found in parts that name another one (skipped).

    Parts excluded one by one, and parts whose header names another origin, are left out.
    """
    found, foreign = [], []
    base = _directory(repo.library, f"{repo.group}/{SEGMENTS}", create=False)
    try:
        labels = sorted(os.listdir(base)) if base is not None else []
    except OSError:
        labels = []
    for label in labels:
        mine = label == repo.label
        if not _LABEL.fullmatch(label) or (mine and not own) or (not mine and not others):
            continue
        directory = _directory(base, label, create=False)
        for _, _, path in _parts(directory) if directory is not None else ():
            relative = f"{repo.relative(label)}/{path.name}"
            if scopes is not None and relative in scopes.exclude_files:
                continue
            try:
                if path.stat().st_size > scope.MAX_FILE_BYTES:
                    continue  # never synced, so not a segment of this library
            except OSError:
                continue
            origin = _header_origin(path)
            if origin != repo.origin:
                foreign.append(origin or "unknown")  # never skipped silently
                continue
            found.append((label, path))
    return found, sorted(set(foreign))


def _shared_ids(repo: _Repository, scopes: scope.Scopes | None = None) -> set[str]:
    """Ids this machine has shared for the key: those in its own segments."""
    ids: set[str] = set()
    for _, path in _segments(repo, scopes, others=False)[0]:
        ids |= _known_ids(path)
    return ids


def _shared_times(repo: _Repository, scopes: scope.Scopes | None = None) -> set[tuple[str, str]]:
    """``(id, time)`` of what this machine has shared for the key."""
    pairs: set[tuple[str, str]] = set()
    for _, path in _segments(repo, scopes, others=False)[0]:
        pairs |= _known_times(path)
    return pairs


def _other_origins(repo: _Repository, scopes: scope.Scopes | None) -> list[str]:
    """Other origins named by the key's parts (any label) or by its group's ``.repo.json``."""
    found = set(_segments(repo, scopes)[1])
    usable, stored = _stored_origin(repo)
    if usable and stored and stored != repo.origin:
        found.add(stored)
    return sorted(found)


def _note_other_origin(machine: _Machine, repo: _Repository, found: list[str]) -> None:
    def change(state):
        records = state.setdefault("other_origin", {})
        if found:
            records[repo.key] = {"origin": repo.origin, "found": found}
        else:
            records.pop(repo.key, None)
    _change_state(machine.state_dir, change)


# --- the entry as a segment stores it ------------------------------------------------------------


@dataclass(frozen=True)
class _Item:
    id: str
    month: str
    timestamp: str
    intent: str
    text: str


def _header(label: str, month: str, origin: str) -> str:
    return ("---\n"
            f"repo: {origin}\n"
            f"machine: {label}\n"
            f"month: {month}\n"
            f"format_version: {FORMAT}\n"
            "---\n")


def _item(entry, body: str, label: str, origin: str) -> tuple[_Item | None, str | None]:
    """``(item, None)``, or ``(None, reason)`` for an entry that stays on this machine.

    The verdict is remembered per id, so counting waiting entries scans each entry once.
    """
    month = entry.timestamp[:7]
    reason = None
    item = None
    if not _MONTH.fullmatch(month):
        reason = "invalid"
    else:
        lines = [line for line in body.split("\n") if not line.startswith(_MACHINE_LINE)]
        text = "\n" + "\n".join(lines + [f"{_MACHINE_LINE} {label}"]) + "\n\n"
        alone = (_header(label, month, origin) + text).encode("utf-8")  # the part it would start
        if scope.scan(alone):
            reason = "secret"
        elif len(alone) > PART_BYTES:
            reason = "too_large"  # it could never sync in one part
        else:
            item = _Item(entry.id, month, entry.timestamp, entry.intent, text)
    with _CACHE_GUARD:
        _VERDICTS[(label, origin, entry.id)] = reason
    return item, reason


def _journal(root: str, since_month: str | None = None) -> dict[str, tuple]:
    """``id -> (entry, block)`` of a checkout's journal; a later copy of an id wins.

    ``history.md`` and a pending rotation are read whole; ``since_month`` only skips archives of
    earlier months. No entry is skipped for its time, so a wrong clock never hides one.
    """
    found: dict[str, tuple] = {}
    blocks = journal.journal_blocks(os.path.join(root, "history.md"), os.path.join(root, "history"),
                                    since_month=since_month)
    for entry, body in blocks:
        if entry.id not in found or entry.timestamp > found[entry.id][0].timestamp:
            found[entry.id] = (entry, body)
    return found


def _archive_month(watermark) -> str | None:
    """The first archive month a run reads: that of the watermark, but never later than now."""
    if not isinstance(watermark, str) or not _MONTH.fullmatch(watermark[:7]):
        return None
    return min(watermark, _now())[:7]


# --- writing ------------------------------------------------------------------------------------


class _Busy(Exception):
    """The library's lock stayed held for the whole wait."""


def _acquire(stack: ExitStack, path: Path, wait: float) -> None:
    """Take ``path``'s lock without blocking; retry with backoff for ``wait`` seconds, else raise ``_Busy``."""
    deadline = time.monotonic() + wait
    delay = 0.05
    while True:
        try:
            stack.enter_context(file_lock(path, blocking=False))
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Busy(f"the library lock stayed held for {wait:.0f} s") from None
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 2.0)


def _repair(path: Path, label: str) -> bool:
    """Cut a block a crash left half written at the end of a part; True when it cut something.

    A part is created whole (header and first block), so only appended blocks can be cut short.
    """
    end = _block_end(label)
    with open(path, "rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - len(end)))
        tail = stream.read()
    if tail.endswith(end):
        return False
    data = path.read_bytes()
    keep = data.rfind(end)
    if keep < 0:
        raise OSError(f"{path.name} holds no complete entry of {label}")
    os.truncate(path, keep + len(end))
    return True


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view):]


def _create(path: Path, data: bytes) -> None:
    """Write a new part whole (header and blocks): it never exists half written."""
    user_library.atomic_write(path, data)


def _append(path: Path, data: bytes) -> None:
    """Append ``data`` to an existing part with one write and one fsync."""
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        _write_all(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _tombstones(state_dir: Path, key: str) -> list[tuple[str, str]]:
    """The ``(id, time)`` of entries deleted from a journal of ``key`` here, the newest ``DELETED_KEEP``."""
    pending = (_read_state(state_dir).get("deleted") or {}).get(key) or []
    return [(pair[0], pair[1]) for pair in pending
            if isinstance(pair, list) and len(pair) == 2 and all(isinstance(value, str) for value in pair)]


def _write(repo: _Repository, items: list[_Item], *, wait: float, tombstones=()) -> dict:
    """Append ``items`` (oldest first) to this machine's segments under the library lock, after
    taking the ``tombstones`` (``(id, time)`` of deleted entries) out of them.

    Returns ``{"status", "written": [ids], "present": [ids], "held": [ids], "removed": [ids]}``: ``present`` were
    already in the month's parts, ``held`` belong to a month whose part is excluded one by one and
    stay on this machine. Each part gets one write and one fsync. A failure part way returns what
    was written before it with ``status: failed``; nothing is ever written twice, because ids
    already in the parts are skipped under the lock. The settings are read again under the lock:
    a revoke or a pause that came while this run waited for it wins.
    """
    library, label = repo.library, repo.label
    empty = {"written": [], "present": [], "held": [], "removed": []}
    if not (library / ".git").is_dir():  # moved or gone: never recreate it
        return {"status": "failed", "reason": "no_library", "message": f"{library} is not a synced library", **empty}
    changed: list[str] = []
    written: list[str] = []
    present: list[str] = []
    held: list[str] = []
    removed: list[str] = []
    try:
        with ExitStack() as stack:
            _acquire(stack, library / ".lock", wait)
            settings = Settings.load(repo.machine.state_dir / SETTINGS_FILE)
            if not _shares(settings, repo.key):
                return {"status": "skipped", "reason": "not_approved", **empty}
            if settings.paused or not settings.started:
                return {"status": "skipped", "reason": "paused" if settings.paused else "not_started", **empty}
            scopes = _scopes(library)
            if _excluded(repo, scopes):
                return {"status": "skipped", "reason": "excluded", **empty}
            usable, stored = _stored_origin(repo)
            if not usable:
                return {"status": "failed", "reason": "unsafe_path", "message": f"{repo.group}/{REPO_META}", **empty}
            if stored and stored != repo.origin:
                return {"status": "skipped", "reason": "other_origin", "found": [stored], **empty}
            relative = repo.relative(label)
            directory = _directory(library, relative, create=True)
            if directory is None:
                return {"status": "failed", "reason": "unsafe_path", "message": relative, **empty}
            if stored != repo.origin:
                # The format of src.user_flows, so two machines write the same bytes.
                user_library.atomic_write(library / repo.group / REPO_META,
                                          json.dumps({"origin": repo.origin}, indent=2).encode() + b"\n")
                changed.append(f"{repo.group}/{REPO_META}")
            by_part: dict[str, list[tuple[str, str]]] = {}
            for entry_id, timestamp in tombstones:
                by_part.setdefault(timestamp[:7], []).append((entry_id, timestamp))
            for month, deleted in sorted(by_part.items()):
                for _, _, path in _parts(directory, month):
                    present_ids = _known_ids(path)
                    wanted = [pair for pair in deleted if pair[0] in present_ids]
                    if not wanted or _header_origin(path) != repo.origin:
                        continue
                    # surrogateescape keeps every byte, a block a crash cut short included.
                    text = path.read_bytes().decode("utf-8", "surrogateescape")
                    taken = []
                    for entry_id, timestamp in wanted:
                        try:
                            text = journal.without_entry(text, entry_id, timestamp)
                        except journal.EntryChanged:
                            continue  # the same id at another time: another entry
                        taken.append(entry_id)
                    if not taken:
                        continue
                    if journal._HEADER_RE.search(text):
                        user_library.atomic_write(path, text.encode("utf-8", "surrogateescape"))
                    else:
                        path.unlink()  # a part without entries would stop every later write of its month
                    with _CACHE_GUARD:
                        _KNOWN.pop(str(path), None)
                    if f"{relative}/{path.name}" not in changed:
                        changed.append(f"{relative}/{path.name}")
                    removed.extend(taken)
            dropped = set(tombstones)
            items = [item for item in items if (item.id, item.timestamp) not in dropped]
            by_month: dict[str, list[_Item]] = {}
            for item in items:
                by_month.setdefault(item.month, []).append(item)
            for month, month_items in sorted(by_month.items()):
                parts = _parts(directory, month)
                for _, _, path in parts:
                    if _header_origin(path) != repo.origin:
                        return {"status": "skipped", "reason": "other_origin",
                                "found": [_header_origin(path) or "unknown"],
                                "written": written, "present": present, "held": held}
                if parts and _repair(parts[-1][2], label):
                    with _CACHE_GUARD:
                        _KNOWN.pop(str(parts[-1][2]), None)
                known = set().union(*(_known_ids(path) for _, _, path in parts))
                names = {f"{relative}/{path.name}" for _, _, path in parts}
                number = parts[-1][1] if parts else 1
                if names & scopes.exclude_files or f"{relative}/{_part_name(month, number)}" in scopes.exclude_files:
                    present += [item.id for item in month_items if item.id in known]
                    held += [item.id for item in month_items if item.id not in known]
                    continue
                header = _header(label, month, repo.origin).encode("utf-8")
                path = directory / _part_name(month, number)
                exists = bool(parts)
                size = path.stat().st_size if exists else len(header)
                count = len(_known_ids(path)) if exists else 0
                batch: list[bytes] = []
                batch_ids: list[str] = []

                def flush():
                    if not batch:
                        return
                    data = b"".join(batch)
                    previous = _KNOWN.get(str(path)) if exists else None
                    if exists:
                        _append(path, data)
                    else:
                        _create(path, header + data)
                    if f"{relative}/{path.name}" not in changed:
                        changed.append(f"{relative}/{path.name}")
                    written.extend(batch_ids)
                    with _CACHE_GUARD:  # the part's ids, without parsing it again
                        if previous is not None or not exists:
                            ids = (previous[1] if previous is not None else frozenset()) | set(batch_ids)
                            _KNOWN[str(path)] = (_stat_key(path), frozenset(ids))
                        else:
                            _KNOWN.pop(str(path), None)
                    batch.clear()
                    batch_ids.clear()

                for index, item in enumerate(month_items):
                    if item.id in known:
                        present.append(item.id)
                        continue
                    data = item.text.encode("utf-8")
                    if count and size + len(data) > PART_BYTES:
                        flush()
                        number += 1
                        path = directory / _part_name(month, number)
                        if f"{relative}/{path.name}" in scopes.exclude_files:
                            held += [later.id for later in month_items[index:] if later.id not in known]
                            break
                        exists, size, count = False, len(header), 0
                    batch.append(data)
                    batch_ids.append(item.id)
                    size, count = size + len(data), count + 1
                    known.add(item.id)
                flush()
            changed += user_library.ensure_root_files(library)
    except _Busy as error:
        return {"status": "failed", "reason": "library_busy", "message": str(error),
                "written": written, "present": present, "held": held}
    except scope.ScopeError as error:
        return {"status": "failed", "reason": "scopes_invalid", "message": str(error),
                "written": written, "present": present, "held": held}
    except OSError as error:
        return {"status": "failed", "reason": "write_failed", "message": f"{type(error).__name__}: {error}",
                "written": written, "present": present, "held": held}
    finally:
        user_library.notify(library, changed)
    status = "exported" if written else "removed" if removed else "unchanged"
    return {"status": status, "written": written, "present": present, "held": held, "removed": removed}


# --- the reconcile ------------------------------------------------------------------------------


def _full_stamp() -> str:
    """A new value of a registry record's ``full``: which release asked for a full read."""
    return f"{_now()}-{os.urandom(4).hex()}"


def _unreviewed(machine: _Machine, record: dict) -> set[str]:
    """A checkout's entries that wait for a review; none under ``history share all``."""
    return set() if machine.share_all else set(record.get("unreviewed") or ())


def _waiting(repo: _Repository, roots: dict[str, dict], approved: bool) -> int:
    """Entries of the key's checkouts that wait for the owner here and could be shared.

    Not approved: every entry not shared yet. Approved: the unreviewed entries of checkouts that
    joined after the approval (none under ``history share all``). Entries the scanner keeps on this
    machine never count, so the count can always be cleared by approving.
    """
    shared = _shared_ids(repo)
    candidates: dict[str, str] = {}   # id -> root
    for root, record in roots.items():
        ids = _journal_ids(root) if not approved else _unreviewed(repo.machine, record)
        for entry_id in ids - shared:
            candidates.setdefault(entry_id, root)
    # The verdicts are counted from this call's own copy: the cache is bounded, and with more
    # waiting entries than it holds, reading the count back from it would cap the count.
    with _CACHE_GUARD:
        verdicts = {entry_id: _VERDICTS.get((repo.label, repo.origin, entry_id), _MISSING)
                    for entry_id in candidates}
    unknown = {entry_id for entry_id, verdict in verdicts.items() if verdict is _MISSING}
    current = _now()[:7]
    for root in {candidates[entry_id] for entry_id in unknown}:
        wanted = {entry_id for entry_id in unknown if candidates[entry_id] == root}
        for since in (current, None):  # a new turn is in history.md: the whole journal only when needed
            for entry_id, (entry, body) in _journal(root, since).items():
                if entry_id in wanted:
                    item, reason = _item(entry, body, repo.label, repo.origin)
                    verdicts[entry_id] = None if item is not None else reason
                    wanted.discard(entry_id)
            if not wanted:
                break
    return sum(1 for verdict in verdicts.values() if verdict is None)


def _set_waiting(machine: _Machine, repo: _Repository, count: int) -> None:
    def change(state):
        waiting = state.setdefault("waiting", {})
        if count:
            waiting[repo.key] = {"origin": repo.origin, "entries": count}
        else:
            waiting.pop(repo.key, None)
    _change_state(machine.state_dir, change)


def reconcile(root, *, state_dir=None, library=None, full: bool = False,
              wait: float | None = None, fresh=frozenset()) -> dict:
    """Share the checkout's journal entries that this machine's segment lacks.

    Registers the checkout, counts its waiting entries, and for an approved repository appends
    every reviewed entry missing from this machine's segment (all archives with ``full``).
    Never raises: a failure is recorded as ``history_error`` and left to the next run. ``wait``
    defaults to ``LOCK_WAIT_SECONDS``; ``fresh`` see ``_register``.
    """
    try:
        return _reconcile(root, state_dir=state_dir, library=library, full=full,
                          wait=LOCK_WAIT_SECONDS if wait is None else wait, fresh=fresh)
    except Exception as error:  # noqa: BLE001 - the caller is a worker or a command; record, never raise
        machine = None
        try:
            machine = _machine(state_dir, library)
            if machine is not None:
                _record_error(machine, "reconcile_failed", f"{type(error).__name__}: {error}", None)
        except Exception:  # noqa: BLE001
            pass
        if machine is None:
            logger.warning("sharing the history of %s failed", root, exc_info=True)
        return {"status": "failed", "reason": "reconcile_failed", "message": f"{type(error).__name__}: {error}"}


def _reconcile(root, *, state_dir, library, full: bool, wait: float, fresh) -> dict:
    machine = _machine(state_dir, library)
    if machine is None:
        return {"status": "skipped", "reason": "not_set_up"}
    if not _LABEL.fullmatch(machine.label or ""):
        return {"status": "skipped", "reason": "label"}
    try:
        workspace = _workspace(root, machine)
    except executables.GitUnanswered as error:  # what it shares goes by git's answer of now; the next run asks again
        logger.warning("%s; its history is shared at the next run", error)
        return {"status": "skipped", "reason": "git_unanswered"}
    if not workspace.top:
        return {"status": "skipped", "reason": "not_top_level"}
    if not _shared(workspace):
        return {"status": "skipped", "reason": "no_origin"}
    record = _register(machine, workspace, fresh)
    # A release changes the settings before it stamps ``full``: a run that sees its stamp must
    # also see the settings it released under.
    machine = _machine(state_dir, library) or machine
    repo = _Repository(machine, workspace.key, workspace.origin)
    approved = machine.shares(repo.key)
    try:
        scopes = _scopes(repo.library)
    except scope.ScopeError as error:
        if approved:
            _record_error(machine, "scopes_invalid", str(error), repo.key)
        return {"status": "failed", "reason": "scopes_invalid"}
    others = _other_origins(repo, scopes)
    _note_other_origin(machine, repo, others)   # whether approved or not
    roots = {path: value for path, value in _roots(machine).items() if value.get("key") == repo.key}
    _set_waiting(machine, repo, _waiting(repo, roots or {workspace.root: record}, approved))
    if not approved:
        _change_state(machine.state_dir, lambda state: _clear_error(state, repo.key))
        return {"status": "waiting", "key": repo.key}
    if not machine.settings.started:
        return {"status": "skipped", "reason": "not_started"}
    if machine.settings.paused:
        return {"status": "skipped", "reason": "paused"}
    if _excluded(repo, scopes):
        return {"status": "skipped", "reason": "excluded"}
    # ``full`` in the record: a catch-up that releases older entries (an approval, ``share all``)
    # has not finished this checkout yet, so archives before the watermark still count. It is a
    # stamp: only a run that read this very stamp may clear it, so a run that began before the
    # release (with the old settings and record) never does.
    stamp = record.get("full")
    full_read = full or bool(stamp)
    since_month = None if full_read else _archive_month(record.get("watermark"))
    entries = sorted(_journal(workspace.root, since_month).values(), key=lambda pair: (pair[0].timestamp, pair[0].id))
    known = _shared_ids(repo, scopes)
    unreviewed = _unreviewed(machine, record)
    tombstones = _tombstones(machine.state_dir, repo.key)
    dropped = set(tombstones)
    # Deleted entries this machine still shares, by id and time: a replacement keeps the id of the
    # entry it replaced, so once its copy is shared the record names nothing shared, and an
    # unchanged run does not call the writer for it again (#701 review).
    shared = _shared_times(repo, scopes) if any(entry_id in known for entry_id, _ in tombstones) else set()
    shared_deleted = [pair for pair in tombstones if pair in shared]
    # An id whose shared copy this run takes out is free again: a later entry under it, such as the
    # corrected answer that replaced a deleted one under its key (#701), is shared in the same run.
    # The write checks each month's part again after the removal, so nothing is shared twice.
    freed = {entry_id for entry_id, _ in shared_deleted}
    items, skipped = [], Counter()
    for entry, body in entries:
        if (entry.id in known and entry.id not in freed) or (entry.id, entry.timestamp) in dropped:
            continue
        if entry.id in unreviewed:
            skipped["unreviewed"] += 1   # waits for the owner's review: history export lists it
            continue
        item, reason = _item(entry, body, repo.label, repo.origin)
        if item is None:
            skipped[reason] += 1
        else:
            items.append(item)
    outcome = (_write(repo, items, wait=wait, tombstones=shared_deleted) if items or shared_deleted
               else {"status": "unchanged", "written": [], "present": [], "held": [], "removed": []})
    if outcome["status"] == "skipped" and outcome.get("reason") == "other_origin":
        _note_other_origin(machine, repo, sorted(set(others) | set(outcome.get("found", []))))
    # The watermark (which archive months a run skips) moves past every entry handled; the first
    # one left (failed or held) stops it. After a read of every archive it is set, not only moved
    # forward, so an older entry left over keeps its month readable without another full read.
    pending = {item.id for item in items} - set(outcome["written"]) - set(outcome["present"])
    stop = next((entry.timestamp for entry, _ in entries if entry.id in pending), None)
    reached = [entry.timestamp for entry, _ in entries if stop is None or entry.timestamp < stop]
    failed = outcome["status"] == "failed"

    def change(state):
        current = state.setdefault("roots", {}).setdefault(workspace.root, {"key": repo.key, "origin": repo.origin})
        if outcome["status"] != "skipped":
            if full_read and (reached or pending):
                current["watermark"] = reached[-1] if reached else None
            elif reached:
                current["watermark"] = max([reached[-1]] + ([current["watermark"]] if current.get("watermark") else []))
        if stamp and current.get("full") == stamp and outcome["status"] not in ("failed", "skipped"):
            current.pop("full", None)  # this release's full read is done
        if failed:
            state["error"] = {"reason": outcome["reason"], "message": outcome.get("message"), "key": repo.key,
                              "time": _now()}
        elif state.get("error") and state["error"].get("key") in (None, repo.key):
            state["error"] = None
    _change_state(machine.state_dir, change)
    return {**outcome, "key": repo.key, "skipped": dict(skipped)}


def reconcile_all(*, state_dir=None, library=None, keys=None, full: bool = False,
                  wait: float | None = None, deadline: float | None = None) -> list[dict]:
    """``reconcile`` every registered checkout (of ``keys`` only, when given); forget removed ones.

    With ``deadline`` (``time.monotonic``), lock waits share it, and checkouts it does not reach
    are left to the next run (``status: left``).
    """
    machine = _machine(state_dir, library)
    if machine is None:
        return []
    results = []
    for root, record in sorted(_roots(machine).items()):
        if keys is not None and record.get("key") not in keys:
            continue
        if not os.path.isdir(root):
            _change_state(machine.state_dir, lambda state, root=root: state.get("roots", {}).pop(root, None))
            continue
        budget = wait
        if deadline is not None:
            budget = deadline - time.monotonic()
            if budget <= 0:
                results.append({"root": root, "status": "left", "reason": "deadline", "key": record.get("key")})
                continue
        results.append({"root": root, **reconcile(root, state_dir=state_dir, library=library,
                                                  full=full, wait=budget)})
    return results


def _summary(results: list[dict]) -> dict:
    """What a command's catch-up did, for its output."""
    shared = sum(len(result.get("written", [])) for result in results)
    left = [result for result in results if result.get("status") == "left"
            or result.get("reason") == "library_busy"]
    message = f"{shared} entries shared from {len(results)} checkouts"
    if left:
        message += (f"; {len(left)} checkouts left to the next run (the library was busy): a server "
                    "with sync, its next start or another resume catches them up")
    return {"checkouts": len(results), "shared": shared, "left": len(left), "message": message}


# --- one worker per process ---------------------------------------------------------------------


class _Exporter:
    """Reconciles dirty checkouts in one daemon thread; requests for the same checkout coalesce.

    A catch-up of every checkout and single checkouts are kept apart, so a checkout marked while a
    catch-up waits is never lost: after the catch-up, those it did not cover run as well.
    """

    def __init__(self):
        self._condition = threading.Condition()
        # (state_dir, library) -> {"every": bool, "roots": {root: ids appended there through sync}}
        self._pending: dict[tuple, dict] = {}
        self._busy = 0
        self._thread: threading.Thread | None = None
        self.installed = False

    def mark(self, state_dir, library, root=None, fresh: str | None = None) -> None:
        key = (str(state_dir) if state_dir else None, str(library) if library else None)
        with self._condition:
            pending = self._pending.setdefault(key, {"every": False, "roots": {}})
            if root is None:
                pending["every"] = True
            else:
                ids = pending["roots"].setdefault(_root_key(root), set())
                if fresh:
                    ids.add(fresh)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="history-sync", daemon=True)
                self._thread.start()
            self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending:
                    self._condition.wait()
                key, pending = next(iter(self._pending.items()))
                del self._pending[key]
                self._busy += 1
            state_dir, library = key
            try:
                done = set()
                if pending["every"]:
                    done = {result["root"] for result in reconcile_all(state_dir=state_dir, library=library)}
                done = {_root_key(root) for root in done}
                for root, fresh in sorted(pending["roots"].items()):
                    if root not in done:
                        reconcile(root, state_dir=state_dir, library=library, fresh=frozenset(fresh))
            except Exception:  # noqa: BLE001 - the worker must survive; reconcile records its own failures
                logger.warning("sharing history between machines failed", exc_info=True)
            finally:
                with self._condition:
                    self._busy -= 1
                    self._condition.notify_all()

    def drain(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the pending runs; True when none remain."""
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._pending or self._busy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
        return True


_EXPORTER = _Exporter()


def drain(timeout: float) -> bool:
    """Wait briefly for this process's history sync worker; what is left runs at the next catch-up."""
    return _EXPORTER.drain(timeout)


def request_catch_up(state_dir=None, library=None) -> dict:
    """Catch up every registered checkout: in this process's worker when a server installed it,
    else now within ``CLI_WAIT_SECONDS`` in total. Returns what it did, for the command's output."""
    if _EXPORTER.installed:
        _EXPORTER.mark(state_dir, library)
        return {"queued": True, "message": "the history catch-up runs in this server's worker"}
    return _summary(reconcile_all(state_dir=state_dir, library=library,
                                  deadline=time.monotonic() + CLI_WAIT_SECONDS))


# --- reading ------------------------------------------------------------------------------------


def machine_history(root, *, state_dir=None, library=None) -> journal.MachineHistory | None:
    """The segments ``read_history`` merges for ``root``; None while its history stays local.

    It takes part once sync is set up here, for a checkout's top level with an ``origin``. The
    files are other machines' segments of the key and this machine's own (from its other
    checkouts); none while ``history`` or ``repos/<key>`` is excluded, single excluded parts and
    parts of another origin are left out. Segments already in the library are read also while
    sync is paused or the repository is not approved here. When git does not answer and nothing
    is known of the checkout yet, it raises ``GitUnanswered``: None would say that it is local.
    """
    machine = _machine(state_dir, library)
    if machine is None or not _LABEL.fullmatch(machine.label or ""):
        return None
    workspace = _workspace(root, machine, last_known=True)
    if not _shared(workspace):
        return None
    repo = _Repository(machine, workspace.key, workspace.origin)
    empty = journal.MachineHistory(label=machine.label)
    try:
        scopes = _scopes(repo.library)
    except scope.ScopeError:
        return empty
    usable, stored = _stored_origin(repo)
    if _excluded(repo, scopes) or not usable or (stored and stored != repo.origin):
        return empty
    files, _ = _segments(repo, scopes)
    return journal.MachineHistory(label=machine.label, files=tuple((label, str(path)) for label, path in files),
                                  deleted=frozenset(_tombstones(machine.state_dir, repo.key)))


def _deletion_workspace(history_path: str, machine: _Machine) -> _Workspace | None:
    """The shared checkout whose deletions are kept, by its last known origin when git does not
    answer; None when it shares nothing. A checkout git never described here has shared nothing."""
    try:
        workspace = _workspace(Path(history_path).parent, machine, last_known=True)
    except executables.GitUnanswered:
        return None
    return workspace if _shared(workspace) else None


def record_deletion(history_path: str, entry_id: str, timestamp: str, *, state_dir=None, library=None) -> bool:
    """Keep a journal's deleted entry, by its id and time, until a run takes it out of this
    machine's segments; True when the repository's history takes part in sync here.

    It only writes the sync state, so a process that shares nothing itself, such as the Stop hook
    that logs a turn (``src.memory.turn_log_hook``), records what it removed for the next
    reconcile of a process that does, and merged reads leave the entry out at once (#701 review).
    A state that cannot be written is recorded as ``deletion_unrecorded`` and raises.
    """
    machine = _machine(state_dir, library)
    workspace = _deletion_workspace(history_path, machine) if machine is not None else None
    if workspace is None:
        return False

    def change(state):
        pending = state.setdefault("deleted", {}).setdefault(workspace.key, [])
        if [entry_id, timestamp] not in pending:
            pending.append([entry_id, timestamp])
        del pending[:-DELETED_KEEP]
    try:
        _change_state(machine.state_dir, change)
    except OSError as error:
        # The entry stays in what this machine shared: say so where status shows sync's errors.
        _record_error(machine, "deletion_unrecorded", f"{type(error).__name__}: {error}", workspace.key)
        raise
    return True


def forget_deletion(history_path: str, entry_id: str, timestamp: str, *, state_dir=None, library=None) -> bool:
    """Take back what ``record_deletion`` kept for an entry its journal still holds, because the
    change that was to remove it raised (#701 review: a full disk after the record took the turn out
    of the shared history while this machine's journal kept it). True when a record went."""
    machine = _machine(state_dir, library)
    workspace = _deletion_workspace(history_path, machine) if machine is not None else None
    if workspace is None:
        return False
    taken = []

    def change(state):
        pending = (state.get("deleted") or {}).get(workspace.key)
        if isinstance(pending, list) and [entry_id, timestamp] in pending:
            pending.remove([entry_id, timestamp])
            taken.append(True)
    _change_state(machine.state_dir, change)
    return bool(taken)


def deletion_recorded(history_path: str, entry_id: str, timestamp: str, *, state_dir=None, library=None) -> bool:
    """Whether ``record_deletion`` already keeps this entry's deletion, as a write interrupted inside its
    journal change leaves it: a retry whose change then fails must not take that record back, or the
    next reconcile leaves the entry shared (#773 review). It only reads the sync state. Only a missing
    state means no record: one that cannot be read or parsed raises, where ``_read_state`` reads it as
    empty, so the caller keeps the record (#773 review: an unparsable state took back what an
    interrupted Stop had left)."""
    machine = _machine(state_dir, library)
    workspace = _deletion_workspace(history_path, machine) if machine is not None else None
    if workspace is None:
        return False
    try:
        state = json.loads((machine.state_dir / HISTORY_STATE_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    if not isinstance(state, dict):
        raise ValueError(f"{HISTORY_STATE_FILE} holds no object")
    pending = (state.get("deleted") or {}).get(workspace.key)
    return isinstance(pending, list) and [entry_id, timestamp] in pending


def prepare_deletions(history_path: str, *, state_dir=None, library=None) -> None:
    """Resolve what ``record_deletion`` reads for ``history_path`` before a caller takes the journal's
    locks: this machine's settings and the checkout's key, origin and top level (two git calls),
    which ``WORKSPACE_SECONDS`` keeps, so only the state write happens under the locks (#701 review)."""
    machine = _machine(state_dir, library)
    if machine is not None:
        _deletion_workspace(history_path, machine)


class Integration:
    """What ``install`` hands to ``src.memory.history.set_sync``."""

    def __init__(self, *, state_dir=None, library=None):
        self.state_dir, self.library = state_dir, library

    def appended(self, history_path: str, entry_id: str | None = None) -> None:
        _EXPORTER.mark(self.state_dir, self.library, Path(history_path).parent, fresh=entry_id)

    def deleted(self, history_path: str, entry_id: str, timestamp: str) -> None:
        """Keep a journal's deleted entry until a run takes it out of this machine's segments."""
        if record_deletion(history_path, entry_id, timestamp, state_dir=self.state_dir, library=self.library):
            _EXPORTER.mark(self.state_dir, self.library, Path(history_path).parent)

    def machines(self, history_path: str) -> journal.MachineHistory | None:
        root = Path(history_path).parent
        view = machine_history(root, state_dir=self.state_dir, library=self.library)
        if view is not None:
            machine = _machine(self.state_dir, self.library)
            if machine is not None and _root_key(root) not in _roots(machine):
                _EXPORTER.mark(self.state_dir, self.library, root)  # register it, so its entries can wait
        return view


def install(*, state_dir=None, library=None) -> Integration:
    """Share history through the library from now on in this process, and catch up now.

    The MCP servers call it at startup; the catch-up runs in the worker, not in the caller.
    """
    integration = Integration(state_dir=state_dir, library=library)
    journal.set_sync(integration)
    _EXPORTER.installed = True
    _EXPORTER.mark(state_dir, library)
    return integration


def status(state_dir) -> dict:
    """What ``status`` shows about history: waiting repositories, the last failure, other origins.

    A failure of a repository that is not shared from here (any more) is not shown.
    """
    state = _read_state(Path(state_dir))
    settings = Settings.load(Path(state_dir) / SETTINGS_FILE)
    waiting = state.get("waiting") if isinstance(state.get("waiting"), dict) else {}
    other = state.get("other_origin") if isinstance(state.get("other_origin"), dict) else {}
    error = state.get("error") if isinstance(state.get("error"), dict) else None
    if error is not None and error.get("key") is not None and not _shares(settings, error.get("key")):
        error = None
    return {
        "history_share": SHARE_ALL if _share_all(settings) else SHARE_APPROVED,
        "history_repositories": sorted(_approved(settings)),
        "history_revoked": sorted(_revoked(settings)),
        "history_waiting": [{"key": key, "origin": value.get("origin"), "entries": value.get("entries", 0)}
                            for key, value in sorted(waiting.items()) if isinstance(value, dict)
                            and value.get("entries")],
        "history_error": error,
        "history_other_origin": [{"key": key, **value} for key, value in sorted(other.items())
                                 if isinstance(value, dict)],
    }


# --- the owner's preview, approval and revocation -----------------------------------------------


def _require(state_dir, library) -> _Machine:
    machine = _machine(state_dir, library)
    if machine is None:
        raise SyncError("not_set_up", "sync is not set up; run setup first", state="off")
    if library and machine.settings.library and \
            Path(library).expanduser().resolve() != Path(machine.settings.library).expanduser().resolve():
        raise SyncError("library_mismatch", f"sync was set up for {machine.settings.library}, not {library}")
    if not _LABEL.fullmatch(machine.label or ""):
        raise SyncError("identity", "the machine label of the sync settings is not valid; run setup again")
    return machine


def _cut(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= INTENT_CHARACTERS else text[:INTENT_CHARACTERS - 1] + "…"


def _plan(machine: _Machine, keys=(), paths=()) -> dict:
    """The entries that wait for the owner on this machine, by repository.

    For a repository not shared here: every entry not shared yet. For an approved one: the
    unreviewed entries of checkouts that joined after the approval; under ``history share all``
    only revoked repositories wait. Each repository lists its checkouts, which the confirmation
    covers too. A checkout that git does not answer for ends the plan: left out, it would look
    like one with nothing to share.
    """
    def asked(path) -> _Workspace:
        try:
            return _workspace(path, machine)
        except executables.GitUnanswered as error:
            raise SyncError("git_unanswered", f"{error}; run the command again") from error

    for path in paths:
        workspace = asked(path)
        if not workspace.top:
            raise SyncError("invalid", f"{path} is not the top level of a git checkout")
        if not _shared(workspace):
            raise SyncError("no_origin", f"{path} has no origin remote: its history stays on this machine")
        _register(machine, workspace)
    roots: dict[str, list[str]] = {}
    origins: dict[str, str] = {}
    unreviewed: dict[str, set[str]] = {}
    for root, record in sorted(_roots(machine).items()):
        key = record.get("key")
        if not isinstance(key, str) or not os.path.isdir(root) or (keys and key not in keys):
            continue
        workspace = asked(root)
        if not _shared(workspace) or workspace.key != key:
            continue
        if workspace.root not in roots.get(key, []):
            roots.setdefault(key, []).append(workspace.root)
        origins[key] = workspace.origin
        unreviewed.setdefault(workspace.root, set()).update(_unreviewed(machine, record))
    scopes = _scopes(machine.library)
    repositories, notes = [], []
    for key in sorted(roots):
        repo = _Repository(machine, key, origins[key])
        approved = machine.shares(key)
        review = set().union(*(unreviewed.get(root, set()) for root in roots[key])) if approved else None
        if approved and not review:
            notes.append({"key": key, "origin": repo.origin, "reason": "approved"})
            continue
        if _excluded(repo, scopes):
            notes.append({"key": key, "origin": repo.origin, "reason": "excluded"})
            continue
        usable, stored = _stored_origin(repo)
        if not usable or (stored and stored != repo.origin):
            notes.append({"key": key, "origin": repo.origin, "reason": "other_origin", "found": stored})
            continue
        shared, foreign = _segments(repo, scopes, others=False)
        if foreign:
            notes.append({"key": key, "origin": repo.origin, "reason": "other_origin", "found": foreign})
            continue
        known = set()
        for _, path in shared:
            known |= _known_ids(path)
        entries: dict[str, tuple] = {}
        for root in roots[key]:
            for entry_id, pair in _journal(root).items():
                if entry_id not in entries or pair[0].timestamp > entries[entry_id][0].timestamp:
                    entries[entry_id] = pair
        items, skipped = [], Counter()
        for entry, body in sorted(entries.values(), key=lambda pair: (pair[0].timestamp, pair[0].id)):
            if entry.id in known or (review is not None and entry.id not in review):
                continue
            item, reason = _item(entry, body, repo.label, repo.origin)
            if item is None:
                skipped[reason] += 1
            else:
                items.append(item)
        if items or skipped:
            repositories.append({"key": key, "origin": repo.origin, "roots": roots[key], "items": items,
                                 "approved": approved, "skipped": dict(sorted(skipped.items()))})
    if keys:
        for key in keys:
            if key not in roots:
                notes.append({"key": key, "reason": "unknown"})
    return {"repositories": repositories, "notes": notes}


def _covered(repositories: list[dict], cutoff: str) -> dict:
    """What a confirmation approves: per key, its checkouts and the entry ids up to ``cutoff``."""
    covered = {}
    for repo in repositories:
        ids = sorted(item.id for item in repo["items"] if item.timestamp[:19] <= cutoff)
        if ids:
            covered[repo["key"]] = {"checkouts": sorted(repo["roots"]), "ids": ids}
    return covered


def _digest(repositories: list[dict], cutoff: str) -> str:
    return hashlib.sha256(json.dumps(_covered(repositories, cutoff), sort_keys=True).encode()).hexdigest()


def export(*, state_dir=None, library=None, keys=(), paths=(), confirm: str | None = None,
           wait: float | None = None) -> dict:
    """``history export``: the preview, or with ``confirm`` the approval and the export.

    The preview lists every entry that waits for the owner on this machine. The token it prints
    covers each repository's checkouts and its entry ids up to the newest listed entry; entries
    written after the preview in those checkouts do not change it, because an approved
    repository's new entries follow by themselves anyway, while another checkout or an older entry
    does. With a matching token the keys are approved on this machine, the listed entries are
    released and the export runs, waiting at most ``wait`` seconds (``CLI_WAIT_SECONDS``) in total
    for the library; what it does not reach follows in a later run.
    """
    machine = _require(state_dir, library)
    keys = tuple(dict.fromkeys(keys or ()))
    plan = _plan(machine, keys, paths)
    repositories = plan["repositories"]
    shown = [{"key": repo["key"], "origin": repo["origin"], "roots": repo["roots"], "approved": repo["approved"],
              "count": len(repo["items"]), "skipped": repo["skipped"],
              "entries": [{"timestamp": item.timestamp, "intent": _cut(item.intent), "id": item.id}
                          for item in repo["items"]]} for repo in repositories]
    total = sum(repo["count"] for repo in shown)
    result = {"repositories": shown, "entries": total, "notes": plan["notes"]}
    if not total:
        return {"status": "up_to_date", **result,
                "message": "no repository waits for approval on this machine"}
    newest = max(item.timestamp for repo in repositories for item in repo["items"])
    cutoff = newest[:19]
    token = f"{_digest(repositories, cutoff)}-{cutoff.replace('-', '').replace(':', '')}"
    match = _TOKEN.fullmatch(confirm or "")
    if match is None or match["digest"] != _digest(repositories, _iso(match["cutoff"])):
        message = ("the preview changed; review it again and confirm" if confirm else
                   f"{total} entries of {len(shown)} repositories would be shared from this machine; "
                   "review them and confirm")
        return {"status": "confirmation_needed", **result, "hash": token, "message": message}
    covered = _covered(repositories, _iso(match["cutoff"]))
    stamp = _full_stamp()

    def approve(settings):  # a confirmation also takes a key back from history revoke
        settings.history_repositories = sorted(_approved(settings) | set(covered))
        settings.history_revoked = sorted(_revoked(settings) - set(covered))
    engine.Syncer(machine.library, machine.state_dir)._update_settings(approve)

    def release(state):  # the owner saw these checkouts' past entries
        checkouts = {root for value in covered.values() for root in value["checkouts"]}
        for root, record in state.get("roots", {}).items():
            if _root_key(root) in checkouts:
                record.pop("unreviewed", None)
                record["full"] = stamp  # until a run reads every archive of it
    _change_state(machine.state_dir, release)
    results = reconcile_all(state_dir=machine.state_dir, library=machine.library, keys=set(covered), full=True,
                            deadline=time.monotonic() + (CLI_WAIT_SECONDS if wait is None else wait))
    summary = _summary(results)
    failed = [item for item in results if item.get("status") == "failed" and item.get("reason") != "library_busy"]
    waiting_run = [item.get("reason") for item in results if item.get("status") == "skipped"]
    message = f"approved {', '.join(sorted(covered))}; {summary['message']}"
    if failed:
        message += f"; {len(failed)} checkouts failed ({failed[0].get('reason')}) and are retried later"
    elif waiting_run:
        message += f"; the rest follows once sync runs ({waiting_run[0]})"
    return {"status": "exported" if not failed else "attention", "approved": sorted(covered),
            "exported": summary["shared"], "left": summary["left"], "results": results, "message": message}


def _iso(compact: str) -> str:
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}T{compact[9:11]}:{compact[11:13]}:{compact[13:15]}"


def revoke(key: str, *, state_dir=None, library=None) -> dict:
    """``history revoke``: share nothing more of ``key`` from this machine; shared segments stay.

    Under ``history share all`` the key is also remembered as revoked, so it stays out until a
    confirmed ``history export`` approves it again.
    """
    machine = _require(state_dir, library)
    if not machine.shares(key):
        return {"status": "unchanged", "key": key, "message": f"{key} is not shared from this machine"}

    def withdraw(settings):
        settings.history_repositories = sorted(_approved(settings) - {key})
        if _share_all(settings):
            settings.history_revoked = sorted(_revoked(settings) | {key})
    engine.Syncer(machine.library, machine.state_dir)._update_settings(withdraw)
    _change_state(machine.state_dir, lambda state: _clear_key(state, key))
    roots = {root: record for root, record in _roots(machine).items()
             if record.get("key") == key and os.path.isdir(root)}
    origin = next((record.get("origin") for record in roots.values() if record.get("origin")), None)
    if roots and origin:  # everything not shared waits for a new approval now
        repo = _Repository(_machine(machine.state_dir, machine.library), key, origin)
        _set_waiting(machine, repo, _waiting(repo, roots, approved=False))
    return {"status": "revoked", "key": key,
            "message": "nothing more of it is shared from this machine; entries already shared stay in the library"}


def share(mode: str, *, state_dir=None, library=None, wait: float | None = None) -> dict:
    """``history share all|approved``: share every repository's history, or only approved ones.

    ``all`` shares, without a preview, every checkout's journal this machine has seen (its past
    entries included) and every repository it sees later; ``history revoke`` leaves single keys
    out, and the scope exclusions and the secret scanner apply as always. ``approved`` returns to
    approval one repository at a time: keys approved before stay approved, the others wait again.
    Either way the registered checkouts are caught up at once, waiting at most ``wait`` seconds
    (``CLI_WAIT_SECONDS``) in total for the library; what it does not reach follows in a later run.
    """
    if mode not in (SHARE_ALL, SHARE_APPROVED):
        raise SyncError("invalid", f"history share takes {SHARE_ALL} or {SHARE_APPROVED}, not {mode!r}")
    machine = _require(state_dir, library)
    previous = SHARE_ALL if machine.share_all else SHARE_APPROVED
    if mode != previous:
        engine.Syncer(machine.library, machine.state_dir)._update_settings(
            lambda settings: setattr(settings, "history_share", mode))
    if mode == SHARE_ALL:
        stamp = _full_stamp()

        def read_whole(state):  # entries before a watermark may wait: read every archive once more
            for record in state.get("roots", {}).values():
                record["full"] = stamp
        _change_state(machine.state_dir, read_whole)
    results = reconcile_all(state_dir=machine.state_dir, library=machine.library, full=mode == SHARE_ALL,
                            deadline=time.monotonic() + (CLI_WAIT_SECONDS if wait is None else wait))
    summary = _summary(results)
    settings = Settings.load(machine.state_dir / SETTINGS_FILE)
    if mode == SHARE_ALL:
        message = "every repository's history is shared from this machine"
        revoked = sorted(_revoked(settings))
        if revoked:
            message += f", except {', '.join(revoked)} (history revoke)"
    else:
        message = "only approved repositories' history is shared from this machine; the others wait for history export"
    return {"status": "unchanged" if mode == previous else "changed", "history_share": mode,
            "history_revoked": sorted(_revoked(settings)), "exported": summary["shared"], "left": summary["left"],
            "results": results, "message": f"{message}; {summary['message']}"}

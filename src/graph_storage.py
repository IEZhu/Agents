"""Project-relative, Git-friendly storage layout shared by Work maps and Domain Graphs.

Default behavior (no ``.agents-graphs.json`` and no ``project_dir``):
- Work maps stay local and gitignored in ``<workspace>/data/workmap/<key>.jsonl``
- Domain graphs stay local and gitignored in ``<workspace>/data/graphs/<key>.jsonl``

Project-tracked mode (activated by passing ``project_dir`` on creation or setting
``"git_tracked": true`` in ``<workspace>/.agents-graphs.json``):
- Both graph types live under ``<workspace>/<base>/{workmap,domain}/<slug>--<key>.jsonl``
  where ``<base>`` is ``<project_dir>/.graphs`` (or ``<project_dir>`` when it already ends
  with ``.graphs`` or ``graphs``), falling back to ``root_dir`` (default ``.graphs``) in the
  project root.
- ``<base>/.gitignore`` keeps raw worker results (``*.results.jsonl`` unless
  ``"track_results": true``) and Windows sidecar locks (``*.lock``) out of Git while leaving
  all graph event logs (``*.jsonl``) tracked.
- ``<base>/.gitattributes`` sets ``*.jsonl merge=union text eol=lf`` so concurrent appends
  from different branches or machines merge without conflict markers.
- ``<workspace>/.agents-graphs.json`` records discovered ``directories`` so reads, listings,
  cross-graph bridges and the Web UI find every topic folder after a fresh ``git clone``.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import uuid
from typing import Literal

from src import safe_store
from src.file_lock import file_lock
from src.safe_store import StoreError, UnsafeStore

GraphKind = Literal["workmap", "domain"]

CONFIG_FILE = ".agents-graphs.json"
CONFIG_VERSION = 1
DEFAULT_ROOT_DIR = ".graphs"
MAX_CONFIG_BYTES = 64 * 1024
MAX_DIRECTORIES = 100
MAX_PROJECT_DIR_CHARS = 240
MAX_DEPTH = 12

LEGACY_DIRS: dict[GraphKind, tuple[str, ...]] = {
    "workmap": ("data", "workmap"),
    "domain": ("data", "graphs"),
}
TRACKED_SUBDIR: dict[GraphKind, str] = {
    "workmap": "workmap",
    "domain": "domain",
}
TRACKED_GITIGNORE_NO_RESULTS = b"*.results.jsonl\n*.lock\n"
TRACKED_GITIGNORE_WITH_RESULTS = b"*.lock\n"
TRACKED_GITATTRIBUTES = b"*.jsonl merge=union text eol=lf\n"
GITATTRIBUTES_FILE = ".gitattributes"

GRAPH_LOG_FILE = re.compile(r"(?:[a-z0-9][a-z0-9_-]{0,47}--)?(?P<key>[0-9a-f]{16})\.jsonl")
_BAD_SEGMENT_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"|?*]')
_WINDOWS_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?$", re.I)
_SLUG_STRIP = re.compile(r"[^a-z0-9_-]+")
_CONFIG_THREAD_LOCK = threading.Lock()
_ITEM_LOCKS_GUARD = threading.Lock()
_ITEM_THREAD_LOCKS: dict[str, list] = {}


@dataclass(frozen=True)
class GraphStorageConfig:
    git_tracked: bool = False
    root_dir: str = DEFAULT_ROOT_DIR
    track_results: bool = False
    directories: tuple[str, ...] = ()

    @property
    def root_dir_parts(self) -> tuple[str, ...]:
        return normalize_bundle_dir(self.root_dir)


@dataclass(frozen=True)
class StoreLocation:
    base_parts: tuple[str, ...]
    parts: tuple[str, ...]
    tracked: bool
    track_results: bool
    rel_dir: str
    kind: GraphKind


def _validate_segments(raw: object, *, where: str = "project_dir") -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise StoreError("invalid_request", f"{where} must be a relative directory path string")
    if not raw.strip():
        raise StoreError("invalid_request", f"{where} must not be empty")
    text = raw.replace("\\", "/")
    if len(text) > MAX_PROJECT_DIR_CHARS:
        raise StoreError("invalid_request", f"{where} is at most {MAX_PROJECT_DIR_CHARS} characters")
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise StoreError("invalid_request", f"{where} must be relative to the workspace root, not absolute")
    stripped = text.strip("/")
    if stripped == ".":
        return ()
    parts = [seg for seg in stripped.split("/") if seg]
    if not parts or len(parts) > MAX_DEPTH:
        raise StoreError("invalid_request", f"{where} must have 1 to {MAX_DEPTH} path segments")
    for seg in parts:
        if seg in (".", "..", ".git"):
            raise StoreError("invalid_request", f"{where}: segment {seg!r} is not allowed")
        if _BAD_SEGMENT_CHARS.search(seg) or _WINDOWS_RESERVED.fullmatch(seg):
            raise StoreError("invalid_request", f"{where}: invalid path segment {seg!r}")
        if seg.startswith(" ") or seg.endswith(" ") or seg.endswith("."):
            raise StoreError("invalid_request", f"{where}: segment {seg!r} cannot start/end with space or end with dot")
    return tuple(parts)


def normalize_bundle_dir(raw: object, *, where: str = "root_dir") -> tuple[str, ...]:
    """Validate a bundle directory path (used in config ``root_dir`` / ``directories``)."""
    parts = _validate_segments(raw, where=where)
    if not parts:
        return (DEFAULT_ROOT_DIR,)
    if parts[0] == "data" and len(parts) >= 2 and parts[1] in ("workmap", "graphs"):
        raise StoreError("invalid_request", f"{where} cannot point inside legacy data/workmap or data/graphs")
    return parts


def normalize_project_dir(raw: object, *, where: str = "project_dir") -> tuple[str, ...]:
    """Normalize a caller-supplied project/topic directory to its graph bundle root.

    ``"."`` -> ``(".graphs",)``
    ``"studies/cancer"`` -> ``("studies", "cancer", ".graphs")``
    ``"studies/cancer/.graphs"`` -> ``("studies", "cancer", ".graphs")``
    ``"studies/cancer/graphs"`` -> ``("studies", "cancer", "graphs")``
    """
    parts = _validate_segments(raw, where=where)
    if not parts:
        return (DEFAULT_ROOT_DIR,)
    if parts[0] == "data" and len(parts) >= 2 and parts[1] in ("workmap", "graphs"):
        raise StoreError("invalid_request", f"{where} cannot point inside legacy data/workmap or data/graphs")
    if parts[-1] in (".graphs", "graphs"):
        return parts
    if len(parts) >= MAX_DEPTH:
        raise StoreError("invalid_request", f"{where} is too deep to append {DEFAULT_ROOT_DIR}")
    result = (*parts, DEFAULT_ROOT_DIR)
    if len("/".join(result)) > MAX_PROJECT_DIR_CHARS:
        raise StoreError("invalid_request",
                         f"{where}: appending /{DEFAULT_ROOT_DIR} exceeds {MAX_PROJECT_DIR_CHARS} characters")
    return result


def tracked_filename(item_id: str, key: str) -> str:
    """Human-readable, filesystem-safe, collision-free filename for Git-tracked graph logs."""
    slug = _SLUG_STRIP.sub("-", item_id.lower()).strip("-_")[:48]
    if not slug or _WINDOWS_RESERVED.fullmatch(slug):
        return f"{key}.jsonl"
    return f"{slug}--{key}.jsonl"


def results_filename(log_filename: str) -> str:
    """Companion worker-results log name beside a work-map event log."""
    if not log_filename.endswith(".jsonl"):
        raise ValueError(f"expected .jsonl filename, got {log_filename!r}")
    return log_filename[:-6] + ".results.jsonl"


def extract_key(filename: str) -> str | None:
    """Extract the 16-hex SHA-256 key from either ``<key>.jsonl`` or ``<slug>--<key>.jsonl``."""
    match = GRAPH_LOG_FILE.fullmatch(filename)
    return match.group("key") if match else None


def legacy_location(kind: GraphKind) -> StoreLocation:
    parts = LEGACY_DIRS[kind]
    return StoreLocation(base_parts=parts, parts=parts, tracked=False, track_results=False,
                         rel_dir="/".join(parts), kind=kind)


def tracked_location(base_parts: tuple[str, ...], kind: GraphKind, *, track_results: bool = False) -> StoreLocation:
    parts = base_parts + (TRACKED_SUBDIR[kind],)
    return StoreLocation(base_parts=base_parts, parts=parts, tracked=True, track_results=track_results,
                         rel_dir="/".join(parts), kind=kind)


def _read_config_bytes(root: Path) -> bytes | None:
    try:
        if safe_store.ANCHORED:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fd = os.open(CONFIG_FILE, os.O_RDONLY | safe_store.NO_FOLLOW, dir_fd=root_fd)
                except FileNotFoundError:
                    return None
                except OSError as error:
                    if error.errno in safe_store.REFUSED_KINDS:
                        raise UnsafeStore(f"{root / CONFIG_FILE} is not a regular file") from None
                    raise
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        raise UnsafeStore(f"{root / CONFIG_FILE} is not a regular file")
                    if info.st_size > MAX_CONFIG_BYTES:
                        raise StoreError("invalid_config", f"{CONFIG_FILE} exceeds {MAX_CONFIG_BYTES} bytes")
                    with os.fdopen(fd, "rb") as handle:
                        fd = -1
                        raw = handle.read(MAX_CONFIG_BYTES + 1)
                    if len(raw) > MAX_CONFIG_BYTES:
                        raise StoreError("invalid_config", f"{CONFIG_FILE} exceeds {MAX_CONFIG_BYTES} bytes")
                    return raw
                finally:
                    if fd >= 0:
                        os.close(fd)
            finally:
                os.close(root_fd)
        cfg_path = root / CONFIG_FILE
        try:
            info = os.lstat(cfg_path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise UnsafeStore(f"{cfg_path} is not a regular file")
        if info.st_size > MAX_CONFIG_BYTES:
            raise StoreError("invalid_config", f"{CONFIG_FILE} exceeds {MAX_CONFIG_BYTES} bytes")
        raw = cfg_path.read_bytes()
        if len(raw) > MAX_CONFIG_BYTES:
            raise StoreError("invalid_config", f"{CONFIG_FILE} exceeds {MAX_CONFIG_BYTES} bytes")
        return raw
    except FileNotFoundError:
        return None


def load_config(root: Path) -> GraphStorageConfig:
    """Load optional ``<workspace>/.agents-graphs.json``; return defaults when absent."""
    raw = _read_config_bytes(root)
    if raw is None:
        return GraphStorageConfig()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise StoreError("invalid_config", f"{CONFIG_FILE} is not valid JSON ({error})") from None
    if not isinstance(data, dict):
        raise StoreError("invalid_config", f"{CONFIG_FILE} must be a JSON object")
    extra = set(data) - {"version", "git_tracked", "root_dir", "track_results", "directories"}
    if extra:
        raise StoreError("invalid_config", f"{CONFIG_FILE}: unknown fields {', '.join(sorted(extra))}")
    version = data.get("version", CONFIG_VERSION)
    if isinstance(version, bool) or version != CONFIG_VERSION:
        raise StoreError("invalid_config", f"{CONFIG_FILE}: unsupported version {version!r}")
    git_tracked = data.get("git_tracked", False)
    if not isinstance(git_tracked, bool):
        raise StoreError("invalid_config", f"{CONFIG_FILE}.git_tracked must be a boolean")
    track_results = data.get("track_results", False)
    if not isinstance(track_results, bool):
        raise StoreError("invalid_config", f"{CONFIG_FILE}.track_results must be a boolean")
    root_dir_raw = data.get("root_dir", DEFAULT_ROOT_DIR)
    root_dir_parts = normalize_bundle_dir(root_dir_raw, where=f"{CONFIG_FILE}.root_dir")
    dirs_raw = data.get("directories", [])
    if not isinstance(dirs_raw, list) or len(dirs_raw) > MAX_DIRECTORIES:
        raise StoreError("invalid_config", f"{CONFIG_FILE}.directories must be a list of at most {MAX_DIRECTORIES} paths")
    seen: set[str] = set()
    dirs: list[str] = []
    for idx, item in enumerate(dirs_raw):
        norm = "/".join(normalize_bundle_dir(item, where=f"{CONFIG_FILE}.directories[{idx}]"))
        if norm not in seen:
            seen.add(norm)
            dirs.append(norm)
    return GraphStorageConfig(
        git_tracked=git_tracked,
        root_dir="/".join(root_dir_parts),
        track_results=track_results,
        directories=tuple(dirs),
    )


def has_tracked_storage(root: Path) -> bool:
    """True when ``root`` has a ``.agents-graphs.json`` configuring tracked graph storage."""
    try:
        cfg = load_config(root)
    except StoreError:
        return False
    return cfg.git_tracked or bool(cfg.directories)


def _config_lock_path(root: Path) -> Path:
    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    digest = hashlib.sha256(f"{uid}:{root.resolve()}".encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"agents-graphs-cfg-{digest}.lock"


def _item_lock_key(root: Path, kind: GraphKind, key: str) -> str:
    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    return hashlib.sha256(f"{uid}:{root.resolve()}:{kind}:{key}".encode("utf-8")).hexdigest()[:24]


@contextlib.contextmanager
def item_creation_lock(root: Path, kind: GraphKind, key: str):
    """Serialize creation/target resolution for one ``(root, kind, key)`` across threads and processes.

    Fails closed with ``UnsafeStore`` when OS cross-process file locking is unavailable
    (``file_lock`` yields ``None``), preventing concurrent processes from splitting one item
    across two directories.
    """
    token = _item_lock_key(root, kind, key)
    with _ITEM_LOCKS_GUARD:
        entry = _ITEM_THREAD_LOCKS.get(token)
        if entry is None:
            entry = [threading.Lock(), 0]
            _ITEM_THREAD_LOCKS[token] = entry
        entry[1] += 1
        tlock = entry[0]
    try:
        lock_path = Path(tempfile.gettempdir()) / f"agents-graphs-item-{token}.lock"
        with tlock, file_lock(lock_path) as lease_fd:
            if lease_fd is None:
                raise UnsafeStore(f"cross-process file locking is unavailable for {lock_path}")
            yield
    finally:
        with _ITEM_LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] == 0:
                _ITEM_THREAD_LOCKS.pop(token, None)


def _encode_config(cfg: GraphStorageConfig, directories: tuple[str, ...]) -> bytes:
    payload = {
        "version": CONFIG_VERSION,
        "git_tracked": cfg.git_tracked,
        "root_dir": cfg.root_dir,
        "track_results": cfg.track_results,
        "directories": list(directories),
    }
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_CONFIG_BYTES:
        raise StoreError("invalid_config", f"{CONFIG_FILE} would exceed {MAX_CONFIG_BYTES} bytes")
    return encoded


def register_directory(root: Path, base_parts: tuple[str, ...]) -> GraphStorageConfig:
    """Record ``base_parts`` in ``<workspace>/.agents-graphs.json`` so clones/UIs discover it."""
    entry = "/".join(base_parts)
    if len(entry) > MAX_PROJECT_DIR_CHARS:
        raise StoreError("invalid_request", f"directory path exceeds {MAX_PROJECT_DIR_CHARS} characters")
    with _CONFIG_THREAD_LOCK, file_lock(_config_lock_path(root)) as lease_fd:
        if lease_fd is None:
            raise UnsafeStore(f"cross-process file locking is unavailable for {CONFIG_FILE}")
        cfg = load_config(root)
        if entry in cfg.directories or (cfg.git_tracked and entry == cfg.root_dir):
            return cfg
        if len(cfg.directories) >= MAX_DIRECTORIES:
            raise StoreError("invalid_config", f"{CONFIG_FILE} already lists {MAX_DIRECTORIES} directories")
        new_dirs = tuple(sorted(set(cfg.directories) | {entry}))
        encoded = _encode_config(cfg, new_dirs)
        _write_config_atomic(root, encoded)
        return GraphStorageConfig(
            git_tracked=cfg.git_tracked,
            root_dir=cfg.root_dir,
            track_results=cfg.track_results,
            directories=new_dirs,
        )


def _check_directory_registerable(root: Path, base_parts: tuple[str, ...]) -> None:
    """Validate before creating bundle directories that ``base_parts`` fits in ``.agents-graphs.json``."""
    entry = "/".join(base_parts)
    if len(entry) > MAX_PROJECT_DIR_CHARS:
        raise StoreError("invalid_request", f"directory path exceeds {MAX_PROJECT_DIR_CHARS} characters")
    cfg = load_config(root)
    if entry in cfg.directories or (cfg.git_tracked and entry == cfg.root_dir):
        return
    if len(cfg.directories) >= MAX_DIRECTORIES:
        raise StoreError("invalid_config", f"{CONFIG_FILE} already lists {MAX_DIRECTORIES} directories")
    _encode_config(cfg, tuple(sorted(set(cfg.directories) | {entry})))


def _write_config_atomic(root: Path, data: bytes) -> None:
    tmp_name = f".agents-graphs.{uuid.uuid4().hex[:8]}.tmp"
    if safe_store.ANCHORED:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Verify any existing config is a regular file owned by caller (never a symlink).
            try:
                info = os.stat(CONFIG_FILE, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info is not None:
                if not stat.S_ISREG(info.st_mode):
                    raise UnsafeStore(f"{root / CONFIG_FILE} is not a regular file")
                if not safe_store.owned_by_caller(info):
                    raise UnsafeStore(f"{root / CONFIG_FILE} belongs to another user")
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | safe_store.NO_FOLLOW, 0o644, dir_fd=root_fd)
            try:
                safe_store.write_all(fd, data)
                safe_store.synchronize(fd)
            except BaseException:
                os.close(fd)
                try:
                    os.unlink(tmp_name, dir_fd=root_fd)
                except OSError:
                    pass
                raise
            os.close(fd)
            os.replace(tmp_name, CONFIG_FILE, src_dir_fd=root_fd, dst_dir_fd=root_fd)
            safe_store.synchronize(root_fd)
        finally:
            os.close(root_fd)
        return
    cfg_path = root / CONFIG_FILE
    try:
        info = os.lstat(cfg_path)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise UnsafeStore(f"{cfg_path} is not a regular file")
    tmp_path = root / tmp_name
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | safe_store.NO_FOLLOW, 0o644)
    try:
        safe_store.write_all(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp_path, cfg_path)


def prepare_tracked_bundle(root: Path, base_parts: tuple[str, ...], *, track_results: bool = False) -> None:
    """Create ``<root>/<base_parts>`` with Git-tracked ``.gitignore``, ``.gitattributes`` and index entry."""
    _check_directory_registerable(root, base_parts)
    ignore_bytes = TRACKED_GITIGNORE_WITH_RESULTS if track_results else TRACKED_GITIGNORE_NO_RESULTS
    with safe_store.store_directory(root, base_parts, create=True, private=False, git_ignore=None) as directory:
        safe_store.sync_managed_file(
            directory, safe_store.IGNORE_FILE, ignore_bytes,
            known_variants=(TRACKED_GITIGNORE_NO_RESULTS, TRACKED_GITIGNORE_WITH_RESULTS),
            mode=0o644,
        )
        safe_store.ensure_file_once(directory, GITATTRIBUTES_FILE, TRACKED_GITATTRIBUTES, mode=0o644)
    register_directory(root, base_parts)


def locations(root: Path, kind: GraphKind, *, project_dir: object = None) -> list[StoreLocation]:
    """Ordered unique storage locations for ``kind`` in ``root``.

    When ``project_dir`` is given, returns only that directory's location. Otherwise returns all
    tracked directories from ``.agents-graphs.json`` (plus ``root_dir`` when ``git_tracked``)
    followed by the legacy ``data/workmap`` or ``data/graphs`` directory.
    """
    cfg = load_config(root)
    if project_dir is not None:
        base_parts = normalize_project_dir(project_dir)
        return [tracked_location(base_parts, kind, track_results=cfg.track_results)]
    out: list[StoreLocation] = []
    seen: set[tuple[str, ...]] = set()
    for rel in cfg.directories:
        bp = normalize_bundle_dir(rel)
        loc = tracked_location(bp, kind, track_results=cfg.track_results)
        if loc.parts not in seen:
            seen.add(loc.parts)
            out.append(loc)
    if cfg.git_tracked:
        bp = cfg.root_dir_parts
        loc = tracked_location(bp, kind, track_results=cfg.track_results)
        if loc.parts not in seen:
            seen.add(loc.parts)
            out.append(loc)
    leg = legacy_location(kind)
    if leg.parts not in seen:
        out.append(leg)
    return out


def _find_in_location(root: Path, loc: StoreLocation, key: str) -> str | None:
    with safe_store.store_directory(root, loc.parts, create=False, private=False) as directory:
        if directory is None:
            return None
        try:
            names = os.listdir(directory)
        except OSError:
            return None
        matches = [name for name in names if extract_key(name) == key]
        if not matches:
            return None
        # Prefer human-readable slugged name if both ever exist, then lexical order.
        matches.sort(key=lambda n: (0 if "--" in n else 1, n))
        return matches[0]


def find_existing(root: Path, kind: GraphKind, key: str, *,
                  extra_project_dir: object = None) -> tuple[StoreLocation, str] | None:
    """Locate an existing graph/map file for ``key`` across all known locations in ``root``."""
    locs = locations(root, kind)
    if extra_project_dir is not None:
        cfg = load_config(root)
        extra = tracked_location(normalize_project_dir(extra_project_dir), kind, track_results=cfg.track_results)
        if all(loc.parts != extra.parts for loc in locs):
            locs = [extra] + locs
    for loc in locs:
        found = _find_in_location(root, loc, key)
        if found is not None:
            return loc, found
    return None


def resolve_target(root: Path, kind: GraphKind, item_id: str, key: str, *,
                   project_dir: object = None, create: bool = False) -> tuple[StoreLocation, str] | None:
    """Resolve ``(StoreLocation, filename)`` for reading or writing ``item_id``.

    - On read (``create=False``) with ``project_dir`` given, scopes the lookup strictly to
      ``project_dir`` (returning ``None`` when absent there, matching ``list_*``).
    - On write (``create=True``), existing items stay in their current location; passing a
      conflicting ``project_dir`` raises ``location_conflict`` so a graph never splits.
    - New items use ``project_dir`` when supplied, else ``root_dir`` when ``git_tracked`` is
      enabled in ``.agents-graphs.json``, else legacy ``data/workmap`` or ``data/graphs``.
    """
    requested_base = normalize_project_dir(project_dir) if project_dir is not None else None
    if not create and requested_base is not None:
        cfg = load_config(root)
        loc = tracked_location(requested_base, kind, track_results=cfg.track_results)
        fname = _find_in_location(root, loc, key)
        return (loc, fname) if fname is not None else None
    existing = find_existing(root, kind, key, extra_project_dir=project_dir)
    if existing is not None:
        loc, fname = existing
        if requested_base is not None and loc.base_parts != requested_base:
            raise StoreError("location_conflict",
                             f"{item_id} already lives in {loc.rel_dir}/{fname}; "
                             f"cannot move it to {'/'.join(requested_base)}")
        return loc, fname
    if not create:
        return None
    cfg = load_config(root)
    if requested_base is not None:
        loc = tracked_location(requested_base, kind, track_results=cfg.track_results)
        return loc, tracked_filename(item_id, key)
    if cfg.git_tracked:
        loc = tracked_location(cfg.root_dir_parts, kind, track_results=cfg.track_results)
        return loc, tracked_filename(item_id, key)
    return legacy_location(kind), f"{key}.jsonl"


def location_for_rel_dir(root: Path, kind: GraphKind, rel_dir: str) -> StoreLocation:
    """Resolve a known ``rel_dir`` back to its validated ``StoreLocation``."""
    for loc in locations(root, kind):
        if loc.rel_dir == rel_dir:
            return loc
    raise StoreError("invalid_request", f"unknown {kind} storage directory {rel_dir!r}")


def resolve_workspace_root(root: Path, physical: Path | None, kind: GraphKind, *,
                           item_key: str | None = None, project_dir: object = None,
                           writing: bool = False) -> Path:
    """Choose between the main memory ``root`` and an active linked worktree ``physical``.

    Legacy untracked maps and graphs in a linked worktree stay in ``root`` (the main checkout),
    matching prior work-map behavior. When ``project_dir`` is requested or ``physical`` holds
    tracked project storage (``.agents-graphs.json``), operations target ``physical`` so tracked
    files live in the active branch's worktree and never dirty the main checkout — while still
    checking ``root`` on writes so an existing legacy item raises ``location_conflict`` or
    ``revision_conflict`` rather than splitting across checkouts.
    """
    if physical is None or physical == root:
        return root
    if project_dir is not None:
        if item_key is not None:
            if find_existing(physical, kind, item_key, extra_project_dir=project_dir) is not None:
                return physical
            found = find_existing(root, kind, item_key) if writing else None
            if found is not None and found[0].tracked:
                raise StoreError(
                    "location_conflict",
                    f"{item_key} already lives in tracked storage of the main checkout at "
                    f"{found[0].rel_dir}/{found[1]}; cannot update it from a linked worktree",
                )
            if found is not None:
                return root
        return physical
    if has_tracked_storage(physical):
        if item_key is not None:
            if find_existing(physical, kind, item_key) is not None:
                return physical
            found = find_existing(root, kind, item_key)
            if found is not None:
                if writing and found[0].tracked:
                    raise StoreError(
                        "location_conflict",
                        f"{item_key} already lives in tracked storage of the main checkout at "
                        f"{found[0].rel_dir}/{found[1]}; cannot update it from a linked worktree",
                    )
                return root
        if load_config(physical).git_tracked or item_key is None:
            return physical
    if writing and item_key is not None:
        found = find_existing(root, kind, item_key)
        if found is not None and found[0].tracked:
            raise StoreError(
                "location_conflict",
                f"{item_key} already lives in tracked storage of the main checkout at "
                f"{found[0].rel_dir}/{found[1]}; cannot update it from a linked worktree",
            )
        if found is None and load_config(root).git_tracked:
            raise StoreError(
                "location_conflict",
                f"the main checkout enables git_tracked in {CONFIG_FILE} while this linked worktree "
                f"does not; pass project_dir or configure {CONFIG_FILE} in the worktree",
            )
    return root

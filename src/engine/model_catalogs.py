"""Read-only model lists of the AI clients that launch delegated workers.

Codex keeps its model list in ``$CODEX_HOME/models_cache.json``; Cursor keeps its list in
its VS Code state database. Both are the clients' own caches, read for model names, their
reasoning efforts and the date of the list, and never written. A ``Catalog`` tells a list that
was read from one that is missing or unreadable, so a caller falls back to pinned models only
when no list could be read.

Three clocks stay apart: this process keeps a list it read for ``CACHE_SECONDS`` while the file
keeps its modification time and size, so a list the client rewrites is read again at once; a
list is fresh while its client would still use it without fetching it again (``Catalog.fresh``,
evaluated at the moment of use, unknown without the client's date); and a verified model role
of src/model_roles.py holds for 30 days.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)

CACHE_SECONDS = 600
MAX_CATALOG_BYTES = 16 * 1024 * 1024
CURSOR_STATE_KEY = ("src.vs.platform.reactivestorage.browser.reactiveStorageServiceImpl"
                    ".persistentStorage.applicationUser")
# How long Codex itself uses models_cache.json before fetching the list again: DEFAULT_MODEL_CACHE_TTL
# in codex-rs/models-manager/src/manager.rs of openai/codex (300 seconds, read on 2026-12-15). An
# installed client may differ; Cursor's list carries no date, so its freshness is unknown.
CODEX_CACHE_TTL = timedelta(seconds=300)


@dataclass(frozen=True)
class Catalog:
    """A client's model list as this process last read it.

    ``status``: read (the list was parsed), missing (the client keeps no list) or unreadable
    (malformed, too large or failing). ``models`` are the names the client offers, in its order;
    ``hidden`` the names it lists but hides, which no automatic choice takes but an explicit
    override may name; ``efforts`` a model's supported reasoning efforts
    where the client names them; ``fetched_at`` when the client fetched the list and ``ttl`` how
    long the client uses it, each None when unknown.
    """
    status: str
    models: tuple[str, ...] = ()
    hidden: frozenset[str] = frozenset()
    efforts: Mapping[str, frozenset[str]] = field(default_factory=dict)
    fetched_at: datetime | None = None
    ttl: timedelta | None = None

    @classmethod
    def listing(cls, models, **details) -> "Catalog":
        """A list that was read, for callers and tests that know only the names."""
        return cls("read", tuple(models), **details)

    def fresh(self, now: datetime | None = None) -> bool | None:
        """Whether the client would still use this list without fetching it again; None when unknown.

        A date ahead of ``now`` says nothing about freshness, so it reads as unknown too.
        """
        if self.fetched_at is None or self.ttl is None:
            return None
        age = (now or datetime.now(timezone.utc)) - self.fetched_at
        return None if age < timedelta(0) else age <= self.ttl

    def supports(self, model: str, effort: str | None) -> bool:
        """False only when the client names this model's efforts and ``effort`` is not among them."""
        levels = self.efforts.get(model)
        return effort is None or levels is None or effort in levels


# Per key: when the list was read, the file's (st_mtime_ns, st_size) then, and the list.
_cache: dict[str, tuple[float, tuple[int, int] | None, Catalog]] = {}
_lock = threading.Lock()


def version_key(slug: str, pattern: re.Pattern) -> tuple[int, ...] | None:
    """The numeric version in ``slug`` (the pattern's first group), or None when it does not match."""
    match = pattern.fullmatch(slug)
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def newest(slugs: list[str], pattern: re.Pattern) -> str | None:
    """The matching slug with the highest version: ``gpt-6.1-sol`` beats ``gpt-6-sol``."""
    ranked = [(key, slug) for slug in slugs if (key := version_key(slug, pattern)) is not None]
    return max(ranked)[1] if ranked else None


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _signature(path: Path) -> tuple[int, int] | None:
    """The file's modification time in nanoseconds and its size; None when it cannot be examined."""
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


def _cached(key: str, path: Path, loader: Callable[[], Catalog]) -> Catalog:
    """The list read from ``path``, kept for ``CACHE_SECONDS`` while the file stays as it was.

    The file is examined before it is read, so a rewrite during the read is seen by the next call.
    """
    signature = _signature(path)
    with _lock:
        hit = _cache.get(key)
        if hit is not None and hit[1] == signature and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[2]
    try:
        catalog = loader()
    except FileNotFoundError:
        catalog = Catalog("missing")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as error:
        logger.debug("Model catalog %s is unreadable: %r", key, error)
        catalog = Catalog("unreadable")
    with _lock:
        _cache[key] = (time.monotonic(), signature, catalog)
    return catalog


def _bounded_text(path: Path) -> str:
    if path.stat().st_size > MAX_CATALOG_BYTES:
        raise ValueError("catalog is too large")
    return path.read_text(encoding="utf-8")


def codex_home() -> Path:
    # The rule of src/client_paths.client_home("codex"), not imported: the autodev runner
    # imports this module, and its import closure must stay within its control paths.
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def _fetched_at(value) -> datetime | None:
    """Codex's ``fetched_at`` (RFC 3339, UTC); None when absent or not such a time."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def codex_catalog(path: Path | str | None = None) -> Catalog:
    """The models Codex offers in its picker (``visibility: "list"``), with their efforts and the list's date."""
    path = Path(path) if path is not None else codex_home() / "models_cache.json"

    def load() -> Catalog:
        data = json.loads(_bounded_text(path))
        if not isinstance(data, dict) or not isinstance(data["models"], list):
            raise ValueError("not a Codex model cache")
        visible, hidden, efforts = [], set(), {}
        for model in data["models"]:
            if not isinstance(model, dict) or not isinstance(model.get("slug"), str):
                continue
            (visible.append if model.get("visibility") == "list" else hidden.add)(model["slug"])
            levels = model.get("supported_reasoning_levels")
            if isinstance(levels, list) and levels:  # Codex checks an effort only against a non-empty list
                efforts[model["slug"]] = frozenset(level["effort"] for level in levels
                                                   if isinstance(level, dict) and isinstance(level.get("effort"), str))
        return Catalog("read", tuple(visible), frozenset(hidden), efforts, _fetched_at(data.get("fetched_at")),
                       CODEX_CACHE_TTL)
    return _cached(f"codex:{path}", path, load)


def codex_models(path: Path | str | None = None) -> list[str]:
    """Slugs Codex lists in its model picker (``visibility: "list"``)."""
    return list(codex_catalog(path).models)


def cursor_state_path() -> Path:
    """Cursor's global state database on this platform."""
    if sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "Cursor/User/globalStorage/state.vscdb"


def cursor_catalog(path: Path | str | None = None) -> Catalog:
    """The models Cursor offers (``availableDefaultModels2[].serverModelName``); the list has no date."""
    path = Path(path) if path is not None else cursor_state_path()

    def load() -> Catalog:
        if not path.is_file():
            return Catalog("missing")
        # mode=ro never creates or writes the database; Cursor may hold it open meanwhile.
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)) as db:
            row = db.execute("SELECT value FROM ItemTable WHERE key = ?", (CURSOR_STATE_KEY,)).fetchone()
        if row is None:
            return Catalog("missing")
        value = row[0].decode("utf-8") if isinstance(row[0], bytes) else row[0]
        if not isinstance(value, str) or len(value) > MAX_CATALOG_BYTES:
            raise ValueError("not a Cursor model list")
        models = json.loads(value)["availableDefaultModels2"]
        if not isinstance(models, list):
            raise ValueError("not a Cursor model list")
        return Catalog.listing(model["serverModelName"] for model in models
                               if isinstance(model, dict) and isinstance(model.get("serverModelName"), str))
    return _cached(f"cursor:{path}", path, load)


def cursor_models(path: Path | str | None = None) -> list[str]:
    """Model names Cursor offers (``availableDefaultModels2[].serverModelName``)."""
    return list(cursor_catalog(path).models)

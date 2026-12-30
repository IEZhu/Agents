"""Bounded in-memory session event ledger shared by hook evaluations and MCP calls.

Keyed by ``(client, session_id)`` so parallel sessions in the same workspace
never bleed state into one another. Text excerpts are redacted before storage.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable

from src.memory.turn_redaction import redact

MAX_SESSIONS = 256
MAX_EVENTS_PER_SESSION = 500
SESSION_TTL_SECONDS = 4 * 3600
MAX_PENDING_ADVISORIES = 8
MAX_EXCERPT_CHARS = 300


def _safe_excerpt(text: str | None) -> str | None:
    if not text:
        return None
    cleaned, _counts = redact(text)
    compact = " ".join(cleaned.split())
    return compact if len(compact) <= MAX_EXCERPT_CHARS else compact[: MAX_EXCERPT_CHARS - 1] + "…"


@dataclass
class SessionRecord:
    client: str
    session_id: str
    updated_at: float
    current_turn_id: str | None = None
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_EVENTS_PER_SESSION))
    pending_advisories: list[str] = field(default_factory=list)


class SessionEventLedger:
    """Thread-safe bounded LRU/TTL ledger keyed by ``(client, session_id)``."""

    def __init__(
        self,
        *,
        max_sessions: int = MAX_SESSIONS,
        ttl_seconds: float = SESSION_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._max_sessions = max_sessions
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: OrderedDict[tuple[str, str], SessionRecord] = OrderedDict()

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        expired = [key for key, rec in self._sessions.items() if rec.updated_at < cutoff]
        for key in expired:
            del self._sessions[key]
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)

    def _get_or_create_locked(
        self, client: str, session_id: str, now: float, turn_id: str | None = None
    ) -> SessionRecord:
        self._prune_locked(now)
        key = (client, session_id)
        record = self._sessions.get(key)
        if record is None:
            record = SessionRecord(client=client, session_id=session_id, updated_at=now, current_turn_id=turn_id)
            self._sessions[key] = record
        else:
            record.updated_at = now
            self._sessions.move_to_end(key)
            # Clear turn-scoped advisory queue whenever turn_id advances so stale reminders
            # never leak into subsequent turns (e.g. Antigravity PreInvocation).
            if turn_id is not None and record.current_turn_id != turn_id:
                record.pending_advisories.clear()
                record.current_turn_id = turn_id
        return record

    def record_hook(
        self,
        *,
        client: str,
        session_id: str,
        event: str,
        turn_id: str | None = None,
        tool_name: str | None = None,
        action: str = "allow",
        rule_id: str | None = None,
        reason: str | None = None,
        note: str | None = None,
    ) -> None:
        now = self._clock()
        entry = {
            "source": "hook",
            "at": round(now, 3),
            "event": event,
            "turn_id": turn_id,
            "tool_name": tool_name,
            "action": action,
            "rule_id": rule_id,
            "reason": _safe_excerpt(reason),
            "note": _safe_excerpt(note),
        }
        with self._lock:
            record = self._get_or_create_locked(client, session_id, now, turn_id=turn_id)
            record.events.append(entry)

    def record_mcp_tool(
        self,
        *,
        client: str,
        session_id: str,
        tool_name: str,
        workspace: str | None = None,
    ) -> None:
        now = self._clock()
        with self._lock:
            record = self._get_or_create_locked(client, session_id, now)
            record.events.append({
                "source": "mcp",
                "at": round(now, 3),
                "turn_id": record.current_turn_id,
                "tool_name": tool_name,
                "workspace": workspace,
            })

    def queue_advisory(
        self, client: str, session_id: str, message: str, *, turn_id: str | None = None
    ) -> None:
        safe = _safe_excerpt(message)
        if not safe:
            return
        now = self._clock()
        with self._lock:
            record = self._get_or_create_locked(client, session_id, now, turn_id=turn_id)
            if safe not in record.pending_advisories and len(record.pending_advisories) < MAX_PENDING_ADVISORIES:
                record.pending_advisories.append(safe)

    def drain_advisories(
        self, client: str, session_id: str, *, turn_id: str | None = None
    ) -> list[str]:
        now = self._clock()
        with self._lock:
            record = self._get_or_create_locked(client, session_id, now, turn_id=turn_id)
            items = list(record.pending_advisories)
            record.pending_advisories.clear()
            return items

    def snapshot(self, client: str, session_id: str) -> list[dict[str, Any]]:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            record = self._sessions.get((client, session_id))
            return list(record.events) if record is not None else []

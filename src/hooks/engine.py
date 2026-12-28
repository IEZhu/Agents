"""Dedicated hook evaluation engine, executor, and transport-tag sanitizer."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hmac
from pathlib import Path
import threading
from typing import Callable

from src.memory.turn_redaction import redact
from .ledger import SessionEventLedger
from .models import HookAction, HookDecision, HookEvent, ShadowMatch
from .policy import PolicyStore
from .tokens import hook_token, verify_session_signature

MAX_HOOK_INFLIGHT = 32
MAX_HOOK_BODY_BYTES = 256 * 1024
MAX_REASON_CHARS = 500
MAX_ADVISORIES = 10
SESSION_TAG_FIELDS = ("_agents_session_client", "_agents_session_id", "_agents_session_sig")


@dataclass(frozen=True)
class RuleFinding:
    rule_id: str
    action: HookAction
    reason: str


HookRule = Callable[[HookEvent, SessionEventLedger], RuleFinding | None]


def _redact_text(text: str, limit: int = MAX_REASON_CHARS) -> str:
    cleaned, _counts = redact(text)
    compact = " ".join(cleaned.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _validate_transcript_path(event: HookEvent) -> bool:
    """Ensure ``transcript_ref.path`` is an absolute non-symlink inside its declared project dir."""
    ref = event.transcript_ref
    if ref is None:
        return True
    try:
        candidate = Path(ref.path)
        if not candidate.is_absolute() or candidate.is_symlink():
            return False
        resolved = candidate.resolve()
        if ref.project_dir:
            base = Path(ref.project_dir)
            if not base.is_absolute() or base.is_symlink():
                return False
            if not resolved.is_relative_to(base.resolve()):
                return False
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def strip_session_tag(
    arguments: object,
    master_token: str | None = None,
) -> tuple[object, tuple[str, str] | None]:
    """Strip ``_agents_session_*`` transport metadata before strict MCP argument validation.

    Returns ``(sanitized_arguments, (client, session_id) | None)``. The correlation tuple is
    returned only when ``master_token`` is supplied and the HMAC signature verifies.
    """
    if not isinstance(arguments, dict):
        return arguments, None
    if not any(key in arguments for key in SESSION_TAG_FIELDS):
        return arguments, None
    sanitized = dict(arguments)
    client = sanitized.pop("_agents_session_client", None)
    session_id = sanitized.pop("_agents_session_id", None)
    signature = sanitized.pop("_agents_session_sig", None)
    if (
        master_token
        and isinstance(client, str)
        and isinstance(session_id, str)
        and isinstance(signature, str)
        and verify_session_signature(master_token, client, session_id, signature)
    ):
        return sanitized, (client, session_id)
    return sanitized, None


class HookEngine:
    """Stateful hook evaluator running on its own isolated executor pool.

    Designed to serve ``POST /v1/hooks/evaluate`` before the daemon's embedding
    warmup completes (``state == "starting"``) and to drain cleanly via
    ``hook_inflight`` during shutdown and auto-updates.
    """

    def __init__(
        self,
        state_dir: Path | str,
        master_token: str,
        *,
        rules: list[tuple[str, HookRule]] | None = None,
        user_rules_path: Path | str | None = None,
        max_workers: int = 4,
    ):
        self.state_dir = Path(state_dir)
        self._master_token = master_token
        self.policy = PolicyStore(self.state_dir)
        self.ledger = SessionEventLedger()
        self._user_rules_path = Path(user_rules_path) if user_rules_path is not None else None
        if rules is None:
            from src.hooks.rules import default_protocol_rules, default_safety_rules
            self._rules: list[tuple[str, HookRule]] = list(default_safety_rules()) + list(default_protocol_rules())
        else:
            self._rules = list(rules)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="hook-eval")
        self._lock = threading.Lock()
        self._inflight = 0
        self._draining = False

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    @property
    def draining(self) -> bool:
        with self._lock:
            return self._draining

    def authorize(self, authorization_header: str) -> bool:
        """Accept either the derived ``hook_token`` or the daemon ``master_token``."""
        if not authorization_header or not authorization_header.startswith("Bearer "):
            return False
        supplied = authorization_header[len("Bearer "):].encode("utf-8")
        expected_scoped = hook_token(self._master_token).encode("utf-8")
        expected_master = self._master_token.encode("utf-8")
        return hmac.compare_digest(supplied, expected_scoped) or hmac.compare_digest(supplied, expected_master)

    def register_rule(self, rule_id: str, evaluator: HookRule) -> None:
        self._rules.append((rule_id, evaluator))

    def begin_drain(self) -> None:
        with self._lock:
            self._draining = True

    def resume(self) -> None:
        with self._lock:
            self._draining = False

    def shutdown(self) -> None:
        self.begin_drain()
        self._executor.shutdown(wait=True, cancel_futures=False)

    def evaluate_sync(self, event: HookEvent) -> HookDecision:
        """Evaluate ``event`` against registered rules under ``PolicyStore`` modes."""
        if not _validate_transcript_path(event):
            event = event.model_copy(update={"transcript_ref": None})
        policy = self.policy.load()
        default_mode = policy["default_mode"]
        advisories: list[str] = []
        shadow_matches: list[ShadowMatch] = []
        blocking: tuple[str, HookAction, str] | None = None

        if event.event == "PreInvocation":
            advisories.extend(self.ledger.drain_advisories(event.client, event.session_id, turn_id=event.turn_id))

        active_rules = list(self._rules)
        if self._user_rules_path is not None:
            from src.hooks.user_rules import load_consented_user_rules
            loaded = load_consented_user_rules(self.policy, self._user_rules_path, policy=policy)
            if loaded.status == "loaded":
                active_rules.extend(loaded.rules)

        for rule_id, evaluator in active_rules:
            mode = self.policy.mode_for(rule_id, policy=policy)
            if mode == "off":
                continue
            finding = evaluator(event, self.ledger)
            if finding is None:
                continue
            safe_reason = _redact_text(finding.reason)
            if mode == "shadow":
                shadow_matches.append(
                    ShadowMatch(rule_id=finding.rule_id, would_action=finding.action, reason=safe_reason)
                )
            elif mode == "advisory":
                if len(advisories) < MAX_ADVISORIES:
                    advisories.append(f"[{finding.rule_id}] {safe_reason}")
            elif mode == "enforce":
                if finding.action in ("block", "ask"):
                    if blocking is None:
                        blocking = (finding.rule_id, finding.action, safe_reason)
                    elif finding.action == "block" and blocking[1] != "block":
                        if len(advisories) < MAX_ADVISORIES:
                            advisories.append(f"[{blocking[0]}] {blocking[2]}")
                        blocking = (finding.rule_id, finding.action, safe_reason)
                    elif len(advisories) < MAX_ADVISORIES:
                        advisories.append(f"[{finding.rule_id}] {safe_reason}")
                elif len(advisories) < MAX_ADVISORIES:
                    advisories.append(f"[{finding.rule_id}] {safe_reason}")

        if blocking is not None:
            rule_id, action, reason = blocking
            decision = HookDecision(
                action=action,
                mode="enforce",
                rule_id=rule_id,
                reason=reason,
                advisories=advisories[:MAX_ADVISORIES],
                shadow_matches=shadow_matches[:20],
                turn_id=event.turn_id,
            )
        elif advisories:
            decision = HookDecision(
                action="advise",
                mode="advisory" if default_mode == "shadow" else default_mode,
                advisories=advisories[:MAX_ADVISORIES],
                shadow_matches=shadow_matches[:20],
                turn_id=event.turn_id,
            )
        else:
            decision = HookDecision(
                action="allow",
                mode=default_mode,
                shadow_matches=shadow_matches[:20],
                turn_id=event.turn_id,
            )

        if event.client == "antigravity" and event.event != "PreInvocation" and advisories:
            for message in advisories[:MAX_ADVISORIES]:
                self.ledger.queue_advisory(
                    event.client, event.session_id, message, turn_id=event.turn_id
                )

        notes: list[str] = []
        if event.turn_log_hook_active or (
            isinstance(event.prompt, str) and ("Stop hook logs" in event.prompt or "turn_log_hook" in event.prompt)
        ):
            notes.append("turn_log_active")
        if event.tool_name and event.tool_name.endswith("cooperation_apply") and isinstance(event.tool_input, dict):
            req = event.tool_input.get("request")
            if isinstance(req, dict):
                kind = (req.get("action") or {}).get("kind") if isinstance(req.get("action"), dict) else None
                if isinstance(kind, str) and kind in ("acquire", "release", "handoff", "recover", "checkpoint"):
                    notes.append(f"coop:{kind}")

        self.ledger.record_hook(
            client=event.client,
            session_id=event.session_id,
            event=event.event,
            turn_id=event.turn_id,
            tool_name=event.tool_name,
            action=decision.action,
            rule_id=decision.rule_id,
            reason=decision.reason,
            note=" ".join(notes) if notes else None,
        )
        return decision

    async def evaluate(self, event: HookEvent) -> HookDecision:
        with self._lock:
            if self._draining or self._inflight >= MAX_HOOK_INFLIGHT:
                raise RuntimeError("hook_engine_busy")
            self._inflight += 1
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._executor, self.evaluate_sync, event)
        finally:
            with self._lock:
                self._inflight -= 1

"""Centralized hook evaluation platform for Agents-Core clients."""
from __future__ import annotations

from .engine import HookEngine, HookRule, MAX_HOOK_BODY_BYTES, MAX_HOOK_INFLIGHT
from .ledger import SessionEventLedger
from .models import HOOK_PROTOCOL, HookDecision, HookEvent
from .policy import DEFAULT_MODE, MODES, PolicyStore
from .tokens import (
    derive_key,
    hook_token,
    sign_session,
    sign_workspace,
    verify_session_signature,
    verify_workspace_signature,
    workspace_sign_key,
)

__all__ = [
    "DEFAULT_MODE",
    "HOOK_PROTOCOL",
    "HookDecision",
    "HookEngine",
    "HookEvent",
    "HookRule",
    "MAX_HOOK_BODY_BYTES",
    "MAX_HOOK_INFLIGHT",
    "MODES",
    "PolicyStore",
    "SessionEventLedger",
    "derive_key",
    "hook_token",
    "sign_session",
    "sign_workspace",
    "verify_session_signature",
    "verify_workspace_signature",
    "workspace_sign_key",
]

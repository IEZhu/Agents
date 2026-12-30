"""Centralized hook evaluation platform for Agents-Core clients."""
from __future__ import annotations

from .engine import HookEngine, HookRule, MAX_HOOK_BODY_BYTES, MAX_HOOK_INFLIGHT
from .install import install_hook_shim, resolve_shim_runtime, uninstall_hook_shim, write_shim_config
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
from .user_rules import UserRulesError, approve_user_rules, load_consented_user_rules, validate_linear_regex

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
    "UserRulesError",
    "approve_user_rules",
    "derive_key",
    "hook_token",
    "install_hook_shim",
    "load_consented_user_rules",
    "resolve_shim_runtime",
    "sign_session",
    "sign_workspace",
    "uninstall_hook_shim",
    "validate_linear_regex",
    "verify_session_signature",
    "verify_workspace_signature",
    "workspace_sign_key",
    "write_shim_config",
]

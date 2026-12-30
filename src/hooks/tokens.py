"""Derived non-admin credentials for hook evaluation and transport signatures.

Hook shims never hold the daemon's master admin bearer token. Instead they hold
two domain-separated keys derived from it via HMAC-SHA256:
- ``hook_token``: authorizes only ``POST /v1/hooks/evaluate`` (rejected on
  ``/mcp``, ``/admin/*``, ``/workspaces``, and ``/health``).
- ``workspace_sign_key``: authenticates native ``workspace_signature`` and
  ephemeral ``session_signature`` transport tags injected on Agents-Core MCP
  calls. Verification accepts both the derived key and the legacy master token
  for rolling upgrades.
"""
from __future__ import annotations

import hashlib
import hmac
import re

HEX64 = re.compile(r"[0-9a-f]{64}")
HOOK_EVAL_SCOPE = "hook-eval"
WORKSPACE_SIGN_SCOPE = "workspace-sign"


def derive_key(master_token: str, scope: str) -> str:
    """Derive a 64-hex domain-separated key from ``master_token``."""
    return hmac.new(
        master_token.encode("utf-8"),
        f"scope:{scope}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def hook_token(master_token: str) -> str:
    """Scoped bearer token valid only for ``POST /v1/hooks/evaluate``."""
    return derive_key(master_token, HOOK_EVAL_SCOPE)


def workspace_sign_key(master_token: str) -> str:
    """Scoped HMAC key for ``workspace_signature`` and ``session_signature``."""
    return derive_key(master_token, WORKSPACE_SIGN_SCOPE)


def sign_workspace(key: str, workspace: str) -> str:
    return hmac.new(
        key.encode("utf-8"),
        f"workspace:{workspace}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sign_session(key: str, client: str, session_id: str) -> str:
    return hmac.new(
        key.encode("utf-8"),
        f"session:{client}:{session_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_workspace_signature(master_token: str, workspace: str, signature: str) -> bool:
    """Accept signatures minted with ``workspace_sign_key`` or legacy ``master_token``."""
    if not master_token or not workspace or not isinstance(signature, str):
        return False
    lowered = signature.strip().lower()
    if HEX64.fullmatch(lowered) is None:
        return False
    try:
        for secret in (workspace_sign_key(master_token), master_token):
            if hmac.compare_digest(sign_workspace(secret, workspace), lowered):
                return True
    except UnicodeEncodeError:
        return False
    return False


def verify_session_signature(
    master_token: str, client: str, session_id: str, signature: str
) -> bool:
    """Accept session tags signed with ``workspace_sign_key`` or ``master_token``."""
    if not master_token or not client or not session_id or not isinstance(signature, str):
        return False
    lowered = signature.strip().lower()
    if HEX64.fullmatch(lowered) is None:
        return False
    try:
        for secret in (workspace_sign_key(master_token), master_token):
            if hmac.compare_digest(sign_session(secret, client, session_id), lowered):
                return True
    except UnicodeEncodeError:
        return False
    return False

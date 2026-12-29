"""Authoritative local hook policy stored under ``<state>/hooks/policy.json``.

Modes (``off``, ``shadow``, ``advisory``, ``enforce``) and explicit SHA-256
consent for user-supplied hook rule files live strictly in the daemon's private
state directory (0700/0600 on POSIX, owner-only DACL on Windows). Synced
``flows/.user`` directories can never downgrade safety rules or execute
unconsented rules.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from src.daemon.state import StateFileError, atomic_private, private_dir, read_state_json

POLICY_VERSION = 1
POLICY_MAX_BYTES = 256 * 1024
POLICY_MAX_DEPTH = 6
MODES = ("off", "shadow", "advisory", "enforce")
DEFAULT_MODE = "shadow"
RULE_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")


def default_policy() -> dict:
    return {
        "v": POLICY_VERSION,
        "default_mode": DEFAULT_MODE,
        "rules": {},
        "user_rules_consent": {},
    }


def _validate_policy(data: object) -> dict:
    if not isinstance(data, dict):
        raise StateFileError("policy.json must hold a JSON object")
    version = data.get("v", POLICY_VERSION)
    if isinstance(version, bool) or version != POLICY_VERSION:
        raise StateFileError(f"unsupported policy version: {version!r}")
    default_mode = data.get("default_mode", DEFAULT_MODE)
    if default_mode not in MODES:
        raise StateFileError(f"invalid default_mode: {default_mode!r}")
    raw_rules = data.get("rules", {})
    if not isinstance(raw_rules, dict):
        raise StateFileError("policy.json rules must be an object")
    rules: dict[str, str] = {}
    for rule_id, mode in raw_rules.items():
        if not isinstance(rule_id, str) or RULE_ID_RE.fullmatch(rule_id) is None:
            raise StateFileError(f"invalid rule id: {rule_id!r}")
        if mode not in MODES:
            raise StateFileError(f"invalid mode for {rule_id!r}: {mode!r}")
        rules[rule_id] = mode
    raw_consent = data.get("user_rules_consent", {})
    if not isinstance(raw_consent, dict):
        raise StateFileError("policy.json user_rules_consent must be an object")
    consent: dict[str, dict] = {}
    for digest, meta in raw_consent.items():
        if not isinstance(digest, str) or SHA256_RE.fullmatch(digest) is None:
            raise StateFileError(f"invalid consent digest: {digest!r}")
        if not isinstance(meta, dict):
            raise StateFileError(f"invalid consent record for {digest}")
        consent[digest] = {
            k: v for k, v in meta.items()
            if k in ("path", "approved_at") and isinstance(v, str) and len(v) <= 512
        }
    return {
        "v": POLICY_VERSION,
        "default_mode": default_mode,
        "rules": rules,
        "user_rules_consent": consent,
    }


_MISSING = object()


class PolicyStore:
    """Private owner-only policy file at ``<state_dir>/hooks/policy.json``."""

    def __init__(self, state_dir: Path | str):
        self.state_dir = Path(state_dir)
        self.directory = self.state_dir / "hooks"
        self.path = self.directory / "policy.json"

    def load(self) -> dict:
        """Read and validate ``policy.json``, returning ``default_policy()`` only if absent."""
        raw = read_state_json(
            self.path, default=_MISSING, limit=POLICY_MAX_BYTES, depth=POLICY_MAX_DEPTH
        )
        if raw is _MISSING:
            return default_policy()
        return _validate_policy(raw)

    def save(self, policy: dict) -> dict:
        """Validate, bound-check, and atomically write ``policy.json`` with private permissions."""
        clean = _validate_policy(policy)
        serialized = json.dumps(clean, ensure_ascii=False, indent=2) + "\n"
        if len(serialized.encode("utf-8")) > POLICY_MAX_BYTES:
            raise StateFileError(f"policy.json exceeds maximum size ({POLICY_MAX_BYTES} bytes)")
        private_dir(self.state_dir)
        private_dir(self.directory)
        atomic_private(self.path, serialized)
        return clean

    def mode_for(self, rule_id: str, *, policy: dict | None = None) -> str:
        active = self.load() if policy is None else policy
        return active["rules"].get(rule_id, active["default_mode"])

    def is_user_rules_consented(self, sha256: str, *, policy: dict | None = None) -> bool:
        if not isinstance(sha256, str) or SHA256_RE.fullmatch(sha256) is None:
            return False
        active = self.load() if policy is None else policy
        return sha256 in active["user_rules_consent"]

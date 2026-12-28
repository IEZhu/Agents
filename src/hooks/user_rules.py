"""Consented declarative user hook rules loader (Tier 2 Phase 3).

Reads optional ``flows/.user/hooks/rules.yaml`` ONLY when the file's exact
SHA-256 digest is explicitly approved in ``<state>/hooks/policy.json`` under
``user_rules_consent``. Any synced edit invalidates consent immediately until
locally re-approved.

All user rules are strictly declarative, read-only (``advise`` or ``block``
never mutating tool inputs), namespaced under ``user.*``, and validated against
catastrophic regex backtracking before compilation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Literal

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a core dependency
    yaml = None

from src.hooks.engine import HookRule, RuleFinding
from src.hooks.ledger import SessionEventLedger
from src.hooks.models import HookEvent
from src.hooks.policy import PolicyStore

MAX_USER_RULES_BYTES = 64 * 1024
MAX_USER_RULES_COUNT = 50
MAX_PATTERN_CHARS = 256
MAX_REASON_CHARS = 400
MAX_TOOL_NAMES = 20
USER_RULE_ID_RE = re.compile(r"user\.[a-z0-9][a-z0-9._-]{0,70}")
VALID_EVENTS = frozenset({
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "UserPromptSubmit",
    "SessionStart",
    "PreInvocation",
})
VALID_MATCH_FIELDS = frozenset({
    "command",
    "prompt",
    "file_path",
    "tool_output_summary",
    "tool_name",
})
VALID_USER_ACTIONS = frozenset({"advise", "block"})

# Reject regex constructs associated with exponential backtracking or non-linear engines.
_BACKREF_RE = re.compile(r"(?<!\\)(?:\\\\)*\\(?:[1-9]|k<)")
_LOOKAROUND_RE = re.compile(r"\(\?(?:[=!]|<[=!])")
_ADJACENT_WILDCARD_RE = re.compile(r"\.\*[^)\]]*\.\*")


class UserRulesError(ValueError):
    """Raised when a declarative user hook rule file fails schema or safety validation."""


@dataclass(frozen=True)
class CompiledUserRule:
    rule_id: str
    event: str
    match_field: str
    pattern: re.Pattern[str]
    action: Literal["advise", "block"]
    reason: str
    tool_names: frozenset[str] | None = None


@dataclass(frozen=True)
class UserRulesLoadResult:
    status: Literal["absent", "unconsented", "loaded", "invalid"]
    sha256: str | None = None
    rules: tuple[tuple[str, HookRule], ...] = ()
    error: str | None = None


def _has_nested_quantifier(pattern: str) -> bool:
    """Detect parenthesized groups containing a quantifier that are themselves quantified."""
    stack: list[bool] = []
    escaped = False
    in_class = False
    idx = 0
    length = len(pattern)
    while idx < length:
        ch = pattern[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if ch == "\\":
            escaped = True
            idx += 1
            continue
        if in_class:
            if ch == "]":
                in_class = False
            idx += 1
            continue
        if ch == "[":
            in_class = True
            idx += 1
            continue
        if ch == "(":
            stack.append(False)
            idx += 1
            continue
        if ch == ")":
            group_had_quant = stack.pop() if stack else False
            nxt = pattern[idx + 1] if idx + 1 < length else ""
            if nxt in ("+", "*", "{"):
                if group_had_quant:
                    return True
                if stack:
                    stack[-1] = True
            elif group_had_quant and stack:
                stack[-1] = True
            idx += 1
            continue
        if ch in ("+", "*", "{"):
            if stack:
                stack[-1] = True
        idx += 1
    return False


def validate_linear_regex(pattern: str) -> re.Pattern[str]:
    """Validate that ``pattern`` is bounded and avoids common ReDoS constructs."""
    if not isinstance(pattern, str) or not pattern:
        raise UserRulesError("rule pattern must be a non-empty string")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise UserRulesError(f"rule pattern exceeds {MAX_PATTERN_CHARS} characters")
    if _BACKREF_RE.search(pattern):
        raise UserRulesError("backreferences are not allowed in user hook rules")
    if _LOOKAROUND_RE.search(pattern):
        raise UserRulesError("lookaround assertions are not allowed in user hook rules")
    if _ADJACENT_WILDCARD_RE.search(pattern) or _has_nested_quantifier(pattern):
        raise UserRulesError("nested or adjacent unbounded quantifiers are not allowed")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise UserRulesError(f"invalid regex: {exc}") from exc


def _read_regular_bytes(path: Path) -> tuple[bytes, str] | None:
    """Read raw file bytes rejecting symlinks, FIFOs, and oversized files."""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink():
        raise UserRulesError("user rules file must not be a symbolic link")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise UserRulesError("user rules path must be a regular file")
            raw = stream.read(MAX_USER_RULES_BYTES + 1)
    except OSError as exc:
        raise UserRulesError(f"cannot read user rules file: {exc}") from exc
    if len(raw) > MAX_USER_RULES_BYTES:
        raise UserRulesError(f"user rules file exceeds {MAX_USER_RULES_BYTES} bytes")
    return raw, hashlib.sha256(raw).hexdigest()


def _parse_rules_document(raw: bytes) -> list[CompiledUserRule]:
    text = raw.decode("utf-8")
    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
        except Exception as exc:
            raise UserRulesError(f"invalid YAML: {exc}") from exc
    else:  # pragma: no cover
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise UserRulesError(f"invalid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise UserRulesError("user rules file must be a mapping")
    version = doc.get("version", 1)
    if isinstance(version, bool) or version != 1:
        raise UserRulesError(f"unsupported user rules version: {version!r}")
    allowed_top = {"version", "rules"}
    extra_top = set(doc) - allowed_top
    if extra_top:
        raise UserRulesError(f"unexpected top-level keys: {', '.join(sorted(extra_top))}")
    raw_rules = doc.get("rules", [])
    if not isinstance(raw_rules, list):
        raise UserRulesError("rules must be a list")
    if len(raw_rules) > MAX_USER_RULES_COUNT:
        raise UserRulesError(f"too many user rules (max {MAX_USER_RULES_COUNT})")

    compiled: list[CompiledUserRule] = []
    seen_ids: set[str] = set()
    allowed_rule_keys = {"id", "event", "match_field", "pattern", "action", "reason", "tool_names"}
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise UserRulesError(f"rule[{idx}] must be a mapping")
        extra = set(item) - allowed_rule_keys
        if extra:
            raise UserRulesError(f"rule[{idx}] has forbidden keys: {', '.join(sorted(extra))}")
        rule_id = item.get("id")
        if not isinstance(rule_id, str) or USER_RULE_ID_RE.fullmatch(rule_id) is None:
            raise UserRulesError(f"rule[{idx}] id must match 'user.<slug>': {rule_id!r}")
        if rule_id in seen_ids:
            raise UserRulesError(f"duplicate user rule id: {rule_id!r}")
        seen_ids.add(rule_id)
        event_name = item.get("event")
        if event_name not in VALID_EVENTS:
            raise UserRulesError(f"rule {rule_id} has invalid event: {event_name!r}")
        match_field = item.get("match_field")
        if match_field not in VALID_MATCH_FIELDS:
            raise UserRulesError(f"rule {rule_id} has invalid match_field: {match_field!r}")
        action = item.get("action")
        if action not in VALID_USER_ACTIONS:
            raise UserRulesError(f"rule {rule_id} action must be 'advise' or 'block': {action!r}")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON_CHARS:
            raise UserRulesError(f"rule {rule_id} reason must be 1..{MAX_REASON_CHARS} characters")
        pattern = validate_linear_regex(item.get("pattern"))
        raw_tools = item.get("tool_names")
        tool_names: frozenset[str] | None = None
        if raw_tools is not None:
            if not isinstance(raw_tools, list) or len(raw_tools) > MAX_TOOL_NAMES:
                raise UserRulesError(f"rule {rule_id} tool_names must be a list of <= {MAX_TOOL_NAMES} strings")
            cleaned_tools = []
            for entry in raw_tools:
                if not isinstance(entry, str) or not entry.strip() or len(entry) > 128:
                    raise UserRulesError(f"rule {rule_id} has invalid tool name: {entry!r}")
                cleaned_tools.append(entry.strip())
            tool_names = frozenset(cleaned_tools)
        compiled.append(CompiledUserRule(
            rule_id=rule_id,
            event=event_name,
            match_field=match_field,
            pattern=pattern,
            action=action,
            reason=reason.strip(),
            tool_names=tool_names,
        ))
    return compiled


def _extract_field(event: HookEvent, field: str) -> str | None:
    if field == "prompt":
        return event.prompt
    if field == "tool_output_summary":
        return event.tool_output_summary
    if field == "tool_name":
        return event.tool_name
    args = event.tool_input if isinstance(event.tool_input, dict) else {}
    if field == "command":
        for key in ("command", "CommandLine", "cmd"):
            val = args.get(key)
            if isinstance(val, str):
                return val
        return None
    if field == "file_path":
        for key in ("file_path", "Path", "notebook_path", "path"):
            val = args.get(key)
            if isinstance(val, str):
                return val
        return None
    return None


def _make_evaluator(rule: CompiledUserRule) -> HookRule:
    def _evaluate(event: HookEvent, _ledger: SessionEventLedger) -> RuleFinding | None:
        if event.event != rule.event:
            return None
        if rule.tool_names is not None and (event.tool_name or "") not in rule.tool_names:
            return None
        value = _extract_field(event, rule.match_field)
        if not value:
            return None
        if rule.pattern.search(value):
            return RuleFinding(rule_id=rule.rule_id, action=rule.action, reason=rule.reason)
        return None

    return _evaluate


def approve_user_rules(policy_store: PolicyStore, rules_path: Path | str) -> dict:
    """Validate ``rules_path`` and record its exact SHA-256 digest in local ``policy.json``."""
    path = Path(rules_path)
    loaded = _read_regular_bytes(path)
    if loaded is None:
        raise UserRulesError(f"user rules file does not exist: {path}")
    raw, digest = loaded
    compiled = _parse_rules_document(raw)
    policy = policy_store.load()
    consent = dict(policy["user_rules_consent"])
    consent[digest] = {
        "path": str(path.resolve()),
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    policy["user_rules_consent"] = consent
    policy_store.save(policy)
    return {
        "status": "approved",
        "sha256": digest,
        "rule_ids": [rule.rule_id for rule in compiled],
    }


def load_consented_user_rules(
    policy_store: PolicyStore,
    rules_path: Path | str | None,
    *,
    policy: dict | None = None,
) -> UserRulesLoadResult:
    """Load declarative rules from ``rules_path`` ONLY if its SHA-256 is consented locally."""
    if rules_path is None:
        return UserRulesLoadResult(status="absent")
    path = Path(rules_path)
    try:
        loaded = _read_regular_bytes(path)
    except UserRulesError as exc:
        return UserRulesLoadResult(status="invalid", error=str(exc))
    if loaded is None:
        return UserRulesLoadResult(status="absent")
    raw, digest = loaded
    if not policy_store.is_user_rules_consented(digest, policy=policy):
        return UserRulesLoadResult(status="unconsented", sha256=digest)
    try:
        compiled = _parse_rules_document(raw)
    except UserRulesError as exc:
        return UserRulesLoadResult(status="invalid", sha256=digest, error=str(exc))
    return UserRulesLoadResult(
        status="loaded",
        sha256=digest,
        rules=tuple((rule.rule_id, _make_evaluator(rule)) for rule in compiled),
    )

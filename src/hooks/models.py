"""Canonical request and response models for ``POST /v1/hooks/evaluate``."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

HOOK_PROTOCOL = "agents-core/hook/1"
HookClient = Literal["claude", "codex", "cursor", "antigravity"]
HookEventName = Literal[
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "UserPromptSubmit",
    "SessionStart",
    "PreInvocation",
]
HookAction = Literal["allow", "ask", "block", "advise"]
HookMode = Literal["off", "shadow", "advisory", "enforce"]


class StrictHookModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TranscriptRef(StrictHookModel):
    path: str = Field(min_length=1, max_length=1024)
    project_dir: str | None = Field(default=None, max_length=1024)


def validate_session_id(value: str) -> str:
    """Validate and normalize a canonical hook/MCP session identifier."""
    if not isinstance(value, str):
        raise ValueError("session_id must be a string")
    stripped = value.strip()
    if not stripped or len(stripped) > 128 or any(ord(ch) < 32 or ord(ch) > 126 or ch == ":" for ch in stripped):
        raise ValueError("session_id must be 1..128 printable ASCII chars without control characters or ':'")
    return stripped


class HookEvent(StrictHookModel):
    protocol: Literal["agents-core/hook/1"] = HOOK_PROTOCOL
    client: HookClient
    event: HookEventName
    session_id: str = Field(min_length=1, max_length=128)
    turn_id: str | None = Field(default=None, max_length=128)
    workspace: str | None = Field(default=None, max_length=1024)
    tool_name: str | None = Field(default=None, max_length=256)
    tool_input: dict[str, Any] | None = None
    tool_output_summary: str | None = Field(default=None, max_length=16384)
    prompt: str | None = Field(default=None, max_length=16384)
    persisted_output_path: str | None = Field(default=None, max_length=1024)
    persisted_output_size: int | None = Field(default=None, ge=0)
    turn_log_hook_active: bool = False
    transcript_ref: TranscriptRef | None = None

    @field_validator("session_id")
    @classmethod
    def _clean_session_id(cls, value: str) -> str:
        return validate_session_id(value)


class ShadowMatch(StrictHookModel):
    rule_id: str = Field(min_length=1, max_length=80)
    would_action: HookAction
    reason: str = Field(min_length=1, max_length=500)


class HookDecision(StrictHookModel):
    protocol: Literal["agents-core/hook/1"] = HOOK_PROTOCOL
    action: HookAction = "allow"
    mode: HookMode = "shadow"
    rule_id: str | None = Field(default=None, max_length=80)
    reason: str | None = Field(default=None, max_length=500)
    advisories: list[str] = Field(default_factory=list, max_length=10)
    shadow_matches: list[ShadowMatch] = Field(default_factory=list, max_length=20)
    turn_id: str | None = Field(default=None, max_length=128)

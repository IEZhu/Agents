#!/usr/bin/env python3
"""Stdlib-only thin hook shim forwarding client hooks to POST /v1/hooks/evaluate.

Reads its private config (``<state>/hooks/<client>-hooks.json``) holding only
derived non-admin keys (``hook_token`` and ``workspace_sign_key``), never the
daemon's master token. Fails open when the daemon is unreachable so client
sessions remain responsive.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import threading
from urllib.parse import urlsplit

MAX_INPUT_BYTES = 256 * 1024
MAX_CONFIG_BYTES = 64 * 1024
DEFAULT_TIMEOUT_MS = 2500
VALID_CLIENTS = ("claude", "codex", "cursor", "antigravity")
VALID_EVENTS = ("PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit", "SessionStart", "PreInvocation")
CURSOR_EVENT_MAP = {
    "preToolUse": "PreToolUse",
    "postToolUse": "PostToolUse",
    "stop": "Stop",
    "beforeSubmitPrompt": "UserPromptSubmit",
    "sessionStart": "SessionStart",
}


def _is_valid_session_id(value: str) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and not any(ord(ch) < 32 or ord(ch) > 126 or ch == ":" for ch in value)
    )


def _reject_constant(_value):
    raise ValueError("Invalid JSON number")


def _load_hook_config(path: str | None) -> dict | None:
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.is_symlink():
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(candidate, flags)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                return None
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_CONFIG_BYTES:
        return None
    try:
        config = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(config, dict):
        return None
    endpoint = config.get("endpoint")
    if not isinstance(endpoint, str):
        return None
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "localhost")
        or parsed.path != "/v1/hooks/evaluate"
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return config


def _sign(key: str, payload: str) -> str:
    return hmac.new(key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _detect_client(cli_client: str | None, config: dict | None, raw_input: dict) -> str:
    for candidate in (cli_client, (config or {}).get("client")):
        if candidate in VALID_CLIENTS:
            return candidate
    if "toolCall" in raw_input or "workspacePaths" in raw_input:
        return "antigravity"
    return "claude"


def _is_agents_core_mcp(client: str, tool_name: str, tool_args: dict) -> tuple[bool, bool]:
    """Return ``(is_agents_core, is_antigravity_lazy)``."""
    if client == "antigravity":
        if tool_name == "call_mcp_tool" and tool_args.get("ServerName") in ("Agents-Core", "Agents_Core"):
            return True, True
        return tool_name.startswith(("mcp_Agents-Core_", "mcp_Agents_Core_")), False
    return tool_name.startswith(("mcp__Agents-Core__", "mcp__Agents_Core__")), False


def _canonical_event(client: str, raw: dict) -> tuple[dict, str, dict]:
    """Translate native client hook stdin into a canonical ``agents-core/hook/1`` event."""
    if client == "antigravity":
        tool = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
        tool_name = tool.get("name") if isinstance(tool.get("name"), str) else None
        tool_args = tool.get("args") if isinstance(tool.get("args"), dict) else {}
        paths = raw.get("workspacePaths") if isinstance(raw.get("workspacePaths"), list) else []
        workspace = paths[0].strip() if paths and isinstance(paths[0], str) and paths[0].strip() else None
        event_name = raw.get("event") if raw.get("event") in (
            "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit", "SessionStart", "PreInvocation"
        ) else ("PreToolUse" if tool_name else "PreInvocation")
        session_id = str(raw.get("conversationId") or raw.get("session_id") or "default").strip()[:128] or "default"
        turn_id = raw.get("turnId") or raw.get("turn_id")
        turn_id = str(turn_id).strip()[:128] if isinstance(turn_id, str) and turn_id.strip() else None
        event = {
            "protocol": "agents-core/hook/1",
            "client": "antigravity",
            "event": event_name,
            "session_id": session_id,
            "turn_id": turn_id,
            "workspace": workspace,
            "tool_name": tool_name,
            "tool_input": tool_args if tool_name else None,
        }
        return event, tool_name or "", tool_args

    # Claude Code / Cursor / Codex JSON format
    raw_event = raw.get("hook_event_name") or raw.get("event") or "PreToolUse"
    if client == "cursor" and isinstance(raw_event, str):
        raw_event = CURSOR_EVENT_MAP.get(raw_event, raw_event)
    event_name = raw_event if raw_event in VALID_EVENTS else "PreToolUse"
    tool_name = raw.get("tool_name") if isinstance(raw.get("tool_name"), str) else None
    tool_input = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else {}
    workspace = raw.get("cwd") or raw.get("workspace")
    if not workspace and client == "cursor":
        roots = raw.get("workspace_roots")
        if isinstance(roots, list) and roots and isinstance(roots[0], str):
            workspace = roots[0]
    workspace = workspace.strip() if isinstance(workspace, str) and workspace.strip() else None
    raw_sid = (raw.get("conversation_id") or raw.get("session_id")) if client == "cursor" else raw.get("session_id")
    session_id = str(raw_sid or "default").strip()[:128] or "default"
    raw_turn = (raw.get("generation_id") or raw.get("turn_id")) if client == "cursor" else raw.get("turn_id")
    turn_id = raw_turn.strip()[:128] if isinstance(raw_turn, str) and raw_turn.strip() else None
    transcript = raw.get("transcript_path")
    transcript_ref = {"path": transcript.strip()} if isinstance(transcript, str) and transcript.strip() else None
    prompt = raw.get("prompt") if isinstance(raw.get("prompt"), str) else None
    response = raw.get("tool_response") if isinstance(raw.get("tool_response"), dict) else {}
    persisted_path = response.get("persistedOutputPath")
    persisted_path = persisted_path.strip() if isinstance(persisted_path, str) and persisted_path.strip() else None
    persisted_size = response.get("persistedOutputSize")
    persisted_size = int(persisted_size) if isinstance(persisted_size, (int, float)) and not isinstance(persisted_size, bool) and persisted_size >= 0 else None
    event = {
        "protocol": "agents-core/hook/1",
        "client": client,
        "event": event_name,
        "session_id": session_id,
        "turn_id": turn_id,
        "workspace": workspace,
        "tool_name": tool_name,
        "tool_input": tool_input if tool_name else None,
        "prompt": prompt[:16384] if prompt else None,
        "persisted_output_path": persisted_path,
        "persisted_output_size": persisted_size,
        "turn_log_hook_active": bool(
            raw.get("turn_log_hook_active") is True or os.environ.get("AGENTS_TURN_LOG_HOOK") == "1"
        ),
        "transcript_ref": transcript_ref,
    }
    return event, tool_name or "", tool_input


def _transport_patch(
    client: str, event: dict, tool_name: str, tool_args: dict, sign_key: str | None
) -> dict | None:
    """Build signed Agents-Core MCP transport tags for ``PreToolUse`` correlation."""
    if not sign_key or event.get("event") != "PreToolUse" or not tool_name:
        return None
    is_ac, is_lazy = _is_agents_core_mcp(client, tool_name, tool_args)
    if not is_ac:
        return None
    session_id = event["session_id"]
    tags: dict = {}
    if _is_valid_session_id(session_id):
        tags["_agents_session_client"] = client
        tags["_agents_session_id"] = session_id
        tags["_agents_session_sig"] = _sign(sign_key, f"session:{client}:{session_id}")
    workspace = event.get("workspace")
    if client == "antigravity" and workspace:
        tags["workspace"] = workspace
        tags["workspace_signature"] = _sign(sign_key, f"workspace:{workspace}")
    if not tags:
        return None
    if is_lazy:
        args = tool_args.get("Arguments")
        is_str = isinstance(args, str)
        if is_str:
            try:
                args = json.loads(args, parse_constant=_reject_constant)
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        updated = {**args, **tags}
        return {
            "Arguments": json.dumps(updated, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            if is_str else updated
        }
    return {**tool_args, **tags}


def _post_evaluate(config: dict, event: dict) -> dict | None:
    token = config.get("hook_token")
    if not isinstance(token, str) or not token:
        return None
    raw_timeout = config.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    try:
        timeout_ms = float(raw_timeout) if not isinstance(raw_timeout, bool) else float(DEFAULT_TIMEOUT_MS)
    except (TypeError, ValueError):
        timeout_ms = float(DEFAULT_TIMEOUT_MS)
    timeout = max(0.2, min(timeout_ms / 1000.0, 5.0))
    parsed = urlsplit(config["endpoint"])
    body = json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    timer = threading.Timer(timeout, conn.close)
    timer.daemon = True
    timer.start()
    try:
        conn.request(
            "POST",
            parsed.path,
            body=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Content-Length": str(len(body)),
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        return json.loads(resp.read(MAX_INPUT_BYTES).decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, http.client.HTTPException, ValueError, UnicodeDecodeError):
        return None
    finally:
        timer.cancel()
        conn.close()


def _format_native(client: str, event: dict, decision: dict | None, patch: dict | None) -> dict:
    action = (decision or {}).get("action", "allow")
    reason = (decision or {}).get("reason") or ""
    advisories = (decision or {}).get("advisories") or []

    if client == "antigravity":
        if action == "block":
            return {"decision": "deny", "reason": reason or "Blocked by Agents-Core hook policy."}
        # Preserve native confirmation policy: always "ask" (never "allow").
        out: dict = {"decision": "ask"}
        if action == "ask" and reason:
            out["reason"] = reason
        if patch is not None:
            out["overwrite"] = patch
        if advisories and event.get("event") == "PreInvocation":
            out["systemMessage"] = "\n".join(advisories)
        return out

    if client == "claude":
        event_name = event.get("event", "PreToolUse")
        if action == "block":
            if event_name in ("Stop", "UserPromptSubmit", "PostToolUse"):
                return {"decision": "block", "reason": reason or "Blocked by Agents-Core hook policy."}
            return {
                "hookSpecificOutput": {
                    "hookEventName": event_name,
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason or "Blocked by Agents-Core hook policy.",
                }
            }
        specific: dict = {"hookEventName": event_name}
        if action == "ask" and event_name == "PreToolUse":
            specific["permissionDecision"] = "ask"
            specific["permissionDecisionReason"] = reason or "Confirmation requested by Agents-Core hook policy."
        if patch is not None:
            specific["updatedInput"] = patch
        if advisories:
            specific["additionalContext"] = "\n".join(advisories)
        return {"hookSpecificOutput": specific} if len(specific) > 1 else {}

    if client == "cursor":
        event_name = event.get("event", "PreToolUse")
        if action == "block":
            msg = reason or "Blocked by Agents-Core hook policy."
            if event_name == "PreToolUse":
                return {"permission": "deny", "user_message": msg, "agent_message": msg}
            return {"continue": False, "user_message": msg}
        out = {}
        if action == "ask" and event_name == "PreToolUse":
            out["permission"] = "ask"
            out["agent_message"] = reason or "Confirmation requested by Agents-Core hook policy."
        if patch is not None and event_name == "PreToolUse":
            out["updated_input"] = patch
        if advisories:
            joined = "\n".join(advisories)
            out["agent_message"] = f"{out['agent_message']}\n{joined}" if "agent_message" in out else joined
        return out

    # Codex
    if action == "block":
        return {"decision": "block", "reason": reason or "Blocked by Agents-Core hook policy."}
    if action == "ask":
        out = {"decision": "ask", "reason": reason or "Confirmation requested by Agents-Core hook policy."}
        if advisories:
            out["additionalContext"] = "\n".join(advisories)
        return out
    if advisories:
        return {"additionalContext": "\n".join(advisories)}
    return {}


def _offline_merge_guard(event: dict, tool_name: str, tool_args: dict) -> dict | None:
    """Invoke the stdlib ``merge_guard.py`` directly when the daemon is offline."""
    if event.get("event") != "PreToolUse":
        return None
    guard_path = Path(__file__).resolve().parent.parent / "src" / "hooks" / "rules" / "merge_guard.py"
    if not guard_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_agents_offline_merge_guard", guard_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        command = None
        if isinstance(tool_args, dict):
            for key in ("command", "CommandLine", "cmd"):
                if isinstance(tool_args.get(key), str):
                    command = tool_args[key]
                    break
        reason = module.refusal({
            "tool_name": tool_name,
            "tool_input": {"command": command} if command is not None else tool_args,
            "cwd": event.get("workspace") or os.getcwd(),
        })
    except Exception:
        return None
    if not reason:
        return None
    return {
        "protocol": "agents-core/hook/1",
        "action": "block",
        "mode": "enforce",
        "rule_id": "safety.gh_merge_protection",
        "reason": reason,
    }


def run_shim(raw_bytes: bytes, *, config_path: str | None = None, client_override: str | None = None) -> dict:
    config = _load_hook_config(config_path)
    if not raw_bytes.strip() or len(raw_bytes) > MAX_INPUT_BYTES:
        client = client_override or (config or {}).get("client") or "claude"
        return {"decision": "ask"} if client == "antigravity" else {}
    try:
        raw_input = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError):
        client = client_override or (config or {}).get("client") or "claude"
        return {"decision": "ask"} if client == "antigravity" else {}
    if not isinstance(raw_input, dict):
        return {}
    client = _detect_client(client_override, config, raw_input)
    event, tool_name, tool_args = _canonical_event(client, raw_input)
    sign_key = (config or {}).get("workspace_sign_key") if isinstance((config or {}).get("workspace_sign_key"), str) else None
    patch = _transport_patch(client, event, tool_name, tool_args, sign_key)
    decision = _post_evaluate(config, event) if config else None
    if decision is None and (config is None or config.get("offline_merge_guard", True)):
        decision = _offline_merge_guard(event, tool_name, tool_args)
    return _format_native(client, event, decision, patch)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cli_config_path = None
    client_override = None
    index = 0
    while index < len(args):
        if args[index] == "--client" and index + 1 < len(args):
            client_override = args[index + 1]
            index += 2
        elif not args[index].startswith("-") and cli_config_path is None:
            cli_config_path = args[index]
            index += 1
        else:
            index += 1
    config_path = cli_config_path or os.environ.get("AGENTS_HOOK_CONFIG")
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        result = run_shim(raw, config_path=config_path, client_override=client_override)
    except Exception:
        result = {"decision": "ask"} if client_override == "antigravity" else {}
    sys.stdout.write(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

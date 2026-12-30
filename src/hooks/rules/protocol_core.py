"""Stateful Agents-Core protocol rules keyed by ``(client, session_id)`` (Tier 2 Phase 2).

All rules are strictly public, English-only, read from ``SessionEventLedger``,
and default to ``shadow`` mode via ``PolicyStore``. Stop turn-logging checks
automatically suppress themselves when built-in ``turn_log_hook.py`` is active.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shlex

from src.hooks.engine import HookRule, RuleFinding
from src.hooks.ledger import SessionEventLedger
from src.hooks.models import HookEvent

PROTOCOL_RULE_IDS = (
    "protocol.persona_activation",
    "protocol.describe_repo",
    "protocol.cooperation_register",
    "protocol.claim_window",
    "protocol.pr_review_before_create",
    "protocol.workmap_discipline",
    "protocol.stop_turn_checks",
)

_PERSONA_ACTIVATORS = frozenset({
    "route_and_load",
    "get_agent_context",
    "refresh_persona_context",
    "run_flow",
})
_WORK_TOOLS = frozenset({
    "Bash", "run_command", "Shell", "PowerShell",
    "Edit", "Write", "MultiEdit", "NotebookEdit",
    "edit_file", "write_file",
})
_READ_REPO_TOOLS = frozenset({
    "Read", "Grep", "Glob", "Bash", "read_file", "run_command",
})
_WRITE_REPO_TOOLS = frozenset({
    "Edit", "Write", "MultiEdit", "NotebookEdit", "edit_file", "write_file",
})
_SKIPPED_PREFIXES = (
    "/opt", "/usr", "/nix", "/Library", "/System", "/Applications", "/private/var/db",
)
_SKIPPED_PARTS = frozenset({".cache", "node_modules", ".venv"})
_STATUS_HELPER_RE = re.compile(r"(?:^|/)(?:agents-core-thread-status|thread_status)\.py$")
_SHELL_SYNTAX_RE = re.compile(r"[;&|<>`$()\\\n]")
_PYTHON_BIN_RE = re.compile(r"(?:^|/)python[0-9.]*$")
_SHELL_DIR_RE = re.compile(r"""(?:(?:^|[;&|(\n])\s*cd|\bgit\s+-C)\s+(['"]?)(/[^\s'";&|)]+)\1""")

_COOP_WORKTREE_RE = re.compile(
    r"(?:^|[;&|(\n]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*git(?:\s+(?:-[Cc]\s+\S+|-\S+))*"
    r"\s+(?:worktree\s+(?:add|remove)|branch\s+(?:-d|-D|--delete))(?=\s|$)"
)
_GH_PR_CREATE_RE = re.compile(
    r"(?:^|[;&|(\n]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*gh(?:\s+(?:(?:-R|--repo)\s+\S+|-\S+))*"
    r"\s+pr\s+(create|ready)(?=\s|$)"
)
_LONG_SEGMENTS_RE = re.compile(r"&&|\|\||[;|\n]")
_QUOTED_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_COMMENT_RE = re.compile(r"#[^\n]*")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_LONG_PROGRAMS: dict[str, set[str] | None] = {
    "pytest": None,
    "tox": None,
    "make": None,
    "cmake": None,
    "ninja": None,
    "npm": {"install", "ci", "run", "test"},
    "yarn": {"install", "add", "run", "build", "test"},
    "pnpm": {"install", "add", "run", "build", "test"},
    "cargo": {"build", "test", "run"},
    "go": {"build", "test"},
    "uv": {"run", "pip", "sync", "venv"},
    "pip": {"install"},
    "pip3": {"install"},
    "docker": {"build", "compose"},
}
_WRAPPERS = frozenset({
    "time", "env", "nohup", "exec", "command", "builtin", "eval",
    "then", "else", "do", "if", "!", "(", ")", "{", "}", "[[",
})
_ARG_WRAPPERS = frozenset({"timeout", "xargs", "nice", "ionice", "stdbuf"})
_TURN_LOG_NOTICE_MARKERS = (
    "Stop hook logs",
    "turn_log_hook",
    "AGENTS_TURN_LOG_HOOK",
)


def _shell_command(event: HookEvent) -> str:
    if not isinstance(event.tool_input, dict):
        return ""
    for key in ("command", "CommandLine", "cmd"):
        value = event.tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _short_mcp_tool(tool_name: str | None, tool_input: dict | None = None) -> str:
    """Normalize MCP tool names across Claude, Cursor, Codex, and Antigravity."""
    if not isinstance(tool_name, str) or not tool_name:
        return ""
    if tool_name == "call_mcp_tool" and isinstance(tool_input, dict):
        server = tool_input.get("ServerName")
        inner = tool_input.get("ToolName")
        if server in ("Agents-Core", "Agents_Core") and isinstance(inner, str):
            return inner
    for prefix in (
        "mcp__Agents-Core__",
        "mcp__Agents_Core__",
        "mcp__Agents-Core-Desktop__",
        "mcp_Agents-Core_",
        "mcp_Agents_Core_",
        "Agents-Core:",
    ):
        if tool_name.startswith(prefix):
            return tool_name[len(prefix):]
    if "__" in tool_name and "agents-core" in tool_name.lower():
        return tool_name.rsplit("__", 1)[-1]
    return tool_name


def _status_helper_only(command: str) -> bool:
    if not command or _SHELL_SYNTAX_RE.search(command):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    idx = 0
    if words and _PYTHON_BIN_RE.search(words[0]):
        idx = 1
        while idx < len(words) and words[idx].startswith("-"):
            idx += 1
    return (
        idx < len(words)
        and bool(_STATUS_HELPER_RE.search(words[idx]))
        and "--set-status" in words[idx + 1:]
    )


def _entries(ledger: SessionEventLedger, event: HookEvent) -> list[dict]:
    return ledger.snapshot(event.client, event.session_id)


def _ledger_has_tool(entries: list[dict], names: frozenset[str] | set[str]) -> bool:
    for entry in entries:
        short = _short_mcp_tool(entry.get("tool_name"))
        if short in names:
            return True
    return False


def _rule_already_fired(
    entries: list[dict], rule_id: str, *, marker: str | None = None
) -> bool:
    for entry in entries:
        if entry.get("source") != "hook":
            continue
        if entry.get("rule_id") == rule_id:
            if marker is None or marker in (entry.get("reason") or ""):
                return True
        if marker is not None and marker in (entry.get("reason") or ""):
            return True
    return False


def _current_turn_entries(entries: list[dict], turn_id: str | None) -> list[dict]:
    """Return ledger entries belonging to the active turn."""
    boundary = 0
    for idx, entry in enumerate(entries):
        if entry.get("source") == "hook" and entry.get("event") in ("UserPromptSubmit", "Stop"):
            boundary = idx + 1
    tail = entries[boundary:]
    if turn_id:
        by_id = [e for e in entries if e.get("turn_id") == turn_id]
        if by_id:
            # Preserve chronological entries from both explicit turn_id and post-boundary MCP calls.
            seen = {id(e) for e in by_id}
            return by_id + [e for e in tail if id(e) not in seen]
    return tail


# --- 1. protocol.persona_activation --------------------------------------------


def eval_persona_activation(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    if (event.tool_name or "") not in _WORK_TOOLS:
        return None
    command = _shell_command(event)
    if command and _status_helper_only(command):
        return None
    entries = _entries(ledger, event)
    if _ledger_has_tool(entries, _PERSONA_ACTIVATORS):
        return None
    if any(
        e.get("source") == "hook" and e.get("event") == "SessionStart"
        for e in entries
    ):
        return None
    if _rule_already_fired(entries, "protocol.persona_activation"):
        return None
    return RuleFinding(
        rule_id="protocol.persona_activation",
        action="block",
        reason=(
            "No Agents-Core persona has been activated in this session yet. Call "
            "`route_and_load` (or `get_agent_context` for an explicitly named role) with "
            "`protocol_version=2` and `current_persona=null` before starting work, then "
            "retry this call. This gate triggers at most once per session."
        ),
    )


# --- 2. protocol.describe_repo -------------------------------------------------


def _common_git_dir(root: Path) -> Path:
    """Resolve the shared git directory for a checkout or linked worktree without running git."""
    dot_git = root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git.resolve()
        text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if not text.startswith("gitdir:"):
            return root
        gitdir = Path(text[len("gitdir:"):].strip())
        if not gitdir.is_absolute():
            gitdir = root / gitdir
        common = Path((gitdir / "commondir").read_text(encoding="utf-8", errors="replace").strip())
        return (common if common.is_absolute() else gitdir / common).resolve()
    except (OSError, RuntimeError, ValueError):
        return root


def _find_git_root(raw_path: str | None, cwd: str | None) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        if not cwd:
            return None
        candidate = Path(cwd) / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    for directory in (resolved, *resolved.parents):
        try:
            if (directory / ".git").exists():
                return directory
        except OSError:
            return None
    return None


def _is_skipped_repo(root: Path) -> bool:
    try:
        if root == Path.home().resolve():
            return True
    except (OSError, RuntimeError):
        pass
    text = str(root)
    for prefix in _SKIPPED_PREFIXES:
        if text == prefix or text.startswith(prefix + "/"):
            return True
    if root.name.startswith(".") or _SKIPPED_PARTS.intersection(root.parts):
        return True
    return False


def _target_paths(event: HookEvent) -> list[str]:
    tool = event.tool_name or ""
    args = event.tool_input if isinstance(event.tool_input, dict) else {}
    if tool in ("Read", "Edit", "Write", "MultiEdit"):
        path = args.get("file_path")
        return [path] if isinstance(path, str) else []
    if tool in ("read_file", "edit_file", "write_file"):
        path = args.get("Path") or args.get("file_path")
        return [path] if isinstance(path, str) else []
    if tool == "NotebookEdit":
        path = args.get("notebook_path")
        return [path] if isinstance(path, str) else []
    if tool in ("Grep", "Glob"):
        path = args.get("path") or event.workspace
        return [path] if isinstance(path, str) else []
    command = _shell_command(event)
    if not command or _status_helper_only(command):
        return []
    moves = [m.group(2) for m in _SHELL_DIR_RE.finditer(command)]
    if event.workspace:
        moves.append(event.workspace)
    return moves


def eval_describe_repo(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    tool = event.tool_name or ""
    if tool not in _READ_REPO_TOOLS and tool not in _WRITE_REPO_TOOLS:
        return None
    roots: list[Path] = []
    for raw in _target_paths(event):
        root = _find_git_root(raw, event.workspace)
        if root is not None and not _is_skipped_repo(root) and root not in roots:
            roots.append(root)
    if not roots:
        return None

    ws_resolved: Path | None = None
    if event.workspace:
        try:
            ws_resolved = Path(event.workspace).resolve()
        except (OSError, RuntimeError):
            ws_resolved = None

    entries = _entries(ledger, event)
    described_commons: set[Path] = set()
    for entry in entries:
        short = _short_mcp_tool(entry.get("tool_name"))
        if short in ("describe_repo", "write_repo_summary"):
            ws_entry = entry.get("workspace")
            found = _find_git_root(ws_entry, None) if isinstance(ws_entry, str) else None
            if found is not None:
                described_commons.add(_common_git_dir(found))
            else:
                # Session called describe_repo without a stored workspace path; satisfy active root.
                return None

    for root in roots:
        if ws_resolved is not None:
            if not (root == ws_resolved or ws_resolved in root.parents or root in ws_resolved.parents):
                continue
        common = _common_git_dir(root)
        if common in described_commons:
            continue
        repo_key = hashlib.sha256(str(common).encode("utf-8")).hexdigest()[:10]
        marker = f"repo:{repo_key}"
        if _rule_already_fired(entries, "protocol.describe_repo", marker=marker):
            continue
        action = "block" if tool in _WRITE_REPO_TOOLS else "advise"
        return RuleFinding(
            rule_id="protocol.describe_repo",
            action=action,
            reason=(
                f"Repository `{root.name}` [{marker}] has not been described in this session yet. "
                "Call `describe_repo` with `workspace` and `repo_path` before ad-hoc exploration "
                "or edits. This notice triggers once per repository."
            ),
        )
    return None


# --- 3. protocol.cooperation_register ------------------------------------------


def eval_cooperation_register(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PostToolUse":
        return None
    command = _shell_command(event)
    if not command:
        return None
    if not (_COOP_WORKTREE_RE.search(command) or _GH_PR_CREATE_RE.search(command)):
        return None
    entries = _entries(ledger, event)
    if _ledger_has_tool(entries, {"cooperation_register"}):
        return None
    if _rule_already_fired(entries, "protocol.cooperation_register"):
        return None
    return RuleFinding(
        rule_id="protocol.cooperation_register",
        action="advise",
        reason=(
            "This session started worktree or PR work without calling `cooperation_register`. "
            "Register a bounded scope before touching shared branches, files, or external review quotas."
        ),
    )


# --- 4. protocol.claim_window --------------------------------------------------


def _strip_quotes_comments(command: str) -> str:
    no_quotes = _QUOTED_RE.sub(lambda m: " " * len(m.group(0)), command)
    return _COMMENT_RE.sub(lambda m: " " * len(m.group(0)), no_quotes)


def _program_of(tokens: list[str]) -> tuple[str, list[str]]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok) or tok in _WRAPPERS:
            idx += 1
            continue
        if tok in _ARG_WRAPPERS:
            idx += 1
            while idx < len(tokens) and (tokens[idx].startswith("-") or tokens[idx].isdigit()):
                idx += 1
            continue
        return os.path.basename(tok.lstrip("({")), tokens[idx + 1:]
    return "", []


def _sleep_seconds(rest: list[str]) -> int:
    for tok in rest:
        match = re.match(r"^(\d+)([smhd]?)$", tok)
        if not match:
            continue
        val, unit = int(match.group(1)), match.group(2)
        if unit in ("", "s"):
            return val
        if unit == "m":
            return val * 60
        if unit == "h":
            return val * 3600
        if unit == "d":
            return val * 86400
    return 0


def _command_waits_long(command: str) -> bool:
    blanked = _strip_quotes_comments(command)
    has_unbounded_loop = False
    has_sleep_in_loop = False
    for segment in _LONG_SEGMENTS_RE.split(blanked):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        prog, rest = _program_of(tokens)
        if prog in ("while", "until"):
            has_unbounded_loop = True
        elif prog == "sleep":
            secs = _sleep_seconds(rest)
            if secs >= 60:
                return True
            if has_unbounded_loop:
                has_sleep_in_loop = True
    return has_unbounded_loop and has_sleep_in_loop


def _command_looks_long_for_claim(command: str) -> bool:
    blanked = _strip_quotes_comments(command)
    for segment in _LONG_SEGMENTS_RE.split(blanked):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        prog, rest = _program_of(tokens)
        if not prog:
            continue
        if prog == "git":
            if any(t == "clone" for t in rest):
                return True
            continue
        if prog in ("while", "until") or "--watch" in rest:
            return True
        if prog == "gh" and "watch" in rest:
            return True
        if prog.startswith("python"):
            for first, second in zip(rest, rest[1:]):
                if first == "-m" and second in ("pytest", "unittest", "tox"):
                    return True
        if prog in _LONG_PROGRAMS:
            sub = _LONG_PROGRAMS[prog]
            if sub is None or any(t in sub for t in rest):
                return True
    return False


def _has_claim_window_bypass(command: str) -> bool:
    for token in command.split():
        if token == "CLAIM_WINDOW_OK=1":
            return True
        if _ENV_ASSIGN_RE.match(token):
            continue
        return False
    return False


def eval_claim_window(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    args = event.tool_input if isinstance(event.tool_input, dict) else {}
    if args.get("run_in_background") is True:
        return None
    command = _shell_command(event)
    if not command or len(command) > 40_000 or _has_claim_window_bypass(command):
        return None

    entries = _entries(ledger, event)
    # 1) Long foreground wait guard (once per exact command digest).
    if _command_waits_long(command):
        digest = hashlib.sha256(command.encode("utf-8")).hexdigest()[:12]
        marker = f"wait:{digest}"
        if not _rule_already_fired(entries, "protocol.claim_window", marker=marker):
            return RuleFinding(
                rule_id="protocol.claim_window",
                action="block",
                reason=(
                    f"Foreground wait guard [{marker}]: command sleeps 60s+ or loops with sleep. "
                    "Prefer background execution or event-driven waits; resend the identical "
                    "command or prefix `CLAIM_WINDOW_OK=1` if waiting in foreground is intentional."
                ),
            )

    # 2) Long command while session holds an active cooperation_apply window.
    last_coop = None
    for entry in entries:
        short = _short_mcp_tool(entry.get("tool_name"))
        if short == "cooperation_apply":
            last_coop = entry
    if last_coop is not None and _command_looks_long_for_claim(command):
        note_text = ((last_coop.get("note") or "") + " " + (last_coop.get("reason") or "")).lower()
        if "coop:release" not in note_text and "coop:handoff" not in note_text:
            return RuleFinding(
                rule_id="protocol.claim_window",
                action="advise",
                reason=(
                    "Cooperation claim window reminder: running a long build or test command "
                    "while holding an active claim can exceed the 120s heartbeat deadline and "
                    "cause `stale_generation`. Run tests before `acquire`, release first, or "
                    "prefix `CLAIM_WINDOW_OK=1` when no claim is open."
                ),
            )
    return None


# --- 5. protocol.pr_review_before_create ---------------------------------------


def eval_pr_review_before_create(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    command = _shell_command(event)
    if not command or "gh" not in command:
        return None
    bare = _QUOTED_RE.sub(" ", command.split("<<", 1)[0])
    if "--help" in bare or " -h" in bare or "--undo" in bare:
        return None
    if not _GH_PR_CREATE_RE.search(command):
        return None
    entries = _entries(ledger, event)
    if _ledger_has_tool(entries, {"run_flow"}):
        return None
    if _rule_already_fired(entries, "protocol.pr_review_before_create"):
        return None
    return RuleFinding(
        rule_id="protocol.pr_review_before_create",
        action="advise",
        reason=(
            "PR workflow check: call `list_flows` and `run_flow(flow=\"builtin:pr-review\", ...)` "
            "before creating or marking a pull request ready for review."
        ),
    )


# --- 6. protocol.workmap_discipline --------------------------------------------


def eval_workmap_discipline(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    short = _short_mcp_tool(event.tool_name, event.tool_input)
    if short != "workmap_update":
        return None
    entries = _entries(ledger, event)
    if _ledger_has_tool(entries, {"workmap_view"}):
        return None
    if _rule_already_fired(entries, "protocol.workmap_discipline"):
        return None
    return RuleFinding(
        rule_id="protocol.workmap_discipline",
        action="advise",
        reason=(
            "Work map discipline: call `workmap_view` before `workmap_update` in this session "
            "to confirm the current revision and node statuses before mutating the map."
        ),
    )


# --- 7. protocol.stop_turn_checks (with T5 turn_log_hook suppression) ----------


def _turn_log_hook_suppressed(event: HookEvent, entries: list[dict]) -> bool:
    """Suppress Stop turn-log checks whenever built-in ``turn_log_hook.py`` is active (T5)."""
    if event.turn_log_hook_active:
        return True
    if os.environ.get("AGENTS_TURN_LOG_HOOK") == "1":
        return True
    for text in (event.prompt, event.tool_output_summary):
        if isinstance(text, str) and any(marker in text for marker in _TURN_LOG_NOTICE_MARKERS):
            return True
    for entry in entries:
        combined = (entry.get("reason") or "") + " " + (entry.get("note") or "")
        if "turn_log_active" in combined or any(marker in combined for marker in _TURN_LOG_NOTICE_MARKERS):
            return True
    return False


def eval_stop_turn_checks(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "Stop":
        return None
    entries = _entries(ledger, event)
    if _turn_log_hook_suppressed(event, entries):
        return None
    # Only check sessions that actually activated an Agents-Core persona.
    if not _ledger_has_tool(entries, _PERSONA_ACTIVATORS):
        return None
    turn_entries = _current_turn_entries(entries, event.turn_id)
    if _ledger_has_tool(turn_entries, {"log_interaction"}):
        return None
    # Trigger at most once per turn so Stop never loops indefinitely.
    if _rule_already_fired(turn_entries, "protocol.stop_turn_checks"):
        return None
    return RuleFinding(
        rule_id="protocol.stop_turn_checks",
        action="block",
        reason=(
            "Turn logging check: an Agents-Core persona is active in this session, but no "
            "`log_interaction` call was observed for this turn. Call `log_interaction` with the "
            "complete answer, verbatim user query, retained `persona` descriptor, and exact "
            "footer before finishing."
        ),
    )


def default_protocol_rules() -> list[tuple[str, HookRule]]:
    return [
        ("protocol.persona_activation", eval_persona_activation),
        ("protocol.describe_repo", eval_describe_repo),
        ("protocol.cooperation_register", eval_cooperation_register),
        ("protocol.claim_window", eval_claim_window),
        ("protocol.pr_review_before_create", eval_pr_review_before_create),
        ("protocol.workmap_discipline", eval_workmap_discipline),
        ("protocol.stop_turn_checks", eval_stop_turn_checks),
    ]

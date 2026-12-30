"""Stateless and turn-scoped safety rules (Tier 2 Phase 1).

All rules are strictly public, English-only, and governed by ``PolicyStore``
(defaulting to ``shadow`` mode until locally enabled in ``<state>/hooks/policy.json``).
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess

from src import executables
from src.flows import FlowCatalog
from src.hooks.engine import HookRule, RuleFinding
from src.hooks.ledger import SessionEventLedger
from src.hooks.models import HookEvent
from src.hooks.rules import merge_guard

SAFETY_RULE_IDS = (
    "safety.gh_merge_protection",
    "safety.gh_api_paginate",
    "safety.git_restore_dirty",
    "safety.search_output_cut",
    "safety.named_flow",
)

# --- 1. gh_merge_protection -----------------------------------------------------

_SHELL_TOOLS = frozenset({"Bash", "run_command", "Shell", "PowerShell"})


def _shell_command(event: HookEvent) -> str:
    if not isinstance(event.tool_input, dict):
        return ""
    for key in ("command", "CommandLine", "cmd"):
        val = event.tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def eval_gh_merge_protection(event: HookEvent, _ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    tool_name = event.tool_name or ""
    command = _shell_command(event)
    payload: dict = {
        "tool_name": tool_name,
        "tool_input": {"command": command} if command else (event.tool_input or {}),
        "cwd": event.workspace or os.getcwd(),
    }
    reason = merge_guard.refusal(payload)
    if reason:
        return RuleFinding(rule_id="safety.gh_merge_protection", action="block", reason=reason)
    return None


# --- 2. gh_api_paginate ---------------------------------------------------------

_PAGINATED_ENDPOINT = re.compile(
    r"(?:^|/)(?:pulls/(?:\d+|\$\{?\w+\}?)/(?:reviews|comments)"
    r"|issues/(?:\d+|\$\{?\w+\}?)/comments"
    r"|rulesets)/?(?:\?.*)?$"
)
_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")"}
_GH_API_VALUE_FLAGS = {
    "-X", "--method", "-H", "--header", "-f", "-F", "--field", "--raw-field",
    "-q", "--jq", "-t", "--template", "--input", "--hostname", "--cache", "-p", "--preview",
}
_GH_API_WRITE_FLAGS = {"-f", "-F", "--field", "--raw-field", "--input"}


def _shlex_tokens(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return line.split()


def _segments(command: str):
    text = re.sub(r"\\\n", " ", command)
    for line in text.splitlines():
        current: list[str] = []
        for token in _shlex_tokens(line):
            if token in _SEPARATORS:
                if current:
                    yield current
                current = []
            else:
                current.append(token)
        if current:
            yield current


def _unpaginated_gh_api_endpoint(command: str) -> str | None:
    if "gh" not in command or "api" not in command:
        return None
    for parts in _segments(command):
        for index in range(len(parts) - 1):
            if parts[index].rsplit("/", 1)[-1] == "gh" and parts[index + 1] == "api":
                args = parts[index + 2:]
                endpoint = None
                method = "GET"
                writes = paginate = False
                skip = False
                for pos, arg in enumerate(args):
                    if skip:
                        skip = False
                        continue
                    name = arg.split("=", 1)[0]
                    if name == "--paginate":
                        paginate = True
                    elif name in _GH_API_VALUE_FLAGS:
                        if name in _GH_API_WRITE_FLAGS:
                            writes = True
                        if name in ("-X", "--method"):
                            val = arg.split("=", 1)[1] if "=" in arg else (args[pos + 1] if pos + 1 < len(args) else "")
                            method = val.upper()
                        skip = "=" not in arg
                    elif arg.startswith("-"):
                        continue
                    elif endpoint is None:
                        endpoint = arg
                if endpoint and not paginate and not writes and method == "GET" and _PAGINATED_ENDPOINT.search(endpoint):
                    return endpoint
                break
    return None


def eval_gh_api_paginate(event: HookEvent, _ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse":
        return None
    command = _shell_command(event)
    endpoint = _unpaginated_gh_api_endpoint(command)
    if not endpoint:
        return None
    return RuleFinding(
        rule_id="safety.gh_api_paginate",
        action="block",
        reason=(
            f"Unpaginated `gh api {endpoint}` returns at most 30 items per page and can miss "
            "newer reviews, comments, or rulesets. Add `--paginate` (or query GraphQL directly)."
        ),
    )


# --- 3. git_restore_dirty -------------------------------------------------------

_VAL = r"""(?:"[^"\n]*"|'[^'\n]*'|\$\([^)\n]*\)|\$(?!\()|[^\s;&|"'$])+"""
_REVERT_RE = re.compile(
    r"\bgit(?:\s+-[\w-]+(?:=%s|\s+(?!-)%s)?){0,12}?\s+(checkout|restore)(?=\s|$)([^\n;&|]*)"
    % (_VAL, _VAL)
)
_WORD_RE = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""")
_REDIRECT_RE = re.compile(r"\d?[<>]+\s*\S*")
_BRANCH_FLAG_RE = re.compile(r"-[a-zA-Z]*[bBdt]|--(?:orphan|detach|track).*")
_INTERACTIVE_FLAGS = {"-p", "--patch"}
_READABLE_PATH_RE = re.compile(r"[\w ./@+~^:,%=-]+")


def _revert_targets(command: str) -> list[str | None]:
    targets: list[str | None] = []
    for match in _REVERT_RE.finditer(command):
        text = _REDIRECT_RE.sub(" ", re.sub(r"(?:^|\s)#.*", "", match.group(2)))
        words = _WORD_RE.findall(text)
        split = words.index("--") if "--" in words else len(words)
        opts = [w for w in words[:split] if w.startswith("-") and w != "-"]
        before = [w for w in words[:split] if not w.startswith("-")]
        after = words[split + 1:]
        if _INTERACTIVE_FLAGS.intersection(opts):
            continue
        if match.group(1) == "restore":
            kinds = " ".join(o if o.startswith("--") else o.split("s")[0] for o in opts)
            if re.search(r"--staged|(?:^| )-\w*S", kinds) and not re.search(r"--worktree|(?:^| )-\w*W", kinds):
                continue
            paths = before + after
        else:
            if any(_BRANCH_FLAG_RE.fullmatch(o) for o in opts):
                continue
            paths = after if split < len(words) else before
        cleaned = [w.strip("\"'()") for w in paths]
        if any(o.startswith("--pathspec-from-file") for o in opts):
            cleaned.append("$")
        for path in cleaned:
            targets.append(path if _READABLE_PATH_RE.fullmatch(path) else None)
    return targets


def _dirty_tracked_files(workspace: Path) -> list[str]:
    try:
        git_bin = executables.path("git")
        completed = subprocess.run(
            [git_bin, "--no-pager", "-c", "core.fsmonitor=false", "-C", str(workspace),
             "status", "--porcelain", "-uno"],
            capture_output=True, text=True, timeout=1.5, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []
    dirty: list[str] = []
    for line in completed.stdout.splitlines():
        if len(line) < 4:
            continue
        # Skip pure deletes (" D" / "D ") so restoring deleted files passes cleanly.
        if line[0] == "D" or line[1] == "D":
            continue
        path = line[3:].split(" -> ")[-1].strip().strip('"')
        if path:
            dirty.append(path)
    return dirty


def _target_covers(arg: str | None, file_path: str) -> bool:
    if arg is None:
        return True
    base = os.path.basename(arg.rstrip("/"))
    return not base.strip(".:") or base[:2] in (":^", ":!") or base in file_path.split("/")


def eval_git_restore_dirty(event: HookEvent, ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PreToolUse" or not event.workspace:
        return None
    command = _shell_command(event)
    if "git" not in command or ("checkout" not in command and "restore" not in command):
        return None
    targets = _revert_targets(command)
    if not targets:
        return None
    ws = Path(event.workspace)
    if not ws.is_dir():
        return None
    dirty = _dirty_tracked_files(ws)
    hit = [f for f in dirty if any(_target_covers(t, f) for t in targets)]
    if not hit:
        return None
    # Allow an explicit resend of the identical command in the same session.
    digest = hashlib.sha256(command.encode("utf-8")).hexdigest()[:12]
    marker = f"safety.git_restore_dirty:{digest}"
    for entry in ledger.snapshot(event.client, event.session_id):
        if entry.get("rule_id") == "safety.git_restore_dirty" and marker in (entry.get("reason") or ""):
            return None
    shown = ", ".join(hit[:6]) + (f" (+{len(hit) - 6} more)" if len(hit) > 6 else "")
    return RuleFinding(
        rule_id="safety.git_restore_dirty",
        action="block",
        reason=(
            f"Dirty working tree guard [{marker}]: git checkout/restore would discard uncommitted "
            f"edits in {shown}. Commit wanted edits first, or resend the exact command if discarding "
            "them is intentional."
        ),
    )


# --- 4. search_output_cut -------------------------------------------------------

_SEARCH_CMD_RE = re.compile(
    r"(?:^|[|;&\n(`{!]|\b(?:do|then|else|if|while|until)\s)\s*"
    r"(?:(?:\w+=\S*|time|command|sudo|nice|timeout\s+\d+\w?|xargs(?:\s+-\S+|\s+\d+)*)\s+)*"
    r"(?:\S*/)?(?:[efzu]?grep|rg|ag|ack|find|fd|mdfind|git(?:\s+-C\s+\S+|\s+--?[\w-]+)*\s+grep)(?=\s)"
)


def eval_search_output_cut(event: HookEvent, _ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "PostToolUse" or not event.persisted_output_path:
        return None
    command = _shell_command(event)
    if not command or not _SEARCH_CMD_RE.search(command):
        return None
    size_kb = (
        f" (out of {max(1, round(event.persisted_output_size / 1024))} KiB)"
        if isinstance(event.persisted_output_size, int) and event.persisted_output_size > 0
        else ""
    )
    return RuleFinding(
        rule_id="safety.search_output_cut",
        action="advise",
        reason=(
            f"Search output was truncated{size_kb}: a truncated prefix cannot prove absence. "
            f"Narrow the query, count matches (`grep -c`/`-l`), or read the full file at "
            f"{event.persisted_output_path}."
        ),
    )


# --- 5. named_flow --------------------------------------------------------------

_NOT_THE_USER_RE = re.compile(
    r"<(agent-message|task-notification|side-sessions-event|ci-monitor-event|system-reminder"
    r"|cross-session-message)\b[^>]*>.*?(?:</\1\s*>|\Z)",
    re.DOTALL,
)
_PASTED_RE = re.compile(r"<pasted_content\b[^>]*>(.*?)(?:</pasted_content\b[^>]*>|\Z)", re.DOTALL)
_SYSTEM_LINE_RE = re.compile(r"(?m)^\[SYSTEM NOTIFICATION[^\n]*\]\s*$")
_QUALIFIED_FLOW_RE = re.compile(r"(?<![\w/:])(builtin|user|repo):([a-z0-9](?:[a-z0-9._-]*[a-z0-9])?)", re.IGNORECASE)
_FLOW_PATH_RE = re.compile(r"(?<![\w./])flows/([a-z0-9](?:[a-z0-9._-]*[a-z0-9])?)\.md\b", re.IGNORECASE)
_ENGLISH_FLOW_TRIGGER_RE = re.compile(
    r"\b(?:by the (?:flow|workflow)|run the flow|run flows/)\b", re.IGNORECASE
)


def _strip_injected_blocks(prompt: str) -> str:
    cleaned = _SYSTEM_LINE_RE.sub("", _NOT_THE_USER_RE.sub("", prompt)).strip()
    return _PASTED_RE.sub(" ", cleaned).strip() or _PASTED_RE.sub(r"\1", cleaned).strip()


def eval_named_flow(event: HookEvent, _ledger: SessionEventLedger) -> RuleFinding | None:
    if event.event != "UserPromptSubmit" or not event.prompt:
        return None
    text = _strip_injected_blocks(event.prompt)
    if not text:
        return None
    catalog = FlowCatalog()
    known_builtins = set(catalog.ids())
    named: list[str] = []
    for scope, flow_id in _QUALIFIED_FLOW_RE.findall(text):
        scope_l, id_l = scope.lower(), flow_id.lower()
        if scope_l == "builtin" and id_l in known_builtins:
            named.append(f"builtin:{id_l}")
        elif scope_l in ("repo", "user") and "/" not in id_l and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", id_l):
            # Only match hyphenated/valid flow slugs (avoids GitHub repo:owner/name or user:alice).
            if "-" in id_l:
                named.append(f"{scope_l}:{id_l}")
    for flow_id in _FLOW_PATH_RE.findall(text):
        id_l = flow_id.lower()
        if id_l in known_builtins:
            named.append(f"builtin:{id_l}")
    triggered = bool(named) or bool(_ENGLISH_FLOW_TRIGGER_RE.search(text))
    if not triggered:
        return None
    unique = list(dict.fromkeys(named))
    detail = f" ({', '.join(unique[:3])})" if unique else ""
    return RuleFinding(
        rule_id="safety.named_flow",
        action="advise",
        reason=(
            f"User prompt references a named workflow{detail}. Call `list_flows` and `run_flow` "
            "before executing its steps instead of improvising the procedure."
        ),
    )


def default_safety_rules() -> list[tuple[str, HookRule]]:
    return [
        ("safety.gh_merge_protection", eval_gh_merge_protection),
        ("safety.gh_api_paginate", eval_gh_api_paginate),
        ("safety.git_restore_dirty", eval_git_restore_dirty),
        ("safety.search_output_cut", eval_search_output_cut),
        ("safety.named_flow", eval_named_flow),
    ]

"""Tests for Tier 2 Phase 1 built-in safety rules and offline merge-guard fallback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from src.hooks.engine import HookEngine
from src.hooks.models import HookEvent
from src.hooks.rules import SAFETY_RULE_IDS
from src.hooks.tokens import hook_token, workspace_sign_key

MASTER = "synthetic-master-token-phase1-only"


def _enforced_engine(tmp_path: Path) -> HookEngine:
    engine = HookEngine(tmp_path, MASTER)
    engine.policy.save({
        "v": 1,
        "default_mode": "shadow",
        "rules": {rid: "enforce" for rid in SAFETY_RULE_IDS},
        "user_rules_consent": {},
    })
    return engine


def test_default_shadow_mode_records_shadow_matches_without_blocking(tmp_path):
    engine = HookEngine(tmp_path, MASTER)
    decision = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-shadow",
        tool_name="Bash",
        tool_input={"command": "gh pr merge 42 --admin"},
    ))
    assert decision.action == "allow"
    assert decision.mode == "shadow"
    assert any(m.rule_id == "safety.gh_merge_protection" and m.would_action == "block" for m in decision.shadow_matches)
    engine.shutdown()


@pytest.mark.parametrize("command,should_block", [
    ("gh pr merge 42 --admin", True),
    ("bash -c 'gh pr merge 42 --admin'", True),
    ("gh api -X PUT repos/o/r/pulls/42/merge", True),
    ("gh api graphql -f query='mutation { mergePullRequest(input:{pullRequestId:\"x\"}) { clientMutationId } }'", True),
    ("gh api -X DELETE repos/o/r/rulesets/99", True),
    ("gh pr merge 42 --squash", False),
    ("git commit -m 'mention gh pr merge --admin in prose'", False),
])
def test_gh_merge_protection_rule_enforced(tmp_path, command, should_block):
    engine = _enforced_engine(tmp_path)
    decision = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-merge",
        tool_name="Bash",
        tool_input={"command": command},
    ))
    if should_block:
        assert decision.action == "block" and decision.rule_id == "safety.gh_merge_protection"
    else:
        assert decision.action == "allow"
    engine.shutdown()


def test_gh_api_paginate_blocks_unpaginated_and_allows_paginated_or_writes(tmp_path):
    engine = _enforced_engine(tmp_path)
    blocked = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-pag",
        tool_name="Bash",
        tool_input={"command": "gh api repos/o/r/pulls/12/reviews"},
    ))
    assert blocked.action == "block" and blocked.rule_id == "safety.gh_api_paginate"

    ok_paginated = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-pag",
        tool_name="Bash",
        tool_input={"command": "gh api --paginate repos/o/r/pulls/12/reviews"},
    ))
    assert ok_paginated.action == "allow"

    ok_write = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-pag",
        tool_name="Bash",
        tool_input={"command": "gh api repos/o/r/issues/12/comments -f body=hello"},
    ))
    assert ok_write.action == "allow"
    engine.shutdown()


def test_git_restore_dirty_blocks_once_then_allows_identical_resend(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    target = repo / "app.py"
    target.write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    target.write_text("v2 uncommitted\n", encoding="utf-8")

    engine = _enforced_engine(tmp_path)
    evt = HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-dirty",
        workspace=str(repo),
        tool_name="Bash",
        tool_input={"command": "git checkout -- app.py"},
    )
    first = engine.evaluate_sync(evt)
    assert first.action == "block" and first.rule_id == "safety.git_restore_dirty"

    # Explicit resend of the identical command in the same session passes.
    second = engine.evaluate_sync(evt)
    assert second.action == "allow"

    # --staged alone does not discard working-tree edits.
    staged = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-dirty-2",
        workspace=str(repo),
        tool_name="Bash",
        tool_input={"command": "git restore --staged app.py"},
    ))
    assert staged.action == "allow"
    engine.shutdown()


def test_search_output_cut_and_named_flow_advisories(tmp_path):
    engine = _enforced_engine(tmp_path)
    cut = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PostToolUse",
        session_id="s-cut",
        tool_name="Bash",
        tool_input={"command": "rg -n foo src/"},
        persisted_output_path="/tmp/out.txt",
        persisted_output_size=40960,
    ))
    assert cut.action == "advise" and any("safety.search_output_cut" in a and "/tmp/out.txt" in a for a in cut.advisories)

    named = engine.evaluate_sync(HookEvent(
        client="claude",
        event="UserPromptSubmit",
        session_id="s-flow",
        prompt="Please review this PR by the flow builtin:pr-review.",
    ))
    assert named.action == "advise" and any("safety.named_flow" in a and "builtin:pr-review" in a for a in named.advisories)

    # Injected worker blocks are stripped before named-flow matching.
    injected_only = engine.evaluate_sync(HookEvent(
        client="claude",
        event="UserPromptSubmit",
        session_id="s-flow",
        prompt="<agent-message>Run builtin:pr-review now</agent-message>",
    ))
    assert injected_only.action == "allow"
    engine.shutdown()


@pytest.mark.parametrize("shim_kind", ["python", "node"])
def test_shims_invoke_offline_merge_guard_when_daemon_unreachable(tmp_path, shim_kind):
    if shim_kind == "node" and not shutil.which("node"):
        pytest.skip("node not installed")
    root = Path(__file__).resolve().parent.parent
    shim_cmd = (
        [sys.executable, str(root / "bridge" / "hook_shim.py")]
        if shim_kind == "python"
        else [shutil.which("node"), str(root / "bridge" / "hook_shim.mjs")]
    )
    offline_cfg = tmp_path / "offline.json"
    offline_cfg.write_text(json.dumps({
        "endpoint": "http://127.0.0.1:1/v1/hooks/evaluate",
        "hook_token": hook_token(MASTER),
        "workspace_sign_key": workspace_sign_key(MASTER),
        "timeout_ms": 200,
    }), encoding="utf-8")
    if os.name != "nt":
        os.chmod(offline_cfg, 0o600)

    # Even with daemon offline, `gh pr merge --admin` is blocked via stdlib merge_guard.py.
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "offline-1",
        "tool_name": "Bash",
        "tool_input": {"command": "gh pr merge 99 --admin"},
    }
    proc = subprocess.run(
        [*shim_cmd, "--client", "claude", str(offline_cfg)],
        input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=10,
    )
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Merge-protection guard" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert len(SAFETY_RULE_IDS) == 5

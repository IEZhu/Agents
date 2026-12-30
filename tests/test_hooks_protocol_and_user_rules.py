"""Tests for Tier 2 Phase 2–3: stateful protocol rules, Stop suppression,
consented user rules, and unified hook shim installer (#928, #579).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import stat
import subprocess

import pytest

from src.hooks.engine import HookEngine
from src.hooks.install import (
    _decode_command,
    format_shim_command,
    install_hook_shim,
    owns_shim_handler,
    resolve_shim_runtime,
    uninstall_hook_shim,
    write_shim_config,
)
from src.hooks.models import HookEvent
from src.hooks.policy import PolicyStore
from src.hooks.rules import PROTOCOL_RULE_IDS
from src.hooks.tokens import hook_token, workspace_sign_key
from src.hooks.user_rules import (
    UserRulesError,
    approve_user_rules,
    load_consented_user_rules,
    validate_linear_regex,
)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


def _enforced_protocol_engine(tmp_path: Path, *, user_rules_path: Path | None = None) -> HookEngine:
    master = secrets.token_hex(24)
    engine = HookEngine(tmp_path / "state", master, user_rules_path=user_rules_path)
    policy = engine.policy.load()
    policy["rules"] = {rid: "enforce" for rid in PROTOCOL_RULE_IDS}
    engine.policy.save(policy)
    return engine


def test_protocol_rules_default_to_shadow_mode(tmp_path: Path):
    engine = HookEngine(tmp_path / "state", secrets.token_hex(24))
    decision = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-shadow",
        tool_name="Bash",
        tool_input={"command": "echo hi"},
    ))
    assert decision.action == "allow"
    assert any(m.rule_id == "protocol.persona_activation" for m in decision.shadow_matches)


def test_persona_activation_gates_once_and_passes_after_activation(tmp_path: Path):
    engine = _enforced_protocol_engine(tmp_path)

    # First work call without activation blocks once.
    first = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-act-1",
        tool_name="Bash",
        tool_input={"command": "ls"},
    ))
    assert first.action == "block" and first.rule_id == "protocol.persona_activation"

    # Second call in same session passes (one-per-session non-wedging gate).
    second = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-act-1",
        tool_name="Bash",
        tool_input={"command": "ls"},
    ))
    assert second.action == "allow"

    # Separate session with recorded route_and_load passes immediately.
    engine.ledger.record_mcp_tool(client="claude", session_id="s-act-2", tool_name="route_and_load")
    activated = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-act-2",
        tool_name="Bash",
        tool_input={"command": "ls"},
    ))
    assert activated.action == "allow"

    # Thread-status helper is exempt before activation.
    helper = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-act-3",
        tool_name="Bash",
        tool_input={"command": "python3 thread_status.py --set-status working"},
    ))
    assert helper.action == "allow"


def test_describe_repo_shares_commondir_across_worktrees_and_isolates_sessions(tmp_path: Path):
    repo = tmp_path / "demo-repo"
    _init_git_repo(repo)
    worktree = tmp_path / "demo-wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/x", str(worktree)], cwd=repo, check=True)

    engine = _enforced_protocol_engine(tmp_path)
    for sid in ("s-a", "s-b"):
        engine.ledger.record_mcp_tool(client="claude", session_id=sid, tool_name="route_and_load")

    # Session A edits before describe_repo -> blocked once.
    blocked = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-a",
        workspace=str(repo),
        tool_name="Edit",
        tool_input={"file_path": str(repo / "README.md")},
    ))
    assert blocked.action == "block" and blocked.rule_id == "protocol.describe_repo"

    # Session A calls describe_repo in main checkout -> worktree shares commondir, passes!
    engine.ledger.record_mcp_tool(
        client="claude", session_id="s-a", tool_name="describe_repo", workspace=str(repo)
    )
    wt_edit = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-a",
        workspace=str(worktree),
        tool_name="Edit",
        tool_input={"file_path": str(worktree / "README.md")},
    ))
    assert wt_edit.action == "allow"

    # Session B in the same repo is isolated and still receives an advisory on Read.
    read_b = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-b",
        workspace=str(repo),
        tool_name="Read",
        tool_input={"file_path": str(repo / "README.md")},
    ))
    assert read_b.action == "advise" and any("protocol.describe_repo" in a for a in read_b.advisories)


def test_cooperation_register_claim_window_pr_review_and_workmap_rules(tmp_path: Path):
    engine = _enforced_protocol_engine(tmp_path)
    engine.ledger.record_mcp_tool(client="claude", session_id="s-proto", tool_name="route_and_load")

    # cooperation_register advisory on git worktree add
    wt_post = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PostToolUse",
        session_id="s-proto",
        tool_name="Bash",
        tool_input={"command": "git worktree add -b agent/demo .worktrees/demo origin/dev"},
    ))
    assert wt_post.action == "advise" and any("protocol.cooperation_register" in a for a in wt_post.advisories)

    # pr_review_before_create advisory on gh pr create
    pr_pre = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-proto",
        tool_name="Bash",
        tool_input={"command": "gh pr create --base dev --title demo --body ok"},
    ))
    assert pr_pre.action == "advise" and any("protocol.pr_review_before_create" in a for a in pr_pre.advisories)

    # workmap_discipline advisory before workmap_view
    wm_pre = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-proto",
        tool_name="mcp__Agents-Core__workmap_update",
        tool_input={"map_id": "m1"},
    ))
    assert wm_pre.action == "advise" and any("protocol.workmap_discipline" in a for a in wm_pre.advisories)

    # claim_window foreground wait blocks once, passes on identical resend
    sleep_evt = HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-proto",
        tool_name="Bash",
        tool_input={"command": "sleep 90"},
    )
    first_sleep = engine.evaluate_sync(sleep_evt)
    assert first_sleep.action == "block" and first_sleep.rule_id == "protocol.claim_window"
    assert engine.evaluate_sync(sleep_evt).action == "allow"

    # claim_window advises on pytest after cooperation_apply(acquire) and clears after release
    engine.evaluate_sync(HookEvent(
        client="claude",
        event="PostToolUse",
        session_id="s-proto",
        tool_name="mcp__Agents-Core__cooperation_apply",
        tool_input={"request": {"action": {"kind": "acquire"}}},
    ))
    long_run = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-proto",
        tool_name="Bash",
        tool_input={"command": "pytest -q tests/"},
    ))
    assert long_run.action == "advise" and any("protocol.claim_window" in a for a in long_run.advisories)

    # CLAIM_WINDOW_OK=1 bypasses cleanly
    bypassed = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-proto",
        tool_name="Bash",
        tool_input={"command": "CLAIM_WINDOW_OK=1 pytest -q tests/"},
    ))
    assert bypassed.action == "allow"

    # After release, pytest no longer triggers claim window advisory.
    engine.evaluate_sync(HookEvent(
        client="claude",
        event="PostToolUse",
        session_id="s-proto",
        tool_name="mcp__Agents-Core__cooperation_apply",
        tool_input={"request": {"action": {"kind": "release"}}},
    ))
    after_release = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-proto",
        tool_name="Bash",
        tool_input={"command": "pytest -q tests/"},
    ))
    assert after_release.action == "allow"


def test_stop_turn_checks_and_turn_log_hook_suppression(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AGENTS_TURN_LOG_HOOK", raising=False)
    engine = _enforced_protocol_engine(tmp_path)

    # Session without persona activation -> Stop stays silent.
    assert engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-no-persona", turn_id="t1"
    )).action == "allow"

    # Session with persona activation and no log_interaction -> blocks once on Stop.
    engine.ledger.record_mcp_tool(client="claude", session_id="s-log", tool_name="route_and_load")
    blocked = engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-log", turn_id="t1"
    ))
    assert blocked.action == "block" and blocked.rule_id == "protocol.stop_turn_checks"
    # Second Stop for the same turn passes (never loops).
    assert engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-log", turn_id="t1"
    )).action == "allow"

    # Turn with log_interaction -> passes cleanly.
    engine.evaluate_sync(HookEvent(
        client="claude", event="UserPromptSubmit", session_id="s-log", turn_id="t2", prompt="next"
    ))
    engine.ledger.record_mcp_tool(client="claude", session_id="s-log", tool_name="log_interaction")
    assert engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-log", turn_id="t2"
    )).action == "allow"

    # T5 Suppression #1: turn_log_hook_active=True on Stop event.
    engine.ledger.record_mcp_tool(client="claude", session_id="s-sup1", tool_name="route_and_load")
    assert engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-sup1", turn_id="t1", turn_log_hook_active=True
    )).action == "allow"

    # T5 Suppression #2: AGENTS_TURN_LOG_HOOK=1 env var.
    monkeypatch.setenv("AGENTS_TURN_LOG_HOOK", "1")
    engine.ledger.record_mcp_tool(client="claude", session_id="s-sup2", tool_name="route_and_load")
    assert engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-sup2", turn_id="t1"
    )).action == "allow"
    monkeypatch.delenv("AGENTS_TURN_LOG_HOOK", raising=False)

    # T5 Suppression #3: UserPromptSubmit carried the turn-log notice earlier in the session.
    engine.ledger.record_mcp_tool(client="claude", session_id="s-sup3", tool_name="route_and_load")
    engine.evaluate_sync(HookEvent(
        client="claude",
        event="UserPromptSubmit",
        session_id="s-sup3",
        turn_id="t1",
        prompt="Note: this client's Stop hook logs each turn.",
    ))
    assert engine.evaluate_sync(HookEvent(
        client="claude", event="Stop", session_id="s-sup3", turn_id="t1"
    )).action == "allow"


def test_user_rules_sha256_consent_and_linear_regex_validation(tmp_path: Path):
    rules_file = tmp_path / "rules.yaml"
    rules_file.write_text(
        "version: 1\n"
        "rules:\n"
        "  - id: user.no_force_push\n"
        "    event: PreToolUse\n"
        "    tool_names: [Bash]\n"
        "    match_field: command\n"
        "    pattern: 'git\\s+push\\s+--force\\b'\n"
        "    action: block\n"
        "    reason: 'Avoid bare --force; use --force-with-lease.'\n",
        encoding="utf-8",
    )

    store = PolicyStore(tmp_path / "state")
    # T3: Unconsented file MUST NOT load or execute.
    unconsented = load_consented_user_rules(store, rules_file)
    assert unconsented.status == "unconsented" and not unconsented.rules

    engine = HookEngine(tmp_path / "state", secrets.token_hex(24), rules=[], user_rules_path=rules_file)
    pol = engine.policy.load()
    pol["rules"]["user.no_force_push"] = "enforce"
    engine.policy.save(pol)
    before = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-u",
        tool_name="Bash",
        tool_input={"command": "git push --force origin main"},
    ))
    assert before.action == "allow"

    # Approve exact SHA-256 -> rule executes immediately.
    approved = approve_user_rules(store, rules_file)
    assert approved["status"] == "approved" and approved["rule_ids"] == ["user.no_force_push"]
    after = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-u",
        tool_name="Bash",
        tool_input={"command": "git push --force origin main"},
    ))
    assert after.action == "block" and after.rule_id == "user.no_force_push"

    # Any 1-byte modification invalidates SHA-256 consent immediately (synced edit protection).
    rules_file.write_text(rules_file.read_text(encoding="utf-8") + "\n# synced edit\n", encoding="utf-8")
    modified = engine.evaluate_sync(HookEvent(
        client="claude",
        event="PreToolUse",
        session_id="s-u",
        tool_name="Bash",
        tool_input={"command": "git push --force origin main"},
    ))
    assert modified.action == "allow"


@pytest.mark.parametrize("bad_pattern", [
    "(a+)+$",
    "(.*)*foo",
    "([a-z]+){2,10}",
    r"(foo)\1",
    "(?=foo)bar",
    "a.*b.*c",
    "x" * 300,
])
def test_user_rules_reject_nonlinear_regex(bad_pattern: str):
    with pytest.raises(UserRulesError):
        validate_linear_regex(bad_pattern)


def test_user_rules_reject_non_user_namespace_and_mutation_keys(tmp_path: Path):
    store = PolicyStore(tmp_path / "state")
    bad_ns = tmp_path / "bad_ns.yaml"
    bad_ns.write_text(
        "version: 1\nrules:\n  - id: safety.override\n    event: PreToolUse\n"
        "    match_field: command\n    pattern: foo\n    action: advise\n    reason: hi\n",
        encoding="utf-8",
    )
    with pytest.raises(UserRulesError, match="user\\."):
        approve_user_rules(store, bad_ns)

    bad_key = tmp_path / "bad_key.yaml"
    bad_key.write_text(
        "version: 1\nrules:\n  - id: user.patch\n    event: PreToolUse\n"
        "    match_field: command\n    pattern: foo\n    action: advise\n    reason: hi\n"
        "    tool_input_patch: {command: safe}\n",
        encoding="utf-8",
    )
    with pytest.raises(UserRulesError, match="forbidden keys"):
        approve_user_rules(store, bad_key)


def test_shim_installer_uses_derived_tokens_non_venv_runtime_and_preserves_user_hooks(tmp_path: Path):
    install_root = Path(__file__).resolve().parent.parent
    state_dir = tmp_path / "state"
    master = secrets.token_hex(24)

    # Runtime selection prefers an interpreter outside install_root/.venv (T4).
    chosen = resolve_shim_runtime("auto", install_root=install_root)
    assert chosen["isolated_from_venv"] is True
    assert Path(chosen["shim"]).is_file()

    # Private config contains only derived tokens, never master_token.
    priv = write_shim_config(state_dir, "claude", master, port=8765)
    priv_text = priv.read_text(encoding="utf-8")
    assert master not in priv_text
    parsed_priv = json.loads(priv_text)
    assert parsed_priv["hook_token"] == hook_token(master)
    assert parsed_priv["workspace_sign_key"] == workspace_sign_key(master)
    if os.name != "nt":
        assert stat.S_IMODE(priv.stat().st_mode) == 0o600

    # Pre-existing user hook in client config must survive install and uninstall.
    claude_cfg = tmp_path / "settings.json"
    claude_cfg.write_text(json.dumps({
        "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-me"}]}]
        }
    }), encoding="utf-8")

    res1 = install_hook_shim(
        "claude",
        state_dir=state_dir,
        master_token=master,
        install_root=install_root,
        config_path=claude_cfg,
    )
    assert res1["changed"] is True
    assert res1["isolated_from_venv"] is True
    # No script copied into tmp_path — config points directly to install_root/bridge/hook_shim.*
    cfg_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
    pre_entries = cfg_data["hooks"]["PreToolUse"]
    assert len(pre_entries) == 2
    assert pre_entries[0]["hooks"][0]["command"] == "echo keep-me"
    installed_handler = pre_entries[1]["hooks"][0]
    assert owns_shim_handler(installed_handler, "claude")
    decoded_parts = _decode_command(installed_handler["command"])
    assert decoded_parts is not None and "hook_shim." in decoded_parts[1]
    assert str(install_root / "bridge") in decoded_parts[1]

    # Verify Windows PowerShell EncodedCommand round-trip regardless of host OS.
    win_cmd = format_shim_command(
        "C:\\Python311\\python.exe", install_root / "bridge" / "hook_shim.py", "claude", priv, windows=True
    )
    assert win_cmd.startswith("powershell.exe -NoProfile -NonInteractive -EncodedCommand ")
    assert owns_shim_handler({"type": "command", "command": win_cmd}, "claude")

    # Idempotent second install makes no changes.
    res2 = install_hook_shim(
        "claude",
        state_dir=state_dir,
        master_token=master,
        install_root=install_root,
        config_path=claude_cfg,
    )
    assert res2["changed"] is False

    # Antigravity install uses flat handler list without nested matcher groups.
    agy_cfg = tmp_path / "agy_hooks.json"
    res_agy = install_hook_shim(
        "antigravity",
        state_dir=state_dir,
        master_token=master,
        install_root=install_root,
        config_path=agy_cfg,
    )
    assert res_agy["changed"] is True
    agy_data = json.loads(agy_cfg.read_text(encoding="utf-8"))
    assert "PreToolUse" in agy_data["hooks"] and "PreInvocation" in agy_data["hooks"]
    assert agy_data["hooks"]["PreToolUse"][0]["type"] == "command"

    # Uninstall removes only Agents-Core shim entries and preserves user's hook.
    un = uninstall_hook_shim("claude", state_dir=state_dir, config_path=claude_cfg)
    assert un["changed"] is True and un["removed_private_config"] is True
    after_un = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert after_un["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-me"}]}
    ]
    assert not priv.exists()

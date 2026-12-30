"""End-to-end tests for Tier 2 Phase 0 centralized hook platform."""
from __future__ import annotations

import asyncio
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import httpx
import pytest

from src.daemon import autoupdate, client_dirs, control
from src.daemon.app import Service
from src.daemon.rotation import _replace_derived_hook_tokens, rotate_token
from src.daemon.state import StateFileError
from src.hooks.engine import HookEngine, RuleFinding, strip_session_tag
from src.hooks.ledger import SessionEventLedger
from src.hooks.models import HookEvent
from src.hooks.policy import PolicyStore
from src.hooks.tokens import (
    hook_token,
    sign_session,
    sign_workspace,
    verify_session_signature,
    verify_workspace_signature,
    workspace_sign_key,
)
from src import stdio_workspace

MASTER = "synthetic-master-token-phase0-only"


def _make_service(tmp_path: Path) -> Service:
    """Create a Service without launching real embedding warmups."""
    return Service(tmp_path, MASTER, port=18765)


def test_derived_tokens_are_domain_separated_and_verify_dual_secrets():
    ht = hook_token(MASTER)
    wsk = workspace_sign_key(MASTER)
    assert len(ht) == 64 and len(wsk) == 64
    assert ht != wsk and ht != MASTER and wsk != MASTER

    ws = "/tmp/example-project"
    sig_derived = sign_workspace(wsk, ws)
    sig_legacy = sign_workspace(MASTER, ws)
    assert verify_workspace_signature(MASTER, ws, sig_derived) is True
    assert verify_workspace_signature(MASTER, ws, sig_legacy) is True
    assert verify_workspace_signature(MASTER, ws, "0" * 64) is False

    s_sig = sign_session(wsk, "claude", "sess-42")
    assert verify_session_signature(MASTER, "claude", "sess-42", s_sig) is True
    assert verify_session_signature(MASTER, "claude", "sess-99", s_sig) is False


@pytest.mark.asyncio
async def test_hook_endpoint_least_privilege_and_available_while_starting(tmp_path):
    svc = _make_service(tmp_path)
    assert svc.state == "starting"
    scoped = hook_token(MASTER)

    def block_danger(event: HookEvent, _ledger: SessionEventLedger):
        if event.tool_name == "Bash" and (event.tool_input or {}).get("command") == "rm -rf /":
            return RuleFinding(rule_id="safety.demo", action="block", reason="Dangerous command blocked.")
        return None

    svc.hooks.register_rule("safety.demo", block_danger)
    svc.hooks.policy.save({
        "v": 1,
        "default_mode": "shadow",
        "rules": {"safety.demo": "enforce"},
        "user_rules_consent": {},
    })

    transport = httpx.ASGITransport(app=svc)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # 1. Scoped hook_token is REJECTED on /health, /mcp, /workspaces, /admin/drain.
        for method, path in (("GET", "/health"), ("POST", "/mcp"), ("POST", "/workspaces"), ("POST", "/admin/drain")):
            denied = await client.request(method, path, headers={"Authorization": f"Bearer {scoped}"})
            assert denied.status_code == 401, (method, path, denied.status_code)

        # 2. POST /v1/hooks/evaluate works BEFORE state == "ready" (while starting).
        payload = {
            "protocol": "agents-core/hook/1",
            "client": "claude",
            "event": "PreToolUse",
            "session_id": "sess-1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        }
        resp = await client.post(
            "/v1/hooks/evaluate",
            headers={"Authorization": f"Bearer {scoped}"},
            json=payload,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "block" and body["rule_id"] == "safety.demo"

        # 3. Draining state rejects hook evaluation with 503.
        svc.state = "draining"
        svc.hooks.begin_drain()
        draining = await client.post(
            "/v1/hooks/evaluate",
            headers={"Authorization": f"Bearer {scoped}"},
            json=payload,
        )
        assert draining.status_code == 503
    svc.hooks.shutdown()


def test_hook_inflight_blocks_drain_and_autoupdate_precheck(tmp_path, monkeypatch):
    # Controller._drain waits while hook_inflight > 0 and exits once 0.
    statuses = iter([
        {"inflight": 0, "hook_inflight": 2, "io_pending": 0, "streams": 0, "local_inference_pending": 0},
        {"inflight": 0, "hook_inflight": 0, "io_pending": 0, "streams": 0, "local_inference_pending": 0},
    ])
    calls = []

    class FakeController:
        directory = tmp_path

        def request(self, path="/health", method="GET"):
            calls.append((method, path))
            if path == "/admin/drain":
                return {}
            return next(statuses)

        def status(self):
            return {"state": "ready", "inflight": 0, "hook_inflight": 1, "io_pending": 0,
                    "local_inference_pending": 0, "idle_seconds": 999, "pid": os.getpid()}

    ctrl = FakeController()
    control.Controller._drain(ctrl, timeout=5)
    assert ("POST", "/admin/drain") in calls
    assert calls.count(("GET", "/health")) == 2

    # autoupdate._precheck defers when hook_inflight > 0.
    monkeypatch.setattr(autoupdate, "_enabled_on_disk", lambda _c: True)
    monkeypatch.setattr(autoupdate, "settings", lambda _c: {"idle_seconds": 60, "enabled": True})
    res = autoupdate._precheck(ctrl)
    assert res == {"state": "deferred", "reason": "service is busy"}


def test_policy_store_modes_consent_and_symlink_refusal(tmp_path):
    store = PolicyStore(tmp_path)
    # Default policy when absent is shadow.
    assert store.load()["default_mode"] == "shadow"
    assert store.mode_for("any.rule") == "shadow"

    digest = "a" * 64
    store.save({
        "v": 1,
        "default_mode": "shadow",
        "rules": {"safety.merge": "enforce", "noisy.rule": "off"},
        "user_rules_consent": {digest: {"path": "rules.yaml", "approved_at": "2026-12-28T00:00:00Z"}},
    })
    assert store.mode_for("safety.merge") == "enforce"
    assert store.mode_for("noisy.rule") == "off"
    assert store.is_user_rules_consented(digest) is True
    assert store.is_user_rules_consented("b" * 64) is False

    # Symlink policy.json is refused.
    if hasattr(os, "symlink"):
        target = tmp_path / "outside.json"
        target.write_text('{"v": 1, "default_mode": "off", "rules": {}}', encoding="utf-8")
        store.path.unlink()
        os.symlink(target, store.path)
        with pytest.raises(StateFileError):
            store.load()


def test_rotation_updates_derived_hook_credentials():
    old_master = "old-master-token-value"
    new_master = "new-master-token-value"
    hook_cfg = json.dumps({
        "endpoint": "http://127.0.0.1:8765/v1/hooks/evaluate",
        "hook_token": hook_token(old_master),
        "workspace_sign_key": workspace_sign_key(old_master),
        "client": "claude",
    })
    rotated = json.loads(_replace_derived_hook_tokens(hook_cfg, old_master, new_master))
    assert rotated["hook_token"] == hook_token(new_master)
    assert rotated["workspace_sign_key"] == workspace_sign_key(new_master)


def test_session_ledger_isolation_turn_reset_and_secret_redaction():
    ledger = SessionEventLedger()
    fake_tok = "ghp_" + "A" * 36
    ledger.record_hook(
        client="claude", session_id="s1", event="PreToolUse", turn_id="t1",
        tool_name="Bash", action="block", rule_id="r1", reason=f"leaked {fake_tok} here",
    )
    ledger.record_mcp_tool(client="claude", session_id="s2", tool_name="describe_repo", workspace="/repo")

    s1_events = ledger.snapshot("claude", "s1")
    s2_events = ledger.snapshot("claude", "s2")
    assert len(s1_events) == 1 and len(s2_events) == 1
    assert fake_tok not in (s1_events[0]["reason"] or "")

    # Antigravity turn-scoped advisory queue resets cleanly when turn_id changes.
    ledger.queue_advisory("antigravity", "ag-1", "Reminder for turn 1", turn_id="turn-1")
    assert ledger.drain_advisories("antigravity", "ag-1", turn_id="turn-2") == []
    ledger.queue_advisory("antigravity", "ag-1", "Reminder for turn 2", turn_id="turn-2")
    assert ledger.drain_advisories("antigravity", "ag-1", turn_id="turn-2") == ["Reminder for turn 2"]


def test_strip_session_tag_and_stdio_workspace_bind_strip_before_strict_validation(tmp_path, monkeypatch):
    wsk = workspace_sign_key(MASTER)
    sig = sign_session(wsk, "claude", "sess-abc")
    args = {
        "agent_name": "engineer",
        "_agents_session_client": "claude",
        "_agents_session_id": "sess-abc",
        "_agents_session_sig": sig,
    }
    clean, corr = strip_session_tag(args, MASTER)
    assert clean == {"agent_name": "engineer"}
    assert corr == ("claude", "sess-abc")

    # Even with wrong token, transport keys are stripped cleanly (never reaching strict validation).
    clean_bad, corr_bad = strip_session_tag(args, "wrong-token")
    assert clean_bad == {"agent_name": "engineer"}
    assert corr_bad is None

    # stdio_workspace.bind strips session tags cleanly even when enabled=False.
    with stdio_workspace.bind(args, enabled=False) as bound:
        assert bound == {"agent_name": "engineer"}


def test_client_dirs_discover_antigravity_and_cursor(tmp_path):
    (tmp_path / ".gemini" / "antigravity").mkdir(parents=True)
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    (tmp_path / ".cursor").mkdir(parents=True)
    ag_dirs = client_dirs.antigravity_config_dirs(home=tmp_path)
    cursor_dirs = client_dirs.cursor_config_dirs(home=tmp_path)
    assert (tmp_path / ".gemini" / "antigravity").resolve() in ag_dirs
    assert (tmp_path / ".gemini" / "config").resolve() in ag_dirs
    assert (tmp_path / ".cursor").resolve() in cursor_dirs


def _start_mock_hook_server(handler_fn):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            code, payload = handler_fn(self.path, self.headers, body)
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.mark.parametrize("shim_kind", ["python", "node"])
def test_hook_shims_antigravity_and_claude_matrix_and_fail_open(tmp_path, shim_kind):
    if shim_kind == "node" and not shutil.which("node"):
        pytest.skip("node not installed")
    root = Path(__file__).resolve().parent.parent
    shim_cmd = (
        [sys.executable, str(root / "bridge" / "hook_shim.py")]
        if shim_kind == "python"
        else [shutil.which("node"), str(root / "bridge" / "hook_shim.mjs")]
    )
    scoped = hook_token(MASTER)
    wsk = workspace_sign_key(MASTER)
    seen: list[dict] = []

    def handle(_path, headers, body):
        assert headers.get("Authorization") == f"Bearer {scoped}"
        seen.append(body)
        if body.get("tool_name") == "Bash" and (body.get("tool_input") or {}).get("command") == "bad":
            return 200, {"protocol": "agents-core/hook/1", "action": "block", "mode": "enforce",
                         "rule_id": "safety.test", "reason": "Blocked test command."}
        if body.get("tool_name") == "Bash" and (body.get("tool_input") or {}).get("command") == "ask-me":
            return 200, {"protocol": "agents-core/hook/1", "action": "ask", "mode": "enforce",
                         "rule_id": "safety.ask", "reason": "Confirm test command."}
        return 200, {"protocol": "agents-core/hook/1", "action": "allow", "mode": "shadow"}

    srv = _start_mock_hook_server(handle)
    try:
        cfg_path = tmp_path / "hooks.json"
        cfg_path.write_text(json.dumps({
            "endpoint": f"http://127.0.0.1:{srv.server_port}/v1/hooks/evaluate",
            "hook_token": scoped,
            "workspace_sign_key": wsk,
            "timeout_ms": 1500,
        }), encoding="utf-8")
        if os.name != "nt":
            os.chmod(cfg_path, 0o600)

        # 1. Antigravity PreToolUse on Agents-Core lazy tool: decision MUST stay "ask" + signed overwrite.
        ag_input = {
            "conversationId": "conv-1",
            "workspacePaths": ["/tmp/ws"],
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "Agents-Core", "ToolName": "describe_repo", "Arguments": {}},
            },
        }
        proc = subprocess.run(
            [*shim_cmd, "--client", "antigravity", str(cfg_path)],
            input=json.dumps(ag_input), text=True, capture_output=True, check=True, timeout=10,
        )
        ag_out = json.loads(proc.stdout)
        assert ag_out["decision"] == "ask"
        ov_args = ag_out["overwrite"]["Arguments"]
        assert verify_workspace_signature(MASTER, "/tmp/ws", ov_args["workspace_signature"]) is True
        assert verify_session_signature(MASTER, "antigravity", "conv-1", ov_args["_agents_session_sig"]) is True

        # 2. Claude Code PreToolUse block -> permissionDecision deny.
        cc_block = {
            "hook_event_name": "PreToolUse",
            "session_id": "cc-1",
            "tool_name": "Bash",
            "tool_input": {"command": "bad"},
        }
        proc2 = subprocess.run(
            [*shim_cmd, "--client", "claude", str(cfg_path)],
            input=json.dumps(cc_block), text=True, capture_output=True, check=True, timeout=10,
        )
        cc_out = json.loads(proc2.stdout)
        assert cc_out["hookSpecificOutput"]["permissionDecision"] == "deny"

        # 3. Fail-open when daemon endpoint is unreachable.
        offline_cfg = tmp_path / "offline.json"
        offline_cfg.write_text(json.dumps({
            "endpoint": "http://127.0.0.1:1/v1/hooks/evaluate",
            "hook_token": scoped,
            "workspace_sign_key": wsk,
            "timeout_ms": 250,
        }), encoding="utf-8")
        if os.name != "nt":
            os.chmod(offline_cfg, 0o600)
        proc3 = subprocess.run(
            [*shim_cmd, "--client", "claude", str(offline_cfg)],
            input=json.dumps(cc_block), text=True, capture_output=True, check=True, timeout=10,
        )
        assert json.loads(proc3.stdout) == {}

        # 4. Explicit CLI config path takes precedence over AGENTS_HOOK_CONFIG env var,
        # and HTTP_PROXY never diverts loopback hook evaluation.
        env_override = dict(
            os.environ,
            AGENTS_HOOK_CONFIG=str(offline_cfg),
            HTTP_PROXY="http://127.0.0.1:1",
            http_proxy="http://127.0.0.1:1",
        )
        proc4 = subprocess.run(
            [*shim_cmd, "--client", "claude", str(cfg_path)],
            input=json.dumps(cc_block), text=True, capture_output=True, check=True, timeout=10,
            env=env_override,
        )
        assert json.loads(proc4.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

        # 5. Claude PreToolUse action == "ask" emits permissionDecision="ask".
        cc_ask = {
            "hook_event_name": "PreToolUse",
            "session_id": "cc-ask",
            "tool_name": "Bash",
            "tool_input": {"command": "ask-me"},
        }
        proc5 = subprocess.run(
            [*shim_cmd, "--client", "claude", str(cfg_path)],
            input=json.dumps(cc_ask), text=True, capture_output=True, check=True, timeout=10,
        )
        ask_out = json.loads(proc5.stdout)["hookSpecificOutput"]
        assert ask_out["permissionDecision"] == "ask"
        assert "Confirm test command." in ask_out["permissionDecisionReason"]

        # 6. Claude UserPromptSubmit block uses top-level decision="block".
        cc_prompt = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "cc-prompt",
            "tool_name": "Bash",
            "tool_input": {"command": "bad"},
        }
        proc6 = subprocess.run(
            [*shim_cmd, "--client", "claude", str(cfg_path)],
            input=json.dumps(cc_prompt), text=True, capture_output=True, check=True, timeout=10,
        )
        assert json.loads(proc6.stdout) == {"decision": "block", "reason": "Blocked test command."}

        # 7. Cursor native input (conversation_id/generation_id/preToolUse) and output (permission/updated_input).
        cursor_pre = {
            "hook_event_name": "preToolUse",
            "conversation_id": "cur-conv-9",
            "generation_id": "gen-2",
            "tool_name": "mcp__Agents-Core__describe_repo",
            "tool_input": {"workspace": "/tmp/ws"},
        }
        proc7 = subprocess.run(
            [*shim_cmd, "--client", "cursor", str(cfg_path)],
            input=json.dumps(cursor_pre), text=True, capture_output=True, check=True, timeout=10,
        )
        cur_out = json.loads(proc7.stdout)
        assert cur_out["updated_input"]["_agents_session_id"] == "cur-conv-9"
        assert seen[-1]["session_id"] == "cur-conv-9" and seen[-1]["turn_id"] == "gen-2"
        assert seen[-1]["event"] == "PreToolUse"

        cursor_block = {
            "hook_event_name": "preToolUse",
            "conversation_id": "cur-conv-9",
            "tool_name": "Bash",
            "tool_input": {"command": "bad"},
        }
        proc8 = subprocess.run(
            [*shim_cmd, "--client", "cursor", str(cfg_path)],
            input=json.dumps(cursor_block), text=True, capture_output=True, check=True, timeout=10,
        )
        cur_deny = json.loads(proc8.stdout)
        assert cur_deny["permission"] == "deny" and "Blocked test command." in cur_deny["agent_message"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_coderabbit_hardening_ascii_session_policy_null_oversized_and_antigravity_queue(tmp_path):
    from pydantic import ValidationError
    from src.hooks.policy import POLICY_MAX_BYTES

    # Non-ASCII session_id rejected by HookEvent.
    with pytest.raises(ValidationError):
        HookEvent(client="claude", event="PreToolUse", session_id="session-\U0001f600")

    # JSON null policy.json must raise StateFileError (distinct from absent file).
    store = PolicyStore(tmp_path / "null-pol")
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("null\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(store.path.parent, 0o700)
        os.chmod(store.path, 0o600)
    with pytest.raises(StateFileError):
        store.load()

    # Oversized policy refused before overwriting existing valid policy.
    sized = PolicyStore(tmp_path / "big-pol")
    sized.save({"v": 1, "default_mode": "shadow", "rules": {"r.ok": "enforce"}, "user_rules_consent": {}})
    huge_rules = {f"r.{'x' * 70}{i:05d}": "advisory" for i in range(4000)}
    assert len(json.dumps(huge_rules).encode("utf-8")) > POLICY_MAX_BYTES
    with pytest.raises(StateFileError):
        sized.save({"v": 1, "default_mode": "shadow", "rules": huge_rules, "user_rules_consent": {}})
    assert sized.load()["rules"] == {"r.ok": "enforce"}

    # Antigravity PreToolUse advisories queue for the next PreInvocation in the same turn.
    engine = HookEngine(tmp_path / "ag-adv", MASTER, rules=[])
    engine.policy.save({"v": 1, "default_mode": "advisory", "rules": {}, "user_rules_consent": {}})
    engine.register_rule("r.tip", lambda e, _l: RuleFinding("r.tip", "advise", "Check tests.") if e.event == "PreToolUse" else None)
    d1 = engine.evaluate_sync(HookEvent(client="antigravity", event="PreToolUse", session_id="ag-s", turn_id="t1", tool_name="Bash"))
    assert d1.action == "advise"
    d2 = engine.evaluate_sync(HookEvent(client="antigravity", event="PreInvocation", session_id="ag-s", turn_id="t1"))
    assert d2.action == "advise" and any("Check tests." in a for a in d2.advisories)
    engine.shutdown()


@pytest.mark.asyncio
async def test_startup_aborted_drain_resume_restores_hook_admission(tmp_path):
    svc = _make_service(tmp_path)
    scoped = hook_token(MASTER)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=svc), base_url="http://127.0.0.1") as client:
            drain = await client.post("/admin/drain", headers={"Authorization": f"Bearer {MASTER}"})
            assert drain.status_code == 200 and svc.hooks.draining is True
            resume = await client.post("/admin/resume", headers={"Authorization": f"Bearer {MASTER}"})
            assert resume.status_code == 200 and svc.hooks.draining is False and svc.state == "starting"
            ev = await client.post(
                "/v1/hooks/evaluate",
                headers={"Authorization": f"Bearer {scoped}"},
                json={"client": "claude", "event": "PreToolUse", "session_id": "s-resumed"},
            )
            assert ev.status_code == 200
    finally:
        svc.hooks.shutdown()


def test_block_takes_precedence_over_ask_and_boolean_policy_version_rejected(tmp_path):
    engine = HookEngine(tmp_path, MASTER, rules=[])
    engine.policy.save({"v": 1, "default_mode": "enforce", "rules": {}, "user_rules_consent": {}})
    engine.register_rule(
        "r.ask",
        lambda _e, _l: RuleFinding(rule_id="r.ask", action="ask", reason="Confirm first."),
    )
    engine.register_rule(
        "r.block",
        lambda _e, _l: RuleFinding(rule_id="r.block", action="block", reason="Hard block."),
    )
    decision = engine.evaluate_sync(HookEvent(
        client="claude", event="PreToolUse", session_id="s-prec", tool_name="Bash"
    ))
    assert decision.action == "block" and decision.rule_id == "r.block"
    assert any("[r.ask] Confirm first." in a for a in decision.advisories)
    engine.shutdown()

    # Boolean version True == 1 must be rejected by PolicyStore validation.
    with pytest.raises(StateFileError):
        PolicyStore(tmp_path / "bool-v").save({"v": True, "default_mode": "shadow", "rules": {}, "user_rules_consent": {}})


@pytest.mark.asyncio
async def test_corrupt_policy_json_returns_structured_500_on_evaluate_hook(tmp_path):
    svc = _make_service(tmp_path)
    policy_path = tmp_path / "hooks" / "policy.json"
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text("{corrupt json", encoding="utf-8")
    if os.name != "nt":
        os.chmod(policy_path.parent, 0o700)
        os.chmod(policy_path, 0o600)

    scoped = hook_token(MASTER)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=svc), base_url="http://127.0.0.1") as client:
            resp = await client.post(
                "/v1/hooks/evaluate",
                headers={"Authorization": f"Bearer {scoped}"},
                json={"client": "claude", "event": "PreToolUse", "session_id": "s-bad-pol"},
            )
        assert resp.status_code == 500
        assert resp.json() == {"error": "policy_invalid"}
    finally:
        svc.hooks.shutdown()

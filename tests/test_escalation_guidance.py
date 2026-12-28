"""Tests for PR 1: actor-scoped validation/escalation instructions and workmap view next-step."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import jsonschema
import pytest

import src.server as server
from src.engine import config as engine_config, model_catalogs
from src.schemas.subagent import PreparedPackage
from src.workmap.store import WorkmapStore
from src.workmap.view import render_node
from tests.test_subagent import report, request, worker_tree  # noqa: F401
from tests.test_subagent_exchange import call as exchange_call, text_result
from tests.test_subagent_mcp import call, inline

TASK = "task-1"


@pytest.fixture(autouse=True)
def catalogs(monkeypatch):
    monkeypatch.delenv("AGENTS_SUBAGENT_TIERING", raising=False)
    monkeypatch.delenv("AGENTS_SUBAGENT_LEDGER", raising=False)
    monkeypatch.setattr(model_catalogs, "codex_models", lambda path=None: ["gpt-6-luna", "gpt-6.1-sol"])
    monkeypatch.setattr(model_catalogs, "cursor_models", lambda path=None: ["default", "composer-2.5"])


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    WorkmapStore(tmp_path).apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "stage-1", "title": "Implement parser"},
    ])
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


def text_result_for(receipt, status="completed"):
    package = SimpleNamespace(
        task_id=receipt["task_id"],
        attempt_id=receipt["attempt_id"],
        contract_revision=receipt["contract_revision"],
        contract=SimpleNamespace(result_type="generic"),
    )
    return text_result(package, status=status)


@pytest.mark.asyncio
async def test_validate_subagent_result_escalation_and_invalid_instructions(worker_tree):
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    package = await call("get_subagent_context", inline(complexity="low", client="cursor"))
    # Clean valid result on untiered/non-escalated keeps instruction absent.
    clean = await call("validate_subagent_result", {
        "contract": package["contract"],
        "result": report(PreparedPackage.model_validate(package), "completed"),
    })
    assert clean["valid"] is True
    assert "instruction" not in clean

    # Escalated valid partial result instructs parent to re-prepare with bumped complexity & fresh attempt_id.
    escalated = await call("validate_subagent_result", {
        "contract": package["contract"],
        "result": report(PreparedPackage.model_validate(package), "partial"),
    })
    jsonschema.validate(escalated, tools["validate_subagent_result"].outputSchema)
    assert escalated["valid"] is True
    assert escalated["escalation"]["complexity"] == "standard"
    assert "standard" in escalated["instruction"] and "attempt_id" in escalated["instruction"]

    # Invalid result on untiered contract instructs parent to return diagnostics without changing identities.
    untiered = await call("get_subagent_context", inline())
    invalid = await call("validate_subagent_result", {
        "contract": untiered["contract"],
        "result": "not valid json",
    })
    assert invalid["valid"] is False
    assert "identity" in invalid["instruction"] or "contract_revision" in invalid["instruction"]

    # Unknown contract revision includes unbound contract_unknown caveat.
    unknown = await call("validate_subagent_result", {
        "contract_revision": "f" * 64,
        "result": "anything",
    })
    assert unknown["valid"] is False
    assert unknown["errors"][0]["code"] == "contract_unknown"
    assert "contract_revision" in unknown["instruction"]


@pytest.mark.asyncio
async def test_validate_subagent_result_preserves_result_ref_empty_without_instruction(worker_tree, tmp_path):
    package = await call("get_subagent_context", inline())
    running = tmp_path / "agent-running.jsonl"
    running.write_text(json.dumps({"type": "user", "message": {"content": "start"}}) + "\n", encoding="utf-8")
    response = await call("validate_subagent_result", {
        "contract": package["contract"],
        "result_ref": str(running),
    })
    assert response["valid"] is False
    assert response["errors"][0]["code"] == "result_ref_empty"
    assert "instruction" not in response


@pytest.mark.asyncio
async def test_workmap_submit_actor_scoped_instructions_and_refusal_suppresses_escalation(
    worker_tree, served, tmp_path
):
    receipt = await exchange_call("get_subagent_context", request(
        workmap_node="stage-1", complexity="low", client="cursor",
    ))
    # Worker invalid submission tells worker to fix and resubmit with workmap_submit (never get_subagent_context).
    worker_invalid = await exchange_call("workmap_submit", {
        "contract_revision": receipt["contract_revision"],
        "result": "not a valid result",
    })
    assert worker_invalid["valid"] is False
    assert "workmap_submit" in worker_invalid["instruction"]
    assert "get_subagent_context" not in worker_invalid["instruction"]

    # Worker escalated valid submission tells worker to hand back one-line receipt, not re-prepare.
    partial_text = text_result_for(receipt, status="partial")
    worker_escalated = await exchange_call("workmap_submit", {
        "contract_revision": receipt["contract_revision"],
        "result": partial_text,
    })
    assert worker_escalated["valid"] is True
    assert worker_escalated["escalation"]["complexity"] == "standard"
    assert "receipt" in worker_escalated["instruction"] or "parent" in worker_escalated["instruction"]
    assert "get_subagent_context" not in worker_escalated["instruction"]

    # Final refusal (already_submitted) suppresses escalation and escalation instruction.
    different_partial = partial_text.replace("Checked the log path.", "Checked another path.")
    refused = await exchange_call("workmap_submit", {
        "contract_revision": receipt["contract_revision"],
        "result": different_partial,
    })
    assert refused["valid"] is True
    assert refused["workmap"]["refused"] == "already_submitted"
    assert "escalation" not in refused
    assert "instruction" not in refused

    # Parent submission via result_ref gets parent-scoped escalation instruction.
    receipt2 = await exchange_call("get_subagent_context", request(
        workmap_node="stage-1", attempt_id="2", complexity="low", client="cursor",
    ))
    result_file = tmp_path / "handback.md"
    result_file.write_text(text_result_for(receipt2, status="partial"), encoding="utf-8")
    parent_escalated = await exchange_call("workmap_submit", {
        "contract_revision": receipt2["contract_revision"],
        "result_ref": str(result_file),
    })
    assert parent_escalated["valid"] is True
    assert parent_escalated["escalation"]["complexity"] == "standard"
    assert "attempt_id" in parent_escalated["instruction"] and "standard" in parent_escalated["instruction"]


def test_render_node_surfaces_parent_escalation_next_step_until_settled(served):
    store = WorkmapStore(served)
    rev = hashlib.sha256(b"esc-1").hexdigest()
    store.record_prepared(TASK, "stage-1", contract_revision=rev, attempt_id="1", complexity="low")
    store.record_result(
        TASK, "stage-1", contract_revision=rev, attempt_id="1", text="partial result",
        sha256=hashlib.sha256(b"partial result").hexdigest(), handback="line",
        outcome={
            "status": "needs_attention", "level": "V0", "summary": "Partial work",
            "checks": {"passed": 0, "failed": 0, "not_run": 1}, "findings": None, "limitations": 0,
            "result_status": "partial",
            "escalation": {"complexity": "standard", "tier": "standard", "reason": "status_partial"},
        },
    )
    node_view = render_node(store.load(TASK), "stage-1")
    assert "escalation: complexity standard, reason status_partial, tier standard" in node_view
    assert "next: prepare a new attempt with complexity 'standard' and a fresh attempt_id" in node_view

    # Setting the node aside clears the actionable next-step prompt.
    store.apply(TASK, [{"op": "update_node", "id": "stage-1", "status": "blocked", "reason": "Waiting on user"}])
    blocked_view = render_node(store.load(TASK), "stage-1")
    assert "next: prepare a new attempt" not in blocked_view

"""Tests for PR 4C: workmap parent self-diagnostics and claims/flow/summary hints."""
from __future__ import annotations

import hashlib
import json

import pytest

import src.server as server
from src.claims import store as claims_store
from src.claims.store import ClaimStore
from src.engine import config as engine_config
from src.workmap import stalls
from src.workmap.store import WorkmapStore, all_nodes_settled
from src.workmap.view import MIN_BUDGET, render_map
from tests.test_describer import _seed_repo, _valid_summary

TASK = "task-hints"
START = 1_800_000_000.0


@pytest.fixture
def served(tmp_path, monkeypatch):
    _seed_repo(tmp_path)
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield tmp_path.resolve()
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_all_nodes_settled_respects_store_settled_and_stays_parent_only(served):
    created = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal"},
        {"op": "add_node", "id": "crit", "title": "Critical change", "risk": "critical"},
        {"op": "add_node", "id": "doc", "title": "Doc update", "risk": "routine"},
    ]))
    assert created["all_nodes_settled"] is False

    # Critical node marked done at V0 is NOT settled (needs V4); doc done at V0 IS settled.
    step1 = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "update_node", "id": "crit", "status": "done", "reason": "Done outside", "ref": "IEZhu/Agents#1"},
        {"op": "update_node", "id": "doc", "status": "done", "reason": "Done outside", "ref": "IEZhu/Agents#2"},
    ]))
    assert step1["all_nodes_settled"] is False
    viewed1 = json.loads(await server.workmap_view(task_id=TASK))
    assert viewed1["all_nodes_settled"] is False

    # Upgrading critical node to V4 settles every non-goal node.
    step2 = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "update_node", "id": "crit", "status": "done", "level": "V4",
         "reason": "Accepted by owner", "ref": "IEZhu/Agents#1"},
    ]))
    assert step2["all_nodes_settled"] is True
    viewed2 = json.loads(await server.workmap_view(task_id=TASK))
    assert viewed2["all_nodes_settled"] is True

    # Closing the map sets all_nodes_settled back to False (map is already closed).
    closed = json.loads(await server.workmap_update(task_id=TASK, ops=[{"op": "close"}]))
    assert closed["all_nodes_settled"] is False


@pytest.mark.asyncio
async def test_unmarked_nodes_flags_planned_completion_summaries_and_skips_ineligible_nodes(served):
    res = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal",
         "summary": "Completed and merged into dev"},
        {"op": "add_node", "id": "stage-done-text", "title": "Fix parser",
         "summary": "Completed and merged into dev"},
        {"op": "add_node", "id": "stage-normal", "title": "Pending work",
         "summary": "Implement the parser validation"},
        {"op": "add_node", "id": "stage-negated", "title": "Not done yet",
         "summary": "PR has not been merged and hasn't finished review"},
        {"op": "add_node", "id": "verifier", "title": "Verify parser",
         "summary": "Completed verification"},
        {"op": "add_edge", "from": "verifier", "to": "stage-done-text", "type": "verifies"},
    ]))
    ids = [item["id"] for item in res.get("unmarked_nodes", [])]
    # Only stage-done-text is eligible: goal and verifier fail _done_problem, stage-normal is not complete.
    assert ids == ["stage-done-text"]
    viewed = json.loads(await server.workmap_view(task_id=TASK))
    assert [item["id"] for item in viewed.get("unmarked_nodes", [])] == ["stage-done-text"]


def test_stalls_rank_urgent_loops_ahead_of_age_warnings_in_tight_budget(tmp_path):
    now = START
    store = WorkmapStore(tmp_path, clock=lambda: now)
    store.apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship feature"},
        {"op": "add_node", "id": "old-prep-1", "title": "Old prepared task one"},
        {"op": "add_node", "id": "old-prep-2", "title": "Old prepared task two"},
        {"op": "add_node", "id": "old-prep-3", "title": "Old prepared task three"},
        {"op": "add_node", "id": "looping", "title": "Failing loop task"},
    ])
    for name in ("old-prep-1", "old-prep-2", "old-prep-3"):
        store.record_prepared(TASK, name, contract_revision=hashlib.sha256(name.encode()).hexdigest(),
                              attempt_id="1", complexity=None)
    now = START + 3 * 3600
    loop_rev = hashlib.sha256(b"loop-1").hexdigest()
    store.record_prepared(TASK, "looping", contract_revision=loop_rev, attempt_id="1", complexity=None)
    for _ in range(stalls.SAME_CODES):
        store.record_invalid(TASK, "looping", contract_revision=loop_rev, codes=["schema"])

    found = stalls.signals(store.history(TASK), now)
    assert list(found)[0] == "looping"
    rendered = render_map(store.load(TASK), budget=MIN_BUDGET, stalls=found)
    assert "- looping:" in rendered


@pytest.mark.asyncio
async def test_claim_record_returns_related_claims_outside_lock_and_respects_size_cap(served, monkeypatch):
    first = json.loads(await server.claim_record(
        subject="src/server.py",
        claim="validate_subagent_result lists an open object outputSchema for rolling updates",
        verdict="confirmed",
        level="V2",
    ))
    assert "related_claims" not in first

    second = json.loads(await server.claim_record(
        subject="src/server.py",
        claim="get_subagent_context lists an open object outputSchema for rolling updates",
        verdict="confirmed",
        level="V2",
    ))
    assert len(second["related_claims"]) == 1
    assert second["related_claims"][0]["key"] == first["claim"]["key"]

    # Oversized claim store skips advisory scan without breaking claim_record.
    monkeypatch.setattr(claims_store, "HINT_MAX_STORE_BYTES", 10)
    third = json.loads(await server.claim_record(
        subject="src/server.py",
        claim="another server schema claim for rolling updates",
        verdict="confirmed",
        level="V2",
    ))
    assert third["status"] == "recorded"
    assert "related_claims" not in third


@pytest.mark.asyncio
async def test_save_flow_cited_claims_only_for_repo_scope(served, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_USER_FLOWS_DIR", str(tmp_path / "user-flows"))
    recorded = json.loads(await server.claim_record(
        subject="src/server.py",
        claim="INLINE_LIMIT is 50000 for describe_repo responses",
        verdict="confirmed",
        level="V2",
    ))

    flow_md = "# Check describe_repo\n\nVerify src/server.py INLINE_LIMIT stays at 50000.\n"
    user_saved = json.loads(await server.save_flow("my-user-flow", flow_md, scope="user"))
    assert user_saved["status"] == "created"
    assert "cited_claims" not in user_saved

    repo_saved = json.loads(await server.save_flow("my-repo-flow", flow_md, scope="repo"))
    assert repo_saved["status"] == "created"
    assert any(item["key"] == recorded["claim"]["key"] for item in repo_saved["cited_claims"])

    # Prefix-qualified repo: flow with default scope="user" also gets cited_claims.
    prefixed = json.loads(await server.save_flow("repo:prefixed-flow", flow_md))
    assert prefixed["status"] == "created"
    assert any(item["key"] == recorded["claim"]["key"] for item in prefixed["cited_claims"])


@pytest.mark.asyncio
async def test_write_repo_summary_adds_claims_hint_when_stale_or_contested_claims_exist(served):
    needs = json.loads(await server.describe_repo())
    # Clean workspace (no claims) omits claims_hint.
    clean = json.loads(await server.write_repo_summary(
        summary=_valid_summary("v1"), repo_hash=needs["repo_hash"], repo_path=needs["repo_path"],
    ))
    assert clean["status"] == "refreshed"
    assert "claims_hint" not in clean

    # Contested claim triggers claims_hint on refresh.
    store = ClaimStore(served)
    store.record(subject="src/main.py", claim="Main prints hi", verdict="confirmed", level="V2")
    store.record(subject="src/main.py", claim="Main prints hi", verdict="refuted", level="V2")
    needs2 = json.loads(await server.describe_repo(force_refresh=True))
    refreshed = json.loads(await server.write_repo_summary(
        summary=_valid_summary("v2"), repo_hash=needs2["repo_hash"], repo_path=needs2["repo_path"],
    ))
    assert refreshed["status"] == "refreshed"
    assert "claims_hint" in refreshed and "contested" in refreshed["claims_hint"]

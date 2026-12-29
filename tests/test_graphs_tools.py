"""End-to-end MCP tool tests for graph_update, graph_view, graph_inputs and contract-bound proposals."""
from __future__ import annotations

import json
import sys

import pytest

import src.server as server
from src.engine import config as engine_config
from src.engine import subagent_exchange
from src.graphs.store import GraphStore


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    monkeypatch.setattr(subagent_exchange, "exchange_dir", lambda: exchange)
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_graph_tools_hints_encoding_and_description_budgets():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in ("graph_update", "graph_view"):
        assert name in tools
        assert name in server.TOOL_HINTS
        assert name in server.SINGLE_ENCODED_TOOLS
        desc = tools[name].description or ""
        stripped_indent = 4 * desc.count("\n") if sys.version_info >= (3, 13) else 0
        assert len(desc) + stripped_indent < 2_048, f"{name} description too long"
    assert tools["graph_view"].annotations.readOnlyHint is True
    assert tools["graph_update"].annotations.readOnlyHint is False
    assert tools["graph_update"].annotations.destructiveHint is False


@pytest.mark.asyncio
async def test_full_dual_graph_workflow_with_graph_inputs_and_worker_proposal(served):
    # 1. Parent initializes Domain Graph (research) and Work map (execution).
    g_init = json.loads(await server.graph_update(graph_id="cancer-kras", expected_revision=0, ops=[
        {"op": "init", "title": "KRAS G12C Resistance", "preset": "research"},
        {"op": "add_node", "id": "kras-g12c", "type": "entity", "title": "KRAS G12C", "level": "V2"},
        {"op": "add_node", "id": "hyp-shp2", "type": "hypothesis", "title": "SHP2 inhibition delays resistance",
         "level": "V0"},
        {"op": "add_edge", "from": "kras-g12c", "to": "hyp-shp2", "type": "depends_on"},
    ]))
    assert g_init["status"] == "applied" and g_init["revision"] == 4

    w_init = json.loads(await server.workmap_update(task_id="cancer-run-1", expected_revision=0, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Evaluate KRAS resistance combos"},
        {"op": "add_node", "id": "lit-shp2", "title": "Review SHP2 combo clinical data", "risk": "critical"},
    ]))
    assert w_init["status"] == "applied"

    # 2. Parent prepares worker package bound to workmap_node AND graph_inputs.
    prep = await server.get_subagent_context(
        agent_name="deep_researcher",
        task="Check clinical data for KRASi + SHP2i combination toxicity and efficacy.",
        acceptance_criteria=["Cite trial phase and grade 3+ toxicity rate"],
        task_id="cancer-run-1",
        workmap_node="lit-shp2",
        graph_inputs=["cancer-kras/hyp-shp2@2"],
        result_type="research",
    )
    dumped = prep.model_dump(mode="json")
    assert dumped["status"] == "prepared", dumped
    contract_rev = dumped["contract_revision"]
    # Artifact manifest pins the domain graph slice.
    contract = subagent_exchange.load_contract(contract_rev)
    assert contract["artifact_manifest"] is not None
    assert any("cancer-kras/hyp-shp2" in e["purpose"] for e in contract["artifact_manifest"]["entries"])

    # Domain graph automatically recorded the 'investigates' link and surfaces active_work on frontier.
    frontier = json.loads(await server.graph_view(graph_id="cancer-kras", mode="frontier"))
    assert frontier["status"] == "ok" and "active linked workmap stages" in frontier["view"]
    assert "hyp-shp2" in frontier["view"]

    # 3. Worker stages a graph proposal using its contract_revision (cannot mutate canonical graph directly).
    proposed = json.loads(await server.graph_update(
        graph_id="cancer-kras",
        contract_revision=contract_rev,
        proposal_summary="Phase 1b SHP2 combo shows GI toxicity",
        ops=[
            {"op": "add_node", "id": "trial-1b", "type": "evidence", "title": "TNO155 + sotorasib Phase 1b"},
            {"op": "add_edge", "from": "trial-1b", "to": "hyp-shp2", "type": "refutes",
             "summary": "Dose-limiting toxicity in 28%"},
        ],
    ))
    assert proposed["status"] == "proposed"
    pid = proposed["proposal_id"]
    assert "trial-1b" not in GraphStore(served).load("cancer-kras").nodes

    # 4. Parent inspects compact proposals diff and promotes it.
    p_view = json.loads(await server.graph_view(graph_id="cancer-kras", mode="proposals"))
    assert pid in p_view["view"] and "trial-1b" in p_view["view"] and "cancer-run-1/lit-shp2" in p_view["view"]

    promoted = json.loads(await server.graph_update(graph_id="cancer-kras", ops=[
        {"op": "accept_proposal", "proposal_id": pid, "note": "Verified against trial table"},
    ]))
    assert promoted["status"] == "applied"

    node_view = json.loads(await server.graph_view(graph_id="cancer-kras", mode="node", focus="trial-1b"))
    assert "cancer-run-1/lit-shp2" in node_view["view"]

    filtered = json.loads(await server.graph_view(graph_id="cancer-kras", mode="overview", query="type=evidence"))
    assert filtered["status"] == "ok" and "trial-1b" in filtered["view"] and "kras-g12c" not in filtered["view"]

    listed = json.loads(await server.graph_view())
    assert listed["mode"] == "list" and listed["total"] == 1 and "cancer-kras" in listed["view"]


@pytest.mark.asyncio
async def test_graph_inputs_and_workmap_inputs_combine_into_one_manifest(served):
    await server.graph_update(graph_id="g-comb", ops=[
        {"op": "init", "title": "Combined", "preset": "architecture"},
        {"op": "add_node", "id": "api", "type": "component", "title": "API"},
    ])
    await server.workmap_update(task_id="t-comb", ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship"},
        {"op": "add_node", "id": "s1", "title": "Stage 1"},
        {"op": "add_node", "id": "s2", "title": "Stage 2"},
    ])
    # Mark s1 settled with a result.
    from src.workmap.store import WorkmapStore
    import hashlib
    wm = WorkmapStore(served)
    wm.record_prepared("t-comb", "s1", contract_revision="a" * 64, attempt_id="1", complexity=None)
    wm.record_result("t-comb", "s1", contract_revision="a" * 64, attempt_id="1", text="stage 1 output",
                     sha256=hashlib.sha256(b"stage 1 output").hexdigest(),
                     outcome={"status": "validated", "level": "V2", "summary": "S1 done",
                              "checks": {"passed": 1, "failed": 0, "not_run": 0},
                              "findings": None, "limitations": 0}, handback="line")
    prep = await server.get_subagent_context(
        agent_name="code_reviewer",
        task="Review stage 1 against architecture graph",
        acceptance_criteria=["Check invariant"],
        task_id="t-comb",
        workmap_node="s2",
        workmap_inputs=["s1"],
        graph_inputs=["g-comb/api"],
    )
    dumped = prep.model_dump(mode="json")
    assert dumped["status"] == "prepared", dumped
    manifest = subagent_exchange.load_contract(dumped["contract_revision"])["artifact_manifest"]
    purposes = [e["purpose"] for e in manifest["entries"]]
    assert any("work-map node s1" in p for p in purposes)
    assert any("g-comb/api" in p for p in purposes)


@pytest.mark.asyncio
async def test_proposal_refuses_stale_contract_closed_map_and_bad_booleans(served):
    await server.graph_update(graph_id="g-sec", ops=[
        {"op": "init", "title": "Sec", "preset": "research"},
        {"op": "add_node", "id": "n1", "type": "hypothesis", "title": "H1"},
    ])
    await server.workmap_update(task_id="t-sec", ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal"},
        {"op": "add_node", "id": "s1", "title": "Stage 1"},
    ])
    prep1 = (await server.get_subagent_context(
        agent_name="deep_researcher", task="Attempt 1", acceptance_criteria=["Cite source"],
        task_id="t-sec", workmap_node="s1", attempt_id="1", result_type="research",
    )).model_dump(mode="json")
    assert prep1["status"] == "prepared"
    c1 = prep1["contract_revision"]

    # Re-prepare s1 with attempt 2 so c1 becomes stale.
    prep2 = (await server.get_subagent_context(
        agent_name="deep_researcher", task="Attempt 2", acceptance_criteria=["Cite source"],
        task_id="t-sec", workmap_node="s1", attempt_id="2", result_type="research",
    )).model_dump(mode="json")
    assert prep2["status"] == "prepared"
    c2 = prep2["contract_revision"]

    stale_res = json.loads(await server.graph_update(
        graph_id="g-sec", contract_revision=c1,
        ops=[{"op": "add_node", "id": "n2", "type": "evidence", "title": "Late"}]))
    assert stale_res["status"] == "error" and stale_res["code"] == "stale_contract"

    # Close the work map; even current contract c2 can no longer stage proposals.
    await server.workmap_update(task_id="t-sec", ops=[{"op": "close"}])
    closed_res = json.loads(await server.graph_update(
        graph_id="g-sec", contract_revision=c2,
        ops=[{"op": "add_node", "id": "n2", "type": "evidence", "title": "After close"}]))
    assert closed_res["status"] == "error" and closed_res["code"] == "map_closed"

    # Non-boolean propose/include_resolved and negative since are rejected instead of coerced.
    bad_propose = json.loads(await server.graph_update(
        graph_id="g-sec", propose="false",
        ops=[{"op": "add_node", "id": "n3", "type": "evidence", "title": "E3"}]))
    assert bad_propose["status"] == "error" and bad_propose["code"] == "invalid_request"
    bad_inc = json.loads(await server.graph_view(graph_id="g-sec", mode="proposals", include_resolved="false"))
    assert bad_inc["status"] == "error" and bad_inc["code"] == "invalid_request"
    bad_since = json.loads(await server.graph_view(graph_id="g-sec", mode="overview", since=-1))
    assert bad_since["status"] == "error" and bad_since["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_graph_inputs_reuses_manifest_on_same_attempt_retry_and_refuses_changed_slice(served):
    await server.graph_update(graph_id="g-retry", ops=[
        {"op": "init", "title": "Retry", "preset": "research"},
        {"op": "add_node", "id": "h1", "type": "hypothesis", "title": "H1", "summary": "Initial"},
    ])
    await server.workmap_update(task_id="t-retry", ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal"},
        {"op": "add_node", "id": "s1", "title": "Stage 1"},
    ])
    args = dict(
        agent_name="deep_researcher", task="Check H1", acceptance_criteria=["Cite trial"],
        task_id="t-retry", workmap_node="s1", attempt_id="1",
        graph_inputs=["g-retry/h1@1"], result_type="research",
    )
    first = (await server.get_subagent_context(**args)).model_dump(mode="json")
    assert first["status"] == "prepared", first

    # Same-attempt retry with unchanged graph content reuses the manifest and contract_revision.
    retry = (await server.get_subagent_context(**args)).model_dump(mode="json")
    assert retry["status"] == "prepared", retry
    assert retry["contract_revision"] == first["contract_revision"]

    # Mutating the sliced graph node changes the snapshot, so same attempt_id is refused with attempt_reused.
    await server.graph_update(graph_id="g-retry", ops=[
        {"op": "update_node", "id": "h1", "summary": "Changed content"},
    ])
    changed = (await server.get_subagent_context(**args)).model_dump(mode="json")
    assert changed["status"] == "error"
    assert any(e["code"] == "attempt_reused" for e in changed["errors"])


@pytest.mark.asyncio
async def test_r2_graph_inputs_redirects_long_ids_and_contract_guards(served, tmp_path_factory):
    # Long graph_id + merged redirect inputs both prepare cleanly without exceeding 120-char artifact name.
    long_gid = "g-" + ("long" * 28)  # 114 chars
    await server.graph_update(graph_id=long_gid, ops=[
        {"op": "init", "title": "Long ID", "preset": "research"},
        {"op": "add_node", "id": "old-node", "type": "entity", "title": "Old"},
        {"op": "add_node", "id": "canonical-target-node-identifier-long", "type": "entity", "title": "Target"},
        {"op": "merge_nodes", "source": "old-node", "target": "canonical-target-node-identifier-long"},
    ])
    prep = (await server.get_subagent_context(
        agent_name="deep_researcher", task="Inspect merged target", acceptance_criteria=["Summarize"],
        graph_inputs=[f"{long_gid}/old-node@1", f"{long_gid}/canonical-target-node-identifier-long@2"],
        result_type="research",
    )).model_dump(mode="json")
    assert prep["status"] == "prepared", prep
    entries = subagent_exchange.load_contract(prep["contract_revision"])["artifact_manifest"]["entries"]
    assert len(entries) == 1 and len(entries[0]["artifact"]["name"]) <= 120

    # Contract-bound proposal enforces registered workspace grant AND bound_root equality.
    from types import SimpleNamespace
    from src.daemon.workspaces import ClientContext

    def _http_ctx(root, identity="ws-a"):
        return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(
            state=SimpleNamespace(client_context=ClientContext("req", "http", workspace_id=identity, root=root)))))

    await server.workmap_update(task_id="t-guard", ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal"},
        {"op": "add_node", "id": "s1", "title": "Stage 1"},
    ])
    prep2 = (await server.get_subagent_context(
        agent_name="deep_researcher", task="Run s1", acceptance_criteria=["Done"],
        task_id="t-guard", workmap_node="s1", result_type="research",
    )).model_dump(mode="json")
    crev = prep2["contract_revision"]
    other_ws = tmp_path_factory.mktemp("unrelated-repo")

    # 1. Caller registered to served names unrelated workspace -> refused with workspace_mismatch.
    ctx_served = _http_ctx(served.resolve(), "ws-served")
    mismatch_arg = json.loads(await server.graph_update(
        graph_id=long_gid, contract_revision=crev, ctx=ctx_served, workspace=str(other_ws),
        ops=[{"op": "add_node", "id": "x1", "type": "evidence", "title": "Mismatch arg"}]))
    assert mismatch_arg["status"] == "error" and mismatch_arg["code"] == "workspace_mismatch"
    assert mismatch_arg["registered_workspace"] == str(served.resolve())

    # 2. Caller registered to other_ws tries to stage into contract bound to served -> refused with workspace_mismatch.
    ctx_other = _http_ctx(other_ws.resolve(), "ws-other")
    for ws_arg in (str(other_ws), None):
        mismatch_bound = json.loads(await server.graph_update(
            graph_id=long_gid, contract_revision=crev, ctx=ctx_other, workspace=ws_arg,
            ops=[{"op": "add_node", "id": "x1b", "type": "evidence", "title": "Cross workspace"}]))
        assert mismatch_bound["status"] == "error" and mismatch_bound["code"] == "workspace_mismatch"
        assert mismatch_bound["registered_workspace"] == str(other_ws.resolve())
    assert GraphStore(served).load(long_gid).proposals == {}

    # 3. Matching HTTP session succeeds.
    ok_prop = json.loads(await server.graph_update(
        graph_id=long_gid, contract_revision=crev, ctx=ctx_served, workspace=str(served),
        ops=[{"op": "add_node", "id": "x-ok", "type": "evidence", "title": "Authorized"}]))
    assert ok_prop["status"] == "proposed"

    # 4. Blocked or unsettled workmap node refuses new proposals with node_not_open for its own workspace,
    #    while another workspace STILL receives workspace_mismatch without probing the bound work map.
    await server.workmap_update(task_id="t-guard", ops=[
        {"op": "update_node", "id": "s1", "status": "refuted", "reason": "Bad cohort"},
    ])
    cross_after_refute = json.loads(await server.graph_update(
        graph_id=long_gid, contract_revision=crev, ctx=ctx_other,
        ops=[{"op": "add_node", "id": "x1c", "type": "evidence", "title": "Cross after refute"}]))
    assert cross_after_refute["status"] == "error" and cross_after_refute["code"] == "workspace_mismatch"

    refuted_res = json.loads(await server.graph_update(
        graph_id=long_gid, contract_revision=crev,
        ops=[{"op": "add_node", "id": "x2", "type": "evidence", "title": "After refute"}]))
    assert refuted_res["status"] == "error" and refuted_res["code"] == "node_not_open"


@pytest.mark.asyncio
async def test_r3_prepare_inputs_releases_manifests_on_publish_and_verify_failures(served, monkeypatch):
    from src.artifacts.store import ArtifactError
    from src.graphs import binding as graph_binding

    await server.graph_update(graph_id="g-clean", ops=[
        {"op": "init", "title": "Clean", "preset": "research"},
        {"op": "add_node", "id": "n1", "type": "entity", "title": "Node 1"},
    ])

    released: list[str] = []

    class FakeService:
        def __init__(self, fail_mode: str):
            self.fail_mode = fail_mode

        async def call(self, tool_name, client, arguments):
            if tool_name == "artifact_manifest_release":
                released.append(arguments["manifest_id"])
                return {"status": "ok", "data": {"released": True}}
            if tool_name == "artifact_publish":
                if self.fail_mode == "publish":
                    raise ArtifactError("store_full", "Artifact store full")
                return {"status": "ok", "data": {"artifact_id": "art_" + "1" * 64, "sha256": "1" * 64}}
            if tool_name == "artifact_manifest_create":
                return {"status": "ok", "data": {"manifest_id": "manifest_" + "b" * 32, "sha256": "2" * 64}}
            raise AssertionError(tool_name)

        async def verify_snapshot(self, client, created):
            if self.fail_mode == "verify":
                raise ArtifactError("verify_failed", "Snapshot verification failed")
            return created

        async def close(self):
            pass

    base_manifest = {"manifest_id": "manifest_" + "a" * 32, "sha256": "9" * 64, "entries": []}

    # 1. Failure during artifact_publish must release the fresh base_manifest.
    async def resolve_pub(ctx, client):
        return client, FakeService("publish"), True

    monkeypatch.setattr(graph_binding.artifact_tools, "resolve_service", resolve_pub)
    with pytest.raises(ArtifactError):
        await graph_binding.prepare_inputs(
            None, "t-clean", ["g-clean/n1@1"], None, base_manifest=base_manifest)
    assert base_manifest["manifest_id"] in released

    # 2. Failure during verify_snapshot must release BOTH created and the fresh base_manifest.
    released.clear()

    async def resolve_ver(ctx, client):
        return client, FakeService("verify"), True

    monkeypatch.setattr(graph_binding.artifact_tools, "resolve_service", resolve_ver)
    with pytest.raises(ArtifactError):
        await graph_binding.prepare_inputs(
            None, "t-clean", ["g-clean/n1@1"], None, base_manifest=base_manifest)
    assert ("manifest_" + "b" * 32) in released
    assert base_manifest["manifest_id"] in released

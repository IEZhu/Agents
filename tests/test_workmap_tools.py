"""The work-map tools over the registered workspace."""
import hashlib
import json
import sys

import pytest

import src.server as server
from src.engine import config as engine_config
from src.result_size import RESULT_SIZE_CEILING
from src.schemas.subagent import MAX_RESULT_CHARS
from src.workmap.store import WorkmapStore
from src.workmap.view import DEFAULT_BUDGET

TASK = "task-1"


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_the_tools_write_and_read_a_map(served):
    applied = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "map-code", "title": "Map the code"}]))
    assert applied["status"] == "applied" and applied["revision"] == 3
    assert applied["workspace"]["root"] == str(served)
    viewed = json.loads(await server.workmap_view(task_id=TASK))
    assert viewed["mode"] == "map" and "map-code: Map the code" in viewed["view"]
    node = json.loads(await server.workmap_view(task_id=TASK, node="map-code"))
    assert node["mode"] == "node" and node["view"].startswith("node map-code")
    listed = json.loads(await server.workmap_view())
    assert listed["mode"] == "list" and listed["total"] == 1


@pytest.mark.asyncio
async def test_a_carry_starts_a_map_from_another_one_and_answers_with_counts(served):
    await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "map-code", "title": "Map the code"},
        {"op": "add_node", "id": "old-plan", "title": "The first plan"},
        {"op": "add_edge", "from": "map-code", "to": "old-plan", "type": "depends_on"},
        {"op": "update_node", "id": "old-plan", "status": "superseded", "reason": "Replaced"}])
    carried = json.loads(await server.workmap_update(task_id="task-2", ops=[{"op": "carry", "from": TASK}]))
    # map-code lost its unsettled dependency, so it arrives blocked: one more event than the two nodes.
    assert carried["status"] == "applied" and carried["changed"] == [] and carried["revision"] == 4
    assert carried["workspace"]["root"] == str(served)
    assert carried["carried"] == {
        "from": TASK, "revision": 6, "closed": False, "nodes": 2, "edges": 0, "edges_left_out": 1,
        "left_out": {"except": {"count": 0, "ids": []}, "settled": {"count": 0, "ids": []},
                     "refuted": {"count": 0, "ids": []}, "superseded": {"count": 1, "ids": ["old-plan"]}},
        "replan": {"count": 1, "ids": ["map-code"]}, "was": {}}
    node = json.loads(await server.workmap_view(task_id="task-2", node="map-code"))
    assert "carried from task-1 at revision 6, where it was planned" in node["view"].splitlines()
    assert ("reason: Carried from task-1 at revision 6 without old-plan, which it needed there: plan it again, "
            "then set it to planned") in node["view"].splitlines()
    # The map it came from still reads as it did.
    assert "[superseded V0] old-plan" in json.loads(await server.workmap_view(task_id=TASK))["view"]
    missing = json.loads(await server.workmap_update(task_id="task-3", ops=[{"op": "carry", "from": "task-9"}]))
    assert missing == {"status": "error", "code": "unknown_map", "error": "ops[0]: no work map for task task-9"}


@pytest.mark.asyncio
async def test_a_refused_operation_is_an_error_payload(served):
    payload = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "x", "title": "X"},
        {"op": "update_node", "id": "x", "status": "validated"}]))
    assert payload == {"status": "error", "code": "status_reserved", "error": "ops[1]: only the server sets validated"}


@pytest.mark.asyncio
async def test_viewing_an_unknown_map_or_missing_result_is_reported(served):
    assert json.loads(await server.workmap_view(task_id=TASK))["code"] == "unknown_map"
    await server.workmap_update(task_id=TASK, ops=[{"op": "add_node", "id": "x", "title": "X"}])
    assert json.loads(await server.workmap_view(task_id=TASK, node="x", detail="result"))["code"] == "no_result"


@pytest.mark.asyncio
async def test_the_view_declares_the_result_ceiling():
    """detail="result" returns a whole stored result, up to 128,000 characters before escaping."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert tools["workmap_view"].meta == {"anthropic/maxResultSizeChars": RESULT_SIZE_CEILING}
    assert MAX_RESULT_CHARS * 2 < RESULT_SIZE_CEILING


@pytest.mark.asyncio
async def test_the_list_keeps_the_newest_maps_that_fit_the_default_budget(served):
    for index in range(60):
        store = WorkmapStore(served, clock=lambda index=index: 1_800_000_000.0 + index)
        store.apply(f"task-{index:02d}", [{"op": "add_node", "id": "goal", "kind": "goal",
                                           "title": f"Goal {index:02d} " + "g" * 100}])
    listed = json.loads(await server.workmap_view())
    lines = listed["view"].splitlines()
    assert listed["total"] == 60 and len(listed["view"]) <= DEFAULT_BUDGET
    assert lines[0].startswith("task-59 ") and lines[1].startswith("task-58 ")
    shown = len(lines) - 1
    assert lines[-1] == f"… {60 - shown} more maps: name a task_id to read one" and 10 < shown < 60


def test_the_tool_texts_state_the_goal_dependency_refusal_and_the_registered_workspace():
    import asyncio

    import src.server as server

    docstring = " ".join(server.workmap_update.__doc__.split())
    assert "and so is a depends_on edge onto a goal" in docstring
    assert "carry {from, except?}" in docstring and "which is only read" in docstring
    assert "without contract or result" in docstring and "One carry per call" in docstring
    assert "Close `from` with expected_revision=carried.revision." in docstring
    assert "in replan and was, the copied nodes to look at before they run" in docstring
    assert "unknown_map" in docstring
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "workspace" in tools["get_subagent_context"].inputSchema["properties"]


@pytest.mark.asyncio
async def test_the_update_description_fits_claude_codes_limit():
    """The bound of tests/test_read_history_size.py: Claude Code cuts a description at 2,048 characters,
    and the last sentence of this one names the error codes."""
    description = {tool.name: tool for tool in await server.mcp.list_tools()}["workmap_update"].description
    stripped_indent = 4 * description.count("\n") if sys.version_info >= (3, 13) else 0
    assert len(description) + stripped_indent < 2_048
    assert description.rstrip().endswith("unsafe_store, workspace), error}.")


@pytest.mark.asyncio
async def test_a_stored_result_too_large_to_show_is_named_by_its_hash(served):
    """128,000 control characters show as \\u00XX escapes, far past the ceiling a result may take."""
    store = WorkmapStore(served)
    store.apply(TASK, [{"op": "add_node", "id": "x", "title": "X"}])
    store.record_prepared(TASK, "x", contract_revision="a" * 64, attempt_id="1", complexity=None)
    text = "\x01" * MAX_RESULT_CHARS
    sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    store.record_result(TASK, "x", contract_revision="a" * 64, attempt_id="1", text=text, sha256=sha256,
                        outcome={"status": "validated", "level": "V1", "summary": "Control characters",
                                 "checks": {"passed": 0, "failed": 0, "not_run": 0}, "findings": None,
                                 "limitations": 0}, handback="line")
    payload = await server.workmap_view(task_id=TASK, node="x", detail="result")
    refused = json.loads(payload)
    assert refused["status"] == "error" and refused["code"] == "result_too_large"
    assert refused["result_sha256"] == sha256 and refused["result_chars"] == MAX_RESULT_CHARS
    assert "result" not in refused and len(payload) < 2_000
    assert json.loads(await server.workmap_view(task_id=TASK, node="x"))["status"] == "ok"


@pytest.mark.asyncio
async def test_a_stored_result_that_fits_is_returned_whole(served):
    store = WorkmapStore(served)
    store.apply(TASK, [{"op": "add_node", "id": "x", "title": "X"}])
    store.record_prepared(TASK, "x", contract_revision="a" * 64, attempt_id="1", complexity=None)
    text = "plain text " * 11_000
    store.record_result(TASK, "x", contract_revision="a" * 64, attempt_id="1", text=text,
                        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        outcome={"status": "validated", "level": "V1", "summary": "Plain"}, handback="line")
    shown = json.loads(await server.workmap_view(task_id=TASK, node="x", detail="result"))
    assert shown["status"] == "ok" and shown["result"] == text


@pytest.fixture
def under_daemon(served, monkeypatch):
    """The server as the daemon runs it: a session registered as one workspace id."""
    import dataclasses
    real = server.resolve_client_context
    workspace_id = "0b0c7f39-7d2a-4c41-9d0e-3a7f2f0e5b11"

    async def registered(ctx=None, workspace=None, **kwargs):
        return dataclasses.replace(await real(ctx, workspace, **kwargs), workspace_id=workspace_id)
    monkeypatch.setattr(server, "resolve_client_context", registered)
    return workspace_id


@pytest.mark.asyncio
async def test_answers_carry_no_link_to_the_page(under_daemon):
    """The footer's link to a map is built from the footer's own Agents-Core link, so no answer
    spends characters on a URL: not the write, not a read of the map or of one node."""
    applied = await server.workmap_update(task_id=TASK, ops=[{"op": "add_node", "id": "x", "title": "X"}])
    answers = [applied, await server.workmap_view(task_id=TASK), await server.workmap_view(task_id=TASK, node="x"),
               await server.workmap_view()]
    for answer in answers:
        assert json.loads(answer)["status"] in ("applied", "ok")
        assert "map_url" not in answer and "#workmap" not in answer and "/ui" not in answer


@pytest.mark.asyncio
async def test_the_view_tells_the_parent_to_link_the_map_in_its_footer():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    description = " ".join(tools["workmap_view"].description.split())
    assert description.startswith("Read work maps without their stage results")
    assert ("end each answer's footer with ` · [Work map](<url>#workmap)`, <url> being the footer's "
            "Agents-Core link; add nothing if it has none.") in description
    assert "map_url" not in description and "map_url" not in tools["workmap_update"].description

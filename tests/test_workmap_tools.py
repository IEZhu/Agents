"""The work-map tools over the registered workspace."""
import hashlib
import json
import sys

import pytest

import src.server as server
from src.engine import config as engine_config
from src.result_size import RESULT_SIZE_CEILING
from src.schemas.subagent import MAX_RESULT_CHARS
from src.workmap.store import FAILURE_CLASSES, WorkmapStore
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
async def test_workmap_update_takes_a_failure_class_of_the_closed_set_on_a_node_that_is_not_accepted(served):
    await server.workmap_update(task_id=TASK, ops=[{"op": "add_node", "id": "x", "title": "X", "risk": "routine"}])
    for failure_class in FAILURE_CLASSES:
        tagged = json.loads(await server.workmap_update(task_id=TASK, ops=[
            {"op": "update_node", "id": "x", "failure_class": failure_class}]))
        assert tagged["status"] == "applied" and tagged["changed"] == ["x"]
    view = json.loads(await server.workmap_view(task_id=TASK, node="x"))["view"]
    assert f"failure class: {FAILURE_CLASSES[-1]}" in view.splitlines()
    for value in ("made_up", "", None):
        refused = json.loads(await server.workmap_update(task_id=TASK, ops=[
            {"op": "update_node", "id": "x", "failure_class": value}]))
        assert refused["status"] == "error" and refused["code"] == "invalid_request"
        assert all(name in refused["error"] for name in FAILURE_CLASSES)
    # Settle and accept the node as a worker's result and the parent would.
    store = WorkmapStore(served)
    text = "done"
    store.record_prepared(TASK, "x", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "x", contract_revision="a" * 64, attempt_id="1", text=text,
                        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        outcome={"status": "validated", "level": "V2", "summary": "Done",
                                 "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None,
                                 "limitations": 0}, handback="line")
    await server.workmap_update(task_id=TASK, ops=[{"op": "update_node", "id": "x", "status": "accepted"}])
    refused = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "update_node", "id": "x", "failure_class": "task_drift"}]))
    assert refused == {"status": "error", "code": "invalid_transition",
                       "error": "ops[0]: a failure class tags a node that is neither accepted nor done"}
    assert "failure class" not in json.loads(await server.workmap_view(task_id=TASK, node="x"))["view"]


@pytest.mark.asyncio
async def test_the_tool_text_names_every_failure_class_and_the_page_that_defines_them():
    """The classes and their rules stand in the ops argument: the description, which Claude Code cuts
    at 2,048 characters, only names the field, so that it keeps its room."""
    from pathlib import Path

    tool = {tool.name: tool for tool in await server.mcp.list_tools()}["workmap_update"]
    argument = tool.inputSchema["properties"]["ops"]["description"]
    pointer = "docs/workmap-plan.md#failure-classes"
    assert pointer in argument and "never a gate" in argument and "invalid_transition" in argument
    assert "before the node's next package, which clears it, as acceptance and done do" in argument
    description = " ".join(tool.description.split())
    assert "update_node also takes failure_class (see ops): triage, never a gate." in description
    # The bound of tests/test_read_history_size.py, counted as Python 3.11 serves the text.
    import sys
    stripped_indent = 4 * tool.description.count("\n") if sys.version_info >= (3, 13) else 0
    assert len(tool.description) + stripped_indent < 2_048
    page = (Path(__file__).resolve().parents[1] / "docs" / "workmap-plan.md").read_text(encoding="utf-8")
    assert "\n### Failure classes\n" in page
    for failure_class in FAILURE_CLASSES:
        assert failure_class in argument and failure_class not in description, failure_class
        assert f"\n| `{failure_class}` | " in page, failure_class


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
    assert "carry {from, except?}" in docstring and "carry copies another map's open nodes (see ops)" in docstring
    assert "unknown_map" in docstring
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    ops = tools["workmap_update"].inputSchema["properties"]["ops"]["description"]
    assert "which is only read" in ops and "without contract or result" in ops and "One carry per call" in ops
    assert "in replan and was, the copied nodes to look at before they run" in ops
    assert "close `from` with expected_revision=carried.revision, the first part's after a carry in parts." in ops
    assert "workspace" in tools["get_subagent_context"].inputSchema["properties"]


@pytest.mark.asyncio
async def test_the_update_description_fits_claude_codes_limit():
    """The bound of tests/test_read_history_size.py: Claude Code cuts a description at 2,048 characters,
    and the last sentence of this one names the error codes."""
    description = {tool.name: tool for tool in await server.mcp.list_tools()}["workmap_update"].description
    stripped_indent = 4 * description.count("\n") if sys.version_info >= (3, 13) else 0
    assert len(description) + stripped_indent < 2_048
    assert description.rstrip().endswith("unsafe_store, update_in_progress, workspace), error}.")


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


@pytest.mark.asyncio
async def test_a_stored_result_s_evidence_is_sampled_by_its_hash(served):
    """detail="evidence" (#999) end to end; tests/test_workmap_evidence.py holds the rest."""
    store = WorkmapStore(served)
    store.apply(TASK, [{"op": "add_node", "id": "x", "title": "X"}])
    store.record_prepared(TASK, "x", contract_revision="a" * 64, attempt_id="1", complexity=None)
    text = "\n".join(["task: task-1", "attempt: 1", "contract: aaaaaaaaaaaa", "status: completed", "",
                      "## summary", "Read it.", "", "## conclusions", "- It holds.[^e1]", "", "## evidence",
                      "[^e1]: src/app.py:1 — the line"])
    sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    store.record_result(TASK, "x", contract_revision="a" * 64, attempt_id="1", text=text, sha256=sha256,
                        outcome={"status": "validated", "level": "V1", "summary": "Read"}, handback="line")
    shown = json.loads(await server.workmap_view(task_id=TASK, node="x", detail="evidence"))
    assert shown["mode"] == "evidence" and shown["result_type"] == "research" and shown["result_sha256"] == sha256
    assert shown["sample"] == [{"id": "e1", "reference": "src/app.py:1", "description": "the line",
                                "cited_by": ["conclusion 1: It holds."], "cited_by_total": 1}]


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
    from pathlib import Path

    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    description = " ".join(tools["workmap_view"].description.split())
    assert description.startswith("Read work maps without their stage results")
    # The link names a map (#1132): a bare #workmap opened the one that any thread changed last.
    assert ("end each answer's footer with ` · [Work map](<url>#workmap/<task id>)`, <url> being the footer's "
            "Agents-Core link and <task id> the task id of the map this thread wrote for its own work (by convention "
            "thread-<first 8 characters of the session id>), else of the map it changed last; add nothing if the footer "
            "has no such link.") in description
    assert "map_url" not in description and "map_url" not in tools["workmap_update"].description
    assert "one line each with its title" in description
    plan = (Path(__file__).resolve().parents[1] / "docs" / "workmap-plan.md").read_text(encoding="utf-8")
    assert "` · [Work map](<url>#workmap/<task id>)`" in plan and "[Work map](<url>#workmap)" not in plan


@pytest.mark.asyncio
async def test_the_view_description_fits_claude_codes_limit():
    """Every interpreter serves this one alike: protocol_text.tool_description strips the docstring's indent."""
    tool = {tool.name: tool for tool in await server.mcp.list_tools()}["workmap_view"]
    assert "\n    " not in tool.description and len(tool.description) < 2_048
    assert tool.description.endswith("it carries result_sha256 and result_chars instead.")
    # What a short view drops stands in the argument that makes it short, which the cut does not reach.
    assert "the summaries are dropped first" in tool.inputSchema["properties"]["budget"]["description"]


def _stripped_indent(description):
    """What an interpreter before 3.13 adds to a tool's description: the docstring's indent, which counts
    toward the 2,048 characters at which Claude Code cuts it."""
    import sys

    return 4 * description.count("\n") if sys.version_info >= (3, 13) else 0


@pytest.mark.asyncio
async def test_set_title_names_the_map_where_maps_are_listed_and_its_description_fits(served):
    ordinary = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"}]))
    assert json.loads(await server.workmap_view())["view"] == "task-1 · revision 2 · Ship it · planned 1"
    named = json.loads(await server.workmap_update(task_id=TASK, ops=[{"op": "set_title", "title": "Release 26.12"}]))
    assert set(named) == set(ordinary) and (named["status"], named["revision"], named["changed"]) == ("applied", 3, ["goal"])
    assert json.loads(await server.workmap_view())["view"] == "task-1 · revision 3 · Release 26.12 · planned 1"
    refused = json.loads(await server.workmap_update(task_id=TASK, ops=[{"op": "set_title", "title": "t" * 121}]))
    assert refused == {"status": "error", "code": "invalid_request", "error": "ops[0].title is 121 characters; at most 120"}
    tool = {tool.name: tool for tool in await server.mcp.list_tools()}["workmap_update"]
    # The description only lists the operation; what a title is and when to set it stand in the ops argument.
    assert "; set_title {title} (see ops); close {}" in " ".join(tool.description.split())
    assert len(tool.description) + _stripped_indent(tool.description) < 2_048
    argument = tool.inputSchema["properties"]["ops"]["description"]
    for phrase in ("set_title names the map wherever maps are listed, in at most 120 characters",
                   "until it has a title, the goal's stands in",
                   "A chat gives its map the chat's own title, without a status sign, and again when the chat is renamed.",
                   "The browser's tab and history show it, so no secret belongs in it."):  # no text of a map is searched for one
        assert phrase in argument, phrase


@pytest.mark.asyncio
async def test_done_through_the_tool_answers_as_any_update_and_its_description_fits(served):
    import sys

    ordinary = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "merged", "title": "Merged before the map"}]))
    applied = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "update_node", "id": "merged", "status": "done", "reason": "Merged by hand",
         "ref": "IEZhu/Agents#912"}]))
    assert set(applied) == set(ordinary)  # the answer of any other update
    assert (applied["status"], applied["revision"], applied["changed"]) == ("applied", 4, ["merged"])
    refused = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "update_node", "id": "merged", "status": "done", "reason": "Merged by hand"}]))
    assert refused == {"status": "error", "code": "invalid_request", "error": "ops[0].ref is required text"}
    node = json.loads(await server.workmap_view(task_id=TASK, node="merged"))["view"]
    assert "[done outside V0]" in node and "ref: IEZhu/Agents#912" in node
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    description = tools["workmap_update"].description
    assert "planned, accepted, done, refuted" in " ".join(description.split())
    # Claude Code cuts a tool description at 2,048 characters; from 3.13 the docstring's indent is
    # stripped, so it is added back to hold an older interpreter to the same limit.
    stripped_indent = 4 * description.count("\n") if sys.version_info >= (3, 13) else 0
    assert len(description) + stripped_indent < 2_048


@pytest.mark.asyncio
async def test_done_during_the_services_update_is_refused_with_its_code(served, service_state_dir):
    await server.workmap_update(task_id=TASK, ops=[{"op": "add_node", "id": "merged", "title": "Merged"}])
    (service_state_dir / "transaction.json").write_text("{}")  # the update has not committed yet
    done = {"op": "update_node", "id": "merged", "status": "done", "reason": "Merged by hand", "ref": "IEZhu/Agents#912"}
    refused = json.loads(await server.workmap_update(task_id=TASK, ops=[done]))
    assert (refused["status"], refused["code"]) == ("error", "update_in_progress")
    assert "update_in_progress" in {tool.name: tool for tool in await server.mcp.list_tools()}[
        "workmap_update"].description
    (service_state_dir / "transaction.json").unlink()
    assert json.loads(await server.workmap_update(task_id=TASK, ops=[done]))["status"] == "applied"

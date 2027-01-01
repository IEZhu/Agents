"""Binding packages to work-map nodes, and the submission a worker makes itself."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

import src.server as server
from src import safe_store, transcript_usage
from src.engine import config as engine_config
from src.engine.subagent_validation import IDENTITY_FIELDS, diagnostic, names_another_contract
from src.schemas.subagent import MAX_RESULT_CHARS
from src.workmap import store as store_module
from src.workmap.store import WorkmapStore, map_key
from src.workmap.view import render_node
from tests.test_subagent import prepared, request, worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_artifacts import artifact_worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_exchange import (COUNTED, SECRET, append_records, assistant_record, call, counted_transcript,
                                          handback_call, stamped_running_transcript, text_result, write_records)

TASK = "task-1"


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    WorkmapStore(tmp_path).apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "map-code", "title": "Map the code"},
        {"op": "add_node", "id": "write", "title": "Write it"},
        {"op": "add_edge", "from": "write", "to": "map-code", "type": "depends_on"}])
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_a_bound_package_marks_its_node_prepared_and_binds_the_workspace(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    assert receipt["status"] == "prepared"
    node = WorkmapStore(served).load(TASK).nodes["map-code"]
    assert node["status"] == "prepared" and node["refs"]["contract_revision"] == receipt["contract_revision"]
    stored = json.loads((server.subagent_exchange.exchange_dir()
                         / f"{receipt['contract_revision']}.contract.json").read_text())
    assert stored["workmap"] == {"node": "map-code", "root": str(served)}


@pytest.mark.asyncio
async def test_a_goal_node_is_refused_before_any_package_is_written(worker_tree, served):
    refused = await call("get_subagent_context", request(workmap_node="goal"))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "node_not_preparable"


@pytest.mark.asyncio
async def test_workmap_inputs_need_a_node_and_a_settled_input(worker_tree, served):
    without_node = await call("get_subagent_context", request(workmap_inputs=["map-code"]))
    assert without_node["errors"][0]["code"] == "invalid_request"
    unsettled = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert unsettled["errors"][0]["code"] == "input_not_ready"


@pytest.mark.asyncio
async def test_a_settled_input_is_pinned_as_an_artifact(artifact_worker_tree, served):
    store = WorkmapStore(served)
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text="mapped code",
                        sha256=hashlib.sha256(b"mapped code").hexdigest(), handback="line",
                        outcome={"status": "validated", "level": "V2", "summary": "Mapped",
                                 "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None,
                                 "limitations": 0})
    receipt = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert receipt["status"] == "prepared"
    package = open(receipt["context_path"], encoding="utf-8").read()
    assert "### Pinned artifacts" in package and "Stored result of work-map node map-code" in package


def text_result_for(receipt):
    """A completed generic text result for a receipt: summary "Checked the log path.", one passed check."""
    package = SimpleNamespace(task_id=receipt["task_id"], attempt_id=receipt["attempt_id"],
                              contract_revision=receipt["contract_revision"],
                              contract=SimpleNamespace(result_type="generic"))
    return text_result(package)


@pytest.mark.asyncio
async def test_a_worker_submission_is_recorded_on_its_node(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    package_text = open(receipt["context_path"], encoding="utf-8").read()
    assert "submitted task-1/map-code" in package_text
    assert "Submit the result and reply exactly as it says." in receipt["launch"]
    result = text_result_for(receipt)
    validated = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                        "result": result})
    assert validated["valid"] is True
    assert validated["workmap"] == {"task_id": TASK, "node": "map-code", "status": "validated",
                                    "level": "V2", "revision": 7, "duplicate": False}
    node = WorkmapStore(served).load(TASK).nodes["map-code"]
    assert node["summary"] == "Checked the log path." and node["handback"] == "line"
    assert WorkmapStore(served).result_text(TASK, "map-code") == result


@pytest.mark.asyncio
async def test_a_different_second_submission_is_refused(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    first = text_result_for(receipt)
    await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": first})
    second = first.replace("Checked the log path.", "Checked another path.")
    refused = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                      "result": second})
    assert refused["valid"] is True and refused["errors"] == []
    assert refused["workmap"]["refused"] == "already_submitted"
    assert refused["workmap"]["task_id"] == TASK and refused["workmap"]["node"] == "map-code"
    assert refused["workmap"]["status"] == "validated"  # what the map holds, not what was refused


@pytest.mark.asyncio
async def test_a_result_for_a_superseded_attempt_is_refused_as_stale_but_stays_valid(worker_tree, served):
    first = await call("get_subagent_context", request(workmap_node="map-code"))
    await call("get_subagent_context", request(workmap_node="map-code", attempt_id="2"))
    stale = await call("workmap_submit", {"contract_revision": first["contract_revision"],
                                                    "result": text_result_for(first)})
    assert stale["valid"] is True and stale["workmap"]["refused"] == "stale_contract"
    assert WorkmapStore(served).result_text(TASK, "map-code") is None


@pytest.mark.asyncio
async def test_a_result_for_a_node_the_parent_settled_is_refused_but_stays_valid(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "status": "refuted",
                                       "reason": "Decided"}])
    refused = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                      "result": text_result_for(receipt)})
    assert refused["valid"] is True and refused["workmap"]["refused"] == "node_not_open"
    assert refused["workmap"]["status"] == "refuted"


@pytest.mark.asyncio
async def test_a_recorded_submission_carries_no_refusal(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    validated = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                        "result": text_result_for(receipt)})
    assert "refused" not in validated["workmap"]


@pytest.mark.asyncio
async def test_the_package_states_the_submission_rules(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    package = " ".join(open(receipt["context_path"], encoding="utf-8").read().split())
    revision = receipt["contract_revision"]
    for sentence in ("Submit only your finished result: the first valid submission is final.",
                     f'workmap_submit(contract_revision="{revision}", result=<your complete result text>)',
                     "If workmap.refused is already_submitted, stale_contract or node_not_open, do not "
                     "resubmit; reply with one line: not recorded task-1/map-code <that code>.",
                     "If it is workmap_unavailable, store_full, unsafe_store, unknown_map, key_collision or "
                     "any other code, submit the same result once more; if it is refused again, reply with "
                     "the full result, so the parent can validate it by result_ref.",
                     "If the call cannot reach the server, wait about a minute and try once more; if it "
                     "still fails, reply with the full result."):
        assert sentence in package, sentence
    assert "validate_subagent_result(" not in package
    unbound = await call("get_subagent_context", request())
    text = open(unbound["context_path"], encoding="utf-8").read()
    assert "If it answers contract_unknown, reply with your result unchecked." in text
    assert f'validate_subagent_result(contract_revision="{unbound["contract_revision"]}"' in text
    assert "workmap_submit" not in text


@pytest.mark.asyncio
async def test_an_invalid_submission_is_counted(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    invalid = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                      "result": "not a result"})
    assert invalid["valid"] is False and "workmap" not in invalid
    assert WorkmapStore(served).load(TASK).invalid == {receipt["contract_revision"]: 1}


@pytest.mark.asyncio
async def test_validating_the_one_line_hand_back_of_a_recorded_node_leaves_the_node_alone(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    validated = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                        "result": text_result_for(receipt)})
    line = f"submitted {TASK}/map-code {validated['result_sha256'][:12]} validated"
    invalid = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                      "result": line})
    assert invalid["valid"] is False and "workmap" not in invalid
    workmap = WorkmapStore(served).load(TASK)
    assert workmap.invalid == {} and workmap.nodes["map-code"]["status"] == "validated"


@pytest.mark.asyncio
async def test_an_inline_contract_never_records_on_a_map(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    stored = server.subagent_exchange.load_contract(receipt["contract_revision"])
    validated = await call("validate_subagent_result", {"contract": stored, "result": text_result_for(receipt)})
    assert validated["valid"] is True and "workmap" not in validated
    refused = await call("workmap_submit", {"contract": stored, "result": text_result_for(receipt)})
    assert refused["valid"] is False and refused["errors"][0]["code"] == "extra_forbidden"
    node = WorkmapStore(served).load(TASK).nodes["map-code"]
    assert node["status"] == "prepared"
    assert WorkmapStore(served).result_text(TASK, "map-code") is None


def map_bytes(served):
    return {path.name: path.read_bytes() for path in (served / "data" / "workmap").iterdir()}


@pytest.mark.asyncio
async def test_validating_a_bound_contract_records_nothing(worker_tree, served, tmp_path):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    before = map_bytes(served)
    result_file = tmp_path / "handback.md"
    result_file.write_bytes(text_result_for(receipt).encode("utf-8"))
    for arguments in ({"result": text_result_for(receipt)}, {"result_ref": str(result_file)},
                      {"result": "not a result"}):
        response = await call("validate_subagent_result", {"contract_revision": receipt["contract_revision"],
                                                           **arguments})
        assert "workmap" not in response
    assert map_bytes(served) == before
    workmap = WorkmapStore(served).load(TASK)
    assert workmap.nodes["map-code"]["status"] == "prepared" and workmap.invalid == {}


@pytest.mark.asyncio
async def test_workmap_submit_records_the_first_valid_submission_and_refuses_a_second(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    first = text_result_for(receipt)
    recorded = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": first})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    assert "refused" not in recorded["workmap"] and recorded["workmap"]["duplicate"] is False
    again = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": first})
    assert again["workmap"]["duplicate"] is True
    second = first.replace("Checked the log path.", "Checked another path.")
    refused = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": second})
    assert refused["valid"] is True and refused["workmap"]["refused"] == "already_submitted"
    assert WorkmapStore(served).result_text(TASK, "map-code") == first


@pytest.mark.asyncio
async def test_workmap_submit_refuses_an_unbound_contract(worker_tree, served):
    receipt = await call("get_subagent_context", request())
    refused = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                            "result": text_result_for(receipt)})
    assert refused["valid"] is False and refused["errors"][0]["code"] == "workmap_unbound"
    unknown = await call("workmap_submit", {"contract_revision": "f" * 64, "result": "x"})
    assert unknown["valid"] is False and unknown["errors"][0]["code"] == "contract_unknown"


@pytest.mark.asyncio
async def test_a_bound_package_keeps_the_callers_own_manifest(artifact_worker_tree, served, monkeypatch):
    from tests.test_subagent_artifacts import manifest
    seen = []

    async def verified(ctx, value, workspace=None):
        seen.append((value, workspace))
        return value

    monkeypatch.setattr(server.artifact_tools, "verify_preparation", verified)
    pinned = manifest(task_id=TASK)
    receipt = await call("get_subagent_context", request(workmap_node="map-code", artifact_manifest=pinned,
                                                         workspace=str(served)))
    # The caller's manifest is verified in the workspace the map was found in (#1092).
    assert receipt["status"] == "prepared" and seen == [(pinned, str(served))]
    package = open(receipt["context_path"], encoding="utf-8").read()
    assert "### Pinned artifacts" in package
    stored = server.subagent_exchange.load_contract(receipt["contract_revision"])
    assert stored["artifact_manifest"]["manifest_id"] == pinned["manifest_id"]


@pytest.mark.asyncio
async def test_workmap_inputs_with_a_manifest_are_still_refused(artifact_worker_tree, served):
    from tests.test_subagent_artifacts import manifest
    refused = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                         artifact_manifest=manifest(task_id=TASK)))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["file", "inline"])
async def test_a_bound_package_that_cannot_be_stored_is_refused_for_either_delivery(worker_tree, served,
                                                                                    monkeypatch, delivery):
    def unwritable(package):
        raise OSError("disk full")

    monkeypatch.setattr(server.subagent_exchange, "store", unwritable)
    refused = await call("get_subagent_context", request(workmap_node="map-code", delivery=delivery))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "exchange_unwritable"
    assert WorkmapStore(served).load(TASK).nodes["map-code"]["status"] == "planned"


@pytest.mark.asyncio
async def test_an_unbound_inline_package_still_falls_back_when_the_store_fails(worker_tree, served, monkeypatch):
    def unwritable(package):
        raise OSError("disk full")

    monkeypatch.setattr(server.subagent_exchange, "store", unwritable)
    package = await call("get_subagent_context", request(delivery="inline"))
    assert package["status"] == "prepared" and "contract" in package


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["record_result", "record_invalid"])
async def test_an_unreadable_map_is_reported_not_raised(worker_tree, served, monkeypatch, method):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(WorkmapStore, method, broken)
    result = text_result_for(receipt) if method == "record_result" else "not a result"
    response = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                       "result": result})
    if method == "record_result":
        assert response["valid"] is True and response["errors"] == []
        assert response["workmap"]["refused"] == "workmap_unavailable"
    else:
        assert response["valid"] is False and "workmap" not in response
        assert response["errors"] and "workmap_unavailable" not in {item["code"] for item in response["errors"]}


@pytest.mark.asyncio
async def test_identical_bound_arguments_cannot_reopen_an_attempt_that_has_a_result(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    partial = text_result_for(receipt).replace("status: completed", "status: partial") + (
        "\n\n## remaining_work\n- Fix the second logger")
    recorded = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                       "result": partial})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "needs_attention"
    again = await call("get_subagent_context", request(workmap_node="map-code"))
    assert again["status"] == "error" and again["errors"][0]["code"] == "attempt_reused"
    assert WorkmapStore(served).load(TASK).nodes["map-code"]["status"] == "needs_attention"
    fresh = await call("get_subagent_context", request(workmap_node="map-code", attempt_id="2"))
    assert fresh["status"] == "prepared"


@pytest.mark.asyncio
async def test_identical_bound_arguments_cannot_reopen_an_attempt_at_the_invalid_limit(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    for _ in range(5):
        await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                "result": "not a result"})
    again = await call("get_subagent_context", request(workmap_node="map-code"))
    assert again["status"] == "error" and again["errors"][0]["code"] == "attempt_reused"


@pytest.mark.asyncio
async def test_identical_bound_arguments_while_prepared_are_still_accepted(worker_tree, served):
    first = await call("get_subagent_context", request(workmap_node="map-code"))
    again = await call("get_subagent_context", request(workmap_node="map-code"))
    assert again["status"] == "prepared" and again["contract_revision"] == first["contract_revision"]


@pytest.mark.asyncio
async def test_identical_bound_arguments_on_a_later_day_need_a_new_attempt(worker_tree, served, server_clock):
    """#869: a contract holds the day of its preparation, so an unchanged request has another
    revision on a later day. The map keeps one contract per attempt: that request replaces neither
    a prepared attempt, whose worker still submits, nor a finished one, and a new attempt_id is
    prepared as on any day."""
    first = await call("get_subagent_context", request(workmap_node="map-code"))
    server_clock(datetime(2026, 12, 8, 0, 5, tzinfo=timezone(timedelta(hours=1))))
    while_prepared = await call("get_subagent_context", request(workmap_node="map-code"))
    assert while_prepared["status"] == "error", while_prepared
    assert while_prepared["errors"][0]["code"] == "attempt_reused"
    assert "new attempt_id" in while_prepared["errors"][0]["message"]
    assert node_of(served)["refs"]["contract_revision"] == first["contract_revision"]
    partial = text_result_for(first).replace("status: completed", "status: partial") + (
        "\n\n## remaining_work\n- Fix the second logger")
    recorded = await submit_text(first, partial)
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "needs_attention", recorded
    finished = await call("get_subagent_context", request(workmap_node="map-code"))
    assert finished["status"] == "error" and finished["errors"][0]["code"] == "attempt_reused", finished
    assert node_of(served)["refs"]["contract_revision"] == first["contract_revision"]
    fresh = await call("get_subagent_context", request(workmap_node="map-code", attempt_id="2"))
    assert fresh["status"] == "prepared" and fresh["contract_revision"] != first["contract_revision"]
    assert "\nprepared: 2026-12-08 (UTC+01:00)\n" in open(fresh["context_path"], encoding="utf-8").read()


def node_of(served, name="map-code"):
    return WorkmapStore(served).load(TASK).nodes[name]


async def submit_text(receipt, text):
    return await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                   "result": text})


@pytest.mark.asyncio
async def test_a_partial_result_records_its_status_and_the_next_tier(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    text = text_result_for(receipt).replace("status: completed", "status: partial") + (
        "\n\n## remaining_work\n- Fix the second logger")
    recorded = await submit_text(receipt, text)
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "needs_attention"
    node = node_of(served)
    assert node["result_status"] == "partial" and node["question"] is None
    assert node["escalation"] == {"complexity": "standard", "tier": "standard", "reason": "status_partial"}


@pytest.mark.asyncio
async def test_a_failed_result_records_its_status_and_the_next_tier(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    text = text_result_for(receipt).replace("status: completed", "status: failed") + (
        "\n\n## limitations\n- The file could not be read")
    await submit_text(receipt, text)
    node = node_of(served)
    assert node["status"] == "needs_attention" and node["result_status"] == "failed"
    assert node["escalation"] == {"complexity": "standard", "tier": "standard", "reason": "status_failed"}


@pytest.mark.asyncio
async def test_an_input_required_result_records_its_question_cut_to_300(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    text = text_result_for(receipt).replace("status: completed", "status: input_required")
    text = text.replace("\n\n## summary", "\nquestion: " + "Which branch? " * 60 + "\n\n## summary", 1)
    await submit_text(receipt, text)
    node = node_of(served)
    assert node["result_status"] == "input_required" and node["status"] == "needs_attention"
    assert node["question"].startswith("Which branch?") and len(node["question"]) == 300
    assert node["question"].endswith("…") and node["escalation"] is None


@pytest.mark.asyncio
async def test_a_failed_check_records_the_next_tier(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    text = text_result_for(receipt).replace("- passed: Read the code.", "- failed: Read the code.")
    recorded = await submit_text(receipt, text)
    assert recorded["workmap"]["status"] == "needs_attention"
    node = node_of(served)
    assert node["result_status"] == "completed" and node["checks"]["failed"] == 1
    assert node["escalation"] == {"complexity": "standard", "tier": "standard", "reason": "check_failed"}


@pytest.mark.asyncio
async def test_a_correction_round_on_a_recorded_result_reaches_acceptance_through_a_new_attempt(worker_tree, served):
    """The first valid result is final, so a correction under the same contract changes nothing, and a node
    that needs attention is accepted only with a reason its recorded result stands. Every refusal names the
    new attempt, and only a result written under that attempt's contract is taken."""
    way = "which the parent prepares: call get_subagent_context for the node with a new attempt_id"

    async def accept():
        return json.loads(await server.workmap_update(task_id=TASK, ops=[
            {"op": "update_node", "id": "map-code", "status": "accepted"}]))

    first = await call("get_subagent_context", request(workmap_node="map-code"))
    corrected = text_result_for(first)
    recorded = await submit_text(first, corrected.replace("- passed: Read the code.", "- failed: Read the code."))
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "needs_attention"
    refused = await submit_text(first, corrected)
    assert refused["valid"] is True and refused["workmap"]["refused"] == "already_submitted"
    assert refused["workmap"]["status"] == "needs_attention" and way in refused["workmap"]["reason"]
    refused = await accept()
    assert refused["code"] == "invalid_request" and "a corrected result goes under a new attempt" in refused["error"]

    second = await call("get_subagent_context", request(workmap_node="map-code", attempt_id="2"))
    assert second["status"] == "prepared"
    stale = await submit_text(first, corrected)
    assert stale["workmap"]["refused"] == "stale_contract"
    assert "no longer its current attempt" in stale["workmap"]["reason"]
    old_text = await submit_text(second, corrected)  # it still names the first attempt
    assert old_text["valid"] is False
    assert {error["code"] for error in old_text["errors"]} == {"identity_mismatch"}
    taken = await submit_text(second, text_result_for(second))
    assert taken["workmap"]["status"] == "validated" and "reason" not in taken["workmap"]
    assert (await accept())["status"] == "applied"
    assert node_of(served)["status"] == "accepted"


@pytest.mark.asyncio
async def test_a_result_whose_failed_check_stands_is_accepted_with_a_reason_and_feeds_its_dependant(
        artifact_worker_tree, served):
    """A failed check can be the finding itself, which an honest second attempt would only repeat. The
    parent accepts the result as recorded, and the next worker gets that very text as its input."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    text = text_result_for(receipt).replace("- passed: Read the code.", "- failed: Read the code.")
    assert (await submit_text(receipt, text))["workmap"]["status"] == "needs_attention"
    dependant = request(workmap_node="write", workmap_inputs=["map-code"])
    assert (await call("get_subagent_context", dependant))["errors"][0]["code"] == "input_not_ready"
    accepted = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "update_node", "id": "map-code", "status": "accepted", "reason": "The failed check is the finding"}]))
    assert accepted["status"] == "applied"
    record = json.loads(await server.workmap_view(task_id=TASK, node="map-code"))["view"]
    assert "[accepted V0]" in record and "reason: The failed check is the finding" in record
    assert "failed 1" in record  # the check stays failed on the record
    prepared = await call("get_subagent_context", dependant)
    assert prepared["status"] == "prepared"
    package = open(prepared["context_path"], encoding="utf-8").read()
    assert "Stored result of work-map node map-code" in package
    assert node_of(served, "write")["refs"]["inputs"] == {"map-code": hashlib.sha256(text.encode()).hexdigest()}
    late = await submit_text(receipt, text_result_for(receipt))  # the recorded result is still final
    assert late["workmap"]["refused"] == "already_submitted" and late["workmap"]["status"] == "accepted"


@pytest.mark.asyncio
async def test_a_refusal_the_store_may_lift_names_no_path_of_it(worker_tree, served, monkeypatch):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    size = (served / "data" / "workmap" / f"{map_key(TASK)}.jsonl").stat().st_size
    monkeypatch.setattr("src.workmap.store.MAX_STORE_BYTES", size)  # the map still reads and takes no event
    refused = await submit_text(receipt, text_result_for(receipt))
    assert refused["workmap"]["refused"] == "store_full" and "reason" not in refused["workmap"]
    assert str(served) not in json.dumps(refused)


@pytest.mark.asyncio
async def test_a_result_without_a_passed_check_is_validated_at_v1(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    text = text_result_for(receipt).replace("- passed: Read the code.", "- not_run: Read the code.")
    recorded = await submit_text(receipt, text)
    assert recorded["workmap"]["status"] == "validated" and recorded["workmap"]["level"] == "V1"
    node = node_of(served)
    assert node["result_status"] == "completed" and node["escalation"] is None


@pytest.mark.asyncio
async def test_a_result_read_from_a_file_is_recorded_as_a_full_handback(worker_tree, served, tmp_path):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    path = tmp_path / "handback.md"
    path.write_text(text_result_for(receipt), encoding="utf-8")
    recorded = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                       "result_ref": str(path)})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    node = node_of(served)
    assert node["handback"] == "full" and node["result_status"] == "completed"


@pytest.mark.asyncio
async def test_a_running_transcript_is_no_invalid_submission(worker_tree, served, tmp_path):
    """#955: workmap_submit reads result_ref as validate_subagent_result does, so a worker that still
    runs answers result_ref_empty and is not counted toward the node's invalid limit; its hand-back is
    then recorded as the node's full result."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    transcript = write_records(tmp_path / "agent-a1.jsonl", stamped_running_transcript())
    by_reference = {"contract_revision": receipt["contract_revision"], "result_ref": str(transcript)}
    waiting = await call("workmap_submit", by_reference)
    assert [error["code"] for error in waiting["errors"]] == ["result_ref_empty"] and "workmap" not in waiting
    workmap = WorkmapStore(served).load(TASK)
    assert workmap.invalid == {} and workmap.nodes["map-code"]["status"] == "prepared"
    append_records(transcript, assistant_record("m2", handback_call(text_result_for(receipt)), stop_reason="tool_use"))
    recorded = await call("workmap_submit", by_reference)
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    assert node_of(served)["handback"] == "full" and WorkmapStore(served).load(TASK).invalid == {}


@pytest.mark.asyncio
async def test_the_invalid_limit_records_the_next_tier_and_the_last_codes(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    for _ in range(5):
        await submit_text(receipt, "not a result")
    node = node_of(served)
    assert node["status"] == "needs_attention"
    assert node["escalation"] == {"complexity": "standard", "tier": "standard", "reason": "invalid_result"}
    events = WorkmapStore(served)._read(f"{map_key(TASK)}.jsonl")
    assert [event["escalation"] for event in events if event["op"] == "invalid"] == (
        [{"complexity": "standard", "tier": "standard", "reason": "invalid_result"}] * 5)


@pytest.mark.asyncio
async def test_the_node_record_shows_the_complexity_a_new_attempt_passes(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="standard",
                                                         client="claude"))
    text = text_result_for(receipt).replace("status: completed", "status: partial") + (
        "\n\n## remaining_work\n- Fix the second logger")
    await submit_text(receipt, text)
    assert node_of(served)["escalation"] == {"complexity": "high", "tier": "inherit", "reason": "status_partial"}
    viewed = json.loads(await server.workmap_view(task_id=TASK, node="map-code"))
    # The map stores its events with sorted keys; the record names every key the escalation holds.
    assert "escalation: complexity high, reason status_partial, tier inherit" in viewed["view"].splitlines()


def settle_map_code(served, text="mapped code"):
    store = WorkmapStore(served)
    sha = hashlib.sha256(text.encode()).hexdigest()
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text=text, sha256=sha,
                        handback="line", outcome={"status": "validated", "level": "V2", "summary": "Mapped",
                                                  "checks": {"passed": 1, "failed": 0, "not_run": 0},
                                                  "findings": None, "limitations": 0})
    return sha


@pytest.fixture
def nothing_published(monkeypatch):
    async def published(*args, **kwargs):
        raise AssertionError("an input was published before the request was checked")

    monkeypatch.setattr(server.workmap_binding, "_pin", published)


@pytest.mark.asyncio
@pytest.mark.parametrize("inputs", [[], [f"n{index}" for index in range(11)], ["map-code", "map-code"]])
async def test_workmap_inputs_are_checked_before_anything_is_published(worker_tree, served, nothing_published,
                                                                       inputs):
    settle_map_code(served)
    refused = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=inputs))
    assert refused["status"] == "error"
    assert refused["errors"][0]["path"].startswith("$.workmap_inputs")


@pytest.mark.asyncio
async def test_a_request_that_fails_its_own_checks_publishes_nothing(worker_tree, served, nothing_published):
    settle_map_code(served)
    refused = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                         max_skills=99))
    assert refused["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["check_preparable", "record_prepared"])
async def test_an_unreadable_map_while_preparing_is_a_diagnostic(worker_tree, served, monkeypatch, method):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(WorkmapStore, method, broken)
    refused = await call("get_subagent_context", request(workmap_node="map-code"))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "workmap_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError("down"), ValueError("bad"), ValidationError.from_exception_data("x", [])])
async def test_a_failing_artifact_service_while_pinning_is_a_diagnostic(artifact_worker_tree, served,
                                                                        monkeypatch, failure):
    settle_map_code(served)

    async def broken(ctx, client=None):
        raise failure

    monkeypatch.setattr(server.artifact_tools, "resolve_service", broken)
    refused = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "artifact_unavailable"


@pytest.mark.asyncio
async def test_the_prepared_event_records_the_pinned_inputs(artifact_worker_tree, served):
    sha = settle_map_code(served)
    receipt = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert receipt["status"] == "prepared"
    events = WorkmapStore(served)._read(f"{map_key(TASK)}.jsonl")
    prepared = [event for event in events if event["op"] == "prepared" and event["id"] == "write"]
    assert prepared[0]["inputs"] == {"map-code": sha}
    plain = [event for event in events if event["op"] == "prepared" and event["id"] == "map-code"]
    assert "inputs" not in plain[0]


def add_verifier(served):
    WorkmapStore(served).apply(TASK, [{"op": "add_node", "id": "check", "title": "Check the map"},
                                      {"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])


@pytest.mark.asyncio
async def test_a_node_that_verifies_others_is_prepared_only_as_a_review(worker_tree, served):
    add_verifier(served)
    refused = await call("get_subagent_context", request(workmap_node="check", result_type="implementation"))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "invalid_request"
    assert "review" in refused["errors"][0]["message"]
    assert WorkmapStore(served).load(TASK).nodes["check"]["status"] == "planned"
    default = await call("get_subagent_context", request(workmap_node="check"))
    assert default["errors"][0]["code"] == "invalid_request"
    accepted = await call("get_subagent_context", request(workmap_node="check", result_type="review"))
    assert accepted["status"] == "prepared"
    assert WorkmapStore(served).load(TASK).nodes["check"]["status"] == "prepared"


@pytest.mark.asyncio
async def test_a_node_without_verifies_edges_still_takes_any_result_type(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", result_type="implementation"))
    assert receipt["status"] == "prepared"


REVIEW_FINDING = {"low": "## findings\n- low src/app.py:12 — A nit.[^e1]\n  fix: Rename it.",
                  "high": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("severity, status, level", [("low", "verified", "V3"), ("high", "disputed", "V2")])
async def test_a_pinned_verifier_result_applies_its_verdict_end_to_end(artifact_worker_tree, served,
                                                                       severity, status, level):
    settle_map_code(served)
    add_verifier(served)
    receipt = await call("get_subagent_context", request(workmap_node="check", workmap_inputs=["map-code"],
                                                         result_type="review"))
    assert receipt["status"] == "prepared"
    package = SimpleNamespace(task_id=receipt["task_id"], attempt_id=receipt["attempt_id"],
                              contract_revision=receipt["contract_revision"],
                              contract=SimpleNamespace(result_type="review"))
    text = text_result(package, payload=REVIEW_FINDING[severity])
    validated = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                        "result": text})
    assert validated["valid"] is True and validated["workmap"]["node"] == "check"
    assert node_of(served)["status"] == status and node_of(served)["level"] == level


@pytest.mark.asyncio
async def test_a_target_changed_after_the_verifier_was_prepared_gets_no_verdict_end_to_end(
        artifact_worker_tree, served):
    settle_map_code(served)
    add_verifier(served)
    receipt = await call("get_subagent_context", request(workmap_node="check", workmap_inputs=["map-code"],
                                                         result_type="review"))
    store = WorkmapStore(served)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    store.record_prepared(TASK, "map-code", contract_revision="c" * 64, attempt_id="2", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="c" * 64, attempt_id="2", text="remapped",
                        sha256=hashlib.sha256(b"remapped").hexdigest(), handback="line",
                        outcome={"status": "validated", "level": "V2", "summary": "Remapped",
                                 "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None,
                                 "limitations": 0})
    package = SimpleNamespace(task_id=receipt["task_id"], attempt_id=receipt["attempt_id"],
                              contract_revision=receipt["contract_revision"],
                              contract=SimpleNamespace(result_type="review"))
    validated = await call("workmap_submit", {
        "contract_revision": receipt["contract_revision"], "result": text_result(package)})
    assert validated["valid"] is True
    assert node_of(served)["status"] == "validated"


@pytest.mark.asyncio
async def test_a_clean_review_records_no_findings_and_verifies_its_target_end_to_end(artifact_worker_tree,
                                                                                     served):
    settle_map_code(served)
    add_verifier(served)
    receipt = await call("get_subagent_context", request(workmap_node="check", workmap_inputs=["map-code"],
                                                         result_type="review"))
    package = SimpleNamespace(task_id=receipt["task_id"], attempt_id=receipt["attempt_id"],
                              contract_revision=receipt["contract_revision"],
                              contract=SimpleNamespace(result_type="review"))
    text = text_result(package)
    clean = text.replace(text[text.index("## findings"):text.index("## checks")], "")  # no findings section
    validated = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                        "result": clean})
    assert validated["valid"] is True and validated["workmap"]["status"] == "validated"
    assert node_of(served, "check")["findings"] == {}  # a review with no findings: {}, not None
    assert node_of(served)["status"] == "verified" and node_of(served)["level"] == "V3"


@pytest.mark.asyncio
async def test_a_generic_result_gives_no_verdict_through_a_verifies_edge_added_later_end_to_end(
        artifact_worker_tree, served):
    settle_map_code(served)
    WorkmapStore(served).apply(TASK, [{"op": "add_node", "id": "check", "title": "Check the map"}])
    receipt = await call("get_subagent_context", request(workmap_node="check", workmap_inputs=["map-code"]))
    assert receipt["status"] == "prepared"
    WorkmapStore(served).apply(TASK, [{"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])
    validated = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                        "result": text_result_for(receipt)})
    assert validated["valid"] is True and validated["workmap"]["status"] == "validated"
    assert node_of(served, "check")["findings"] is None
    assert node_of(served)["status"] == "validated" and node_of(served)["level"] == "V2"


@pytest.fixture
def two_roots(tmp_path, monkeypatch):
    """A stdio session whose client declares two MCP roots, each its own project."""
    roots = [tmp_path / "project-a", tmp_path / "project-b"]
    for root in roots:
        root.mkdir()
        (root / "CLAUDE.md").write_text("# Project\n", encoding="utf-8")
    for name in ("AGENTS_CLIENT_REPO_ROOT", "CLAUDE_PROJECT_DIR", "AGENTS_TRANSPORT"):
        monkeypatch.delenv(name, raising=False)
    engine_config._reset_client_repo_root_cache()
    ctx = SimpleNamespace(session=SimpleNamespace(
        check_client_capability=lambda _: True,
        list_roots=AsyncMock(return_value=SimpleNamespace(roots=[SimpleNamespace(uri=root.as_uri())
                                                                 for root in roots]))))
    yield ctx, [root.resolve() for root in roots]
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_a_session_with_two_roots_binds_the_map_of_the_workspace_it_names(worker_tree, two_roots):
    ctx, (first, second) = two_roots
    applied = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "map-code", "title": "Map the code"}], ctx=ctx, workspace=str(second)))
    assert applied["status"] == "applied" and applied["workspace"]["root"] == str(second)
    unnamed = (await server.get_subagent_context(**request(workmap_node="map-code"), ctx=ctx)).model_dump(
        mode="json")
    assert unnamed["status"] == "error" and unnamed["errors"][0]["code"] == "workspace"
    receipt = (await server.get_subagent_context(**request(workmap_node="map-code"), ctx=ctx,
                                                 workspace=str(second))).model_dump(mode="json")
    assert receipt["status"] == "prepared", receipt
    stored = server.subagent_exchange.load_contract(receipt["contract_revision"])
    assert stored["workmap"] == {"node": "map-code", "root": str(second)}
    assert WorkmapStore(second).load(TASK).nodes["map-code"]["status"] == "prepared"
    assert WorkmapStore(first).load(TASK) is None
    other = (await server.get_subagent_context(**request(workmap_node="map-code", attempt_id="2"), ctx=ctx,
                                               workspace=str(first))).model_dump(mode="json")
    assert other["status"] == "error" and other["errors"][0]["code"] == "unknown_map"


@pytest.mark.asyncio
async def test_the_tool_accepts_a_workspace_argument(worker_tree, served):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", workspace=str(served)))
    assert receipt["status"] == "prepared", receipt
    assert node_of(served)["refs"]["contract_revision"] == receipt["contract_revision"]


@pytest.mark.asyncio
async def test_a_retry_with_the_same_attempt_and_inputs_keeps_its_contract(artifact_worker_tree, served):
    settle_map_code(served)
    first = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    again = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert first["status"] == again["status"] == "prepared", (first, again)
    assert again["contract_revision"] == first["contract_revision"]
    assert node_of(served, "write")["refs"]["contract_revision"] == first["contract_revision"]
    renewed = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                          attempt_id="2"))
    assert renewed["status"] == "prepared" and renewed["contract_revision"] != first["contract_revision"]


@pytest.mark.asyncio
async def test_a_session_with_two_roots_pins_inputs_from_the_workspace_it_names(artifact_worker_tree, two_roots):
    ctx, (_, second) = two_roots
    applied = json.loads(await server.workmap_update(task_id=TASK, ops=[
        {"op": "add_node", "id": "map-code", "title": "Map the code"},
        {"op": "add_node", "id": "write", "title": "Write it"},
        {"op": "add_edge", "from": "write", "to": "map-code", "type": "depends_on"}], ctx=ctx,
        workspace=str(second)))
    assert applied["status"] == "applied", applied
    settle_map_code(second)
    receipt = (await server.get_subagent_context(**request(workmap_node="write", workmap_inputs=["map-code"]),
                                                 ctx=ctx, workspace=str(second))).model_dump(mode="json")
    assert receipt["status"] == "prepared", receipt
    assert WorkmapStore(second).load(TASK).nodes["write"]["refs"]["inputs"]


@pytest.mark.asyncio
async def test_a_bound_package_asks_for_the_receipt_not_also_for_the_full_result(worker_tree, served):
    bound = await call("get_subagent_context", request(workmap_node="map-code"))
    text = open(bound["context_path"], encoding="utf-8").read()
    assert "Reply with only a plain-text result" not in text and "It is the text you submit" in text
    unbound = await call("get_subagent_context", request(task_id="unbound-task"))
    assert "Reply with only a plain-text result" in open(unbound["context_path"], encoding="utf-8").read()


@pytest.mark.asyncio
async def test_a_retry_with_pinned_inputs_cannot_reopen_an_attempt_at_the_invalid_limit(artifact_worker_tree,
                                                                                         served):
    settle_map_code(served)
    receipt = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert receipt["status"] == "prepared", receipt
    for _ in range(5):
        await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": "not a result"})
    assert node_of(served, "write")["status"] == "needs_attention"
    again = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"]))
    assert again["status"] == "error" and again["errors"][0]["code"] == "attempt_reused", again


# --- usage counters and rejection codes on the node (#893) ---------------------------------------

USAGE_RECORD_KEYS = {"v", "op", "by", "at", "id", "contract_revision", "valid", "rejection_codes", "counters"}


@pytest.fixture(autouse=True)
def ledger_off_unless_asked(monkeypatch):
    """The ledger is on by default; these tests keep it off unless one asks for it."""
    monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", "0")


@pytest.fixture
def ledger(tmp_path, monkeypatch, ledger_off_unless_asked):
    """The usage ledger as an installation has it by default, on, kept in the test's directory."""
    path = tmp_path / "tiers" / "ledger.jsonl"
    monkeypatch.setattr(server.subagent_ledger, "ledger_path", lambda: path)
    monkeypatch.delenv("AGENTS_SUBAGENT_LEDGER")
    return path


def transcript_of(tmp_path, text, name="agent-a1.jsonl"):
    """A counted worker transcript whose reply is ``text``, in a directory whose name must never
    be kept either."""
    directory = tmp_path / f"worker-of-{SECRET}"
    directory.mkdir(exist_ok=True)
    counted_transcript(directory / name, text)
    return str(directory / name)


def log_of(served):
    return WorkmapStore(served)._read(f"{map_key(TASK)}.jsonl")


def usage_records(served):
    return [record for record in log_of(served) if record.get("op") == "usage"]


def without_usage(workmap):
    """A folded map as it is without its usage records: what they must leave untouched."""
    nodes = {node_id: {key: value for key, value in node.items() if key != "usage"}
             for node_id, node in workmap.nodes.items()}
    return workmap.revision, workmap.closed, nodes, workmap.invalid, workmap.invalid_codes, workmap.resulted


async def node_view(name="map-code"):
    return json.loads(await server.workmap_view(task_id=TASK, node=name))["view"].splitlines()


USAGE_LINE = ("usage (attempt 1): responses 3, input tokens 115, output tokens 360, cache read 6000, "
              "cache creation 50, tool calls 2, model claude-opus-5-5, duration 754 s · recorded with a "
              "result that was ")


@pytest.mark.asyncio
async def test_a_valid_submission_read_from_a_transcript_keeps_its_counters_on_the_node(worker_tree, served,
                                                                                         tmp_path):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    recorded = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                             "result_ref": transcript_of(tmp_path, text_result_for(receipt))})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    node = node_of(served)
    assert node["usage"] == [{"attempt_id": "1", "contract_revision": receipt["contract_revision"],
                              "valid": True, "rejection_codes": [], "counters": COUNTED}]
    assert node["handback"] == "full" and node["status"] == "validated"
    assert USAGE_LINE + "valid" in await node_view()
    # The fold the web view reads gives the node the same entry.
    assert WorkmapStore(served).history(TASK).workmap.nodes["map-code"]["usage"] == node["usage"]
    # The record is no event: the map's revision is the result's, and the other nodes hold no usage.
    assert WorkmapStore(served).load(TASK).revision == recorded["workmap"]["revision"]
    assert "usage" not in node_of(served, "write") and "usage" not in node_of(served, "goal")


@pytest.mark.asyncio
async def test_an_invalid_submission_read_from_a_transcript_keeps_its_counters_and_its_codes(worker_tree, served,
                                                                                              tmp_path):
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    rejected = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                             "result_ref": transcript_of(tmp_path, f"not a result, {SECRET}")})
    assert rejected["valid"] is False and "workmap" not in rejected
    codes = list(dict.fromkeys(error["code"] for error in rejected["errors"]))
    assert codes
    workmap = WorkmapStore(served).load(TASK)
    assert workmap.invalid == {receipt["contract_revision"]: 1}  # counted once, by its own event
    assert workmap.nodes["map-code"]["usage"] == [{
        "attempt_id": "1", "contract_revision": receipt["contract_revision"], "valid": False,
        "rejection_codes": codes, "counters": COUNTED}]
    assert USAGE_LINE + f"invalid (codes {', '.join(codes)})" in await node_view()
    # Nothing of the transcript but its counters is kept: not its text, its tool inputs or its path.
    stored = b"".join(path.read_bytes() for path in (served / "data" / "workmap").iterdir())
    assert SECRET.encode() not in stored and b"agent-a1" not in stored and str(tmp_path).encode() not in stored
    [record] = usage_records(served)
    assert set(record) == USAGE_RECORD_KEYS and "rev" not in record
    assert record["counters"] == COUNTED and record["rejection_codes"] == codes and record["id"] == "map-code"


@pytest.mark.asyncio
async def test_a_valid_result_keeps_only_counters_beside_what_the_node_already_held(worker_tree, served, tmp_path):
    """The stored row: the node's own fields and the result as before, and of the transcript only numbers."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code",
                                                         task=f"Map the code of {SECRET}"))
    await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                  "result_ref": transcript_of(tmp_path, text_result_for(receipt))})
    stored = b"".join(path.read_bytes() for path in (served / "data" / "workmap").iterdir())
    assert SECRET.encode() not in stored and b"agent-a1" not in stored and str(tmp_path).encode() not in stored
    [record] = usage_records(served)
    assert set(record) == USAGE_RECORD_KEYS
    assert {key: record[key] for key in ("op", "by", "id", "valid", "rejection_codes")} == {
        "op": "usage", "by": "server", "id": "map-code", "valid": True, "rejection_codes": []}
    assert record["contract_revision"] == receipt["contract_revision"]
    assert all(isinstance(value, int) for key, value in record["counters"].items() if key != "model")
    assert record["counters"]["model"] == "claude-opus-5-5"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["inline", "file", "codex"])
async def test_a_submission_from_no_claude_transcript_records_no_counters(worker_tree, served, tmp_path, kind):
    """#893: an inline result, a plain result file and a Codex rollout are valid as before and count nothing."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    text = text_result_for(receipt)
    if kind == "inline":
        arguments = {"result": text}
    elif kind == "file":
        (tmp_path / "handback.md").write_bytes(text.encode("utf-8"))
        arguments = {"result_ref": str(tmp_path / "handback.md")}
    else:
        rollout = tmp_path / "rollout-2026-12-08T10-00-00-x.jsonl"
        rollout.write_text(json.dumps({"timestamp": "2026-12-08T10:00:00Z", "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}}) + "\n",
            encoding="utf-8")
        arguments = {"result_ref": str(rollout)}
    recorded = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], **arguments})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    assert "usage" not in node_of(served) and usage_records(served) == []
    assert not any(line.startswith("usage") for line in await node_view())


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["0", None, "1"])
async def test_validation_never_writes_the_node_whatever_the_ledger_setting(worker_tree, served, tmp_path,
                                                                            monkeypatch, setting):
    """validate_subagent_result writes the installation's ledger and nothing else: no usage record,
    no event and no byte of a map, for a transcript or an inline result, a stored contract or an
    inline one, with the ledger off, at its default or switched on."""
    path = tmp_path / "tiers" / "ledger.jsonl"
    monkeypatch.setattr(server.subagent_ledger, "ledger_path", lambda: path)
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    stored = server.subagent_exchange.load_contract(receipt["contract_revision"])
    valid = transcript_of(tmp_path, text_result_for(receipt))
    invalid = transcript_of(tmp_path, "not a result", name="agent-a2.jsonl")
    before, folded = map_bytes(served), WorkmapStore(served).load(TASK)
    if setting is None:
        monkeypatch.delenv("AGENTS_SUBAGENT_LEDGER")
    else:
        monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", setting)
    checks = [{"contract_revision": receipt["contract_revision"], "result_ref": valid},
              {"contract_revision": receipt["contract_revision"], "result_ref": invalid},
              {"contract_revision": receipt["contract_revision"], "result": "not a result"},
              {"contract": stored, "result_ref": valid}, {"contract": stored, "result_ref": invalid}]
    answers = [await call("validate_subagent_result", arguments) for arguments in checks]
    assert [answer["valid"] for answer in answers] == [True, False, False, True, False]
    assert all("workmap" not in answer for answer in answers)
    assert map_bytes(served) == before and WorkmapStore(served).load(TASK) == folded
    assert "usage" not in node_of(served) and usage_records(served) == []
    if setting == "0":
        assert not path.exists()
    else:  # the ledger did record these validations, with the counters of the transcripts it read
        validated = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert [(line["event"], line["valid"]) for line in validated] == [
            ("validated", answer["valid"]) for answer in answers]
        assert [line["usage"] for line in validated] == [COUNTED, COUNTED, None, COUNTED, COUNTED]


@pytest.mark.asyncio
async def test_the_node_and_the_ledger_line_carry_the_same_counters_and_codes(worker_tree, served, tmp_path, ledger):
    """#893: what workmap_submit keeps on the node is what the ledger line of that submission holds."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    invalid = transcript_of(tmp_path, "not a result", name="agent-a2.jsonl")
    await call("validate_subagent_result", {"contract_revision": receipt["contract_revision"],
                                            "result_ref": invalid})
    assert usage_records(served) == []  # a validation: a ledger line and nothing on the node
    await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result_ref": invalid})
    await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                  "result_ref": transcript_of(tmp_path, text_result_for(receipt))})
    prepared, *validated = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert prepared["event"] == "prepared" and [line["event"] for line in validated] == ["validated"] * 3
    assert [line["valid"] for line in validated] == [False, False, True]
    assert [(record["valid"], record["rejection_codes"], record["counters"]) for record in usage_records(served)] == [
        (line["valid"], line["rejection_codes"], line["usage"]) for line in validated[1:]]
    assert validated[0]["rejection_codes"] == validated[1]["rejection_codes"] != []
    assert validated[0]["usage"] == validated[1]["usage"] == validated[2]["usage"] == COUNTED
    assert validated[2]["rejection_codes"] == []
    # The invalid event of the same submission holds the same codes.
    assert list(dict.fromkeys(WorkmapStore(served).load(TASK).invalid_codes[receipt["contract_revision"]])) == (
        validated[1]["rejection_codes"])
    assert SECRET not in ledger.read_text(encoding="utf-8") and str(tmp_path) not in ledger.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_with_the_ledger_off_a_submission_writes_no_ledger_line(worker_tree, served, tmp_path, monkeypatch):
    path = tmp_path / "tiers" / "ledger.jsonl"
    monkeypatch.setattr(server.subagent_ledger, "ledger_path", lambda: path)  # AGENTS_SUBAGENT_LEDGER=0
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                  "result_ref": transcript_of(tmp_path, text_result_for(receipt))})
    assert node_of(served)["usage"][0]["counters"] == COUNTED  # the node keeps them all the same
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_refused_submission_keeps_no_counters_and_the_same_result_again_no_second_result(worker_tree, served,
                                                                                                  tmp_path):
    """workmap_submit still writes nothing for a submission the node refuses. The same result again
    records no second result either: of it the node keeps only counters it does not hold yet."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    text = text_result_for(receipt)
    first = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": text})
    recorded = map_bytes(served)
    line = transcript_of(tmp_path, f"submitted {TASK}/map-code {first['result_sha256'][:12]} validated",
                         name="agent-a2.jsonl")
    refused = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result_ref": line})
    assert refused["valid"] is False and "workmap" not in refused
    assert map_bytes(served) == recorded and "usage" not in node_of(served)
    # The result came inline, so the node holds no counters for it: the same result read from a
    # transcript is a duplicate that leaves them, and leaves the result and the revision alone.
    events = events_of(served)
    again = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                          "result_ref": transcript_of(tmp_path, text)})
    assert again["workmap"] == {**first["workmap"], "duplicate": True}
    assert events_of(served) == events and results_of(served) == recorded[f"{map_key(TASK)}.results.jsonl"]
    assert node_of(served)["usage"] == [{"attempt_id": "1", "contract_revision": receipt["contract_revision"],
                                         "valid": True, "rejection_codes": [], "counters": COUNTED}]
    counted = map_bytes(served)
    await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                  "result_ref": transcript_of(tmp_path, text)})
    assert map_bytes(served) == counted and len(usage_records(served)) == 1  # nothing new: not written twice


@pytest.mark.asyncio
async def test_each_attempt_keeps_its_own_usage_and_a_later_read_replaces_an_earlier_one(worker_tree, served,
                                                                                          tmp_path):
    """What a total per map needs (#1001): every attempt's counters stay on the node, newest shown first."""
    first = await call("get_subagent_context", request(workmap_node="map-code"))
    await call("workmap_submit", {"contract_revision": first["contract_revision"],
                                  "result_ref": transcript_of(tmp_path, "not a result")})
    grown = tmp_path / "agent-grown.jsonl"  # the same worker, further on: one more response
    counted_transcript(grown, "still not a result")
    with grown.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "assistant", "timestamp": "2026-12-08T10:20:00.250Z", "message": {
            "id": "m4", "model": "claude-opus-5-5", "usage": {"input_tokens": 1, "output_tokens": 2},
            "content": [{"type": "text", "text": "still not a result"}]}}) + "\n")
    await call("workmap_submit", {"contract_revision": first["contract_revision"], "result_ref": str(grown)})
    later = {**COUNTED, "responses": 4, "input_tokens": 116, "output_tokens": 362, "duration_s": 1200}
    second = await call("get_subagent_context", request(workmap_node="map-code", attempt_id="2"))
    await call("workmap_submit", {"contract_revision": second["contract_revision"],
                                  "result_ref": transcript_of(tmp_path, text_result_for(second))})
    usage = node_of(served)["usage"]
    assert [(entry["attempt_id"], entry["valid"], entry["counters"]) for entry in usage] == [
        ("1", False, later), ("2", True, COUNTED)]
    assert [entry["contract_revision"] for entry in usage] == [first["contract_revision"],
                                                               second["contract_revision"]]
    shown = [line for line in await node_view() if line.startswith("usage")]
    assert [line.split(":")[0] for line in shown] == ["usage (attempt 2)", "usage (attempt 1)"]
    assert len(usage_records(served)) == 3


def test_the_store_keeps_a_usage_record_only_for_a_contract_its_node_ran(served):
    store = WorkmapStore(served)
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    kept = {"contract_revision": "a" * 64, "valid": True, "rejection_codes": [], "counters": COUNTED}
    assert store.record_usage(TASK, "map-code", **kept) is True
    assert store.record_usage(TASK, "map-code", **kept) is False  # nothing new to show: not written twice
    assert len(usage_records(served)) == 1
    before = map_bytes(served)
    for node, changes, code in (
            ("write", {}, "invalid_request"),  # another node's contract
            ("map-code", {"contract_revision": "b" * 64}, "invalid_request"),  # a contract never prepared
            ("map-code", {"contract_revision": "not-a-revision"}, "invalid_request"),
            ("map-code", {"counters": None}, "invalid_request"),  # a record is counters: none is no record
            ("map-code", {"valid": False, "rejection_codes": ["schema"], "counters": None}, "invalid_request"),
            ("map-code", {"rejection_codes": ["schema"]}, "invalid_request"),  # a valid result has no codes
            ("map-code", {"counters": {**COUNTED, "model": f"about {SECRET}"}}, "invalid_request"),
            ("map-code", {"counters": {**COUNTED, "note": SECRET}}, "invalid_request"),
            ("map-code", {"counters": {**COUNTED, "output_tokens": -1}}, "invalid_request"),
            ("no-such-node", {}, "unknown_node")):
        with pytest.raises(Exception) as error:
            store.record_usage(TASK, node, **{**kept, **changes})
        assert getattr(error.value, "code", None) == code, (node, changes)
    assert map_bytes(served) == before
    # An invalid result keeps its codes with its counters, each cut to one line as the invalid
    # event's are: here that of a second attempt, since the first one's entry is its result's.
    store.record_prepared(TASK, "map-code", contract_revision="c" * 64, attempt_id="2", complexity=None)
    later = {**COUNTED, "responses": 4}
    assert store.record_usage(TASK, "map-code", contract_revision="c" * 64, valid=False,
                              rejection_codes=["schema forged:\nline", "x" * 200, 7], counters=later) is True
    entry = store.load(TASK).nodes["map-code"]["usage"][1]
    assert (entry["attempt_id"], entry["valid"], entry["rejection_codes"], entry["counters"]) == (
        "2", False, ["schema forged: line", "x" * 80], later)
    store.apply(TASK, [{"op": "close"}])
    with pytest.raises(Exception) as error:
        store.record_usage(TASK, "map-code", **{**kept, "counters": {**COUNTED, "responses": 9}})
    assert error.value.code == "map_closed"


def test_a_usage_record_never_creates_a_map(tmp_path):
    """A check that may record must not leave a directory or a log where there was no map."""
    kept = {"contract_revision": "a" * 64, "valid": True, "rejection_codes": [], "counters": COUNTED}
    with pytest.raises(Exception) as error:
        WorkmapStore(tmp_path).record_usage(TASK, "map-code", **kept)
    assert error.value.code == "unknown_map" and not (tmp_path / "data").exists()
    WorkmapStore(tmp_path).apply("another-task", [{"op": "add_node", "id": "map-code", "title": "Map the code"}])
    with pytest.raises(Exception) as error:
        WorkmapStore(tmp_path).record_usage(TASK, "map-code", **kept)
    assert error.value.code == "unknown_map"
    assert [path.name for path in (tmp_path / "data" / "workmap").iterdir() if path.suffix == ".jsonl"] == [
        f"{map_key('another-task')}.jsonl"]


def test_a_damaged_or_foreign_usage_line_reaches_no_node(served):
    """The fold holds a usage record to what record_usage writes, and never treats it as an event."""
    store = WorkmapStore(served)
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    folded = without_usage(store.load(TASK))
    good = {"v": 1, "op": "usage", "by": "server", "at": "2026-12-08T10:00:00Z", "id": "map-code",
            "contract_revision": "a" * 64, "valid": True, "rejection_codes": [], "counters": COUNTED}
    forged = [{**good, "id": "write"}, {**good, "contract_revision": "b" * 64}, {**good, "valid": "yes"},
              {**good, "counters": {**COUNTED, "model": f"/work/{SECRET}"}}, {**good, "counters": [1, 2]},
              {**good, "rejection_codes": ["schema"]}, {**good, "rejection_codes": "schema"},
              {**good, "counters": None}, {**good, "id": ["map-code"]}, {**good, "contract_revision": 5},
              {**good, "rev": 9}, {**good, "rev": 9, "commit": 9}, {**good, "op": "usages"}, ["usage"], "usage",
              # Numbered like the next event, it is an event the fold does not know and applies none of.
              {**good, "rev": store.load(TASK).revision + 1}]
    with (served / "data" / "workmap" / f"{map_key(TASK)}.jsonl").open("a", encoding="utf-8") as stream:
        for line in forged:
            stream.write(json.dumps(line) + "\n")
    workmap = store.load(TASK)
    assert without_usage(workmap) == folded and all("usage" not in node for node in workmap.nodes.values())
    # The writers still write after such lines, and a well-formed record is read among them.
    store.record_invalid(TASK, "map-code", contract_revision="a" * 64, codes=["schema"])
    assert store.record_usage(TASK, "map-code", contract_revision="a" * 64, valid=True, rejection_codes=[],
                              counters=COUNTED) is True
    workmap = store.load(TASK)
    assert workmap.invalid == {"a" * 64: 1} and workmap.nodes["map-code"]["usage"][0]["counters"] == COUNTED
    assert workmap.contracts == {"a" * 64: ("map-code", "1")}


# --- usage a retry restores, that never moves backwards and takes no room from an event (#1048) ----

# What a later read of counted_transcript's worker counts: one response further on.
GROWN = {**COUNTED, "responses": 4, "input_tokens": 116, "output_tokens": 362, "duration_s": 1200}
OUTCOME = {"status": "validated", "level": "V2", "summary": "Mapped",
           "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0}
# What a node record says once its map's usage records have spent their budget.
USAGE_FULL = "usage records: full, so this map keeps no further counters"


def grown_transcript(tmp_path, text, name="agent-grown.jsonl"):
    """The transcript of ``transcript_of`` one response further on, ``text`` its reply: what a
    later read of the same worker counts (``GROWN``)."""
    directory = tmp_path / f"worker-of-{SECRET}"
    directory.mkdir(exist_ok=True)
    counted_transcript(directory / name, "an earlier reply")
    with (directory / name).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "assistant", "timestamp": "2026-12-08T10:20:00.250Z", "message": {
            "id": "m4", "model": "claude-opus-5-5", "usage": {"input_tokens": 1, "output_tokens": 2},
            "content": [{"type": "text", "text": text}]}}) + "\n")
    return str(directory / name)


def events_of(served):
    return [record for record in log_of(served) if "rev" in record]


def results_of(served):
    return map_bytes(served)[f"{map_key(TASK)}.results.jsonl"]


def unwritable(failure):
    def record_usage(self, *args, **kwargs):
        raise failure
    return record_usage


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError("disk full"), store_module.WorkmapError("store_full", "no room")],
                         ids=["os_error", "store_refusal"])
async def test_the_same_result_again_restores_counters_whose_write_failed(worker_tree, served, tmp_path,
                                                                          monkeypatch, failure):
    """#1048: a result and its usage are two writes. When the second fails the result stays
    recorded and its answer is unchanged, and the same result again, a duplicate, restores the
    counters without recording a second result."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    submission = {"contract_revision": receipt["contract_revision"],
                  "result_ref": transcript_of(tmp_path, text_result_for(receipt))}
    with monkeypatch.context() as patched:
        patched.setattr(WorkmapStore, "record_usage", unwritable(failure))
        recorded = await call("workmap_submit", submission)
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    assert recorded["workmap"]["duplicate"] is False and "refused" not in recorded["workmap"]
    assert "usage" not in node_of(served)
    events, results = events_of(served), results_of(served)
    again = await call("workmap_submit", submission)
    assert again["workmap"] == {**recorded["workmap"], "duplicate": True}
    assert node_of(served)["usage"] == [{"attempt_id": "1", "contract_revision": receipt["contract_revision"],
                                         "valid": True, "rejection_codes": [], "counters": COUNTED}]
    assert events_of(served) == events and results_of(served) == results  # no second result
    restored = map_bytes(served)
    await call("workmap_submit", submission)
    assert map_bytes(served) == restored and len(usage_records(served)) == 1  # nothing left to restore


@pytest.mark.asyncio
async def test_an_invalid_submission_sent_again_restores_counters_whose_write_failed(worker_tree, served, tmp_path,
                                                                                    monkeypatch):
    """The invalid branch of the same two writes: the count is recorded, the usage write fails,
    and the submission sent again, counted again as every invalid one is, restores the counters."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    revision = receipt["contract_revision"]
    submission = {"contract_revision": revision, "result_ref": transcript_of(tmp_path, "not a result")}
    with monkeypatch.context() as patched:
        patched.setattr(WorkmapStore, "record_usage", unwritable(OSError("disk full")))
        rejected = await call("workmap_submit", submission)
    assert rejected["valid"] is False and "workmap" not in rejected
    assert WorkmapStore(served).load(TASK).invalid == {revision: 1} and "usage" not in node_of(served)
    assert await call("workmap_submit", submission) == rejected
    codes = list(dict.fromkeys(error["code"] for error in rejected["errors"]))
    assert WorkmapStore(served).load(TASK).invalid == {revision: 2}
    assert node_of(served)["usage"] == [{"attempt_id": "1", "contract_revision": revision, "valid": False,
                                         "rejection_codes": codes, "counters": COUNTED}]
    await call("workmap_submit", submission)
    assert WorkmapStore(served).load(TASK).invalid == {revision: 3} and len(usage_records(served)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["valid", "invalid"])
@pytest.mark.parametrize("larger", ["valid", "invalid"])
async def test_usage_writes_that_interleave_leave_the_results_counters_on_the_node(worker_tree, served, tmp_path,
                                                                                   monkeypatch, larger, last):
    """#1048: a submission's event and its usage are two writes, so the usage writes of two
    submissions of one contract can land in either order. Whichever lands last, the node keeps
    the counters of the transcript its result was read from, also when the invalid submission
    came from a transcript with more responses, such as another worker's: a record names no
    transcript, so more responses do not make it a later read of the accepted one."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    revision = receipt["contract_revision"]
    texts = {"valid": text_result_for(receipt), "invalid": "not a result"}
    refs = {kind: (grown_transcript if kind == larger else transcript_of)(tmp_path, text, name=f"agent-{kind}.jsonl")
            for kind, text in texts.items()}
    counted = {kind: GROWN if kind == larger else COUNTED for kind in texts}
    held = {}
    keep = server.workmap_binding._keep_usage
    monkeypatch.setattr(server.workmap_binding, "_keep_usage",
                        lambda contract, response, usage: held.update({response.valid: (contract, response, usage)}))
    # Both events first: the invalid count, then the result, after which the contract takes no invalid one.
    rejected = await call("workmap_submit", {"contract_revision": revision, "result_ref": refs["invalid"]})
    recorded = await call("workmap_submit", {"contract_revision": revision, "result_ref": refs["valid"]})
    assert rejected["valid"] is False and recorded["workmap"]["status"] == "validated"
    assert "usage" not in node_of(served)
    # Then the two usage writes, the one ``last`` names after the other.
    for valid in ((False, True) if last == "valid" else (True, False)):
        keep(*held[valid])
    assert node_of(served)["usage"] == [{
        "attempt_id": "1", "contract_revision": revision, "valid": True, "rejection_codes": [],
        "counters": counted["valid"]}]
    assert WorkmapStore(served).history(TASK).workmap.nodes["map-code"]["usage"] == node_of(served)["usage"]
    # The invalid submission's record is written only when it came first: after the result's it
    # tells the node nothing, however many responses it counts.
    assert [(record["valid"], record["counters"]) for record in usage_records(served)] == (
        [(False, counted["invalid"]), (True, counted["valid"])] if last == "valid" else [(True, counted["valid"])])
    assert node_of(served)["status"] == "validated"


def test_a_contracts_usage_never_moves_backwards(served):
    """#1048: of an attempt's records the node shows a valid submission's before any invalid
    one's, and of two alike the one whose counters are further on: the responses first, then the
    other counts, then the duration. A record that would not take the shown one's place is not
    written."""
    store = WorkmapStore(served)
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    valid, invalid = {"valid": True, "rejection_codes": []}, {"valid": False, "rejection_codes": ["schema"]}

    def record(counters, label):
        return store.record_usage(TASK, "map-code", contract_revision="a" * 64, counters=counters, **label)

    def shown():
        entry = store.load(TASK).nodes["map-code"]["usage"][0]
        return entry["counters"], entry["valid"]

    earlier = (COUNTED, {**GROWN, "responses": 3, "output_tokens": 9000}, {**GROWN, "output_tokens": 361},
               {**GROWN, "tool_calls": 1}, {**GROWN, "duration_s": 1199}, {**GROWN, "duration_s": None})
    further = {**GROWN, "responses": 5, "input_tokens": 1, "duration_s": None}
    # Among invalid submissions the counters decide, and only forwards.
    assert record(GROWN, invalid) is True
    before = map_bytes(served)
    for counters in earlier:
        assert record(counters, invalid) is False, counters
    assert record(GROWN, {"valid": False, "rejection_codes": ["other"]}) is False  # the same read again
    assert map_bytes(served) == before and shown() == (GROWN, False)
    # More responses are a later read whatever the other counts say.
    assert record(further, invalid) is True and shown() == (further, False)
    # The result's record takes an invalid one's place whatever the two count: the invalid
    # submission may have come from another worker's transcript, with more responses.
    assert record(COUNTED, valid) is True and shown() == (COUNTED, True)
    # No invalid one takes its place again, with the same counters or with more.
    before = map_bytes(served)
    for counters in (COUNTED, GROWN, further, {**further, "responses": 50}):
        assert record(counters, invalid) is False, counters
    assert map_bytes(served) == before and shown() == (COUNTED, True)
    # The result's own records are reads of one transcript: among them the counters decide again.
    assert record(GROWN, valid) is True and shown() == (GROWN, True)
    for counters in earlier:
        assert record(counters, valid) is False, counters
    assert record(GROWN, valid) is False and shown() == (GROWN, True)
    # The fold holds a log to the same rule: lines a server without it wrote in another order, one
    # of them with a field of a later version that no UTF-8 line could hold unescaped.
    line = {"v": 1, "op": "usage", "by": "server", "at": "2026-12-08T10:00:00Z", "id": "map-code",
            "contract_revision": "a" * 64}
    with (served / "data" / "workmap" / f"{map_key(TASK)}.jsonl").open("a", encoding="utf-8") as stream:
        for label, counters in ((invalid, {**further, "responses": 9}), (valid, COUNTED), (invalid, GROWN)):
            stream.write(json.dumps({**line, **label, "counters": counters, "note": "\ud800"}) + "\n")
    assert shown() == (GROWN, True)
    assert WorkmapStore(served).history(TASK).workmap.nodes["map-code"]["usage"] == store.load(TASK).nodes[
        "map-code"]["usage"]
    assert record({**further, "responses": 99}, invalid) is False and len(usage_records(served)) == 7


def commit_alone(store):
    """An event committed by a caller that does not pass on what the log held, as the helpers of
    other tests do: the store then reads the log itself to know its usage records."""
    name = f"{map_key(TASK)}.jsonl"
    with store._writing(name) as (handle, records):
        return store._commit(handle, name, [{"op": "update_node", "by": "parent", "id": "write",
                                             "summary": "Committed alone",
                                             "rev": store_module.fold(records).revision + 1}])


EVENTS = {
    "parent": lambda store: store.apply(TASK, [{"op": "add_node", "id": "late", "title": "One more stage"}]),
    "prepared": lambda store: store.record_prepared(TASK, "write", contract_revision="b" * 64, attempt_id="1",
                                                    complexity=None),
    "invalid": lambda store: store.record_invalid(TASK, "map-code", contract_revision="a" * 64, codes=["schema"]),
    "result": lambda store: store.record_result(
        TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text="mapped code",
        sha256=hashlib.sha256(b"mapped code").hexdigest(), outcome=OUTCOME, handback="full"),
    "commit_without_records": commit_alone,
}


@pytest.mark.parametrize("torn", [False, True], ids=["whole", "after_a_torn_line"])
@pytest.mark.parametrize("kind", list(EVENTS))
def test_an_event_fits_a_log_exactly_when_it_fits_that_log_without_its_usage_records(tmp_path, monkeypatch, kind,
                                                                                     torn):
    """#1048: usage records are charged to their own share of the log's cap, so none takes room
    from an event: the events have what the cap leaves beside that share, whatever the usage
    records hold. The same event is refused one byte short of its room and taken at exactly its
    room, on a log that holds usage records as on its twin that holds none, also where a torn
    line made the first write after it add the newline that ends it."""
    def log(name):
        return tmp_path / name / "data" / "workmap" / f"{map_key(TASK)}.jsonl"

    def twin(name):
        (tmp_path / name).mkdir()
        store = WorkmapStore(tmp_path / name, clock=lambda: 1_800_000_000.0)
        store.apply(TASK, [{"op": "add_node", "id": "map-code", "title": "Map the code"},
                           {"op": "add_node", "id": "write", "title": "Write it"}])
        store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
        if torn:  # an earlier write cut short: no record, and no newline after it
            with log(name).open("ab") as stream:
                stream.write(b'{"at": "2027-01-15T08:00:00Z", "by": "ser')
        return store

    def size(name):
        return log(name).stat().st_size

    def events(store):
        return [record for record in store._read(f"{map_key(TASK)}.jsonl") if "rev" in record]

    def counted_usage(counters):
        return counted.record_usage(TASK, "map-code", contract_revision="a" * 64, valid=False,
                                    rejection_codes=["schema"], counters=counters)

    bare, counted, probe = twin("bare"), twin("counted"), twin("probe")
    assert counted_usage(COUNTED) is True and counted_usage(GROWN) is True
    assert size("counted") > size("bare") and events(counted) == events(bare)
    event = EVENTS[kind]
    event(probe)  # how much room the event takes on the log without usage records, measured on a third twin
    room = size("probe") - size("bare")
    # After a torn line the first usage record added the newline that ends it, which is no usage.
    usage = size("counted") - size("bare") - (1 if torn else 0)
    assert usage == counted.load(TASK).usage_bytes
    budget = size("bare") + room  # the events' budget that leaves this event exactly its room
    for short, fits in ((1, False), (0, True)):
        monkeypatch.setattr(store_module, "MAX_STORE_BYTES", store_module.USAGE_MAX_BYTES + budget - short)
        for name, store in (("bare", bare), ("counted", counted)):
            before = size(name)
            if fits:
                event(store)
            else:
                with pytest.raises(store_module.WorkmapError) as refused:
                    event(store)
                assert refused.value.code == "store_full" and size(name) == before, name
    assert events(counted) == events(bare) == events(probe)
    assert size("bare") == budget == store_module.MAX_STORE_BYTES - store_module.USAGE_MAX_BYTES
    assert size("counted") == budget + usage <= store_module.MAX_STORE_BYTES
    # The events' budget is spent on both now. The usage records' own still takes one, and the
    # events are refused on both as before it.
    assert counted_usage({**GROWN, "responses": 5}) is True
    for name, store in (("bare", bare), ("counted", counted)):
        before = size(name)
        with pytest.raises(store_module.WorkmapError) as refused:
            store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "One more event"}])
        assert refused.value.code == "store_full" and size(name) == before, name
    assert counted.load(TASK).nodes["map-code"]["usage"][0]["counters"]["responses"] == 5
    assert budget < size("counted") <= store_module.MAX_STORE_BYTES


def test_a_usage_line_too_deep_to_write_again_counts_no_bytes(monkeypatch):
    """The budget counts each usage record as the line the store writes for it. A foreign line
    with a field nested too deep to write again counts nothing instead of failing every read."""
    record = {"v": 1, "op": "usage", "by": "server", "at": "2026-12-08T10:00:00Z", "id": "map-code",
              "contract_revision": "a" * 64, "valid": True, "rejection_codes": [], "counters": COUNTED}
    written = len((json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
    assert store_module._usage_bytes([record, {**record, "rev": 7}, {"op": "close", "rev": 8}, "usage"]) == written

    def too_deep(value):
        raise RecursionError("maximum recursion depth exceeded while encoding a JSON object")

    monkeypatch.setattr(store_module, "_line", too_deep)
    assert store_module._usage_bytes([record]) == 0


def test_the_usage_records_have_a_budget_of_their_own(tmp_path, monkeypatch):
    """#1048: usage records fill their own budget and no more. One is written only while that
    budget has room for a record of the longest kind, so a spent budget refuses every further
    record alike, the node record says so, and the events keep their room. The budget is a share
    of the log's cap, so the log stays within what a read accepts."""
    store = WorkmapStore(tmp_path, clock=lambda: 1_800_000_000.0)
    store.apply(TASK, [{"op": "add_node", "id": "map-code", "title": "Map the code"}])
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    log = tmp_path / "data" / "workmap" / f"{map_key(TASK)}.jsonl"
    events = log.stat().st_size

    def record(responses):
        return store.record_usage(TASK, "map-code", contract_revision="a" * 64, valid=True, rejection_codes=[],
                                  counters={**COUNTED, "responses": responses})

    def record_view():
        return render_node(store.load(TASK), "map-code").splitlines()

    assert record(3) is True
    line = log.stat().st_size - events  # one record's bytes: each record here is as long
    monkeypatch.setattr(store_module, "USAGE_RECORD_MAX", line)
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", 3 * line - 1)  # one byte short of room for three
    assert USAGE_FULL not in record_view() and record(4) is True
    two = log.read_bytes()
    with pytest.raises(store_module.WorkmapError) as refused:
        record(5)
    assert refused.value.code == "usage_full" and log.read_bytes() == two
    assert USAGE_FULL in record_view() and store_module.usage_spent(store.load(TASK)) is True
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", 3 * line)  # exactly room for a third
    assert USAGE_FULL not in record_view() and record(5) is True
    with pytest.raises(store_module.WorkmapError) as refused:
        record(6)
    assert refused.value.code == "usage_full" and USAGE_FULL in record_view()
    # What the budget counts is what the records' lines hold, and the node shows the last one written.
    assert log.stat().st_size - events == 3 * line == store.load(TASK).usage_bytes
    assert store.load(TASK).nodes["map-code"]["usage"][0]["counters"]["responses"] == 5
    assert record(5) is False and record(4) is False  # nothing new is no refusal, full or not
    # A full usage budget refuses no event.
    assert store.record_invalid(TASK, "map-code", contract_revision="a" * 64, codes=["schema"]) == 1
    assert log.stat().st_size <= store_module.MAX_STORE_BYTES
    # A record longer than the room kept for one is never written, whatever the budget holds.
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", 100 * line)
    monkeypatch.setattr(store_module, "USAGE_RECORD_MAX", line - 1)
    with pytest.raises(store_module.WorkmapError) as refused:
        record(7)
    assert refused.value.code == "invalid_request"
    # A budget set below what the records already hold still bounds the file: the events pay for
    # the excess, so the log never grows past the cap, which is all a read accepts.
    full = log.stat().st_size
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", line)
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", full + 10)
    with pytest.raises(store_module.WorkmapError) as refused:
        store.record_invalid(TASK, "map-code", contract_revision="a" * 64, codes=["schema"])
    assert refused.value.code == "store_full" and log.stat().st_size == full
    assert store.load(TASK).invalid == {"a" * 64: 1}


def test_the_longest_usage_record_the_store_admits_fits_the_room_kept_for_one(tmp_path):
    """The room the budget keeps free is for the longest record there is: forty characters of node
    id, every count and the duration at their cap, a model id of 64 characters and twenty codes
    of eighty characters that each take six bytes."""
    store = WorkmapStore(tmp_path, clock=lambda: 1_800_000_000.0)
    node = "n" * 40
    store.apply(TASK, [{"op": "add_node", "id": node, "title": "Map the code"}])
    store.record_prepared(TASK, node, contract_revision="a" * 64, attempt_id="1", complexity=None)
    log = tmp_path / "data" / "workmap" / f"{map_key(TASK)}.jsonl"
    events = log.stat().st_size
    longest = {**dict.fromkeys(COUNTED, transcript_usage.MAX_COUNT), "model": "m" * 64}
    assert store.record_usage(TASK, node, contract_revision="a" * 64, valid=False,
                              rejection_codes=["\x00" * 80] * 25, counters=longest) is True
    [record] = [record for record in store._read(log.name) if record.get("op") == "usage"]
    assert record["rejection_codes"] == ["\x00" * 80] * 20 and record["counters"] == longest
    assert 10_000 < log.stat().st_size - events <= store_module.USAGE_RECORD_MAX
    assert log.stat().st_size - events == store.load(TASK).usage_bytes


@pytest.mark.asyncio
async def test_a_submission_is_recorded_without_counters_once_the_usage_records_are_full(worker_tree, served,
                                                                                        tmp_path, monkeypatch,
                                                                                        caplog):
    """A spent usage budget never refuses a submission: the result is recorded as ever, the skipped
    counters are logged by their code, and the node record says the map keeps no further ones."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code"))
    assert USAGE_FULL not in await node_view()
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", store_module.USAGE_RECORD_MAX - 1)  # room for none
    with caplog.at_level("WARNING", logger="src.workmap.binding"):
        recorded = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                                 "result_ref": transcript_of(tmp_path, text_result_for(receipt))})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    assert "refused" not in recorded["workmap"] and node_of(served)["status"] == "validated"
    assert "usage" not in node_of(served) and usage_records(served) == []
    assert "usage_full" in caplog.text
    assert USAGE_FULL in await node_view()


# --- one cap for the whole log, and no counters of another contract's transcript (#1048) ---------


def prepared_twin(root):
    """A map with one node prepared, and its log, written by a clock that stands still: two of
    them hold the same bytes, so a write measured on one takes as many on the other."""
    root.mkdir()
    store = WorkmapStore(root, clock=lambda: 1_800_000_000.0)
    store.apply(TASK, [{"op": "add_node", "id": "map-code", "title": "Map the code"}])
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    return store, root / "data" / "workmap" / f"{map_key(TASK)}.jsonl"


def test_a_log_filled_to_both_budgets_is_within_the_20_mib_every_version_reads(tmp_path):
    """#1048, with the sizes an installation has. The usage records fill their megabyte, with
    the longest records there are, and everything else the nineteen beside it. The log then
    holds no more than the 20 MiB a read accepts, in this version and in the one before usage
    records, which refuses a larger log whole. An event that fits the events' budget is taken
    with the usage budget spent, and after it neither budget takes a byte more."""
    mib = 1024 * 1024
    assert (store_module.MAX_STORE_BYTES, store_module.USAGE_MAX_BYTES) == (20 * mib, mib)
    (store, log), (probe, probe_log) = prepared_twin(tmp_path / "filled"), prepared_twin(tmp_path / "probe")
    bare = log.stat().st_size

    def record(responses):
        return store.record_usage(TASK, "map-code", contract_revision="a" * 64, valid=False,
                                  rejection_codes=["\x00" * 80] * 20, counters={**COUNTED, "responses": responses})

    def last_event(target):
        return target.apply(TASK, [{"op": "update_node", "id": "map-code", "summary": "The last event that fits"}])

    with pytest.raises(store_module.WorkmapError) as refused:
        for responses in range(1, 200):  # each just under ten kilobytes: the budget has room for about a hundred
            record(responses)
    assert refused.value.code == "usage_full"
    usage = log.stat().st_size - bare
    assert mib - store_module.USAGE_RECORD_MAX < usage <= mib and usage == store.load(TASK).usage_bytes
    # Whatever is no usage record is charged as the events are, so a line that no version parses
    # stands in for nineteen megabytes of them, short of their budget by exactly one event, whose
    # bytes the twin measures.
    last_event(probe)
    room = probe_log.stat().st_size - bare
    budget = store_module.MAX_STORE_BYTES - store_module.USAGE_MAX_BYTES
    with log.open("ab") as stream:
        stream.write(b"#" * (budget - bare - room - 1) + b"\n")
    last_event(store)
    size = log.stat().st_size
    assert size == budget + usage and 20 * mib - store_module.USAGE_RECORD_MAX < size <= 20 * mib
    with pytest.raises(store_module.WorkmapError) as refused:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "summary": "One more"}])
    assert refused.value.code == "store_full"
    with pytest.raises(store_module.WorkmapError) as refused:
        record(responses)
    assert refused.value.code == "usage_full" and log.stat().st_size == size
    node = store.load(TASK).nodes["map-code"]
    assert node["summary"] == "The last event that fits" and node["usage"][0]["counters"]["responses"] == responses - 1
    # The version before usage records reads every byte of it within its 20 MiB, and skips the
    # lines without a revision: the events it folds are those of the twin that holds no usage.
    records = safe_store.read_records(log.read_bytes(), 20 * mib, log)
    assert [record for record in records if "rev" in record] == probe._read(probe_log.name)


def test_a_log_filled_past_the_events_share_takes_usage_only_within_the_cap(tmp_path, monkeypatch):
    """#1048: a server without usage records fills a log up to the whole cap, past the share
    this one leaves its events. Such a log is read as before and takes no further event. It
    takes a usage record only while the file stays within the cap: the records' own budget has
    room, and still the log never grows past what either version reads."""
    store, log = prepared_twin(tmp_path / "old")
    events = log.stat().st_size

    def record(responses):
        return store.record_usage(TASK, "map-code", contract_revision="a" * 64, valid=True, rejection_codes=[],
                                  counters={**COUNTED, "responses": responses})

    assert record(3) is True
    line = log.stat().st_size - events  # one record's bytes: each record here is as long
    monkeypatch.setattr(store_module, "USAGE_RECORD_MAX", line)
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", 10 * line)  # the budget has room for ten records
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", events + 2 * line + 5)  # and the file for two
    assert events > store_module.MAX_STORE_BYTES - store_module.USAGE_MAX_BYTES  # past the events' share
    with pytest.raises(store_module.WorkmapError) as refused:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "summary": "One more"}])
    assert refused.value.code == "store_full"
    assert record(4) is True and store_module.usage_spent(store.load(TASK)) is False
    held = log.read_bytes()
    with pytest.raises(store_module.WorkmapError) as refused:
        record(5)
    assert refused.value.code == "store_full" and log.read_bytes() == held
    assert len(held) <= store_module.MAX_STORE_BYTES
    assert store.load(TASK).nodes["map-code"]["usage"][0]["counters"]["responses"] == 4


def test_a_usage_write_cut_short_is_paid_for_by_the_events_and_a_retry_restores_the_counters(tmp_path,
                                                                                            monkeypatch):
    """#1048, a limit that stays: a crash during a usage write leaves a fragment that no reader
    parses. It is no usage record, so the usage budget does not count it and the events' budget
    does, as it counts any torn line: at most the one record it was cut from. The submission
    sent again writes the record whole."""
    (store, log), (probe, probe_log) = prepared_twin(tmp_path / "torn"), prepared_twin(tmp_path / "probe")
    bare = log.stat().st_size
    kept = {"contract_revision": "a" * 64, "valid": True, "rejection_codes": [], "counters": COUNTED}

    def event(target):
        return target.apply(TASK, [{"op": "update_node", "id": "map-code", "summary": "An event"}])

    assert probe.record_usage(TASK, "map-code", **kept) is True
    whole = probe_log.read_bytes()[bare:]  # the record's line as the store writes it
    event(probe)
    room = probe_log.stat().st_size - bare - len(whole)  # and an event's, on a log that ends in a newline
    fragment = whole[:-2]  # cut before the brace and the newline that end the line
    with log.open("ab") as stream:
        stream.write(fragment)
    torn = store.load(TASK)
    assert "usage" not in torn.nodes["map-code"] and torn.usage_bytes == 0
    assert len(fragment) < len(whole) <= store_module.USAGE_RECORD_MAX
    # The events pay for the fragment and for the newline that ends it: the event that fit the log
    # before the crash is refused until their budget is larger by as much.
    for extra, fits in ((len(fragment), False), (len(fragment) + 1, True)):
        monkeypatch.setattr(store_module, "MAX_STORE_BYTES", store_module.USAGE_MAX_BYTES + bare + room + extra)
        if fits:
            event(store)
        else:
            with pytest.raises(store_module.WorkmapError) as refused:
                event(store)
            assert refused.value.code == "store_full"
    assert store.record_usage(TASK, "map-code", **kept) is True
    restored = store.load(TASK)
    assert restored.nodes["map-code"]["usage"][0]["counters"] == COUNTED and restored.usage_bytes == len(whole)


def renamed(text, key, value=None):
    """A text result whose ``key:`` header line names ``value``, or for the contract a prefix of
    another revision, instead of its own."""
    lines = text.splitlines()
    [index] = [index for index, line in enumerate(lines) if line.startswith(f"{key}: ")]
    if value is None:
        own = lines[index].split(": ", 1)[1]
        value = ("0" if own[0] != "0" else "1") + own[1:]
    lines[index] = f"{key}: {value}"
    return "\n".join(lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("key, value", [("task", "another-task"), ("attempt", "2"), ("contract", None)])
async def test_a_result_that_names_another_task_attempt_or_contract_leaves_no_counters(worker_tree, served,
                                                                                       tmp_path, ledger, key,
                                                                                       value):
    """#1048: a transcript whose result names another task, attempt or contract is not known to
    be this attempt's worker's: it may be another worker's, handed in by mistake. The rejection
    is recorded as any other, by its code, in the ledger and as an invalid submission of the
    node, and the transcript's counters are kept in neither."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    revision = receipt["contract_revision"]
    own = text_result_for(receipt)
    foreign = transcript_of(tmp_path, renamed(own, key, value), name="agent-other.jsonl")
    checked = await call("validate_subagent_result", {"contract_revision": revision, "result_ref": foreign})
    rejected = await call("workmap_submit", {"contract_revision": revision, "result_ref": foreign})
    for answer in (checked, rejected):
        assert answer["valid"] is False and [error["code"] for error in answer["errors"]] == ["identity_mismatch"]
    workmap = WorkmapStore(served).load(TASK)
    assert workmap.invalid == {revision: 1} and workmap.invalid_codes[revision] == ["identity_mismatch"]
    assert "usage" not in workmap.nodes["map-code"] and usage_records(served) == []
    assert not any(line.startswith("usage") for line in await node_view())
    prepared, *validated = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert prepared["event"] == "prepared"
    assert [(line["valid"], line["rejection_codes"], line["usage"]) for line in validated] == [
        (False, ["identity_mismatch"], None)] * 2
    # The attempt's own result, read from its worker's transcript, is counted as ever.
    recorded = await call("workmap_submit", {"contract_revision": revision, "result_ref": transcript_of(tmp_path, own)})
    assert recorded["valid"] is True and recorded["workmap"]["status"] == "validated"
    assert [(entry["valid"], entry["counters"]) for entry in node_of(served)["usage"]] == [(True, COUNTED)]
    assert json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["usage"] == COUNTED


def revision_beside(revision):
    """Another revision than ``revision``: the same with its first character changed."""
    return ("0" if revision[0] != "0" else "1") + revision[1:]


def json_result(contract, **identity):
    """A completed generic JSON result for the stored ``contract``, with the identity fields in
    ``identity`` instead of its own."""
    return {**{field: contract[field] for field in IDENTITY_FIELDS}, **identity, "status": "completed",
            "result": {"summary": "Checked the log path.", "items": []}, "evidence": [], "artifacts": [],
            "checks": [], "limitations": [], "remaining_work": [], "question": None}


ONE_SECTION_TOO_MANY = "\n\n## notes\n- A section the result format does not have"

# Results that name another task, attempt, bundle or contract and also fail a check that
# validation runs before it compares identity, so the response holds that check's codes alone:
# how each is made from the attempt's own text result and its stored contract, and those codes.
NAMED_PAST_AN_EARLIER_FAILURE = {
    "task_and_the_schema": (lambda own, contract: renamed(own, "task", "another-task").replace(
        "status: completed", "status: done"), ["literal_error"]),
    "attempt_and_the_format": (lambda own, contract: renamed(own, "attempt", "2") + ONE_SECTION_TOO_MANY,
                               ["unknown_section"]),
    "contract_and_the_format": (lambda own, contract: renamed(own, "contract") + ONE_SECTION_TOO_MANY,
                                ["unknown_section"]),
    "task_on_a_repeated_line": (lambda own, contract: own.replace("\n", "\ntask: another-task\n", 1),
                                ["duplicate_header"]),
    "task_after_a_line_that_is_no_header": (lambda own, contract: "Result for the parent:\n" + renamed(
        own, "task", "another-task"), ["invalid_header"]),
    "task_past_the_size_limit": (lambda own, contract: renamed(own, "task", "another-task").replace(
        "Checked the log path.", "x" * MAX_RESULT_CHARS), ["payload_too_large"]),
    "attempt_and_a_list_too_long": (lambda own, contract: json.dumps({**json_result(contract, attempt_id="2"),
                                                                      "limitations": ["A limitation"] * 101}),
                                    ["array_too_large"]),
    "bundle_and_the_schema": (lambda own, contract: json.dumps({**json_result(
        contract, bundle_revision=revision_beside(contract["bundle_revision"])), "note": "A field too many"}),
        ["extra_forbidden"]),
    "task_in_a_fence": (lambda own, contract: "```json\n" + json.dumps(json_result(contract, task_id="another-task"))
                        + "\n```", ["invalid_json"]),
    "task_in_json_cut_short": (lambda own, contract: json.dumps(json_result(contract, task_id="another-task"))[:-40],
                               ["invalid_json"]),
    "task_in_json_past_the_size_limit": (lambda own, contract: json.dumps({**json_result(
        contract, task_id="another-task"), "note": "x" * MAX_RESULT_CHARS}), ["payload_too_large"]),
    "contract_on_a_repeated_key": (lambda own, contract: '{"contract_revision": "%s", ' % revision_beside(
        contract["contract_revision"]) + json.dumps(json_result(contract))[1:], ["duplicate_key"]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(NAMED_PAST_AN_EARLIER_FAILURE))
async def test_a_result_naming_another_identity_keeps_no_counters_whatever_fails_first(worker_tree, served,
                                                                                      tmp_path, ledger, case):
    """#1048: validation reports the first stage that failed, so a result that names another
    task, attempt, bundle or contract and also breaks the text format, the schema or the size
    limit can be rejected by that stage's codes alone, without identity_mismatch. Its transcript's
    counters are still kept neither in the ledger nor on the node: the server reads the result's
    own identity fields, not only what the diagnostics say. The rejection is recorded by its codes."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    revision = receipt["contract_revision"]
    make, codes = NAMED_PAST_AN_EARLIER_FAILURE[case]
    text = make(text_result_for(receipt), server.subagent_exchange.load_contract(revision))
    foreign = transcript_of(tmp_path, text, name="agent-other.jsonl")
    checked = await call("validate_subagent_result", {"contract_revision": revision, "result_ref": foreign})
    rejected = await call("workmap_submit", {"contract_revision": revision, "result_ref": foreign})
    for answer in (checked, rejected):
        assert answer["valid"] is False and [error["code"] for error in answer["errors"]] == codes, answer
    workmap = WorkmapStore(served).load(TASK)
    assert workmap.invalid == {revision: 1} and workmap.invalid_codes[revision] == codes
    assert "usage" not in workmap.nodes["map-code"] and usage_records(served) == []
    prepared, *validated = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert prepared["event"] == "prepared"
    assert [(line["valid"], line["rejection_codes"], line["usage"]) for line in validated] == [
        (False, codes, None)] * 2


# The attempt's own results that fail a check before identity, the last naming its contract by a
# prefix and its attempt by a number: none of them names another identity.
OWN_PAST_AN_EARLIER_FAILURE = {
    "text_and_the_schema": lambda own, contract: own.replace("status: completed", "status: done"),
    "text_and_the_format": lambda own, contract: own + ONE_SECTION_TOO_MANY,
    "json_in_a_fence": lambda own, contract: "```json\n" + json.dumps(json_result(contract)) + "\n```",
    "json_cut_short": lambda own, contract: json.dumps(json_result(contract))[:-40],
    "json_with_a_prefix_and_a_number": lambda own, contract: json.dumps(json_result(
        contract, contract_revision=contract["contract_revision"][:12].upper(), attempt_id=1)),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(OWN_PAST_AN_EARLIER_FAILURE))
async def test_a_result_naming_its_own_identity_is_counted_whatever_fails_first(worker_tree, served, tmp_path,
                                                                               ledger, case):
    """#1048: only an identity that differs withholds the counters. The attempt's own result that
    breaks the format or the schema is counted as every invalid submission is, a contract named
    by a prefix of its revision and an attempt given as a number included: such a value names no
    other contract or attempt."""
    receipt = await call("get_subagent_context", request(workmap_node="map-code", complexity="low",
                                                         client="claude"))
    revision = receipt["contract_revision"]
    text = OWN_PAST_AN_EARLIER_FAILURE[case](text_result_for(receipt), server.subagent_exchange.load_contract(revision))
    rejected = await call("workmap_submit", {"contract_revision": revision,
                                             "result_ref": transcript_of(tmp_path, text)})
    codes = list(dict.fromkeys(error["code"] for error in rejected["errors"]))
    assert rejected["valid"] is False and codes and "identity_mismatch" not in codes
    assert node_of(served)["usage"] == [{"attempt_id": "1", "contract_revision": revision, "valid": False,
                                         "rejection_codes": codes, "counters": COUNTED}]
    assert json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["usage"] == COUNTED


def test_only_a_readable_value_that_differs_names_another_identity(worker_tree):
    """#1048: what the counter guard reads of a result itself. A value names another identity
    when it is a string other than the contract's own, and a revision when it does not stand for
    the contract's as a text result's prefix does. A value of another type names nothing, and
    so does a field the result gives only after what can be read: past the first member of a
    JSON object that does not parse, or past the first MAX_RESULT_CHARS characters. The
    identity a result starts with is read whatever its length and however it ends."""
    package = prepared()
    contract = package.contract.model_dump(mode="json")
    own, revision = text_result(package), contract["contract_revision"]

    def names(result, errors=()):
        return names_another_contract(contract, result, list(errors))

    def as_json(**identity):
        return json.dumps(json_result(contract, **identity))

    assert not names(own) and not names(as_json()) and not names(renamed(own, "contract", revision.upper()))
    assert names(renamed(own, "task", "another-task")) and names(as_json(protocol="agents-core/subagent/2"))
    assert not names(as_json(attempt_id=1, task_id=None, contract_revision=revision[:12]))
    assert names(as_json(contract_revision=revision[:11])) and names(as_json(bundle_revision="b" * 64))
    for read_first in ('{"task_id": "another-task", "status": ', '{ "task_id" :\n"another-task" , oops',
                       '{"task_id": "another-task", "deep": ' + "[" * 100_000,
                       as_json(task_id="another-task", note="x" * MAX_RESULT_CHARS),
                       renamed(own, "task", "another-task") + "x" * MAX_RESULT_CHARS):
        assert names(read_first)
    for unreadable in ("not a result", '["another-task"]', "{'task_id': 'another-task'}", '{"task_id" "another-task"}',
                       '{"note": oops, "task_id": "another-task"}', '{1: 2, "task_id": "another-task"}',
                       json.dumps({"note": "x" * MAX_RESULT_CHARS, **json_result(contract, task_id="another-task")})):
        assert not names(unreadable)
    # The diagnostics still decide on their own, and a contract that is no object compares nothing.
    assert names(own, [diagnostic("$.result.task_id", "identity_mismatch", "Does not match.")])
    assert not names_another_contract("not a contract", renamed(own, "task", "another-task"), [])


def test_a_header_line_cut_by_the_size_limit_names_no_other_identity(worker_tree):
    """#1048, review round 4: the guard reads a text result's first MAX_RESULT_CHARS characters,
    so a header line that the limit cuts holds only a prefix of its value. That prefix is not
    the identity the result gives, and the result keeps its counters; a line that ends before
    the limit is still read, so another identity there still withholds them."""
    package = prepared()
    contract = package.contract.model_dump(mode="json")
    own = text_result(package)
    head, _ = own.split("\n", 1)
    assert head == f"task: {contract['task_id']}"
    cut_inside = MAX_RESULT_CHARS - len("task: ") - 2  # two characters of the task id stay inside
    padded = "note: " + "x" * (cut_inside - len("note: \n")) + "\n" + own
    assert padded[:MAX_RESULT_CHARS].endswith(f"task: {contract['task_id'][:2]}")
    assert not names_another_contract(contract, padded, [])
    whole_other = "note: " + "x" * (cut_inside - len("note: \n") - 40) + "\n" + renamed(own, "task", "another-task")
    assert len(whole_other) > MAX_RESULT_CHARS
    assert names_another_contract(contract, whole_other, [])
    # Review round 5: a line ends where the header reader ends it, at any line break it knows,
    # so a whole line ended by a carriage return alone is still read and a cut one still is not.
    cr_other = "task: another-task\rnote: " + "x" * MAX_RESULT_CHARS
    assert "\n" not in cr_other[:MAX_RESULT_CHARS]
    assert names_another_contract(contract, cr_other, [])
    cr_cut = "note: " + "x" * (cut_inside - len("note: \r")) + "\r" + own.replace("\n", "\r")
    assert cr_cut[:MAX_RESULT_CHARS].endswith(f"task: {contract['task_id'][:2]}")
    assert not names_another_contract(contract, cr_cut, [])

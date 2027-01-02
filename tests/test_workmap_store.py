"""The work-map store: parent operations, server records, folding and the safe-file pattern."""
import hashlib
import json
import os
import stat
import sys
import threading
from types import SimpleNamespace

import pytest

from src import safe_store
from src.workmap import store as store_module
from src.workmap.store import (FAILURE_CLASSES, INVALID_LIMIT, MAX_OPS, WorkmapError, WorkmapStore, ends_failure,
                               is_ready, is_stale, map_key, required_level, settled)
from src.workmap.view import map_title, render_map

TASK = "task-1"
# The hash of the default result text, "mapped code": the store reads a text back only under its own hash.
MAPPED = hashlib.sha256(b"mapped code").hexdigest()


def digest(text: str) -> str:
    """The hash a result text is kept under: the SHA-256 of its UTF-8 bytes."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
FIRST = "a" * 64
SECOND = "d" * 64
OUTCOME = {"status": "validated", "level": "V2", "summary": "Mapped",
           "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0}


@pytest.fixture
def store(tmp_path):
    return WorkmapStore(tmp_path, clock=lambda: 1_800_000_000.0)


def plan(store):
    return store.apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship the feature"},
        {"op": "add_node", "id": "map-code", "title": "Map the code", "risk": "routine"},
        {"op": "add_node", "id": "write", "title": "Write it"},
        {"op": "add_edge", "from": "write", "to": "map-code", "type": "depends_on"},
    ])


def prepare(store, node="map-code", revision=FIRST, attempt="1"):
    store.check_preparable(TASK, node, [])
    return store.record_prepared(TASK, node, contract_revision=revision, attempt_id=attempt, complexity=None)


def submit(store, node="map-code", revision=FIRST, sha=None, text="mapped code", attempt=None):
    """Submit under the node's current attempt, as the binding does with its own contract's attempt."""
    attempt = attempt or store.load(TASK).nodes[node]["refs"].get("attempt_id", "1")
    return store.record_result(TASK, node, contract_revision=revision, attempt_id=attempt, text=text,
                               sha256=digest(text) if sha is None else sha, outcome=OUTCOME, handback="line")


def map_file(tmp_path):
    return tmp_path / "data" / "workmap" / f"{map_key(TASK)}.jsonl"


def test_a_first_apply_opens_the_map_and_numbers_every_event(store):
    result = plan(store)
    assert result == {"status": "applied", "task_id": TASK, "revision": 5,
                      "changed": ["goal", "map-code", "write"]}
    workmap = store.load(TASK)
    assert list(workmap.nodes) == ["goal", "map-code", "write"]
    assert workmap.nodes["write"]["status"] == "planned" and workmap.nodes["write"]["level"] == "V0"
    assert workmap.targets("write", "depends_on") == ["map-code"]


def test_the_map_is_private_and_append_only(store, tmp_path):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "Now with a summary"}])
    lines = map_file(tmp_path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 6 and json.loads(lines[0])["op"] == "open"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(map_file(tmp_path)).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(map_file(tmp_path).parent).st_mode) == 0o700


def test_an_operation_list_is_all_or_nothing(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_node", "id": "extra", "title": "Fine"},
                           {"op": "add_node", "id": "extra", "title": "Duplicate"}])
    assert raised.value.code == "invalid_request"
    assert "extra" not in store.load(TASK).nodes


@pytest.mark.parametrize("status", ["prepared", "validated", "needs_attention", "verified", "disputed"])
def test_the_parent_cannot_set_a_server_status(store, status):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "update_node", "id": "write", "status": status}])
    assert raised.value.code == "status_reserved"


def test_only_a_settled_node_can_be_accepted(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "update_node", "id": "write", "status": "accepted"}])
    assert raised.value.code == "invalid_transition"


def test_a_failure_class_is_one_of_the_closed_set(store):
    plan(store)
    assert len(FAILURE_CLASSES) == len(set(FAILURE_CLASSES)) == 10
    for failure_class in FAILURE_CLASSES:
        store.apply(TASK, [{"op": "update_node", "id": "write", "failure_class": failure_class}])
        assert store.load(TASK).nodes["write"]["failure_class"] == failure_class
    revision = store.load(TASK).revision
    for value in ("made_up", "Premature_Stop", "", None, 3, ["premature_stop"]):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, [{"op": "update_node", "id": "write", "failure_class": value}])
        assert raised.value.code == "invalid_request" and "ops[0].failure_class must be one of" in str(raised.value)
    workmap = store.load(TASK)
    assert workmap.revision == revision and workmap.nodes["write"]["failure_class"] == FAILURE_CLASSES[-1]
    # The tag is triage: it moves no status or level and readies or holds back nothing.
    assert workmap.nodes["write"]["status"] == "planned" and workmap.nodes["write"]["level"] == "V0"
    assert workmap.nodes["map-code"]["failure_class"] is None and is_ready(workmap, workmap.nodes["map-code"])


def test_a_failure_class_goes_only_on_a_node_that_is_not_accepted(store):
    plan(store)
    prepare(store)
    submit(store)
    # Every status but accepted takes one: here a validated node, alone and together with a status.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "failure_class": "no_verification"}])
    with pytest.raises(WorkmapError) as raised:  # the operation itself would leave the node accepted
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted",
                            "failure_class": "no_verification"}])
    assert raised.value.code == "invalid_transition"
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "failure_class": "task_drift"}])
    assert raised.value.code == "invalid_transition" and "neither accepted nor done" in str(raised.value)
    assert store.load(TASK).nodes["map-code"]["failure_class"] is None
    # An operation that takes the node out of accepted may say why in the same step.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "refuted", "reason": "Wrong module",
                        "failure_class": "task_drift"}])
    node = store.load(TASK).nodes["map-code"]
    assert (node["status"], node["reason"], node["failure_class"]) == ("refuted", "Wrong module", "task_drift")


def test_marking_a_node_done_clears_its_failure_class_and_a_done_node_takes_none(store):
    """Work done outside the map ends the failure as acceptance does: the fold clears the class at
    done, the frequency report closes the failure there (ends_failure), and a class on a done node,
    or in the same step that marks it done, is refused."""
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "blocked", "reason": "No runner",
                        "failure_class": "infrastructure"}])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{**DONE, "failure_class": "infrastructure"}])
    assert raised.value.code == "invalid_transition" and "neither accepted nor done" in str(raised.value)
    assert store.load(TASK).nodes["map-code"]["failure_class"] == "infrastructure"
    store.apply(TASK, [DONE])
    node = store.load(TASK).nodes["map-code"]
    assert (node["status"], node["failure_class"]) == ("done", None)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "failure_class": "task_drift"}])
    assert raised.value.code == "invalid_transition"
    assert ends_failure(DONE) and not ends_failure({**DONE, "status": "blocked"})


def test_a_new_attempt_clears_the_failure_class_and_a_result_or_another_status_keeps_it(store):
    plan(store)
    prepare(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "failure_class": "infrastructure"}])  # a stalled worker
    prepare(store, revision=SECOND, attempt="2")
    assert store.load(TASK).nodes["map-code"]["failure_class"] is None
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "failure_class": "premature_stop"}])
    submit(store, revision=SECOND)
    # A result, a step back to planned and a blocked status all leave the parent's tag.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    assert store.load(TASK).nodes["map-code"]["failure_class"] == "premature_stop"
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "blocked", "reason": "Waiting"}])
    assert store.load(TASK).nodes["map-code"]["failure_class"] == "premature_stop"


def test_an_acceptance_clears_the_failure_class(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "failure_class": "wrong_verification"}])
    assert store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])["status"] == "applied"
    assert store.load(TASK).nodes["map-code"]["failure_class"] is None


def test_a_committed_failure_class_on_an_accepted_node_is_skipped(store, tmp_path):
    """The fold holds a logged tag to the writer's rule: an accepted node takes none."""
    plan(store)
    prepare(store)
    submit(store)
    # A logged event that tags and accepts a validated node in one step: the status it sets decides.
    revision = store.load(TASK).revision
    with open(map_file(tmp_path), "ab") as handle:
        handle.write(json.dumps({"op": "update_node", "by": "parent", "id": "map-code", "status": "accepted",
                                 "reason": None, "failure_class": "task_drift",
                                 "rev": revision + 1}).encode("utf-8") + b"\n")
    workmap = store.load(TASK)
    assert workmap.revision == revision and workmap.nodes["map-code"]["status"] == "validated"
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    revision = store.load(TASK).revision
    for event in ({"op": "update_node", "id": "map-code", "failure_class": "task_drift"},
                  {"op": "update_node", "id": "map-code", "status": "accepted", "reason": None,
                   "failure_class": "task_drift"}):
        with open(map_file(tmp_path), "ab") as handle:
            handle.write(json.dumps({"by": "parent", **event, "rev": revision + 1}).encode("utf-8") + b"\n")
        workmap = store.load(TASK)
        assert workmap.revision == revision and workmap.nodes["map-code"]["failure_class"] is None
    assert store.applied_commits(map_file(tmp_path).name)[1][-1][-1]["rev"] == revision


def test_the_applied_commits_of_a_map_file_leave_out_a_torn_one(store, tmp_path):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "write", "failure_class": "task_drift"},
                       {"op": "update_node", "id": "map-code", "failure_class": "context_loss"}])
    name = map_file(tmp_path).name
    task_id, commits = store.applied_commits(name)
    assert task_id == TASK and [[event["rev"] for event in commit] for commit in commits] == [[1, 2, 3, 4, 5], [6, 7]]
    raw = map_file(tmp_path).read_bytes()
    map_file(tmp_path).write_bytes(raw[:raw.rindex(b"\n", 0, len(raw) - 1) + 20])  # the last line torn
    assert [len(commit) for commit in store.applied_commits(name)[1]] == [5]
    assert store.applied_commits("0" * 16 + ".jsonl") == (None, [])
    with pytest.raises(WorkmapError) as raised:
        store.applied_commits("../history.md")
    assert raised.value.code == "invalid_request"


def test_a_depends_on_cycle_is_refused(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_edge", "from": "map-code", "to": "write", "type": "depends_on"}])
    assert raised.value.code == "cycle"


def test_a_depends_on_edge_to_a_goal_is_refused(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_edge", "from": "write", "to": "goal", "type": "depends_on"}])
    assert raised.value.code == "invalid_request" and "goal" in str(raised.value)
    # A goal never settles, so a dependant would never be ready; other edges to it are fine.
    store.apply(TASK, [{"op": "add_edge", "from": "goal", "to": "write", "type": "depends_on"},
                       {"op": "add_edge", "from": "write", "to": "goal", "type": "contradicts"}])


@pytest.mark.parametrize("op", [
    {"op": "add_node", "id": "x", "title": "Lone \ud800 surrogate"},
    {"op": "update_node", "id": "write", "summary": "Lone \udfff surrogate"},
    {"op": "update_node", "id": "write", "status": "blocked", "reason": "Lone \ud83d surrogate"},
])
def test_text_that_utf8_cannot_encode_is_an_invalid_request(store, tmp_path, op):
    plan(store)
    before = map_file(tmp_path).read_bytes()
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [op])
    assert raised.value.code == "invalid_request" and "UTF-8" in str(raised.value)
    assert map_file(tmp_path).read_bytes() == before


def test_a_stale_expected_revision_is_refused(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "close"}], expected_revision=4)
    assert raised.value.code == "revision_conflict"
    assert store.apply(TASK, [{"op": "close"}], expected_revision=5)["revision"] == 6


def test_a_closed_map_refuses_operations(store):
    plan(store)
    store.apply(TASK, [{"op": "close"}])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_node", "id": "late", "title": "Too late"}])
    assert raised.value.code == "map_closed"


def test_too_many_operations_are_refused(store):
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_node", "id": f"n{i}", "title": "Node"} for i in range(MAX_OPS + 1)])
    assert raised.value.code == "invalid_request"


def test_a_torn_last_line_is_skipped_and_never_glued(store, tmp_path):
    plan(store)
    with open(map_file(tmp_path), "ab") as handle:
        handle.write(b'{"op": "add_node", "id": "torn"')
    store.apply(TASK, [{"op": "add_node", "id": "after", "title": "After the tear"}])
    workmap = store.load(TASK)
    assert "after" in workmap.nodes and "torn" not in workmap.nodes


def test_a_torn_commit_applies_none_of_its_events(store, tmp_path):
    plan(store)
    store.apply(TASK, [{"op": "add_node", "id": "lost-a", "title": "Lost"},
                       {"op": "add_node", "id": "lost-b", "title": "Lost too"},
                       {"op": "add_edge", "from": "lost-b", "to": "lost-a", "type": "depends_on"}])
    raw = map_file(tmp_path).read_bytes()
    map_file(tmp_path).write_bytes(raw[:raw.rindex(b"\n", 0, len(raw) - 1) + 20])  # the batch's last line torn
    workmap = store.load(TASK)
    assert workmap.revision == 5 and "lost-a" not in workmap.nodes and "lost-b" not in workmap.nodes
    # The next commit reuses the lost revisions; the torn batch still never applies.
    assert store.apply(TASK, [{"op": "add_node", "id": "kept-a", "title": "Kept"},
                              {"op": "add_node", "id": "kept-b", "title": "Kept too"},
                              {"op": "add_node", "id": "kept-c", "title": "Kept as well"}])["revision"] == 8
    workmap = store.load(TASK)
    assert workmap.revision == 8 and list(workmap.nodes) == ["goal", "map-code", "write", "kept-a", "kept-b",
                                                             "kept-c"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_a_linked_map_file_is_refused(store, tmp_path):
    plan(store)
    target = tmp_path / "elsewhere.jsonl"
    map_file(tmp_path).rename(target)
    map_file(tmp_path).symlink_to(target)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "close"}])
    assert raised.value.code == "unsafe_store"


def test_a_valid_result_settles_its_node_and_readies_the_dependant(store):
    plan(store)
    workmap = store.load(TASK)
    assert not is_ready(workmap, workmap.nodes["write"])
    prepare(store)
    receipt = submit(store)
    assert receipt == {"task_id": TASK, "node": "map-code", "status": "validated", "level": "V2",
                       "revision": 7, "duplicate": False}
    workmap = store.load(TASK)
    assert workmap.nodes["map-code"]["summary"] == "Mapped"
    assert is_ready(workmap, workmap.nodes["write"])
    assert store.result_text(TASK, "map-code") == "mapped code"


def test_an_accepted_node_settles_a_routine_or_load_bearing_need_whatever_its_level(store):
    plan(store)
    prepare(store)
    # A completed stage with no passed check is validated V1: below the V2 a dependant needs.
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, outcome={**OUTCOME, "level": "V1",
                                                  "checks": {"passed": 0, "failed": 0, "not_run": 1}},
                        handback="line")
    workmap = store.load(TASK)
    assert not settled(workmap.nodes["map-code"]) and not is_ready(workmap, workmap.nodes["write"])
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    workmap = store.load(TASK)
    assert settled(workmap.nodes["map-code"]) and is_ready(workmap, workmap.nodes["write"])


def test_a_critical_node_below_v3_is_accepted_only_with_the_users_v4(store):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    prepare(store)
    submit(store)  # validated V2
    # Accepting it without V4 would leave it unsettled, and an accepted node takes no verdict.
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    assert raised.value.code == "invalid_transition" and "V4" in str(raised.value)
    assert store.load(TASK).nodes["map-code"]["status"] == "validated"
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", "level": "V4"}])
    assert settled(store.load(TASK).nodes["map-code"])


def test_a_verified_critical_node_is_accepted_without_v4(store):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    prepare(store)
    submit(store)
    verify(store, {})  # a clean review: verified at V3
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    node = store.load(TASK).nodes["map-code"]
    assert node["status"] == "accepted" and node["level"] == "V3" and settled(node)


def test_a_new_attempt_starts_again_at_v0(store):
    plan(store)
    prepare(store)
    submit(store)  # validated V2
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    assert store.load(TASK).nodes["map-code"]["level"] == "V2"  # kept until the node is prepared again
    prepare(store, revision=SECOND, attempt="2")
    node = store.load(TASK).nodes["map-code"]
    assert node["status"] == "prepared" and node["level"] == "V0"


def test_a_second_different_result_for_one_contract_is_refused(store):
    plan(store)
    prepare(store)
    submit(store)
    assert submit(store)["duplicate"] is True
    with pytest.raises(WorkmapError) as raised:
        submit(store, text="another map")
    assert raised.value.code == "already_submitted"


def test_a_result_for_an_earlier_attempt_is_refused(store):
    plan(store)
    prepare(store, revision=FIRST)
    prepare(store, revision=SECOND, attempt="2")
    with pytest.raises(WorkmapError) as raised:
        submit(store, revision=FIRST)
    assert raised.value.code == "stale_contract"


def test_the_same_result_of_a_contract_after_a_new_attempt_is_stale(store):
    """A repeated submission of an old contract is refused as stale, not answered as a duplicate."""
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    prepare(store, revision=SECOND, attempt="2")
    with pytest.raises(WorkmapError) as raised:
        submit(store)  # the first contract's identical result
    assert raised.value.code == "stale_contract"


def test_repeated_invalid_submissions_send_the_node_to_needs_attention(store):
    plan(store)
    prepare(store)
    for count in range(1, INVALID_LIMIT + 1):
        assert store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["string_too_long"]) == count
    assert store.load(TASK).nodes["map-code"]["status"] == "needs_attention"


def test_a_goal_cannot_be_prepared(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.check_preparable(TASK, "goal", [])
    assert raised.value.code == "node_not_preparable"


def test_an_input_must_be_settled_and_returns_its_stored_text(store):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.check_preparable(TASK, "write", ["map-code"])
    assert raised.value.code == "input_not_ready"
    prepare(store)
    submit(store)
    assert store.check_preparable(TASK, "write", ["map-code"]) == [("map-code", "mapped code")]


def server_event(store, event):
    """Append one server event as a later PR's writer would (verdicts, extra result fields)."""
    name = f"{map_key(TASK)}.jsonl"
    with store._writing(name) as (handle, records):
        return store._commit(handle, name, [{"by": "server", **event,
                                             "rev": store_module.fold(records).revision + 1}])


def test_a_node_keeps_the_highest_complexity_it_was_prepared_with(store):
    plan(store)
    for attempt, (revision, complexity) in enumerate(((FIRST, "high"), (SECOND, "low"), ("e" * 64, None)), 1):
        store.record_prepared(TASK, "map-code", contract_revision=revision, attempt_id=str(attempt),
                              complexity=complexity)
        assert required_level(store.load(TASK).nodes["map-code"]) == "V3", complexity


def test_a_disputed_node_can_be_an_input(store):
    plan(store)
    prepare(store)
    submit(store)
    verify(store, {"high": 1})
    assert store.load(TASK).nodes["map-code"]["status"] == "disputed"
    # The second verifier of a disputed stage is pinned on the stage's own result.
    assert store.check_preparable(TASK, "write", ["map-code"]) == [("map-code", "mapped code")]


def test_a_verifier_waits_for_a_target_whose_result_needs_attention(store):
    plan(store)
    store.apply(TASK, [{"op": "add_node", "id": "check", "title": "Check the map"},
                       {"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])
    prepare(store)
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, handback="line",
                        outcome={**OUTCOME, "status": "needs_attention", "level": "V0"})
    workmap = store.load(TASK)
    assert "result_sha256" in workmap.nodes["map-code"]["refs"]
    # workmap_inputs would refuse this target (input_not_ready), so its verifier is not ready either.
    assert not is_ready(workmap, workmap.nodes["check"])
    with pytest.raises(WorkmapError) as raised:
        store.check_preparable(TASK, "check", ["map-code"])
    assert raised.value.code == "input_not_ready"
    prepare(store, revision=SECOND, attempt="2")
    submit(store, revision=SECOND)
    workmap = store.load(TASK)
    assert is_ready(workmap, workmap.nodes["check"])


def test_a_prepared_again_node_drops_the_previous_results_fields(store):
    plan(store)
    prepare(store, node="write")
    store.record_result(TASK, "write", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, handback="line",
                        outcome={**OUTCOME, "status": "needs_attention", "level": "V0", "summary": "Half done",
                                 "findings": {"high": 1}, "limitations": 2, "result_status": "input_required",
                                 "question": "Which branch?",
                                 "escalation": {"tier": "inherit", "reason": "status_partial"}})
    node = store.load(TASK).nodes["write"]
    assert node["question"] == "Which branch?" and node["checks"] is not None
    prepare(store, node="write", revision=SECOND, attempt="2")
    node = store.load(TASK).nodes["write"]
    assert node["status"] == "prepared"
    assert {key: node[key] for key in ("summary", "checks", "findings", "limitations", "result_status",
                                       "question", "escalation", "handback")} == {
        "summary": "", "checks": None, "findings": None, "limitations": 0, "result_status": None,
        "question": None, "escalation": None, "handback": None}


def test_a_prepared_again_node_shows_the_parents_latest_summary(store):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "The change itself"}])
    prepare(store, node="write")
    store.record_result(TASK, "write", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, handback="line",
                        outcome={**OUTCOME, "status": "needs_attention", "level": "V0", "summary": "Half done"})
    assert store.load(TASK).nodes["write"]["summary"] == "Half done"
    prepare(store, node="write", revision=SECOND, attempt="2")
    assert store.load(TASK).nodes["write"]["summary"] == "The change itself"


def test_a_refuted_dependency_makes_its_dependant_stale(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "refuted", "reason": "Wrong file"}])
    workmap = store.load(TASK)
    assert is_stale(workmap, workmap.nodes["write"])


def results_file(tmp_path):
    return tmp_path / "data" / "workmap" / f"{map_key(TASK)}.results.jsonl"


def contents(path):
    return path.read_bytes() if path.exists() else None


def cap(monkeypatch, limit):
    """Cap every file of the store at ``limit`` bytes and leave the usage records no share of it,
    so a map's events have the whole cap, as they had before usage records (#1048)."""
    monkeypatch.setattr(store_module, "USAGE_MAX_BYTES", 0)
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", limit)


def test_a_full_map_refuses_an_apply_and_changes_nothing(store, tmp_path, monkeypatch):
    plan(store)
    before = contents(map_file(tmp_path))
    cap(monkeypatch, len(before) + 50)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_node", "id": "late", "title": "One node too many"}])
    assert raised.value.code == "store_full"
    assert contents(map_file(tmp_path)) == before and contents(results_file(tmp_path)) is None


@pytest.mark.parametrize("full", ["map", "results"])
def test_a_full_store_refuses_a_result_and_changes_neither_file(store, tmp_path, monkeypatch, full):
    plan(store)
    prepare(store)
    text = "r" * (100 if full == "map" else 5000)
    submit(store, node="map-code", revision=FIRST, text=text)  # one record in each file
    prepare(store, node="write", revision=SECOND, attempt="2")
    before = (contents(map_file(tmp_path)), contents(results_file(tmp_path)))
    # map: the short text still fits its file, but the event no longer fits the map;
    # results: the long text no longer fits its file, though the event would fit the map.
    limit = len(before[0]) + 50 if full == "map" else len(before[1]) + len(text) // 2
    assert limit > max(len(before[0]), 2 * len(before[1]) if full == "map" else len(before[1]))
    cap(monkeypatch, limit)
    with pytest.raises(WorkmapError) as raised:
        submit(store, node="write", revision=SECOND, text=text)
    assert raised.value.code == "store_full"
    assert (contents(map_file(tmp_path)), contents(results_file(tmp_path))) == before


def test_keeping_a_result_does_not_parse_the_results_file(store, monkeypatch):
    plan(store)
    prepare(store)
    parsed = []
    real = safe_store.read_records

    def read_records(raw, max_bytes, path, **kwargs):
        parsed.append(path.name)
        return real(raw, max_bytes, path, **kwargs)

    monkeypatch.setattr(safe_store, "read_records", read_records)
    submit(store, attempt="1")  # an explicit attempt: the helper would otherwise read the map first
    assert parsed == [f"{map_key(TASK)}.jsonl"]  # the map only, under its lock


def test_an_oversized_map_is_an_unsafe_store(store, tmp_path, monkeypatch):
    """A log is read up to the store's cap and is unsafe one byte past it. The usage records'
    budget is a share of that cap and no room beside it (#1048): it widens no read, and a write
    refuses such a log as a read does."""
    plan(store)
    before = contents(map_file(tmp_path))
    assert store_module.USAGE_MAX_BYTES > 0
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", len(before))
    assert store.load(TASK).revision == 5
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", len(before) - 1)
    for touch in (lambda: store.load(TASK), lambda: store.history(TASK),
                  lambda: store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "One more"}])):
        with pytest.raises(WorkmapError) as raised:
            touch()
        assert raised.value.code == "unsafe_store"
    assert contents(map_file(tmp_path)) == before


def test_concurrent_writers_number_every_revision_once(tmp_path):
    WorkmapStore(tmp_path).apply(TASK, [{"op": "add_node", "id": f"s{worker}", "title": "Stage"}
                                        for worker in range(4)])
    errors = []

    def write(worker):
        own = WorkmapStore(tmp_path)  # one store per thread, as the server makes one per call
        try:
            for round_ in range(5):
                own.apply(TASK, [{"op": "add_node", "id": f"n{worker}-{round_}", "title": "Node"},
                                 {"op": "update_node", "id": f"s{worker}", "summary": f"round {round_}"}])
                revision = f"{worker}{round_}".ljust(64, "0")
                own.record_prepared(TASK, f"n{worker}-{round_}", contract_revision=revision,
                                    attempt_id=str(round_), complexity=None)
                text = f"result {worker} {round_}"
                own.record_result(TASK, f"n{worker}-{round_}", contract_revision=revision, attempt_id=str(round_),
                                  text=text, sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                                  outcome=OUTCOME, handback="line")
        except BaseException as error:  # reported below; a thread's exception is otherwise lost
            errors.append(error)

    threads = [threading.Thread(target=write, args=(worker,)) for worker in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    events = [json.loads(line) for line in map_file(tmp_path).read_text(encoding="utf-8").split("\n") if line]
    revisions = [event["rev"] for event in events]
    # The open event, four nodes, then per worker and round two operations, one preparation, one result.
    assert revisions == list(range(1, 6 + 4 * 5 * 4))
    workmap = WorkmapStore(tmp_path).load(TASK)
    assert workmap.revision == revisions[-1] and len(workmap.nodes) == 4 + 4 * 5
    for worker in range(4):
        for round_ in range(5):
            assert workmap.nodes[f"n{worker}-{round_}"]["status"] == "validated"
            assert WorkmapStore(tmp_path).result_text(TASK, f"n{worker}-{round_}") == f"result {worker} {round_}"


def test_an_unknown_map_is_reported(store):
    with pytest.raises(WorkmapError) as raised:
        store.check_preparable(TASK, "write", [])
    assert raised.value.code == "unknown_map"
    assert store.load(TASK) is None and store.list_maps() == ([], 0)


# --- the shared safe-file module ----------------------------------------------------


def test_read_records_drops_what_keep_refuses_as_it_parses(tmp_path, monkeypatch):
    raw = b'{"n": 1}\n[2]\nnot json\n{"n": 3}\n'
    path = tmp_path / "store.jsonl"
    assert safe_store.read_records(raw, 100, path) == [{"n": 1}, [2], {"n": 3}]
    calls = []

    def loads(line):
        calls.append("parse")
        return json.loads(line)

    def keep(record):
        calls.append("keep")
        return isinstance(record, dict)

    monkeypatch.setattr(safe_store, "json", SimpleNamespace(loads=loads))
    assert safe_store.read_records(raw, 100, path, keep=keep) == [{"n": 1}, {"n": 3}]
    # Each record is judged right after it is parsed, so a refused one is never kept in the list.
    assert calls == ["parse", "keep", "parse", "keep", "parse", "parse", "keep"]


# json.dumps(ensure_ascii=False) leaves these raw, and str.splitlines() breaks a line at each.
LINE_BREAKS = "\u2028 \u2029 \u0085"


def test_read_records_splits_only_at_newlines(tmp_path):
    raw = (json.dumps({"text": LINE_BREAKS}, ensure_ascii=False) + "\n{\"n\": 2}\n").encode("utf-8")
    assert safe_store.read_records(raw, 1000, tmp_path / "store.jsonl") == [{"text": LINE_BREAKS}, {"n": 2}]


def test_a_result_holding_unicode_line_breaks_reads_back(store):
    plan(store)
    prepare(store)
    text = f"first {LINE_BREAKS} last"
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text=text,
                        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(), outcome=OUTCOME, handback="line")
    assert store.result_text(TASK, "map-code") == text
    assert store.check_preparable(TASK, "write", ["map-code"]) == [("map-code", text)]
    # A summary is one line, as the binding cuts it: one holding line breaks is refused, not stored.
    prepare(store, node="write", revision=SECOND)
    with pytest.raises(WorkmapError) as raised:
        store.record_result(TASK, "write", contract_revision=SECOND, attempt_id="1", text=text, sha256=digest(text),
                            outcome={**OUTCOME, "summary": f"Mapped {LINE_BREAKS}"}, handback="line")
    assert raised.value.code == "invalid_request"


CREATE = os.O_RDWR | os.O_CREAT | os.O_APPEND


def test_a_fresh_map_directory_ignores_itself_in_git(store, tmp_path):
    plan(store)
    ignore = tmp_path / "data" / "workmap" / ".gitignore"
    assert ignore.read_text(encoding="utf-8") == "*\n"
    assert not (tmp_path / "data" / ".gitignore").exists()  # only the store's own directory


@pytest.mark.parametrize("anchored", [True, False])
def test_a_creating_open_writes_the_ignore_file_only_when_it_is_absent(tmp_path, monkeypatch, anchored):
    if anchored and not safe_store.ANCHORED:
        pytest.skip("POSIX descriptor-relative opens")
    monkeypatch.setattr(safe_store, "ANCHORED", anchored)
    with safe_store.store_directory(tmp_path, ("data", "store"), create=True, private=True):
        pass
    ignore = tmp_path / "data" / "store" / ".gitignore"
    assert ignore.read_text(encoding="utf-8") == "*\n"
    ignore.write_text("mine\n", encoding="utf-8")
    with safe_store.store_directory(tmp_path, ("data", "store"), create=True, private=True):
        pass
    assert ignore.read_text(encoding="utf-8") == "mine\n"  # an existing file is the user's
    with safe_store.store_directory(tmp_path, ("data", "other"), create=False, private=False) as missing:
        assert missing is None
    assert not (tmp_path / "data" / "other").exists()  # a reader creates nothing


def test_a_creating_open_whose_directory_is_gone_is_refused_not_missing(tmp_path):
    gone = tmp_path / "gone"  # the path a Windows store_directory yields
    with pytest.raises(safe_store.UnsafeStore, match="store.jsonl"):
        with safe_store.store_file(gone, "store.jsonl", CREATE, "r+b", private=True):
            pass
    with safe_store.store_file(gone, "store.jsonl", os.O_RDONLY, "rb", private=False) as handle:
        assert handle is None


@pytest.mark.skipif(not safe_store.ANCHORED, reason="POSIX descriptor-relative opens")
def test_a_creating_open_in_a_removed_directory_is_refused_not_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(safe_store, "CREATE_ATTEMPTS", 2)
    with safe_store.store_directory(tmp_path, ("data", "store"), create=True, private=True) as directory:
        (tmp_path / "data" / "store" / ".gitignore").unlink()
        (tmp_path / "data" / "store").rmdir()
        with pytest.raises(safe_store.UnsafeStore, match="store.jsonl"):
            with safe_store.store_file(directory, "store.jsonl", CREATE, "r+b", private=True):
                pass
        with safe_store.store_file(directory, "store.jsonl", os.O_RDONLY, "rb", private=False) as handle:
            assert handle is None


class Junction:
    """What Windows' lstat answers for a directory junction: a directory that is a reparse point."""

    st_file_attributes = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("create", [True, False])
def test_a_junction_on_the_path_checked_by_name_is_refused(tmp_path, monkeypatch, create):
    (tmp_path / "data" / "store").mkdir(parents=True)
    junction = tmp_path / "data"
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        return Junction(info) if os.fspath(path) == os.fspath(junction) else info

    monkeypatch.setattr(safe_store, "ANCHORED", False)  # the Windows path: each component by lstat
    monkeypatch.setattr(safe_store.os, "lstat", lstat)
    with pytest.raises(safe_store.UnsafeStore, match="data"):
        with safe_store.store_directory(tmp_path, ("data", "store"), create=create, private=create):
            pass
    assert os.listdir(tmp_path / "data" / "store") == []


NOT_ONE_NAME = ["", ".", "..", f"a{os.sep}b"] + ([f"a{os.altsep}b"] if os.altsep else [])


@pytest.mark.parametrize("part", NOT_ONE_NAME)
def test_store_directory_refuses_a_part_that_is_not_one_name(tmp_path, part):
    with pytest.raises(ValueError) as raised:
        with safe_store.store_directory(tmp_path, ("data", part), create=True, private=True):
            pass
    assert type(raised.value) is ValueError
    assert list(tmp_path.iterdir()) == []  # refused before the first component was opened or made


@pytest.mark.parametrize("name", NOT_ONE_NAME + [f"..{os.sep}escape.jsonl"])
def test_store_file_refuses_a_name_that_is_not_one_name(tmp_path, name):
    store = tmp_path / "data" / "store"
    with safe_store.store_directory(tmp_path, ("data", "store"), create=True, private=True) as directory:
        for where in (directory, store):  # the POSIX descriptor and the Windows path
            with pytest.raises(ValueError) as raised:
                with safe_store.store_file(where, name, CREATE, "r+b", private=True):
                    pass
            assert type(raised.value) is ValueError
    assert os.listdir(tmp_path / "data") == ["store"] and os.listdir(store) == [".gitignore"]


@pytest.mark.parametrize("status", ["refuted", "superseded", "blocked"])
def test_a_result_for_a_node_the_parent_settled_is_refused(store, status):
    plan(store)
    prepare(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": status, "reason": "Decided"}])
    with pytest.raises(WorkmapError) as raised:
        submit(store)
    assert raised.value.code == "node_not_open"
    assert store.load(TASK).nodes["map-code"]["status"] == status
    assert store.result_text(TASK, "map-code") is None


def test_a_result_for_a_closed_map_is_refused(store):
    plan(store)
    prepare(store)
    store.apply(TASK, [{"op": "close"}])
    with pytest.raises(WorkmapError) as raised:
        submit(store)
    assert raised.value.code == "node_not_open"


def test_a_worker_may_still_submit_after_its_invalid_results(store):
    plan(store)
    prepare(store)
    for _ in range(INVALID_LIMIT):
        store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["string_too_long"])
    assert store.load(TASK).nodes["map-code"]["status"] == "needs_attention"
    assert submit(store)["status"] == "validated"


def test_a_needs_attention_node_refuses_another_contracts_result(store):
    plan(store)
    prepare(store)
    for _ in range(INVALID_LIMIT):
        store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["string_too_long"])
    with pytest.raises(WorkmapError) as raised:
        submit(store, revision=SECOND)
    assert raised.value.code == "node_not_open"


def test_a_result_for_an_accepted_node_is_refused(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    with pytest.raises(WorkmapError) as raised:
        submit(store, revision=SECOND)
    assert raised.value.code == "node_not_open"


ATTENTION = {**OUTCOME, "status": "needs_attention", "level": "V0"}


def test_a_contract_that_already_has_a_result_is_not_prepared_again(store):
    plan(store)
    prepare(store)
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, outcome=ATTENTION, handback="line")
    assert store.load(TASK).nodes["map-code"]["status"] == "needs_attention"
    for call in (lambda: store.check_preparable(TASK, "map-code", [], contract_revision=FIRST),
                 lambda: prepare(store)):
        with pytest.raises(WorkmapError) as raised:
            call()
        assert raised.value.code == "attempt_reused" and "new attempt_id" in str(raised.value)
    assert store.load(TASK).nodes["map-code"]["status"] == "needs_attention"
    assert prepare(store, revision=SECOND, attempt="2") > 0  # a new attempt is still welcome


NEW_ATTEMPT = "call get_subagent_context for the node with a new attempt_id"


@pytest.mark.parametrize("held", ["needs_attention", "planned", "blocked", "disputed"])
def test_a_refusal_on_a_spent_unsettled_node_names_the_new_attempt(store, held):
    """Its contract takes no other result, so each refusal names the way to a corrected one, which then
    works. Only from needs_attention can the parent accept the recorded result too, with a reason."""
    plan(store)
    prepare(store)
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, outcome=OUTCOME if held == "disputed" else ATTENTION, handback="line")
    if held == "disputed":
        verify(store, {"high": 1}, revision="9" * 64)
    elif held != "needs_attention":
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": held,
                            **({"reason": "Decided"} if held == "blocked" else {})}])
    assert target(store)["status"] == held
    first = "set the node back to planned, " if held == "blocked" else ""
    way = f"a new attempt, which the parent prepares: {first}{NEW_ATTEMPT}"
    stands = "a result that stands as recorded is accepted by the parent instead, with a reason"
    accept = {"op": "update_node", "id": "map-code", "status": "accepted", "reason": "It stands"}
    for operation in (DONE,) if held == "needs_attention" else (accept, {**accept, "level": "V4"}, DONE):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, [operation])
        assert raised.value.code == "invalid_transition" and way in str(raised.value)
        assert (stands in str(raised.value)) is (held == "needs_attention")
    with pytest.raises(WorkmapError) as raised:
        submit(store, text="corrected map")
    assert raised.value.code == "already_submitted" and way in str(raised.value)
    assert (stands in str(raised.value)) is (held == "needs_attention")
    if held == "blocked":
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    prepare(store, revision=SECOND, attempt="2")
    assert submit(store, revision=SECOND, text="corrected map")["status"] == "validated"
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted"}])
    assert target(store)["status"] == "accepted" and store.result_text(TASK, "map-code") == "corrected map"


def test_a_refusal_on_a_closed_map_names_no_new_attempt(store):
    """A closed map takes no package, so the way on that an open one names would be refused there."""
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "close"}])
    with pytest.raises(WorkmapError) as raised:
        submit(store, text="corrected map")
    assert raised.value.code == "already_submitted" and str(raised.value).endswith(
        "the first is final; the map is closed, so the node takes no other")


def test_a_node_past_the_invalid_limit_is_told_of_a_new_attempt_and_a_running_one_is_not(store):
    plan(store)
    accept = [{"op": "update_node", "id": "map-code", "status": "accepted", "reason": "It stands"}]
    for prepared in (False, True):  # planned with no result, then with its worker still at work
        if prepared:
            prepare(store)
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, accept)
        assert str(raised.value) == ("ops[0]: only a validated, verified or accepted node can be accepted, or a "
                                     "needs_attention one that holds a result")
    for _ in range(INVALID_LIMIT):
        store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["string_too_long"])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, accept)  # it holds no result to accept, whatever the reason
    assert raised.value.code == "invalid_transition" and NEW_ATTEMPT in str(raised.value)
    assert "stands as recorded" not in str(raised.value)


def attend(store, node="map-code", revision=FIRST, attempt="1"):
    """A recorded result that did not validate, as one with a failed check."""
    prepare(store, node, revision, attempt)
    store.record_result(TASK, node, contract_revision=revision, attempt_id=attempt, text="mapped code",
                        sha256=MAPPED, outcome=ATTENTION, handback="line")


ACCEPT = {"op": "update_node", "id": "map-code", "status": "accepted", "reason": "The failed check is the finding"}


def test_a_result_that_needs_attention_is_accepted_only_with_a_reason(store):
    plan(store)
    attend(store)
    revision = store.load(TASK).revision
    for given in ({}, {"reason": None}, {"reason": "  "}, {"level": "V4"}):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", **given}])
        assert raised.value.code == "invalid_request" and "ops[0].reason is required text" in str(raised.value)
    assert (target(store)["status"], store.load(TASK).revision) == ("needs_attention", revision)
    store.apply(TASK, [ACCEPT])
    workmap = store.load(TASK)
    node = workmap.nodes["map-code"]
    # Nothing brought the result further, so the level stays V0 and its checks stay as reported.
    assert (node["status"], node["level"], node["reason"]) == ("accepted", "V0", ACCEPT["reason"])
    assert node["checks"] == ATTENTION["checks"] and node["refs"]["result_sha256"] == MAPPED
    assert settled(node) and is_ready(workmap, workmap.nodes["write"])
    assert store.check_preparable(TASK, "write", ["map-code"]) == [("map-code", "mapped code")]


def test_a_critical_result_that_needs_attention_is_accepted_only_with_the_users_v4(store):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    attend(store)
    for operation in (ACCEPT, {**ACCEPT, "risk": "critical"}):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, [operation])
        assert raised.value.code == "invalid_transition" and "critical" in str(raised.value)
    store.apply(TASK, [{**ACCEPT, "level": "V4"}])
    assert (target(store)["level"], target(store)["reason"]) == ("V4", ACCEPT["reason"]) and settled(target(store))


def test_an_accepted_result_keeps_its_reason_until_the_node_is_planned_again(store):
    plan(store)
    attend(store)
    store.apply(TASK, [ACCEPT])
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", "level": "V4"}])
    assert (target(store)["level"], target(store)["reason"]) == ("V4", ACCEPT["reason"])  # the user's word came later
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    assert target(store)["reason"] is None
    prepare(store, revision=SECOND, attempt="2")
    submit(store, revision=SECOND)
    store.apply(TASK, [ACCEPT])  # a validated result is accepted as before, and keeps no reason
    assert (target(store)["status"], target(store)["level"], target(store)["reason"]) == ("accepted", "V2", None)


def test_accepting_a_review_that_needs_attention_gives_its_target_no_verdict(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "add_node", "id": "check", "title": "Check it"},
                       {"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])
    store.record_prepared(TASK, "check", contract_revision=SECOND, attempt_id="1", complexity=None,
                          inputs={"map-code": MAPPED})
    store.record_result(TASK, "check", contract_revision=SECOND, attempt_id="1", text="review",
                        sha256=digest("review"), outcome={**ATTENTION, "findings": {}}, handback="line")
    store.apply(TASK, [{**ACCEPT, "id": "check"}])
    assert store.load(TASK).nodes["check"]["status"] == "accepted"
    assert (target(store)["status"], target(store)["level"]) == ("validated", "V2")


def test_the_fold_takes_an_acceptance_with_a_reason_only_as_the_writer_writes_it():
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None, "rev": 3}
    held = OPENED + [prepared, {**RESULT, "status": "needs_attention", "level": "V0", "rev": 4}]
    accepted = {"op": "update_node", "id": "a", "status": "accepted", "reason": "It stands", "rev": 5}
    workmap = store_module.fold(held + [accepted])
    assert (workmap.revision, workmap.nodes["a"]["status"], workmap.nodes["a"]["reason"]) == (5, "accepted", "It stands")
    for damaged in ({**accepted, "reason": None}, {**accepted, "reason": "x" * 301}, {**accepted, "risk": "critical"},
                    {**accepted, "ref": "a44964b1"}):
        assert store_module.fold(held + [damaged]).revision == 4
    # A reason on the acceptance of a validated result, or a node sent here by invalid submissions alone.
    assert store_module.fold(OPENED + [prepared, {**RESULT, "rev": 4}, accepted]).revision == 4
    invalid = [{"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": [], "rev": 4 + count,
                "status": "needs_attention" if count == INVALID_LIMIT - 1 else None} for count in range(INVALID_LIMIT)]
    empty = store_module.fold(OPENED + [prepared, *invalid, {**accepted, "rev": 4 + INVALID_LIMIT}])
    assert (empty.revision, empty.nodes["a"]["status"]) == (3 + INVALID_LIMIT, "needs_attention")


def test_an_input_that_needs_attention_names_the_new_attempt(store):
    plan(store)
    prepare(store)
    with pytest.raises(WorkmapError) as raised:
        store.check_preparable(TASK, "write", ["map-code"])
    assert str(raised.value) == "node map-code has no validated result yet"
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, outcome=ATTENTION, handback="line")
    with pytest.raises(WorkmapError) as raised:
        store.check_preparable(TASK, "write", ["map-code"])
    assert raised.value.code == "input_not_ready" and NEW_ATTEMPT in str(raised.value)


def test_a_contract_that_reached_the_invalid_limit_is_not_prepared_again(store):
    plan(store)
    prepare(store)
    for _ in range(INVALID_LIMIT):
        store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["string_too_long"])
    with pytest.raises(WorkmapError) as raised:
        prepare(store)
    assert raised.value.code == "attempt_reused"
    assert store.load(TASK).nodes["map-code"]["status"] == "needs_attention"


def test_preparing_the_same_revision_again_without_a_result_stays_accepted(store):
    plan(store)
    prepare(store)
    store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["string_too_long"])
    assert prepare(store) > 0
    assert store.load(TASK).nodes["map-code"]["status"] == "prepared"


@pytest.mark.parametrize("settle, code", [
    ("result", "already_submitted"),        # the parent validates the worker's one-line hand-back
    ("attention_result", "already_submitted"),
    ("reprepared", "stale_contract"),
    ("closed", "node_not_open"),
    ("refuted", "node_not_open"),
])
def test_an_invalid_submission_for_a_node_that_no_longer_takes_one_writes_nothing(store, tmp_path, settle, code):
    plan(store)
    prepare(store)
    if settle == "result":
        submit(store)
    elif settle == "attention_result":
        store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                            sha256=MAPPED, outcome=ATTENTION, handback="line")
    elif settle == "reprepared":
        prepare(store, revision=SECOND, attempt="2")
    elif settle == "closed":
        store.apply(TASK, [{"op": "close"}])
    else:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "refuted", "reason": "Decided"}])
    before = map_file(tmp_path).read_bytes()
    with pytest.raises(WorkmapError) as raised:
        store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["format"])
    assert raised.value.code == code
    assert map_file(tmp_path).read_bytes() == before
    assert store.load(TASK).invalid.get(FIRST, 0) == 0


def verify(store, findings, *, verifier="check", pins=None, revision=SECOND):
    """Prepare a verifier of map-code (pinning map-code's first result unless told otherwise); submit its review."""
    store.apply(TASK, [{"op": "add_node", "id": verifier, "title": "Check the map"},
                       {"op": "add_edge", "from": verifier, "to": "map-code", "type": "verifies"}])
    store.record_prepared(TASK, verifier, contract_revision=revision, attempt_id="1", complexity=None,
                          inputs={"map-code": MAPPED} if pins is None else pins)
    return store.record_result(TASK, verifier, contract_revision=revision, attempt_id="1", text="review",
                               sha256=digest("review"), handback="line",
                               outcome={**OUTCOME, "summary": "Reviewed", "findings": findings})


def test_a_clean_verifier_result_verifies_its_target(store):
    plan(store)
    prepare(store)
    submit(store)
    verify(store, {"low": 2})
    node = store.load(TASK).nodes["map-code"]
    assert node["status"] == "verified" and node["level"] == "V3"


def test_a_high_finding_disputes_the_target_and_staleness_follows(store):
    plan(store)
    prepare(store)
    submit(store)
    verify(store, {"high": 1})
    workmap = store.load(TASK)
    assert workmap.nodes["map-code"]["status"] == "disputed" and workmap.nodes["map-code"]["level"] == "V2"
    assert is_stale(workmap, workmap.nodes["write"])


def test_a_critical_node_readies_its_dependants_only_once_verified(store):
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    prepare(store)
    submit(store)
    assert not is_ready(store.load(TASK), store.load(TASK).nodes["write"])
    verify(store, {})
    assert is_ready(store.load(TASK), store.load(TASK).nodes["write"])


def target(store):
    return store.load(TASK).nodes["map-code"]


def test_a_refuted_target_becomes_disputed_whichever_severity_is_critical_or_high(store):
    plan(store)
    prepare(store)
    submit(store)
    verify(store, {"critical": 1})
    assert target(store)["status"] == "disputed"


def test_an_accepted_target_stays_accepted_at_v4(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", "level": "V4"}])
    verify(store, {"high": 1})
    assert target(store)["status"] == "accepted" and target(store)["level"] == "V4"
    verify(store, {}, verifier="clean", revision="9" * 64)
    assert target(store)["status"] == "accepted" and target(store)["level"] == "V4"


def test_a_target_that_needs_attention_gets_no_verdict(store):
    plan(store)
    prepare(store)
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, outcome=ATTENTION, handback="line")
    verify(store, {})
    assert target(store)["status"] == "needs_attention"
    assert store.load(TASK).nodes["check"]["status"] == "validated"


def test_a_target_re_attempted_after_the_verifier_was_prepared_gets_no_verdict(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "add_node", "id": "late", "title": "Late check"},
                       {"op": "add_edge", "from": "late", "to": "map-code", "type": "verifies"}])
    store.record_prepared(TASK, "late", contract_revision="f" * 64, attempt_id="1", complexity=None,
                          inputs={"map-code": MAPPED})
    verify(store, {"high": 1})  # a first verifier disputes the target, which takes a new attempt
    assert target(store)["status"] == "disputed"
    prepare(store, revision="c" * 64, attempt="2")
    submit(store, revision="c" * 64, text="remapped")
    assert target(store)["status"] == "validated"
    store.record_result(TASK, "late", contract_revision="f" * 64, attempt_id="1", text="review",
                        sha256=digest("review"), handback="line",
                        outcome={**OUTCOME, "summary": "Reviewed", "findings": {"high": 1}})
    assert target(store)["status"] == "validated"  # the dispute would have certified text it never saw
    assert store.load(TASK).nodes["late"]["status"] == "validated"


def test_a_verifier_that_did_not_pin_its_target_gets_no_verdict(store):
    plan(store)
    prepare(store)
    submit(store)
    verify(store, {"high": 1}, pins={})
    assert target(store)["status"] == "validated"
    verify(store, {}, verifier="other", pins={"write": MAPPED}, revision="9" * 64)
    assert target(store)["status"] == "validated"


def test_a_verifier_pinning_the_current_result_still_verifies_a_validated_target(store):
    plan(store)
    prepare(store)
    submit(store)
    verify(store, {})
    assert target(store)["status"] == "verified"


def test_a_generic_result_gives_no_verdict_through_a_verifies_edge_added_later(store):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "add_node", "id": "generic", "title": "A generic stage"}])
    store.record_prepared(TASK, "generic", contract_revision=SECOND, attempt_id="1", complexity=None,
                          inputs={"map-code": MAPPED})
    store.apply(TASK, [{"op": "add_edge", "from": "generic", "to": "map-code", "type": "verifies"}])
    store.record_result(TASK, "generic", contract_revision=SECOND, attempt_id="1", text="generic",
                        sha256=digest("generic"), handback="line", outcome=OUTCOME)  # findings None: not a review
    assert target(store)["status"] == "validated" and target(store)["level"] == "V2"
    assert store.load(TASK).nodes["generic"]["status"] == "validated"


REVIEW = {"contract_revision": SECOND, "attempt_id": "1", "text": "review", "sha256": digest("review"),
          "handback": "line", "outcome": {**OUTCOME, "summary": "Reviewed", "findings": {"low": 1}}}


@pytest.mark.parametrize("after", ["submit_again", "prepare_again", "invalid"])
def test_a_torn_result_and_verdict_commit_leaves_the_contract_open(store, tmp_path, after):
    plan(store)
    prepare(store)
    submit(store)
    store.apply(TASK, [{"op": "add_node", "id": "check", "title": "Check the map"},
                       {"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])
    store.record_prepared(TASK, "check", contract_revision=SECOND, attempt_id="1", complexity=None,
                          inputs={"map-code": MAPPED})
    store.record_result(TASK, "check", **REVIEW)
    raw = map_file(tmp_path).read_bytes()
    map_file(tmp_path).write_bytes(raw[:raw.rindex(b"\n", 0, len(raw) - 1) + 20])  # the verdict line torn
    assert store.load(TASK).nodes["check"]["status"] == "prepared" and target(store)["status"] == "validated"
    # Neither the result nor the verdict applied, so the contract has no result yet.
    if after == "submit_again":
        receipt = store.record_result(TASK, "check", **REVIEW)
        assert receipt["duplicate"] is False and receipt["status"] == "validated"
        assert store.load(TASK).nodes["check"]["status"] == "validated" and target(store)["status"] == "verified"
    elif after == "prepare_again":
        assert store.check_preparable(TASK, "check", ["map-code"], contract_revision=SECOND) == [
            ("map-code", "mapped code")]
        assert store.record_prepared(TASK, "check", contract_revision=SECOND, attempt_id="1", complexity=None,
                                     inputs={"map-code": MAPPED}) > 0
    else:
        assert store.record_invalid(TASK, "check", contract_revision=SECOND, codes=["format"]) == 1


@pytest.mark.parametrize("value", [["add_node"], {"op": "add_node"}, 3, None])
def test_an_operation_whose_op_is_not_a_string_is_an_invalid_request(store, value):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": value, "id": "extra", "title": "X"}])
    assert raised.value.code == "invalid_request" and "ops[0]" in str(raised.value)


OPENED = [{"op": "open", "task_id": TASK, "rev": 1},
          {"op": "add_node", "id": "a", "kind": "stage", "title": "A", "summary": "", "risk": "routine", "rev": 2}]


@pytest.mark.parametrize("damaged", [
    {"op": "add_edge", "from": "a", "to": "ghost", "type": "depends_on", "rev": 3},
    {"op": "add_edge", "from": "ghost", "to": "a", "type": "verifies", "rev": 3},
    {"op": "add_edge", "from": ["a"], "to": "a", "type": "depends_on", "rev": 3},
])
def test_a_committed_edge_to_a_missing_node_is_skipped_whole(damaged):
    workmap = store_module.fold(OPENED + [damaged])
    assert workmap.edges == [] and workmap.revision == 2
    assert workmap.nodes["a"]["changed"] == 2
    assert render_map(workmap).splitlines()[1] == "[planned V0] a: A"


NODE_B = {"op": "add_node", "id": "b", "kind": "stage", "title": "B", "summary": "", "risk": "routine"}


def test_a_second_committed_add_node_does_not_replace_the_node():
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None,
                "rev": 3}
    again = {"op": "add_node", "id": "a", "kind": "stage", "title": "Again", "summary": "", "risk": "routine",
             "rev": 4}
    workmap = store_module.fold(OPENED + [prepared, again])
    assert workmap.revision == 3
    assert workmap.nodes["a"]["title"] == "A" and workmap.nodes["a"]["status"] == "prepared"


@pytest.mark.parametrize("lost", [0, 1, 2])
def test_a_commit_that_lost_a_line_applies_none_of_its_events(lost):
    commit = [{**NODE_B, "id": f"n{rev}", "rev": rev, "commit": 5} for rev in (3, 4, 5)]
    assert set(store_module.fold(OPENED + commit).nodes) == {"a", "n3", "n4", "n5"}
    kept = [event for index, event in enumerate(commit) if index != lost]
    workmap = store_module.fold(OPENED + kept)
    assert workmap.revision == 2 and set(workmap.nodes) == {"a"}


def test_a_commit_with_an_event_that_fails_applies_none_of_its_events():
    commit = [{**NODE_B, "rev": 3, "commit": 4},
              {"op": "add_edge", "from": "b", "to": "ghost", "type": "depends_on", "rev": 4, "commit": 4}]
    workmap = store_module.fold(OPENED + commit)
    assert workmap.revision == 2 and set(workmap.nodes) == {"a"} and workmap.edges == []
    # The writer reuses the discarded revisions, and that commit applies.
    after = store_module.fold(OPENED + commit + [{**NODE_B, "rev": 3}])
    assert after.revision == 3 and set(after.nodes) == {"a", "b"}


def test_an_invalid_count_below_the_limit_marks_its_node_changed():
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None,
                "rev": 3}
    invalid = {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": ["x"], "status": None, "rev": 4}
    workmap = store_module.fold(OPENED + [prepared, invalid])
    assert workmap.nodes["a"]["changed"] == 4 and workmap.invalid == {FIRST: 1}


def test_an_invalid_count_for_a_missing_node_is_skipped():
    for status in (None, "needs_attention"):
        workmap = store_module.fold(OPENED + [{"op": "invalid", "id": "ghost", "contract_revision": FIRST,
                                               "codes": ["x"], "status": status, "rev": 3}])
        assert workmap.invalid == {} and workmap.invalid_codes == {} and workmap.revision == 2


def test_a_result_event_without_its_hash_changes_nothing():
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None,
                "rev": 3}
    damaged = {"op": "result", "id": "a", "status": "validated", "level": "V2", "summary": "Done",
               "checks": None, "findings": None, "limitations": 0, "handback": "line", "rev": 4}
    node = store_module.fold(OPENED + [prepared, damaged]).nodes["a"]
    assert node["status"] == "prepared" and node["summary"] == "" and "result_sha256" not in node["refs"]


def test_the_result_text_is_synced_before_the_map_names_it(store, monkeypatch):
    plan(store)
    prepare(store)
    order = []
    append_line = safe_store.append_line
    fsync = store_module.os.fsync

    def recording_append(handle, line, max_bytes, path):
        order.append(("append", path.name))
        append_line(handle, line, max_bytes, path)

    def recording_fsync(descriptor):
        order.append(("fsync", os.fstat(descriptor).st_size))
        fsync(descriptor)

    monkeypatch.setattr(store_module.safe_store, "append_line", recording_append)
    monkeypatch.setattr(store_module.os, "fsync", recording_fsync)
    submit(store)
    results, events = f"{map_key(TASK)}.results.jsonl", f"{map_key(TASK)}.jsonl"
    assert [step[0] if step[0] == "fsync" else step for step in order] == [
        ("append", results), "fsync", ("append", events)]
    assert order[1][1] == (store.directory / results).stat().st_size


def windows_lstat(**fields):
    """What Windows' lstat answers for a directory, with the reparse fields it sets."""
    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, **fields)


REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
SYMLINK_TAG = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
# A tag without the name-surrogate bit, like the one a synced folder's placeholder carries.
PLACEHOLDER_TAG = 0x9000001A


@pytest.mark.parametrize("info,plain", [
    (windows_lstat(), True),
    (windows_lstat(st_file_attributes=0x10), True),
    (windows_lstat(st_file_attributes=0x10 | REPARSE, st_reparse_tag=PLACEHOLDER_TAG), True),
    (windows_lstat(st_file_attributes=0x10 | REPARSE, st_reparse_tag=SYMLINK_TAG), False),
    (windows_lstat(st_file_attributes=0x10 | REPARSE, st_reparse_tag=MOUNT_POINT_TAG), False),
    (windows_lstat(st_file_attributes=0x10 | REPARSE, st_reparse_tag=0xA0000099), False),  # another surrogate
    (windows_lstat(st_file_attributes=0x10 | REPARSE), False),  # no tag to tell: refused
    (windows_lstat(st_file_attributes=0x10 | REPARSE, st_reparse_tag=0), False),
    (SimpleNamespace(st_mode=stat.S_IFLNK | 0o777), False),
])
def test_only_a_reparse_point_standing_for_another_path_is_refused(info, plain):
    assert safe_store.plain_directory(info) is plain


def test_a_placeholder_directory_on_the_path_checked_by_name_is_a_store(tmp_path, monkeypatch):
    real_lstat = os.lstat
    placeholder = tmp_path / "data"

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if os.fspath(path) != os.fspath(placeholder):
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid, st_ino=info.st_ino, st_dev=info.st_dev,
                               st_file_attributes=REPARSE, st_reparse_tag=PLACEHOLDER_TAG)

    monkeypatch.setattr(safe_store, "ANCHORED", False)  # the Windows path: each component by lstat
    monkeypatch.setattr(safe_store.os, "lstat", lstat)
    with safe_store.store_directory(tmp_path, ("data", "store"), create=True, private=False) as directory:
        assert directory == tmp_path / "data" / "store"


@pytest.mark.parametrize("damaged", [
    {"op": "result", "id": "a", "status": "validated", "level": "VX", "summary": "Done", "checks": None,
     "findings": None, "limitations": 0, "handback": "line", "result_sha256": MAPPED, "rev": 4},
    {"op": "update_node", "id": "a", "status": "finished", "rev": 4},
    {"op": "add_edge", "from": "a", "to": "a", "type": "blocks", "rev": 4},
])
def test_a_committed_event_with_a_value_out_of_range_is_skipped(damaged):
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None,
                "rev": 3}
    workmap = store_module.fold(OPENED + [prepared, damaged])
    assert workmap.revision == 3 and workmap.nodes["a"]["status"] == "prepared" and workmap.edges == []
    assert render_map(workmap)  # the views still render


def test_the_list_reads_only_the_most_recently_written_maps(store, monkeypatch):
    for index in range(3):
        store.apply(f"task-{index}", [{"op": "add_node", "id": "goal", "kind": "goal", "title": f"Goal {index}"}])
    maps, total = store.list_maps(limit=2)
    assert total == 3 and len(maps) == 2
    folded = []
    monkeypatch.setattr(store_module, "fold", lambda events: folded.append(1) or None)
    store.list_maps(limit=1)
    assert len(folded) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links stand in for a Windows reparse point")
def test_a_link_put_at_the_name_before_the_create_is_refused(tmp_path, monkeypatch):
    """Windows has no no-follow flag: a missing file is created exclusively, so a link that appeared
    after the lstat is not followed into its target."""
    target = tmp_path / "target.jsonl"
    target.write_text("", encoding="utf-8")
    path = tmp_path / "store.jsonl"
    path.symlink_to(target)
    monkeypatch.setattr(safe_store, "NO_FOLLOW", 0)  # as on Windows
    real_lstat = os.lstat
    seen = []

    def lstat_missing_once(name, *args, **kwargs):
        if os.fspath(name) == os.fspath(path) and not seen:
            seen.append(name)
            raise FileNotFoundError(name)  # the link appears between this lstat and the open
        return real_lstat(name, *args, **kwargs)

    monkeypatch.setattr(safe_store.os, "lstat", lstat_missing_once)
    with pytest.raises(safe_store.UnsafeStore):
        safe_store.open_store(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, private=True)
    assert target.read_text(encoding="utf-8") == ""


RESULT = {"op": "result", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "status": "validated", "level": "V2",
          "summary": "Done", "checks": None, "findings": None, "limitations": 0, "handback": "line",
          "result_sha256": MAPPED}


@pytest.mark.parametrize("damaged", [
    {**RESULT, "checks": [], "rev": 4},
    {**RESULT, "findings": ["high"], "rev": 4},
    # A result holds a status and level outcome_of gives, for the node's current contract.
    {**RESULT, "level": "V3", "rev": 4},
    {**RESULT, "status": "needs_attention", "rev": 4},
    {**RESULT, "contract_revision": SECOND, "rev": 4},
    # Text the views put on one line is held to what the writers leave: a node id of NODE_ID's
    # form, one line of single spaces within its limit, and a hand-back of "full" or "line".
    {"op": "add_node", "id": "B C", "kind": "stage", "title": "B", "summary": "", "risk": "routine", "rev": 4},
    {"op": "add_node", "id": "b", "kind": "stage", "title": "Line\nbreak", "summary": "", "risk": "routine", "rev": 4},
    {"op": "add_node", "id": "b", "kind": "stage", "title": "t" * 121, "summary": "", "risk": "routine", "rev": 4},
    {"op": "add_node", "id": "b", "kind": "stage", "title": "B", "summary": "two\nlines", "risk": "routine", "rev": 4},
    {"op": "update_node", "id": "a", "title": "Line break", "rev": 4},
    {"op": "update_node", "id": "a", "status": "blocked", "reason": "two\nlines", "rev": 4},
    {**RESULT, "summary": "two\nlines", "rev": 4},
    {**RESULT, "question": "two\nlines", "rev": 4},
    {**RESULT, "handback": "forged", "rev": 4},
    # References as get_subagent_context and the binding write them: a result for the node's own
    # attempt under a 64-hex hash, findings by severity, a package of a 64-hex contract revision,
    # an attempt id of a task id's form and inputs that pin node ids to result hashes.
    {**RESULT, "attempt_id": "2", "rev": 4},
    {**RESULT, "result_sha256": "not\na hash", "rev": 4},
    {**RESULT, "findings": {"forged\nline": 1}, "rev": 4},
    {"op": "prepared", "id": "a", "contract_revision": "X" * 64, "attempt_id": "2", "complexity": None, "rev": 4},
    {"op": "prepared", "id": "a", "contract_revision": SECOND, "attempt_id": "two\nlines", "complexity": None,
     "rev": 4},
    {"op": "prepared", "id": "a", "contract_revision": SECOND, "attempt_id": "2", "complexity": None,
     "inputs": {"B C": MAPPED}, "rev": 4},
    # The worker's own status is one the result schema allows, and an escalation has only the
    # validation's keys, each one line.
    {**RESULT, "result_status": "trusted\nforged: line", "rev": 4},
    {**RESULT, "result_status": "approved", "rev": 4},
    {**RESULT, "escalation": {"forged": "key"}, "rev": 4},
    {**RESULT, "escalation": {"reason": "two\nlines"}, "rev": 4},
    {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": [], "status": None,
     "escalation": {"tier": "inherit\nforged: line"}, "rev": 4},
    {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": ["schema\nforged: line"], "status": None,
     "rev": 4},
    {"op": "update_node", "id": "a", "level": None, "rev": 4},
    # The parent sets only its own statuses, accepts only a settled node, and gives a reason exactly
    # with refuted, superseded and blocked.
    {"op": "update_node", "id": "a", "status": "validated", "reason": None, "rev": 4},
    {"op": "update_node", "id": "a", "status": "accepted", "reason": None, "rev": 4},
    {"op": "update_node", "id": "a", "status": "blocked", "reason": None, "rev": 4},
    {"op": "update_node", "id": "a", "status": "planned", "reason": "No reason needed", "rev": 4},
    {"op": "update_node", "id": "a", "reason": "Without a status", "rev": 4},
    # A failure class is one of the closed set, never null.
    {"op": "update_node", "id": "a", "failure_class": "made_up", "rev": 4},
    {"op": "update_node", "id": "a", "failure_class": None, "rev": 4},
    {"op": "add_edge", "from": "a", "to": "a", "type": "depends_on", "rev": 4},
    # workmap_update refuses an edge from a node to itself whatever its type.
    {"op": "add_edge", "from": "a", "to": "a", "type": "verifies", "rev": 4},
    {"op": "add_edge", "from": "a", "to": "a", "type": "supersedes", "rev": 4},
    {"op": "add_edge", "from": "a", "to": "a", "type": "contradicts", "rev": 4},
    {"op": "verdict", "id": "a", "status": "verified", "rev": 4},
    # record_invalid writes no status below the limit, and nothing but needs_attention at it.
    {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": [], "status": "accepted", "rev": 4},
    {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": [], "status": "needs_attention", "rev": 4},
    {"op": "invalid", "id": "a", "contract_revision": SECOND, "codes": [], "status": None, "rev": 4},
    # Another contract for the attempt the node already holds.
    {"op": "prepared", "id": "a", "contract_revision": SECOND, "attempt_id": "1", "complexity": None, "rev": 4},
])
def test_a_committed_event_the_writers_would_refuse_is_skipped(damaged):
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None,
                "rev": 3}
    workmap = store_module.fold(OPENED + [prepared, damaged])
    assert workmap.revision == 3 and workmap.nodes["a"]["status"] == "prepared" and workmap.nodes["a"]["level"] == "V0"
    assert workmap.nodes["a"]["refs"] == {"contract_revision": FIRST, "attempt_id": "1"}
    assert workmap.edges == [] and workmap.invalid == {} and render_map(workmap)


def test_a_package_or_result_the_fold_would_skip_is_never_written(store):
    plan(store)
    for revision, attempt, inputs in (("X" * 64, "1", None), (FIRST, "two\nlines", None),
                                      (FIRST, "1", {"map-code": "short"})):
        with pytest.raises(WorkmapError) as raised:
            store.record_prepared(TASK, "write", contract_revision=revision, attempt_id=attempt, complexity=None,
                                  inputs=inputs)
        assert raised.value.code == "invalid_request"
    prepare(store)
    with pytest.raises(WorkmapError) as raised:  # a result for another attempt than the node holds
        submit(store, attempt="2")
    assert raised.value.code == "stale_contract"
    assert store.load(TASK).nodes["map-code"]["status"] == "prepared"


def test_an_invalid_count_keeps_its_codes_as_one_line_each(store):
    plan(store)
    prepare(store)
    store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["schema\nforged: line", "x" * 100, " "])
    assert store.load(TASK).invalid_codes[FIRST] == ["schema forged: line", "x" * 80]


def test_a_line_with_a_damaged_utf8_sequence_is_skipped(tmp_path):
    raw = b'{"text": "caf\xc3"}\n{"n": 2}\n'
    assert safe_store.read_records(raw, 1000, tmp_path / "store.jsonl") == [{"n": 2}]


@pytest.mark.parametrize("write", ["prepared", "result"])
def test_a_server_write_the_fold_would_skip_is_refused_before_anything_is_kept(store, tmp_path, write):
    plan(store)
    if write == "prepared":
        call = lambda: store.record_prepared(TASK, "map-code", contract_revision=FIRST, attempt_id="1",  # noqa: E731
                                             complexity="extreme")
    else:
        prepare(store)
        call = lambda: store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1",  # noqa: E731
                                           text="mapped code", sha256=MAPPED, handback="line",
                                           outcome={**OUTCOME, "checks": {"passed": "x", "failed": 0, "not_run": 0}})
    revision = store.load(TASK).revision
    with pytest.raises(WorkmapError) as raised:
        call()
    assert raised.value.code == "invalid_request" and store.load(TASK).revision == revision
    assert not (tmp_path / "data" / "workmap" / f"{map_key(TASK)}.results.jsonl").exists()  # no orphan text


def test_a_result_whose_hash_is_not_its_texts_is_refused(store, tmp_path):
    # The text is served only under its own hash: accepted, it would leave the node validated
    # with a result that neither the view nor a dependant's inputs could read.
    plan(store)
    prepare(store)
    revision = store.load(TASK).revision
    with pytest.raises(WorkmapError) as raised:
        submit(store, text="mapped code", sha=digest("other code"))
    assert raised.value.code == "invalid_request" and store.load(TASK).revision == revision
    assert target(store)["status"] == "prepared"
    assert not (tmp_path / "data" / "workmap" / f"{map_key(TASK)}.results.jsonl").exists()


def test_invalid_submissions_past_the_limit_keep_the_node_needing_attention(store):
    plan(store)
    prepare(store)
    for _ in range(INVALID_LIMIT + 2):
        store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["schema"])
    workmap = store.load(TASK)
    assert workmap.nodes["map-code"]["status"] == "needs_attention" and workmap.invalid[FIRST] == INVALID_LIMIT + 2


def test_a_stored_text_that_no_longer_matches_its_hash_is_not_served(store, tmp_path):
    plan(store)
    prepare(store)
    submit(store)
    results = tmp_path / "data" / "workmap" / f"{map_key(TASK)}.results.jsonl"
    record = json.loads(results.read_text(encoding="utf-8").strip())
    results.write_text(json.dumps({**record, "text": "forged code"}) + "\n", encoding="utf-8")
    assert store.result_text(TASK, "map-code") is None
    with pytest.raises(WorkmapError) as raised:  # and no worker is pinned on it
        store.check_preparable(TASK, "write", ["map-code"])
    assert raised.value.code == "input_not_ready"


@pytest.mark.parametrize("head", [{"op": "open", "task_id": TASK, "rev": 3},
                                  {"op": "open", "task_id": "two\nlines", "rev": 1}])
def test_a_log_that_does_not_open_as_apply_writes_it_is_no_map(head):
    node = {"op": "add_node", "id": "a", "kind": "stage", "title": "A", "summary": "", "risk": "routine",
            "rev": head["rev"] + 1}
    assert store_module.fold([head, node]) is None


def test_the_list_leaves_out_a_file_holding_another_tasks_map(store, tmp_path):
    store.apply(TASK, [{"op": "add_node", "id": "a", "title": "A"}])
    store.apply("task-2", [{"op": "add_node", "id": "b", "title": "B"}])
    directory = tmp_path / "data" / "workmap"
    (directory / f"{map_key('task-2')}.jsonl").write_bytes((directory / f"{map_key(TASK)}.jsonl").read_bytes())
    maps, total = store.list_maps()
    assert total == 2 and [workmap.task_id for workmap in maps] == [TASK]


def test_nothing_applies_after_the_map_is_closed():
    events = OPENED + [{"op": "close", "rev": 3},
                       {"op": "add_node", "id": "b", "kind": "stage", "title": "Late", "summary": "", "risk": "routine",
                        "rev": 4}]
    workmap = store_module.fold(events)
    assert workmap.closed and workmap.revision == 3 and "b" not in workmap.nodes


def test_a_verdict_without_the_review_that_gives_it_is_skipped():
    events = OPENED + [{"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1",
                        "complexity": None, "rev": 3},
                       {**RESULT, "rev": 4},
                       {"op": "verdict", "id": "a", "verifier": "ghost", "result_sha256": MAPPED,
                        "status": "verified", "level": "V3", "rev": 5}]
    workmap = store_module.fold(events)
    assert workmap.revision == 4 and workmap.nodes["a"]["status"] == "validated" and workmap.nodes["a"]["level"] == "V2"


def test_a_spent_contract_prepared_again_is_skipped():
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None}
    # needs_attention takes a package again, but only under a contract that has no result yet.
    attention = {**RESULT, "status": "needs_attention", "level": "V0"}
    events = OPENED + [{**prepared, "rev": 3}, {**attention, "rev": 4}, {**prepared, "attempt_id": "2", "rev": 5}]
    workmap = store_module.fold(events)
    assert workmap.revision == 4 and workmap.nodes["a"]["status"] == "needs_attention"
    assert workmap.nodes["a"]["refs"]["attempt_id"] == "1"


def test_a_result_outcome_the_fold_would_skip_is_never_written(store):
    plan(store)
    prepare(store)
    revision = store.load(TASK).revision
    with pytest.raises(WorkmapError) as raised:
        store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                            sha256=MAPPED, handback="line", outcome={**OUTCOME, "level": "V3"})
    assert raised.value.code == "invalid_request"
    assert store.load(TASK).revision == revision and store.load(TASK).nodes["map-code"]["status"] == "prepared"


def test_a_changed_package_for_the_same_attempt_is_refused(store):
    plan(store)
    prepare(store, revision=FIRST, attempt="1")
    with pytest.raises(WorkmapError) as raised:
        prepare(store, revision=SECOND, attempt="1")
    assert raised.value.code == "attempt_reused"
    prepare(store, revision=FIRST, attempt="1")  # the same package again is still accepted
    prepare(store, revision=SECOND, attempt="2")
    assert store.load(TASK).nodes["map-code"]["refs"]["contract_revision"] == SECOND


def test_a_failing_commit_is_undone_in_place_and_leaves_the_map_as_it_was():
    """A commit applies in place, and an event that fails undoes the ones before it: nodes, edges in
    their order, invalid counts, the map's title and the closed flag come back exactly, and the edge
    index agrees."""
    node = {**NODE_B, "id": "c"}
    base = OPENED + [{**NODE_B, "rev": 3}, {**node, "rev": 4},
                     {"op": "add_edge", "from": "b", "to": "a", "type": "depends_on", "rev": 5},
                     {"op": "add_edge", "from": "c", "to": "a", "type": "depends_on", "rev": 6},
                     {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None,
                      "rev": 7},
                     {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": ["x"], "status": None, "rev": 8}]
    before = store_module.fold(base)
    failing = [{"op": "remove_edge", "from": "b", "to": "a", "type": "depends_on"},
               {"op": "add_edge", "from": "c", "to": "b", "type": "depends_on"},
               {"op": "update_node", "id": "b", "title": "B2", "map_title": "Lost"},
               {"op": "invalid", "id": "a", "contract_revision": FIRST, "codes": ["y"], "status": None},
               {**NODE_B, "id": "d"}, {"op": "close"},
               {**NODE_B, "id": "e"}]  # nothing follows a close: the commit fails at its last event
    failing = [{**event, "rev": 9 + index, "commit": 9 + len(failing) - 1} for index, event in enumerate(failing)]
    after = store_module.fold(base + failing)
    assert after.revision == 8 and not after.closed and after.title is None
    assert after.nodes == before.nodes and after.edges == before.edges == [("b", "a", "depends_on"), ("c", "a", "depends_on")]
    assert after.invalid == before.invalid == {FIRST: 1} and after.invalid_codes == before.invalid_codes
    assert after.targets("b", "depends_on") == ["a"] and after.sources("a", "depends_on") == ["b", "c"]
    assert after.has_edge(("b", "a", "depends_on")) and not after.has_edge(("c", "b", "depends_on"))
    # The same commit without its failing event applies whole.
    applied = store_module.fold(base + [{**event, "commit": failing[-2]["rev"]} for event in failing[:-1]])
    assert applied.closed and applied.edges == [("c", "a", "depends_on"), ("c", "b", "depends_on")]
    assert applied.nodes["b"]["title"] == "B2" and applied.invalid == {FIRST: 2} and "d" in applied.nodes
    assert applied.title == "Lost"


def test_a_map_built_with_an_edge_list_indexes_it():
    workmap = store_module.WorkMap(task_id=TASK, edges=[("b", "a", "depends_on"), ("v", "a", "verifies")])
    assert workmap.targets("b", "depends_on") == ["a"] and workmap.sources("a", "verifies") == ["v"]
    assert workmap.has_edge(("v", "a", "verifies")) and not workmap.has_edge(("a", "b", "depends_on"))


def _two_event_commits(count):
    events, rev = [{"op": "open", "task_id": TASK, "rev": 1}], 1
    for index in range(count):
        for part in ("a", "b"):
            rev += 1
            events.append({**NODE_B, "id": f"n{index}{part}", "rev": rev, "commit": rev + (part == "a")})
    return events


def _edges_in_one_commit(length, long_from):
    events = [{"op": "open", "task_id": TASK}] + [{**NODE_B, "id": f"n{i}"} for i in range(length)]
    events += [{"op": "add_edge", "from": f"n{i}", "to": f"n{i - 1}", "type": "depends_on"} for i in range(1, length)]
    events += [{"op": "add_edge", "from": f"n{late}", "to": f"n{early}", "type": "depends_on"}
               for late in range(length - long_from, length) for early in range(0, late - 1)]
    return [{**event, "rev": number, "commit": len(events)} for number, event in enumerate(events, start=1)]


class _ScannedEdges(list):
    """An edge list that adds its length to ``counts["edge_visits"]`` whenever it is iterated
    (``for``, ``list()``, comprehensions, ``reversed``), searched (``in``, ``index``, ``count``,
    ``remove``), sliced or copied: the ways a scan of it is written. Concatenation, comparison, an
    in-place ``sort()`` and an integer-indexed loop are not counted; ``sorted()`` iterates and is."""

    def __init__(self, edges, counts):
        super().__init__(edges)
        self.counts = counts

    def _scan(self):
        self.counts["edge_visits"] += len(self)

    def __iter__(self):
        self._scan()
        return super().__iter__()

    def __reversed__(self):
        self._scan()
        return super().__reversed__()

    def __contains__(self, item):
        self._scan()
        return super().__contains__(item)

    def __getitem__(self, key):
        if isinstance(key, slice):
            self.counts["edge_visits"] += len(range(*key.indices(len(self))))
        return super().__getitem__(key)

    def index(self, *args):
        self._scan()
        return super().index(*args)

    def count(self, item):
        self._scan()
        return super().count(item)

    def remove(self, item):
        self._scan()
        super().remove(item)

    def copy(self):
        self._scan()
        return super().copy()


class _ScannedNodes(dict):
    """A node map that adds its length to ``counts["node_visits"]`` whenever it is traversed or
    copied (iteration, ``reversed``, ``keys``, ``values``, ``items``, ``copy``, ``dict()`` of it, a
    deep copy). Lookups by id are not counted, and neither is comparison, as for the edge list."""

    def __init__(self, nodes, counts):
        super().__init__(nodes)
        self.counts = counts

    def _scan(self):
        self.counts["node_visits"] += len(self)

    def __iter__(self):
        self._scan()
        return super().__iter__()

    def __reversed__(self):
        self._scan()
        return super().__reversed__()

    def keys(self):
        self._scan()
        return super().keys()

    def values(self):
        self._scan()
        return super().values()

    def items(self):
        self._scan()
        return super().items()

    def copy(self):
        self._scan()
        return super().copy()


@pytest.fixture
def fold_counts(monkeypatch):
    """What a fold builds, copies and scans: maps constructed, calls of copy.copy and copy.deepcopy
    on anything (a fold needs none), and the elements visited by traversals of a map's node dict and
    scans of its edge list. Every map the test's thread constructs while the fixture is active
    carries both counting containers. Only that thread is counted: the constructor and the copy
    functions are patched for the whole process, and a fold runs in the test's own thread, so a
    background thread copying or building something meanwhile adds nothing."""
    counts = {"maps": 0, "copies": 0, "node_visits": 0, "edge_visits": 0}
    original_init = store_module.WorkMap.__init__
    test_thread = threading.get_ident()

    def counting_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        if threading.get_ident() == test_thread:
            counts["maps"] += 1
            self.nodes = _ScannedNodes(self.nodes, counts)
            self.edges = _ScannedEdges(self.edges, counts)

    def counting(copier):
        def counted(*args, **kwargs):
            if threading.get_ident() == test_thread:
                counts["copies"] += 1
            return copier(*args, **kwargs)
        return counted

    monkeypatch.setattr(store_module.WorkMap, "__init__", counting_init)
    monkeypatch.setattr(store_module.copy, "deepcopy", counting(store_module.copy.deepcopy))
    monkeypatch.setattr(store_module.copy, "copy", counting(store_module.copy.copy))
    return counts


def test_the_counting_containers_count_each_way_of_scanning(fold_counts):
    """The instruments themselves: a Python that stopped routing one of these operations through the
    overridden methods would silently turn the fold test below into a test of nothing."""
    workmap = store_module.WorkMap(task_id=TASK)
    edges, nodes = workmap.edges, workmap.nodes
    assert isinstance(edges, _ScannedEdges) and isinstance(nodes, _ScannedNodes)
    edges.extend([("a", "b", "depends_on"), ("b", "c", "depends_on")])
    nodes.update(a={}, b={})
    edge_scans = [lambda: list(edges), lambda: [edge for edge in edges], lambda: list(reversed(edges)),
                  lambda: ("a", "b", "depends_on") in edges, lambda: edges[:], lambda: edges.copy(),
                  lambda: edges.index(("a", "b", "depends_on")), lambda: edges.count(("a", "b", "depends_on"))]
    for scan in edge_scans:
        before = fold_counts["edge_visits"]
        scan()
        assert fold_counts["edge_visits"] == before + 2, scan
    node_scans = [lambda: list(nodes), lambda: [node_id for node_id in nodes], lambda: list(reversed(nodes)),
                  lambda: list(nodes.values()), lambda: list(nodes.items()), lambda: dict(nodes),
                  lambda: nodes.copy()]
    for scan in node_scans:
        before = fold_counts["node_visits"]
        scan()
        assert fold_counts["node_visits"] >= before + 2, scan
    before = (fold_counts["copies"], fold_counts["node_visits"])
    store_module.copy.deepcopy(workmap)
    assert fold_counts["copies"] > before[0] and fold_counts["node_visits"] > before[1]
    before = fold_counts["copies"]
    store_module.copy.copy(workmap)
    assert fold_counts["copies"] == before + 1
    # Another thread's copies and maps are not the fold's.
    before, made = (fold_counts["copies"], fold_counts["maps"]), []
    other = threading.Thread(target=lambda: made.extend(
        [store_module.copy.copy(workmap), store_module.copy.deepcopy(workmap), store_module.WorkMap(task_id=TASK)]))
    other.start()
    other.join()
    assert len(made) == 3 and (fold_counts["copies"], fold_counts["maps"]) == before
    # Lookups by key are not scans.
    before = (fold_counts["node_visits"], fold_counts["edge_visits"])
    assert "a" in nodes and nodes.get("b") == {} and len(edges) == 2
    assert (fold_counts["node_visits"], fold_counts["edge_visits"]) == before


def _edges_in_two_event_commits(length):
    """A chain whose every commit adds a node and its depends_on edge to the previous one: a fold
    takes the multi-event path, with its undo records, while the edge list grows."""
    events, rev = [{"op": "open", "task_id": TASK, "rev": 1}, {**NODE_B, "id": "n0", "rev": 2}], 2
    for index in range(1, length):
        events.append({**NODE_B, "id": f"n{index}", "rev": rev + 1, "commit": rev + 2})
        events.append({"op": "add_edge", "from": f"n{index}", "to": f"n{index - 1}", "type": "depends_on",
                       "rev": rev + 2, "commit": rev + 2})
        rev += 2
    return events


def test_the_fold_copies_no_map_per_commit_and_scans_no_edge_list(fold_counts):
    """A copy of the whole map per commit made 1.46 MB of two-event commits fold in two minutes, and
    a cycle check over an unindexed edge list made 3,224 edges in one commit fold in six seconds; the
    web view folds on every poll. Both are counted here rather than timed (#790): a wall-clock bound
    failed on a machine running other test processes and would pass a quadratic fold on a fast one.

    The expected numbers are exact on purpose. A fold builds one map, copies nothing, and neither
    traverses the node dict nor scans the edge list, so a copy or a scan per commit or per edge
    shows as thousands. A legitimate design that needs one copy or one pass per fold changes the
    expected number here rather than loosening it to a bound.

    Not counted: the cycle check of each new depends_on edge, which walks the edge's dependencies
    through the index with one ``targets()`` call per node it reaches. That walk is the check
    itself and predates this test; on the chain log it makes 1,124,250 such calls, and on the
    one-commit log 170,500."""
    for log, nodes, edges, revision in ((_two_event_commits(4000), 8000, 0, 8001),
                                        (_edges_in_one_commit(120, 30), 120, 3224, 3345),
                                        (_edges_in_two_event_commits(1500), 1500, 1499, 3000)):
        fold_counts["maps"] = 0
        workmap = store_module.fold(log)
        assert (len(workmap.nodes), len(workmap.edges), workmap.revision) == (nodes, edges, revision)
        # Still the counting containers: a map that swapped them for plain ones would count nothing.
        assert isinstance(workmap.nodes, _ScannedNodes) and isinstance(workmap.edges, _ScannedEdges)
        assert {key: fold_counts[key] for key in ("maps", "copies", "node_visits", "edge_visits")} == {
            "maps": 1, "copies": 0, "node_visits": 0, "edge_visits": 0}


def test_a_node_changed_twice_in_one_commit_keeps_each_step(tmp_path):
    """One workmap_update may change a node more than once: each change is a step of the node's
    history with the status that event set, not the status its whole commit left."""
    workmap = WorkmapStore(tmp_path, clock=lambda: 1_764_000_000.0)
    workmap.apply(TASK, [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal"},
                         {"op": "add_node", "id": "a", "title": "A"}])
    workmap.apply(TASK, [{"op": "update_node", "id": "a", "status": "blocked", "reason": "waiting"},
                         {"op": "update_node", "id": "a", "status": "superseded", "reason": "replaced"}])
    workmap.apply(TASK, [{"op": "update_node", "id": "a", "status": "blocked", "reason": "again"},
                         {"op": "update_node", "id": "a", "status": "planned"}])
    steps = workmap.history(TASK).steps["a"]
    assert [(step["status"], step["op"], step["rev"]) for step in steps] == [
        ("planned", "add_node", 3), ("blocked", "update_node", 4), ("superseded", "update_node", 5),
        ("blocked", "update_node", 6), ("planned", "update_node", 7)]


# --- carry: start a map from the open nodes of another one (#973) ---------------------------------

NEXT = "task-2"
NEEDS_ATTENTION = {**OUTCOME, "status": "needs_attention", "level": "V0", "summary": "Stopped half way"}
UNCHECKED = {**OUTCOME, "level": "V1", "summary": "Done, nothing run",
             "checks": {"passed": 0, "failed": 0, "not_run": 1}}


def record(store, node, revision, outcome, text):
    """Prepare ``node`` under ``revision`` and record ``outcome`` as its result."""
    store.record_prepared(TASK, node, contract_revision=revision, attempt_id="1", complexity=None)
    store.record_result(TASK, node, contract_revision=revision, attempt_id="1", text=text, sha256=digest(text),
                        outcome=outcome, handback="line")


def worked(store):
    """A map with a node in every state a carry tells apart, and edges of both fates."""
    store.apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship the feature"},
        {"op": "add_node", "id": "map-code", "title": "Map the code", "risk": "routine"},
        {"op": "add_node", "id": "write", "title": "Write it", "summary": "The change itself"},
        {"op": "add_node", "id": "docs", "title": "Document it", "kind": "decision", "risk": "critical"},
        {"op": "add_node", "id": "release", "title": "Release it"},
        {"op": "add_node", "id": "survey", "title": "Survey the callers", "summary": "Every caller, by module"},
        {"op": "add_node", "id": "bench", "title": "Measure it"},
        {"op": "add_node", "id": "spike", "title": "Try the other design"},
        {"op": "add_node", "id": "legacy", "title": "Port the old path"},
        {"op": "add_node", "id": "notes", "title": "Write the notes"},
        {"op": "add_node", "id": "api", "title": "Shape the API"},
        {"op": "add_node", "id": "api-check", "title": "Review the API"},
        {"op": "add_node", "id": "gate", "title": "Check the gate", "risk": "routine"},
        {"op": "add_edge", "from": "write", "to": "map-code", "type": "depends_on"},
        {"op": "add_edge", "from": "docs", "to": "write", "type": "depends_on"},
        {"op": "add_edge", "from": "release", "to": "docs", "type": "depends_on"},
        {"op": "add_edge", "from": "release", "to": "legacy", "type": "depends_on"},
        {"op": "add_edge", "from": "notes", "to": "spike", "type": "depends_on"},
        {"op": "add_edge", "from": "bench", "to": "survey", "type": "verifies"},
        {"op": "add_edge", "from": "write", "to": "spike", "type": "contradicts"},
        {"op": "add_edge", "from": "write", "to": "legacy", "type": "supersedes"},
        {"op": "add_edge", "from": "release", "to": "notes", "type": "contradicts"},
        {"op": "add_edge", "from": "notes", "to": "bench", "type": "supersedes"},
        {"op": "add_edge", "from": "docs", "to": "api", "type": "depends_on"},
        {"op": "add_edge", "from": "api-check", "to": "api", "type": "verifies"},
    ])
    record(store, "map-code", FIRST, OUTCOME, "mapped code")  # validated V2 on a routine node: settled
    record(store, "api", "e" * 64, OUTCOME, "api shape")
    # A review with a high finding: it settles itself and disputes the node it verifies.
    store.record_prepared(TASK, "api-check", contract_revision="f" * 64, attempt_id="1", complexity=None,
                          inputs={"api": digest("api shape")})
    store.record_result(TASK, "api-check", contract_revision="f" * 64, attempt_id="1", text="review",
                        sha256=digest("review"), handback="line",
                        outcome={**OUTCOME, "summary": "Reviewed", "findings": {"high": 1}})
    record(store, "gate", "9" * 64, OUTCOME, "gate checked")
    record(store, "survey", SECOND, UNCHECKED, "surveyed")  # validated V1: below what a dependant needs
    record(store, "bench", "b" * 64, NEEDS_ATTENTION, "half a benchmark")
    store.record_prepared(TASK, "write", contract_revision="c" * 64, attempt_id="1", complexity="high")
    store.apply(TASK, [
        {"op": "update_node", "id": "docs", "status": "blocked", "reason": "Waiting for the wording"},
        {"op": "update_node", "id": "spike", "status": "refuted", "reason": "Slower in every run"},
        {"op": "update_node", "id": "legacy", "status": "superseded", "reason": "Dropped with the old path"},
        # Accepted at V2, then found to be critical: accepted, and still not what a dependant may build on.
        {"op": "update_node", "id": "gate", "status": "accepted"},
        {"op": "update_node", "id": "gate", "risk": "critical"},
    ])
    workmap = store.load(TASK)
    assert workmap.nodes["api"]["status"] == "disputed" and settled(workmap.nodes["api-check"])
    assert workmap.nodes["gate"]["status"] == "accepted" and not settled(workmap.nodes["gate"])
    return workmap


def test_a_carry_copies_the_open_nodes_and_the_edges_between_them(store, tmp_path):
    source = worked(store)
    before = map_file(tmp_path).read_bytes()
    answer = store.apply(NEXT, [{"op": "carry", "from": TASK}], expected_revision=0)
    # One open event, nine nodes, the status of the five blocked ones and six edges.
    assert answer == {"status": "applied", "task_id": NEXT, "revision": 21, "changed": [], "carried": {
        "from": TASK, "revision": source.revision, "closed": False, "nodes": 9, "edges": 6, "edges_left_out": 6,
        "left_out": {"except": {"count": 0, "ids": []}, "settled": {"count": 2, "ids": ["map-code", "api-check"]},
                     "refuted": {"count": 1, "ids": ["spike"]}, "superseded": {"count": 1, "ids": ["legacy"]}},
        # write lost only a finished dependency and docs still waits for the disputed api: neither is named.
        "replan": {"count": 2, "ids": ["release", "notes"]},
        # Every copied node whose status a worker or an acceptance had given it, by that status.
        "was": {"prepared": {"count": 1, "ids": ["write"]}, "validated": {"count": 1, "ids": ["survey"]},
                "needs_attention": {"count": 1, "ids": ["bench"]}, "disputed": {"count": 1, "ids": ["api"]},
                "accepted": {"count": 1, "ids": ["gate"]}}}}
    workmap = store.load(NEXT)
    assert list(workmap.nodes) == ["goal", "write", "docs", "release", "survey", "bench", "notes", "api", "gate"]
    # Edges of every type come along when both their ends do.
    assert workmap.edges == [("docs", "write", "depends_on"), ("release", "docs", "depends_on"),
                             ("bench", "survey", "verifies"), ("release", "notes", "contradicts"),
                             ("notes", "bench", "supersedes"), ("docs", "api", "depends_on")]
    # The parent's own fields come along; nothing of a worker's attempt does.
    for node_id, node in workmap.nodes.items():
        old = source.nodes[node_id]
        assert all(node[key] == old[key] for key in ("kind", "title", "risk"))
        assert node["summary"] == node["planned_summary"] == old["planned_summary"]
        assert node["level"] == "V0" and node["refs"] == {} and node["complexity"] == old["complexity"]
        assert {key: node[key] for key in store_module.NO_RESULT} == store_module.NO_RESULT
        assert node["carried"] == {"from": TASK, "revision": source.revision, "status": old["status"],
                                   "complexity": old["complexity"]}
    # A node that waited for the parent's decision arrives blocked, like one the parent had blocked, and
    # so does one that loses an unsettled dependency: release the superseded legacy, notes the refuted spike.
    assert {node_id: node["status"] for node_id, node in workmap.nodes.items()} == {
        "goal": "planned", "write": "planned", "docs": "blocked", "release": "blocked", "survey": "planned",
        "bench": "blocked", "notes": "blocked", "api": "blocked", "gate": "planned"}
    assert {node_id: node["carried"]["status"] for node_id, node in workmap.nodes.items()} == {
        "goal": "planned", "write": "prepared", "docs": "blocked", "release": "planned", "survey": "validated",
        "bench": "needs_attention", "notes": "planned", "api": "disputed", "gate": "accepted"}
    # What a node needs stays: once prepared as high, it needs V3 here too.
    assert workmap.nodes["write"]["complexity"] == "high" and required_level(workmap.nodes["write"]) == "V3"
    assert [node_id for node_id, node in workmap.nodes.items() if node["complexity"]] == ["write"]
    where = f"Carried from {TASK} at revision {source.revision}, where it was"
    without = f"Carried from {TASK} at revision {source.revision} without"
    assert {node_id: node["reason"] for node_id, node in workmap.nodes.items() if node["reason"]} == {
        "docs": "Waiting for the wording",
        "release": f"{without} legacy, which it needed there: plan it again, then set it to planned",
        "bench": f"{where} needs_attention: decide there, then set it to planned",
        "notes": f"{without} spike, which it needed there: plan it again, then set it to planned",
        "api": f"{where} disputed: decide there, then set it to planned"}
    assert workmap.nodes["survey"]["summary"] == "Every caller, by module"  # not the result's "Done, nothing run"
    # Its finished dependency stayed behind, so the prepared node is ready to be prepared here, and the
    # map view says what it was. No node that waited for the parent's decision is offered as ready, and
    # neither is notes, whose only dependency was refuted and stayed behind.
    assert [node["id"] for node in workmap.nodes.values() if is_ready(workmap, node)] == [
        "write", "survey", "gate"]
    lines = render_map(workmap).splitlines()
    assert "[planned V0] write: Write it (was prepared) — The change itself" in lines
    assert "[planned V0] survey: Survey the callers (was validated) — Every caller, by module" in lines
    assert "[blocked V0] bench: Measure it (verifies survey) (was needs_attention)" in lines
    assert "[blocked V0] api: Shape the API (was disputed)" in lines
    assert "[planned V0] gate: Check the gate (was accepted)" in lines
    assert "[blocked V0] docs: Document it (after write, api)" in lines and "[planned V0] goal: Ship the feature" in lines
    assert "[blocked V0] notes: Write the notes" in lines
    assert lines[-2:] == ["ready: write, survey, gate", "needs attention: none"]
    assert not any(is_stale(workmap, node) for node in workmap.nodes.values())
    # The map it came from is as it was, and no result text was copied.
    assert map_file(tmp_path).read_bytes() == before
    assert not (tmp_path / "data" / "workmap" / f"{map_key(NEXT)}.results.jsonl").exists()
    assert store.result_text(NEXT, "survey") is None


def test_a_carry_is_one_commit_of_events_every_reader_knows(store, tmp_path):
    worked(store)
    store.apply(NEXT, [{"op": "carry", "from": TASK}])
    path = tmp_path / "data" / "workmap" / f"{map_key(NEXT)}.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    blocked = ["add_node", "update_node"]
    assert [event["op"] for event in events] == ["open"] + ["add_node"] * 2 + blocked * 2 + ["add_node"] + blocked * 3 + [
        "add_node"] + ["add_edge"] * 6
    assert {event["commit"] for event in events} == {21} and {event["by"] for event in events} == {"parent"}
    # A write torn anywhere applies none of it: the map is not there at all.
    assert store_module.fold(events[:-1]) is None
    history = store.history(NEXT)
    steps = history.steps["docs"]
    assert [(step["status"], step["op"]) for step in steps] == [("planned", "add_node"), ("blocked", "update_node")]
    # The commit names a node in its add_node, its update_node and its edges: touched lists it once.
    assert history.touched == ["goal", "write", "docs", "release", "survey", "bench", "notes", "api", "gate"]


def test_a_carry_leaves_out_the_nodes_it_is_told_to(store):
    source = worked(store)
    answer = store.apply(NEXT, [{"op": "carry", "from": TASK, "except": ["write", "map-code", "write"]}])
    carried = answer["carried"]
    assert carried["nodes"] == 8 and carried["edges"] == 5 and carried["edges_left_out"] == len(source.edges) - 5
    # A node named in except is counted there, whatever else would have left it out.
    assert carried["left_out"]["except"] == {"count": 2, "ids": ["map-code", "write"]}
    assert carried["left_out"]["settled"] == {"count": 1, "ids": ["api-check"]}
    workmap = store.load(NEXT)
    assert "write" not in workmap.nodes and workmap.targets("docs", "depends_on") == ["api"]
    # docs waited for write, which stays behind unfinished: the answer names it with the two nodes whose
    # dependency was refuted or superseded. The settled map-code costs nobody a dependency.
    assert carried["replan"] == {"count": 3, "ids": ["docs", "release", "notes"]}
    # docs was blocked already: its reason names what it lost first, then the parent's own.
    assert workmap.nodes["docs"]["reason"] == (
        f"Carried from {TASK} at revision {source.revision} without write, which it needed there, and blocked "
        "there: Waiting for the wording")
    assert "prepared" not in carried["was"] and carried["was"]["validated"] == {"count": 1, "ids": ["survey"]}


def test_a_node_that_waited_for_the_parent_and_loses_what_it_verifies_names_both(store):
    source = worked(store)
    store.apply(NEXT, [{"op": "carry", "from": TASK, "except": ["survey"]}])
    node = store.load(NEXT).nodes["bench"]
    assert node["status"] == "blocked" and node["reason"] == (
        f"Carried from {TASK} at revision {source.revision}, where it was needs_attention, without survey: "
        "decide there, plan it again, then set it to planned")


def test_a_carry_answers_within_bounds_however_many_nodes_it_left_out(store, monkeypatch):
    monkeypatch.setattr(store_module, "CARRY_LISTED", 2)
    store.apply(TASK, [{"op": "add_node", "id": "keep", "title": "Keep"}]
                + [{"op": "add_node", "id": f"old-{index}", "title": "Old"} for index in range(5)]
                + [{"op": "add_edge", "from": "keep", "to": f"old-{index}", "type": "depends_on"} for index in range(5)]
                + [{"op": "update_node", "id": f"old-{index}", "status": "superseded", "reason": "Done elsewhere"}
                   for index in range(5)])
    carried = store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]
    assert carried["left_out"]["superseded"] == {"count": 5, "ids": ["old-0", "old-1"]}
    assert carried["nodes"] == 1 and carried["replan"] == {"count": 1, "ids": ["keep"]} and carried["was"] == {}
    # The map, not only the answer, names every dependency the node lost, whatever the answer's cap.
    node = store.load(NEXT).nodes["keep"]
    assert node["status"] == "blocked" and node["reason"] == (
        f"Carried from {TASK} at revision {store.load(TASK).revision} without old-0, old-1, old-2, old-3, old-4, "
        "which it needed there: "
        "plan it again, then set it to planned")


def test_a_carry_with_other_operations_is_all_or_nothing(store):
    worked(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "carry", "from": TASK},
                           {"op": "add_edge", "from": "goal", "to": "ghost", "type": "depends_on"}])
    assert raised.value.code == "unknown_node" and store.load(NEXT) is None
    answer = store.apply(NEXT, [{"op": "add_node", "id": "today", "title": "Today's own stage"},
                                {"op": "carry", "from": TASK},
                                {"op": "add_edge", "from": "today", "to": "write", "type": "depends_on"},
                                {"op": "update_node", "id": "docs", "status": "planned"}])
    # changed names what the other operations touched, never the carried nodes as such.
    assert answer["changed"] == ["docs", "today", "write"] and answer["carried"]["nodes"] == 9
    workmap = store.load(NEXT)
    assert list(workmap.nodes)[0] == "today" and workmap.nodes["docs"]["status"] == "planned"
    assert workmap.nodes["today"]["carried"] is None


def test_a_carried_node_names_the_map_it_was_copied_from_last(store):
    source = worked(store)
    store.apply(NEXT, [{"op": "carry", "from": TASK}])
    store.apply(NEXT, [{"op": "close"}])  # a closed map is still read
    second = store.load(NEXT)
    again = store.apply("task-3", [{"op": "carry", "from": NEXT}])["carried"]
    # The second map is closed, and nothing in it had a worker: every node was planned or blocked there.
    assert again["closed"] is True and again["was"] == {} and again["nodes"] == 9
    third = store.load("task-3")
    # A node blocked by the first carry keeps the reason that names the map holding its result.
    assert third.nodes["bench"]["carried"]["status"] == "blocked" and third.nodes["bench"]["reason"] == (
        f"Carried from {TASK} at revision {source.revision}, where it was needs_attention: "
        "decide there, then set it to planned")
    node = third.nodes["docs"]
    assert node["carried"] == {"from": NEXT, "revision": second.revision, "status": "blocked", "complexity": None}
    # The complexity travels map by map, although nothing prepared the node in the second one.
    assert second.nodes["write"]["status"] == "planned" and store.load("task-3").nodes["write"]["complexity"] == "high"
    assert node["status"] == "blocked" and node["reason"] == "Waiting for the wording"
    assert second.nodes["docs"]["carried"]["from"] == TASK and second.revision != source.revision


@pytest.mark.parametrize("ops, code, said", [
    ([{"op": "carry", "from": "task-9"}], "unknown_map", "ops[0]: no work map for task task-9"),
    ([{"op": "carry", "from": NEXT}], "invalid_request", "does not carry from itself"),
    ([{"op": "carry"}], "invalid_request", "ops[0].from is the task ID"),
    ([{"op": "carry", "from": "bad id"}], "invalid_request", "ops[0].from is the task ID"),
    ([{"op": "carry", "from": TASK, "except": "write"}], "invalid_request", "ops[0].except is a list"),
    ([{"op": "carry", "from": TASK, "except": ["Write"]}], "invalid_request", "ops[0].except[0]: a node id"),
    ([{"op": "carry", "from": TASK, "except": ["write", "ghost"]}], "unknown_node",
     f"ops[0].except[1]: map {TASK} has no node ghost"),
    ([{"op": "carry", "from": TASK, "only": ["write"]}], "invalid_request", "unknown fields: only"),
    ([{"op": "carry", "from": TASK, "except": ["goal"]}, {"op": "carry", "from": TASK}], "invalid_request",
     "ops[1]: one call carries from one map"),
    ([{"op": "add_node", "id": "write", "title": "Mine"}, {"op": "add_node", "id": "docs", "title": "Mine too"},
      {"op": "carry", "from": TASK}], "invalid_request",
     "ops[2]: this map already has write, docs; name them in except"),
    ([{"op": "carry", "from": TASK,
       "except": ["goal", "write", "docs", "release", "survey", "bench", "notes", "api", "gate"]}],
     "invalid_request", f"ops[0]: map {TASK} has no node to carry (9 except, 2 settled, 1 refuted, 1 superseded)"),
    ([{"op": "close"}, {"op": "carry", "from": TASK}], "map_closed", "the map is closed"),
    # The parent cannot write an origin itself: only a carry records one.
    ([{"op": "add_node", "id": "forged", "title": "Forged",
       "carried": {"from": TASK, "revision": 1, "status": "validated", "complexity": None}}], "invalid_request",
     "unknown fields: carried"),
])
def test_a_carry_the_map_cannot_take_is_refused_and_changes_no_map(store, tmp_path, ops, code, said):
    worked(store)
    before = map_file(tmp_path).read_bytes()
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, ops)
    assert raised.value.code == code and said in str(raised.value)
    assert store.load(NEXT) is None and map_file(tmp_path).read_bytes() == before


def test_a_refused_carry_names_ten_of_the_ids_the_map_already_has(store):
    ids = [f"n-{index:02d}" for index in range(12)]
    store.apply(TASK, [{"op": "add_node", "id": node_id, "title": "Open"} for node_id in ids])
    store.apply(NEXT, [{"op": "add_node", "id": node_id, "title": "Here already"} for node_id in ids])
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "carry", "from": TASK}])
    assert f"already has {', '.join(ids[:10])} and 2 more; name them in except" in str(raised.value)
    assert store.load(NEXT).revision == 13
    # With those named, a carry that then has nothing left says so instead of writing an empty change.
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "carry", "from": TASK, "except": ids}])
    assert "no node to carry (12 except, 0 settled, 0 refuted, 0 superseded)" in str(raised.value)


def test_a_carry_writes_at_most_its_bound_and_a_longer_one_writes_nothing(tmp_path, monkeypatch):
    def carried_map(root):
        return root / "data" / "workmap" / f"{map_key(NEXT)}.jsonl"
    probe, real = tmp_path / "probe", tmp_path / "real"
    probe.mkdir()
    real.mkdir()
    clock = lambda: 1_800_000_000.0  # noqa: E731: both stores stamp the same time, so their commits match
    worked(WorkmapStore(probe, clock=clock))
    WorkmapStore(probe, clock=clock).apply(NEXT, [{"op": "carry", "from": TASK}])
    length = len(carried_map(probe).read_bytes())  # the whole file is the carry's one commit
    store = WorkmapStore(real, clock=clock)
    worked(store)
    monkeypatch.setattr(store_module, "CARRY_MAX_BYTES", length - 1)
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "carry", "from": TASK}])
    assert raised.value.code == "invalid_request" and str(raised.value).startswith(
        f"ops[0]: this call would write {length} bytes, more than the {length - 1} a call that carries may write")
    # Refused before the write: no byte of it reaches the log, so nothing is left to take room.
    assert store.load(NEXT) is None and carried_map(real).read_bytes() == b""
    monkeypatch.setattr(store_module, "CARRY_MAX_BYTES", length)
    # The bound counts the call's whole commit, the other operations beside the carry included.
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "add_node", "id": "own", "title": "Mine"}, {"op": "carry", "from": TASK}])
    assert str(raised.value).startswith("ops[1]: this call would write") and store.load(NEXT) is None
    assert store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]["nodes"] == 9
    assert carried_map(real).read_bytes() == carried_map(probe).read_bytes()
    # A call that does not carry is not bounded by it.
    monkeypatch.setattr(store_module, "CARRY_MAX_BYTES", 1)
    assert store.apply(NEXT, [{"op": "add_node", "id": "own", "title": "Mine"}])["revision"] == 22


def test_the_carry_bound_counts_the_newline_that_ends_a_torn_last_line(tmp_path, monkeypatch):
    def carried_map(root):
        return root / "data" / "workmap" / f"{map_key(NEXT)}.jsonl"
    probe, real = tmp_path / "probe", tmp_path / "real"
    probe.mkdir()
    real.mkdir()
    clock = lambda: 1_800_000_000.0  # noqa: E731: both stores stamp the same time, so their commits match
    for root in (probe, real):
        worked(WorkmapStore(root, clock=clock))
        WorkmapStore(root, clock=clock).apply(NEXT, [{"op": "add_node", "id": "own", "title": "Mine"}])
    before = len(carried_map(probe).read_bytes())
    WorkmapStore(probe, clock=clock).apply(NEXT, [{"op": "carry", "from": TASK}])
    length = len(carried_map(probe).read_bytes()) - before  # the carry's one commit
    torn = b'{"op": "add_node", "id": "torn"'
    with open(carried_map(real), "ab") as handle:
        handle.write(torn)
    kept = carried_map(real).read_bytes()
    store = WorkmapStore(real, clock=clock)
    # After a torn line the write is the commit and the newline that ends that line, one byte more.
    monkeypatch.setattr(store_module, "CARRY_MAX_BYTES", length)
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "carry", "from": TASK}])
    assert str(raised.value).startswith(f"ops[0]: this call would write {length + 1} bytes, more than the {length}")
    assert carried_map(real).read_bytes() == kept
    monkeypatch.setattr(store_module, "CARRY_MAX_BYTES", length + 1)
    assert store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]["nodes"] == 9
    assert carried_map(real).read_bytes() == kept + b"\n" + carried_map(probe).read_bytes()[before:]


def test_the_carry_bound_is_a_twentieth_of_the_log_cap():
    assert store_module.CARRY_MAX_BYTES == store_module.MAX_STORE_BYTES // 20 == 1024 * 1024


def test_a_carry_names_the_copied_verifier_of_a_node_left_behind(store):
    store.apply(TASK, [
        {"op": "add_node", "id": "done", "title": "Finished stage", "risk": "routine"},
        {"op": "add_node", "id": "open", "title": "Open stage"},
        {"op": "add_node", "id": "check-done", "title": "Review the finished stage"},
        {"op": "add_node", "id": "check-open", "title": "Review the open stage"},
        {"op": "add_edge", "from": "check-done", "to": "done", "type": "verifies"},
        {"op": "add_edge", "from": "check-open", "to": "open", "type": "verifies"},
    ])
    record(store, "done", FIRST, OUTCOME, "done")  # validated V2 on a routine node: settled, so it stays behind
    carried = store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]
    assert carried["left_out"]["settled"] == {"count": 1, "ids": ["done"]} and carried["edges"] == 1
    # check-done has nothing to verify here and would be offered as ready: it arrives blocked, with a
    # reason that names the node it verified, and the answer names it.
    assert carried["replan"] == {"count": 1, "ids": ["check-done"]}
    workmap = store.load(NEXT)
    node = workmap.nodes["check-done"]
    assert workmap.targets("check-done", "verifies") == [] and not is_ready(workmap, node)
    assert node["status"] == "blocked" and node["reason"] == (
        f"Carried from {TASK} at revision {store.load(TASK).revision} without done, which it needed there: "
        "plan it again, then set it to planned")
    assert workmap.targets("check-open", "verifies") == ["open"] and workmap.nodes["check-open"]["status"] == "planned"


def test_every_carry_reason_fits_for_the_longest_ids(store):
    # The longest task id and node ids, a parent's reason of nearly the whole limit, and more lost
    # dependencies than any reason has room for.
    source_id = "t" * 128
    lost = [f"{index:02d}" + "d" * 38 for index in range(8)]
    ops = [{"op": "add_node", "id": node_id, "title": "Old"} for node_id in lost]
    for node_id in ("plain", "parked", "stuck"):
        ops.append({"op": "add_node", "id": node_id, "title": "Keep"})
        ops += [{"op": "add_edge", "from": node_id, "to": target, "type": "depends_on"} for target in lost]
    ops.append({"op": "update_node", "id": "parked", "status": "blocked", "reason": "Waiting " + "x" * 290})
    store.apply(source_id, ops)
    store.record_prepared(source_id, "stuck", contract_revision="b" * 64, attempt_id="1", complexity=None)
    store.record_result(source_id, "stuck", contract_revision="b" * 64, attempt_id="1", text="half",
                        sha256=digest("half"), outcome=NEEDS_ATTENTION, handback="line")
    revision = store.load(source_id).revision
    store.apply(NEXT, [{"op": "carry", "from": source_id, "except": lost}])
    nodes = store.load(NEXT).nodes  # the fold read every reason back
    assert all(len(nodes[node_id]["reason"]) <= store_module.REASON_MAX for node_id in ("plain", "parked", "stuck"))
    where = f"Carried from {source_id} at revision {revision}"
    assert nodes["plain"]["reason"] == (f"{where} without {lost[0]} and 7 more, which it needed there: plan it "
                                        "again, then set it to planned")
    # The lost ids come first; the parent's reason is cut to the room they leave.
    parked = nodes["parked"]["reason"]
    assert parked.startswith(f"{where} without {lost[0]} and 7 more, which it needed there, and blocked there: "
                             "Waiting xx") and parked.endswith("x…") and len(parked) == store_module.REASON_MAX
    stuck = nodes["stuck"]["reason"]
    assert stuck.startswith(f"{where}, where it was needs_attention, without ")
    assert stuck.endswith(": decide there, plan it again, then set it to planned")


def test_a_reason_names_every_lost_id_that_fits_and_counts_the_rest():
    naming = store_module._naming
    assert naming("lost ", ["a", "b"], ".") == "lost a, b."
    ids = [f"n{index:05d}" for index in range(20_000)]
    named = naming("h" * 100, ids, "t" * 100)
    assert named == "h" * 100 + ", ".join(ids[:10]) + " and 19990 more" + "t" * 100
    # Without room for one id, only the count is left.
    assert naming("h" * 250, ["a" * 40, "b" * 40], "t" * 30) == "h" * 250 + "2 nodes" + "t" * 30
    assert naming("h" * 250, ["a" * 40], "t" * 30) == "h" * 250 + "1 node" + "t" * 30


@pytest.mark.parametrize("closed", [False, True])
def test_a_result_of_an_attempt_that_still_ran_stays_with_the_map_it_ran_in(store, closed):
    plan(store)
    prepare(store)
    carried = store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]
    # The server cannot tell whether that worker still runs: the answer names the node, and says the
    # map it belongs to is still open.
    assert carried["was"] == {"prepared": {"count": 1, "ids": ["map-code"]}} and carried["closed"] is False
    if closed:
        store.apply(TASK, [{"op": "close"}])
        with pytest.raises(WorkmapError) as raised:
            submit(store)
        assert raised.value.code == "node_not_open" and store.load(TASK).nodes["map-code"]["status"] == "prepared"
    else:
        assert submit(store)["status"] == "validated" and store.result_text(TASK, "map-code") == "mapped code"
    # Either way the copy holds none of it, and its line still says the node was prepared elsewhere.
    copy = store.load(NEXT)
    assert copy.nodes["map-code"]["status"] == "planned" and copy.nodes["map-code"]["refs"] == {}
    assert store.result_text(NEXT, "map-code") is None
    assert "[planned V0] map-code: Map the code (was prepared)" in render_map(copy).splitlines()


def test_closing_the_carried_map_at_the_revision_it_read_refuses_a_write_made_after_the_copy(store):
    plan(store)
    carried = store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]
    assert carried["revision"] == store.load(TASK).revision == 5
    # An attempt prepared in the other map after the copy advances its revision, so the close the
    # guide prescribes is refused instead of stranding that attempt in a closed map.
    prepare(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "close"}], expected_revision=carried["revision"])
    assert raised.value.code == "revision_conflict" and not store.load(TASK).closed
    assert submit(store)["status"] == "validated"
    # Once that is settled, the close at the map's new revision goes through.
    assert store.apply(TASK, [{"op": "close"}], expected_revision=store.load(TASK).revision)["revision"] == 8
    assert store.load(TASK).closed
    # With nothing written after the copy, the close at the revision it read goes through at once.
    onward = store.apply("task-3", [{"op": "carry", "from": NEXT}])["carried"]
    assert store.apply(NEXT, [{"op": "close"}], expected_revision=onward["revision"])["status"] == "applied"


ORIGIN = {"from": "task-0", "revision": 7, "status": "validated", "complexity": None}


@pytest.mark.parametrize("origin", [
    None, [], "task-0", {}, {"from": "task-0", "revision": 7, "status": "validated"},
    {**ORIGIN, "note": "extra"},
    {**ORIGIN, "from": "two\nlines"}, {**ORIGIN, "from": 3},
    {**ORIGIN, "revision": 0}, {**ORIGIN, "revision": True}, {**ORIGIN, "revision": "7"}, {**ORIGIN, "revision": 7.5},
    # No log reaches such a revision, and a number long enough would fill the node's record.
    {**ORIGIN, "revision": store_module.ORIGIN_REVISION_MAX + 1}, {**ORIGIN, "revision": 10 ** 2500},
    # A carry copies no refuted or superseded node, and no status the map does not know.
    {**ORIGIN, "status": "refuted"}, {**ORIGIN, "status": "superseded"}, {**ORIGIN, "status": "finished"},
    {**ORIGIN, "status": ["validated"]},
    {**ORIGIN, "complexity": "extreme"}, {**ORIGIN, "complexity": ["high"]}, {**ORIGIN, "complexity": ""},
])
def test_a_committed_node_with_an_origin_no_carry_writes_is_skipped(origin):
    workmap = store_module.fold(OPENED + [{**NODE_B, "carried": origin, "rev": 3}])
    assert workmap.revision == 2 and set(workmap.nodes) == {"a"}
    kept = store_module.fold(OPENED + [{**NODE_B, "carried": ORIGIN, "rev": 3}])
    assert kept.revision == 3 and kept.nodes["b"]["carried"] == ORIGIN and kept.nodes["a"]["carried"] is None
    assert kept.nodes["b"]["complexity"] is None and render_map(kept)


def test_a_committed_origin_gives_its_node_the_complexity_it_names():
    assert store_module.ORIGIN_REVISION_MAX > store_module.MAX_STORE_BYTES  # above any revision a log holds
    origin = {**ORIGIN, "revision": store_module.ORIGIN_REVISION_MAX, "complexity": "high"}
    node = store_module.fold(OPENED + [{**NODE_B, "carried": origin, "rev": 3}]).nodes["b"]
    assert node["complexity"] == "high" and required_level(node) == "V3" and node["carried"] == origin


def test_the_reason_a_carry_writes_fits_the_longest_task_id(store):
    longest = "t" * 128
    store.apply(longest, [{"op": "add_node", "id": "asked", "title": "Stopped with a question"}])
    store.record_prepared(longest, "asked", contract_revision=FIRST, attempt_id="1", complexity=None)
    store.record_result(longest, "asked", contract_revision=FIRST, attempt_id="1", text="half", sha256=digest("half"),
                        outcome=NEEDS_ATTENTION, handback="line")
    store.apply(NEXT, [{"op": "carry", "from": longest}])
    node = store.load(NEXT).nodes["asked"]
    assert node["status"] == "blocked" and node["reason"].startswith(f"Carried from {longest} at revision 4, ")
    assert len(node["reason"]) < store_module.REASON_MAX


def test_a_carry_leaves_done_work_behind_and_blocks_the_copy_that_waits_for_the_user(store):
    """A done node settles what builds on it, so it stays behind. A critical one waits for the user's V4:
    copied as planned it would be offered as ready, and its finished work done again."""
    done = {"op": "update_node", "status": "done", "reason": "Merged before the map", "ref": "IEZhu/Agents#912"}
    store.apply(TASK, [
        {"op": "add_node", "id": "merged", "title": "Merged by hand"},
        {"op": "add_node", "id": "key", "title": "Rotate the key", "risk": "critical"},
        {"op": "add_node", "id": "next", "title": "Build on both"},
        {"op": "add_edge", "from": "next", "to": "merged", "type": "depends_on"},
        {"op": "add_edge", "from": "next", "to": "key", "type": "depends_on"},
        {**done, "id": "merged"}, {**done, "id": "key"}])
    carried = store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]
    assert carried["left_out"]["settled"] == {"count": 1, "ids": ["merged"]}
    assert carried["was"] == {"done": {"count": 1, "ids": ["key"]}} and carried["replan"]["count"] == 0
    copy = store.load(NEXT)
    assert copy.nodes["key"]["status"] == "blocked" and copy.nodes["key"]["ref"] is None
    assert copy.nodes["key"]["reason"] == (f"Carried from {TASK} at revision {carried['revision']}, where it was done: "
                                           "decide there, then set it to planned")
    assert not is_ready(copy, copy.nodes["next"])
    store.apply(NEXT, [{**done, "id": "key", "level": "V4"}])  # the user accepted the work
    copy = store.load(NEXT)
    assert is_ready(copy, copy.nodes["next"])


def test_a_carry_sent_again_after_its_answer_was_lost_names_the_revision_to_close_at(store):
    """Two parts, and the other map changed between them: the first part's revision is the one that refuses a close."""
    store.apply(TASK, [{"op": "add_node", "id": name, "title": name} for name in ("a", "b", "c")])
    first = store.apply(NEXT, [{"op": "carry", "from": TASK, "except": ["c"]}])["carried"]["revision"]
    store.apply(TASK, [{"op": "update_node", "id": "a", "summary": "Changed"}])
    second = store.apply(NEXT, [{"op": "carry", "from": TASK, "except": ["a", "b"]}])["carried"]["revision"]
    assert second > first
    with pytest.raises(WorkmapError) as raised:
        store.apply(NEXT, [{"op": "carry", "from": TASK}])
    assert raised.value.code == "invalid_request"
    assert f"copied 3 of them from revision {first}" in str(raised.value)
    assert f"close {TASK} with expected_revision={first}" in str(raised.value)
    # A node of this map's own under the same id came from no carry, so nothing is said of one.
    store.apply("task-3", [{"op": "add_node", "id": "a", "title": "Another a"}])
    with pytest.raises(WorkmapError) as raised:
        store.apply("task-3", [{"op": "carry", "from": TASK}])
    assert "earlier carry" not in str(raised.value)


# Work done before the map or outside it (#808): the parent marks it done with a reason and a reference.
DONE = {"op": "update_node", "id": "map-code", "status": "done", "reason": "Merged before the map",
        "ref": "IEZhu/Agents#912"}
# Links the writer refuses and the fold skips alike, whichever Python reads them: some Python versions'
# urlsplit raises for the bracket cases and others read past the extra text, so the rule is the authority
# rebuilt from the host and the port, and nothing else.
REFUSED_LINKS = [
    "http://example.com/pr/912", "ftp://example.com/pr/912",  # not https
    "https://user:token@github.com/IEZhu/Agents/pull/912",  # a user name and a token before the host
    "https://github.com@evil.example/pr/912",  # reads as github.com, opens evil.example
    "https://@example.com/pr/912",  # an empty user name
    "https://evil.example\\@github.com/IEZhu/Agents/pull/912",  # a browser reads \ as / and opens evil.example
    "https://github.com\\IEZhu/Agents/pull/912",
    "https://example.com/pr\\912",  # a backslash anywhere
    "https://[2001:db8::1]\\pr/912",
    "https://[2001:db8::1]junk/pr/912",  # text after the brackets
    "https://[2001:db8::1]junk:8443/pr/912",
    "https://a[2001:db8::1]/pr/912",  # text before them
    "https://[fe80::1%eth0]/pr/912",  # a zone names an interface of one machine
    "https://[fe80::1%25eth0]/pr/912",
    "https://[not-an-ipv6]/pr/912",
    "https://[192.0.2.1]/pr/912",  # an IPv4 address goes without brackets
    "https://example.com:/pr/912",  # a colon without a port
    "https://[2001:db8::1]:/pr/912",
    "https://example.com:08443/pr/912",  # a port with a leading zero
]


def test_done_settles_its_node_and_readies_its_dependant_without_making_it_stale(store):
    plan(store)
    store.apply(TASK, [{"op": "add_node", "id": "docs", "title": "Document it"},
                       {"op": "add_edge", "from": "docs", "to": "write", "type": "depends_on"}])
    store.apply(TASK, [DONE])
    workmap = store.load(TASK)
    node, write = workmap.nodes["map-code"], workmap.nodes["write"]
    assert (node["status"], node["level"], node["reason"], node["ref"]) == (
        "done", "V0", "Merged before the map", "IEZhu/Agents#912")
    assert settled(node) and is_ready(workmap, write) and not is_stale(workmap, write)
    # write is load_bearing, the default risk: done settles it at V0 as well.
    store.apply(TASK, [{**DONE, "id": "write"}])
    workmap = store.load(TASK)
    assert workmap.nodes["write"]["risk"] == "load_bearing" and settled(workmap.nodes["write"])
    assert is_ready(workmap, workmap.nodes["docs"]) and not is_stale(workmap, workmap.nodes["docs"])


@pytest.mark.parametrize("change, field", [
    ({"ref": None}, "ref"),
    ({"ref": " "}, "ref"),
    ({"ref": "PR 912"}, "ref"),  # words: the reason carries them
    ({"ref": "chat"}, "ref"),
    ({"ref": "n/a"}, "ref"),
    ({"ref": "#912"}, "ref"),  # which repository's?
    ({"ref": "IEZhu/Agents#0"}, "ref"),
    ({"ref": "group/sub/repo!45"}, "ref"),
    ({"ref": "IEZhu/Agents@50ec1523"}, "ref"),
    ({"ref": "abc123"}, "ref"),  # six hex digits: too short for a commit
    ({"ref": "a" * 41}, "ref"),
    ({"ref": "F" * 40}, "ref"),  # git prints a commit in lowercase
    *(({"ref": link}, "ref") for link in REFUSED_LINKS),
    ({"ref": "https://:443"}, "ref"),  # names no host
    ({"ref": "https://[broken"}, "ref"),  # an address in brackets that never closes
    ({"ref": "https://example.com:99999/pr/912"}, "ref"),  # a port above 65535
    ({"ref": "https://example.com:0/pr/912"}, "ref"),  # port 0, which no link opens
    ({"ref": "https://exa<mple.com/pr/912"}, "ref"),  # a host name of other characters
    ({"ref": "https://example.com/" + "x" * 290}, "ref"),  # longer than REF_MAX
    ({"ref": "https://example.com/\u202epr"}, "ref"),  # a right-to-left override is not printable
    ({"ref": ["IEZhu/Agents#912"]}, "ref"),
    ({"reason": None}, "reason"),
])
def test_done_is_refused_without_a_reason_and_one_valid_ref(store, change, field):
    plan(store)
    operation = {key: value for key, value in {**DONE, **change}.items() if value is not None}
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [operation])
    assert raised.value.code == "invalid_request" and f"ops[0].{field} " in str(raised.value)
    assert target(store)["status"] == "planned"
    store.apply(TASK, [DONE])  # the same node, with both
    assert target(store)["status"] == "done"


@pytest.mark.parametrize("ref", ["https://github.com/IEZhu/Agents/pull/912", "https://github.com/IEZhu/Agents/issues/808",
                                 "https://ci.example/runs/7?attempt=2", "https://ci.example:8443/runs/7",
                                 "https://[2001:db8::1]:8443/runs/7", "IEZhu/Agents#912", "50ec152", "a44964b1",
                                 "3afab3fea63f", "f" * 40,  # 3afab3fea63f: a journal entry id
                                 # A host in capitals, an address in capitals, an @ past the host.
                                 "https://GitHub.com/IEZhu/Agents/pull/912", "https://[2001:DB8::1]/runs/7",
                                 "https://www.npmjs.com/package/@types/node"])
def test_done_takes_a_commit_an_entry_id_an_issue_or_an_https_link_as_its_ref(store, ref):
    plan(store)
    store.apply(TASK, [{**DONE, "ref": f" {ref}  "}])  # trimmed as every text is
    assert target(store)["ref"] == ref


@pytest.mark.parametrize("operation", [
    {"op": "update_node", "id": "map-code", "status": "blocked", "reason": "Waiting", "ref": "a44964b1"},
    {"op": "update_node", "id": "map-code", "status": "planned", "ref": "a44964b1"},
    {"op": "update_node", "id": "map-code", "ref": "a44964b1"},
])
def test_a_ref_goes_only_with_done_and_leaves_with_it(store, operation):
    plan(store)
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [operation])
    assert raised.value.code == "invalid_request" and "a ref goes with status done" in str(raised.value)
    store.apply(TASK, [DONE, {"op": "update_node", "id": "map-code", "status": "blocked", "reason": "Reopened"}])
    assert (target(store)["status"], target(store)["ref"]) == ("blocked", None)


def test_a_goal_or_a_running_node_is_not_marked_done_and_a_set_aside_one_is(store):
    plan(store)
    prepare(store)  # map-code's worker may still submit
    for node, words in (("goal", "close the map"), ("map-code", "set it aside")):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, [{**DONE, "id": node}])
        assert raised.value.code == "invalid_transition" and words in str(raised.value)
    assert target(store)["status"] == "prepared"
    # Set aside, then done in the same call: the work was finished by hand.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "blocked", "reason": "Worker stopped"},
                       DONE])
    assert target(store)["status"] == "done"
    # The stopped worker's late submissions are refused, valid or not, and leave the node as it is.
    for late in (lambda: submit(store),
                 lambda: store.record_invalid(TASK, "map-code", contract_revision=FIRST, codes=["format"])):
        with pytest.raises(WorkmapError) as raised:
            late()
        assert raised.value.code == "node_not_open"
    assert target(store)["status"] == "done" and store.result_text(TASK, "map-code") is None


@pytest.mark.parametrize("held", ["validated", "needs_attention", "accepted", "planned"])
def test_a_node_that_holds_a_workers_result_is_not_marked_done(store, held):
    plan(store)
    prepare(store)
    store.record_result(TASK, "map-code", contract_revision=FIRST, attempt_id="1", text="mapped code",
                        sha256=MAPPED, outcome=ATTENTION if held == "needs_attention" else OUTCOME, handback="line")
    if held in ("accepted", "planned"):  # planned again, it still holds the result until a new package
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": held}])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [DONE])
    assert raised.value.code == "invalid_transition" and "holds a worker's result" in str(raised.value)
    assert target(store)["status"] == held and target(store)["ref"] is None


def test_done_replaces_the_superseded_workaround_and_is_marked_again_to_correct_its_ref(store):
    plan(store)
    # The workaround the issue saw: finished work marked superseded, which leaves its dependant stale.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "superseded", "reason": "Done before the map"}])
    workmap = store.load(TASK)
    assert is_stale(workmap, workmap.nodes["write"]) and not is_ready(workmap, workmap.nodes["write"])
    store.apply(TASK, [DONE])
    store.apply(TASK, [{**DONE, "ref": "https://github.com/IEZhu/Agents/pull/912"}])
    workmap = store.load(TASK)
    assert workmap.nodes["map-code"]["ref"] == "https://github.com/IEZhu/Agents/pull/912"
    assert is_ready(workmap, workmap.nodes["write"]) and not is_stale(workmap, workmap.nodes["write"])


@pytest.mark.parametrize("needs", ["critical", "complexity_high"])
def test_a_node_that_needs_v3_settles_as_done_only_with_the_users_v4(store, needs):
    plan(store)
    if needs == "critical":
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    else:  # a routine node once prepared with complexity high, whose worker was stopped
        store.record_prepared(TASK, "map-code", contract_revision=FIRST, attempt_id="1", complexity="high")
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "blocked", "reason": "Stopped"}])
    store.apply(TASK, [DONE])  # recorded, but no verdict ever raises a node without a result to V3
    workmap = store.load(TASK)
    node = workmap.nodes["map-code"]
    assert (node["status"], node["level"], required_level(node)) == ("done", "V0", "V3")
    assert not settled(node) and not is_ready(workmap, workmap.nodes["write"])
    assert render_map(workmap).splitlines()[-2:] == ["ready: none", "needs attention: map-code"]
    store.apply(TASK, [{**DONE, "level": "V4"}])
    workmap = store.load(TASK)
    assert workmap.nodes["map-code"]["level"] == "V4" and settled(workmap.nodes["map-code"])
    assert render_map(workmap).splitlines()[-2:] == ["ready: write", "needs attention: none"]


def test_done_never_keeps_a_v4_given_to_earlier_work(store):
    plan(store)
    store.apply(TASK, [{**DONE, "level": "V4"}])
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"},
                       {**DONE, "ref": "IEZhu/Agents#913"}])
    assert target(store)["level"] == "V0" and settled(target(store))  # routine: settled at V0
    # Raised to critical afterwards, it waits for the user's V4 on this work, not the earlier one.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    workmap = store.load(TASK)
    assert not settled(workmap.nodes["map-code"]) and not is_ready(workmap, workmap.nodes["write"])
    store.apply(TASK, [{**DONE, "ref": "IEZhu/Agents#913", "level": "V4"}])
    workmap = store.load(TASK)
    assert settled(workmap.nodes["map-code"]) and is_ready(workmap, workmap.nodes["write"])


@pytest.mark.parametrize("leave", [{"status": "planned"}, {"status": "blocked", "reason": "Reopened"},
                                   {"status": "refuted", "reason": "Not merged after all"},
                                   {"status": "superseded", "reason": "Replaced"}])
def test_a_node_that_leaves_done_leaves_the_users_v4_behind(store, leave):
    """A done node holds no result, so its V4 was the user's word on the done record alone: a node set back
    or aside shows V0, not a level no result of it ever reached."""
    plan(store)
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}, {**DONE, "level": "V4"}])
    store.apply(TASK, [{"op": "update_node", "id": "map-code", **leave}])
    workmap = store.load(TASK)
    node = workmap.nodes["map-code"]
    assert (node["status"], node["level"], node["ref"]) == (leave["status"], "V0", None)
    assert f"\n[{leave['status']} V0] map-code: " in render_map(workmap)


@pytest.mark.parametrize("kind", ["decision", "question"])
def test_a_decision_or_a_question_settled_outside_the_map_is_marked_done(store, kind):
    plan(store)
    store.apply(TASK, [{"op": "add_node", "id": "ask", "kind": kind, "title": "Which store?"},
                       {"op": "add_edge", "from": "map-code", "to": "ask", "type": "depends_on"}])
    store.apply(TASK, [{**DONE, "id": "ask", "reason": "Settled in the issue"}])
    workmap = store.load(TASK)
    assert (workmap.nodes["ask"]["status"], workmap.nodes["ask"]["ref"]) == ("done", "IEZhu/Agents#912")
    assert settled(workmap.nodes["ask"]) and is_ready(workmap, workmap.nodes["map-code"])


def test_a_node_that_verifies_others_is_never_marked_done_nor_a_done_node_a_verifier(store):
    plan(store)
    store.apply(TASK, [{"op": "add_node", "id": "check", "title": "Check the map"},
                       {"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{**DONE, "id": "check"}])
    assert raised.value.code == "invalid_transition" and "verifies others" in str(raised.value)
    # A check that never ran is set aside instead.
    store.apply(TASK, [{"op": "update_node", "id": "check", "status": "superseded", "reason": "Never ran"}])
    # Nor does a done node take a verifies edge afterwards, which would make it a check.
    store.apply(TASK, [{**DONE, "id": "write"}])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "add_edge", "from": "write", "to": "map-code", "type": "verifies"}])
    assert raised.value.code == "invalid_request" and "checks nothing" in str(raised.value)
    workmap = store.load(TASK)
    assert workmap.nodes["check"]["status"] == "superseded" and workmap.targets("write", "verifies") == []


@pytest.mark.parametrize("status", ["validated", "verified", "disputed"])
def test_a_done_node_never_becomes_validated_verified_or_accepted(store, status):
    plan(store)
    store.apply(TASK, [DONE])
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": status}])
    assert raised.value.code == "status_reserved"
    with pytest.raises(WorkmapError) as raised:  # accepted names a worker's result, which a done node lacks
        store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", "level": "V4"}])
    assert raised.value.code == "invalid_transition"
    assert (target(store)["status"], target(store)["level"]) == ("done", "V0")


def test_a_done_node_is_no_input_and_takes_no_verdict(store):
    plan(store)
    store.apply(TASK, [DONE, {"op": "add_node", "id": "check", "title": "Check the map"},
                       {"op": "add_edge", "from": "check", "to": "map-code", "type": "verifies"}])
    workmap = store.load(TASK)
    # The dependant builds on it; a verifier has no result to check, so it is never ready.
    assert is_ready(workmap, workmap.nodes["write"]) and not is_ready(workmap, workmap.nodes["check"])
    for node in ("write", "check"):
        with pytest.raises(WorkmapError) as raised:
            store.check_preparable(TASK, node, ["map-code"])
        assert raised.value.code == "input_not_ready" and "ref (IEZhu/Agents#912)" in str(raised.value)
    # A review prepared without that input gives the done node no verdict, whatever it found.
    store.record_prepared(TASK, "check", contract_revision=SECOND, attempt_id="1", complexity=None)
    store.record_result(TASK, "check", contract_revision=SECOND, attempt_id="1", text="review",
                        sha256=digest("review"), handback="line",
                        outcome={**OUTCOME, "summary": "Reviewed", "findings": {"high": 1}})
    assert (target(store)["status"], target(store)["level"]) == ("done", "V0")
    assert store.load(TASK).nodes["check"]["status"] == "validated"


def test_a_done_node_takes_no_package_until_it_is_planned_again(store):
    plan(store)
    store.apply(TASK, [DONE])
    for call in (lambda: store.check_preparable(TASK, "map-code", []),
                 lambda: store.record_prepared(TASK, "map-code", contract_revision=FIRST, attempt_id="1",
                                               complexity=None)):
        with pytest.raises(WorkmapError) as raised:
            call()
        assert raised.value.code == "node_not_preparable"
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    assert target(store)["ref"] is None
    prepare(store)
    assert submit(store)["status"] == "validated"


@pytest.mark.parametrize("marker", ["transaction.json", "maintenance.json"])
def test_done_waits_until_the_shared_services_update_commits(store, service_state_dir, monkeypatch, marker):
    """Until an update commits, a failed probation or recover puts the previous version back over these
    logs (src/daemon/update.py), and a version before done cannot read a map that holds one."""
    plan(store)
    (service_state_dir / marker).write_text("{}")
    for ops in ([DONE], [{"op": "update_node", "id": "map-code", "summary": "Merged"}, DONE]):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, ops)
        assert raised.value.code == "update_in_progress" and str(raised.value).startswith(f"ops[{len(ops) - 1}]: ")
    with pytest.raises(WorkmapError) as raised:  # nor does a new map open with a done node
        store.apply("task-2", [{"op": "add_node", "id": "merged", "title": "Merged"}, {**DONE, "id": "merged"}])
    assert raised.value.code == "update_in_progress" and store.load("task-2") is None
    # Nor does a carry: the previous version would let a dependant of a carried node start at too low a level.
    with pytest.raises(WorkmapError) as raised:
        store.apply("task-2", [{"op": "add_node", "id": "own", "title": "Own"}, {"op": "carry", "from": TASK}])
    assert raised.value.code == "update_in_progress" and str(raised.value).startswith("ops[1]: ")
    assert "at V2 where this one asks for V3" in str(raised.value) and store.load("task-2") is None
    # Every other write keeps the form the previous version reads, so it is taken meanwhile.
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "blocked", "reason": "Merging"}])
    assert (target(store)["status"], store.load(TASK).revision) == ("blocked", 6)
    (service_state_dir / marker).unlink()
    store.apply(TASK, [DONE])
    assert target(store)["status"] == "done"
    # Without AGENTS_SERVICE_DIR the process is no daemon, and no update runs beside a stdio server.
    (service_state_dir / marker).write_text("{}")
    monkeypatch.delenv("AGENTS_SERVICE_DIR")
    store.apply(TASK, [{**DONE, "id": "write"}])
    assert store.load(TASK).nodes["write"]["status"] == "done"


@pytest.mark.parametrize("marker", ["transaction.json", "maintenance.json"])
def test_an_acceptance_with_a_reason_waits_until_the_shared_services_update_commits(store, service_state_dir, marker):
    """A version before it skips that acceptance and every later commit, as with done. An acceptance without
    a reason keeps the form that version reads."""
    plan(store)
    attend(store)
    prepare(store, "write", SECOND)
    submit(store, "write", SECOND)
    (service_state_dir / marker).write_text("{}")
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [ACCEPT])
    assert raised.value.code == "update_in_progress" and "accept the node once the update has finished" in str(raised.value)
    store.apply(TASK, [{"op": "update_node", "id": "write", "status": "accepted"}])
    assert store.load(TASK).nodes["write"]["status"] == "accepted" and target(store)["status"] == "needs_attention"
    (service_state_dir / marker).unlink()
    store.apply(TASK, [ACCEPT])
    assert target(store)["status"] == "accepted"


DONE_EVENT = {"op": "update_node", "id": "a", "status": "done", "reason": "Merged", "ref": "a44964b1"}


@pytest.mark.parametrize("damaged", [
    {key: value for key, value in DONE_EVENT.items() if key != "ref"},
    {**DONE_EVENT, "ref": "two words"},
    {**DONE_EVENT, "ref": "chat"},
    {**DONE_EVENT, "ref": "#912"},
    *({**DONE_EVENT, "ref": link} for link in REFUSED_LINKS),
    {**DONE_EVENT, "ref": "https://:443"},
    {**DONE_EVENT, "ref": "https://[broken"},
    {**DONE_EVENT, "ref": "https://example.com/\u202e"},
    {**DONE_EVENT, "ref": 912},
    {**DONE_EVENT, "reason": None},
    {**DONE_EVENT, "level": "V3"},
    {**DONE_EVENT, "id": "g"},  # a goal
    {"op": "update_node", "id": "a", "status": "blocked", "reason": "Waiting", "ref": "a44964b1"},
    {"op": "update_node", "id": "a", "ref": "a44964b1"},
])
def test_the_fold_takes_done_only_as_the_writer_writes_it(damaged):
    goal = {"op": "add_node", "id": "g", "kind": "goal", "title": "G", "summary": "", "risk": "routine", "rev": 3}
    applied = store_module.fold(OPENED + [goal, {**DONE_EVENT, "rev": 4}])
    assert (applied.revision, applied.nodes["a"]["status"], applied.nodes["a"]["ref"]) == (4, "done", "a44964b1")
    workmap = store_module.fold(OPENED + [goal, {**damaged, "rev": 4}])
    assert workmap.revision == 3 and workmap.nodes["a"]["status"] == "planned" and workmap.nodes["a"]["ref"] is None
    assert workmap.nodes["g"]["status"] == "planned" and render_map(workmap)


def test_the_fold_skips_done_on_a_running_node_or_one_that_holds_a_result():
    prepared = {"op": "prepared", "id": "a", "contract_revision": FIRST, "attempt_id": "1", "complexity": None}
    running = store_module.fold(OPENED + [{**prepared, "rev": 3}, {**DONE_EVENT, "rev": 4}])
    assert running.revision == 3 and running.nodes["a"]["status"] == "prepared"
    planned = {"op": "update_node", "id": "a", "status": "planned", "reason": None}
    holding = store_module.fold(OPENED + [{**prepared, "rev": 3}, {**RESULT, "rev": 4}, {**planned, "rev": 5},
                                          {**DONE_EVENT, "rev": 6}])
    assert holding.revision == 5 and holding.nodes["a"]["status"] == "planned"
    set_aside = store_module.fold(OPENED + [{**prepared, "rev": 3}, {**planned, "rev": 4}, {**DONE_EVENT, "rev": 5}])
    assert set_aside.revision == 5 and set_aside.nodes["a"]["status"] == "done"


def test_the_fold_keeps_a_check_from_being_done_in_either_order():
    verifies = {"op": "add_edge", "from": "a", "to": "b", "type": "verifies"}
    base = OPENED + [{**NODE_B, "rev": 3}]
    checking = store_module.fold(base + [{**verifies, "rev": 4}, {**DONE_EVENT, "rev": 5}])
    assert checking.revision == 4 and checking.nodes["a"]["status"] == "planned"
    done_first = store_module.fold(base + [{**DONE_EVENT, "rev": 4}, {**verifies, "rev": 5}])
    assert done_first.revision == 4 and done_first.targets("a", "verifies") == []
    # A critical node done without the user's V4 applies and stays unsettled, as the writer leaves it.
    critical = store_module.fold(base + [{**DONE_EVENT, "risk": "critical", "rev": 4}])
    assert critical.nodes["a"]["status"] == "done" and not settled(critical.nodes["a"])


# --- the title of a map (set_title, #1133) ------------------------------------------------------------

def title(text):
    return {"op": "set_title", "title": text}


def test_a_map_takes_a_title_and_another_one_later(store):
    plan(store)
    before = store.load(TASK)
    assert before.title is None
    result = store.apply(TASK, [title("Release 26.12")])
    # The title is kept with the goal, which counts as changed; nothing else of the node moves.
    assert result == {"status": "applied", "task_id": TASK, "revision": 6, "changed": ["goal"]}
    workmap = store.load(TASK)
    assert (workmap.title, workmap.revision) == ("Release 26.12", 6)
    assert workmap.nodes == {**before.nodes, "goal": {**before.nodes["goal"], "changed": 6}}
    assert workmap.edges == before.edges
    store.apply(TASK, [title("Release 26.12, second round")])  # the chat was renamed
    assert store.load(TASK).title == "Release 26.12, second round"


def test_a_closed_map_keeps_its_title_and_takes_no_other(store):
    plan(store)
    store.apply(TASK, [title("Release 26.12"), {"op": "close"}])
    for ops in ([title("Too late")], [title("Too late"), {"op": "close"}]):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, ops)
        assert raised.value.code == "map_closed"
    workmap = store.load(TASK)
    assert workmap.closed and (workmap.title, workmap.revision) == ("Release 26.12", 7)


@pytest.mark.parametrize("text", [
    "", "   ", None, 26, ["Release"], "x" * 121, "Lone \ud800 surrogate", "x" * 120, "\U0001f680" * 120,
    "two\nlines\tand  spaces ", "<img src=x onerror=alert(1)>",
    # A token's shape, put together here. No text of a map is searched for secrets; should one be, a title is too.
    "ghp_" + "a1B2" * 9,
])
def test_a_title_passes_the_checks_of_a_nodes_title(store, text):
    """The same texts are taken, in the same form, and the same are refused, with the same words."""
    plan(store)

    def outcome(op):
        try:
            return store.apply(TASK, [op])["status"]
        except WorkmapError as error:
            return error.code, str(error)

    given, node = outcome(title(text)), outcome({"op": "update_node", "id": "write", "title": text})
    assert given == node
    workmap = store.load(TASK)
    assert (workmap.title or "Write it") == workmap.nodes["write"]["title"]


def test_set_title_takes_only_a_title(store):
    plan(store)
    for op in ({"op": "set_title"}, {**title("Release"), "id": "goal"}, {**title("Release"), "status": "accepted"}):
        with pytest.raises(WorkmapError) as raised:
            store.apply(TASK, [op])
        assert raised.value.code == "invalid_request" and "ops[0]" in str(raised.value)
    assert store.load(TASK).title is None and store.load(TASK).revision == 5


def test_a_title_may_stand_anywhere_in_the_call_that_adds_the_first_node(store):
    """It is kept with a node, so it applies after the others; what follows a close is still refused."""
    goal = {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"}
    stage = {"op": "add_node", "id": "write", "title": "Write it"}
    for task, ops in (("first", [title("Named"), stage, goal]), ("between", [stage, title("Named"), goal]),
                      ("last", [stage, goal, title("Named")]), ("closed", [title("Named"), stage, goal, {"op": "close"}])):
        assert store.apply(task, ops)["changed"] == ["goal", "write"], task
        workmap = store.load(task)
        assert (workmap.title, list(workmap.nodes)) == ("Named", ["write", "goal"]), task
        assert workmap.nodes["goal"]["changed"] == 4 and workmap.nodes["write"]["changed"] == 2, task  # with the goal
    with pytest.raises(WorkmapError) as raised:
        store.apply("late", [stage, {"op": "close"}, title("Named")])
    assert raised.value.code == "map_closed" and store.load("late") is None
    # An operation's error still names its own place in the call.
    with pytest.raises(WorkmapError) as raised:
        store.apply("wrong", [title(""), stage])
    assert str(raised.value) == "ops[0].title is required text" and store.load("wrong") is None


def test_a_map_without_a_goal_keeps_its_title_with_its_first_node_and_one_without_nodes_takes_none(store):
    with pytest.raises(WorkmapError) as raised:
        store.apply(TASK, [title("Alone")])
    assert raised.value.code == "invalid_request" and "add its first node in the same call" in str(raised.value)
    assert store.load(TASK) is None
    store.apply(TASK, [{"op": "add_node", "id": "a", "title": "A"}, {"op": "add_node", "id": "b", "title": "B"}, title("Named")])
    workmap = store.load(TASK)
    assert workmap.title == "Named" and workmap.nodes["a"]["changed"] == 4 and workmap.nodes["b"]["changed"] == 3


def test_a_carry_copies_no_title_and_the_new_map_takes_its_own_in_the_same_call(store, tmp_path):
    worked(store)
    store.apply(TASK, [title("Monday")])
    written = map_file(tmp_path).read_bytes()
    # The title names the map, not its goal: a map carried from a named one goes by the goal it copied.
    assert store.apply(NEXT, [{"op": "carry", "from": TASK}])["changed"] == []
    untitled = store.load(NEXT)
    assert untitled.title is None and map_title(untitled) == untitled.nodes["goal"]["title"] == "Ship the feature"
    # The title may stand before the carry that brings the map its first nodes.
    answer = store.apply("task-3", [title("Tuesday"), {"op": "carry", "from": TASK}])
    assert answer["changed"] == ["goal"] and answer["carried"]["nodes"] == 9
    named = store.load("task-3")
    assert named.title == "Tuesday" and named.edges == untitled.edges
    assert named.nodes == {**untitled.nodes, "goal": {**untitled.nodes["goal"], "changed": named.revision}}
    # Or after it, and of two titles in a call the last one counts.
    store.apply("task-4", [{"op": "carry", "from": TASK}, title("Wednesday"), title("Thursday")])
    assert store.load("task-4").title == "Thursday"
    assert map_file(tmp_path).read_bytes() == written and map_title(store.load(TASK)) == "Monday"


def test_a_carry_from_a_closed_map_leaves_both_maps_their_titles(store):
    worked(store)
    store.apply(TASK, [title("Monday"), {"op": "close"}])
    # This map has no goal of its own: its title is kept with its first node, and stays when a goal is copied in.
    store.apply(NEXT, [{"op": "add_node", "id": "today", "title": "Today's own stage"}, title("Tuesday")])
    assert store.apply(NEXT, [{"op": "carry", "from": TASK}])["carried"]["closed"] is True
    assert store.load(NEXT).title == "Tuesday" and store.load(TASK).title == "Monday"
    assert store.apply(NEXT, [title("Tuesday, second shift")])["changed"] == ["goal"]
    assert store.load(NEXT).title == "Tuesday, second shift"


# A map's log as the version before titles wrote it, line for line.
BEFORE_TITLES = """\
{"at": "2026-09-21T14:13:20Z", "by": "parent", "commit": 3, "op": "open", "rev": 1, "task_id": "task-1", "v": 1}
{"at": "2026-09-21T14:13:20Z", "by": "parent", "commit": 3, "id": "goal", "kind": "goal", "op": "add_node", "rev": 2, "risk": "load_bearing", "summary": "", "title": "Ship the feature", "v": 1}
{"at": "2026-09-21T14:13:20Z", "by": "parent", "commit": 3, "id": "write", "kind": "stage", "op": "add_node", "rev": 3, "risk": "routine", "summary": "The change itself", "title": "Write it", "v": 1}
{"at": "2026-09-21T14:13:20Z", "by": "parent", "commit": 4, "id": "write", "op": "update_node", "reason": "Merged by hand", "ref": "IEZhu/Agents#1077", "rev": 4, "status": "done", "v": 1}
"""


def test_a_map_written_before_titles_opens_unchanged_and_goes_by_its_goal(store, tmp_path):
    plan(store)
    written = BEFORE_TITLES.encode("utf-8")
    map_file(tmp_path).write_bytes(written)
    workmap = store.load(TASK)
    assert (workmap.revision, workmap.title, map_title(workmap)) == (4, None, "Ship the feature")
    assert workmap.nodes["write"]["status"] == "done" and workmap.updated == "2026-09-21T14:13:20Z"
    assert map_file(tmp_path).read_bytes() == written  # reading a map changes nothing in it
    store.apply(TASK, [title("Release 26.12")])
    assert map_title(store.load(TASK)) == "Release 26.12"
    assert map_file(tmp_path).read_bytes().startswith(written)


def test_a_version_before_titles_reads_a_titled_map_whole(store, tmp_path):
    """The title travels on an event that version applies, an update of a node, in a field it passes over:
    without the field nothing changes but the title, and no later commit is lost."""
    plan(store)
    store.apply(TASK, [title("Release 26.12")])
    store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "Written after the title"}])
    events = [json.loads(line) for line in map_file(tmp_path).read_text(encoding="utf-8").splitlines()]
    assert [event for event in events if "map_title" in event] == [
        {"op": "update_node", "by": "parent", "id": "goal", "map_title": "Release 26.12", "rev": 6, "commit": 6, "v": 1,
         "at": "2027-01-15T08:00:00Z"}]
    assert {event["op"] for event in events} == {"open", "add_node", "add_edge", "update_node"}
    newer = store_module.fold(events)
    older = store_module.fold([{key: value for key, value in event.items() if key != "map_title"} for event in events])
    assert (newer.title, older.title, older.revision) == ("Release 26.12", None, 7)
    newer.title = None
    assert older == newer and older.nodes["write"]["summary"] == "Written after the title"


@pytest.mark.parametrize("damaged", ["", "two\nlines", " spaced", "x" * 121, None, 26, "Lone \ud800"])
def test_the_fold_takes_a_map_title_only_as_the_writer_writes_it(damaged):
    titled = {"op": "update_node", "id": "a", "map_title": "Release", "rev": 3}
    workmap = store_module.fold(OPENED + [titled, {**titled, "map_title": damaged, "rev": 4}])
    assert (workmap.revision, workmap.title) == (3, "Release")

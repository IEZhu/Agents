"""Work-map views: dependency order, budgets, deltas, the cost line, node records and the failure-class report."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from src.workmap import failure_report
from src.workmap import store as store_module
from src.workmap.failure_report import Failure
from src.workmap.store import INVALID_LIMIT, WorkmapStore, fold, map_key
from src.workmap.view import OUTCOME_UNFIT, ordered, render_list, render_map, render_node

TASK = "task-1"


@pytest.fixture
def store(tmp_path):
    store = WorkmapStore(tmp_path, clock=lambda: 1_800_000_000.0)
    store.apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship the feature"},
        {"op": "add_node", "id": "write", "title": "Write it", "summary": "The change itself"},
        {"op": "add_node", "id": "map-code", "title": "Map the code", "risk": "routine"},
        {"op": "add_edge", "from": "write", "to": "map-code", "type": "depends_on"},
    ])
    return store


def digest(text: str) -> str:
    """The hash a result text is kept under: the SHA-256 of its UTF-8 bytes."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def test_the_view_lists_dependencies_first_and_says_what_is_ready(store):
    lines = render_map(store.load(TASK)).splitlines()
    assert lines[0] == "map task-1 · revision 5"
    assert lines[1:4] == ["[planned V0] goal: Ship the feature",
                          "[planned V0] map-code: Map the code",
                          "[planned V0] write: Write it (after map-code) — The change itself"]
    assert lines[-2:] == ["ready: map-code", "needs attention: none"]


def test_since_shows_only_the_nodes_changed_after_a_revision(store):
    store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "Smaller change"}])
    text = render_map(store.load(TASK), since=5)
    assert "changed after revision 5: 1 of 3 nodes" in text
    assert "write: Write it (after map-code) — Smaller change" in text
    assert "map-code: Map the code" not in text


def test_a_short_budget_drops_summaries_before_nodes(tmp_path):
    store = WorkmapStore(tmp_path)
    store.apply(TASK, [{"op": "add_node", "id": f"n{i}", "title": f"Node {i}", "summary": "s" * 290}
                       for i in range(4)])
    current = store.load(TASK)
    assert len(render_map(current)) > 1000
    shorter = render_map(current, budget=600)
    assert len(shorter) <= 600 and "s" * 290 not in shorter and "n3: Node 3" in shorter


def test_a_budget_too_small_for_every_node_says_how_many_are_left(tmp_path):
    store = WorkmapStore(tmp_path)
    store.apply(TASK, [{"op": "add_node", "id": f"node-{i}", "title": "T" * 100} for i in range(40)])
    text = render_map(store.load(TASK), budget=1000)
    assert len(text) <= 1000
    assert "more nodes: read them with since or node" in text


def test_a_validated_node_below_its_level_needs_attention(store):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text="mapped",
                        sha256=digest("mapped"), outcome={"status": "validated", "level": "V1", "summary": "Mapped",
                                                  "checks": {"passed": 0, "failed": 0, "not_run": 1},
                                                  "findings": None, "limitations": 0},
                        handback="line")
    # Neither ready nor settled: without this line the loop would stall with nothing to do.
    assert render_map(store.load(TASK)).splitlines()[-2:] == ["ready: none", "needs attention: map-code"]


def test_an_accepted_critical_node_below_v3_needs_attention(store):
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text="mapped",
                        sha256=digest("mapped"), outcome={"status": "validated", "level": "V2", "summary": "Mapped",
                                                  "checks": {"passed": 1, "failed": 0, "not_run": 0},
                                                  "findings": None, "limitations": 0},
                        handback="line")
    # The store now refuses this acceptance; a map written before that rule can still hold it.
    name = f"{map_key(TASK)}.jsonl"
    with store._writing(name) as (handle, records):
        store._commit(handle, name, [{"op": "update_node", "by": "parent", "id": "map-code", "status": "accepted",
                                      "reason": None, "rev": fold(records).revision + 1}])
    # Accepted but still below the V3 a critical node needs: write waits, so the parent must act.
    assert render_map(store.load(TASK)).splitlines()[-2:] == ["ready: none", "needs attention: map-code"]
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", "level": "V4"}])
    assert render_map(store.load(TASK)).splitlines()[-2:] == ["ready: write", "needs attention: none"]


def listed(line, label):
    """The ids a footer line names and how many more it counts."""
    rest = line.removeprefix(f"{label}: ")
    shown, _, more = rest.rpartition(" and ") if " and " in rest else ("", "", rest)
    if not more.endswith(" more"):
        return rest.split(", "), 0
    return (shown.split(", ") if shown else []), int(more.removesuffix(" more"))


def test_long_ready_and_attention_lists_are_cut_to_the_budget(tmp_path):
    task = "t" * 128
    store = WorkmapStore(tmp_path)
    ids = [f"{index:02d}-" + "n" * 37 for index in range(30)]
    store.apply(task, [{"op": "add_node", "id": node_id, "title": "T"} for node_id in ids])
    for index, node_id in enumerate(ids[:15]):  # validated V1: these need the parent
        revision = f"{index:02d}".ljust(64, "a")
        store.record_prepared(task, node_id, contract_revision=revision, attempt_id="1", complexity=None)
        store.record_result(task, node_id, contract_revision=revision, attempt_id="1", text="t",
                            sha256=digest("t"), handback="line",
                            outcome={"status": "validated", "level": "V1", "summary": "", "checks": None,
                                     "findings": None, "limitations": 0})
    text = render_map(store.load(task), budget=500)
    assert len(text) <= 500
    ready, attention = text.splitlines()[-2:]
    for line, label, expected in ((ready, "ready", ids[15:]), (attention, "needs attention", ids[:15])):
        shown, more = listed(line, label)
        assert more > 0 and shown == expected[:len(shown)] and len(shown) + more == len(expected), line


def validate(store, node_id, *, task=TASK, level="V2", complexity=None, inputs=None, findings=None):
    """Prepare ``node_id`` and record a validated result for it: V2 with one passed check, V1 with
    none; ``findings`` makes it a review, whose verdict lands on the nodes it verifies."""
    text = f"result of {node_id}"
    revision = hashlib.sha256(node_id.encode("utf-8")).hexdigest()
    store.record_prepared(task, node_id, contract_revision=revision, attempt_id="1", complexity=complexity,
                          inputs=inputs)
    store.record_result(task, node_id, contract_revision=revision, attempt_id="1", text=text,
                        sha256=digest(text), handback="line",
                        outcome={"status": "validated", "level": level, "summary": "",
                                 "checks": {"passed": int(level == "V2"), "failed": 0, "not_run": 0},
                                 "findings": findings, "limitations": 0})
    return digest(text)


def accept(store, *node_ids, task=TASK, **fields):
    store.apply(task, [{"op": "update_node", "id": node_id, "status": "accepted", **fields} for node_id in node_ids])


def outcome_lines(text):
    return [line for line in text.splitlines() if line.startswith("outcome:")]


def test_nodes_accepted_at_their_level_rest_on_no_judgement_of_the_parent(store):
    validate(store, "map-code")
    written = validate(store, "write")
    store.apply(TASK, [{"op": "add_node", "id": "check", "title": "Review the change"},
                       {"op": "add_edge", "from": "check", "to": "write", "type": "verifies"}])
    validate(store, "check", inputs={"write": written}, findings={})  # a clean review: write is verified, V3
    accept(store, "map-code", "write", "check")
    lines = render_map(store.load(TASK)).splitlines()
    assert lines[1] == ("outcome: 3 of 3 accepted at their needed level (2 on the worker's check, 1 verified), "
                        "0 below it on the parent's judgement, 0 accepted by the user (V4); "
                        "0 done outside the map; 0 parent decision nodes feed 0 stages; 0 set aside")
    assert lines[2] == "[planned V0] goal: Ship the feature"  # right below the header, before the nodes


def test_a_node_that_needs_v3_accepted_at_v2_rests_on_the_parent(store):
    validate(store, "map-code", complexity="high")  # high complexity: write needs V3 from it
    validate(store, "write", level="V1")  # a completed stage without a passed check: below V2
    accept(store, "map-code", "write")
    [line] = outcome_lines(render_map(store.load(TASK)))
    assert line.startswith("outcome: 0 of 2 accepted at their needed level (0 on the worker's check, 0 verified), "
                           "2 below it on the parent's judgement, 0 accepted by the user (V4);")


def test_an_acceptance_by_the_user_counts_apart_from_the_parent(store):
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    validate(store, "map-code")  # V2, and a critical node needs V3
    validate(store, "write", level="V1")
    accept(store, "map-code", "write", level="V4")
    [line] = outcome_lines(render_map(store.load(TASK)))
    assert line.startswith("outcome: 0 of 2 accepted at their needed level (0 on the worker's check, 0 verified), "
                           "0 below it on the parent's judgement, 2 accepted by the user (V4);")


def test_decisions_count_the_stages_they_feed_and_set_aside_nodes_are_counted(store):
    store.apply(TASK, [{"op": "add_node", "id": "pick", "kind": "decision", "title": "Pick the format"},
                       {"op": "add_node", "id": "idle", "kind": "decision", "title": "Nothing depends on it"},
                       {"op": "add_node", "id": "ask", "kind": "question", "title": "Ask the owner"},
                       {"op": "add_edge", "from": "write", "to": "pick", "type": "depends_on"},
                       {"op": "add_edge", "from": "map-code", "to": "pick", "type": "depends_on"},
                       {"op": "add_edge", "from": "ask", "to": "idle", "type": "depends_on"},
                       {"op": "update_node", "id": "ask", "status": "blocked", "reason": "The owner is away"},
                       {"op": "add_node", "id": "old", "title": "The first plan"},
                       {"op": "update_node", "id": "old", "status": "superseded", "reason": "Replaced by write"},
                       {"op": "add_node", "id": "wrong", "title": "A wrong lead"},
                       {"op": "update_node", "id": "wrong", "status": "refuted", "reason": "The code says otherwise"}])
    [line] = outcome_lines(render_map(store.load(TASK)))
    assert line == ("outcome: 0 of 0 accepted at their needed level (0 on the worker's check, 0 verified), "
                    "0 below it on the parent's judgement, 0 accepted by the user (V4); "
                    "0 done outside the map; 1 parent decision nodes feed 2 stages; 3 set aside")
    # A stage that two decisions feed counts once; a decision set aside still feeds its stages;
    # a goal that depends on a decision is no stage.
    store.apply(TASK, [{"op": "add_node", "id": "pace", "kind": "decision", "title": "Pick the pace"},
                       {"op": "add_edge", "from": "write", "to": "pace", "type": "depends_on"},
                       {"op": "update_node", "id": "pace", "status": "superseded", "reason": "Folded into pick"},
                       {"op": "add_edge", "from": "goal", "to": "pick", "type": "depends_on"}])
    [line] = outcome_lines(render_map(store.load(TASK)))
    assert line.endswith("; 2 parent decision nodes feed 2 stages; 4 set aside")


def test_an_accepted_result_that_needed_attention_rests_on_the_parents_judgement(store):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text="mapped",
                        sha256=digest("mapped"), outcome={"status": "needs_attention", "level": "V0", "summary": "Mapped",
                                                  "checks": {"passed": 2, "failed": 1, "not_run": 0},
                                                  "findings": None, "limitations": 0},
                        handback="line")
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "accepted", "reason": "The check is the finding"}])
    text = render_map(store.load(TASK))
    [line] = outcome_lines(text)
    assert line.startswith("outcome: 0 of 1 accepted at their needed level") and "1 below it on the parent's" in line
    assert "[accepted V0] map-code: " in text
    assert text.splitlines()[-2:] == ["ready: write", "needs attention: none"]
    record = render_node(store.load(TASK), "map-code")
    assert "reason: The check is the finding" in record and "failed 1" in record


def test_a_map_with_nothing_accepted_or_set_aside_has_no_outcome_line(store):
    validate(store, "map-code")  # validated and settled, but nobody accepted it
    store.apply(TASK, [{"op": "add_node", "id": "pick", "kind": "decision", "title": "Pick the format"},
                       {"op": "add_edge", "from": "write", "to": "pick", "type": "depends_on"}])
    text = render_map(store.load(TASK))
    assert not outcome_lines(text) and text.splitlines()[1] == "[planned V0] goal: Ship the feature"


def test_the_outcome_line_covers_the_whole_map_under_since(store):
    validate(store, "map-code")
    accept(store, "map-code")
    revision = store.load(TASK).revision
    store.apply(TASK, [{"op": "update_node", "id": "write", "summary": "Smaller change"}])
    lines = render_map(store.load(TASK), since=revision).splitlines()
    assert lines[1] == f"changed after revision {revision}: 1 of 3 nodes"
    assert lines[2].startswith("outcome: 1 of 1 accepted at their needed level")


def wide_map(task, count):
    """A closed map with ``count`` nodes of each kind of outcome: accepted at V2, accepted at V1,
    accepted with the user's V4, blocked, and decisions that each feed one of the V2 stages."""
    events = [{"op": "open", "task_id": task, "rev": 1}]

    def add(**event):
        events.append({**event, "rev": len(events) + 1})

    for group, level, fields in (("w", "V2", {}), ("b", "V1", {}), ("u", "V1", {"level": "V4"})):
        for index in range(count):
            node_id, contract = f"{group}{index:03d}", hashlib.sha256(f"{group}{index}".encode()).hexdigest()
            add(op="add_node", id=node_id, kind="stage", title="T", summary="", risk="routine")
            add(op="prepared", id=node_id, contract_revision=contract, attempt_id="1", complexity=None)
            add(op="result", id=node_id, contract_revision=contract, attempt_id="1", result_sha256=contract,
                handback="line", status="validated", level=level, summary="", findings=None, limitations=0,
                checks={"passed": int(level == "V2"), "failed": 0, "not_run": 0})
            add(op="update_node", id=node_id, status="accepted", reason=None, **fields)
    for index in range(count):
        add(op="add_node", id=f"x{index:03d}", kind="stage", title="T", summary="", risk="routine")
        add(op="update_node", id=f"x{index:03d}", status="blocked", reason="Waits for the owner")
        add(op="add_node", id=f"d{index:03d}", kind="decision", title="T", summary="", risk="routine")
        add(op="add_edge", **{"from": f"w{index:03d}", "to": f"d{index:03d}", "type": "depends_on"})
    add(op="close")
    workmap = fold(events)
    assert workmap.revision == len(events) and workmap.closed  # every event applied
    return workmap


def test_the_outcome_line_keeps_the_whole_map_within_the_smallest_budget():
    workmap = wide_map("t" * 128, 150)
    roomy = render_map(workmap, budget=8000, since=0)
    assert outcome_lines(roomy) == [
        "outcome: 150 of 450 accepted at their needed level (150 on the worker's check, 0 verified), "
        "150 below it on the parent's judgement, 150 accepted by the user (V4); "
        "0 done outside the map; 150 parent decision nodes feed 150 stages; 150 set aside"]
    assert outcome_lines(render_map(workmap, budget=600, since=0)) == outcome_lines(roomy)  # it fits there
    # Three-digit counts beside a 128-character task id and the since header leave the two
    # lists less room than their shortest form: the line gives way to a short one.
    tight = render_map(workmap, budget=500, since=0)
    assert len(tight) <= 500 and outcome_lines(tight) == [OUTCOME_UNFIT]
    ready, attention = tight.splitlines()[-2:]
    shown, more = listed(ready, "ready")  # the short line leaves the lists their room
    assert shown and len(shown) + more == 150 and attention == "needs attention: none"
    for budget in range(500, 1001, 10):
        for since in (None, 0):
            assert len(render_map(workmap, budget=budget, since=since)) <= budget, (budget, since)



def test_a_since_outside_the_revisions_keeps_the_outcome_line_within_the_smallest_budget():
    """A since past the map's revision, or below 0, selects what that end selects, and the header
    shows that end: a since of 260 digits once pushed the view, outcome stand-in and all, past 500."""
    task = "t" * 128
    workmap = fold([{"op": "open", "task_id": task, "rev": 1},
                    {"op": "add_node", "id": "x", "kind": "stage", "title": "T", "summary": "", "risk": "routine",
                     "rev": 2},
                    {"op": "update_node", "id": "x", "status": "blocked", "reason": "Waits for the owner",
                     "rev": 3}])
    full = ("outcome: 0 of 0 accepted at their needed level (0 on the worker's check, 0 verified), 0 below it on "
            "the parent's judgement, 0 accepted by the user (V4); 0 done outside the map; 0 parent decision nodes feed 0 stages; 1 set aside")
    for since, shown, changed in ((10 ** 259, 3, 0), (3, 3, 0), (-10 ** 259, 0, 1), (0, 0, 1)):
        text = render_map(workmap, budget=500, since=since)
        assert len(text) <= 500, since
        assert text.splitlines()[1] == f"changed after revision {shown}: {changed} of 1 nodes"
        assert outcome_lines(text) == [full]
    wide = wide_map(task, 150)
    for since in (10 ** 259, -10 ** 259):
        text = render_map(wide, budget=500, since=since)
        assert len(text) <= 500 and outcome_lines(text) == [OUTCOME_UNFIT], since

def test_the_outcome_line_and_the_loops_and_stalls_together_keep_the_view_within_the_budget():
    """Both take room beside the two lists, the outcome line in the header and the stall lines under
    the lists, so the room the outcome line needs counts the stall heading as well."""
    workmap = wide_map("t" * 128, 150)
    stalls = {node_id: ["failed 3 attempts in a row", "no change for 26 hours"]
              for node_id in list(workmap.nodes)[:12]}
    for budget in range(500, 2001, 10):
        for since in (None, 0):
            assert len(render_map(workmap, budget=budget, since=since, stalls=stalls)) <= budget, (budget, since)
    roomy = render_map(workmap, budget=8000, stalls=stalls).splitlines()
    assert outcome_lines("\n".join(roomy)) != [OUTCOME_UNFIT] and "loops and stalls: 12 nodes" in roomy


# --- the cost line (#1001) ------------------------------------------------------------------------

def counters(scale=1, **changes):
    """Usage counters as src/transcript_usage.py counts them: each count its own figure, times ``scale``."""
    return {"responses": 3 * scale, "input_tokens": 100 * scale, "output_tokens": 20 * scale,
            "cache_read_input_tokens": 1000 * scale, "cache_creation_input_tokens": 5 * scale,
            "tool_calls": 2 * scale, "model": "claude-opus-5-5", "duration_s": 60 * scale, **changes}


def attempt(store, node, attempt_id, usage=None, *, valid=True, task=TASK):
    """Prepare an attempt on ``node`` and, given counters, keep them as workmap_submit does for a
    submission it read from a transcript; returns the contract's revision."""
    revision = digest(f"{node}/{attempt_id}")
    store.record_prepared(task, node, contract_revision=revision, attempt_id=str(attempt_id), complexity=None)
    if usage is not None:
        store.record_usage(task, node, contract_revision=revision, valid=valid,
                           rejection_codes=[] if valid else ["schema"], counters=usage)
    return revision


def cost_lines(text):
    return [line for line in text.splitlines() if line.startswith("cost: ")]


def test_the_cost_line_stands_below_the_outcome_line_and_gives_way_to_it(store):
    """Both lines on one map: the outcome line first, and at a small budget the cost line is the one cut."""
    attempt(store, "write", 1, counters())
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "done", "reason": "Merged before the map",
                        "ref": "IEZhu/Agents#912"}])
    workmap = store.load(TASK)
    lines = render_map(workmap).splitlines()
    assert lines[1].startswith("outcome: 0 of 0 accepted") and lines[2].startswith("cost: 1 worker (1 attempt), ")
    for budget in range(500, 900, 7):
        text = render_map(workmap, budget=budget)
        assert len(text) <= budget and len(outcome_lines(text)) == 1
        assert "ready: " in text and "needs attention: " in text
    assert cost_lines(render_map(workmap, since=0)) == []


def test_the_map_totals_the_usage_of_its_workers_in_a_cost_line_below_the_header(store):
    """#1001: three worker nodes, one of them with two attempts and one without counters."""
    store.apply(TASK, [{"op": "add_node", "id": "check", "title": "Check it"},
                       {"op": "add_node", "id": "later", "title": "Not started"}])
    attempt(store, "write", 1, counters())
    attempt(store, "map-code", 1, counters(2), valid=False)  # an invalid submission's usage counts too
    attempt(store, "map-code", 2, counters(4))
    attempt(store, "check", 1)  # its worker ran and left no counters: named, never added as zero
    workmap = store.load(TASK)
    lines = render_map(workmap).splitlines()
    # The goal and the stage nobody prepared ran no worker, so neither is "without counters".
    cost = ("cost: 2 workers (3 attempts), 700 input tokens, 140 output tokens, 7000 cache read, "
            "35 cache creation, 14 tool calls, 420 s of worker time · 1 without counters")
    assert cost_lines("\n".join(lines)) == [cost]
    # Below the header and above the nodes.
    assert lines[0] == "map task-1 · revision 11"
    assert 0 < lines.index(cost) < lines.index("[planned V0] goal: Ship the feature")
    # The node record gives the same counters per attempt, the newest first.
    assert [line for line in render_node(workmap, "map-code").splitlines() if line.startswith("usage")] == [
        "usage (attempt 2): responses 12, input tokens 400, output tokens 80, cache read 4000, cache creation 20, "
        "tool calls 8, model claude-opus-5-5, duration 240 s · recorded with a result that was valid",
        "usage (attempt 1): responses 6, input tokens 200, output tokens 40, cache read 2000, cache creation 10, "
        "tool calls 4, model claude-opus-5-5, duration 120 s · recorded with a result that was invalid "
        "(codes schema)"]
    # Setting a worker's node aside or closing the map takes nothing from what the run cost.
    store.apply(TASK, [{"op": "update_node", "id": "write", "status": "superseded", "reason": "Replaced"},
                       {"op": "close"}])
    closed = render_map(store.load(TASK))
    assert closed.splitlines()[0] == "map task-1 · revision 13 · closed" and cost_lines(closed) == [cost]


def test_a_map_where_no_node_holds_counters_shows_no_cost_line(store):
    assert cost_lines(render_map(store.load(TASK))) == []
    # Workers ran and one result is in, but no submission was read from a transcript: no cost of zero.
    revision = attempt(store, "map-code", 1)
    store.record_result(TASK, "map-code", contract_revision=revision, attempt_id="1", text="mapped",
                        sha256=digest("mapped"), outcome={"status": "validated", "level": "V2", "summary": "Mapped",
                                                  "checks": {"passed": 1, "failed": 0, "not_run": 0},
                                                  "findings": None, "limitations": 0}, handback="line")
    attempt(store, "write", 1)
    text = render_map(store.load(TASK))
    assert text.splitlines()[0] == "map task-1 · revision 8"
    assert cost_lines(text) == [] and "cost" not in text and "without counters" not in text


def test_the_cost_line_names_a_count_it_lacks_instead_of_adding_zero(store):
    attempt(store, "map-code", 1)  # this attempt left no counters, the next one no duration
    attempt(store, "map-code", 2, counters(duration_s=None))
    assert cost_lines(render_map(store.load(TASK))) == [
        "cost: 1 worker (1 of 2 attempts), 100 input tokens, 20 output tokens, 1000 cache read, 5 cache creation, "
        "2 tool calls"]
    attempt(store, "write", 1, counters(3))
    assert cost_lines(render_map(store.load(TASK))) == [
        "cost: 2 workers (2 of 3 attempts), 400 input tokens, 80 output tokens, 4000 cache read, 20 cache creation, "
        "8 tool calls, 180 s of worker time (1 attempt without a duration)"]


def test_the_cost_line_counts_one_of_a_kind_in_the_singular(store):
    attempt(store, "map-code", 1, dict.fromkeys(counters(), 1) | {"model": None})
    assert cost_lines(render_map(store.load(TASK))) == [
        "cost: 1 worker (1 attempt), 1 input token, 1 output token, 1 cache read, 1 cache creation, 1 tool call, "
        "1 s of worker time"]


def test_a_view_of_the_changed_nodes_leaves_the_cost_line_out(store):
    attempt(store, "map-code", 1, counters())
    workmap = store.load(TASK)
    assert len(cost_lines(render_map(workmap))) == 1
    changed = render_map(workmap, since=5)
    assert "changed after revision 5: 1 of 3 nodes" in changed.splitlines() and cost_lines(changed) == []
    assert cost_lines(render_map(workmap, since=0)) == []


def test_the_cost_line_keeps_the_view_within_its_budget(tmp_path):
    task = "t" * 128
    store = WorkmapStore(tmp_path)
    ids = [f"{index:02d}-" + "n" * 37 for index in range(30)]
    store.apply(task, [{"op": "add_node", "id": node_id, "title": "T"} for node_id in ids])
    for node_id in ids[:3]:
        attempt(store, node_id, 1, counters(10 ** 6), task=task)
    workmap = store.load(task)
    text = render_map(workmap, budget=500)
    # The line is part of the header: it stays whole, and the nodes and the two lists get what it leaves.
    assert len(text) <= 500 and cost_lines(text) == [
        "cost: 3 workers (3 attempts), 300000000 input tokens, 60000000 output tokens, 3000000000 cache read, "
        "15000000 cache creation, 6000000 tool calls, 180000000 s of worker time"]
    note, ready, attention = text.splitlines()[-3:]
    shown, more = listed(ready, "ready")
    assert shown == ids[3:3 + len(shown)] and len(shown) + more == 27
    assert (note, attention) == ("… 30 more nodes: read them with since or node", "needs attention: none")
    # A line longer than the budget holds beside the header and the shortest lists is cut, not dropped.
    for node_id in ids[:3]:
        workmap.nodes[node_id]["usage"][0]["counters"].update(input_tokens=10 ** 60, output_tokens=10 ** 60,
                                                              cache_read_input_tokens=10 ** 60)
    text = render_map(workmap, budget=500)
    [cost] = cost_lines(text)
    assert len(text) == 500 and cost.startswith("cost: 3 workers (3 attempts), 3000000") and cost.endswith("…")
    assert text.splitlines()[-3:] == [note, "ready: 27 more", "needs attention: none"]
    assert cost_lines(render_map(workmap, budget=8000))[0].endswith(", 180000000 s of worker time")


def test_a_node_record_shows_its_relations(store):
    text = render_node(store.load(TASK), "map-code")
    assert text.splitlines()[0] == "node map-code (stage, risk routine, needs V2) [planned V0]"
    assert "needed by write" in text


def test_a_node_record_says_where_a_carry_copied_it_from(store):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity="high")
    store.apply(TASK, [{"op": "update_node", "id": "write", "status": "blocked", "reason": "Waiting for the map"}])
    store.apply("task-2", [{"op": "carry", "from": TASK}, {"op": "add_node", "id": "new", "title": "Added here"}])
    carried = store.load("task-2")
    # Prepared as high where it came from, the node still needs V3 here.
    record = render_node(carried, "map-code").splitlines()
    assert record[0] == "node map-code (stage, risk routine, needs V3) [planned V0]"
    assert "carried from task-1 at revision 7, where it was prepared" in record
    record = render_node(carried, "write").splitlines()
    assert "reason: Waiting for the map" in record and "carried from task-1 at revision 7, where it was blocked" in record
    assert "carried from" not in render_node(carried, "new")
    assert "carried from" not in render_node(store.load(TASK), "map-code")


def test_the_map_says_what_a_carried_node_was_until_an_attempt_starts_here(store):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.apply(TASK, [{"op": "update_node", "id": "write", "status": "blocked", "reason": "Waiting for the map"}])
    store.apply("task-2", [{"op": "carry", "from": TASK}])
    lines = render_map(store.load("task-2")).splitlines()
    assert "[planned V0] map-code: Map the code (was prepared)" in lines
    # A status the parent gave is the node's own again here: nothing to mark.
    assert "[blocked V0] write: Write it (after map-code) — The change itself" in lines
    assert "[planned V0] goal: Ship the feature" in lines
    store.record_prepared("task-2", "map-code", contract_revision="b" * 64, attempt_id="1", complexity=None)
    assert "[prepared V0] map-code: Map the code" in render_map(store.load("task-2")).splitlines()
    assert "(was " not in render_map(store.load(TASK))


@pytest.mark.parametrize("update", [{"status": "planned"}, {"status": "blocked", "reason": "Waiting for input"}])
def test_the_mark_stays_off_once_an_attempt_started_here(store, update):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.apply("task-2", [{"op": "carry", "from": TASK}])
    store.record_prepared("task-2", "map-code", contract_revision="b" * 64, attempt_id="1", complexity=None)
    # The parent takes the node back after the attempt here: the status it gives is its own.
    store.apply("task-2", [{"op": "update_node", "id": "map-code", **update}])
    carried = store.load("task-2")
    assert carried.nodes["map-code"]["status"] == update["status"]
    assert f"[{update['status']} V0] map-code: Map the code" in render_map(carried).splitlines()
    # The node's record still says where it came from.
    origin = f"carried from task-1 at revision {store.load(TASK).revision}, where it was prepared"
    assert origin in render_node(carried, "map-code").splitlines()


def test_a_node_record_says_why_its_submissions_were_invalid_in_any_status(store):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_invalid(TASK, "map-code", contract_revision="a" * 64, codes=["string_too_long"])
    store.record_invalid(TASK, "map-code", contract_revision="a" * 64,
                         codes=["separator_required", "separator_required", "string_too_long"])
    assert ("invalid submissions: 2 (codes separator_required, string_too_long)"
            in render_node(store.load(TASK), "map-code").splitlines())
    for _ in range(INVALID_LIMIT - 2):
        store.record_invalid(TASK, "map-code", contract_revision="a" * 64, codes=["schema"])
    text = render_node(store.load(TASK), "map-code")
    assert "[needs_attention V0]" in text.splitlines()[0]
    assert f"invalid submissions: {INVALID_LIMIT} (codes schema)" in text.splitlines()


def test_a_node_record_shows_the_optional_result_fields_when_present(store):
    store.record_prepared(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", complexity=None)
    store.record_result(TASK, "map-code", contract_revision="a" * 64, attempt_id="1", text="mapped",
                        sha256=digest("mapped"), outcome={"status": "validated", "level": "V2", "summary": "Mapped",
                                                  "checks": {"passed": 1, "failed": 0, "not_run": 0},
                                                  "findings": None, "limitations": 0}, handback="line")
    plain = render_node(store.load(TASK), "map-code")
    assert "result status" not in plain and "question" not in plain and "escalation" not in plain
    store.apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])  # a new attempt
    store.record_prepared(TASK, "map-code", contract_revision="c" * 64, attempt_id="2", complexity=None)
    # The binding cuts a question to one line of 300 characters before the store sees it.
    question = "Which branch? " + "q" * 286
    store.record_result(TASK, "map-code", contract_revision="c" * 64, attempt_id="2", text="asks",
                        sha256=digest("asks"), outcome={"status": "validated", "level": "V2", "summary": "Asks",
                                                  "result_status": "input_required", "question": question,
                                                  "escalation": {"complexity": "high", "tier": "inherit"}},
                        handback="line")
    lines = render_node(store.load(TASK), "map-code").splitlines()
    assert "result status: input_required" in lines
    assert f"question: {question}" in lines
    assert "escalation: complexity high, tier inherit" in lines


def test_the_list_names_each_map_by_its_title_and_until_it_has_one_by_its_goal(store):
    store.apply("task-2", [{"op": "add_node", "id": "a", "title": "Only a stage"}])
    assert render_list(store.list_maps()[0]).splitlines() == [
        "task-2 · revision 2 · no title · planned 1", "task-1 · revision 5 · Ship the feature · planned 3"]
    for task in (TASK, "task-2"):
        store.apply(task, [{"op": "set_title", "title": f"The chat of {task}"}])
    store.apply(TASK, [{"op": "close"}])
    assert render_list(store.list_maps()[0]).splitlines() == [
        "task-2 · revision 3 · The chat of task-2 · planned 1",
        "task-1 · revision 7 · closed · The chat of task-1 · planned 3"]


def test_the_list_keeps_its_budget_with_the_longest_titles(tmp_path):
    maps = []
    for index in range(40):
        store = WorkmapStore(tmp_path, clock=lambda index=index: 1_800_000_000.0 + index)
        store.apply(f"thread-{index:08x}", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
                                            {"op": "set_title", "title": f"{index:02d} ".ljust(120, "t")}])
        maps.append(store.load(f"thread-{index:08x}"))
    text = render_list(maps, total=40)
    lines = text.splitlines()
    assert len(text) <= 3_000 and 10 < len(lines) - 1 < 40
    assert all(f" · {39 - index:02d} ".ljust(123, "t") + " · " in line for index, line in enumerate(lines[:-1]))  # each whole
    assert lines[-1] == f"… {41 - len(lines)} more maps: name a task_id to read one"


def chain(count):
    """A map of ``count`` stages, each depending on the one before, created last first."""
    events = [{"op": "open", "task_id": TASK, "rev": 1}]
    for index in reversed(range(count)):
        events.append({"op": "add_node", "id": f"s{index}", "kind": "stage", "title": f"Stage {index}",
                       "summary": "", "risk": "routine", "rev": len(events) + 1})
    for index in range(1, count):
        events.append({"op": "add_edge", "from": f"s{index}", "to": f"s{index - 1}", "type": "depends_on",
                       "rev": len(events) + 1})
    return fold(events)


def test_a_long_dependency_chain_renders_in_dependency_order_quickly():
    workmap = chain(800)
    started = time.perf_counter()
    text = render_map(workmap, budget=8000)
    elapsed = time.perf_counter() - started
    assert [node["id"] for node in ordered(workmap)] == [f"s{index}" for index in range(800)]
    assert text.splitlines()[1] == "[planned V0] s0: Stage 0" and "ready: s0" in text
    assert elapsed < 0.5, elapsed


def test_ordering_keeps_rounds_and_creation_order_and_survives_a_damaged_cycle():
    events = [{"op": "open", "task_id": TASK, "rev": 1}]
    for name in ("b", "a", "c", "d", "e"):
        events.append({"op": "add_node", "id": name, "kind": "stage", "title": name.upper(), "summary": "",
                       "risk": "routine", "rev": len(events) + 1})
    # b after a; d and e depend on each other, a cycle only damaged state can hold: fold refuses
    # the edge that closes it, so the state is damaged by hand to check that ordering survives it.
    for source, target in (("b", "a"), ("d", "e"), ("e", "d")):
        events.append({"op": "add_edge", "from": source, "to": target, "type": "depends_on",
                       "rev": len(events) + 1})
    workmap = fold(events)
    assert ("e", "d", "depends_on") not in workmap.edges and workmap.revision == len(events) - 1
    workmap.edges.append(("e", "d", "depends_on"))
    assert [node["id"] for node in ordered(workmap)] == ["a", "c", "b", "d", "e"]


def test_a_node_line_names_ten_dependencies_and_counts_the_rest(tmp_path):
    store = WorkmapStore(tmp_path)
    store.apply(TASK, [{"op": "add_node", "id": f"dep-{index:02d}", "title": "Dependency"}
                       for index in range(25)] + [{"op": "add_node", "id": "wide", "title": "Wide"}])
    store.apply(TASK, [{"op": "add_edge", "from": "wide", "to": f"dep-{index:02d}", "type": "depends_on"}
                       for index in range(25)])
    [line] = [line for line in render_map(store.load(TASK), budget=8000).splitlines()
              if line.startswith("[planned V0] wide")]
    assert line.endswith(f"(after {', '.join(f'dep-{index:02d}' for index in range(10))} and 15 more)")


def test_a_node_view_shows_each_input_pin_with_its_result():
    events = [{"op": "open", "task_id": TASK, "rev": 1},
              {"op": "add_node", "id": "check", "kind": "stage", "title": "Check", "summary": "", "risk": "routine",
               "rev": 2},
              {"op": "prepared", "id": "check", "contract_revision": "a" * 64, "attempt_id": "1",
               "complexity": None, "inputs": {"map-code": "b" * 64}, "rev": 3}]
    assert "inputs map-code=" + "b" * 12 in render_node(fold(events), "check")


DONE = {"op": "update_node", "id": "map-code", "status": "done", "reason": "Merged before the map",
        "ref": "IEZhu/Agents#912"}


def test_a_node_done_outside_the_map_reads_so_in_every_view(store):
    store.apply(TASK, [DONE])
    workmap = store.load(TASK)
    lines = render_map(workmap).splitlines()
    # Work done outside the map counts apart in the outcome line, never as set aside, though done
    # takes a reason as refuted, superseded and blocked do.
    assert lines[1:4] == ["outcome: 0 of 0 accepted at their needed level (0 on the worker's check, 0 verified), "
                          "0 below it on the parent's judgement, 0 accepted by the user (V4); 1 done outside the map; "
                          "0 parent decision nodes feed 0 stages; 0 set aside",
                          "[planned V0] goal: Ship the feature", "[done outside V0] map-code: Map the code"]
    assert lines[-2:] == ["ready: write", "needs attention: none"]
    record = render_node(workmap, "map-code").splitlines()
    assert record[:4] == ["node map-code (stage, risk routine, needs V2) [done outside V0]", "title: Map the code",
                          "reason: Merged before the map", "ref: IEZhu/Agents#912"]
    assert render_list([workmap]) == "task-1 · revision 6 · Ship the feature · done outside 1, planned 2"


def test_a_done_node_raised_to_critical_needs_attention_until_the_users_v4(store):
    store.apply(TASK, [DONE, {"op": "update_node", "id": "map-code", "risk": "critical"}])
    assert render_map(store.load(TASK)).splitlines()[-2:] == ["ready: none", "needs attention: map-code"]
    store.apply(TASK, [{**DONE, "level": "V4"}])
    lines = render_map(store.load(TASK)).splitlines()
    assert "[done outside V4] map-code: Map the code" in lines
    assert lines[-2:] == ["ready: write", "needs attention: none"]


# --- the failure class in a node record, and its frequency report (src/workmap/failure_report.py) ---

def test_a_node_record_shows_its_failure_class_before_the_reason(store):
    assert "failure class" not in render_node(store.load(TASK), "write")
    store.apply(TASK, [{"op": "update_node", "id": "write", "status": "blocked", "reason": "No access",
                        "failure_class": "infrastructure"}])
    lines = render_node(store.load(TASK), "write").splitlines()
    assert lines[2:5] == ["summary: The change itself", "failure class: infrastructure", "reason: No access"]
    assert "infrastructure" not in render_map(store.load(TASK))  # the map's lines stay as they were


DAY = 86_400
# 2027-01-18T08:00:00Z: a Monday, and the first day of a 14-day period counted from 1970-01-05.
START = 1_800_259_200.0
OUTCOME = {"status": "validated", "level": "V2", "summary": "Done",
           "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0}


def tag(store, task, node, failure_class, **more):
    store.apply(task, [{"op": "update_node", "id": node, "failure_class": failure_class, **more}])


@pytest.fixture
def tagged(tmp_path):
    """Two maps tagged over five weeks: a correction, a second failure of one node on a period's
    last day, a failure on the next period's first day, an ended span and a period without a tag."""
    clock = [START]
    store = WorkmapStore(tmp_path, clock=lambda: clock[0])
    store.apply(TASK, [{"op": "add_node", "id": node, "title": node.upper(), "risk": "routine"} for node in "abc"])
    store.apply("task-2", [{"op": "add_node", "id": "x", "title": "X", "risk": "routine"}])
    tag(store, TASK, "a", "premature_stop")
    tag(store, TASK, "b", "premature_stop")
    clock[0] = START + DAY  # a correction: the same failure, under the class set last
    tag(store, TASK, "a", "specification_violation")
    clock[0] = START + 3 * DAY  # a new attempt ends that failure of a
    store.record_prepared(TASK, "a", contract_revision="a" * 64, attempt_id="1", complexity=None)
    clock[0] = START + 5 * DAY
    tag(store, "task-2", "x", "step_repetition")
    clock[0] = START + 13 * DAY  # a fails again, on the first period's last day
    tag(store, TASK, "a", "step_repetition")
    clock[0] = START + 14 * DAY  # the second period's first day
    tag(store, TASK, "c", "infrastructure", status="blocked", reason="No runner")
    clock[0] = START + 30 * DAY  # the third period: a late correction of b, and x settled and accepted
    tag(store, TASK, "b", "no_verification")
    store.record_prepared("task-2", "x", contract_revision="b" * 64, attempt_id="1", complexity=None)
    store.record_result("task-2", "x", contract_revision="b" * 64, attempt_id="1", text="done", sha256=digest("done"),
                        outcome=OUTCOME, handback="line")
    store.apply("task-2", [{"op": "update_node", "id": "x", "status": "accepted"}])
    return tmp_path


def test_the_report_counts_classes_per_period(tagged):
    failures, maps, unreadable = failure_report.read_failures(tagged)
    assert (maps, unreadable) == (2, [])
    assert failure_report.summarize(failures) == {"period_days": 14, "tagged": 5, "periods": [
        {"start": "2027-02-01", "end": "2027-02-14", "tagged": 1,
         "classes": [{"class": "infrastructure", "count": 1, "share": 1.0}]},
        {"start": "2027-01-18", "end": "2027-01-31", "tagged": 4,
         # The most frequent class first, then the others by name.
         "classes": [{"class": "step_repetition", "count": 2, "share": 0.5},
                     {"class": "no_verification", "count": 1, "share": 0.25},
                     {"class": "specification_violation", "count": 1, "share": 0.25}]}]}
    # A 7-day period is a calendar week, Monday to Sunday: the second failure of a gets its own.
    weekly = failure_report.summarize(failures, days=7)
    assert [(period["start"], period["end"], period["tagged"]) for period in weekly["periods"]] == [
        ("2027-02-01", "2027-02-07", 1), ("2027-01-25", "2027-01-31", 1), ("2027-01-18", "2027-01-24", 3)]


def test_a_tagged_failure_is_the_span_in_which_a_node_carries_a_class(tagged):
    failures = sorted(failure_report.read_failures(tagged)[0], key=lambda failure: (failure.at, failure.task_id))
    assert failures == [
        # Dated and numbered by its first tag and counted under its last: the correction made no second failure.
        Failure(TASK, "a", "specification_violation", "2027-01-18T08:00:00Z", 5),
        Failure(TASK, "b", "no_verification", "2027-01-18T08:00:00Z", 6),
        Failure("task-2", "x", "step_repetition", "2027-01-23T08:00:00Z", 3),  # counted though accepted later
        Failure(TASK, "a", "step_repetition", "2027-01-31T08:00:00Z", 9),  # the attempt after the first failed too
        Failure(TASK, "c", "infrastructure", "2027-02-01T08:00:00Z", 10)]


def test_a_failure_ends_where_the_map_clears_the_class():
    def event(rev, **fields):
        return {"id": "a", "rev": rev, "at": "2027-01-15T08:00:00Z", **fields}

    tagged_and_accepted = [event(3, op="update_node", failure_class="task_drift"),
                           event(4, op="update_node", status="accepted", reason=None)]
    retagged = [event(5, op="update_node", status="refuted", reason="Wrong", failure_class="context_loss")]
    again = [event(6, op="prepared"), event(7, op="update_node", failure_class="step_repetition", at="no time")]
    # One call that tags and accepts still counts its failure; the tags after it are failures of their own.
    assert failure_report.map_failures(TASK, [tagged_and_accepted, retagged, again]) == [
        Failure(TASK, "a", "task_drift", "2027-01-15T08:00:00Z", 3),
        Failure(TASK, "a", "context_loss", "2027-01-15T08:00:00Z", 5),
        Failure(TASK, "a", "step_repetition", None, 7)]  # a time the store never writes dates nothing
    assert failure_report.map_failures(TASK, [[event(3, op="prepared")]]) == []


def test_the_report_prints_a_table_or_json(tagged, capsys):
    assert failure_report.main(["--workspace", str(tagged)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "tagged failures: 5; work maps read: 2; period: 14 days (UTC)",
        "period                  class                    failures  share",
        "2027-02-01..2027-02-14  infrastructure           1         100%",
        "2027-01-18..2027-01-31  step_repetition          2         50%",
        "2027-01-18..2027-01-31  no_verification          1         25%",
        "2027-01-18..2027-01-31  specification_violation  1         25%",
        "Evidence only: the shares are of tagged failures, and a failure nobody tagged is in none of them. "
        "A class is the parent model's reading, never a gate; decide on shares that hold from period to period."]
    # The module runs as the documentation says, from the checkout, and lists every failure for a spot check.
    run = subprocess.run([sys.executable, "-m", "src.workmap.failure_report", "--workspace", str(tagged), "--days",
                          "7", "--json"], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parents[1])
    payload = json.loads(run.stdout)
    assert payload["workspace"] == str(tagged.resolve()) and payload["maps"] == 2 and payload["unreadable"] == []
    assert payload["period_days"] == 7 and payload["tagged"] == 5 and len(payload["periods"]) == 3
    assert payload["failures"][0] == {"task_id": TASK, "node": "a", "failure_class": "specification_violation",
                                      "at": "2027-01-18T08:00:00Z", "rev": 5}
    assert [failure["at"] for failure in payload["failures"]] == sorted(
        failure["at"] for failure in payload["failures"])


def test_the_report_counts_only_what_a_map_committed(tagged, monkeypatch):
    directory = tagged / "data" / "workmap"
    log = directory / f"{map_key(TASK)}.jsonl"
    # Another task's log under a name that is not its own is no map of this workspace.
    (directory / ("0" * 16 + ".jsonl")).write_bytes(log.read_bytes())
    # A torn commit applies none of its events, so its tags were never set.
    WorkmapStore(tagged, clock=lambda: START + 31 * DAY).apply(TASK, [
        {"op": "update_node", "id": "b", "failure_class": "task_drift"},
        {"op": "update_node", "id": "c", "failure_class": "task_drift"}])
    raw = log.read_bytes()
    log.write_bytes(raw[:raw.rindex(b"\n", 0, len(raw) - 1) + 20])
    failures, maps, unreadable = failure_report.read_failures(tagged)
    assert (len(failures), maps, unreadable) == (5, 2, [])
    assert "task_drift" not in {failure.failure_class for failure in failures}
    # A log the store refuses to read is named, not skipped in silence.
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", 10)
    failures, maps, unreadable = failure_report.read_failures(tagged)
    assert (failures, maps) == ([], 0) and len(unreadable) == 3
    table = failure_report.format_table(failure_report.summarize(failures), maps, unreadable)
    assert table.splitlines()[0] == "tagged failures: 0; work maps read: 0; period: 14 days (UTC)"
    assert f"3 map files could not be read: {', '.join(sorted(unreadable))}" in table.splitlines()


def test_a_map_file_the_system_refuses_is_named_and_the_others_still_count(tagged, monkeypatch, capsys):
    """A log of another account answers a plain PermissionError, not the store's own refusal."""
    locked = f"{map_key('task-2')}.jsonl"
    read = WorkmapStore.applied_commits

    def applied_commits(self, name):
        if name == locked:
            raise PermissionError(13, "Permission denied", name)
        return read(self, name)

    monkeypatch.setattr(WorkmapStore, "applied_commits", applied_commits)
    failures, maps, unreadable = failure_report.read_failures(tagged)
    assert (len(failures), maps, unreadable) == (4, 1, [locked])
    assert failure_report.main(["--workspace", str(tagged)]) == 0
    assert f"1 map files could not be read: {locked}" in capsys.readouterr().out.splitlines()

    def newest(self, limit=0):
        raise PermissionError(13, "Permission denied", "data/workmap")

    monkeypatch.setattr(WorkmapStore, "newest", newest)  # the directory itself: nothing to count
    with pytest.raises(SystemExit) as raised:
        failure_report.main(["--workspace", str(tagged)])
    assert raised.value.code == 2 and "cannot read the work maps of" in capsys.readouterr().err

    def is_dir(self, **kwargs):  # a data directory of another account refuses the look itself
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "is_dir", is_dir)
    with pytest.raises(SystemExit) as raised:
        failure_report.main(["--workspace", str(tagged)])
    assert raised.value.code == 2 and "cannot read the work maps of" in capsys.readouterr().err


def test_an_undated_failure_is_counted_apart(tmp_path):
    failures = [Failure(TASK, "a", "task_drift", None, 3), Failure(TASK, "b", "task_drift", "2027-01-18T08:00:00Z", 4)]
    summary = failure_report.summarize(failures)
    assert summary["periods"] == [
        {"start": "2027-01-18", "end": "2027-01-31", "tagged": 1,
         "classes": [{"class": "task_drift", "count": 1, "share": 1.0}]},
        {"start": None, "end": None, "tagged": 1, "classes": [{"class": "task_drift", "count": 1, "share": 1.0}]}]
    assert failure_report.format_table(summary, 1, []).splitlines()[3].split() == ["undated", "task_drift", "1", "100%"]
    assert failure_report.summarize([]) == {"period_days": 14, "tagged": 0, "periods": []}


def test_no_period_boundary_depends_on_what_the_maps_hold():
    """Periods count from a fixed Monday, so a tag stamped under a wrong clock moves no other failure,
    and a period at either end of the calendar is cut to it instead of failing the report."""
    def periods(*stamps, days=14):
        failures = [Failure(TASK, f"n{index}", "task_drift", stamp, index) for index, stamp in enumerate(stamps)]
        return [(period["start"], period["end"]) for period in failure_report.summarize(failures, days)["periods"]]

    assert periods("2027-01-31T23:59:59Z") == [("2027-01-18", "2027-01-31")]
    assert periods("2027-01-31T23:59:59Z", "2020-05-05T00:00:00Z", "2027-02-01T00:00:00Z") == [
        ("2027-02-01", "2027-02-14"), ("2027-01-18", "2027-01-31"), ("2020-05-04", "2020-05-17")]
    assert periods("1970-01-04T12:00:00Z", "1970-01-05T12:00:00Z", days=7) == [
        ("1970-01-05", "1970-01-11"), ("1969-12-29", "1970-01-04")]
    assert periods("9999-12-31T23:59:59Z") == [("9999-12-27", "9999-12-31")]
    assert periods("0001-01-03T00:00:00Z", days=10) == [("0001-01-01", "0001-01-06")]


@pytest.mark.parametrize("arguments, message", [
    (["--days", "0"], "--days is 1 to 366"),
    (["--days", "367"], "--days is 1 to 366"),
    ([], "no data/workmap directory; a session in a linked worktree keeps its maps in the main checkout"),
])
def test_the_report_refuses_a_bad_period_or_a_workspace_without_maps(tmp_path, capsys, arguments, message):
    with pytest.raises(SystemExit) as raised:
        failure_report.main(["--workspace", str(tmp_path), *arguments])
    assert raised.value.code == 2 and message in capsys.readouterr().err

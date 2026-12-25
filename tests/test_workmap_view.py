"""Work-map views: dependency order, budgets, deltas and node records."""
import hashlib
import time

import pytest

from src.workmap.store import INVALID_LIMIT, WorkmapStore, fold, map_key
from src.workmap.view import ordered, render_list, render_map, render_node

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


def test_the_list_names_each_map_with_its_goal(store):
    assert render_list(store.list_maps()[0]) == "task-1 · revision 5 · Ship the feature · planned 3"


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

"""Work-map views: dependency order, budgets, deltas and node records."""
import hashlib
import time

import pytest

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
                        "0 parent decision nodes feed 0 stages; 0 set aside")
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
                    "1 parent decision nodes feed 2 stages; 3 set aside")
    # A stage that two decisions feed counts once; a decision set aside still feeds its stages;
    # a goal that depends on a decision is no stage.
    store.apply(TASK, [{"op": "add_node", "id": "pace", "kind": "decision", "title": "Pick the pace"},
                       {"op": "add_edge", "from": "write", "to": "pace", "type": "depends_on"},
                       {"op": "update_node", "id": "pace", "status": "superseded", "reason": "Folded into pick"},
                       {"op": "add_edge", "from": "goal", "to": "pick", "type": "depends_on"}])
    [line] = outcome_lines(render_map(store.load(TASK)))
    assert line.endswith("; 2 parent decision nodes feed 2 stages; 4 set aside")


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
        "150 parent decision nodes feed 150 stages; 150 set aside"]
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
            "the parent's judgement, 0 accepted by the user (V4); 0 parent decision nodes feed 0 stages; 1 set aside")
    for since, shown, changed in ((10 ** 259, 3, 0), (3, 3, 0), (-10 ** 259, 0, 1), (0, 0, 1)):
        text = render_map(workmap, budget=500, since=since)
        assert len(text) <= 500, since
        assert text.splitlines()[1] == f"changed after revision {shown}: {changed} of 1 nodes"
        assert outcome_lines(text) == [full]
    wide = wide_map(task, 150)
    for since in (10 ** 259, -10 ** 259):
        text = render_map(wide, budget=500, since=since)
        assert len(text) <= 500 and outcome_lines(text) == [OUTCOME_UNFIT], since

def test_a_node_record_shows_its_relations(store):
    text = render_node(store.load(TASK), "map-code")
    assert text.splitlines()[0] == "node map-code (stage, risk routine, needs V2) [planned V0]"
    assert "needed by write" in text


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

"""Loops and stalls in the work-map view: each signal at its threshold, and the block that lists them."""
import hashlib
import json

import pytest

import src.server as server
from src.engine import config as engine_config
from src.workmap import stalls
from src.workmap.store import INVALID_LIMIT, WorkmapStore
from src.workmap.view import _stall_lines, render_map

TASK = "task-1"
START = 1_764_000_000.0
FAILED_OUTCOME = {"status": "needs_attention", "level": "V0", "summary": "Stopped half-way",
                  "checks": {"passed": 0, "failed": 1, "not_run": 0}, "findings": None, "limitations": 0}
VALID_OUTCOME = {"status": "validated", "level": "V2", "summary": "Done",
                 "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0}
CHECK = "check its worker before a new attempt"  # what a still prepared node's reasons open with


class Clock:
    """The store's clock, set by the test: every event is stamped with its current reading."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    store = WorkmapStore(tmp_path, clock=clock)
    store.apply(TASK, [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship the feature"},
                       {"op": "add_node", "id": "a", "title": "Write it"},
                       {"op": "add_node", "id": "b", "title": "Map the code"}])
    return store


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def contract(attempt: int, node: str = "a") -> str:
    """A contract revision of its own for each attempt of each node."""
    return digest(f"{node}:{attempt}")


def prepare(store, attempt: int, node: str = "a", **fields) -> str:
    revision = contract(attempt, node)
    store.record_prepared(TASK, node, contract_revision=revision, attempt_id=str(attempt), complexity=None, **fields)
    return revision


def submit(store, attempt: int, outcome: dict, node: str = "a") -> str:
    """Record the attempt's result under a text of its own; returns that text's hash."""
    text = f"result of {node} attempt {attempt}"
    store.record_result(TASK, node, contract_revision=contract(attempt, node), attempt_id=str(attempt),
                        text=text, sha256=digest(text), outcome=outcome, handback="line")
    return digest(text)


def found(store, clock) -> dict:
    return stalls.signals(store.history(TASK), clock())


def block(store, clock, **options) -> list[str]:
    """The view's lines from the loops-and-stalls heading on; empty when the view has none."""
    lines = render_map(store.load(TASK), stalls=found(store, clock), **options).splitlines()
    heads = [index for index, line in enumerate(lines) if line.startswith("loops and stalls")]
    return lines[heads[0]:] if heads else []


def test_the_same_invalid_codes_are_one_entry_at_the_threshold_and_none_below(store, clock):
    revision = prepare(store, 1)
    for _ in range(stalls.SAME_CODES - 1):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=["separator_required", "schema"])
    assert found(store, clock) == {} and block(store, clock) == []
    # The same codes in another order, one of them twice: still the same error.
    store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema", "separator_required", "schema"])
    reason = f"the same invalid codes {stalls.SAME_CODES} times in a row (schema, separator_required)"
    assert found(store, clock) == {"a": [CHECK, reason]}
    assert render_map(store.load(TASK), stalls=found(store, clock)).splitlines()[-4:] == [
        "ready: b", "needs attention: a", "loops and stalls: 1 node", f"- a: {CHECK}; {reason}"]


def test_other_codes_start_the_count_again(store, clock):
    revision = prepare(store, 1)
    for codes in (["schema"], ["schema"], ["string_too_long"], ["schema"], ["schema"]):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=codes)
        assert found(store, clock) == {}
    # The fifth invalid submission sent the node to needs_attention; a later one still counts.
    assert INVALID_LIMIT == 5 and store.load(TASK).nodes["a"]["status"] == "needs_attention"
    store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema"])
    assert found(store, clock) == {"a": ["the same invalid codes 3 times in a row (schema)"]}


def test_invalid_submissions_without_codes_are_no_repeat(store, clock):
    revision = prepare(store, 1)
    for _ in range(stalls.SAME_CODES + 1):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=[])
    assert found(store, clock) == {}


def test_a_result_or_a_new_attempt_ends_the_repeated_codes(store, clock):
    revision = prepare(store, 1)
    for _ in range(stalls.SAME_CODES):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema"])
    assert list(found(store, clock)) == ["a"]
    submit(store, 1, FAILED_OUTCOME)  # a valid result at last: the format error is behind it
    assert found(store, clock) == {}
    revision = prepare(store, 2)
    store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema"])
    assert found(store, clock) == {}  # the new attempt's own count, not the node's


def test_a_node_the_parent_blocked_shows_no_repeated_codes(store, clock):
    revision = prepare(store, 1)
    for _ in range(stalls.SAME_CODES):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema"])
    assert list(found(store, clock)) == ["a"]
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "blocked", "reason": "the package is wrong"}])
    assert found(store, clock) == {}


def test_a_long_list_of_codes_names_three_and_counts_the_rest(store, clock):
    revision = prepare(store, 1)
    codes = [f"code_{index}" for index in range(5)]
    for _ in range(stalls.SAME_CODES):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=codes)
    assert found(store, clock) == {"a": [
        CHECK, f"the same invalid codes {stalls.SAME_CODES} times in a row (code_0, code_1, code_2 and 2 more)"]}


def test_failed_attempts_in_a_row_are_one_entry_at_the_threshold_and_none_below(store, clock):
    for attempt in range(1, stalls.FAILED_ATTEMPTS):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    prepare(store, stalls.FAILED_ATTEMPTS)  # prepared, needs_attention, prepared, needs_attention, prepared
    assert found(store, clock) == {}
    submit(store, stalls.FAILED_ATTEMPTS, FAILED_OUTCOME)  # the sixth alternation
    reason = f"{stalls.FAILED_ATTEMPTS} attempts in a row without a settled result"
    assert found(store, clock) == {"a": [reason]}
    # The node is in the attention list by its status already: the signal does not name it again.
    assert render_map(store.load(TASK), stalls=found(store, clock)).splitlines()[-4:] == [
        "ready: b", "needs attention: a", "loops and stalls: 1 node", f"- a: {reason}"]
    # A planned node is still in the loop, and so is the attempt that follows.
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "planned"}])
    assert found(store, clock) == {"a": [reason]}
    prepare(store, stalls.FAILED_ATTEMPTS + 1)
    assert found(store, clock) == {"a": [CHECK, reason]}
    assert block(store, clock) == ["loops and stalls: 1 node", f"- a: {CHECK}; {reason}"]


def test_an_attempt_prepared_again_before_any_outcome_counts_too(store, clock):
    for attempt in (1, 2):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    prepare(store, 3)  # its worker never answers
    assert found(store, clock) == {}
    prepare(store, 4)  # prepared again over it: the third attempt without a settled result
    assert found(store, clock) == {"a": [CHECK, "3 attempts in a row without a settled result"]}
    submit(store, 4, FAILED_OUTCOME)
    assert found(store, clock) == {"a": ["4 attempts in a row without a settled result"]}


def test_attempts_that_were_never_answered_are_listed_on_their_own(store, clock):
    for attempt in range(1, stalls.FAILED_ATTEMPTS + 1):
        prepare(store, attempt)
        clock.now += 50 * 60  # each replaced within the hour, so no age ever shows
    assert found(store, clock) == {}  # two replaced, the third still running
    prepare(store, stalls.FAILED_ATTEMPTS + 1)
    reason = f"{stalls.FAILED_ATTEMPTS} attempts in a row without a settled result"
    assert found(store, clock) == {"a": [CHECK, reason]}


def test_preparing_over_a_running_attempt_keeps_the_entry(store, clock):
    for attempt in range(1, stalls.FAILED_ATTEMPTS + 1):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    prepare(store, stalls.FAILED_ATTEMPTS + 1)
    assert found(store, clock) == {"a": [CHECK, f"{stalls.FAILED_ATTEMPTS} attempts in a row without a settled result"]}
    prepare(store, stalls.FAILED_ATTEMPTS + 2)  # the move the entry warns against must not clear it
    assert found(store, clock) == {"a": [
        CHECK, f"{stalls.FAILED_ATTEMPTS + 1} attempts in a row without a settled result"]}


def test_a_contract_issued_again_after_a_change_of_status_is_the_same_attempt(store, clock):
    """The same package prepared again is no new attempt, also when the node went back to planned
    in between: it adds nothing to the count and keeps the time the attempt started."""
    prepare(store, 1)
    for minute in (10, 20, 30):
        clock.now = START + minute * 60
        store.apply(TASK, [{"op": "update_node", "id": "a", "status": "planned"}])
        prepare(store, 1)
    history = store.history(TASK)
    prepared = [step for step in history.steps["a"] if step["op"] == "prepared"]
    assert len(prepared) == 4  # each one is still a change of status, from planned
    assert history.reissued == {step["rev"] for step in prepared[1:]}
    clock.now = START + stalls.PREPARED_SECONDS - 1
    assert found(store, clock) == {}
    clock.now = START + stalls.PREPARED_SECONDS
    assert found(store, clock) == {"a": [CHECK, "prepared 1h 0m ago"]}


def test_a_contract_issued_again_after_another_one_is_a_new_attempt(store, clock):
    """Only the contract the node last ran is the same attempt: one prepared again after another
    contract starts an attempt of its own, which counts and dates the node."""
    prepare(store, 1)
    prepare(store, 2)  # the first attempt replaced before any outcome
    clock.now = START + 10 * 60
    prepare(store, 1)  # the first package again, after the second: a third attempt
    assert store.history(TASK).reissued == set()
    clock.now = START + 10 * 60 + stalls.PREPARED_SECONDS
    assert found(store, clock) == {"a": [CHECK, "prepared 1h 0m ago"]}  # aged from its own preparation
    prepare(store, 3)
    assert found(store, clock) == {"a": [CHECK, "3 attempts in a row without a settled result"]}
    clock.now += stalls.PREPARED_SECONDS
    assert found(store, clock) == {"a": [CHECK, "3 attempts in a row without a settled result", "prepared 1h 0m ago"]}


def test_an_attempt_that_ended_settled_ends_the_run(store, clock):
    for attempt in (1, 2):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    prepare(store, 3)
    submit(store, 3, VALID_OUTCOME)
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "planned"}])  # the parent wants it again
    prepare(store, 4)
    submit(store, 4, FAILED_OUTCOME)
    assert found(store, clock) == {}


def test_a_settled_attempt_set_back_to_planned_ends_the_run(store, clock):
    for attempt in range(1, stalls.FAILED_ATTEMPTS + 1):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    assert list(found(store, clock)) == ["a"]
    prepare(store, stalls.FAILED_ATTEMPTS + 1)
    submit(store, stalls.FAILED_ATTEMPTS + 1, VALID_OUTCOME)
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "planned"}])  # no attempt follows yet
    assert found(store, clock) == {}


def test_an_attempt_that_recovered_is_no_failed_attempt(store, clock):
    revision = prepare(store, 1)
    for _ in range(INVALID_LIMIT):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=[])
    assert store.load(TASK).nodes["a"]["status"] == "needs_attention"
    submit(store, 1, VALID_OUTCOME)  # the same attempt's valid result after all: it ended validated
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "planned"}])
    for attempt in range(2, stalls.FAILED_ATTEMPTS + 1):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    assert found(store, clock) == {}


def test_a_disputed_result_is_a_failed_attempt_too(store, clock):
    store.apply(TASK, [{"op": "add_node", "id": f"check-{attempt}", "title": "Check it"}
                       for attempt in range(1, stalls.FAILED_ATTEMPTS + 1)]
                + [{"op": "add_edge", "from": f"check-{attempt}", "to": "a", "type": "verifies"}
                   for attempt in range(1, stalls.FAILED_ATTEMPTS + 1)])
    for attempt in range(1, stalls.FAILED_ATTEMPTS + 1):
        assert found(store, clock) == {}
        prepare(store, attempt)
        held = submit(store, attempt, VALID_OUTCOME)
        prepare(store, 1, f"check-{attempt}", inputs={"a": held})
        submit(store, 1, {**VALID_OUTCOME, "findings": {"high": 1}}, f"check-{attempt}")
        assert store.load(TASK).nodes["a"]["status"] == "disputed"
    assert found(store, clock) == {"a": [f"{stalls.FAILED_ATTEMPTS} attempts in a row without a settled result"]}


DISPUTING, CLEAN = {"high": 1}, {}


def judge(store, verifier: str, attempt: int, findings: dict) -> None:
    """One verdict on the result node ``a`` holds, from that attempt of that verifier node."""
    workmap = store.load(TASK)
    if verifier not in workmap.nodes:
        store.apply(TASK, [{"op": "add_node", "id": verifier, "title": "Check it"},
                           {"op": "add_edge", "from": verifier, "to": "a", "type": "verifies"}])
    elif workmap.nodes[verifier]["status"] != "planned":
        store.apply(TASK, [{"op": "update_node", "id": verifier, "status": "planned"}])  # run it again
    prepare(store, attempt, verifier, inputs={"a": workmap.nodes["a"]["refs"]["result_sha256"]})
    submit(store, attempt, {**VALID_OUTCOME, "findings": findings}, verifier)


def test_one_result_disputed_by_several_verifiers_is_one_entry_at_the_threshold(store, clock):
    prepare(store, 1)
    submit(store, 1, VALID_OUTCOME)
    for index in range(stalls.SAME_DISPUTES - 1):
        judge(store, f"check-{index}", 1, DISPUTING)
    assert store.load(TASK).nodes["a"]["status"] == "disputed" and found(store, clock) == {}
    judge(store, "check-last", 1, DISPUTING)
    reason = f"the same result disputed {stalls.SAME_DISPUTES} times"
    assert found(store, clock) == {"a": [reason]}
    assert render_map(store.load(TASK), stalls=found(store, clock)).splitlines()[-3:] == [
        "needs attention: a", "loops and stalls: 1 node", f"- a: {reason}"]


def test_one_verifier_run_again_on_the_unchanged_result_counts_each_verdict(store, clock):
    prepare(store, 1)
    submit(store, 1, VALID_OUTCOME)
    for attempt in range(1, stalls.SAME_DISPUTES):
        judge(store, "check", attempt, DISPUTING)
    assert found(store, clock) == {}
    judge(store, "check", stalls.SAME_DISPUTES, DISPUTING)
    history = store.history(TASK)
    assert len(history.verdicts) == 1 and len(history.judged["a"]) == stalls.SAME_DISPUTES
    assert found(store, clock) == {"a": [f"the same result disputed {stalls.SAME_DISPUTES} times"]}
    # The entry stays while the verifier is prepared once more, and counts its next verdict.
    store.apply(TASK, [{"op": "update_node", "id": "check", "status": "planned"}])
    held = store.load(TASK).nodes["a"]["refs"]["result_sha256"]
    prepare(store, stalls.SAME_DISPUTES + 1, "check", inputs={"a": held})
    assert found(store, clock) == {"a": [f"the same result disputed {stalls.SAME_DISPUTES} times"]}
    submit(store, stalls.SAME_DISPUTES + 1, {**VALID_OUTCOME, "findings": DISPUTING}, "check")
    assert found(store, clock) == {"a": [f"the same result disputed {stalls.SAME_DISPUTES + 1} times"]}


def test_clean_verdicts_are_no_entry_however_many(store, clock):
    prepare(store, 1)
    submit(store, 1, VALID_OUTCOME)
    for index in range(stalls.SAME_DISPUTES + 1):  # a fan-out of verifiers that found nothing
        judge(store, f"check-{index}", 1, CLEAN)
    assert store.load(TASK).nodes["a"]["status"] == "verified" and found(store, clock) == {}
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "accepted"}])
    assert found(store, clock) == {}


def test_a_clean_verdict_ends_the_entry_and_the_next_dispute_brings_it_back(store, clock):
    prepare(store, 1)
    submit(store, 1, VALID_OUTCOME)
    for index in range(stalls.SAME_DISPUTES):
        judge(store, f"check-{index}", 1, DISPUTING)
    assert list(found(store, clock)) == ["a"]
    judge(store, "second-opinion", 1, CLEAN)  # the node is verified now: nothing is stuck
    assert store.load(TASK).nodes["a"]["status"] == "verified" and found(store, clock) == {}
    judge(store, "third-opinion", 1, DISPUTING)
    assert found(store, clock) == {"a": [f"the same result disputed {stalls.SAME_DISPUTES + 1} times"]}


def test_a_disputed_result_that_was_then_verified_and_accepted_shows_no_entry(store, clock):
    prepare(store, 1)
    submit(store, 1, VALID_OUTCOME)
    for index in range(stalls.SAME_DISPUTES):
        judge(store, f"check-{index}", 1, DISPUTING)
    judge(store, "second-opinion", 1, CLEAN)
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "accepted"}])
    history = store.history(TASK)
    assert history.workmap.nodes["a"]["status"] == "accepted" and len(history.judged["a"]) == stalls.SAME_DISPUTES + 1
    assert found(store, clock) == {}


def test_a_new_attempt_leaves_the_old_disputes_behind(store, clock):
    prepare(store, 1)
    submit(store, 1, VALID_OUTCOME)
    for index in range(stalls.SAME_DISPUTES):
        judge(store, f"check-{index}", 1, DISPUTING)
    assert list(found(store, clock)) == ["a"]
    prepare(store, 2)  # a disputed node takes a new attempt
    assert found(store, clock) == {}
    submit(store, 2, VALID_OUTCOME)
    judge(store, "check-new", 1, DISPUTING)  # the first dispute of the new result
    assert store.load(TASK).nodes["a"]["status"] == "disputed" and found(store, clock) == {}


def test_a_prepared_node_is_one_entry_once_it_is_older_than_the_threshold(store, clock):
    prepare(store, 1)
    clock.now = START + stalls.PREPARED_SECONDS - 1
    assert found(store, clock) == {} and block(store, clock) == []
    clock.now = START + stalls.PREPARED_SECONDS
    assert found(store, clock) == {"a": [CHECK, "prepared 1h 0m ago"]}
    assert block(store, clock) == ["loops and stalls: 1 node", f"- a: {CHECK}; prepared 1h 0m ago"]
    clock.now = START + 2 * 86400 + 3 * 3600 + 59 * 60
    assert found(store, clock) == {"a": [CHECK, "prepared 2d 3h ago"]}


def test_the_age_is_the_current_attempts_and_an_invalid_submission_does_not_restart_it(store, clock):
    prepare(store, 1)
    clock.now = START + stalls.PREPARED_SECONDS - 60
    store.record_invalid(TASK, "a", contract_revision=contract(1), codes=["schema"])  # no change of status
    clock.now = START + stalls.PREPARED_SECONDS + 5 * 60
    assert found(store, clock) == {"a": [CHECK, "prepared 1h 5m ago"]}
    prepare(store, 2)  # a new attempt, stamped now
    assert found(store, clock) == {}
    clock.now += stalls.PREPARED_SECONDS
    assert found(store, clock) == {"a": [CHECK, "prepared 1h 0m ago"]}


def test_a_clock_behind_the_log_shows_no_age(store, clock):
    prepare(store, 1)
    clock.now = START - 86400  # the reader's clock is a day behind the writer's
    assert found(store, clock) == {}


@pytest.mark.parametrize("stamp", [None, "yesterday", 5, "2025-02-30T00:00:00Z"])
def test_a_prepared_event_without_a_usable_time_shows_no_age(store, clock, tmp_path, stamp):
    prepare(store, 1)
    log = next((tmp_path / "data" / "workmap").glob("*.jsonl"))
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["op"] == "prepared"
    if stamp is None:
        del events[-1]["at"]
    else:
        events[-1]["at"] = stamp
    log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    clock.now = START + 86400
    assert store.history(TASK).steps["a"][-1] == {"rev": events[-1]["rev"], "at": None, "op": "prepared",
                                                 "by": "server", "status": "prepared", "level": "V0"}
    assert found(store, clock) == {}
    read = server._workmap_read(store, TASK, None, None, None, None)
    assert read["status"] == "ok" and "[prepared V0] a: Write it" in read["view"]
    assert "loops and stalls" not in read["view"]


def test_a_threshold_below_an_hour_shows_minutes_alone(store, clock, monkeypatch):
    monkeypatch.setattr(stalls, "PREPARED_SECONDS", 10 * 60)
    prepare(store, 1)
    clock.now = START + 12 * 60 + 59
    assert found(store, clock) == {"a": [CHECK, "prepared 12m ago"]}


def test_a_node_that_stopped_being_prepared_shows_no_age(store, clock):
    prepare(store, 1)
    prepare(store, 1, "b")
    clock.now = START + 2 * stalls.PREPARED_SECONDS
    submit(store, 1, VALID_OUTCOME)
    store.apply(TASK, [{"op": "update_node", "id": "b", "status": "blocked", "reason": "waiting for the owner"}])
    assert found(store, clock) == {}


def test_several_reasons_share_one_entry(store, clock):
    for attempt in range(1, stalls.FAILED_ATTEMPTS + 1):
        prepare(store, attempt)
        submit(store, attempt, FAILED_OUTCOME)
    revision = prepare(store, stalls.FAILED_ATTEMPTS + 1)
    for _ in range(stalls.SAME_CODES):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema"])
    clock.now = START + 90 * 60
    assert block(store, clock) == [
        "loops and stalls: 1 node",
        f"- a: {CHECK}; {stalls.FAILED_ATTEMPTS} attempts in a row without a settled result; "
        f"the same invalid codes {stalls.SAME_CODES} times in a row (schema); prepared 1h 30m ago"]


def test_a_closed_map_and_a_node_the_parent_set_aside_show_nothing(store, clock):
    for node in ("a", "b"):
        for attempt in range(1, stalls.FAILED_ATTEMPTS + 1):
            prepare(store, attempt, node)
            submit(store, attempt, FAILED_OUTCOME, node)
    assert list(found(store, clock)) == ["a", "b"]
    store.apply(TASK, [{"op": "update_node", "id": "a", "status": "superseded", "reason": "replaced"}])
    assert list(found(store, clock)) == ["b"]
    store.apply(TASK, [{"op": "close"}])
    assert found(store, clock) == {}


def test_a_map_without_signals_renders_as_it_did(store, clock):
    prepare(store, 1)
    current = store.load(TASK)
    assert found(store, clock) == {}
    assert render_map(current, stalls={}) == render_map(current, stalls=None) == render_map(current)
    assert "loops and stalls" not in render_map(current)


def stalled(tmp_path, clock, count: int) -> WorkmapStore:
    """A map whose ``count`` nodes were all prepared long ago, under the longest ids and task id."""
    store = WorkmapStore(tmp_path, clock=clock)
    ids = [f"{index:03d}-" + "n" * 36 for index in range(count)]
    store.apply("t" * 128, [{"op": "add_node", "id": node_id, "title": "T"} for node_id in ids])
    for node_id in ids:
        store.record_prepared("t" * 128, node_id, contract_revision=digest(node_id), attempt_id="1", complexity=None)
    clock.now = START + 3 * 86400
    return store


@pytest.mark.parametrize("budget", [500, 700, 1000, 3000, 8000])
def test_the_block_stays_within_the_budget_and_counts_what_it_leaves_out(tmp_path, clock, budget):
    store = stalled(tmp_path, clock, 40)
    history = store.history("t" * 128)
    signals = stalls.signals(history, clock())
    assert len(signals) == 40
    for since in (None, 1):
        text = render_map(history.workmap, budget=budget, since=since, stalls=signals)
        assert len(text) <= budget
        lines = text.splitlines()
        head = lines.index("loops and stalls: 40 nodes")
        assert lines[head - 1].startswith("needs attention: ") and lines[head - 2].startswith("ready: ")
        entries = [line for line in lines[head + 1:] if not line.startswith("- and ")]
        assert entries == [f"- {node_id}: {CHECK}; prepared 3d 0h ago" for node_id in list(signals)[:len(entries)]]
        rest = 40 - len(entries)
        assert lines[head + 1 + len(entries):] == ([f"- and {rest} more"] if entries and rest else [])
        # The smallest budget has room for the count alone, and from 1000 on for lines too, also
        # under a header a line longer than today's.
        assert not (budget == 500 and entries) and (entries or budget < 1000)


def test_the_block_never_takes_more_than_a_third_of_the_lists_room(tmp_path, clock):
    store = stalled(tmp_path, clock, 40)
    history = store.history("t" * 128)
    text = render_map(history.workmap, budget=3000, stalls=stalls.signals(history, clock()))
    lines = text.splitlines()
    head = lines.index("loops and stalls: 40 nodes")
    assert len("\n".join(lines[head:])) < 1000
    # The node lines keep the rest, wherever the header ends.
    assert next(line for line in lines if line.startswith("[")).startswith("[prepared V0] 000-")


def test_the_block_fits_whatever_room_it_is_given(tmp_path, clock):
    store = stalled(tmp_path, clock, 12)
    signals = stalls.signals(store.history("t" * 128), clock())
    heading = "loops and stalls: 12 nodes"
    shown = set()
    for room in range(len(heading) + 1, 1400):
        lines = _stall_lines(signals, room)
        assert lines[0] == heading and sum(len(line) + 1 for line in lines) <= room, room
        entries = [line for line in lines[1:] if not line.startswith("- and ")]
        assert lines[1 + len(entries):] == ([f"- and {12 - len(entries)} more"] if 0 < len(entries) < 12 else [])
        shown.add(len(entries))
    assert shown == set(range(13))  # from the count alone to every node
    assert _stall_lines(signals, 0) == [heading]  # the shortest form, whatever the room


def test_a_long_entry_is_cut_to_one_line(store, clock):
    revision = prepare(store, 1)
    codes = ["c" * 80, "d" * 80, "e" * 80]
    for _ in range(stalls.SAME_CODES):
        store.record_invalid(TASK, "a", contract_revision=revision, codes=codes)
    entry = block(store, clock)[1]
    # The caution stands first, so the cut never takes it.
    assert len(entry) == 200 and entry.endswith("…")
    assert entry.startswith(f"- a: {CHECK}; the same invalid codes 3 times")


def test_the_history_keeps_every_applied_invalid_submission_in_order(store):
    first = prepare(store, 1)
    store.record_invalid(TASK, "a", contract_revision=first, codes=["schema", "schema"])
    store.record_invalid(TASK, "a", contract_revision=first, codes=[])
    submit(store, 1, FAILED_OUTCOME)
    second = prepare(store, 2)
    store.record_invalid(TASK, "a", contract_revision=second, codes=["string_too_long"])
    history = store.history(TASK)
    assert history.invalid == {"a": [(first, ("schema", "schema")), (first, ()), (second, ("string_too_long",))]}


def test_the_history_keeps_every_verdict_on_a_node_in_order(store):
    prepare(store, 1)
    held = submit(store, 1, VALID_OUTCOME)
    judge(store, "check", 1, DISPUTING)
    judge(store, "other", 1, CLEAN)
    judge(store, "check", 2, DISPUTING)
    assert store.history(TASK).judged == {"a": [(held, "disputed"), (held, "verified"), (held, "disputed")]}


def test_an_invalid_submission_of_a_skipped_commit_is_not_counted(store, tmp_path):
    revision = prepare(store, 1)
    store.record_invalid(TASK, "a", contract_revision=revision, codes=["schema"])
    log = next((tmp_path / "data" / "workmap").glob("*.jsonl"))
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    last = events[-1]["rev"]
    # A line the writers never commit: codes that are not a list. The fold skips its commit.
    damaged = {**events[-1], "rev": last + 1, "commit": last + 1, "codes": "schema"}
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(damaged) + "\n")
    history = store.history(TASK)
    assert history.workmap.revision == last and history.invalid == {"a": [(revision, ("schema",))]}


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


def test_the_view_takes_ages_from_the_stores_clock(store, clock):
    prepare(store, 1)
    clock.now = START + 2 * 3600 + 5 * 60
    read = server._workmap_read(store, TASK, None, None, None, None)
    assert read["mode"] == "map" and read["revision"] == store.load(TASK).revision
    entry = f"- a: {CHECK}; prepared 2h 5m ago"
    assert read["view"].splitlines()[-3:] == ["needs attention: a", "loops and stalls: 1 node", entry]
    # Under since the block still covers the whole map, like the two lists.
    delta = server._workmap_read(store, TASK, None, read["revision"], None, None)
    assert "changed after revision" in delta["view"] and delta["view"].splitlines()[-1] == entry
    # The node record and the list are as they were.
    assert "loops and stalls" not in server._workmap_read(store, TASK, "a", None, None, None)["view"]
    assert "loops and stalls" not in server._workmap_read(store, None, None, None, None, None)["view"]


@pytest.mark.asyncio
async def test_the_tool_lists_a_node_prepared_long_ago(served):
    past = WorkmapStore(served, clock=lambda: 1_600_000_000.0)  # the autumn of 2020
    past.apply(TASK, [{"op": "add_node", "id": "a", "title": "Write it"}])
    past.record_prepared(TASK, "a", contract_revision="a" * 64, attempt_id="1", complexity=None)
    viewed = json.loads(await server.workmap_view(task_id=TASK))
    heading, entry = viewed["view"].splitlines()[-2:]
    assert heading == "loops and stalls: 1 node"
    assert entry.startswith(f"- a: {CHECK}; prepared ") and entry.endswith(" ago") and "d " in entry
    assert json.loads(await server.workmap_view(task_id="missing"))["code"] == "unknown_map"


@pytest.mark.asyncio
async def test_the_tool_description_names_the_block_and_its_caution():
    """What the parent reads before it reads a view: a merge that drops the sentence fails here."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    description = " ".join(tools["workmap_view"].description.split())
    assert "those that loop or stall" in description
    assert "check a prepared one's worker before a new attempt" in description

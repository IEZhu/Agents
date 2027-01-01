"""What happened after a decision: the confidence, expectation and review date given with an answer,
outcomes recorded by the user and by agents, the answered decisions due for a review, follows_from and
the led_to it shows on the other side, and the counts per signer that compare answers with outcomes.
Through the tools: tests/test_decisions_tools.py."""
from __future__ import annotations

import json

import pytest

from src.decisions import fold
from src.decisions import validation as v
from src.decisions.store import DecisionStore
from src.safe_store import StoreError

START = 1_800_000_000  # 2027-01-15T08:00:00Z
DAY = 24 * 3600


class Clock:
    def __init__(self):
        self.now = float(START)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return DecisionStore(tmp_path, clock=clock, cache=None)


def ask(key, **fields):
    return {"op": "ask", "key": key, "title": f"Decide {key}", "question": "Which one?",
            "options": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], "recommended": "a", **fields}


def refused(store, ops, origin="agent"):
    with pytest.raises(StoreError) as raised:
        store.apply(ops, origin=origin)
    return raised.value


def answer(store, key, option="a", **quality):
    decision = store.get(key)
    return store.apply([{"op": "answer", "id": decision.id, "option": option, "revision": decision.revision,
                         **quality}], origin="ui")


def card(store, key, now):
    state = store.state()
    return fold.card(state, state.get(key), now)


# --- follows_from and led_to --------------------------------------------------------------------------


def test_follows_from_is_an_ask_field_and_led_to_its_reverse_computed_on_read(store):
    store.apply([ask("root"), ask("child", follows_from=["root"]), ask("grandchild", follows_from=["child", "root"]),
                 ask("elsewhere", follows_from=["missing.key"])], origin="agent")
    assert card(store, "root", START)["led_to"] == ["child", "grandchild"]
    assert card(store, "child", START)["follows_from"] == ["root"]
    assert card(store, "child", START)["led_to"] == ["grandchild"]
    assert card(store, "elsewhere", START)["follows_from"] == ["missing.key"]  # a key no decision has is kept
    for follows, fragment in ((["child"], "follows_from names the decision itself"),
                              (["root", "root"], "names a decision twice"),
                              ([f"k{index}" for index in range(21)], "at most 20 keys"),
                              (["Bad Key"], "1 to 120 characters")):
        error = refused(store, [ask("child", follows_from=follows)])
        assert error.code == "invalid_request" and fragment in str(error), follows
    # A revise replaces the list, and led_to follows on the next read.
    store.apply([{"op": "ask", "key": "grandchild", "follows_from": ["child"]}], origin="agent")
    assert card(store, "root", START)["led_to"] == ["child"]


# --- answers with a confidence, an expectation and a review date -------------------------------------------


def test_an_answer_takes_a_confidence_an_expectation_and_a_review_date(store, clock):
    store.apply([ask("one"), ask("two"), ask("free", options=[], recommended=None)], origin="agent")
    answer(store, "one", "a", confidence=80, expected="Cheaper runs\nand fewer retries", review_at="2027-03-01")
    one = store.get("one").answer
    assert one | {"at": None} == {"option": "a", "text": "", "by": "ui", "at": None, "signer": None,
                                  "signer_enrolled": False, "followed_recommendation": True, "confidence": 80,
                                  "expected": "Cheaper runs\nand fewer retries", "review_at": "2027-03-01"}
    answer(store, "two", "b")
    assert store.get("two").answer["followed_recommendation"] is False
    free = store.get("free")
    store.apply([{"op": "answer", "id": free.id, "text": "Use Postgres", "revision": 1}], origin="ui")
    assert store.get("free").answer["followed_recommendation"] is None  # nothing was recommended
    store.apply([ask("bad")], origin="agent")
    bad = store.get("bad")
    for quality, fragment in (({"confidence": 49}, "50 to 100"), ({"confidence": 101}, "50 to 100"),
                              ({"confidence": True}, "50 to 100"), ({"confidence": "90"}, "50 to 100"),
                              ({"expected": "x" * 1001}, "at most 1000"), ({"review_at": "2027-1-5"}, "UTC date"),
                              ({"review_at": "2027-02-30"}, "UTC date"),
                              ({"review_at": "2027-01-15"}, "after today"),
                              ({"review_at": "2029-01-15"}, "two years"), ({"reveal": "yes"}, "true or false")):
        error = refused(store, [{"op": "answer", "id": bad.id, "option": "a", "revision": 1, **quality}], origin="ui")
        assert error.code == "invalid_request" and fragment in str(error), quality
    answer(store, "bad", "a", review_at="2029-01-14")  # 730 days ahead is the last day
    # A chat answer records the user's words, not a self-assessment.
    store.apply([ask("chat")], origin="agent")
    error = refused(store, [{"op": "answer_from_chat", "key": "chat", "option": "a", "quote": "A",
                             "recorded_by": "s", "confidence": 90}])
    assert error.code == "invalid_request"


# --- outcomes ---------------------------------------------------------------------------------------------


def test_outcomes_come_from_agents_and_the_user_many_times_over(store, clock):
    store.apply([ask("one"), ask("open.one")], origin="agent")
    error = refused(store, [{"op": "outcome", "key": "open.one", "verdict": "better", "agent": "watcher"}])
    assert error.code == "invalid_transition"  # an outcome follows an answer
    answer(store, "one")
    for op, fragment in (({"verdict": "great", "agent": "w"}, "verdict is one of"),
                         ({"verdict": "better"}, "agent is required"),
                         ({"verdict": "better", "agent": "w", "note": "n" * 2001}, "at most 2000"),
                         ({"verdict": "better", "agent": "w", "links": [{"label": "L", "url": "http://x"}]}, "https://"),
                         ({"verdict": "better", "agent": "w",
                           "links": [{"label": "L", "url": "https://x"}] * 11}, "at most 10 links")):
        error = refused(store, [{"op": "outcome", "key": "one", **op}])
        assert fragment in str(error), op
    clock.now += DAY
    store.apply([{"op": "outcome", "key": "one", "verdict": "mixed", "note": "Faster, but costly.",
                  "links": [{"label": "Run", "url": "https://example.com/run"}], "agent": "watcher"}], origin="agent")
    clock.now += DAY
    decision = store.get("one")
    store.apply([{"op": "outcome", "id": decision.id, "verdict": "better", "note": "It settled.",
                  "revision": decision.revision}], origin="ui")
    # The user's outcome names no agent; an agent's names itself.
    error = refused(store, [{"op": "outcome", "id": decision.id, "verdict": "better", "agent": "x",
                             "revision": decision.revision + 1}], origin="ui")
    assert error.code == "invalid_request"
    outcomes = store.get("one").outcomes
    assert [(item["verdict"], item["by"], item.get("agent")) for item in outcomes] == [
        ("mixed", "agent", "watcher"), ("better", "ui", None)]
    assert outcomes[0]["links"] == [{"label": "Run", "url": "https://example.com/run"}]
    history = card(store, "one", clock.now)
    assert history["outcomes"][-1]["signer"] is None and len(history["outcomes"]) == 2
    record = fold.record(store.state(), store.get("one"), clock.now)
    assert [entry["kind"] for entry in record["history"]] == ["ask", "answer", "outcome", "outcome"]


# --- review due --------------------------------------------------------------------------------------------


def test_a_review_falls_due_on_its_date_until_an_outcome_is_recorded_after_it(store, clock):
    store.apply([ask("reviewed"), ask("unreviewed"), ask("early")], origin="agent")
    answer(store, "reviewed", review_at="2027-01-20")
    answer(store, "unreviewed")
    answer(store, "early", review_at="2027-01-20")
    store.apply([{"op": "outcome", "key": "early", "verdict": "as_expected", "agent": "w"}], origin="agent")
    state = store.state()
    before = {key: fold.review_due(state.get(key), clock.now) for key in ("reviewed", "unreviewed", "early")}
    assert before == {"reviewed": False, "unreviewed": False, "early": False}
    clock.now = v.review_seconds("2027-01-20")
    state = store.state()
    # The date has come: an outcome recorded before it does not count as the review.
    assert [item.key for item in state.decisions.values() if fold.listed(item, "review_due", clock.now)] == [
        "reviewed", "early"]
    assert fold.counts(state, state.decisions.values(), clock.now)["review_due"] == 2
    assert card(store, "reviewed", clock.now)["review_due"] is True
    store.apply([{"op": "outcome", "key": "reviewed", "verdict": "worse", "agent": "w"}], origin="agent")
    state = store.state()
    assert not fold.review_due(state.get("reviewed"), clock.now) and fold.review_due(state.get("early"), clock.now)
    # Reopening takes the answer, and its review date, away.
    early = store.get("early")
    store.apply([{"op": "reopen", "id": early.id, "revision": early.revision}], origin="ui")
    assert not fold.review_due(store.get("early"), clock.now)


# --- stats -------------------------------------------------------------------------------------------------


def test_stats_count_answers_and_outcomes_per_signer_and_no_text(store, clock):
    store.apply([ask(f"d{index}") for index in range(5)] + [ask("free", options=[], recommended=None),
                                                           ask("waiting")], origin="agent")
    answer(store, "d0", "a", confidence=90)
    answer(store, "d1", "a", confidence=70)
    answer(store, "d2", "b", confidence=60)
    answer(store, "d3", "a")
    store.apply([{"op": "answer_from_chat", "key": "d4", "option": "b", "quote": "B", "recorded_by": "s"}],
                origin="agent")
    store.apply([{"op": "answer", "id": store.get("free").id, "text": "Something else", "revision": 1}], origin="ui")
    for key, verdicts in (("d0", ["worse", "better"]), ("d1", ["worse"]), ("d2", ["as_expected"]), ("d4", ["mixed"])):
        for verdict in verdicts:
            store.apply([{"op": "outcome", "key": key, "verdict": verdict, "note": "secret words", "agent": "w"}],
                        origin="agent")
    stats = fold.stats(store.state().decisions.values())
    assert set(stats) == {"unsigned", "chat"}
    unsigned = stats["unsigned"]
    assert (unsigned["answered"], unsigned["followed"], unsigned["overridden"], unsigned["no_recommendation"]) == (
        5, 3, 1, 1)
    assert unsigned["followed_share"] == 0.75
    # The latest outcome of each decision, split by whether the answer followed the recommendation.
    assert unsigned["outcomes"]["followed"] == {"better": 1, "as_expected": 0, "worse": 1, "mixed": 0, "unclear": 0}
    assert unsigned["outcomes"]["overridden"]["as_expected"] == 1
    # Calibration: the answers that gave a confidence and have an outcome.
    assert unsigned["calibration"] == {"measured": 3, "mean_confidence": 73.3, "good_share": 0.667}
    assert stats["chat"]["answered"] == 1 and stats["chat"]["outcomes"]["overridden"]["mixed"] == 1
    assert "secret words" not in json.dumps(stats) and "Something else" not in json.dumps(stats)

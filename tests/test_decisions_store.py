"""The decision queue's store: every operation, every refusal, the fold and the import command. The
hash chain, signatures, export and extensions are tests/test_decisions_chain.py's; outcomes, review
dates and stats tests/test_decisions_quality.py's."""
from __future__ import annotations

import json
import os
import stat
import sys
import threading

import pytest

from src.decisions import __main__ as cli
from src.decisions import fold
from src.decisions import store as store_module
from src.decisions import validation as v
from src.decisions.store import DecisionStore, FoldCache
from src.safe_store import StoreError

START = 1_800_000_000  # 2027-01-15T08:00:00Z
DAY = 24 * 3600
SECRET = "do-not-echo-this"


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


def ask(key="processes.tiers", **fields):
    base = {"title": "Pick the tier model", "question": "Which tiers?\nThe model needs one.",
            "options": [{"key": "two", "label": "Two tiers", "detail": "Cheaper"}, {"key": "three", "label": "Three"}],
            "recommended": "two", "recommendation": "Two keep the cost down.", "recommended_by": "planner",
            "group": "Processes", "priority": "soon", "blocks": ["IEZhu/Agents#899"],
            "links": [{"label": "Plan", "url": "https://example.com/plan"}],
            "source": {"thread": "t-1", "agent": "software_engineer"}}
    return {"op": "ask", "key": key, **base, **fields}


def refused(store, ops, origin="agent"):
    with pytest.raises(StoreError) as raised:
        store.apply(ops, origin=origin)
    return raised.value


def lines(store):
    return store.path.read_text(encoding="utf-8").splitlines() if store.path.exists() else []


def events(store):
    """The decision events of the log, without the log's own spec and signer events."""
    found = [json.loads(line) for line in lines(store)]
    return [line for line in found if line["header"]["kind"] not in ("spec", "signer")]


def only(store, key="processes.tiers"):
    return store.get(key)


def record_of(store, key="processes.tiers", now=START):
    state = store.state()
    return fold.record(state, state.get(key), now)


# --- asking ----------------------------------------------------------------------------------------


def test_an_ask_creates_a_decision_with_every_field_and_the_defaults(store):
    result = store.apply([ask(key="  Processes.Tiers ", priority="now")], origin="agent")
    decision_id = only(store).id
    assert v.UID.fullmatch(decision_id)  # random, never derived from the key
    assert result == {"status": "applied", "results": [{"key": "processes.tiers", "id": decision_id, "revision": 1,
                                                        "status": "open", "change": "created"}],
                      "chain_head": store.state().head}  # the head the write produced, kept by the daemon's memory
    record = record_of(store)
    assert record["id"] == decision_id and record["status"] == "open" and record["revision"] == 1
    assert record["question"] == "Which tiers?\nThe model needs one."  # line breaks kept
    assert record["options"][0] == {"key": "two", "label": "Two tiers", "detail": "Cheaper"}
    assert record["options"][1]["detail"] == ""
    assert (record["recommended"], record["priority"], record["group"]) == ("two", "now", "Processes")
    assert record["created_at"] == record["updated_at"] == "2027-01-15T08:00:00Z"
    assert record["answer"] is None and record["deferred_until"] is None and record["comments"] == []
    # Each history entry carries its own text: an ask the fields it set, as an opening would share them.
    asked = sorted(set(ask()) - {"op", "key"})
    assert record["history"] == [{"kind": "ask", "at": "2027-01-15T08:00:00Z", "seq": 2, "set": asked,
                                  "fields": {name: record[name] for name in asked}, "pending_keys": [],
                                  "created": True, "signer": None, "signer_enrolled": False, "whole": True,
                                  "shared": False}]
    assert record["visibility"] == "closed" and record["follows_from"] == [] and record["led_to"] == []
    minimal = store.apply([{"op": "ask", "key": "minimal", "title": "T", "question": "Q"}], origin="agent")
    assert minimal["results"][0]["change"] == "created"
    created = record_of(store, "minimal")
    assert (created["priority"], created["options"], created["recommended"], created["links"], created["source"]) == (
        "soon", [], None, [], {})
    assert created["id"] != decision_id


def test_asking_again_with_the_same_key_revises_only_the_given_fields(store, clock):
    store.apply([ask()], origin="agent")
    clock.now += 60
    revised = store.apply([{"op": "ask", "key": "processes.tiers", "priority": "now", "context": "New facts"}],
                          origin="agent")
    assert revised["results"][0] | {"id": None} == {"key": "processes.tiers", "id": None, "revision": 2,
                                                    "status": "open", "change": "revised"}
    record = record_of(store, now=clock.now)
    assert (record["priority"], record["context"], record["title"]) == ("now", "New facts", "Pick the tier model")
    assert record["updated_at"] == "2027-01-15T08:01:00Z" and record["created_at"] == "2027-01-15T08:00:00Z"
    assert record["history"][1]["set"] == ["context", "priority"] and record["history"][1]["created"] is False
    # The same fields again change nothing and write nothing.
    before = lines(store)
    same = store.apply([{"op": "ask", "key": "processes.tiers", "priority": "now"}], origin="agent")
    assert same == {"status": "unchanged", "results": [{"key": "processes.tiers", "id": record["id"],
                                                        "revision": 2, "status": "open", "change": "unchanged"}]}
    assert lines(store) == before


def test_a_revise_keeps_the_deferral_and_the_comments(store, clock):
    store.apply([ask()], origin="agent")
    decision_id = only(store).id
    store.apply([{"op": "defer", "id": decision_id, "until": v.iso(START + 3 * DAY), "revision": 1},
                 {"op": "comment", "id": decision_id, "text": "Later", "revision": 1}], origin="ui")
    store.apply([{"op": "ask", "key": "processes.tiers", "title": "Pick the tier model now"}], origin="agent")
    decision = only(store)
    assert decision.status == "deferred" and decision.deferred_until == v.iso(START + 3 * DAY)
    assert [item["text"] for item in decision.comments] == ["Later"] and decision.revision == 4


def test_a_new_decision_needs_a_title_and_a_question(store):
    for missing in ("title", "question"):
        error = refused(store, [{"op": "ask", "key": "k", **{name: "x" for name in ("title", "question")
                                                               if name != missing}}])
        assert error.code == "invalid_request" and f"ops[0].{missing} is required" in str(error)
    assert lines(store) == []


# --- field limits ----------------------------------------------------------------------------------


@pytest.mark.parametrize("fields,code,where", [
    ({"key": "Bad Key!"}, "invalid_request", "ops[0].key"),
    ({"key": "k" * 121}, "invalid_request", "ops[0].key"),
    ({"title": "t" * 161}, "invalid_request", "ops[0].title"),
    ({"title": "  "}, "invalid_request", "ops[0].title"),
    ({"question": "q" * 4001}, "invalid_request", "ops[0].question"),
    ({"question": "bell\x07"}, "invalid_request", "ops[0].question"),
    ({"context": "c" * 4001}, "invalid_request", "ops[0].context"),
    ({"options": [{"key": f"o{index}", "label": "L"} for index in range(9)]}, "invalid_request", "ops[0].options"),
    ({"options": [{"key": "UPPER_", "label": "L"}]}, "invalid_request", "ops[0].options[0].key"),
    ({"options": [{"key": "a", "label": "L"}, {"key": "a", "label": "M"}]}, "invalid_request", "ops[0].options[1].key"),
    ({"options": [{"key": "a", "label": "l" * 201}]}, "invalid_request", "ops[0].options[0].label"),
    ({"options": [{"key": "a", "label": "L", "detail": "d" * 1001}]}, "invalid_request", "ops[0].options[0].detail"),
    ({"options": [{"key": "a", "label": "L", "extra": 1}]}, "invalid_request", "ops[0].options[0]"),
    ({"recommendation": "r" * 1001}, "invalid_request", "ops[0].recommendation"),
    ({"recommended_by": "b" * 81}, "invalid_request", "ops[0].recommended_by"),
    ({"group": "g" * 81}, "invalid_request", "ops[0].group"),
    ({"priority": "urgent"}, "invalid_request", "ops[0].priority"),
    ({"blocks": ["x"] * 21}, "invalid_request", "ops[0].blocks"),
    ({"blocks": ["b" * 201]}, "invalid_request", "ops[0].blocks[0]"),
    ({"depends_on": ["other", "other"]}, "invalid_request", "ops[0].depends_on"),
    ({"depends_on": ["processes.tiers"]}, "invalid_request", "ops[0].depends_on"),
    ({"links": [{"label": "L", "url": "https://x"}] * 21}, "invalid_request", "ops[0].links"),
    ({"links": [{"label": "L", "url": "https://" + "u" * 493}]}, "invalid_request", "ops[0].links[0].url"),
    ({"links": [{"label": "l" * 121, "url": "https://x"}]}, "invalid_request", "ops[0].links[0].label"),
    ({"source": {"thread": "t", "session": "s"}}, "invalid_request", "ops[0].source"),
    ({"source": {"agent": "a" * 81}}, "invalid_request", "ops[0].source.agent"),
    ({"surprise": 1}, "invalid_request", "ops[0]"),
])
def test_every_field_limit_is_refused_with_the_field_named(store, fields, code, where):
    error = refused(store, [ask(**fields)])
    assert error.code == code and str(error).startswith(where), str(error)
    assert lines(store) == []


@pytest.mark.parametrize("url", ["http://example.com", "javascript:alert(1)", "https://", "claude://",
                                 "https://exa mple.com", 'https://x"y', "https://x<y", "https://x\\y", "file:///etc"])
def test_a_link_that_is_not_https_or_claude_is_invalid_link(store, url):
    error = refused(store, [ask(links=[{"label": "L", "url": url}])])
    assert error.code == "invalid_link" and str(error).startswith("ops[0].links[0].url")


def test_both_link_schemes_are_kept(store):
    store.apply([ask(links=[{"label": "Web", "url": "https://example.com/a?b=c#d"},
                            {"label": "Chat", "url": "claude://claude.ai/code/session_1"}])], origin="agent")
    assert [item["url"] for item in only(store).fields["links"]] == ["https://example.com/a?b=c#d",
                                                                    "claude://claude.ai/code/session_1"]


def test_a_refusal_names_the_field_and_never_repeats_the_callers_text(store):
    texts = [ask(title=SECRET * 20), ask(links=[{"label": "L", "url": "javascript:" + SECRET}]),
             ask(priority=SECRET), ask(options=[{"key": SECRET, "label": "L"}]), ask(key=SECRET + "!"),
             ask(source={SECRET: "x"}), {"op": SECRET, "key": "k"}, ask(recommended="nope", options=[])]
    for op in texts:
        error = refused(store, [op])
        assert SECRET not in str(error) and "nope" not in str(error)
        assert str(error).startswith("ops[0]")


def test_a_recommended_key_that_is_not_an_option_is_unknown_option(store):
    assert refused(store, [ask(recommended="four")]).code == "unknown_option"
    store.apply([ask()], origin="agent")
    # Options replaced by a revise must still hold the stored recommendation.
    error = refused(store, [{"op": "ask", "key": "processes.tiers", "options": [{"key": "one", "label": "One"}]}])
    assert error.code == "unknown_option" and "recommended" in str(error)
    store.apply([{"op": "ask", "key": "processes.tiers", "options": [{"key": "one", "label": "One"}],
                  "recommended": "one"}], origin="agent")
    assert only(store).fields["recommended"] == "one"


# --- withdrawing and answers from the chat -----------------------------------------------------------


def test_withdraw_closes_an_open_or_deferred_decision(store):
    store.apply([ask(), ask(key="other")], origin="agent")
    result = store.apply([{"op": "withdraw", "key": "processes.tiers", "reason": "Not needed\nany more"}],
                         origin="agent")
    assert result["results"][0]["status"] == "withdrawn" and result["results"][0]["change"] == "withdrawn"
    record = record_of(store)
    assert record["history"][-1]["reason"] == "Not needed\nany more" and record["status"] == "withdrawn"
    assert refused(store, [{"op": "withdraw", "key": "processes.tiers"}]).code == "decision_closed"
    assert refused(store, [{"op": "withdraw", "key": "missing"}]).code == "unknown_decision"


def test_an_answer_from_the_chat_needs_the_quote_and_who_recorded_it(store):
    store.apply([ask()], origin="agent")
    chat = {"op": "answer_from_chat", "key": "processes.tiers", "option": "two",
            "quote": "Two tiers, go ahead.", "recorded_by": "session cb7af497"}
    for missing in ("quote", "recorded_by"):
        error = refused(store, [{name: value for name, value in chat.items() if name != missing}])
        assert error.code == "invalid_request" and f"ops[0].{missing} is required" in str(error)
    assert refused(store, [{**chat, "quote": "   "}]).code == "invalid_request"
    assert refused(store, [{**chat, "option": "four"}]).code == "unknown_option"
    assert refused(store, [{**chat, "option": None}]).code == "invalid_request"  # no option and no text
    result = store.apply([chat], origin="agent")
    assert result["results"][0]["status"] == "answered"
    answer = record_of(store)["answer"]
    assert answer == {"option": "two", "text": "", "by": "chat", "at": "2027-01-15T08:00:00Z", "signer": None,
                      "signer_enrolled": False, "followed_recommendation": True, "quote": "Two tiers, go ahead.",
                      "recorded_by": "session cb7af497"}
    assert refused(store, [chat]).code == "decision_closed"
    assert refused(store, [ask()]).code == "decision_closed"  # asking on an answered decision
    text_only = store.apply([ask(key="free", options=[], recommended=None),
                             {"op": "answer_from_chat", "key": "free", "text": "Use Postgres.",
                              "quote": "use postgres", "recorded_by": "agent"}], origin="agent")
    assert [item["change"] for item in text_only["results"]] == ["created", "answered"]


def test_the_users_own_actions_are_refused_from_an_agent_with_ui_only(store):
    store.apply([ask()], origin="agent")
    decision_id = only(store).id
    for op in ({"op": "answer", "id": decision_id, "option": "two", "revision": 1},
               {"op": "defer", "id": decision_id, "until": v.iso(START + DAY), "revision": 1},
               {"op": "comment", "id": decision_id, "text": "x", "revision": 1},
               {"op": "reopen", "id": decision_id, "revision": 1},
               {"op": "accept_recommended", "id": decision_id, "revision": 1},
               {"op": "reveal", "id": decision_id, "revision": 1}):
        assert refused(store, [op]).code == "ui_only", op["op"]
        # Not even one valid operation beside it is written.
        assert refused(store, [{"op": "ask", "key": "fresh", "title": "T", "question": "Q"}, op]).code == "ui_only"
    assert store.get("fresh") is None and len(events(store)) == 1
    # And the page sends only its own: an agent's operation from the web UI is refused.
    assert refused(store, [ask()], origin="ui").code == "invalid_request"


# --- the user's actions in the web UI ----------------------------------------------------------------


def test_the_user_answers_defers_comments_and_reopens(store, clock):
    store.apply([ask()], origin="agent")
    decision_id = only(store).id
    for op in ({"op": "answer", "id": decision_id, "revision": 1},
               {"op": "answer", "id": decision_id, "text": "  ", "revision": 1}):
        assert refused(store, [op], origin="ui").code == "invalid_request"  # an option or a text
    assert refused(store, [{"op": "answer", "id": decision_id, "option": "four", "revision": 1}],
                   origin="ui").code == "unknown_option"
    assert refused(store, [{"op": "answer", "id": decision_id, "option": "two"}], origin="ui").code == "invalid_request"
    clock.now += 10
    store.apply([{"op": "comment", "id": decision_id, "text": "Thinking", "revision": 1}], origin="ui")
    store.apply([{"op": "answer", "id": decision_id, "option": "three", "text": "With a note", "revision": 2}],
                origin="ui")
    decision = only(store)
    assert decision.status == "answered" and decision.answer == {
        "option": "three", "text": "With a note", "by": "ui", "at": "2027-01-15T08:00:10Z", "signer": None,
        "signer_enrolled": False, "followed_recommendation": False}
    assert refused(store, [{"op": "defer", "id": decision_id, "until": v.iso(START + DAY), "revision": 3}],
                   origin="ui").code == "decision_closed"
    store.apply([{"op": "reopen", "id": decision_id, "revision": 3}], origin="ui")
    reopened = record_of(store, now=clock.now)
    assert reopened["status"] == "open" and reopened["answer"] is None and reopened["revision"] == 4
    # The earlier answer stays in the history.
    assert [entry["kind"] for entry in reopened["history"]] == ["ask", "comment", "answer", "reopen"]
    assert reopened["history"][2] == {"kind": "answer", "at": "2027-01-15T08:00:10Z", "seq": 4, "option": "three",
                                      "text": "With a note", "by": "ui", "signer": None, "signer_enrolled": False,
                                      "whole": True, "shared": False}
    assert reopened["comments"] == [{"text": "Thinking", "at": "2027-01-15T08:00:10Z", "by": "ui", "signer": None,
                                     "signer_enrolled": False}]
    assert refused(store, [{"op": "reopen", "id": decision_id, "revision": 4}], origin="ui").code == "invalid_transition"


def test_a_deferral_is_in_the_future_and_at_most_90_days_ahead_and_falls_due(store, clock):
    store.apply([ask()], origin="agent")
    decision_id = only(store).id
    for until in (v.iso(START), v.iso(START - DAY), v.iso(START + 90 * DAY + 1), "tomorrow", "2027-01-20T09:00:00",
                  "2027-01-20T09:00:00+02:00"):
        error = refused(store, [{"op": "defer", "id": decision_id, "until": until, "revision": 1}], origin="ui")
        assert error.code == "invalid_request" and str(error).startswith("ops[0].until"), until
    store.apply([{"op": "defer", "id": decision_id, "until": "2027-01-17T08:00:00.500Z", "revision": 1}], origin="ui")
    decision = only(store)
    assert decision.status == "deferred" and decision.deferred_until == "2027-01-17T08:00:00Z"
    assert not fold.due(decision, clock.now) and not fold.listed(decision, "open", clock.now)
    assert fold.listed(decision, "deferred", clock.now)
    clock.now += 2 * DAY
    assert fold.due(decision, clock.now) and fold.listed(decision, "open", clock.now)
    state = store.state()
    assert fold.card(state, decision, clock.now)["due"] is True
    assert fold.counts(state, [decision], clock.now) == {"open": 1, "answered": 0, "deferred": 1, "withdrawn": 0,
                                                         "due": 1, "now": 0, "blocking": 1, "review_due": 0,
                                                         "closed": 1, "opened": 0}
    store.apply([{"op": "defer", "id": decision_id, "until": v.iso(clock.now + 90 * DAY), "revision": 2}], origin="ui")
    assert only(store).revision == 3


def test_accepting_recommendations_answers_each_open_or_due_one_or_none(store, clock):
    store.apply([ask(key="a"), ask(key="b"), ask(key="c", options=[], recommended=None)], origin="agent")
    ids = {key: store.get(key).id for key in "abc"}
    store.apply([{"op": "defer", "id": ids["b"], "until": v.iso(START + DAY), "revision": 1}], origin="ui")
    # b is deferred and not due, c has no recommendation: neither is answered, and nor is a.
    for other, code in (("b", "invalid_transition"), ("c", "invalid_transition")):
        error = refused(store, [{"op": "accept_recommended", "id": ids["a"], "revision": 1},
                                {"op": "accept_recommended", "id": ids[other], "revision": 2 if other == "b" else 1}],
                        origin="ui")
        assert error.code == code and str(error).startswith("ops[1]")
    assert store.get("a").status == "open"
    clock.now += 2 * DAY
    result = store.apply([{"op": "accept_recommended", "id": ids["a"], "revision": 1},
                          {"op": "accept_recommended", "id": ids["b"], "revision": 2}], origin="ui")
    assert [(item["status"], item["change"]) for item in result["results"]] == [("answered", "answered")] * 2
    assert store.get("b").answer == {"option": "two", "text": "", "by": "ui", "at": v.iso(clock.now), "signer": None,
                                     "signer_enrolled": False, "followed_recommendation": True}
    assert len({event["header"]["batch"] for event in events(store)[-2:]}) == 1  # written together
    assert refused(store, [{"op": "accept_recommended", "id": ids["a"], "revision": 2}],
                   origin="ui").code == "decision_closed"


def test_a_stale_revision_is_refused_and_writes_nothing(store):
    store.apply([ask()], origin="agent")
    decision_id = only(store).id
    store.apply([{"op": "comment", "id": decision_id, "text": "one", "revision": 1}], origin="ui")
    before = lines(store)
    error = refused(store, [{"op": "answer", "id": decision_id, "option": "two", "revision": 1}], origin="ui")
    assert error.code == "stale_revision" and "revision 2, not 1" in str(error)
    assert refused(store, [{"op": "ask", "key": "processes.tiers", "priority": "now", "revision": 1}]).code == (
        "stale_revision")
    assert refused(store, [{"op": "ask", "key": "brand-new", "title": "T", "question": "Q", "revision": 3}]).code == (
        "stale_revision")
    assert lines(store) == before
    store.apply([{"op": "ask", "key": "processes.tiers", "priority": "now", "revision": 2}], origin="agent")
    assert only(store).fields["priority"] == "now"


def test_operations_of_one_call_apply_all_or_nothing(store):
    error = refused(store, [ask(key="first"), ask(key="second"), {"op": "withdraw", "key": "nowhere"}])
    assert error.code == "unknown_decision" and str(error).startswith("ops[2]")
    assert lines(store) == [] and store.decisions() == {}
    # Each operation sees what the ones before it did; the first write opens the log with the core's spec event.
    result = store.apply([ask(key="first"), {"op": "withdraw", "key": "first", "reason": "dup"}], origin="agent")
    assert [item["status"] for item in result["results"]] == ["open", "withdrawn"]
    headers = [json.loads(line)["header"] for line in lines(store)]
    assert [header["kind"] for header in headers] == ["spec", "ask", "withdraw"]
    assert [header["seq"] for header in headers] == [1, 2, 3]
    assert {(header["batch"], header["of"]) for header in headers} == {(1, 3)}
    assert refused(store, []).code == "invalid_request"
    assert refused(store, [ask(key=f"k{index}") for index in range(51)]).code == "invalid_request"
    assert refused(store, {"op": "ask"}).code == "invalid_request"


# --- the file ------------------------------------------------------------------------------------------


def test_the_store_is_append_only_jsonl_of_chained_events(store, clock):
    store.apply([ask()], origin="agent")
    first = store.path.read_text(encoding="utf-8")
    clock.now += 5
    store.apply([{"op": "withdraw", "key": "processes.tiers"}], origin="agent")
    text = store.path.read_text(encoding="utf-8")
    assert text.startswith(first) and len(text.splitlines()) == 3
    for line in events(store):
        header = line["header"]
        assert set(line) == {"header", "body", "salt"} and header["v"] == 1
        assert header["kind"] in ("ask", "withdraw") and header["uid"] == only(store).id
        assert header["visibility"] == "closed" and header["signature"] is None and header["uses"] == []
        assert v.STAMP.fullmatch(header["at"]) and header["body_commitment"].startswith("sha256:")
        assert "key" not in header and "processes.tiers" not in json.dumps(header)  # the key stays in the body
    assert (store.directory / ".gitignore").read_text(encoding="utf-8") == "*\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_store_is_private(store):
    store.apply([ask()], origin="agent")
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(store.directory).st_mode) == 0o700


def test_a_full_store_refuses_and_changes_nothing(store, monkeypatch):
    store.apply([ask()], origin="agent")
    before = store.path.read_bytes()
    monkeypatch.setattr(store_module, "MAX_STORE_BYTES", len(before) + 50)
    error = refused(store, [ask(key="another")])
    assert error.code == "store_full" and store.path.read_bytes() == before


def test_the_cap_is_eight_megabytes():
    assert store_module.MAX_STORE_BYTES == 8 * 1024 * 1024


def test_a_line_that_does_not_parse_is_a_torn_write_and_is_skipped(store):
    store.apply([ask()], origin="agent")
    with store.path.open("a", encoding="utf-8") as handle:
        # Text, a value RFC 8259 does not take, and a prefix of a line: none parses, whatever a parser allows.
        handle.write("not json\n" + '{"header": NaN}\n' + '{"header": {"seq": 3\n')
    state = store.state()
    assert state.ok and list(state.decisions) == [only(store).id] and only(store).revision == 1
    store.apply([ask(key="other")], origin="agent")  # and the store still takes events
    assert {decision.key for decision in store.decisions().values()} == {"processes.tiers", "other"}
    assert store.state().ok


def test_a_line_nested_beyond_32_levels_fails_whatever_a_parser_takes(store):
    store.apply([ask()], origin="agent")
    for depth in (33, 100_000):  # one a parser walks, one it gives up on: the reader counts the levels itself
        with store.path.open("a", encoding="utf-8") as handle:
            handle.write("[" * depth + "]" * depth + "\n")
        state = store.state()
        assert state.integrity["reason"] == "not_canonical" and state.integrity["seq"] == 3
        store.path.write_bytes(store.path.read_bytes().rsplit(b"\n", 2)[0] + b"\n")
    assert store.state().ok


def test_a_torn_last_line_never_swallows_the_next_event(store):
    store.apply([ask(key="a")], origin="agent")
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write('{"header": {"v": 1, "torn')
    store.apply([ask(key="b")], origin="agent")
    assert {decision.key for decision in store.decisions().values()} == {"a", "b"} and store.state().ok


def test_a_last_event_without_its_newline_is_read_once_the_next_write_ends_it(store):
    store.apply([ask(key="a")], origin="agent")
    store.apply([ask(key="b")], origin="agent")
    store.path.write_bytes(store.path.read_bytes()[:-1])  # the write that ended b's line was cut there
    # A reader may be watching a write in progress: the unended line waits.
    assert {decision.key for decision in store.decisions().values()} == {"a"} and store.state().ok
    # The writer holds the lock, so no write is in progress: the line counts, and the chain goes on after it.
    store.apply([ask(key="c")], origin="agent")
    assert {decision.key for decision in store.decisions().values()} == {"a", "b", "c"} and store.state().ok


def test_a_batch_torn_part_way_applies_none_of_its_events(store):
    store.apply([ask(key="a"), ask(key="b"), ask(key="c")], origin="agent")
    raw = store.path.read_bytes()
    store.path.write_bytes(raw[:raw.rindex(b"\n", 0, len(raw) - 1) + 30])  # the third ask torn
    assert store.decisions() == {} and store.state().ok
    # The next write goes on after the events that are whole; the torn batch stays unapplied.
    store.apply([ask(key="d")], origin="agent")
    state = store.state()
    assert state.ok and {decision.key for decision in state.decisions.values()} == {"d"}
    assert state.skipped == [{"seq": 1, "reason": "torn", "events": 3}]


def test_a_write_is_answered_applied_only_once_its_bytes_reach_storage(tmp_path, clock, monkeypatch):
    store = DecisionStore(tmp_path, cache=None, clock=clock)  # a workspace without data/decisions yet
    synced = []
    real = store_module.safe_store.synchronize

    def synchronize(descriptor):
        synced.append(os.fstat(descriptor))
        real(descriptor)

    monkeypatch.setattr(store_module.safe_store, "synchronize", synchronize)
    assert store.apply([ask(key="a")], origin="agent")["status"] == "applied"
    size = store.path.stat().st_size
    # The log itself, already holding the write, before the write was answered.
    assert any(stat.S_ISREG(info.st_mode) and info.st_size == size for info in synced)
    if os.name == "posix":  # every name the new log depends on, up to the workspace root, each where it was made
        made = {(info.st_dev, info.st_ino) for info in map(os.stat, (store.path.parent, tmp_path / "data", tmp_path))}
        assert made <= {(info.st_dev, info.st_ino) for info in synced if stat.S_ISDIR(info.st_mode)}
    synced.clear()
    assert store.apply([ask(key="b")], origin="agent")["status"] == "applied"
    assert [stat.S_ISREG(info.st_mode) for info in synced] == [True]  # an existing log: its file only


@pytest.mark.skipif(os.name != "posix", reason="Windows has no directory descriptor to synchronize")
def test_a_first_write_synchronizes_directories_another_writer_made(tmp_path, clock, monkeypatch):
    # Another writer made data/decisions and has not synchronized their names yet; this one answers first.
    (tmp_path / "data" / "decisions").mkdir(parents=True)
    store = DecisionStore(tmp_path, cache=None, clock=clock)
    synced = []
    real = store_module.safe_store.synchronize

    def synchronize(descriptor):
        synced.append(os.fstat(descriptor))
        real(descriptor)

    monkeypatch.setattr(store_module.safe_store, "synchronize", synchronize)
    assert store.apply([ask(key="a")], origin="agent")["status"] == "applied"
    names = {(info.st_dev, info.st_ino) for info in map(os.stat, (store.path.parent, tmp_path / "data", tmp_path))}
    assert names <= {(info.st_dev, info.st_ino) for info in synced if stat.S_ISDIR(info.st_mode)}


def test_a_write_whose_bytes_cannot_be_synchronized_is_not_answered_applied(store, monkeypatch):
    store.apply([ask(key="a")], origin="agent")

    def synchronize(descriptor):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(store_module.safe_store, "synchronize", synchronize)
    with pytest.raises(OSError):
        store.apply([ask(key="b")], origin="agent")


def test_synchronizing_asks_the_drive_itself_where_the_system_can(monkeypatch):
    calls = []

    class Fcntl:
        F_FULLFSYNC = 51

        @staticmethod
        def fcntl(descriptor, command):
            calls.append(("fcntl", command))
            if refuse:
                raise OSError(45, "Operation not supported")

    safe_store = store_module.safe_store
    monkeypatch.setattr(safe_store, "fcntl", Fcntl)
    monkeypatch.setattr(safe_store.os, "fsync", lambda descriptor: calls.append(("fsync", descriptor)))
    refuse = False
    safe_store.synchronize(7)
    assert calls == [("fcntl", 51)]  # macOS: the drive's cache too, not only the system's
    calls.clear()
    refuse = True
    safe_store.synchronize(7)
    assert calls == [("fcntl", 51), ("fsync", 7)]  # a file system that refuses it
    calls.clear()
    monkeypatch.setattr(safe_store, "fcntl", None)  # Windows
    safe_store.synchronize(7)
    assert calls == [("fsync", 7)]


def test_two_concurrent_writers_lose_nothing(tmp_path):
    errors = []

    def write(worker):
        own = DecisionStore(tmp_path, cache=None)  # one store per thread, as the server makes one per call
        try:
            for index in range(25):
                own.apply([ask(key=f"w{worker}.{index}")], origin="agent")
                own.apply([{"op": "answer_from_chat", "key": f"w{worker}.{index}", "option": "two",
                            "quote": "yes", "recorded_by": f"w{worker}"}], origin="agent")
        except BaseException as error:  # reported below; a thread's exception is otherwise lost
            errors.append(error)

    threads = [threading.Thread(target=write, args=(worker,)) for worker in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    text = (tmp_path / "data" / "decisions" / "decisions.jsonl").read_text(encoding="utf-8")
    headers = [json.loads(line)["header"] for line in text.splitlines()]
    assert len(headers) == 101 and [header["seq"] for header in headers] == list(range(1, 102))
    state = DecisionStore(tmp_path, cache=None).state()
    assert state.ok and state.head["seq"] == 101  # every append chained to the one before it
    assert len(state.decisions) == 50 and all(item.status == "answered" for item in state.decisions.values())


def test_the_fold_cache_folds_again_only_after_a_write(tmp_path):
    cache = FoldCache()
    store = DecisionStore(tmp_path, cache=cache)
    assert store.decisions() == {}
    store.apply([ask()], origin="agent")
    first = store.decisions()
    assert store.decisions() is first
    decision_id = store.get("processes.tiers").id
    store.apply([{"op": "withdraw", "key": "processes.tiers"}], origin="agent")
    second = store.decisions()
    assert second is not first and second[decision_id].status == "withdrawn"
    assert first[decision_id].status == "open"  # a writer never changes a shared fold


def test_views_order_priority_now_then_blocking_then_oldest(store, clock):
    store.apply([ask(key="later", priority="later", blocks=[])], origin="agent")
    clock.now += 1
    store.apply([ask(key="soon-free", blocks=[])], origin="agent")
    clock.now += 1
    store.apply([ask(key="soon-blocking")], origin="agent")
    clock.now += 1
    store.apply([ask(key="now", priority="now", blocks=[])], origin="agent")
    assert [item.key for item in fold.ordered(store.decisions().values())] == [
        "now", "soon-blocking", "soon-free", "later"]
    item = fold.compact(store.state(), store.get("soon-blocking"), clock.now)
    assert item == {"key": "soon-blocking", "id": store.get("soon-blocking").id, "title": "Pick the tier model",
                    "group": "Processes", "priority": "soon", "status": "open", "due": False, "review_due": False,
                    "visibility": "closed", "recommended": "two", "updated_at": v.iso(START + 2), "blocks": 1,
                    "outcomes": 0}


# --- the command line ----------------------------------------------------------------------------------


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_import_applies_an_array_of_asks_and_counts_them(tmp_path, capsys):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    batch = write_json(tmp_path / "q.json", [{**ask(key="a")}, {k: val for k, val in ask(key="b").items() if k != "op"}])
    assert cli.main(["import", str(batch), "--workspace", str(workspace)]) == 0
    assert capsys.readouterr().out.strip() == "created 2, revised 0, unchanged 0"
    again = write_json(tmp_path / "q2.json", [ask(key="a"), ask(key="b", priority="now"), ask(key="c")])
    assert cli.main(["import", str(again), "--workspace", str(workspace)]) == 0
    assert capsys.readouterr().out.strip() == "created 1, revised 1, unchanged 1"
    assert cli.main(["list", "--workspace", str(workspace)]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed == ["now   b · Pick the tier model [Processes] · blocks 1",
                       "soon  a · Pick the tier model [Processes] · blocks 1",
                       "soon  c · Pick the tier model [Processes] · blocks 1"]


def test_import_is_all_or_nothing_and_takes_only_asks(tmp_path, capsys):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    bad = write_json(tmp_path / "bad.json", [ask(key="a"), ask(key="b", links=[{"label": "L", "url": "ftp://x"}])])
    assert cli.main(["import", str(bad), "--workspace", str(workspace)]) == 1
    assert "invalid_link" in capsys.readouterr().err
    assert DecisionStore(workspace, cache=None).decisions() == {}
    for op, code in (({"op": "answer", "id": "0" * 16, "revision": 1}, "ui_only"),
                     ({"op": "withdraw", "key": "a"}, "invalid_request")):
        path = write_json(tmp_path / "op.json", [ask(key="a"), op])
        assert cli.main(["import", str(path), "--workspace", str(workspace)]) == 1
        assert code in capsys.readouterr().err
    assert cli.main(["import", str(write_json(tmp_path / "obj.json", {"a": 1})), "--workspace", str(workspace)]) == 1
    assert "invalid_request" in capsys.readouterr().err
    (tmp_path / "broken.json").write_text("[", encoding="utf-8")
    assert cli.main(["import", str(tmp_path / "broken.json"), "--workspace", str(workspace)]) == 1
    assert DecisionStore(workspace, cache=None).decisions() == {}
    assert cli.main(["list", "--workspace", str(workspace)]) == 0
    assert capsys.readouterr().out.strip() == "no open decisions"


def test_the_workspace_is_an_absolute_existing_directory(tmp_path, capsys):
    for value in ("relative/dir", str(tmp_path / "missing")):
        with pytest.raises(SystemExit) as exited:
            cli.main(["list", "--workspace", value])
        assert exited.value.code == 2
    assert "absolute path of an existing directory" in capsys.readouterr().err


def test_the_import_takes_more_than_one_tool_calls_operations(tmp_path, capsys):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    many = write_json(tmp_path / "many.json", [ask(key=f"k{index}") for index in range(60)])
    assert cli.main(["import", str(many), "--workspace", str(workspace)]) == 0
    assert capsys.readouterr().out.strip() == "created 60, revised 0, unchanged 0"
    assert v.IMPORT_MAX_OPS == 1_000 and v.MAX_OPS == 50

"""decision_update and decision_view over the registered workspace: registration, hints, answers
encoded once, the workspace refusals the work-map tools give, and answers kept inline."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

import src.server as server
from src.decisions.store import DecisionStore
from src.engine import config as engine_config
from src.result_size import INLINE_LIMIT, shown_size
from tests.test_workspace_mismatch import assert_mismatch, http_context, repositories  # noqa: F401 (a fixture)

TOOLS = ("decision_update", "decision_view")
ASK = {"op": "ask", "key": "processes.tiers", "title": "Pick the tier model", "question": "Which tiers?",
       "options": [{"key": "two", "label": "Two"}, {"key": "three", "label": "Three"}], "recommended": "two",
       "group": "Processes", "links": [{"label": "Plan", "url": "https://example.com/plan"}]}


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


async def listed():
    return {tool.name: tool for tool in await server.mcp.list_tools()}


@pytest.mark.asyncio
async def test_both_tools_are_registered_with_their_hints():
    tools = await listed()
    update, view = tools["decision_update"].annotations, tools["decision_view"].annotations
    assert (update.readOnlyHint, update.destructiveHint, update.idempotentHint, update.openWorldHint) == (
        False, False, False, False)
    assert (view.readOnlyHint, view.openWorldHint) == (True, False)
    assert set(TOOLS) <= set(server.TOOL_HINTS) and set(TOOLS) <= server.SINGLE_ENCODED_TOOLS
    for name in TOOLS:
        assert tools[name].title and len(tools[name].description) < 1_500, name
        assert "workspace" in tools[name].inputSchema["properties"], name
        assert tools[name].meta is None or "anthropic/maxResultSizeChars" not in tools[name].meta, name


@pytest.mark.asyncio
async def test_the_update_description_tells_agents_when_to_queue_and_how_to_record_a_chat_answer():
    description = " ".join((await listed())["decision_update"].description.split())
    for phrase in ("When a question needs the user's decision and has options or context, put it in the queue",
                   "a recommendation and links, and name it in your chat answer",
                   "Read answers with decision_view",
                   "Record a user's chat answer only with answer_from_chat and their words verbatim",
                   "ui_only", "workspace_mismatch"):
        assert phrase in description, phrase


@pytest.mark.asyncio
async def test_the_tools_ask_read_and_record_a_chat_answer(served):
    applied = json.loads(await server.decision_update(ops=[ASK]))
    decision_id = DecisionStore(served, cache=None).get("processes.tiers").id
    assert applied["status"] == "applied" and applied["workspace"]["root"] == str(served)
    assert applied["results"] == [{"key": "processes.tiers", "id": decision_id, "revision": 1, "status": "open",
                                   "change": "created"}]
    listing = json.loads(await server.decision_view())
    assert listing["mode"] == "list" and listing["total"] == 1 and listing["counts"]["open"] == 1
    assert listing["integrity"] == {"ok": True} and listing["chain_head"]["seq"] == 2
    assert listing["chain_head"]["hash"].startswith("sha256:")
    assert listing["items"][0]["key"] == "processes.tiers" and listing["items"][0]["recommended"] == "two"
    recorded = json.loads(await server.decision_update(ops=[{
        "op": "answer_from_chat", "key": "processes.tiers", "option": "two", "quote": "Two, please.",
        "recorded_by": "session-1", "revision": 1}]))
    assert recorded["results"][0]["status"] == "answered"
    one = json.loads(await server.decision_view(key="processes.tiers"))
    assert one["mode"] == "decision" and one["decision"]["answer"]["by"] == "chat"
    assert one["decision"]["answer"]["quote"] == "Two, please." and len(one["decision"]["history"]) == 2
    assert one["decision"]["visibility"] == "closed" and one["integrity"] == {"ok": True}
    since = json.loads(await server.decision_view(since="2000-01-01"))
    assert [item["answer"]["by"] for item in since["items"]] == ["chat"]
    assert json.loads(await server.decision_view(since="2999-01-01T00:00:00Z"))["total"] == 0
    assert json.loads(await server.decision_view())["total"] == 0  # nothing open any more
    assert json.loads(await server.decision_view(status="all", group="processes"))["total"] == 1
    assert json.loads(await server.decision_view(status="all", group="Other"))["total"] == 0


@pytest.mark.asyncio
async def test_refusals_are_error_payloads_with_a_code(served):
    for ops, code in (([{"op": "answer", "id": "0" * 16, "option": "two", "revision": 1}], "ui_only"),
                      ([{**ASK, "links": [{"label": "L", "url": "http://x"}]}], "invalid_link"),
                      ([{"op": "withdraw", "key": "missing"}], "unknown_decision"),
                      ("not a list", "invalid_request")):
        payload = json.loads(await server.decision_update(ops=ops))
        assert payload["status"] == "error" and payload["code"] == code and payload["error"], code
    assert not (served / "data" / "decisions" / "decisions.jsonl").exists() or not (
        served / "data" / "decisions" / "decisions.jsonl").read_text(encoding="utf-8")
    for call, code in (({"key": "missing"}, "unknown_decision"), ({"status": "pending"}, "invalid_request"),
                       ({"key": "x", "status": "open"}, "invalid_request"),
                       ({"since": "yesterday"}, "invalid_request"),
                       ({"since": "2026-01-01", "status": "open"}, "invalid_request")):
        payload = json.loads(await server.decision_view(**call))
        assert payload["status"] == "error" and payload["code"] == code, call


@pytest.mark.asyncio
async def test_both_answers_reach_the_client_encoded_once(served):
    for name, arguments in (("decision_update", {"ops": [ASK]}), ("decision_view", {}),
                            ("decision_view", {"key": "processes.tiers"})):
        content, structured = await server.mcp.call_tool(name, arguments)
        assert structured == json.loads(content[0].text) and "result" not in structured, name
        assert structured["status"] in ("applied", "ok"), structured


@pytest.mark.asyncio
async def test_the_shared_service_keeps_the_result_wrapper(served, monkeypatch):
    monkeypatch.setenv("AGENTS_TRANSPORT", "http")
    content, structured = await server.mcp.call_tool("decision_view", {})
    assert structured == {"result": content[0].text}


# --- the workspace, as the work-map tools resolve and refuse it ----------------------------------


@pytest.mark.asyncio
async def test_decision_update_refuses_another_workspace_and_writes_nothing(repositories):  # noqa: F811
    registered, other, inside = repositories
    ctx = http_context(registered)
    refused = json.loads(await server.decision_update(ops=[ASK], ctx=ctx, workspace=str(other)))
    assert_mismatch(refused, registered, other)
    assert not (registered / "data" / "decisions").exists() and not (other / "data" / "decisions").exists()
    for named in (str(registered), str(inside), None):
        applied = json.loads(await server.decision_update(ops=[{**ASK, "key": f"k-{len(str(named))}"}], ctx=ctx,
                                                          workspace=named))
        assert applied["status"] == "applied" and applied["workspace"]["root"] == str(registered)
        assert "workspace_note" not in applied


@pytest.mark.asyncio
async def test_decision_view_reads_the_registered_queue_and_notes_another_workspace(repositories):  # noqa: F811
    registered, other, _inside = repositories
    ctx = http_context(registered)
    await server.decision_update(ops=[ASK], ctx=ctx)
    for call in ({"key": "processes.tiers"}, {}):
        viewed = json.loads(await server.decision_view(ctx=ctx, workspace=str(other), **call))
        assert viewed["status"] == "ok" and viewed["workspace"]["root"] == str(registered)
        note = viewed["workspace_note"]
        assert str(other) in note and str(registered) in note and "ignored" in note
    assert not (other / "data").exists()


@pytest.mark.asyncio
async def test_the_two_stores_refuse_an_unresolved_workspace_alike(tmp_path, monkeypatch):
    for name in ("AGENTS_CLIENT_REPO_ROOT", "CLAUDE_PROJECT_DIR", "AGENTS_TRANSPORT"):
        monkeypatch.delenv(name, raising=False)
    engine_config._reset_client_repo_root_cache()

    async def failing(*_args, **_kwargs):
        raise server.WorkspaceError("workspace_required")
    monkeypatch.setattr(server, "resolve_client_context", failing)
    decision = json.loads(await server.decision_update(ops=[ASK]))
    workmap = json.loads(await server.workmap_update(task_id="t", ops=[{"op": "close"}]))
    assert decision["code"] == workmap["code"] == "workspace"
    assert {key for key in decision if key != "error"} == {key for key in workmap if key != "error"}
    engine_config._reset_client_repo_root_cache()


# --- answers stay inline -----------------------------------------------------------------------------


def budget_ok(answer: str) -> bool:
    return shown_size(answer) <= INLINE_LIMIT


@pytest.mark.asyncio
async def test_a_long_listing_is_cut_to_fit_and_counts_what_it_left_out(served):
    store = DecisionStore(served)
    for start in range(0, 100, 50):
        store.apply([{"op": "ask", "key": f"k{index:03d}", "title": '"' * 160, "question": "q",
                      "group": '"' * 80} for index in range(start, start + 50)], origin="agent")
    answer = await server.decision_view(limit=100)
    payload = json.loads(answer)
    assert budget_ok(answer) and payload["total"] == 100
    assert payload["omitted"] > 0 and len(payload["items"]) + payload["omitted"] == 100
    assert [item["key"] for item in payload["items"]] == [f"k{index:03d}" for index in range(len(payload["items"]))]


@pytest.mark.asyncio
async def test_one_long_decision_drops_its_oldest_history_and_comments_then_cuts_texts(served):
    store = DecisionStore(served)
    heavy = {"op": "ask", "key": "heavy", "title": "\\" * 160, "question": "\\" * 4000, "context": "\\" * 4000,
             "options": [{"key": f"o{index}", "label": "\\" * 200, "detail": "\\" * 1000} for index in range(8)],
             "recommendation": "\\" * 1000}
    store.apply([heavy], origin="agent")
    decision_id = store.get("heavy").id
    for revision in range(1, 31):
        store.apply([{"op": "comment", "id": decision_id, "text": f"{revision} " + "c" * 1990,
                      "revision": revision}], origin="ui")
    answer = await server.decision_view(key="heavy")
    payload = json.loads(answer)
    assert budget_ok(answer)
    assert payload["omitted"]["history"] == 31 and payload["omitted"]["comments"] == 30
    assert payload["cut"] and "question" in payload["cut"]
    assert payload["decision"]["question"].endswith("…")
    # With room, the newest comments are the ones kept.
    store.apply([{"op": "ask", "key": "light", "title": "Light", "question": "Q"}], origin="agent")
    light_id = store.get("light").id
    for revision in range(1, 41):
        store.apply([{"op": "comment", "id": light_id, "text": f"{revision} " + "c" * 1990,
                      "revision": revision}], origin="ui")
    light = json.loads(await server.decision_view(key="light"))
    comments = light["decision"]["comments"]
    assert comments and "cut" not in light
    assert [comment["text"] for comment in comments] == [f"{revision} " + "c" * 1990
                                                         for revision in range(41 - len(comments), 41)]
    assert light["omitted"]["history"] > 0 and light["omitted"]["comments"] == 40 - len(comments)


# --- outcomes, reviews and stats ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_tools_record_outcomes_list_reviews_and_count_per_signer(served):
    applied = json.loads(await server.decision_update(ops=[
        {**ASK, "key": "one", "follows_from": ["zero"], "ext": {"0007/x": 1}}, {**ASK, "key": "zero"}]))
    assert applied["status"] == "applied"
    store = DecisionStore(served, cache=None)
    one = store.get("one")
    review = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    store.apply([{"op": "answer", "id": one.id, "option": "two", "revision": 1, "confidence": 75,
                  "review_at": review}], origin="ui")
    recorded = json.loads(await server.decision_update(ops=[{"op": "outcome", "key": "one", "verdict": "better",
                                                             "note": "Seen in CI", "agent": "watcher"}]))
    assert recorded["results"][0]["change"] == "outcome"
    viewed = json.loads(await server.decision_view(key="one"))
    decision = viewed["decision"]
    assert decision["outcomes"][0]["agent"] == "watcher" and decision["follows_from"] == ["zero"]
    assert decision["ext"] == {"0007/x": 1} and decision["visibility"] == "closed"
    assert json.loads(await server.decision_view(key="zero"))["decision"]["led_to"] == ["one"]
    listing = json.loads(await server.decision_view(status="answered"))
    assert listing["items"][0]["answer"]["signer"] is None and listing["items"][0]["outcomes"] == 1
    assert json.loads(await server.decision_view(status="review_due"))["total"] == 0
    stats = json.loads(await server.decision_view(mode="stats"))
    assert stats["mode"] == "stats" and stats["signers"]["unsigned"]["answered"] == 1
    assert stats["integrity"] == {"ok": True} and "chain_head" in stats
    for call in ({"mode": "stats", "status": "open"}, {"mode": "graph"}, {"key": "one", "mode": "stats"}):
        payload = json.loads(await server.decision_view(**call))
        assert payload["status"] == "error" and payload["code"] == "invalid_request", call
    # Agents never open a decision.
    refused_reveal = json.loads(await server.decision_update(ops=[{"op": "reveal", "id": one.id, "revision": 3}]))
    assert refused_reveal["code"] == "ui_only"


@pytest.mark.asyncio
async def test_a_decision_many_follow_from_is_cut_to_fit_and_says_what_it_left_out(served):
    """The first bot review of PR 935 (R52): the fit cut a decision's history, comments, outcomes and texts, but not
    led_to, which names every decision that follows from it, nor ext, which gathers what every ask set, so a decision
    400 others followed from went out over the budget with no word of it. Both are cut now and counted, and a decision
    that still does not fit answers result_too_large instead of a result over the budget."""
    store = DecisionStore(served)
    store.apply([{"op": "ask", "key": "root", "title": "Root", "question": "Q"}], origin="agent")
    long = "x" * 100
    for start in range(0, 400, 50):
        store.apply([{"op": "ask", "key": f"{long}.{index:03d}", "title": "Child", "question": "Q",
                      "follows_from": ["root"]} for index in range(start, start + 50)], origin="agent")
    for start in range(0, 40):
        store.apply([{"op": "ask", "key": "root", "ext": {f"0007/m{start:03d}": "y" * 3900}}], origin="agent")
    answer = await server.decision_view(key="root")
    payload = json.loads(answer)
    assert budget_ok(answer) and payload["status"] == "ok"
    assert payload["omitted"]["led_to"] > 0 and payload["omitted"]["ext"] > 0
    assert len(payload["decision"]["led_to"]) + payload["omitted"]["led_to"] == 400
    assert payload["decision"]["led_to"][0] == f"{long}.000" and payload["decision"]["question"] == "Q"
    shown = len(payload["decision"]["ext"])
    assert sorted(payload["decision"]["ext"]) == [f"0007/m{index:03d}" for index in range(shown)]
    assert shown + payload["omitted"]["ext"] == 40
    small = server._fit_decision({"status": "ok", "decision": {
        "key": "tight", "history": [], "comments": [], "outcomes": [], "led_to": [], "ext": {},
        "title": "", "question": "", "context": "", "recommendation": "", "recommended_by": "", "group": "",
        "options": [], "blocks": [], "links": [], "source": {}, "answer": None,
        "follows_from": ["k" * 120] * 600}})  # a field no cut reaches
    assert small["status"] == "error" and small["code"] == "result_too_large"


# --- the second bot review of PR 935 ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_stats_of_many_signers_keep_within_the_budget_and_count_what_they_left_out(served, monkeypatch):
    """S2 of the second bot review of PR 935: mode stats answered every signer's counts with no budget, and a log holds
    one bucket per signer key, as many as its signer events, which only its size bounds, so a queue answered by many
    keys went out over the inline limit. The buckets of the signers with the most answers are kept now, the others
    counted in omitted, and a bucket that fits is not touched."""
    store = DecisionStore(served)
    store.apply([ASK], origin="agent")
    store.apply([{"op": "answer", "id": store.get(ASK["key"]).id, "option": "two", "revision": 1}], origin="ui")
    small = json.loads(await server.decision_view(mode="stats"))
    assert "omitted" not in small and small["signers"]["unsigned"]["answered"] == 1
    bucket = small["signers"]["unsigned"]
    many = {f"{index:016x}": {**bucket, "answered": index % 7 + 1} for index in range(400)}
    monkeypatch.setattr(server.decisions_fold, "stats", lambda decisions: dict(many))
    answer = await server.decision_view(mode="stats")
    payload = json.loads(answer)
    assert budget_ok(answer) and payload["status"] == "ok" and payload["mode"] == "stats"
    kept = payload["signers"]
    assert kept and len(kept) + payload["omitted"]["signers"] == 400
    assert min(item["answered"] for item in kept.values()) >= max(
        many[name]["answered"] for name in many if name not in kept)  # the most answers first
    assert list(kept) == sorted(kept) and all(kept[name] == many[name] for name in kept)


def tight_decision(comments: int, padding: int) -> dict:
    """A decision whose texts are too short to cut, with ``comments`` comments of a thousand characters and a field no cut
    reaches padded with ``padding`` characters."""
    return {"status": "ok", "mode": "decision", "decision": {
        "key": "tight", "history": [], "outcomes": [], "led_to": [], "ext": {}, "title": "Tight", "question": "Q",
        "context": "", "recommendation": "", "recommended_by": "", "group": "", "options": [], "blocks": [],
        "links": [], "source": {}, "answer": None, "follows_from": ["k" * padding],
        "comments": [{"text": f"{index:04d}" + "c" * 996, "at": "2026-12-09T12:00:00Z", "by": "ui", "signer": None,
                      "signer_enrolled": None} for index in range(comments)]}}


def test_what_a_decision_says_of_its_fit_is_counted_before_it_answers_result_too_large():
    """T10 of the second bot review of PR 935: the comments were fitted to the budget before omitted said how many went,
    so where the comments that fit left less room than that count takes, and no text was long enough to cut, a decision
    answered result_too_large although one comment fewer fit with the count. The count stands in the payload, at its
    largest, while the lists are fitted now: one more comment goes, and the answer fits and says so."""
    size = lambda payload: shown_size(server.to_json(payload))  # noqa: E731
    total = 60
    fitting = next(count for count in range(total, 0, -1) if size(tight_decision(count, 0)) <= server.DECISION_RESULT_BUDGET)
    room = server.DECISION_RESULT_BUDGET - size(tight_decision(fitting, 0))
    padding = room - 3  # what the comments that fit leave: three characters, less than the count of what went
    assert size(tight_decision(fitting, padding)) == server.DECISION_RESULT_BUDGET - 3
    payload = server._fit_decision(tight_decision(total, padding))
    assert payload["status"] == "ok", payload
    assert size(payload) <= server.DECISION_RESULT_BUDGET and "cut" not in payload
    comments = payload["decision"]["comments"]
    assert len(comments) == fitting - 1 and payload["omitted"] == {"comments": total - fitting + 1}
    assert comments == tight_decision(total, padding)["decision"]["comments"][total - fitting + 1:]  # the newest


def test_the_names_of_the_texts_a_decision_cuts_are_counted_while_it_cuts():
    """T10 of the second bot review of PR 935, for cut: the names of the texts cut joined the payload only after the
    cutting, which stopped once the texts fit without them, so a decision with many long texts went on to answer
    result_too_large once the names were added. The names stand in the payload as they grow now, so the cutting goes
    on while they take the room, and the decision fits, naming every text it cut."""
    size = lambda payload: shown_size(server.to_json(payload))  # noqa: E731
    record = tight_decision(0, 0)
    record["decision"]["options"] = [{"key": f"o{index:03d}", "label": "L" * 100, "detail": ""} for index in range(300)]
    padding = server.DECISION_RESULT_BUDGET + 5_000 - size(record)
    record["decision"]["follows_from"] = ["k" * padding]
    assert size(record) == server.DECISION_RESULT_BUDGET + 5_000
    payload = server._fit_decision(record)
    assert payload["status"] == "ok", payload
    assert size(payload) <= server.DECISION_RESULT_BUDGET and "omitted" not in payload
    cut = [f"options[{index}].label" for index, option in enumerate(payload["decision"]["options"])
           if option["label"].endswith("…")]
    assert cut and sorted(cut) == payload["cut"]


# --- the third bot review of PR 935 -------------------------------------------------------------------------------


def test_a_decision_keeps_every_comment_that_fits_beside_the_counts_it_sends():
    """V1 of the third bot review of PR 935: while the lists were fitted, omitted stood in the payload with all five of
    its keys at their largest, although an answer that leaves out only comments names only those, so a comment that
    fit beside the count actually sent went too. Each try is measured with the counts it would send now: every comment
    that fits is kept, and one more still goes where that count takes the room (T10 above)."""
    size = lambda payload: shown_size(server.to_json(payload))  # noqa: E731
    total = 60

    def sent(count: int, padding: int) -> dict:  # the answer with the newest ``count`` comments, as it is sent
        record = tight_decision(total, padding)
        record["decision"]["comments"] = record["decision"]["comments"][total - count:]
        return {**record, "omitted": {"comments": total - count}}

    fitting = next(count for count in range(total, 0, -1) if size(sent(count, 0)) <= server.DECISION_RESULT_BUDGET)
    padding = server.DECISION_RESULT_BUDGET - size(sent(fitting, 0)) - 5  # five to spare beside the count it sends
    assert size(sent(fitting, padding)) == server.DECISION_RESULT_BUDGET - 5
    payload = server._fit_decision(tight_decision(total, padding))
    assert payload["status"] == "ok" and size(payload) <= server.DECISION_RESULT_BUDGET and "cut" not in payload
    assert len(payload["decision"]["comments"]) == fitting and payload["omitted"] == {"comments": total - fitting}
    assert payload["decision"]["comments"] == sent(fitting, padding)["decision"]["comments"]  # the newest are kept


# --- the fourth bot review of PR 935 ------------------------------------------------------------------------------


def test_a_list_that_takes_less_room_than_its_count_stays_while_the_texts_are_cut():
    """W2 of the fourth bot review of PR 935: where a decision did not fit even with a list left out whole, the fitter
    left it out and counted it, although a list of one short key, led_to's x here, takes less room than the count sent
    in its place: the answer grew by ten characters and lost a relationship that fit once its texts were cut. Such a
    list is left out now only where that makes the answer smaller, so x stays, as does an ext member as short, and a
    long key or ext member still goes, counted."""
    size = lambda payload: shown_size(server.to_json(payload))  # noqa: E731

    def heavy(led_to: list, ext: dict, history: int) -> dict:
        record = tight_decision(0, 0)
        record["decision"].update(led_to=led_to, ext=ext, question="Q" * 60_000,
                                  history=[{"at": "2026-12-09T12:00:00Z", "kind": "ask", "by": "agent"}] * history)
        return record

    payload = server._fit_decision(heavy(["x"], {}, 1))
    assert payload["status"] == "ok" and size(payload) <= server.DECISION_RESULT_BUDGET
    assert payload["decision"]["led_to"] == ["x"] and payload["omitted"] == {"history": 1}
    assert payload["cut"] == ["question"]
    payload = server._fit_decision(heavy([], {"0001/a": 1}, 0))
    assert payload["status"] == "ok" and payload["decision"]["ext"] == {"0001/a": 1} and "omitted" not in payload
    payload = server._fit_decision(heavy(["k" * 120], {}, 1))  # leaving it out takes less room: it goes, counted
    assert payload["status"] == "ok" and payload["decision"]["led_to"] == []
    assert payload["omitted"] == {"history": 1, "led_to": 1}
    payload = server._fit_decision(heavy([], {"0001/m": "v" * 200}, 0))
    assert payload["status"] == "ok" and payload["decision"]["ext"] == {} and payload["omitted"] == {"ext": 1}

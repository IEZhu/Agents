"""The Decisions tab's routes: registered workspaces' decision queues behind the UI session and the
page header, the user's answers as the page's mutations, and no path in any answer. A test daemon; no
model and no network."""
from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import pytest
import pytest_asyncio

from src.daemon.app import create_app
from src.daemon.decisions_ui import shown_directory
from src.daemon.workspaces import WorkspaceRegistry, directory_mark
from src.decisions import store as store_module
from src.decisions import validation as v
from src.decisions.store import DecisionStore
from src.workmap.store import WorkmapStore

TOKEN = "d" * 48
UI = {"X-Agents-UI": "1", "Origin": "http://127.0.0.1:8765"}
NOW_KEY, SOON_KEY, PLAIN_KEY = "release.port", "processes.tiers", "docs.style"


def ask(key, **fields):
    return {"op": "ask", "key": key, "title": f"Decide {key}", "question": "Which one?\nPick.",
            "options": [{"key": "a", "label": "A"}, {"key": "b", "label": "B", "detail": "More"}],
            "recommended": "a", "group": "Processes", **fields}


def seed(project):
    DecisionStore(project).apply([
        ask(SOON_KEY, blocks=["IEZhu/Agents#899"], links=[{"label": "Plan", "url": "https://example.com/plan"}]),
        ask(NOW_KEY, priority="now", group="Release"),
        ask(PLAIN_KEY, options=[], recommended=None, group=""),
        ask("old.one"), {"op": "withdraw", "key": "old.one", "reason": "Not needed"}], origin="agent")


def attention_map(root):
    """A work map whose one stage needs attention: five invalid submissions of its contract."""
    store = WorkmapStore(root)
    store.apply("task-1", [{"op": "add_node", "id": "stage", "title": "Build"}])
    store.record_prepared("task-1", "stage", contract_revision="c" * 64, attempt_id="1", complexity=None)
    for _ in range(5):
        store.record_invalid("task-1", "stage", contract_revision="c" * 64, codes=["separator_required"])


@pytest_asyncio.fixture
async def daemon(tmp_path):
    project, other, empty = (tmp_path / name for name in ("project", "other", "empty"))
    for path in (project, other, empty):
        path.mkdir()
    seed(project)
    DecisionStore(other).apply([ask("other.question", priority="later")], origin="agent")
    attention_map(project)
    registry = WorkspaceRegistry(tmp_path / "service")
    ids = {name: registry.register(path) for name, path in
           (("project", project), ("other", other), ("empty", empty))}

    def runtime(port):
        from mcp.server.fastmcp import FastMCP
        return FastMCP("test", stateless_http=True, json_response=True), None

    app = create_app(registry.directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        for _ in range(100):
            if app.state.service.state != "starting":
                break
            await asyncio.sleep(.01)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://127.0.0.1:8765") as http:
            yield http, ids, project, tmp_path


async def login(http) -> None:
    code = (await http.post("/admin/ui/code", headers={"Authorization": "Bearer " + TOKEN})).json()["code"]
    assert (await http.post("/ui/api/session", json={"code": code}, headers=UI)).status_code == 200


def service_of(http):
    return http._transport.app.state.service


def uid(project, key):
    """A decision's id: random, made at its first ask, so read from the store."""
    return DecisionStore(project, cache=None).get(key).id


def drawn(project):
    """The directory the listing names for the workspace's entry (a digest of its mark), which an action of the page
    names back."""
    return shown_directory(directory_mark(project))


def card_of(listed, workspace, key):
    entry = next(item for item in listed["workspaces"] if item["workspace"] == workspace)
    return next(item for item in entry["decisions"] if item["key"] == key)


async def listing(http, status=None):
    path = "/ui/api/decisions/list" + (f"?status={status}" if status else "")
    response = await http.get(path, headers=UI)
    assert response.status_code == 200, response.text
    return response.json()


# --- access ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_reads_need_a_session_and_the_page_header_and_are_not_activity(daemon):
    http, ids, project, _ = daemon
    reads = ["/ui/api/decisions/list", f"/ui/api/decisions/one?workspace={ids['project']}&id={uid(project, SOON_KEY)}"]
    for path in reads:
        assert (await http.get(path, headers=UI)).json() == {"error": "session_required"}
    await login(http)
    service = service_of(http)
    for path in reads:
        # Without the header another origin could read the queues with the cookie.
        assert (await http.get(path)).status_code == 403
        assert (await http.get(path, headers={"X-Agents-UI": "1", "Origin": "http://evil.test"})).status_code == 403
        service.last_activity = 0.0
        assert (await http.get(path, headers=UI)).status_code == 200, path
        assert service.last_activity == 0.0  # the page's polls never hold back an update


@pytest.mark.asyncio
async def test_the_writes_need_the_origin_and_the_header_and_count_as_activity(daemon):
    http, ids, project, _ = daemon
    body = {"workspace": ids["project"], "id": uid(project, SOON_KEY), "action": "comment", "text": "Hm",
            "revision": 1, "directory": drawn(project)}
    before = (project / "data" / "decisions" / "decisions.jsonl").read_bytes()
    # The checks of every mutation come before the session: a cross-site form never reaches it.
    for headers in ({}, {"Origin": "http://127.0.0.1:8765"}, {"X-Agents-UI": "1"},
                    {"X-Agents-UI": "1", "Origin": "http://evil.test"}):
        for path in ("/ui/api/decisions/act", "/ui/api/decisions/batch"):
            assert (await http.post(path, json=body, headers=headers)).json() == {"error": "origin_not_allowed"}
    assert (await http.post("/ui/api/decisions/act", json=body, headers=UI)).json() == {"error": "session_required"}
    await login(http)
    for headers in ({"X-Agents-UI": "1"}, {"Origin": "http://localhost:8765", "X-Agents-UI": "0"}):
        assert (await http.post("/ui/api/decisions/act", json=body, headers=headers)).status_code == 403
    assert (project / "data" / "decisions" / "decisions.jsonl").read_bytes() == before
    service = service_of(http)
    service.last_activity = 0.0
    response = await http.post("/ui/api/decisions/act", json=body, headers=UI)
    assert response.status_code == 200 and service.last_activity > 0.0  # an answer is activity


@pytest.mark.asyncio
async def test_wrong_methods_and_unknown_routes_are_refused(daemon):
    http, _, _, _ = daemon
    await login(http)
    for path in ("/ui/api/decisions/list", "/ui/api/decisions/one"):
        response = await http.post(path, json={}, headers=UI)
        assert response.status_code == 405 and response.headers["allow"] == "GET"
    for path in ("/ui/api/decisions/act", "/ui/api/decisions/batch"):
        response = await http.get(path, headers=UI)
        assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert (await http.get("/ui/api/decisions/nope", headers=UI)).status_code == 404


# --- reads -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_list_shows_each_workspaces_queue_with_counts_groups_and_the_strip(daemon):
    http, ids, project, _ = daemon
    await login(http)
    listed = await listing(http)
    assert listed["status"] == "open"
    # Each registered workspace with a queue, by name; the empty one is left out.
    assert [(item["workspace"], item["name"]) for item in listed["workspaces"]] == [
        (ids["other"], "other"), (ids["project"], "project")]
    mine = next(item for item in listed["workspaces"] if item["workspace"] == ids["project"])
    # Priority now first, then the decisions that block something, then the oldest; no withdrawn one.
    assert [item["key"] for item in mine["decisions"]] == [NOW_KEY, SOON_KEY, PLAIN_KEY]
    assert mine["counts"] == {"open": 3, "answered": 0, "deferred": 0, "withdrawn": 1, "due": 0, "now": 1,
                              "blocking": 1, "review_due": 0, "closed": 4, "opened": 0}
    assert mine["groups"] == {"Release": 1, "Processes": 1, "": 1} and mine["total"] == 4 and mine["omitted"] == 0
    card = card_of(listed, ids["project"], SOON_KEY)
    assert card["question"] == "Which one?\nPick." and card["options"][1]["detail"] == "More"
    assert card["recommended"] == "a" and card["links"] == [{"label": "Plan", "url": "https://example.com/plan"}]
    # The card carries its history, each entry with its own text, and the digest of its entries.
    assert card["revision"] == 1 and [entry["kind"] for entry in card["history"]] == ["ask"]
    assert card["history"][0]["fields"]["question"] == "Which one?\nPick." and card["entries_hash"].startswith("sha256:")
    # The Also waiting strip: counts of work-map nodes that need attention, per workspace.
    assert listed["waiting"] == [{"workspace": ids["project"], "name": "project", "nodes": 1, "maps": 1}]
    withdrawn = await listing(http, "withdrawn")
    assert [item["key"] for entry in withdrawn["workspaces"] for item in entry["decisions"]] == ["old.one"]
    everything = await listing(http, "all")
    assert sum(len(entry["decisions"]) for entry in everything["workspaces"]) == 5
    response = await http.get("/ui/api/decisions/list?status=pending", headers=UI)
    assert response.status_code == 400 and response.json()["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_one_returns_the_whole_record_with_its_history(daemon):
    http, ids, project, _ = daemon
    await login(http)
    response = await http.get(f"/ui/api/decisions/one?workspace={ids['project']}&id={uid(project, 'old.one')}",
                              headers=UI)
    record = response.json()
    assert response.status_code == 200 and record["workspace"] == ids["project"] and record["name"] == "project"
    assert [entry["kind"] for entry in record["decision"]["history"]] == ["ask", "withdraw"]
    assert record["decision"]["history"][1]["reason"] == "Not needed"
    for query, status, code in ((f"workspace={ids['project']}&id={'0' * 32}", 404, "unknown_decision"),
                                (f"workspace={ids['project']}&id=nothex", 400, "invalid_request"),
                                (f"workspace={ids['project']}&id={'0' * 16}", 400, "invalid_request"),
                                (f"workspace=not-registered&id={'0' * 32}", 400, "workspace_invalid"),
                                (f"id={'0' * 32}", 400, "workspace_required")):
        response = await http.get(f"/ui/api/decisions/one?{query}", headers=UI)
        assert (response.status_code, response.json()["code"]) == (status, code), query


# --- the user's actions ----------------------------------------------------------------------------------


async def act(http, **body):
    return await http.post("/ui/api/decisions/act", json=body, headers=UI)


@pytest.mark.asyncio
async def test_the_user_answers_defers_comments_and_reopens(daemon):
    http, ids, project, _ = daemon
    await login(http)
    ws, decision_id, directory = ids["project"], uid(project, SOON_KEY), drawn(project)
    response = await act(http, workspace=ws, directory=directory, id=decision_id, action="answer", option="b",
                         text="B, with care", revision=1)
    applied = response.json()
    assert response.status_code == 200 and applied["result"]["status"] == "answered"
    assert applied["decision"]["answer"] | {"at": None} == {"option": "b", "text": "B, with care", "by": "ui",
                                                            "at": None, "signer": None, "signer_enrolled": False,
                                                            "followed_recommendation": False}
    assert (await act(http, workspace=ws, directory=directory, id=decision_id, action="reopen",
                      revision=2)).status_code == 200
    until = v.iso(time.time() + 3 * 24 * 3600)
    deferred = (await act(http, workspace=ws, directory=directory, id=decision_id, action="defer", until=until,
                          revision=3)).json()
    assert deferred["decision"]["status"] == "deferred" and deferred["decision"]["deferred_until"] == until
    commented = (await act(http, workspace=ws, directory=directory, id=decision_id, action="comment", text="Later",
                           revision=4)).json()
    assert [item["text"] for item in commented["decision"]["comments"]] == ["Later"]
    assert card_of(await listing(http, "deferred"), ws, SOON_KEY)["revision"] == 5
    # The page sends only the user's actions, and only their own fields.
    for body, code in (({"action": "ask", "revision": 5}, "invalid_request"),
                       ({"action": "answer", "option": "a", "quote": "x", "revision": 5}, "invalid_request"),
                       ({"action": "answer_from_chat", "option": "a", "revision": 5}, "invalid_request"),
                       ({"action": "answer", "option": "zzz", "revision": 5}, "unknown_option"),
                       ({"action": "answer", "option": "a"}, "invalid_request")):
        response = await act(http, workspace=ws, directory=directory, id=decision_id, **body)
        assert (response.status_code, response.json()["code"]) == (400, code), body


@pytest.mark.asyncio
async def test_a_stale_revision_answers_409_and_changes_nothing(daemon):
    http, ids, project, _ = daemon
    await login(http)
    ws, decision_id = ids["project"], uid(project, NOW_KEY)
    DecisionStore(project).apply([{"op": "answer_from_chat", "key": NOW_KEY, "option": "a", "quote": "A",
                                   "recorded_by": "session"}], origin="agent")  # answered meanwhile in the chat
    before = (project / "data" / "decisions" / "decisions.jsonl").read_bytes()
    response = await act(http, workspace=ws, directory=drawn(project), id=decision_id, action="answer", option="b",
                         revision=1)
    assert response.status_code == 409 and response.json()["code"] == "stale_revision"
    assert (project / "data" / "decisions" / "decisions.jsonl").read_bytes() == before
    one = (await http.get(f"/ui/api/decisions/one?workspace={ws}&id={decision_id}", headers=UI)).json()
    assert one["decision"]["answer"]["by"] == "chat" and one["decision"]["answer"]["quote"] == "A"


@pytest.mark.asyncio
async def test_accepting_the_recommendations_answers_all_or_none(daemon):
    http, ids, project, _ = daemon
    await login(http)
    ws = ids["project"]
    soon, now, plain = (uid(project, key) for key in (SOON_KEY, NOW_KEY, PLAIN_KEY))
    before = (project / "data" / "decisions" / "decisions.jsonl").read_bytes()
    for items, status, code in (([{"id": soon, "revision": 1}, {"id": plain, "revision": 1}], 400, "invalid_transition"),
                                ([{"id": soon, "revision": 1}, {"id": now, "revision": 7}], 409, "stale_revision"),
                                ([], 400, "invalid_request"), ([{"id": soon}], 400, "invalid_request")):
        response = await http.post("/ui/api/decisions/batch", headers=UI,
                                   json={"workspace": ws, "action": "accept_recommended", "items": items,
                                         "directory": drawn(project)})
        assert (response.status_code, response.json()["code"]) == (status, code), items
    assert (project / "data" / "decisions" / "decisions.jsonl").read_bytes() == before
    response = await http.post("/ui/api/decisions/batch", headers=UI, json={
        "workspace": ws, "action": "accept_recommended", "directory": drawn(project),
        "items": [{"id": soon, "revision": 1}, {"id": now, "revision": 1}]})
    assert response.status_code == 200
    assert [(item["key"], item["status"]) for item in response.json()["results"]] == [
        (SOON_KEY, "answered"), (NOW_KEY, "answered")]
    answered = await listing(http, "answered")
    assert {item["key"]: item["answer"]["option"] for entry in answered["workspaces"] for item in entry["decisions"]} == {
        SOON_KEY: "a", NOW_KEY: "a"}
    events = (project / "data" / "decisions" / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-2:]
    assert len({json.loads(line)["header"]["batch"] for line in events}) == 1


def strings_of(value) -> list[str]:
    """Every string a decoded JSON answer holds, the names of its members too."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for name, item in value.items() for text in (name, *strings_of(item))]
    if isinstance(value, list):
        return [text for item in value for text in strings_of(item)]
    return []


def assert_no_path(answers, tmp_path) -> None:
    """No string of any answer names the test's directory or the store's, as the platform writes the path or with
    forward slashes: a Windows path stands in a JSON text with its backslashes escaped, so the decoded strings are
    what is held to it."""
    for response in answers:
        for text in strings_of(response.json()):
            for path in (str(tmp_path), tmp_path.as_posix(), "/data/decisions", "\\data\\decisions"):
                assert path not in text, text[:300]


@pytest.mark.asyncio
async def test_no_answer_names_a_path(daemon, monkeypatch):
    http, ids, project, tmp_path = daemon
    await login(http)
    ws = ids["project"]
    answers = [await http.get(path, headers=UI) for path in (
        "/ui/api/decisions/list?status=all", f"/ui/api/decisions/one?workspace={ws}&id={uid(project, SOON_KEY)}")]
    # A full queue: the store's own message names its file, the route's does not.
    with monkeypatch.context() as patched:  # takes back this patch alone, never the test's service directory
        patched.setattr(store_module, "MAX_STORE_BYTES",
                        (project / "data" / "decisions" / "decisions.jsonl").stat().st_size + 10)
        full = await act(http, workspace=ws, directory=drawn(project), id=uid(project, SOON_KEY), action="comment",
                         text="x" * 500, revision=1)
    assert full.status_code == 507 and full.json()["code"] == "store_full"
    answers.append(full)
    assert_no_path(answers, tmp_path)


@pytest.mark.asyncio
async def test_an_unsafe_store_answers_without_a_path(daemon):
    """A store the safe-file helpers refuse, its directory replaced by a link: the write and the listing say so and
    name no path. A Windows account without the privilege to make a link skips it."""
    http, ids, project, tmp_path = daemon
    await login(http)
    ws = ids["project"]
    soon = uid(project, SOON_KEY)
    directory = project / "data" / "decisions"
    directory.rename(project / "data" / "moved")
    try:
        directory.symlink_to(project / "data" / "moved", target_is_directory=True)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege is unavailable")
        raise
    refused = await act(http, workspace=ws, directory=drawn(project), id=soon, action="comment", text="x", revision=1)
    assert refused.status_code == 500 and refused.json()["code"] == "unsafe_store"
    listed = await http.get("/ui/api/decisions/list", headers=UI)
    entry = next(item for item in listed.json()["workspaces"] if item["workspace"] == ws)
    assert entry["unreadable"] is True
    assert_no_path([refused, listed], tmp_path)


@pytest.mark.asyncio
async def test_a_held_lock_never_holds_the_listing_back_and_a_write_gives_up_with_store_busy(daemon, monkeypatch):
    """Another process holds one log's lock: the writes to it wait at most their limit on the routes' write
    threads and answer store_busy, and the listing, on threads of its own, answers meanwhile (N13)."""
    fcntl = pytest.importorskip("fcntl")
    http, ids, project, _ = daemon
    await login(http)
    monkeypatch.setattr(store_module, "LOCK_SECONDS", 1.5)
    card = card_of(await listing(http), ids["project"], PLAIN_KEY)
    body = {"workspace": ids["project"], "id": card["id"], "action": "comment", "text": "x", "revision": card["revision"],
            "content_hash": card["content_hash"], "entries_hash": card["entries_hash"], "directory": drawn(project)}
    with open(project / "data" / "decisions" / "decisions.jsonl", "rb") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        writes = [asyncio.create_task(http.post("/ui/api/decisions/act", json=body, headers=UI)) for _ in range(2)]
        await asyncio.sleep(0.3)  # both write threads now wait for the lock
        started = time.monotonic()
        listed = await listing(http)
        waited = time.monotonic() - started
        answers = await asyncio.gather(*writes)
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    assert waited < 1.0 and {entry["workspace"] for entry in listed["workspaces"]} >= {ids["project"], ids["other"]}
    assert [(answer.status_code, answer.json()["code"]) for answer in answers] == [(503, "store_busy")] * 2


@pytest.mark.asyncio
async def test_a_body_nested_too_deep_is_the_same_typed_refusal_as_any_other(daemon):
    """The first bot review of PR 935 (R37): the body's size was bounded, its nesting was not, so 1,200 nested arrays
    within 64 KiB made the parser raise RecursionError past the route's refusals. The nesting is counted before the
    body is parsed now, and a body deeper than a line of the log may go is refused with invalid_request."""
    http, ids, project, _ = daemon
    await login(http)
    body = '{"workspace": "%s", "action": "comment", "text": %s1%s}' % (ids["project"], "[" * 1200, "]" * 1200)
    response = await http.post("/ui/api/decisions/act", content=body.encode("utf-8"),
                               headers={**UI, "Content-Type": "application/json"})
    assert response.status_code == 400 and response.json()["code"] == "invalid_request"
    assert "nests deeper than 32 levels" in response.json()["error"]
    shallow = '{"workspace": "%s", "action": "comment", "text": %s1%s}' % (ids["project"], "[" * 30, "]" * 30)
    response = await http.post("/ui/api/decisions/act", content=shallow.encode("utf-8"),
                               headers={**UI, "Content-Type": "application/json"})
    assert response.status_code == 400 and response.json()["code"] == "invalid_request"  # read, then refused as a field


@pytest.mark.asyncio
async def test_an_action_that_is_not_a_string_is_refused_as_an_unknown_one_is(daemon):
    """The first bot review of PR 935 (R38): an action sent as an array reached a lookup in the table of actions,
    which raised TypeError past the route's refusals. It is refused with invalid_request now, as an unknown name is."""
    http, ids, project, _ = daemon
    await login(http)
    for action in (["answer"], {"answer": 1}, 7, None, "nonsense"):
        response = await act(http, workspace=ids["project"], directory=drawn(project), id=uid(project, SOON_KEY),
                             action=action, revision=1)
        assert response.status_code == 400 and response.json()["code"] == "invalid_request", action
        assert response.json()["error"].startswith("invalid_request: action is one of answer"), action


@pytest.mark.asyncio
async def test_a_write_whose_request_was_cancelled_is_counted_until_its_thread_is_done(daemon, monkeypatch):
    """The first bot review of PR 935 (R36): a write ran on the routes' own threads and was counted in the daemon's
    work in flight only while its request waited for it; a request cancelled at shutdown left the write running and
    the drain, which waits for that count, finished without it. The write is counted until its thread is done now."""
    import threading
    http, ids, project, _ = daemon
    await login(http)
    service = service_of(http)
    started, go = threading.Event(), threading.Event()
    real = DecisionStore.apply

    def slow(self, ops, **named):
        started.set()
        go.wait(10)
        return real(self, ops, **named)

    monkeypatch.setattr(DecisionStore, "apply", slow)
    request = asyncio.create_task(act(http, workspace=ids["project"], directory=drawn(project),
                                      id=uid(project, SOON_KEY), action="comment",
                                      text="written after its request was gone", revision=1))
    for _ in range(500):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    await asyncio.sleep(0.05)
    assert service.inflight == 1  # the request is gone, its write still runs and is counted
    go.set()
    for _ in range(500):
        if service.inflight == 0:
            break
        await asyncio.sleep(0.01)
    assert service.inflight == 0
    assert DecisionStore(project, cache=None).get(SOON_KEY).comments[-1]["text"] == "written after its request was gone"

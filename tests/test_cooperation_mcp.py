"""Real MCP/HTTP boundaries and isolated journals; no embedding, live state or model."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
import sys
import threading

import httpx
import jsonschema
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

import src.server as server
from src.cooperation.identity import UNKNOWN_REPOSITORY
from src.cooperation.models import PROTOCOL
from src.daemon.app import MAX_INFLIGHT, MAX_RENEWALS, create_app
from tests.test_cooperation_identity import checkouts
from tests.test_cooperation_mailbox import RECENCY
from tests.service_ready import service_ready


TOKEN = "x" * 48
NAMES = ("cooperation_register", "cooperation_read", "cooperation_apply",
         "cooperation_send", "cooperation_receive", "cooperation_ack",
         "cooperation_request_status", "cooperation_request_update", "cooperation_wait")


def registration(checkout):
    return {"protocol": PROTOCOL, "checkout_path": str(checkout), "root_task_id": "root", "task_id": "task",
            "attempt_id": "1", "scope": [{"resource_type": "physical_file", "resource_key": "file.py",
                                            "access": "write"}]}


def runtime(port):
    mcp = server._WorkerInputMCP("cooperation-test", host="127.0.0.1", port=port,
                                stateless_http=True, json_response=True)
    for name in NAMES:
        mcp.tool(**server.TOOL_HINTS[name])(getattr(server, name))
    mcp.resource("agents-core://cooperation/schema", mime_type="application/json")(server.cooperation_schema)
    return mcp, None


@pytest.fixture
def coordinator(monkeypatch):
    monkeypatch.delenv("AGENTS_COOPERATION_RETENTION_DAYS", raising=False)
    class Coordinator:
        instances = []

        def __init__(self, directory, *, retention_days=30):
            self.directory = directory
            self.retention_days = retention_days
            self.started = self.closed = 0
            self.calls = []
            self.leases = []
            self.renewals = []
            self.renewal_hook = None
            self.renewal = {"protocol": PROTOCOL, "status": "ok", "renewed": 1, "renew_after": 40, "renew_for": 120,
                            "live_for": 120}
            self.instances.append(self)

        def start(self):
            self.directory.mkdir(parents=True)
            self.started += 1

        def close(self):
            self.closed += 1

        def register(self, request, identity, *, lease=None):
            self.calls.append((request, identity))
            self.leases.append(("register", lease))
            return {"protocol": PROTOCOL, "status": "ok", "participant_id": "actor",
                    "repository_id": identity.repository_id, "workspace_id": identity.workspace_id,
                    "checkout_id": identity.checkout_id, "generation": 1, "service_epoch": 1,
                    "capability": "private-test-capability", "revision": 1,
                    "communication_mode": request.communication_mode, "guidance": "Test response."}

        def read(self, request, identity):
            self.calls.append((request, identity))
            return {"protocol": PROTOCOL, "status": "ok", "repository_id": identity.repository_id,
                    "revision": 1, "service_epoch": 1, "minimum_cursor": 0, "snapshot_cursor": 0, "snapshot_time": 1000.0,
                    "next_cursor": 0, "has_more_events": False, "participants": [], "agreements": [],
                    "snapshot_counts": {"participants": 0, "agreements": 0}, "snapshot_truncated": False,
                    "claims": [], "artifacts": [], "dependencies": [], "ready": [], "events": [],
                    "limitations": "Test response."}

        def apply(self, request, identity, *, lease=None):
            self.calls.append((request, identity))
            self.leases.append(("apply", lease))
            event = {"protocol": PROTOCOL, "event_id": "event", "operation_id": request.operation_id,
                     "repository_id": identity.repository_id, "revision": 2, "actor_id": request.participant_id,
                     "subject_id": None, "task_id": "task", "attempt_id": "1", "generation": 1,
                     "kind": "heartbeat", "agreement_id": None, "proposal_revision": None, "reply_to": None,
                     "created_at": 1.0, "payload": request.action.model_dump(mode="json")}
            return {"protocol": PROTOCOL, "status": "ok", "revision": 2, "generation": 1,
                    "service_epoch": 1, "event": event, "cursor": 1, "checkpoint_required": []}

        def renew_lease(self, lease):
            self.renewals.append(lease)
            if self.renewal_hook is not None:
                self.renewal_hook()
            if isinstance(self.renewal, Exception):
                raise self.renewal
            return self.renewal

    monkeypatch.setitem(sys.modules, "src.cooperation.service", SimpleNamespace(CooperationService=Coordinator))
    return Coordinator


async def ready(app):
    await service_ready(app.state.service)
    assert app.state.service.state == "ready"


def renewals_in_io_pending(service):
    """``io_pending`` less every queue but the renewals' own, read while those stood still.

    Other work counts in io_pending too and may still be pending when a test reads it, user
    sync's first engine calls and the diagnostics pass among it: one such item made an exact
    total one higher on a Windows runner."""
    def others():
        return service.io.inflight, service.user_sync.pending, service.artifacts.pending
    for _ in range(100):
        before = others()
        pending = service.health()["io_pending"]
        if others() == before:
            return pending - sum(before)
    raise AssertionError("the daemon's other queues kept moving")


async def call(http, name, arguments, workspace_id=None, lease=None):
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream"}
    if workspace_id is not None:
        headers["X-Agents-Workspace"] = workspace_id
    if lease is not None:
        headers["X-Agents-Lease"] = lease
    answer = await http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1,
                            "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    assert answer.status_code == 200
    payload = answer.json()["result"]
    assert not payload.get("isError"), payload
    return json.loads(payload["content"][0]["text"])


@pytest.mark.asyncio
async def test_one_schema_at_a_time_closes_over_its_references():
    """#791 review: the template resource was measured by hand and tested by nothing.

    Every reference a narrowed document carries has to resolve inside it, the twelve
    action models among them, since ApplyRequest reaches them through a discriminator
    mapping and not through a property.
    """
    from src.cooperation.models import ACTION_MODELS
    from tests.test_cooperation_models import _schema_refs

    whole = json.loads("".join(
        block.content for block in await server.mcp.read_resource("agents-core://cooperation/schema")))
    for name in ("RegisterRequest", "ApplyRequest", "Heartbeat", "ReadResponse"):
        contents = list(await server.mcp.read_resource(f"agents-core://cooperation/schema/{name}"))
        assert contents[0].mime_type == "application/json"
        document = json.loads(contents[0].content)
        assert document["protocol"] == whole["protocol"]
        assert name in document["schemas"]
        assert set(document["schemas"]) <= set(whole["schemas"])
        for key, schema in document["schemas"].items():
            assert schema == whole["schemas"][key], key
        for ref in _schema_refs(document["schemas"]):
            assert ref.removeprefix("#/schemas/") in document["schemas"], (name, ref)
        assert len(document["schemas"]) < len(whole["schemas"])
    actions = json.loads("".join(block.content for block in await server.mcp.read_resource(
        "agents-core://cooperation/schema/ApplyRequest")))["schemas"]
    assert {model.__name__ for model in ACTION_MODELS} <= set(actions)
    with pytest.raises(Exception) as unknown:
        await server.mcp.read_resource("agents-core://cooperation/schema/NoSuchModel")
    assert "NoSuchModel" in str(unknown.value)


@pytest.mark.asyncio
async def test_apply_description_states_the_retry_contract():
    """#797: a refused call is resent after a fresh read, with that read's revision, and may reuse its operation_id."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    description = tools["cooperation_apply"].inputSchema["properties"]["request"]["description"]
    for phrase in ("Resend a call that got no answer unchanged, operation_id and body alike",
                   "A stale_revision refusal writes nothing, stores no receipt and refreshes no liveness",
                   "read again, check the action against the read",
                   "resend it with the read's revision, never the refusal's revision or a guessed one",
                   "the same operation_id may be reused"):
        assert phrase in description, description


@pytest.mark.asyncio
async def test_request_descriptions_say_where_repository_and_recipient_ids_come_from():
    """#633: two sessions read an empty roster as a missing channel; the arguments say where IDs come from."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    request = {name: tools[name].inputSchema["properties"]["request"]["description"]
               for name in ("cooperation_register", "cooperation_read", "cooperation_send")}
    assert "repository_ and a hash, never owner/name" in request["cooperation_register"]
    assert ("the participant_id of one that is not cancelled (a suspect one still receives mail) "
            "is the recipient_id cooperation_send takes; the roster locates candidates, "
            "and cooperation_send says how to confirm the one meant") in request["cooperation_register"]
    for name in ("cooperation_read", "cooperation_send"):
        assert "repository_id (the one cooperation_register returned, never owner/name)" in request[name]
    for phrase in ("that cooperation_read lists and that is not cancelled, a suspect one included",
                   "follow next_snapshot_offset until it is null",
                   "task_ids narrows the roster to the peer's task but does not replace that paging",
                   "a session that has not registered is not listed, which says nothing about the channel",
                   "suspect can also mean an ended session",
                   "a task's newer attempt can have ended while an older one works",
                   "any registered session chooses its own task_id, so task_id, status and registration order only locate candidates",
                   "confirm the intended participant_id from a coordinator record that names that execution",
                   "a claim it holds or a quota observation it published",
                   "without such evidence ask the parent or owner rather than guess",
                   "send kind request with expires_at"):
        assert phrase in request["cooperation_send"], request["cooperation_send"]
    # A task_ids filter still pages, so it is never offered as a way around paging.
    assert "or filter by task_ids" not in request["cooperation_send"]
    # Neither status nor registration order identifies a peer, so recency is never offered as the choice.
    for recency in RECENCY:
        for name in ("cooperation_register", "cooperation_send"):
            assert recency not in request[name], (name, recency)


@pytest.mark.asyncio
async def test_tool_schemas_and_stdio_unavailability(checkouts):
    main, _, _ = checkouts
    schemas = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in NAMES:
        tool = schemas[name]
        assert tool.inputSchema["properties"]["request"]["type"] == "object"
        assert tool.inputSchema["properties"]["workspace"]["type"] == "string"
        assert tool.outputSchema["type"] == "object"
        # The closed schema is not listed; the listing says where it is (#787).
        assert f"agents-core://cooperation/schema/{server.SCHEMA_IN_RESOURCE_TOOLS[name]}" in (
            tool.outputSchema["description"])
        assert tool.annotations.openWorldHint is False
    content, structured = await server.mcp.call_tool("cooperation_register", {"request": registration(main)})
    assert json.loads(content[0].text) == structured
    assert structured["error"] == "store_unavailable"
    jsonschema.validate(structured, schemas["cooperation_register"].outputSchema)
    resources = {str(item.uri): item for item in await server.mcp.list_resources()}
    assert resources["agents-core://cooperation/schema"].mimeType == "application/json"
    contents = list(await server.mcp.read_resource("agents-core://cooperation/schema"))
    schemas = json.loads(contents[0].content)
    assert schemas["protocol"] == PROTOCOL
    assert {"RegisterRequest", "ReadRequest", "ApplyRequest", "RegisterResponse", "ReadResponse",
            "ApplyResponse", "Recover", "SendRequest", "ReceiveRequest", "AckRequest", "Message",
            "SendResponse", "ReceiveResponse", "AckResponse"} <= set(schemas["schemas"])


@pytest.mark.asyncio
async def test_http_retains_external_access_and_single_lifecycle(checkouts, coordinator, monkeypatch):
    main, external, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    monkeypatch.setenv("AGENTS_COOPERATION_RETENTION_DAYS", "45")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            response = await http.post("/workspaces", headers={"Authorization": "Bearer " + TOKEN},
                                       json={"path": str(external), "roots": [external.as_uri()]})
            assert response.status_code == 200, response.text
            access = response.json()
            assert access["root"] == str(main)
            identity = access["workspace_id"]
            assert app.state.service.registry.cooperation_roots(identity) == (external,)
            registered = await call(http, "cooperation_register", {"request": registration(external)}, identity)
            assert registered["status"] == "ok"
            assert coordinator.instances[0].calls[0][1].checkout_path == str(external)
            read = {"protocol": PROTOCOL, "repository_id": registered["repository_id"]}
            assert (await call(http, "cooperation_read", {"request": read, "workspace": str(external)}, identity))["status"] == "ok"
            apply = {**read, "participant_id": "actor", "capability": "a" * 48, "operation_id": "op",
                     "expected_revision": 0, "expected_generation": 1, "action": {"kind": "heartbeat"}}
            assert (await call(http, "cooperation_apply", {"request": apply, "workspace": str(external)}, identity))["status"] == "ok"
            denied = await call(http, "cooperation_register", {"request": registration(main)}, identity)
            assert denied["error"] == "scope_denied"
            forged = await call(http, "cooperation_read", {"request": {**read, "repository_id": "repository_wrong"}}, identity)
            assert (forged["error"], forged["message"]) == ("unauthorized_actor", UNKNOWN_REPOSITORY)
            assert len(coordinator.instances) == 1 and coordinator.instances[0].started == 1
            assert coordinator.instances[0].retention_days == 45
            assert len(coordinator.instances[0].calls) == 3
    assert coordinator.instances[0].closed == 1


LEASE = "L" * 43
AUTHORIZED = {"Authorization": "Bearer " + TOKEN}


@pytest.mark.asyncio
async def test_the_session_process_key_reaches_register_and_apply(checkouts, coordinator, monkeypatch):
    """#900: the bridge names its process in a header, which no tool argument can set."""
    main, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    identity = app.state.service.registry.register(main)
    async with app.router.lifespan_context(app):
        await ready(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            registered = await call(http, "cooperation_register", {"request": registration(main)}, identity, LEASE)
            read = {"protocol": PROTOCOL, "repository_id": registered["repository_id"]}
            # The fake's read takes no lease: only the calls that prove ownership carry one.
            assert (await call(http, "cooperation_read", {"request": read}, identity, LEASE))["status"] == "ok"
            apply = {**read, "participant_id": "actor", "capability": "a" * 48, "operation_id": "op",
                     "expected_revision": 0, "expected_generation": 1, "action": {"kind": "heartbeat"}}
            assert (await call(http, "cooperation_apply", {"request": apply}, identity, LEASE))["status"] == "ok"
            # A client that connects without a bridge names no process.
            assert (await call(http, "cooperation_apply", {"request": {**apply, "operation_id": "op-2"}}, identity))["status"] == "ok"
            # A model cannot name one either: the tool takes no such argument and the call stops there.
            forged = await call(http, "cooperation_apply", {"request": {**apply, "operation_id": "op-3"}, "lease": LEASE},
                                identity)
            assert forged["error"] == "invalid_request", forged
    assert coordinator.instances[0].leases == [("register", LEASE), ("apply", LEASE), ("apply", None)]


@pytest.mark.asyncio
async def test_the_lease_route_renews_through_the_coordinator(checkouts, coordinator, monkeypatch, caplog):
    _, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        service, fake = app.state.service, coordinator.instances[0]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            assert (await http.post("/cooperation/lease", json={"lease": LEASE})).status_code == 401
            assert (await http.get("/cooperation/lease", headers=AUTHORIZED)).status_code == 404
            assert fake.renewals == []
            idle_since = service.last_activity
            renewed = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            assert (renewed.status_code, renewed.json()) == (200, {"renewed": 1, "renew_after": 40, "renew_for": 120,
                                                                   "live_for": 120})
            # A renewal is no client activity: an update waiting for an idle daemon is not held up.
            assert service.last_activity == idle_since and service.inflight == 0
            # It is journal work all the same: a drain waits for it while it runs.
            during = []
            fake.renewal_hook = lambda: during.append(service.inflight)
            await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            fake.renewal_hook = None
            assert (during, service.inflight, service.last_activity) == ([1], 0, idle_since)
            # And it is not admitted while the daemon drains, so a drain that has finished
            # never has a renewal still writing behind it.
            fake.renewals.clear()
            service.state = "draining"
            draining = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            assert (draining.status_code, draining.json()) == (503, {"error": "draining"})
            service.state = "ready"
            assert fake.renewals == []
            # The models' own calls filling the daemon do not keep a renewal out: that would
            # let their participants lapse exactly when the daemon is busy.
            service.inflight = MAX_INFLIGHT
            loaded = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            assert (loaded.status_code, service.inflight, fake.renewals) == (200, MAX_INFLIGHT, [LEASE])
            service.inflight = 0
            for error, status in (("unauthorized_actor", 409), ("invalid_request", 409),
                                  ("busy", 503), ("store_unavailable", 503)):
                fake.renewal = {"protocol": PROTOCOL, "status": "error", "error": error, "message": "private"}
                refused = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
                assert (refused.status_code, refused.json()) == (status, {"error": error})
            fake.renewal = RuntimeError("private-capability-do-not-log")
            failed = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            assert (failed.status_code, failed.json()) == (503, {"error": "store_unavailable"})
            # A failed renewal gives its place back, or every drain would wait for it in vain.
            assert service.inflight == 0
            assert "private-capability-do-not-log" not in caplog.text
            # A body that is no JSON object reaches the coordinator as no key at all.
            fake.renewals.clear()
            for body in (b"not json", b"[]", b'"text"', b"{}"):
                await http.post("/cooperation/lease", headers=AUTHORIZED, content=body)
            assert (fake.renewals, service.inflight) == ([None] * 4, 0)


@pytest.mark.asyncio
async def test_renewals_have_a_limit_of_their_own(checkouts, coordinator, monkeypatch):
    # Any well-formed key reaches a journal write before a refusal, so the renewals running at
    # once are bounded apart from the models' calls, which they must not crowd out either.
    _, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        service, fake = app.state.service, coordinator.instances[0]
        release, entered = threading.Event(), []

        def held():
            entered.append(True)
            release.wait(10)

        fake.renewal_hook = held
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            def renew():
                return http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})

            running = [asyncio.create_task(renew()) for _ in range(MAX_RENEWALS)]
            try:
                for _ in range(500):
                    if len(entered) == MAX_RENEWALS:
                        break
                    await asyncio.sleep(0.01)
                assert len(entered) == MAX_RENEWALS
                over = await renew()
                assert (over.status_code, over.json(), over.headers["retry-after"]) == (503, {"error": "busy"}, "1")
                # Turned away before the coordinator, and without taking a place a drain waits for.
                assert (len(fake.renewals), service.renewals, service.inflight) == (MAX_RENEWALS,) * 3
            finally:
                release.set()
                answers = await asyncio.gather(*running)
            assert [answer.status_code for answer in answers] == [200] * MAX_RENEWALS
            assert (service.renewals, service.inflight) == (0, 0)
            fake.renewal_hook = None
            assert (await renew()).status_code == 200
            # The limit holds by itself while the renewals' threads are free: an admitted
            # renewal still reading its body has no thread yet, and is counted all the same.
            fake.renewals.clear()
            service.renewals = MAX_RENEWALS
            held_out = await renew()
            assert (held_out.status_code, held_out.json(), fake.renewals) == (503, {"error": "busy"}, [])
            assert (service.renewals, service.inflight, service.renewal_io.inflight) == (MAX_RENEWALS, 0, 0)
            service.renewals = 0


@pytest.mark.asyncio
async def test_a_renewal_does_not_wait_behind_the_models_calls(checkouts, coordinator, monkeypatch):
    # The models' synchronous calls share the daemon's executor, and some of them, a long
    # describe_repo read for one, have no deadline. A renewal queued behind them would reach
    # the journal only after the participants it extends had run out of time.
    _, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        service, fake = app.state.service, coordinator.instances[0]
        blocked, writing = threading.Event(), threading.Event()
        busy = [service.io.submit(blocked.wait, 10) for _ in range(service.io._max_workers)]
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
                renewed = await asyncio.wait_for(
                    http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE}), 5)
                assert (renewed.status_code, fake.renewals) == (200, [LEASE])
                # A renewal that is still writing after its waiter went away holds a drain:
                # it counts in io_pending until it ends, and in the renewals' own limit.
                fake.renewal_hook = lambda: writing.wait(10)
                orphans = [asyncio.create_task(
                    http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE}))
                    for _ in range(MAX_RENEWALS)]
                for _ in range(500):
                    if service.renewal_io.inflight == MAX_RENEWALS:
                        break
                    await asyncio.sleep(0.01)
                for orphan in orphans:
                    orphan.cancel()
                for orphan in orphans:
                    with pytest.raises(asyncio.CancelledError):
                        await orphan
                assert (service.renewals, service.inflight, service.renewal_io.inflight) == (0, 0, MAX_RENEWALS)
                assert service.io.inflight >= len(busy)
                assert renewals_in_io_pending(service) == MAX_RENEWALS
                fake.renewals.clear()
                full = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
                assert (full.status_code, full.json(), full.headers["retry-after"]) == (503, {"error": "busy"}, "1")
                assert (fake.renewals, service.renewals, service.inflight) == ([], 0, 0)
                writing.set()
                for _ in range(500):
                    if not service.renewal_io.inflight:
                        break
                    await asyncio.sleep(0.01)
                assert renewals_in_io_pending(service) == 0
        finally:
            writing.set()
            blocked.set()
        fake.renewal_hook = None

@pytest.mark.asyncio
async def test_shutdown_waits_for_a_renewal_still_writing(checkouts, coordinator, monkeypatch):
    # The coordinator closes its journal only once no renewal writes to it, also one whose
    # waiter went away, as it does for the work on the shared executor.
    _, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    lifespan, writing, stopping = app.router.lifespan_context(app), threading.Event(), None
    await lifespan.__aenter__()
    try:
        await ready(app)
        service, fake = app.state.service, coordinator.instances[0]
        fake.renewal_hook = lambda: writing.wait(10)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            orphan = asyncio.create_task(http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE}))
            for _ in range(500):
                if service.renewal_io.inflight:
                    break
                await asyncio.sleep(0.01)
            orphan.cancel()
            with pytest.raises(asyncio.CancelledError):
                await orphan
        assert (service.inflight, service.renewal_io.inflight) == (0, 1)
        stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.sleep(0.3)
        assert (stopping.done(), fake.closed) == (False, 0)
    finally:
        writing.set()
        if stopping is None:
            await lifespan.__aexit__(None, None, None)
    await asyncio.wait_for(stopping, 10)
    assert (fake.closed, service.renewal_io.inflight) == (1, 0)

@pytest.mark.asyncio
async def test_the_lease_route_tells_a_missing_coordinator_from_one_not_ready_yet(checkouts, coordinator, monkeypatch):
    _, _, directory = checkouts
    monkeypatch.delenv("AGENTS_COOPERATION_ENABLED", raising=False)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        service = app.state.service
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            # No coordinator runs here: the bridge stops asking.
            absent = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            assert (absent.status_code, absent.json()) == (404, {"error": "store_unavailable"})
            # While the daemon starts or drains, the coordinator may only be away: ask again.
            service.state = "starting"
            starting = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
            assert (starting.status_code, starting.json()) == (503, {"error": "starting"})
            service.state = "ready"
    assert not coordinator.instances


@pytest.mark.asyncio
async def test_a_real_journal_renews_only_for_the_process_that_carried_the_calls(checkouts, monkeypatch):
    """#900 end to end: header, binding, route and refusal through the real coordinator."""
    main, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    monkeypatch.delenv("AGENTS_COOPERATION_RETENTION_DAYS", raising=False)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    identity = app.state.service.registry.register(main)
    async with app.router.lifespan_context(app):
        await ready(app)
        assert app.state.service.cooperation is not None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            async def renew(lease):
                answer = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": lease})
                return answer.status_code, answer.json()

            assert await renew(LEASE) == (409, {"error": "unauthorized_actor"})
            registered = await call(http, "cooperation_register", {"request": registration(main), "workspace": str(main)},
                                    identity, LEASE)
            assert registered["status"] == "ok", registered
            assert await renew(LEASE) == (200, {"renewed": 1, "renew_after": 30, "renew_for": 120, "live_for": 120})
            assert await renew("M" * 43) == (409, {"error": "unauthorized_actor"})
            assert await renew("not a key") == (409, {"error": "invalid_request"})
            # Neither the key nor its participant's capability is in the answer of the route.
            assert registered["capability"] not in json.dumps(await renew(LEASE))


def test_a_lease_comes_through_a_restart_of_the_daemon(checkouts, monkeypatch):
    """#900 and #901 end to end: the same bridge renews after an update restarts the daemon under its session,
    whose model is inside a tool call and makes no call of its own (#1054)."""
    main, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    monkeypatch.delenv("AGENTS_COOPERATION_RETENTION_DAYS", raising=False)

    async def lifetime(registered=None):
        app = create_app(directory, TOKEN, runtime_loader=runtime)
        identity = app.state.service.registry.register(main)
        async with app.router.lifespan_context(app):
            await ready(app)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
                if registered is None:
                    registered = await call(http, "cooperation_register",
                                            {"request": registration(main), "workspace": str(main)}, identity, LEASE)
                    assert registered["status"] == "ok", registered
                renewed = await http.post("/cooperation/lease", headers=AUTHORIZED, json={"lease": LEASE})
                assert (renewed.status_code, renewed.json().get("renewed")) == (200, 1), renewed.text
                snapshot = await call(http, "cooperation_read", {"request": {
                    "protocol": PROTOCOL, "repository_id": registered["repository_id"]}, "workspace": str(main)}, identity)
                (participant,) = snapshot["participants"]
                # Live on the generation it registered with, and confirmed in the epoch of this start.
                assert (participant["status"], participant["generation"]) == ("active", 1)
                assert participant["service_epoch"] == snapshot["service_epoch"]
                return registered, snapshot["service_epoch"]

    # Every daemon process has an event loop of its own.
    registered, before = asyncio.run(lifetime())
    _, after = asyncio.run(lifetime(registered))
    assert (before, after) == (1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["cwd", "CLAUDE_PROJECT_DIR", "hook", "AGENTS_CLIENT_REPO_ROOT"])
@pytest.mark.parametrize("roots_kind", ["absent", "package", "checkout"])
@pytest.mark.parametrize("linked", [False, True])
async def test_workspace_origin_does_not_expand_named_physical_grants(
        checkouts, coordinator, monkeypatch, origin, roots_kind, linked):
    main, external, directory = checkouts
    checkout = external if linked else main
    package = checkout / "pkg"
    package.mkdir()
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    body = {"path": str(package), "origin": origin}
    if roots_kind != "absent":
        body["roots"] = [(package if roots_kind == "package" else checkout).as_uri()]
    expanded = origin != "AGENTS_CLIENT_REPO_ROOT" and (
        roots_kind == "checkout" or roots_kind == "absent" and origin == "cwd")
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                    base_url="http://127.0.0.1:8765") as http:
            response = await http.post("/workspaces", json=body,
                                       headers={"Authorization": "Bearer " + TOKEN})
            assert response.status_code == 200, response.text
            access = response.json()
            memory_root = package if origin == "AGENTS_CLIENT_REPO_ROOT" and roots_kind == "absent" else main
            assert access["root"] == str(memory_root)
            grants = app.state.service.registry.cooperation_roots(access["workspace_id"])
            assert grants == (checkout if expanded else package,)
            actor = await call(http, "cooperation_register", {"request": registration(checkout)},
                               access["workspace_id"])
            if expanded:
                assert actor["status"] == "ok"
            else:
                assert actor["error"] == "scope_denied"
                assert not coordinator.instances[0].calls


@pytest.mark.asyncio
async def test_disabled_daemon_does_not_create_authority(checkouts, coordinator, monkeypatch):
    main, _, directory = checkouts
    monkeypatch.delenv("AGENTS_COOPERATION_ENABLED", raising=False)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            answer = await call(http, "cooperation_register", {"request": registration(main)})
            assert answer["error"] == "store_unavailable"
    assert not coordinator.instances and not (directory / "cooperation").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"request": '{"protocol":"agents-core/cooperation/1","protocol":"agents-core/cooperation/1"}'},
    {"request": '{"protocol":"agents-core/cooperation/1","limit":NaN}'},
    {"request": {"protocol": PROTOCOL, "repository_id": "repo", "limit": True}},
    {"request": {"protocol": PROTOCOL, "repository_id": "repo", "secret-extra": "DO_NOT_ECHO"}},
    {"request": {"protocol": PROTOCOL, "repository_id": "repo"}, "forged_context": "DO_NOT_ECHO"},
    {"request": {"protocol": PROTOCOL, "repository_id": "repo"}, "workspace": ["DO_NOT_ECHO"]},
    {"request": "DO_NOT_ECHO" * 4000},
    {},
])
async def test_strict_mcp_errors_are_bounded_and_redacted(bad):
    content, structured = await server.mcp.call_tool("cooperation_read", bad)
    assert structured["error"] == "invalid_request"
    assert len(content[0].text) < 512 and "DO_NOT_ECHO" not in content[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["cooperation_send", "cooperation_receive", "cooperation_ack",
                                 "cooperation_request_status", "cooperation_request_update", "cooperation_wait"])
@pytest.mark.parametrize("bad", [
    {},
    {"request": {"protocol": PROTOCOL}, "unknown": "DO_NOT_ECHO"},
    {"request": {"protocol": PROTOCOL}, "workspace": True},
    {"request": {"protocol": PROTOCOL, "capability": "DO_NOT_ECHO", "body": "PRIVATE_BODY", "extra": 1}},
    {"request": '{"protocol":"agents-core/cooperation/1","protocol":"DO_NOT_ECHO"}'},
    {"request": "DO_NOT_ECHO" * 4000},
])
async def test_mailbox_mcp_wrappers_reject_invalid_input_without_leakage(name, bad):
    content, structured = await server.mcp.call_tool(name, bad)
    assert structured["error"] == "invalid_request"
    assert len(content[0].text) < 512
    assert "DO_NOT_ECHO" not in content[0].text and "PRIVATE_BODY" not in content[0].text


@pytest.mark.parametrize("model", [server.SendResponse, server.ReceiveResponse, server.AckResponse,
                                  server.RequestStatusResponse, server.WaitResponse])
def test_invalid_mailbox_response_cannot_leak_message_or_capability(model, caplog):
    response = server._cooperation_result(model, {
        "protocol": PROTOCOL, "status": "ok", "capability": "private-capability-do-not-log",
        "message": {"body": "private-message-do-not-log"},
    }).model_dump(mode="json")
    assert response["error"] == "store_unavailable"
    assert "private-capability-do-not-log" not in json.dumps(response) + caplog.text
    assert "private-message-do-not-log" not in json.dumps(response) + caplog.text


@pytest.mark.asyncio
async def test_liveness_window_results_validate_against_their_closed_schemas(tmp_path):
    """The window and the refusal that names its cause add no key to the closed objects (#628).

    A key the response model does not name fails every result that carries it, also a default
    null. Since #787 the listing carries an open object instead of the closed schema, so this
    validates against the model's own schema: the guarantee is the model's, and checking the
    listing would now pass whatever the result held.
    """
    from tests.test_cooperation_service import WINDOW, Harness, _release

    h = Harness(tmp_path)
    try:
        holder = h.register("holder")
        never = h.register("never-acquired")
        start = h.now
        results = [("cooperation_apply", server.ApplyResponse, h.acquire(holder))]
        assert h.checkpoint(holder)["status"] == "ok"
        assert _release(h, holder)["status"] == "ok"
        results.append(("cooperation_read", server.ReadResponse, h.read()))
        h.now = start + WINDOW + 1
        # The holder released its unit, so its own next call revives it (#620);
        # a participant that never finished one is still refused.
        refused = h.apply(never, {"kind": "heartbeat"})
        assert (refused["error"], refused["participant_id"]) == ("stale_generation", never["participant_id"])
        revived = h.apply(holder, {"kind": "heartbeat"})
        assert revived["status"] == "ok", revived
        results += [("cooperation_apply", server.ApplyResponse, refused),
                    ("cooperation_apply", server.ApplyResponse, revived),
                    ("cooperation_read", server.ReadResponse, h.read())]
        for name, model, result in results:
            structured = server._cooperation_result(model, result).model_dump(mode="json", by_alias=True)
            assert structured.get("error") != "store_unavailable", structured
            jsonschema.validate(structured, model.model_json_schema())
    finally:
        h.service.close()


def test_invalid_internal_response_cannot_expose_capability(caplog):
    answer = server._cooperation_result(server.RegisterResponse, {
        "protocol": PROTOCOL, "status": "ok", "capability": "private-capability-do-not-log",
    }).model_dump(mode="json")
    assert answer["error"] == "store_unavailable"
    assert "private-capability-do-not-log" not in json.dumps(answer) + caplog.text


@pytest.mark.asyncio
async def test_failed_service_leaves_daemon_available(checkouts, coordinator, monkeypatch, caplog):
    main, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    def fail(self):
        raise RuntimeError("private-capability-do-not-log")
    monkeypatch.setattr(coordinator, "start", fail)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            assert (await call(http, "cooperation_register", {"request": registration(main)}))["error"] == "store_unavailable"
    assert "private-capability-do-not-log" not in caplog.text
    assert coordinator.instances[0].closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("retention", ["29", "invalid", "30.5", ""])
async def test_invalid_retention_disables_only_optional_coordinator(checkouts, coordinator, monkeypatch, retention):
    main, _, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    monkeypatch.setenv("AGENTS_COOPERATION_RETENTION_DAYS", retention)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        await ready(app)
        assert not coordinator.instances
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            answer = await call(http, "cooperation_register", {"request": registration(main)})
            assert answer["error"] == "store_unavailable"


@pytest.mark.asyncio
async def test_real_journal_two_roots_and_parent_relay(checkouts, monkeypatch):
    """Round-trip real persisted transitions through registered HTTP MCP tools."""
    main, external, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    monkeypatch.delenv("AGENTS_COOPERATION_RETENTION_DAYS", raising=False)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    access = app.state.service.registry.register(main)
    app.state.service.registry.register(main, physical_root=external)
    schemas = {tool.name: tool.outputSchema for tool in await server.mcp.list_tools() if tool.name in NAMES}
    file_resource = {"resource_type": "physical_file", "resource_key": "file.py", "access": "write"}
    child_resource = {**file_resource, "resource_key": "child.py"}
    integration = {"resource_type": "integration_target", "resource_key": "dev", "access": "integrate"}
    async with app.router.lifespan_context(app):
        await ready(app)
        assert app.state.service.cooperation is not None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            async def invoke(name, request, checkout=main):
                result = await call(http, name, {"request": request, "workspace": str(checkout)}, access)
                jsonschema.validate(result, schemas[name])
                return result

            first = await invoke("cooperation_register", {
                **registration(main), "root_task_id": "root-a", "task_id": "parent",
                "scope": [{"resource_type": "physical_subtree", "resource_key": ".", "access": "write"}, integration],
                "execution_mode": "independent",
            })
            second = await invoke("cooperation_register", {
                **registration(external), "root_task_id": "root-b", "task_id": "independent",
                "scope": [file_resource, integration], "execution_mode": "independent",
            }, external)
            assert first["status"] == second["status"] == "ok", (first, second)
            assert first["repository_id"] == second["repository_id"]
            assert first["checkout_id"] != second["checkout_id"]
            revision, operation = second["revision"], 0

            async def mutate(actor, action, checkout=main, subject=None):
                nonlocal revision, operation
                operation += 1
                request = {"protocol": PROTOCOL, "repository_id": actor["repository_id"],
                           "participant_id": actor["participant_id"], "capability": actor["capability"],
                           "operation_id": f"op-{operation}", "expected_revision": revision,
                           "expected_generation": (subject or actor)["generation"], "action": action}
                if subject is not None:
                    request["subject_id"] = subject["participant_id"]
                result = await invoke("cooperation_apply", request, checkout)
                if result["status"] == "ok":
                    revision = result["revision"]
                return result

            acquire = {"kind": "acquire", "resources": [file_resource, integration],
                       "work_unit_id": "unit-a", "checkpoint": {"trigger": "before integration"}}
            first_claims = await mutate(first, acquire)
            assert first_claims["status"] == "ok", first_claims
            conflict = await mutate(second, {**acquire, "work_unit_id": "unit-b"}, external)
            assert conflict["error"] == "claim_conflict"
            private = await mutate(second, {**acquire, "resources": [file_resource], "work_unit_id": "private-b"}, external)
            assert private["status"] == "ok", private

            child = await invoke("cooperation_register", {
                **registration(main), "root_task_id": "root-a", "task_id": "child",
                "parent_id": first["participant_id"], "parent_capability": first["capability"],
                "contract_revision": "a" * 64, "scope": [child_resource], "communication_mode": "parent_relay",
            })
            assert child["status"] == "ok", child
            revision = child["revision"]
            denied = await mutate(second, {"kind": "heartbeat"}, external, subject=child)
            assert denied["error"] == "unauthorized_actor"
            proposal = {
                "kind": "propose", "agreement_id": "parent-child", "pattern": "partition_join",
                "required_participants": [first["participant_id"], child["participant_id"]],
                "task_bindings": [
                    {"participant_id": first["participant_id"], "task_id": "parent", "attempt_id": "1", "generation": 1},
                    {"participant_id": child["participant_id"], "task_id": "child", "attempt_id": "1", "generation": 1,
                     "contract_revision": "a" * 64, "parent_id": first["participant_id"]},
                ],
                "terms": {"scope": "Separate parent and child files", "resources": [
                    {**file_resource, "owner": first["participant_id"]},
                    {**child_resource, "owner": child["participant_id"]},
                ], "integrator": first["participant_id"], "checkpoint": {"trigger": "child ready"},
                    "completion_conditions": ["Parent validates unchanged child result"]},
            }
            proposed = await mutate(first, proposal)
            assert proposed["status"] == "ok", proposed
            acknowledge = {"kind": "acknowledge", "agreement_id": "parent-child", "proposal_revision": 1,
                           "terms_digest": proposed["agreement"]["terms_digest"]}
            assert (await mutate(first, acknowledge))["status"] == "ok"
            relay = await mutate(first, {**acknowledge, "acceptance_mode": "parent_relay"}, subject=child)
            assert relay["status"] == "ok", relay
            assert relay["agreement"]["state"] == "committed"
            assert relay["event"]["actor_id"] == first["participant_id"]
            assert relay["event"]["subject_id"] == child["participant_id"]
            claimed = await mutate(first, {**acquire, "resources": [child_resource], "work_unit_id": "child-work",
                                          "agreement_id": "parent-child"}, subject=child)
            assert claimed["status"] == "ok", claimed
            snapshot = await invoke("cooperation_read", {"protocol": PROTOCOL, "repository_id": first["repository_id"]})
            assert snapshot["status"] == "ok", snapshot
            assert len(snapshot["participants"]) == 3 and len(snapshot["claims"]) == 4
            assert snapshot["agreements"][0]["state"] == "active"
            serialized = json.dumps(snapshot)
            assert all(actor["capability"] not in serialized for actor in (first, second, child))
            assert not (main / "file.py").exists() and not (external / "file.py").exists()


@asynccontextmanager
async def independent_mcp_client(app, workspace_id, name):
    """A separate SDK session and HTTP transport, using only the local ASGI app."""
    headers = {"Authorization": "Bearer " + TOKEN, "X-Agents-Workspace": workspace_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), headers=headers) as http:
        async with streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write, client_info=Implementation(name=name, version="1")) as session:
                await session.initialize()
                yield session


@pytest.mark.asyncio
async def test_independent_mcp_clients_request_reply_ack_and_private_inboxes(checkouts, monkeypatch, caplog):
    """Two initialized MCP SDK clients exchange real durable private messages."""
    main, external, directory = checkouts
    monkeypatch.setenv("AGENTS_COOPERATION_ENABLED", "1")
    monkeypatch.delenv("AGENTS_COOPERATION_RETENTION_DAYS", raising=False)
    app = create_app(directory, TOKEN, runtime_loader=runtime)
    access = app.state.service.registry.register(main)
    app.state.service.registry.register(main, physical_root=external)
    async with app.router.lifespan_context(app):
        await ready(app)
        async with independent_mcp_client(app, access, "independent-a") as client_a:
            async with independent_mcp_client(app, access, "independent-b") as client_b:
                discovered = {tool.name: tool for tool in (await client_a.list_tools()).tools}
                assert set(NAMES) <= discovered.keys()
                assert discovered["cooperation_receive"].annotations.readOnlyHint is False
                assert discovered["cooperation_receive"].annotations.destructiveHint is False
                assert discovered["cooperation_receive"].annotations.idempotentHint is True
                assert discovered["cooperation_send"].annotations.idempotentHint is True
                assert discovered["cooperation_ack"].annotations.idempotentHint is True

                async def invoke(client, name, request, checkout):
                    result = await client.call_tool(name, {"request": request, "workspace": str(checkout)})
                    assert not result.isError, result
                    response = result.structuredContent
                    assert response == json.loads(result.content[0].text)
                    jsonschema.validate(response, discovered[name].outputSchema)
                    return response

                first = await invoke(client_a, "cooperation_register", {
                    **registration(main), "root_task_id": "root-a", "task_id": "independent-a",
                    "execution_mode": "independent",
                }, main)
                second = await invoke(client_b, "cooperation_register", {
                    **registration(external), "root_task_id": "root-b", "task_id": "independent-b",
                    "execution_mode": "independent",
                }, external)
                assert first["status"] == second["status"] == "ok"
                assert first["communication_mode"] == second["communication_mode"] == "mcp"
                assert first["repository_id"] == second["repository_id"]
                assert first["participant_id"] != second["participant_id"]
                assert first["checkout_id"] != second["checkout_id"]
                auth_a = {"protocol": PROTOCOL, "repository_id": first["repository_id"],
                          "participant_id": first["participant_id"], "capability": first["capability"]}
                auth_b = {"protocol": PROTOCOL, "repository_id": second["repository_id"],
                          "participant_id": second["participant_id"], "capability": second["capability"]}
                largest_cursor = await invoke(client_a, "cooperation_receive", {
                    **auth_a, "after_cursor": 2**63 - 1,
                }, main)
                assert largest_cursor["status"] == "ok" and largest_cursor["messages"] == []
                invalid_cursor = await invoke(client_a, "cooperation_receive", {
                    **auth_a, "after_cursor": 2**63,
                }, main)
                assert invalid_cursor["error"] == "invalid_request"
                outbound = {**auth_a, "operation_id": "send-request", "recipient_id": second["participant_id"],
                            "kind": "request", "body": "PRIVATE_REQUEST_BODY", "correlation_id": "discussion-1"}
                waiting = asyncio.create_task(invoke(client_b, "cooperation_wait", {
                    **auth_b, "timeout_seconds": 20,
                }, external))
                sent = await invoke(client_a, "cooperation_send", outbound, main)
                assert sent["status"] == "ok", sent
                message = sent["message"]
                event_page = await asyncio.wait_for(waiting, 30)
                assert event_page["events"][0]["kind"] == "message_received"
                assert event_page["events"][0]["message_id"] == message["message_id"]
                assert "PRIVATE_REQUEST_BODY" not in json.dumps(event_page)
                request_status = await invoke(client_a, "cooperation_request_status", {
                    **auth_a, "message_id": message["message_id"],
                }, main)
                assert request_status["request"]["state"] == "pending"
                assert request_status["request"]["delivery"] == "stored"
                accepted_update = {**auth_b, "operation_id": "accept-request", "message_id": message["message_id"],
                                   "expected_revision": 1, "state": "accepted"}
                accepted = await invoke(client_b, "cooperation_request_update", accepted_update, external)
                assert accepted["request"]["state"] == "accepted"
                assert await invoke(client_b, "cooperation_request_update", accepted_update, external) == accepted
                assert message["sender_id"] == message["actor_id"] == first["participant_id"]
                assert message["acknowledged_at"] is None and message["acknowledged_by"] is None
                assert await invoke(client_a, "cooperation_send", outbound, main) == sent
                conflict = await invoke(client_a, "cooperation_send", {**outbound, "body": "changed"}, main)
                assert conflict["error"] == "idempotency_conflict"
                assert (await invoke(client_a, "cooperation_receive", auth_a, main))["messages"] == []
                inbox = await invoke(client_b, "cooperation_receive", auth_b, external)
                assert inbox["messages"] == [message] and not inbox["has_more"]
                assert await invoke(client_b, "cooperation_receive", auth_b, external) == inbox

                forged = await invoke(client_b, "cooperation_receive", {
                    **auth_b, "capability": first["capability"],
                }, external)
                assert forged["error"] == "unauthorized_actor"
                sender_ack = await invoke(client_a, "cooperation_ack", {
                    **auth_a, "operation_id": "forbidden-ack", "message_ids": [message["message_id"]],
                }, main)
                assert sender_ack["error"] == "scope_denied"
                reply = await invoke(client_b, "cooperation_send", {
                    **auth_b, "operation_id": "send-response", "recipient_id": first["participant_id"],
                    "kind": "response", "body": "PRIVATE_RESPONSE_BODY", "reply_to": message["message_id"],
                    "correlation_id": "discussion-1",
                }, external)
                assert reply["status"] == "ok", reply
                response_inbox = await invoke(client_a, "cooperation_receive", auth_a, main)
                assert response_inbox["messages"] == [reply["message"]]
                assert reply["message"]["reply_to"] == message["message_id"]
                completed = await invoke(client_b, "cooperation_request_update", {
                    **auth_b, "operation_id": "complete-request", "message_id": message["message_id"],
                    "expected_revision": 2, "state": "completed", "response_message_id": reply["message"]["message_id"],
                }, external)
                assert completed["request"]["state"] == "completed"
                assert completed["request"]["delivery"] == "stored"

                for client, auth, checkout, delivered in (
                    (client_b, auth_b, external, message), (client_a, auth_a, main, reply["message"]),
                ):
                    acknowledge = {**auth, "operation_id": "ack-delivery", "message_ids": [delivered["message_id"]]}
                    acked = await invoke(client, "cooperation_ack", acknowledge, checkout)
                    assert acked["status"] == "ok", acked
                    assert acked["message_ids"] == [delivered["message_id"]]
                    assert await invoke(client, "cooperation_ack", acknowledge, checkout) == acked
                    assert (await invoke(client, "cooperation_receive", auth, checkout))["messages"] == []
                    history = await invoke(client, "cooperation_receive", {
                        **auth, "include_acknowledged": True,
                    }, checkout)
                    assert history["messages"][0]["acknowledged_at"] == acked["acknowledged_at"]
                    assert history["messages"][0]["acknowledged_by"] == auth["participant_id"]

                final_status = await invoke(client_a, "cooperation_request_status", {
                    **auth_a, "message_id": message["message_id"],
                }, main)
                assert final_status["request"]["state"] == "completed"
                assert final_status["request"]["delivery"] == "acknowledged"

                public = await invoke(client_a, "cooperation_read", {
                    "protocol": PROTOCOL, "repository_id": first["repository_id"],
                }, main)
                assert public["revision"] == second["revision"]
                assert public["events"] == [] and public["claims"] == [] and public["agreements"] == []
                serialized = json.dumps(public) + json.dumps(forged) + json.dumps(sender_ack) + caplog.text
                for private in (first["capability"], second["capability"], "PRIVATE_REQUEST_BODY", "PRIVATE_RESPONSE_BODY"):
                    assert private not in serialized
                assert not (main / "file.py").exists() and not (external / "file.py").exists()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            denied = await http.post("/mcp", headers={"Authorization": "Bearer wrong-token"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "cooperation_receive", "arguments": {"request": auth_b, "workspace": str(external)}},
            })
            assert denied.status_code == 401
            assert "PRIVATE_REQUEST_BODY" not in denied.text and second["capability"] not in denied.text


@pytest.mark.asyncio
async def test_invalid_cooperation_requests_return_actionable_diagnostics_without_leakage():
    """#599: MCP invalid_request answers point to the schema mismatch while staying bounded and redacted."""
    base = {
        "protocol": PROTOCOL, "repository_id": "repo-1", "participant_id": "p1",
        "capability": "SECRET_CAP_VALUE", "operation_id": "op-1",
        "expected_revision": 0, "expected_generation": 1,
    }
    bad_enum = {
        **base,
        "action": {
            "kind": "acquire",
            "resources": [{"resource_type": "branch", "resource_key": "dev", "access": "write"}],
            "work_unit_id": "u1",
            "checkpoint": {"trigger": "done", "max_interval_seconds": 300},
        },
    }
    content, structured = await server.mcp.call_tool("cooperation_apply", {"request": bad_enum})
    assert structured["error"] == "invalid_request"
    assert len(content[0].text) < 512
    assert "action.resources[0].resource_type" in structured["message"]
    assert "physical_file" in structured["message"]
    assert "SECRET_CAP_VALUE" not in content[0].text and "branch" not in content[0].text

    bare_claims = {**base, "action": {"kind": "release", "claims": ["claim-1"], "reason": "done"}}
    content, structured = await server.mcp.call_tool("cooperation_apply", {"request": bare_claims})
    assert structured["error"] == "invalid_request"
    assert len(content[0].text) < 512
    assert "action.claims[0]" in structured["message"]
    assert "expected_revision" in structured["message"]
    assert "claim-1" not in content[0].text and "SECRET_CAP_VALUE" not in content[0].text

    secret_extra = {**base, "SECRET_EXTRA_KEY": "SECRET_EXTRA_VAL", "action": {"kind": "heartbeat"}}
    content, structured = await server.mcp.call_tool("cooperation_apply", {"request": secret_extra})
    assert structured["error"] == "invalid_request"
    assert len(content[0].text) < 512
    assert "unexpected field" in structured["message"]
    for secret in ("SECRET_EXTRA_KEY", "SECRET_EXTRA_VAL", "SECRET_CAP_VALUE"):
        assert secret not in content[0].text

    content, structured = await server.mcp.call_tool("cooperation_read", {"request": {"repository_id": "repo-1"}})
    assert structured["error"] == "unsupported_version"
    assert PROTOCOL in structured["message"]


"""Real MCP/HTTP boundaries and isolated journals; no embedding, live state or model."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
import sys
from typing import get_args

import httpx
import jsonschema
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

import src.server as server
from src.cooperation import shape
from src.cooperation.models import MAX_DIAGNOSTICS, PROTOCOL, Access, ResourceType
from src.request_diagnostics import MESSAGE_MAX, PATH_MAX
from src.daemon.app import create_app
from tests.test_cooperation_identity import checkouts
from tests.test_cooperation_mailbox import RECENCY


TOKEN = "x" * 48
# A shape refusal names at most MAX_DIAGNOSTICS problems of bounded path and message, so its
# size depends on that and never on the request (#599): the error object with its message,
# then each diagnostic, JSON escaping at worst doubling a path or a message.
REFUSAL_CEILING = 1200 + MAX_DIAGNOSTICS * (2 * (PATH_MAX + MESSAGE_MAX) + 100)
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
            self.instances.append(self)

        def start(self):
            self.directory.mkdir(parents=True)
            self.started += 1

        def close(self):
            self.closed += 1

        def register(self, request, identity):
            self.calls.append((request, identity))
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

        def apply(self, request, identity):
            self.calls.append((request, identity))
            event = {"protocol": PROTOCOL, "event_id": "event", "operation_id": request.operation_id,
                     "repository_id": identity.repository_id, "revision": 2, "actor_id": request.participant_id,
                     "subject_id": None, "task_id": "task", "attempt_id": "1", "generation": 1,
                     "kind": "heartbeat", "agreement_id": None, "proposal_revision": None, "reply_to": None,
                     "created_at": 1.0, "payload": request.action.model_dump(mode="json")}
            return {"protocol": PROTOCOL, "status": "ok", "revision": 2, "generation": 1,
                    "service_epoch": 1, "event": event, "cursor": 1, "checkpoint_required": []}

    monkeypatch.setitem(sys.modules, "src.cooperation.service", SimpleNamespace(CooperationService=Coordinator))
    return Coordinator


async def ready(app):
    for _ in range(200):
        if app.state.service.state != "starting":
            break
        await asyncio.sleep(.01)
    assert app.state.service.state == "ready"


async def call(http, name, arguments, workspace_id=None):
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream"}
    if workspace_id is not None:
        headers["X-Agents-Workspace"] = workspace_id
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
            # A well-formed request for a checkout outside the grant is not a shape refusal.
            assert denied["message"] == "Checkout is outside registered physical access."
            # Only a shape refusal carries diagnostics; any other error is sent without the key.
            assert "diagnostics" not in denied
            misshapen = {**registration(external), "scope": [
                {"resource_type": "path", "resource_key": "file.py", "access": "write"}]}
            refused = await call(http, "cooperation_register", {"request": misshapen}, identity)
            assert refused["error"] == "invalid_request"
            assert [(item["path"], item["code"]) for item in refused["diagnostics"]] == [
                ("$.scope[0].resource_type", "not_one_of")]
            forged = await call(http, "cooperation_read", {"request": {**read, "repository_id": "repository_wrong"}}, identity)
            assert forged["error"] == "unauthorized_actor"
            assert len(coordinator.instances) == 1 and coordinator.instances[0].started == 1
            assert coordinator.instances[0].retention_days == 45
            assert len(coordinator.instances[0].calls) == 3
    assert coordinator.instances[0].closed == 1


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
    assert len(content[0].text) < REFUSAL_CEILING and "DO_NOT_ECHO" not in content[0].text
    # Each of them says which part is wrong, with a path and a code from the closed set.
    assert 1 <= len(structured["diagnostics"]) <= 2
    assert server.ReadResponse.model_validate(structured).root.diagnostics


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
    assert len(content[0].text) < REFUSAL_CEILING
    assert "DO_NOT_ECHO" not in content[0].text and "PRIVATE_BODY" not in content[0].text
    assert structured["diagnostics"]


@pytest.mark.asyncio
async def test_a_refused_shape_tells_the_client_which_field_and_what_is_allowed():
    """#599: `resource_type: "path"` came back as a bare invalid_request, with no field named."""
    bad = {**registration("/checkout"), "scope": [
        {"resource_type": "path", "resource_key": "file.py", "access": "write"}]}
    content, structured = await server.mcp.call_tool("cooperation_register", {"request": bad})
    assert json.loads(content[0].text) == structured
    assert structured["error"] == "invalid_request"
    [problem] = structured["diagnostics"]
    assert (problem["path"], problem["code"]) == ("$.scope[0].resource_type", "not_one_of")
    for value in get_args(ResourceType):
        assert value in problem["message"]
    assert structured["message"] == f"Invalid cooperation request. $.scope[0].resource_type: {problem['message']}"
    jsonschema.validate(structured, server.RegisterResponse.model_json_schema())
    # The same request as raw JSON is refused the same way.
    _, raw = await server.mcp.call_tool("cooperation_register", {"request": json.dumps(bad)})
    assert raw == structured


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
async def test_fields_sent_beside_the_request_are_named_as_tool_arguments(name):
    """A call with the request's fields as tool arguments is told where they go."""
    flat = {"protocol": PROTOCOL, "repository_id": "repo"}
    content, structured = await server.mcp.call_tool(name, flat)
    assert json.loads(content[0].text) == structured
    assert [(item["path"], item["code"]) for item in structured["diagnostics"]] == [
        ("arguments.request", "missing"), ("arguments.protocol", "unknown_argument"),
        ("arguments.repository_id", "unknown_argument")]
    assert "a field of the request goes inside request" in structured["diagnostics"][1]["message"]
    assert structured["diagnostics"][2]["message"] == "Unknown tool argument."
    model = getattr(server, server.SCHEMA_IN_RESOURCE_TOOLS[name])
    assert model.model_validate(structured).root.error == "invalid_request"
    _, long_workspace = await server.mcp.call_tool(name, {"request": flat, "workspace": "w" * 4001})
    assert [(item["path"], item["code"]) for item in long_workspace["diagnostics"]] == [
        ("arguments.workspace", "out_of_range")]


@pytest.mark.asyncio
async def test_the_largest_refusal_stays_under_its_ceiling():
    hostile = '\\"' * 200
    wrong = {"resource_type": "path", "resource_key": "", "access": "rw", hostile: 1}
    bad = {**registration("/checkout"), "scope": [wrong] * 12}
    content, structured = await server.mcp.call_tool("cooperation_register", {"request": bad})
    assert structured["error"] == "invalid_request" and len(structured["diagnostics"]) == MAX_DIAGNOSTICS
    assert len(content[0].text) < REFUSAL_CEILING
    many = {f"argument_{index}": hostile for index in range(40)}
    content, structured = await server.mcp.call_tool("cooperation_register", many)
    assert len(structured["diagnostics"]) == MAX_DIAGNOSTICS
    assert structured["message"].startswith(
        f"Invalid cooperation request. 41 problems, the first {MAX_DIAGNOSTICS} in diagnostics; the first: ")
    assert len(content[0].text) < REFUSAL_CEILING
    assert server.RegisterResponse.model_validate(structured).root.error == "invalid_request"


@pytest.mark.asyncio
async def test_arguments_are_bounded_together_and_a_direct_call_checks_its_workspace():
    read = {"protocol": PROTOCOL, "repository_id": "repo"}
    # Each argument is within its own bound; together they pass the 32 KiB of one request.
    padded = json.dumps({**read, "padding": "p" * 30000})
    _, structured = await server.mcp.call_tool("cooperation_read", {"request": padded, "workspace": "w" * 3900})
    assert structured["diagnostics"] == [{"path": "arguments", "code": "malformed_request",
                                          "message": "The arguments exceed 32768 UTF-8 bytes."}]
    # The tool functions are also called without the MCP wrapper, which would have refused this.
    direct = await server._cooperation_call("read", read, None, ["not", "text"])
    assert direct["error"] == "invalid_request"
    assert direct["diagnostics"] == [{"path": "arguments.workspace", "code": "invalid_type",
                                      "message": "Must be a string."}]


@pytest.mark.asyncio
async def test_arguments_that_are_not_one_bounded_json_object_are_refused_as_arguments():
    read = {"protocol": PROTOCOL, "repository_id": "repo"}
    _, not_finite = await server.mcp.call_tool("cooperation_read", {"request": {**read, "limit": float("nan")}})
    assert not_finite["diagnostics"] == [{"path": "arguments", "code": "malformed_request",
                                          "message": "The arguments are not finite, bounded JSON."}]
    not_an_object = shape.argument_refusal(None)
    assert not_an_object["diagnostics"] == [{"path": "arguments", "code": "invalid_type",
                                             "message": "Must be an object with request and an optional workspace."}]
    for response in (not_finite, not_an_object):
        assert server.ReadResponse.model_validate(response).root.error == "invalid_request"


def test_unknown_arguments_are_all_counted_and_described_only_as_far_as_shown(monkeypatch):
    """The work of a refusal is bounded by what it shows, not by what the caller sent."""
    from src import request_diagnostics

    described = []
    segment = request_diagnostics.segment
    monkeypatch.setattr(request_diagnostics, "segment", lambda part: described.append(part) or segment(part))
    response = shape.argument_refusal({**{f"argument_{index}": index for index in range(5000)}, "workspace": 7})
    assert described == [f"argument_{index}" for index in range(MAX_DIAGNOSTICS)]
    assert len(response["diagnostics"]) == MAX_DIAGNOSTICS
    # The missing request, 5,000 unknown arguments and the workspace that is not text.
    assert response["message"].startswith(
        f"Invalid cooperation request. 5002 problems, the first {MAX_DIAGNOSTICS} in diagnostics; "
        "the first: arguments.request: ")


@pytest.mark.asyncio
async def test_descriptions_name_the_values_and_fields_a_first_call_needs():
    """#599: the allowed values were only in the schema resource, so a first call guessed them."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    register = tools["cooperation_register"].inputSchema["properties"]["request"]["description"]
    for value in (*get_args(ResourceType), *get_args(Access)):
        assert value in register, value
    assert f"scope (1..50 resources, each with {shape.RESOURCE_VALUES})" in register
    apply = tools["cooperation_apply"].inputSchema["properties"]["request"]["description"]
    assert f"A work unit's actions require, beside kind, {shape.WORK_UNIT_ACTIONS}; " in apply
    assert ("a claim's expected_revision is that claim's own revision, as the acquire or handoff that "
            "assigned it returned it and as cooperation_read lists it") in apply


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
                    **auth_b, "timeout_seconds": 2,
                }, external))
                sent = await invoke(client_a, "cooperation_send", outbound, main)
                assert sent["status"] == "ok", sent
                message = sent["message"]
                event_page = await asyncio.wait_for(waiting, 3)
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

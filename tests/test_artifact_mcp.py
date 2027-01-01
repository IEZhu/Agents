"""Production artifact tool metadata, untouched inputs and authenticated transport."""
import copy
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import logging
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from mcp.types import CallToolRequest, CallToolRequestParams
import pytest

import src.server as server
from src.artifacts import tools
from src.artifacts.service import ArtifactService, REQUEST_MODELS
from src.artifacts.store import ArtifactError
from src.daemon.app import create_app
from src.daemon.workspaces import WorkspaceMismatch, WorkspaceRegistry
from src.engine import config as engine_config
from src.local_inference.config import OwnerConfig
from src.local_inference.service import LocalInferenceService
from src.schemas.artifacts import MAX_WORKSPACE_CHARS
from src.schemas.subagent import PreparedPackage
from src.workmap.store import WorkmapStore
from tests.service_ready import service_ready
from tests.test_artifact_service import reference
from tests.test_subagent import request, report, worker_tree, write_mdc
from tests.test_subagent_artifacts import artifact_worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_artifacts import manifest as sealed_manifest
from tests.test_workmap_binding import TASK, settle_map_code, two_roots  # noqa: F401  (fixture)
from tests.test_workspace_mismatch import linked_worktree

TOKEN = "artifact-mcp-private-http-token" * 3
# The readers that take a workspace (#1092); the writers resolve the connection's alone.
READERS = ("artifact_manifest_get", "artifact_read", "artifact_manifest_verify")
VALID = {
    "artifact_publish": {"name": "input.txt", "content": "sentinel-private-body"},
    "artifact_manifest_create": {"task_id": "task-1", "entries": [
        {"artifact_id": "art_" + "a" * 64, "sha256": "a" * 64, "purpose": "Shared data"}]},
    "artifact_manifest_get": {"manifest_id": "manifest_" + "a" * 32, "manifest_sha256": "b" * 64},
    "artifact_manifest_verify": {"manifest_id": "manifest_" + "a" * 32, "manifest_sha256": "b" * 64},
    "artifact_manifest_release": {"manifest_id": "manifest_" + "a" * 32, "manifest_sha256": "b" * 64},
    "artifact_read": {"manifest_id": "manifest_" + "a" * 32, "manifest_sha256": "b" * 64,
                      "artifact_id": "art_" + "a" * 64},
}


def runtime(port):
    mcp = server._WorkerInputMCP("artifact transport", host="127.0.0.1", port=port,
                                stateless_http=True, json_response=True)
    tools.register_tools(mcp, server.TOOL_HINTS)
    for name in ("get_subagent_context", "validate_subagent_result"):
        mcp.add_tool(getattr(server, name), **server.TOOL_HINTS[name])
    return mcp, None


@asynccontextmanager
async def application(tmp_path, *, bound=True):
    """The daemon over ASGI; ``bound=False`` sends no X-Agents-Workspace, a connection with no project."""
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    registry = WorkspaceRegistry((tmp_path / "daemon").resolve())
    identity = registry.register(repo)
    artifacts = ArtifactService((tmp_path / "artifact-store").resolve())
    local = LocalInferenceService(tmp_path / "local", config=OwnerConfig())
    app = create_app(registry.directory, TOKEN, runtime_loader=runtime,
                     local_inference_service=local, artifact_service=artifacts)
    async with app.router.lifespan_context(app):
        await service_ready(app.state.service)
        assert app.state.service.state == "ready"
        headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream"}
        if bound:
            headers["X-Agents-Workspace"] = identity
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765",
                                     headers=headers) as http:
            yield http, artifacts, app, repo.resolve()


async def rpc(http, name, arguments=None, **options):
    response = await http.post("/mcp", json={"jsonrpc": "2.0", "id": str(uuid4()),
        "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}, **options)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def value(result):
    assert not result.get("isError"), result
    parsed = json.loads(result["content"][0]["text"])
    assert parsed == result["structuredContent"]
    return parsed


async def pinned(http, body="sentinel-exact-shared-artifact-body"):
    artifact = value(await rpc(http, "artifact_publish", {"name": "data.txt", "content": body}))["data"]
    manifest = value(await rpc(http, "artifact_manifest_create", {"task_id": "task-1", "entries": [
        {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "purpose": "Exact shared input"}]}))["data"]
    return artifact, manifest


async def bridged(http, name, arguments, roots):
    """A tools/call as bridge/stdio.mjs forwards it for a client that declares MCP roots.

    That bridge serves several sessions and has no project of its own: a call naming its workspace,
    or any call while the client has a single root, is registered with the client's roots and bound
    to it for that one request; with several roots any other call goes unbound.
    """
    options = {}
    selected = arguments.get("workspace") or (str(roots[0]) if len(roots) == 1 else None)
    if selected:
        registered = await http.post("/workspaces", json={"path": selected,
                                                          "roots": [root.as_uri() for root in roots]})
        assert registered.status_code == 200, registered.text
        options["headers"] = {"X-Agents-Workspace": registered.json()["workspace_id"]}
    return await rpc(http, name, arguments, **options)


def projects(tree):
    """Two projects, each marked by its own CLAUDE.md, as the MCP roots of one client."""
    roots = []
    for name in ("project-a", "project-b"):
        root = tree / name
        root.mkdir()
        (root / "CLAUDE.md").write_text("# Project\n", encoding="utf-8")
        roots.append(root.resolve())
    return roots


def stdio_roots(*roots):
    """A stdio MCP context whose client declares ``roots`` as its MCP roots."""
    return SimpleNamespace(session=SimpleNamespace(
        check_client_capability=lambda _: True,
        list_roots=AsyncMock(return_value=SimpleNamespace(roots=[SimpleNamespace(uri=root.as_uri())
                                                                 for root in roots]))))


def data(answer):
    """The data of an artifact tool's answer, which must be ok."""
    assert answer["status"] == "ok", answer
    return answer["data"]


def printed_reads(context_path):
    """Each artifact_read call a stored package prints, as the arguments it names, exactly as written."""
    calls = []
    for line in Path(context_path).read_text(encoding="utf-8").splitlines():
        if line.startswith("artifact_read("):
            pairs = re.findall(r'(\w+)=("(?:[^"\\]|\\.)*"|\d+)', line[len("artifact_read("):-1])
            # Rebuilt from what was parsed, the line is unchanged: no argument was skipped.
            assert line == "artifact_read(" + ", ".join(f"{key}={raw}" for key, raw in pairs) + ")", line
            calls.append({key: json.loads(raw) for key, raw in pairs})
    return calls


@pytest.mark.asyncio
async def test_all_six_production_schemas_and_exact_tool_hints():
    listed = {tool.name: tool for tool in await server.mcp.list_tools()}
    readers = {"artifact_manifest_get", "artifact_read", "artifact_manifest_verify"}
    for name in tools.TOOL_NAMES:
        tool = listed[name]
        assert tool.title and tool.annotations.title == tool.title
        assert tool.annotations.readOnlyHint is (name in readers)
        assert tool.annotations.openWorldHint is False
        assert tool.annotations.idempotentHint is (name != "artifact_manifest_create")
        if name not in readers:
            assert tool.annotations.destructiveHint is (name == "artifact_manifest_release")
        assert set(tool.inputSchema["properties"]) == set(REQUEST_MODELS[name].model_fields)
        for prop in tool.inputSchema["properties"].values():
            assert prop["type"] in {"string", "integer", "array"}
            assert prop["description"] and not {"anyOf", "$ref", "enum"} & prop.keys()
        assert tool.outputSchema["type"] == "object"
    for name in ("get_subagent_context", "local_context_create"):
        prop = listed[name].inputSchema["properties"]["artifact_manifest"]
        assert prop["type"] == "object" and prop["description"]
        assert not {"anyOf", "$ref"} & prop.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", tools.TOOL_NAMES)
async def test_production_handler_rejects_unknown_artifact_fields_before_resolution(name, monkeypatch, caplog):
    async def unexpected(*args, **kwargs):
        pytest.fail("Malformed artifact arguments reached workspace resolution")
    monkeypatch.setattr(tools, "resolve_client_context", unexpected)
    caplog.set_level(logging.DEBUG)
    result = (await server.mcp._mcp_server.request_handlers[CallToolRequest](
        CallToolRequest(params=CallToolRequestParams(name=name,
            arguments={**VALID[name], "private_path": "sentinel-private-extra"})))).root
    assert result.isError and result.content[0].text == "Invalid artifact arguments."
    assert "sentinel-private" not in result.content[0].text + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name,updates", [
    ("artifact_publish", {"content": {"secret": "sentinel-private"}}),
    ("artifact_publish", {"name": 7}),
    ("artifact_manifest_create", {"entries": '[{"purpose":"sentinel-private"}]'}),
    ("artifact_manifest_create", {"ttl_seconds": True}),
    ("artifact_manifest_create", {"ttl_seconds": "30"}),
    ("artifact_manifest_create", {"entries": [{"artifact_id": "art_" + "a" * 64,
        "sha256": "a" * 64, "purpose": "sentinel-private", "required": 1}]}),
    ("artifact_manifest_create", {"entries": [{"artifact_id": "art_" + "a" * 64,
        "sha256": "a" * 64, "purpose": "data", "private": "sentinel-private"}]}),
    ("artifact_read", {"offset": True}),
    ("artifact_read", {"offset": "0"}),
    ("artifact_read", {"max_bytes": 4.0}),
    # A reader's workspace is text of at most MAX_WORKSPACE_CHARS; a writer takes none (#1092).
    ("artifact_read", {"workspace": 7}),
    ("artifact_manifest_get", {"workspace": True}),
    ("artifact_manifest_verify", {"workspace": "/" + "w" * MAX_WORKSPACE_CHARS}),
    ("artifact_publish", {"workspace": "/sentinel-private"}),
    ("artifact_manifest_create", {"workspace": "/sentinel-private"}),
    ("artifact_manifest_release", {"workspace": "/sentinel-private"}),
])
async def test_real_mcp_dispatch_preserves_strict_raw_artifact_types(name, updates, monkeypatch, caplog):
    async def unexpected(*args, **kwargs):
        pytest.fail("Malformed arguments reached a file service")
    monkeypatch.setattr(tools, "resolve_service", unexpected)
    caplog.set_level(logging.DEBUG)
    result = (await server.mcp._mcp_server.request_handlers[CallToolRequest](
        CallToolRequest(params=CallToolRequestParams(name=name, arguments={**VALID[name], **updates})))).root
    assert result.isError and result.content[0].text == "Invalid artifact arguments."
    assert "sentinel-private" not in result.content[0].text + caplog.text


@pytest.mark.asyncio
async def test_authenticated_asgi_artifact_lifecycle_workspace_isolation_and_exact_json_text(tmp_path):
    async with application(tmp_path) as (http, artifacts, app, root):
        denied = await http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 headers={"Authorization": "Bearer wrong"})
        assert denied.status_code == 401 and not artifacts.directory.exists()
        for header, code in (("", "workspace_required"), ("forged", "workspace_invalid")):
            refused = value(await rpc(http, "artifact_publish", VALID["artifact_publish"],
                headers={"X-Agents-Workspace": header}))
            assert refused["error"]["code"] == code and not artifacts.directory.exists()
        body = '{"instructions":["exact text"],"data":true}'
        artifact, manifest = await pinned(http, body)
        assert value(await rpc(http, "artifact_manifest_get", reference(manifest)))["data"] == manifest
        data = value(await rpc(http, "artifact_read", {**reference(manifest), "artifact_id": artifact["artifact_id"]}))["data"]
        assert data["text"] == body and data["eof"]
        assert value(await rpc(http, "artifact_manifest_verify", reference(manifest)))["data"]["verified"]
        (root / "capture.md").write_text("exact captured source", encoding="utf-8")
        captured = value(await rpc(http, "artifact_publish", {"name": "capture.md", "source_path": "capture.md"}))
        if os.name == "posix":
            assert captured["status"] == "ok"
        else:
            assert captured["error"]["code"] == "unsupported"
        other = tmp_path / "other"; other.mkdir()
        identity = app.state.service.registry.register(other)
        cross = value(await rpc(http, "artifact_read", {**reference(manifest), "artifact_id": artifact["artifact_id"]},
                                headers={"X-Agents-Workspace": identity}))
        assert cross["error"]["code"] == "artifact_unavailable"
        for _ in range(2):
            assert value(await rpc(http, "artifact_manifest_release", reference(manifest)))["data"]["released"]
        refused = value(await rpc(http, "artifact_read", {**reference(manifest), "artifact_id": artifact["artifact_id"]}))
        assert refused["error"]["code"] == "artifact_unavailable"


@pytest.mark.asyncio
async def test_preparation_uses_live_snapshot_and_retained_contract_without_inline_body(worker_tree, monkeypatch, caplog):
    write_mdc(worker_tree / "rules/subagents/rule-worker-artifacts.mdc",
              {"name": "worker-artifacts", "description": "Read pinned inputs completely"},
              "Use artifact_read for the exact pinned ID and SHA256 before reporting evidence.")
    def unexpected(*args, **kwargs):
        pytest.fail("Artifact transport or worker preparation attempted routing, history or tracing")
    for name in ("_readiness_problem", "load_persona", "route_persona", "HistoryWriter", "debug_log", "log_interaction", "get_langfuse"):
        monkeypatch.setattr(server, name, unexpected)
    monkeypatch.setattr(server.debug_logger, "AGENTS_DEBUG", True)
    caplog.set_level(logging.DEBUG)
    async with application(worker_tree) as (http, artifacts, app, root):
        body = "sentinel-exact-shared-artifact-body"
        artifact, manifest = await pinned(http, body)
        receipt = value(await rpc(http, "get_subagent_context", request(artifact_manifest=manifest)))
        assert receipt["delivery"] == "file", receipt
        text_context = Path(receipt["context_path"]).read_text(encoding="utf-8")
        assert manifest["sha256"] in text_context and artifact["artifact_id"] in text_context
        assert "artifact_read(" in text_context and body not in text_context
        package = value(await rpc(http, "get_subagent_context", request(
            artifact_manifest=manifest, delivery="inline", result_format="json")))
        assert package["status"] == "prepared", package
        assert package["contract"]["artifact_manifest"] == manifest
        assert "worker-artifacts" in package["descriptor"]["rules_loaded"]
        assert artifact["artifact_id"] in package["worker_context"]
        assert manifest["sha256"] in package["worker_context"]
        assert "artifact_read(" in package["worker_context"] and body not in package["worker_context"]
        result = report(PreparedPackage.model_validate(package))
        assert value(await rpc(http, "validate_subagent_result", {"contract": package["contract"], "result": result}))["valid"]
        wrong_task = value(await rpc(http, "get_subagent_context", request(task_id="different", artifact_manifest=manifest)))
        assert wrong_task["status"] == "error" and "worker_context" not in wrong_task
        forged = copy.deepcopy(manifest)
        forged["entries"][0]["artifact"]["name"] = "forged.txt"
        unsigned = {key: item for key, item in forged.items() if key != "sha256"}
        forged["sha256"] = hashlib.sha256(json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        refused = value(await rpc(http, "get_subagent_context", request(artifact_manifest=forged)))
        assert refused["status"] == "error" and "worker_context" not in refused
        assert "forged.txt" not in json.dumps(refused)
        other = worker_tree / "other"; other.mkdir()
        identity = app.state.service.registry.register(other)
        cross = value(await rpc(http, "get_subagent_context", request(artifact_manifest=manifest),
                                headers={"X-Agents-Workspace": identity}))
        assert cross["status"] == "error" and "worker_context" not in cross
        assert value(await rpc(http, "artifact_manifest_release", reference(manifest)))["status"] == "ok"
        released = value(await rpc(http, "get_subagent_context", request(artifact_manifest=manifest)))
        assert released["status"] == "error" and "worker_context" not in released
        # Structural output validation remains distinct from fresh evidence authorization.
        assert value(await rpc(http, "validate_subagent_result", {"contract": package["contract"], "result": result}))["valid"]
        assert value(await rpc(http, "artifact_manifest_verify", reference(manifest)))["status"] == "error"
        assert body not in caplog.text and not (root / "history.md").exists()


@pytest.mark.asyncio
async def test_preparation_without_artifacts_never_resolves_artifact_storage(worker_tree, monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("Artifact-free worker preparation resolved artifact storage")
    monkeypatch.setattr(tools, "verify_preparation", unexpected)
    content, structured = await server.mcp.call_tool("get_subagent_context", request(delivery="inline"))
    assert structured["status"] == "prepared" and json.loads(content[0].text) == structured
    assert "artifact_manifest" not in structured["contract"]


@pytest.mark.asyncio
async def test_generated_output_manifest_roundtrip_keeps_original_input_contract(worker_tree):
    write_mdc(worker_tree / "rules/subagents/rule-worker-artifacts.mdc",
              {"name": "worker-artifacts", "description": "Read pinned input and return output references"},
              "Read required inputs with artifact_read; publish outputs only within assigned scope.")
    async with application(worker_tree) as (http, artifacts, app, root):
        _, input_manifest = await pinned(http, "original task input")
        package = value(await rpc(http, "get_subagent_context", request(
            artifact_manifest=input_manifest, scope=["Read input and publish a generated report artifact."],
            delivery="inline", result_format="json")))
        assert package["status"] == "prepared", package
        retained = copy.deepcopy(package["contract"])
        output, output_manifest = await pinned(http, "exact generated report: αβγ")
        uri = f"artifact://{output_manifest['manifest_id']}/{output_manifest['sha256']}/{output['artifact_id']}"
        result = report(PreparedPackage.model_validate(package))
        result["artifacts"] = [{"path": uri, "purpose": "Generated report"}]
        assert value(await rpc(http, "validate_subagent_result", {"contract": retained, "result": result}))["valid"]
        manifest_id, manifest_sha256, artifact_id = uri.removeprefix("artifact://").split("/")
        output_ref = {"manifest_id": manifest_id, "manifest_sha256": manifest_sha256}
        retrieved = value(await rpc(http, "artifact_manifest_get", output_ref))["data"]
        assert retrieved["task_id"] == retained["task_id"]
        assert retrieved["workspace_sha256"] == input_manifest["workspace_sha256"]
        assert retrieved["entries"][0]["artifact"]["artifact_id"] == artifact_id
        read = value(await rpc(http, "artifact_read", {**output_ref, "artifact_id": artifact_id}))["data"]
        assert read["text"] == "exact generated report: αβγ" and read["eof"]
        assert value(await rpc(http, "artifact_manifest_verify", output_ref))["data"]["verified"]
        assert retained == package["contract"] and retained["artifact_manifest"] == input_manifest
        assert output_manifest["manifest_id"] != input_manifest["manifest_id"]
        assert value(await rpc(http, "artifact_manifest_release", output_ref))["status"] == "ok"
        assert value(await rpc(http, "artifact_manifest_verify", reference(input_manifest)))["data"]["verified"]


@pytest.mark.asyncio
async def test_a_package_prepared_with_a_workspace_is_read_over_an_unbound_connection(artifact_worker_tree):
    """#1092: preparation pins the work-map inputs in the workspace it names, so the read it prints names it.

    A bridge serving several sessions binds only a call that names its workspace. Its worker,
    reading with the exact call the package prints, must reach the inputs the call pinned.
    """
    roots = projects(artifact_worker_tree)
    project = roots[1]
    WorkmapStore(project).apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "map-code", "title": "Map the code"},
        {"op": "add_node", "id": "write", "title": "Write it"},
        {"op": "add_edge", "from": "write", "to": "map-code", "type": "depends_on"}])
    settle_map_code(project, "mapped code")
    async with application(artifact_worker_tree, bound=False) as (http, _artifacts, _app, _repo):
        receipt = value(await bridged(http, "get_subagent_context", request(
            workmap_node="write", workmap_inputs=["map-code"], workspace=str(project)), roots))
        assert receipt["status"] == "prepared", receipt
        [call] = printed_reads(receipt["context_path"])
        read = value(await bridged(http, "artifact_read", call, roots))
        assert read["status"] == "ok", read
        assert read["data"]["text"] == "mapped code" and read["data"]["eof"] is True
        assert call["workspace"] == str(project)
        # The same call without its workspace goes unbound, which is what the worker met before.
        unnamed = {key: item for key, item in call.items() if key != "workspace"}
        assert value(await bridged(http, "artifact_read", unnamed, roots))["error"]["code"] == "workspace_required"
        pinned_manifest = {"manifest_id": call["manifest_id"], "manifest_sha256": call["manifest_sha256"],
                           "workspace": call["workspace"]}
        manifest = value(await bridged(http, "artifact_manifest_get", pinned_manifest, roots))
        assert manifest["data"]["entries"][0]["artifact"]["artifact_id"] == call["artifact_id"]
        assert value(await bridged(http, "artifact_manifest_verify", pinned_manifest, roots))["data"]["verified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", READERS)
async def test_a_reader_refuses_a_workspace_outside_the_registered_root(name, worker_tree):
    """A reader refuses another repository's path as get_subagent_context and workmap_update do (#576)."""
    async with application(worker_tree) as (http, _artifacts, _app, root):
        artifact, manifest = await pinned(http)
        arguments = reference(manifest)
        if name == "artifact_read":
            arguments["artifact_id"] = artifact["artifact_id"]
        other = worker_tree / "other"
        other.mkdir()
        refused = value(await rpc(http, name, {**arguments, "workspace": str(other)}))
        assert refused == {"schema": "agents-core/artifacts/1", "status": "error", "error": {
            "code": "workspace_mismatch", "message": str(WorkspaceMismatch(root, str(other))), "retryable": False}}
        preparation = value(await rpc(http, "get_subagent_context", request(workmap_node="stage",
                                                                            workspace=str(other))))
        assert preparation["errors"][0]["code"] == "workspace_mismatch", preparation
        # The same refusal; preparation's diagnostics cut a message at 240 characters.
        assert refused["error"]["message"].startswith(preparation["errors"][0]["message"])
        inside = root / "nested"
        inside.mkdir()
        for named in (str(root), str(inside), None):
            answered = value(await rpc(http, name, {**arguments, **({"workspace": named} if named else {})}))
            assert answered["status"] == "ok", (named, answered)


@pytest.mark.asyncio
async def test_a_callers_manifest_is_read_over_an_unbound_connection(artifact_worker_tree):
    """#1092 review: a caller's own manifest is verified in the workspace the call names, and each
    read the package prints names it, as it does for the inputs the server pins.

    The manifest was made while the client had one root, which the bridge binds by itself. With a
    second root the bridge binds only a call that names its workspace, so the read must name it.
    """
    roots = projects(artifact_worker_tree)
    project = roots[1]
    async with application(artifact_worker_tree, bound=False) as (http, _artifacts, _app, _repo):
        artifact = value(await bridged(http, "artifact_publish",
                                       {"name": "data.txt", "content": "caller input"}, [project]))["data"]
        manifest = value(await bridged(http, "artifact_manifest_create", {"task_id": "task-1", "entries": [
            {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "purpose": "Caller input"}]},
            [project]))["data"]
        receipt = value(await bridged(http, "get_subagent_context",
                                      request(artifact_manifest=manifest, workspace=str(project)), roots))
        assert receipt["status"] == "prepared", receipt
        [call] = printed_reads(receipt["context_path"])
        read = value(await bridged(http, "artifact_read", call, roots))
        assert read["status"] == "ok", read
        assert read["data"]["text"] == "caller input" and read["data"]["eof"] is True
        assert call["workspace"] == str(project)


@pytest.mark.asyncio
async def test_a_callers_manifest_meets_the_workspace_check_of_its_reads(artifact_worker_tree):
    """#1092 review: over a bound connection a workspace outside the registered root is refused for
    a caller's manifest as for a read, and a workspace inside it is named in each printed read."""
    async with application(artifact_worker_tree) as (http, _artifacts, _app, root):
        _, manifest = await pinned(http, "caller input")
        other = artifact_worker_tree / "other"
        other.mkdir()
        refused = value(await rpc(http, "get_subagent_context",
                                  request(artifact_manifest=manifest, workspace=str(other))))
        assert refused["status"] == "error", refused
        assert [(error["code"], error["path"]) for error in refused["errors"]] == [
            ("workspace_mismatch", "$.workspace")], refused
        inside = root / "nested"
        inside.mkdir()
        for named in (str(root), str(inside)):
            receipt = value(await rpc(http, "get_subagent_context",
                                      request(artifact_manifest=manifest, workspace=named)))
            assert receipt["status"] == "prepared", (named, receipt)
            [call] = printed_reads(receipt["context_path"])
            assert call["workspace"] == named
            assert value(await rpc(http, "artifact_read", call))["data"]["text"] == "caller input"


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True], ids=["manifest", "manifest-and-node"])
async def test_a_callers_manifest_over_stdio_is_read_in_the_root_named(artifact_worker_tree, two_roots, bound):
    """#1092 review: over stdio with several MCP roots a caller's manifest is verified in the root
    the call names, with or without workmap_node, and each read the package prints names it."""
    ctx, (_, second) = two_roots
    alone = stdio_roots(second)  # the client while it had this one root, which it selects by itself
    artifact = data(await tools.artifact_publish(name="data.txt", content="caller input", ctx=alone))
    manifest = data(await tools.artifact_manifest_create(task_id=TASK, entries=[
        {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "purpose": "Caller input"}],
        ctx=alone))
    extra = {}
    if bound:
        applied = json.loads(await server.workmap_update(task_id=TASK, ops=[
            {"op": "add_node", "id": "map-code", "title": "Map the code"}], ctx=ctx, workspace=str(second)))
        assert applied["status"] == "applied", applied
        extra["workmap_node"] = "map-code"
    receipt = (await server.get_subagent_context(**request(artifact_manifest=manifest, **extra), ctx=ctx,
                                                 workspace=str(second))).model_dump(mode="json")
    assert receipt["status"] == "prepared", receipt
    [call] = printed_reads(receipt["context_path"])
    assert data(await tools.artifact_read(**call, ctx=ctx))["text"] == "caller input"
    assert call["workspace"] == str(second)


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [7, True, "/" + "w" * MAX_WORKSPACE_CHARS])
async def test_preparation_refuses_a_workspace_no_reader_takes_before_resolving_it(worker_tree, monkeypatch,
                                                                                   workspace):
    """#1092 review: the MCP dispatch keeps the argument as sent, and preparation checks it as the
    readers check theirs before it finds a map, pins inputs or verifies a manifest."""
    async def unexpected(*args, **kwargs):
        pytest.fail("A workspace no reader takes reached resolution")
    monkeypatch.setattr(server.workmap_binding, "prepare", unexpected)
    monkeypatch.setattr(tools, "verify_preparation", unexpected)
    for extra in ({}, {"workmap_node": "map-code"}, {"artifact_manifest": sealed_manifest(task_id=TASK)}):
        content, structured = await server.mcp.call_tool("get_subagent_context", request(workspace=workspace, **extra))
        assert json.loads(content[0].text) == structured
        assert [(error["code"], error["path"]) for error in structured["errors"]] == [
            ("workspace_invalid", "$.workspace")], (extra, structured)


async def published(ctx, text):
    """An artifact and its manifest published through the stdio tools with ``ctx``."""
    artifact = data(await tools.artifact_publish(name="data.txt", content=text, ctx=ctx))
    manifest = data(await tools.artifact_manifest_create(task_id=TASK, entries=[
        {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "purpose": "Stdio input"}], ctx=ctx))
    return artifact, manifest


@pytest.mark.asyncio
@pytest.mark.parametrize("name", READERS)
async def test_a_reader_over_stdio_reads_only_inside_the_clients_roots(artifact_worker_tree, two_roots, name):
    """#1092 review: over stdio a reader's workspace is checked against the client's MCP roots on
    each call and never pinned: the root it names is read, a path outside every root answers
    workspace_invalid, and a later call that names none still meets two roots."""
    ctx, (first, second) = two_roots
    artifact, manifest = await published(stdio_roots(second), "stdio input")
    arguments = reference(manifest)
    if name == "artifact_read":
        arguments["artifact_id"] = artifact["artifact_id"]
    reader = getattr(tools, name)
    assert data(await reader(**arguments, ctx=ctx, workspace=str(second)))
    outside = artifact_worker_tree / "outside"
    outside.mkdir()
    refused = await reader(**arguments, ctx=ctx, workspace=str(outside))
    assert refused["status"] == "error" and refused["error"]["code"] == "workspace_invalid", refused
    assert (await reader(**arguments, ctx=ctx))["error"]["code"] == "workspace_required"
    assert (await reader(**arguments, ctx=ctx, workspace=str(first)))["error"]["code"] == "artifact_unavailable"
    assert data(await reader(**arguments, ctx=ctx, workspace=str(second)))


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["AGENTS_CLIENT_REPO_ROOT", "CLAUDE_PROJECT_DIR"], ids=["override", "no-roots"])
async def test_a_reader_over_stdio_with_a_pinned_root_ignores_its_workspace(artifact_worker_tree, two_roots,
                                                                            monkeypatch, pin):
    """#1092 review: a stdio session whose root is pinned, by AGENTS_CLIENT_REPO_ROOT even for a
    client with roots or by a client that declares none, ignores a reader's workspace as it
    ignores preparation's: naming another project reads none of its manifests, and a package
    prepared with that name prints it and still reads its own inputs."""
    roots_ctx, (first, second) = two_roots
    artifact, foreign = await published(stdio_roots(second), "other project")
    monkeypatch.setenv(pin, str(first))
    engine_config._reset_client_repo_root_cache()
    ctx = roots_ctx if pin == "AGENTS_CLIENT_REPO_ROOT" else SimpleNamespace(
        session=SimpleNamespace(check_client_capability=lambda _: False))
    read = await tools.artifact_read(**reference(foreign), artifact_id=artifact["artifact_id"], ctx=ctx,
                                     workspace=str(second))
    assert read["status"] == "error" and read["error"]["code"] == "artifact_unavailable", read
    _, own = await published(ctx, "own input")
    receipt = (await server.get_subagent_context(**request(artifact_manifest=own), ctx=ctx,
                                                 workspace=str(second))).model_dump(mode="json")
    assert receipt["status"] == "prepared", receipt
    [call] = printed_reads(receipt["context_path"])
    assert call["workspace"] == str(second)
    assert data(await tools.artifact_read(**call, ctx=ctx))["text"] == "own input"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", READERS)
async def test_a_workspace_binds_no_unbound_connection_without_a_bridge(tmp_path, name):
    """#1092 review: over HTTP only the bridge turns a named workspace into a registration; sent
    straight to the daemon, the argument binds nothing and no artifact store is created."""
    async with application(tmp_path, bound=False) as (http, artifacts, _app, root):
        refused = value(await rpc(http, name, {**VALID[name], "workspace": str(root)}))
        assert refused["status"] == "error" and refused["error"]["code"] == "workspace_required", refused
        assert not artifacts.directory.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", READERS)
async def test_a_reader_accepts_a_linked_worktree_the_owner_registered(tmp_path, name):
    """#1092 review: a linked worktree outside the registered root is covered once the owner
    registered it as a checkout of that workspace, as for the other workspace-scoped tools."""
    async with application(tmp_path) as (http, _artifacts, app, root):
        artifact, manifest = await pinned(http)
        arguments = reference(manifest)
        if name == "artifact_read":
            arguments["artifact_id"] = artifact["artifact_id"]
        worktree = linked_worktree(root, tmp_path / "worktree")
        refused = value(await rpc(http, name, {**arguments, "workspace": str(worktree)}))
        assert refused["status"] == "error" and refused["error"]["code"] == "workspace_mismatch", refused
        app.state.service.registry.register(root, physical_root=worktree)
        for named in (str(worktree), str(worktree / "src")):
            answered = value(await rpc(http, name, {**arguments, "workspace": named}))
            assert answered["status"] == "ok", (named, answered)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["workspace_mismatch", "workspace_invalid", "workspace_unsafe"])
async def test_a_refused_workspace_is_reported_at_the_workspace(worker_tree, monkeypatch, code):
    """Over stdio with MCP roots the same refusal has another code than over HTTP."""
    async def refused(ctx, manifest, workspace=None):
        raise ArtifactError(code, "refused")

    monkeypatch.setattr(tools, "verify_preparation", refused)
    arguments = request(artifact_manifest=sealed_manifest())
    named = (await server.get_subagent_context(**arguments, workspace="/work/elsewhere")).model_dump()
    assert [(error["code"], error["path"]) for error in named["errors"]] == [(code, "$.workspace")]
    unnamed = (await server.get_subagent_context(**arguments)).model_dump()
    assert [(error["code"], error["path"]) for error in unnamed["errors"]] == [(code, "$.artifact_manifest")]

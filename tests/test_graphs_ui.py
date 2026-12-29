"""Web UI routes for Domain Graphs (/ui/api/graphs/*) and reverse links on /ui/api/workmap/node."""
from __future__ import annotations

import asyncio

import httpx
import pytest
import pytest_asyncio

from src.daemon.app import create_app
from src.daemon.workspaces import WorkspaceRegistry
from src.graphs.store import GraphStore
from src.workmap.store import WorkmapStore

TOKEN = "s" * 48
UI = {"X-Agents-UI": "1", "Origin": "http://127.0.0.1:8765"}


@pytest_asyncio.fixture
async def daemon(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    wm = WorkmapStore(project)
    wm.apply("cancer-task", [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Research"},
        {"op": "add_node", "id": "stage-1", "title": "Check pathway"},
    ])
    wm.record_prepared("cancer-task", "stage-1", contract_revision="b" * 64, attempt_id="1", complexity=None)

    gs = GraphStore(project)
    gs.apply("cancer-graph", [
        {"op": "init", "title": "Cancer Graph", "preset": "research"},
        {"op": "add_node", "id": "kras", "type": "entity", "title": "KRAS G12C", "level": "V2"},
        {"op": "add_node", "id": "hyp", "type": "hypothesis", "title": "Combo works", "level": "V0"},
        {"op": "add_edge", "from": "kras", "to": "hyp", "type": "supports"},
        {"op": "link_workmap", "task_id": "cancer-task", "workmap_node": "stage-1",
         "targets": ["hyp"], "relation": "investigates"},
    ])

    registry = WorkspaceRegistry(tmp_path / "service")
    ws_id = registry.register(project)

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
            code = (await http.post("/admin/ui/code", headers={"Authorization": "Bearer " + TOKEN})).json()["code"]
            assert (await http.post("/ui/api/session", json={"code": code}, headers=UI)).status_code == 200
            yield http, app.state.service, ws_id


@pytest.mark.asyncio
async def test_graphs_ui_list_graph_node_and_workmap_reverse_links(daemon):
    http, service, ws_id = daemon

    # Missing X-Agents-UI header is refused.
    assert (await http.get("/ui/api/graphs/list")).status_code == 403

    # Passive read does not bump last_activity.
    before = service.last_activity
    listed = await http.get("/ui/api/graphs/list", headers=UI)
    assert listed.status_code == 200
    assert service.last_activity == before
    body = listed.json()
    assert len(body["workspaces"]) == 1
    assert body["workspaces"][0]["graphs"][0]["graph_id"] == "cancer-graph"

    # Graph endpoint carries live workmap overlay and frontier flags.
    graph_res = await http.get(f"/ui/api/graphs/graph?workspace={ws_id}&graph_id=cancer-graph", headers=UI)
    assert graph_res.status_code == 200
    gdata = graph_res.json()
    hyp = next(n for n in gdata["nodes"] if n["id"] == "hyp")
    assert "active_work" in hyp["flags"]
    assert hyp["workmaps"][0]["task_id"] == "cancer-task"
    assert hyp["workmaps"][0]["status"] == "prepared"

    # Workspace-less lookup resolves across registered workspaces.
    by_id = await http.get("/ui/api/graphs/graph?graph_id=cancer-graph", headers=UI)
    assert by_id.status_code == 200 and by_id.json()["candidates"] == 1

    # Node endpoint returns outgoing/incoming and live workmaps.
    node_res = await http.get(f"/ui/api/graphs/node?workspace={ws_id}&graph_id=cancer-graph&node=hyp", headers=UI)
    assert node_res.status_code == 200 and node_res.json()["node"]["id"] == "hyp"

    # Workmap node endpoint surfaces reverse domain_graphs links.
    wm_node = await http.get(
        f"/ui/api/workmap/node?workspace={ws_id}&task_id=cancer-task&node=stage-1", headers=UI)
    assert wm_node.status_code == 200
    dg_links = wm_node.json()["domain_graphs"]
    assert len(dg_links) == 1 and dg_links[0]["graph_id"] == "cancer-graph"
    assert dg_links[0]["nodes"][0]["id"] == "hyp"

    # POST is refused with 405.
    post = await http.post("/ui/api/graphs/list", headers=UI)
    assert post.status_code == 405


@pytest.mark.asyncio
async def test_graphs_ui_lists_graph_with_large_init_record_over_4kb(tmp_path):
    project = tmp_path / "biginit"
    project.mkdir()
    gs = GraphStore(project)
    node_types = {
        f"ntype_{i}": {"label": f"Custom Node Type Label {i} " + ("x" * 18), "role": "concept",
                       "required_attrs": [f"attr_{i}_a", f"attr_{i}_b", f"attr_{i}_c"]}
        for i in range(12)
    }
    edge_types = {
        f"etype_{i}": {"label": f"Custom Edge Type Label {i} " + ("y" * 18), "polarity": "neutral",
                       "directed": True, "style": "solid"}
        for i in range(12)
    }
    gs.apply("wide-schema", [
        {"op": "init", "title": "Wide Schema " + ("Z" * 80), "summary": "S" * 280,
         "node_types": node_types, "edge_types": edge_types},
        {"op": "add_node", "id": "item-1", "type": "ntype_0", "title": "First",
         "attrs": {"attr_0_a": "1", "attr_0_b": "2", "attr_0_c": "3"}},
    ])
    log_path = gs._file_path("wide-schema")
    first_line = log_path.read_bytes().split(b"\n", 1)[0]
    assert len(first_line) > 4096

    from src.graphs import web as graphs_web
    listed = graphs_web.list_graphs(gs, graphs_web.GraphFoldCache())
    assert listed["total"] == 1 and listed["skipped"] == 0
    assert listed["graphs"][0]["graph_id"] == "wide-schema"


def test_graphs_ui_html_svg_visibility_keyboard_access_and_error_guards():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "src/daemon/flows_ui.html").read_text(encoding="utf-8")
    # SVG visibility must manipulate the hidden attribute, never svg.hidden.
    assert "svg.hidden" not in html
    assert 'svg.removeAttribute("hidden")' in html
    assert 'svg.setAttribute("hidden", "")' in html
    # Node cards provide keyboard focus, role=button, aria-pressed, and Enter/Space activation.
    assert 'role: "button"' in html and 'tabindex: "0"' in html and 'event.key === "Enter"' in html
    # Visible error container and explicit-vs-poll generation guards exist.
    assert 'id="dg-error"' in html and "dg.selectGen" in html and "dg.loadingExplicit" in html

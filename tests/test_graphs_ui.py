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


def test_graphs_ui_dom_keyboard_svg_visibility_races_and_errors():
    """Execute the Graphs tab JS in Node against a stub DOM and scripted fetch responses."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")

    page = Path(__file__).resolve().parents[1] / "src/daemon/flows_ui.html"
    driver = r"""
import { readFileSync } from "node:fs";
import vm from "node:vm";

const html = readFileSync(process.argv[1], "utf8");
const script = html.match(/<script nonce="\{\{NONCE\}\}">([\s\S]*?)<\/script>/)[1];

const markupClasses = new Map();
const markupAttrs = new Map();
for (const [tag] of html.replace(/<script[\s\S]*?<\/script>/g, "").matchAll(/<[a-z][^>]*\sid="[^"]+"[^>]*>/g)) {
  const id = tag.match(/\sid="([^"]+)"/)[1];
  const cls = tag.match(/\sclass="([^"]*)"/);
  markupClasses.set(id, cls ? cls[1].split(/\s+/).filter(Boolean) : []);
  const attrs = {};
  for (const m of tag.matchAll(/\s([a-zA-Z0-9_-]+)(?:="([^"]*)")?/g)) {
    if (m[1] !== "id" && m[1] !== "class") attrs[m[1]] = m[2] ?? "";
  }
  markupAttrs.set(id, attrs);
}

const elements = new Map();
const filterChips = [];
for (const m of html.matchAll(/<button[^>]*data-filter="([^"]+)"[^>]*>/g)) {
  filterChips.push(m[1]);
}

function makeEl(id = "", tag = "", isSvg = false) {
  const classes = new Set(markupClasses.get(id) || []);
  const handlers = {};
  const self = {
    id, tag, isSvg, attrs: { ...(markupAttrs.get(id) || {}) }, classes, children: [], dataset: {}, style: {}, value: "",
    textContent: "", className: "", disabled: false, href: "", type: "", handlers, focused: 0,
    classList: {
      add: (...ns) => ns.forEach((n) => classes.add(n)),
      remove: (...ns) => ns.forEach((n) => classes.delete(n)),
      contains: (n) => classes.has(n),
      toggle: (n, on) => ((on ?? !classes.has(n)) ? classes.add(n) : classes.delete(n)),
    },
    addEventListener(type, fn) { (handlers[type] = handlers[type] || []).push(fn); },
    dispatch(type, event = {}) {
      for (const fn of handlers[type] || []) fn(event);
    },
    appendChild(child) { self.children.push(child); return child; },
    append(...kids) { self.children.push(...kids); },
    replaceChildren(...kids) { self.children = [...kids]; },
    setAttribute(name, val) {
      self.attrs[name] = String(val);
      if (name.startsWith("data-")) {
        const camel = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        self.dataset[camel] = String(val);
      }
      if (name === "id" && !elements.has(val)) elements.set(val, self);
    },
    removeAttribute(name) { delete self.attrs[name]; },
    getAttribute(name) { return name in self.attrs ? self.attrs[name] : null; },
    hasAttribute(name) { return name in self.attrs; },
    contains(node) { return node === self || self.children.some((c) => c && c.contains && c.contains(node)); },
    closest(sel) {
      if (sel === ".dg-node" && (self.attrs.class || "").split(/\s+/).includes("dg-node")) return self;
      return null;
    },
    querySelector(sel) { return self.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        for (const c of n.children || []) {
          if (!c || typeof c !== "object") continue;
          if (sel === "option" && c.tag === "option") out.push(c);
          else if (sel === ".dg-node" && (c.attrs.class || "").split(/\s+/).includes("dg-node")) out.push(c);
          else if (sel === "a.dg-link" && c.tag === "a" && (c.className || "").split(/\s+/).includes("dg-link")) out.push(c);
          else if (sel === "[data-filter]" && "filter" in c.dataset) out.push(c);
          walk(c);
        }
      };
      walk(self);
      return out;
    },
    focus() { self.focused += 1; doc.activeElement = self; },
    scrollIntoView() {}, showModal() {}, close() {},
    get options() { return self.querySelectorAll("option"); },
    getBoundingClientRect: () => ({ width: 900, height: 600 }),
  };
  if (isSvg) {
    Object.defineProperty(self, "hidden", {
      get() { throw new Error("SVGElement.hidden must not be read"); },
      set() { throw new Error("SVGElement.hidden must not be set"); },
    });
  } else {
    Object.defineProperty(self, "hidden", {
      get() { return self.hasAttribute("hidden"); },
      set(val) { if (val) self.setAttribute("hidden", ""); else self.removeAttribute("hidden"); },
    });
  }
  return self;
}

const byId = (id) => {
  if (!elements.has(id)) elements.set(id, makeEl(id, id === "dg-svg" ? "svg" : "div", id === "dg-svg"));
  return elements.get(id);
};

// Seed #dg-filters children from markup so chip click listeners attach.
const filtersEl = byId("dg-filters");
for (const key of filterChips) {
  const btn = makeEl("", "button");
  btn.dataset.filter = key;
  btn.setAttribute("data-filter", key);
  filtersEl.appendChild(btn);
}

const doc = {
  activeElement: null,
  body: makeEl("body", "body"),
  documentElement: makeEl("html", "html"),
  getElementById: byId,
  createElement: (tag) => makeEl("", tag, false),
  createElementNS: (_ns, tag) => makeEl("", tag, true),
  createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
  querySelector: () => null,
  querySelectorAll: (sel) => (sel === "#dg-filters [data-filter]" ? filtersEl.children : []),
  addEventListener() {},
};

const graphA = {
  workspace: "ws-1", graph_id: "g-alpha", title: "Alpha Graph", summary: "First",
  topology: "network", revision: 3, updated: "2026-12-29T08:00:00Z",
  node_types: { entity: { label: "Entity", role: "entity" }, hypothesis: { label: "Hypothesis", role: "hypothesis" } },
  edge_types: { supports: { label: "Supports", polarity: "positive", directed: true, style: "solid" } },
  nodes: [
    { id: "kras", type: "entity", title: "KRAS G12C", state: "supported", level: "V2", degree: 1, flags: [],
      attrs: {}, aliases: [], refs: [], workmaps: [] },
    { id: "hyp", type: "hypothesis", title: "Combo works", state: "open", level: "V0", degree: 1,
      flags: ["active_work", "evidence_stale"], attrs: { arm: "A" }, aliases: ["H1"], refs: [],
      workmaps: [{ task_id: "cancer-task", workmap_node: "stage-1", relation: "investigates",
                   status: "prepared", level: null, disputed: false, sha_stale: true }] },
  ],
  edges: [{ from: "kras", to: "hyp", type: "supports", state: "open", level: "V1", polarity: "positive",
            directed: true, style: "solid", flags: [], summary: "Preclinical" }],
  workmaps: [{ task_id: "cancer-task", exists: true, closed: false, revision: 2 }],
  proposals: [],
};

const graphB = {
  ...graphA, graph_id: "g-beta", title: "Beta Graph", revision: 5,
  nodes: [{ id: "beta-n1", type: "entity", title: "Beta Node", state: "open", level: "V1", degree: 0,
            flags: [], attrs: {}, aliases: [], refs: [], workmaps: [] }],
  edges: [], workmaps: [], proposals: [],
};

const pending = new Map();
let failNextGraph = false;
async function fetchStub(url) {
  if (url === "/ui/api/session") return { status: 200, ok: true, json: async () => ({ status: "ok" }) };
  if (url.startsWith("/ui/api/graphs/list")) {
    return { status: 200, ok: true, json: async () => ({ workspaces: [{
      workspace: "ws-1", name: "Agents",
      graphs: [{ graph_id: "g-alpha", title: "Alpha Graph", nodes: 2, edges: 1 },
               { graph_id: "g-beta", title: "Beta Graph", nodes: 1, edges: 0 }],
    }] }) };
  }
  if (url.startsWith("/ui/api/graphs/graph")) {
    if (failNextGraph) {
      failNextGraph = false;
      return { status: 500, ok: false, statusText: "Server Error", json: async () => ({ error: "store offline" }) };
    }
    const q = new URL("http://127.0.0.1" + url).searchParams;
    const gid = q.get("graph_id");
    if (pending.has(gid)) {
      const data = await pending.get(gid);
      pending.delete(gid);
      return { status: 200, ok: true, json: async () => data };
    }
    return { status: 200, ok: true, json: async () => (gid === "g-beta" ? graphB : graphA) };
  }
  return { status: 200, ok: true, json: async () => ({}) };
}

const sandbox = {
  document: doc,
  window: { addEventListener() {}, location: { hash: "#graphs", origin: "http://127.0.0.1:8765", pathname: "/ui", search: "" } },
  location: { hash: "#graphs", origin: "http://127.0.0.1:8765", pathname: "/ui", search: "" },
  history: { replaceState() {}, pushState() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  fetch: fetchStub,
  URLSearchParams, URL, Date, Math, JSON, Set, Map, RegExp, Error, Promise, Array, Object, Number, String, Boolean,
  setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
  requestAnimationFrame: (fn) => fn(),
  console,
};
sandbox.window.document = doc;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(script, sandbox);

(async () => {
  // 1. Both #dg-svg and #dg-error start hidden from HTML markup; showGraphsPage unhides #dg-svg.
  const svg = byId("dg-svg");
  const errBox = byId("dg-error");
  const svgHiddenInitially = svg.hasAttribute("hidden");
  const errorHiddenInitially = errBox.hidden;
  await vm.runInContext('showGraphsPage({ workspace: "ws-1", graph: "g-alpha" })', sandbox);
  const svgHiddenAfterOpen = svg.hasAttribute("hidden");
  const errorHiddenAfterOpen = errBox.hidden;
  const overviewLinks = byId("dg-panel").querySelectorAll("a.dg-link").map((a) => a.href);

  // 2. Keyboard Enter selects 'hyp' node, updates aria-pressed, restores focus, renders workmapHash link.
  const hypCard = svg.querySelectorAll(".dg-node").find((n) => n.getAttribute("data-id") === "hyp");
  hypCard.focus();
  let enterPrevented = false;
  hypCard.dispatch("keydown", { key: "Enter", preventDefault() { enterPrevented = true; } });
  const afterEnterCard = svg.querySelectorAll(".dg-node").find((n) => n.getAttribute("data-id") === "hyp");
  const pressedAfterEnter = afterEnterCard.getAttribute("aria-pressed");
  const focusRestored = doc.activeElement && doc.activeElement.getAttribute("data-id");
  const panelLinks = byId("dg-panel").querySelectorAll("a.dg-link").map((a) => a.href);

  // 3. Keyboard Space deselects 'hyp' node.
  let spacePrevented = false;
  afterEnterCard.dispatch("keydown", { key: " ", preventDefault() { spacePrevented = true; } });
  const pressedAfterSpace = svg.querySelectorAll(".dg-node").find((n) => n.getAttribute("data-id") === "hyp").getAttribute("aria-pressed");

  // 4. Stale filter chip exists and clicking it dims non-stale nodes while keeping stale nodes active.
  const staleBtn = filtersEl.children.find((b) => b.dataset.filter === "evidence_stale");
  const hasStaleChip = Boolean(staleBtn);
  if (staleBtn) staleBtn.dispatch("click");
  const staleDimMap = Object.fromEntries(
    svg.querySelectorAll(".dg-node").map((n) => [n.getAttribute("data-id"), n.getAttribute("data-dim")])
  );
  if (staleBtn) staleBtn.dispatch("click"); // toggle off

  // 5. Competing requests: slow g-alpha resolves AFTER fast g-beta -> g-beta stays rendered!
  let resolveSlow;
  pending.set("g-alpha", new Promise((r) => { resolveSlow = r; }));
  const reqAlpha = vm.runInContext('openDomainGraph("ws-1", "g-alpha", false)', sandbox);
  await vm.runInContext('openDomainGraph("ws-1", "g-beta", false)', sandbox);
  const currentBeforeSlow = vm.runInContext("dg.data && dg.data.graph_id", sandbox);
  resolveSlow(graphA);
  await reqAlpha;
  const currentAfterSlow = vm.runInContext("dg.data && dg.data.graph_id", sandbox);

  // 6. Empty graph hides SVG via hidden attribute (never .hidden property).
  vm.runInContext("dg.data = null; renderDomainGraph();", sandbox);
  const svgHiddenWhenEmpty = svg.hasAttribute("hidden");

  // 7. Error banner transitions from hidden to visible on fetch failure through dgShowError / showGraphsPage.
  failNextGraph = true;
  await vm.runInContext('showGraphsPage({ workspace: "ws-1", graph: "g-beta" })', sandbox);
  const errorHiddenAfterFail = errBox.hidden;
  const errorAttrAfterFail = errBox.hasAttribute("hidden");
  const errorText = errBox.textContent;

  process.stdout.write(JSON.stringify({
    svgHiddenInitially, errorHiddenInitially, svgHiddenAfterOpen, errorHiddenAfterOpen, overviewLinks,
    enterPrevented, pressedAfterEnter, focusRestored, panelLinks, spacePrevented, pressedAfterSpace,
    hasStaleChip, staleDimMap, currentBeforeSlow, currentAfterSlow, svgHiddenWhenEmpty,
    errorHiddenAfterFail, errorAttrAfterFail, errorText,
  }) + "\n");
})().catch((err) => { console.error(err); process.exit(1); });
"""
    completed = subprocess.run([node, "--input-type=module", "-e", driver, str(page)],
                               capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert completed.returncode == 0, completed.stderr
    res = json.loads(completed.stdout)
    assert res["svgHiddenInitially"] is True and res["errorHiddenInitially"] is True
    assert res["svgHiddenAfterOpen"] is False and res["errorHiddenAfterOpen"] is True
    assert res["overviewLinks"] == ["#workmap/ws-1/cancer-task"]
    assert res["enterPrevented"] is True and res["pressedAfterEnter"] == "true"
    assert res["focusRestored"] == "hyp"
    assert res["panelLinks"] == ["#workmap/ws-1/cancer-task"]
    assert res["spacePrevented"] is True and res["pressedAfterSpace"] == "false"
    assert res["hasStaleChip"] is True
    assert res["staleDimMap"] == {"kras": "1", "hyp": "0"}
    assert res["currentBeforeSlow"] == "g-beta" and res["currentAfterSlow"] == "g-beta"
    assert res["svgHiddenWhenEmpty"] is True
    assert res["errorHiddenAfterFail"] is False and res["errorAttrAfterFail"] is False
    assert "store offline" in res["errorText"]

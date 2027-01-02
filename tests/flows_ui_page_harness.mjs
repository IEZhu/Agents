// Runs the flow editor page script (src/daemon/flows_ui.html) against a stub DOM and
// fetch, for tests/test_flows_ui_page.py. Usage: node flows_ui_page_harness.mjs PAGE SCENARIO
// Prints JSON: the sign-in requests made and whether the sign-in section is shown, or, for the
// "search" scenario, what the list shows after each step of the search sequence, or, for
// "persona_race", the Persona panel's state while a save and a navigation overlap, or, for
// "agents", what the Agents tab lists, finds and shows, and which listings the page requested, or,
// for "ui_panes" and "ui_signout", which pane and header controls show as items open and close, or,
// for "ui_history", how a flow's versions load after its text (#371), or,
// for "place", where itemPlace puts groups of given widths, or, for "ui_place", where the open
// item's group goes as the window is resized, or, for the "sync_*" scenarios (library sync, #170),
// what the header chip, the Sync page, its wizard and the editor's notice show and which
// /ui/api/sync requests the page sent, against a scripted API and timers the scenario fires, or, for
// the "autodev*" scenarios (#348), what the Autodev page shows and which /ui/api/autodev requests it sent, or,
// for the "landing_updates*" scenarios (#381), what the overview's Updates section shows and saves, or,
// for "memory" and "memory_codex" (#297), what the Memory tab lists, shows and sends, or, for
// "workmap_layout", what the Work map tab's pure helpers compute (layers, docking, lanes, the goal's
// connectors, categories, who acts, recorded verdicts, the critical path, level badges and words), or,
// for "workmap", what the Work map tab summarizes in its slots, draws, opens and polls from a #workmap
// link, and when it refits, or, for "workmap_signout", that a revoked session stops it, or, for
// "workmap_routes", how the layout orders and places a map and how its edges run, checked by geometry
// over synthetic boxes, or, for "workmap_link", which map a link that names one by its task id opens, also in
// a page that is open already, and what the page says of an id it does not know, or, for "workmap_races", what
// the page does with answers and failures that come after the reader went on, or, for "workmap_names", how
// the select, the header, the browser tab and Present name a map, or, for the "decisions*" scenarios, what the Decisions tab shows (a full and an
// empty queue) and sends (an answer, a deferral, a comment, the batch acceptance and a revision conflict),
// and how it enrolls a passkey and signs with it against a stubbed navigator.credentials, at localhost and
// at 127.0.0.1, with the review, stats, visibility and integrity parts of the tab.
import { readFileSync } from "node:fs";
import vm from "node:vm";

const [, , pagePath, scenario] = process.argv;
const html = readFileSync(pagePath, "utf8");
const script = html.match(/<script nonce="\{\{NONCE\}\}">([\s\S]*?)<\/script>/)[1];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// POSIX pipes are asynchronous: await the complete JSON before terminating a scenario.
async function finish(value) {
  await new Promise((resolve, reject) => process.stdout.write(JSON.stringify(value) + "\n",
    (error) => error ? reject(error) : resolve()));
  process.exit(0);
}
// Stub elements start with the classes and the hidden attribute the markup gives them, so what the page
// hides starts hidden.
const markupClasses = new Map(), markupHidden = new Set();
for (const [tag] of html.replace(/<script[\s\S]*?<\/script>/g, "").matchAll(/<[a-z][^>]*\sid="[^"]+"[^>]*>/g)) {
  const cls = tag.match(/\sclass="([^"]*)"/);
  const id = tag.match(/\sid="([^"]+)"/)[1];
  markupClasses.set(id, cls ? cls[1].split(/\s+/).filter(Boolean) : []);
  if (/\shidden(?=[\s>])/.test(tag)) markupHidden.add(id);
}

function element(id = "", tag = "") {
  const classes = new Set(markupClasses.get(id) || []);
  const handlers = {};
  const self = {
    id, tag, attrs: {}, classes, children: [], dataset: {}, style: {}, value: "", textContent: "", className: "",
    disabled: false, hidden: markupHidden.has(id), scrollTop: 0, handlers, focused: 0, scrolled: 0,
    classList: {
      add: (name) => classes.add(name), remove: (name) => classes.delete(name), contains: (name) => classes.has(name),
      toggle: (name, on) => ((on ?? !classes.has(name)) ? classes.add(name) : classes.delete(name)),
    },
    addEventListener(type, handler) { (handlers[type] = handlers[type] || []).push(handler); },
    appendChild(child) { self.children.push(child); },
    append() {},
    replaceChildren() {  // a browser resets scrolling here, and takes the focus from a field it takes out
      if (trackFocus && documentStub.activeElement && self.contains(documentStub.activeElement)) {
        documentStub.activeElement = null;
      }
      self.children = [];
      self.scrollTop = 0;
    },
    setAttribute(name, value) { self.attrs[name] = String(value); if (name === "id" && !elements.has(value)) elements.set(value, self); },
    scrollIntoView() { self.scrolled += 1; },
    contains: (node) => node === self || self.children.some((child) => child.nodeType !== 3 && child.contains(node)),
    removeAttribute(name) { delete self.attrs[name]; }, getAttribute: (name) => (name in self.attrs ? self.attrs[name] : null),
    querySelector: () => element(), querySelectorAll: () => [], showModal() { self.open = true; }, close() { self.open = false; },
    focus() { self.focused += 1; if (trackFocus) documentStub.activeElement = self; },
  };
  return self;
}
const elements = new Map();
const byId = (id) => { if (!elements.has(id)) elements.set(id, element(id)); return elements.get(id); };

const posts = [];
const requests = [];  // every path the page fetched, in order
const isUi = scenario.startsWith("ui");
const isSync = scenario.startsWith("sync");
const isAutodev = scenario.startsWith("autodev");
const isWorkmap = scenario.startsWith("workmap");
const isDecisions = scenario.startsWith("decisions");
const trackFocus = scenario === "decisions_b1_focus";  // R45: the document follows which element has the focus
let signedIn = ["search", "render", "persona_race", "agents", "history", "history_adopt", "memory", "memory_codex"].includes(scenario) || isUi || isSync
  || isAutodev || isWorkmap || isDecisions;
const revisions = {};  // sync_notice: a flow's revision after another machine changed it
const deletedFlows = new Set();  // sync_notice: flows a cycle deleted (GET answers 404)
const confirms = [];  // every question the page asked with confirm()
let confirmAnswer = scenario !== "landing_updates_down_declined";  // what confirm() answers; autodev_races answers no once
const replacedUrls = [];  // every history.replaceState call, as [state, title, url]
const prompts = [];  // every question the page asked with prompt(), and the answer it suggested
const puts = [];
const alerts = [];
const madeOptions = [];  // every Option the page made, in order
let userRuleToggle = { id: "user:team", description: "Team rule", enabled: false, declared_by: [],
                       body: "Accepted A", revision: "r1" };
let putStatus = 200;
const savedText = {};  // what a PUT stored, served back by the next GET
let releasePersonaPut = null;  // persona_race: the test decides when the PUT answers
const deletes = [];
let holdDelete = false, releaseDelete = null;  // ui_panes: a delete that answers late
let holdFlowGet = false, releaseFlowGet = null;  // ui_signout: a flow that loads past the sign-in screen
let refuseSignIn = false;  // workmap_signout: the session was revoked and automatic sign-in is off
let holdHistory = false, failHistory = false;  // ui_history: version lists answer when the scenario releases them, in its order
const historyHolds = [];
const respond = (status, body) => ({ status, ok: status < 400, statusText: "", json: async () => body });

async function fetchStub(path, init = {}) {
  requests.push(path);
  if (path === "/ui/api/session") {
    const body = JSON.parse(init.body || "{}");
    posts.push(body);
    if (posts.length > 5) {  // a sign-in loop: report it instead of spinning forever
      await finish({ looped: true, posts });
    }
    await sleep(10);  // keep the attempt pending while other 401s arrive
    if ("code" in body) return respond(401, { error: "code_invalid" });
    if (scenario === "refused" || scenario === "ui_signout" || refuseSignIn) return respond(401, { error: "sign_in_required" });
    if (scenario !== "cookie_lost") signedIn = true;
    return respond(200, { status: "ok" });
  }
  if (!signedIn) return respond(401, { error: "session_required" });
  if (scenario.startsWith("landing")) return respond(...landingData(path, init));
  if (isSync && path.startsWith("/ui/api/sync")) {
    const method = init.method || "GET";
    const hold = syncHolds[method + " " + path] || syncHolds[method + " " + path.split("?")[0]];
    const answer = syncAnswer(method, path, init.body ? JSON.parse(init.body) : null);
    if (hold) await hold.promise;  // the scenario decides when this request answers
    return respond(...answer);
  }
  if (isSync) return respond(...uiData(path, init));
  if (isAutodev && path.startsWith("/ui/api/autodev")) {
    const method = init.method || "GET";
    const answer = autodevAnswer(method, path, init.body ? JSON.parse(init.body) : null);  // the state when sent
    const hold = autodevHolds[method + " " + path];
    if (hold) {  // the scenario decides when this one request answers
      delete autodevHolds[method + " " + path];
      await hold.promise;
    }
    return respond(...answer);
  }
  if (isAutodev) return respond(...uiData(path, init));
  if (isUi && init.method === "DELETE") {
    deletes.push(JSON.parse(init.body));
    if (holdDelete) await new Promise((resolve) => { releaseDelete = resolve; });
    return respond(200, { status: "deleted" });
  }
  if (isUi && holdFlowGet && path.startsWith("/ui/api/flow?")) await new Promise((resolve) => { releaseFlowGet = resolve; });
  if (isUi && path.startsWith("/ui/api/flow/history?") && (holdHistory || failHistory)) {
    // The list as it was when asked, like a server's: a held answer may be older than a later one.
    const answer = failHistory ? [500, { status: "error", error: "flow_history: Git failed" }] : uiData(path, init);
    if (holdHistory) await new Promise((resolve) => historyHolds.push(resolve));
    return respond(...answer);
  }
  if (isUi) return respond(...uiData(path, init));
  if (scenario === "agents") return respond(...agentsData(path, init));
  if (scenario === "search") {
    if (path.includes("kind=skills")) await sleep(80);  // a slow tab, to type while it loads
    return respond(200, searchData(path));
  }
  if (scenario === "persona_race") return personaRace(path, init);
  if (scenario === "history" || scenario === "history_adopt") return respond(...historyData(path, init));
  if (scenario === "memory" || scenario === "memory_codex") return respond(...memoryData(path, init));
  if (isWorkmap && holdMapTask && path.startsWith("/ui/api/workmap/map?")
      && new URLSearchParams(path.split("?")[1]).get("task_id") === holdMapTask) {
    await new Promise((resolve) => heldMaps.push(resolve));  // workmap_choice: answered when released
  }
  if (isWorkmap && workmapNodeHeld && path.startsWith("/ui/api/workmap/node?")) {
    await new Promise((resolve) => workmapNodeHeld.push(resolve));
  }
  if (isWorkmap && holdList && path === "/ui/api/workmap/maps") await new Promise((resolve) => heldLists.push(resolve));
  if (isWorkmap && path.startsWith("/ui/api/workmap")) return respond(...workmapData(path));
  if (isDecisions && path.startsWith("/ui/api/decisions")) {
    const answer = decisionsAnswer(init.method || "GET", path, init.body ? JSON.parse(init.body) : null, init.headers || {});
    if (scenario === "decisions_b1_conflict_race" && path.startsWith("/ui/api/decisions/list") && dqConflictSeen
        && releaseList === null) {
      // The page's listing after the conflict answers as the log was when it was sent (revision 2), and comes last,
      // when the scenario releases it; every listing after it is of revision 3.
      await new Promise((resolve) => { releaseList = resolve; });
    }
    return respond(...answer);
  }
  if (path.startsWith("/ui/api/flows")) return respond(200, { flows: [], repositories: [] });
  return respond(200, { workspaces: [], items: [] });
}

// workmap: three maps in two repositories. #workmap opens the open map changed last, though a closed one
// changed later, and says that one other is open; a poll after `workmapRevision` changes sees the build
// validated, and with `workmapExtra` a node added. Times are minutes before now.
let workmapRevision = 9, workmapExtra = false, workmapServedSha = null;
// workmap_retry, workmap_choice: the first read of the linked map fails as a draining daemon answers it;
// workmap_choice also holds the reads of `holdMapTask` until the scenario releases them.
const WORKMAP_RETRIED = ["workmap_retry", "workmap_choice"];
// workmap_link: a map that no repository holds until the scenario writes it, and how task:1 answers, a status
// for the reads that fail, whether the list still names it, and whether any map is left to list.
const WORKMAP_LATER = "thread-0badc0de";
let workmapWritten = false, workmapRefused = null, workmapListed = true, workmapNone = false;
let workmapChanged = null;  // what a later revision of task:1 says of it, which the list does not carry yet
// workmap_names: a title of 120 characters with markup in it, and one of emoji, which UTF-16 counts twice.
const WORKMAP_MARKUP = ("<img src=x onerror=alert(1)> <b>Release</b> " + "of the week ".repeat(8)).slice(0, 119) + ".";
const WORKMAP_EMOJI = "\u{1f680}".repeat(100);
let workmapRetryFailures = WORKMAP_RETRIED.includes(scenario) ? 1 : 0, holdMapTask = null;
const heldMaps = [];
// workmap_races: the list's reads are held too, and a repository whose maps cannot be opened may be the only one.
let holdList = false, workmapUnreadable = false, workmapListFails = false, workmapNodeHeld = null;
const heldLists = [];
const WORKMAP_SHA = "a".repeat(64), WORKMAP_FIX = "f".repeat(64);
const workmapAgo = (minutes) => new Date(Date.now() - minutes * 60000).toISOString();
function workmapNodes() {
  const later = workmapRevision > 9;
  const base = { summary: "", planned_summary: "", risk: "load_bearing", reason: null, needs: "V2", complexity: null,
    attempts: 0, settled: false, ready: false, stale: false, attention: false, result_status: null, checks: null,
    findings: null, limitations: 0, handback: null, question: null, escalation: null, contract_revision: null,
    attempt_id: null, result_sha256: null, inputs: {}, invalid: 0, invalid_codes: [] };
  const done = { result_status: "completed", handback: "line", attempt_id: "1", attempts: 1 };
  return [
    { ...base, id: "goal", kind: "goal", title: "Ship the demo", status: "planned", level: "V0", changed: 1, since: workmapAgo(90) },
    { ...base, ...done, id: "triage", kind: "stage", title: "Triage the issues", status: "accepted", level: "V2", settled: true,
      changed: 3, since: workmapAgo(60), checks: { passed: 3, failed: 0, not_run: 1 }, limitations: 2, contract_revision: "c".repeat(64),
      result_sha256: WORKMAP_SHA, summary: "Three bugs matter", planned_summary: "Triage the open issues" },
    { ...base, id: "decide", kind: "decision", title: "Pick the fixes", status: "planned", level: "V0", ready: true, changed: 4,
      since: workmapAgo(50) },
    { ...base, ...done, id: "fix", kind: "stage", title: "Fix the bug", risk: "critical", status: "validated", level: "V2", needs: "V3",
      attention: true, changed: 6, since: workmapAgo(20), checks: { passed: 5, failed: 0, not_run: 0 }, contract_revision: "d".repeat(64),
      result_sha256: WORKMAP_FIX, summary: "Fixed it", planned_summary: "Fix bug 1" },
    { ...base, id: "check-fix", kind: "stage", title: "Review the fix", status: "prepared", level: "V0", needs: "V3", complexity: "high",
      attempts: 1, changed: 7, since: workmapAgo(10), inputs: { fix: WORKMAP_FIX }, contract_revision: "e".repeat(64), attempt_id: "1" },
    { ...base, ...done, id: "triage-check", kind: "stage", title: "Review the triage", status: "validated", level: "V2", settled: true,
      changed: 3, since: workmapAgo(55), checks: { passed: 2, failed: 0, not_run: 0 }, findings: {}, inputs: { triage: WORKMAP_SHA },
      contract_revision: "1".repeat(64), result_sha256: "2".repeat(64) },
    { ...base, id: "build", kind: "stage", title: "Build the page", status: later ? "validated" : "prepared", level: later ? "V2" : "V0",
      settled: later, attempts: 2, changed: later ? 10 : 8, since: workmapAgo(13), invalid: later ? 0 : 1,
      invalid_codes: later ? [] : ["separator_required"], ...(later ? { result_status: "completed", handback: "line",
      checks: { passed: 2, failed: 0, not_run: 0 }, result_sha256: "b".repeat(64), summary: "Built" } : {}) },
    { ...base, ...done, id: "audit", kind: "stage", title: "Audit the release", status: "needs_attention", level: "V0", attention: true,
      result_status: "partial", changed: 5, since: workmapAgo(40), checks: { passed: 2, failed: 1, not_run: 0 }, result_sha256: "9".repeat(64),
      question: "Ship with the known failure?" },
    { ...base, id: "docs", kind: "stage", title: "Write the docs", risk: "routine", status: "planned", level: "V0", changed: 9,
      since: workmapAgo(30) },
    { ...base, id: "old", kind: "stage", title: "Old approach", status: "superseded", level: "V0", reason: "the docs replace it",
      changed: 9, since: workmapAgo(25) },
    { ...base, id: "port", kind: "question", title: "Which port?", status: "blocked", level: "V0", reason: "waiting for the owner",
      changed: 5, since: workmapAgo(35) },
    ...(workmapExtra ? [{ ...base, id: "extra", kind: "stage", title: "Announce it", status: "planned", level: "V0", changed: 11,
      since: workmapAgo(0) }] : []),
  ];
}
const WORKMAP_EDGES = [
  { from: "decide", to: "triage", type: "depends_on" }, { from: "fix", to: "triage", type: "depends_on" },
  { from: "check-fix", to: "fix", type: "verifies" }, { from: "docs", to: "fix", type: "depends_on" },
  { from: "triage-check", to: "triage", type: "verifies" },
  { from: "docs", to: "build", type: "depends_on" }, { from: "docs", to: "decide", type: "depends_on" },
  { from: "docs", to: "old", type: "supersedes" }, { from: "port", to: "triage", type: "depends_on" },
  { from: "audit", to: "triage", type: "depends_on" }];
// The verdict the store recorded for triage-check's current attempt, on the result triage holds.
const WORKMAP_VERDICTS = [{ verifier: "triage-check", target: "triage", verdict: "clean", result_sha256: WORKMAP_SHA }];
function workmapData(path) {
  const params = new URLSearchParams(path.split("?")[1] || "");
  const edges = workmapExtra ? [...WORKMAP_EDGES, { from: "extra", to: "docs", type: "depends_on" }] : WORKMAP_EDGES;
  const summary = { task_id: "task:1", title: "Ship the demo", closed: false, revision: workmapRevision + (workmapExtra ? 1 : 0),
    updated: "2026-11-27T10:00:00Z", counts: {}, nodes: 11, edges: 10, running: ["check-fix", "build"] };
  if (path === "/ui/api/workmap/maps") {
    if (workmapListFails) return [503, { error: "draining" }];
    if (workmapNone) return [200, { workspaces: [] }];
    if (workmapUnreadable) {
      return [200, { workspaces: [{ workspace: "ws-3", name: "broken", unreadable: true, total: 0, skipped: 0, too_large: 0, maps: [] }] }];
    }
    // workmap_picker: the open map is older than the maps its repository lists, so the list leaves it out.
    return [200, { workspaces: [{ workspace: "ws-1", name: "agents", total: 3, skipped: 0, too_large: 0, maps: [
      { ...summary, task_id: "task:old", title: "Older work", closed: true, updated: "2026-11-27T11:00:00Z" },
      ...(scenario === "workmap_picker" || !workmapListed ? [] : [summary]),
      ...(scenario === "workmap_names" ? [{ ...summary, task_id: "task:markup", title: WORKMAP_MARKUP },
        { ...summary, task_id: "task:emoji", title: WORKMAP_EMOJI }, { ...summary, task_id: "task:bare", title: null }] : [])] },
      { workspace: "ws-2", name: "other", total: 1, skipped: 0, too_large: 0, maps: [
        { ...summary, task_id: "task:2", title: "Other work", updated: "2026-11-27T09:00:00Z" }] }] }];
  }
  if (path.startsWith("/ui/api/workmap/map?")) {
    const task = params.get("task_id");
    const other = (over) => [200, { ...summary, task_id: task, workspace: "ws-2", name: "other", nodes: workmapNodes(), edges,
                                    verdicts: WORKMAP_VERDICTS, last_change: [], ...over }];
    if (scenario === "workmap_races" && task === "task:1" && params.get("workspace") === "ws-2") {
      return [404, { status: "error", error: "unknown_map: this workspace has no work map for task " + task }];
    }
    if ([...WORKMAP_RETRIED, "workmap_link", "workmap_races"].includes(scenario) && task === "task:2") {
      if (workmapRetryFailures > 0) { workmapRetryFailures -= 1; return [503, { error: "draining" }]; }
      return other({ title: "Other work", ...(params.get("workspace") ? {} : { candidates: 1 }) });
    }
    if (workmapWritten && task === WORKMAP_LATER) return other({ title: null });
    if (scenario === "workmap_names" && task !== "task:1") {
      return other({ title: { "task:markup": WORKMAP_MARKUP, "task:emoji": WORKMAP_EMOJI }[task] || null });
    }
    if (!/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(task)) return [400, { status: "error", error: "invalid_request: task_id is 1 to 128 letters" }];
    if (workmapRefused === 503) return [503, { error: "draining" }];
    if (task !== "task:1" || workmapRefused) return [404, { status: "error", error: "unknown_map: no registered workspace has a work map for task " + task }];
    const last = workmapExtra ? ["extra", "docs"] : workmapRevision > 9 ? ["build"] : ["docs", "old"];
    return [200, { ...summary, workspace: "ws-1", name: "agents", nodes: workmapNodes(), edges, verdicts: WORKMAP_VERDICTS,
                   last_change: last, ...(workmapChanged || {}),
                   ...(params.get("workspace") ? {} : { candidates: 2 }) }];
  }
  if (path.startsWith("/ui/api/workmap/node?") && scenario === "workmap_races") return [503, { error: "draining" }];
  if (path.startsWith("/ui/api/workmap/node?")) {
    const node = workmapNodes().find((item) => item.id === params.get("node"));
    return [200, { workspace: "ws-1", task_id: "task:1", revision: workmapRevision, node,
      history: [{ rev: 3, at: "2026-11-18T09:00:00Z", op: "add_node", by: "parent", status: "planned", level: "V0" },
                { rev: 6, at: new Date().toISOString(), op: "result", by: "server", status: "validated", level: "V2" }],
      relations: {}, artifacts: [{ ref: "artifact://m1/" + "d".repeat(64) + "/a1", purpose: "the report" }],
      has_result: Boolean(node.result_sha256), result_chars: 31 }];
  }
  if (path.startsWith("/ui/api/workmap/result?")) {
    // The route names the result it served: the node's own, or `workmapServedSha` as a newer result
    // replacing it while the answer was on its way.
    const node = workmapNodes().find((item) => item.id === params.get("node"));
    return [200, { workspace: "ws-1", task_id: "task:1", node: params.get("node"), chars: 31, truncated: false,
                   result_sha256: workmapServedSha || (node ? node.result_sha256 : null),
                   text: "<script>alert(1)</script> <b>x</b>" }];
  }
  return [404, { error: "not_found" }];
}

// decisions*: two repositories' queues. agents holds the group Processes (a recommended decision of
// priority now that blocks an issue and links out three ways, and a free-text one that depends on it and
// on a key no decision has), the group Release (a recommended one) and, for status=all, an answer
// recorded from the chat; other holds one ungrouped decision. A title that looks like markup stays text.
// content_hash stands in for the server's digest of the question: it follows the question's fields, so a
// question rewritten under the same id and revision gets another one, as the server's listing would send.
// history is the decision's entries, each with its own text, drawn from its fields unless a fixture gives its
// own; entries_hash follows it, as the server's digest of the entries' header hashes follows any rewritten line.
const dqHash = (text) => {
  let hash = 5381;
  for (const char of text) hash = ((hash * 33) ^ char.codePointAt(0)) >>> 0;
  return "sha256:" + hash.toString(16).padStart(8, "0");
};
const dqHistory = (item) => {
  const shared = item.visibility === "open" && item.published;
  const entries = [{ kind: "ask", at: item.created_at, seq: 1, set: ["question", "title"], created: true,
    fields: { question: item.question, title: item.title, ...(item.context ? { context: item.context } : {}) },
    pending_keys: item.pending_keys, signer: null, signer_enrolled: false, shared }];
  if (item.answer) entries.push({ kind: "answer", at: item.answer.at, seq: entries.length + 1, option: item.answer.option,
    text: item.answer.text, by: item.answer.by, ...(item.answer.quote ? { quote: item.answer.quote, recorded_by: item.answer.recorded_by } : {}),
    signer: item.answer.signer || null, signer_enrolled: Boolean(item.answer.signer_enrolled), shared });
  for (const comment of item.comments) entries.push({ kind: "comment", at: comment.at, seq: entries.length + 1, text: comment.text,
    signer: comment.signer || null, signer_enrolled: Boolean(comment.signer_enrolled), shared });
  for (const outcome of item.outcomes) entries.push({ kind: "outcome", at: outcome.at, seq: entries.length + 1, verdict: outcome.verdict,
    note: outcome.note, links: outcome.links, by: outcome.by, ...(outcome.agent ? { agent: outcome.agent } : {}),
    signer: outcome.signer || null, signer_enrolled: Boolean(outcome.signer_enrolled), shared: shared && outcome.by !== "agent" });
  return entries;
};
const dqDecision = (fields) => ({ status: "open", revision: 1, due: false, review_due: false, visibility: "closed",
  opened_at: null, opening: null, published: false, unpublished: 0, pending_keys: [], needs_newer_reader: false,
  created_at: workmapAgo(3 * 1440), updated_at: workmapAgo(3 * 1440), context: "", options: [], recommended: null,
  recommendation: "", recommended_by: "", group: "", priority: "soon", blocks: [], depends_on: [], follows_from: [], led_to: [],
  links: [], source: {}, answer: null, deferred_until: null, comments: [], outcomes: [], ext: {}, ...fields,
  get content_hash() { return dqHash(JSON.stringify([this.title, this.question, this.context, this.options, this.recommended])); },
  get history() { return this._history || dqHistory(this); },
  get entries_hash() { return dqHash(JSON.stringify(this.history)); } });
const DQ_TIERS = dqDecision({ key: "processes.tiers", id: "1111111111111111", title: "<b>Pick</b> the tier model",
  question: "Which tiers?\nTwo or three.", context: "The model needs one.", group: "Processes", priority: "now",
  options: [{ key: "two", label: "Two tiers", detail: "Cheaper" }, { key: "three", label: "Three tiers", detail: "" }],
  recommended: "two", recommendation: "Two keep the cost down.", recommended_by: "planner", blocks: ["IEZhu/Agents#899"],
  links: [{ label: "Plan", url: "https://example.com/plan" }, { label: "Session", url: "claude://claude.ai/code/session_1" },
          { label: "Script", url: "javascript:alert(1)" }], source: { thread: "t-1", agent: "planner" } });
const DQ_FREE = dqDecision({ key: "processes.names", id: "2222222222222222", title: "Name the process",
  question: "What name?", group: "Processes", depends_on: ["processes.tiers", "elsewhere.key"], created_at: workmapAgo(4 * 1440) });
const DQ_PORT = dqDecision({ key: "release.port", id: "3333333333333333", title: "Which port?", question: "Pick one.",
  group: "Release", options: [{ key: "a", label: "8765", detail: "" }, { key: "b", label: "9000", detail: "" }], recommended: "a" });
const DQ_DONE = dqDecision({ key: "processes.owner", id: "4444444444444444", title: "Who owns it?", question: "Who?",
  group: "Processes", status: "answered", revision: 2, options: [{ key: "me", label: "Me", detail: "" }],
  answer: { option: "me", text: "", by: "chat", at: workmapAgo(30), quote: "I will own it.", recorded_by: "session 7" } });
const DQ_OTHER = dqDecision({ key: "other.question", id: "5555555555555555", title: "Other question", question: "Hm?",
  priority: "later" });
// decisions_review: an answered decision whose review date has come, one opened by the user, one a newer
// version changed, and a second log that fails its check.
const DQ_REVIEWED = dqDecision({ key: "release.cadence", id: "6666666666666666", title: "Ship weekly?", question: "Cadence?",
  group: "Release", status: "answered", revision: 2, review_due: true, follows_from: ["processes.tiers"],
  options: [{ key: "w", label: "Weekly", detail: "" }, { key: "m", label: "Monthly", detail: "" }], recommended: "w",
  answer: { option: "w", text: "", by: "ui", at: workmapAgo(40 * 1440), signer: null, followed_recommendation: true,
            confidence: 80, expected: "Fewer hotfixes", review_at: "2026-11-01" },
  outcomes: [{ verdict: "mixed", note: "Early days", links: [], by: "agent", agent: "watcher", at: workmapAgo(20 * 1440), signer: null }] });
const DQ_OPENED = dqDecision({ key: "docs.style", id: "7777777777777777", title: "Docs in English?", question: "Which language?",
  group: "Release", visibility: "open", opened_at: workmapAgo(60), led_to: ["release.cadence"] });
const DQ_NEWER = dqDecision({ key: "release.future", id: "8888888888888888", title: "From a newer version", question: "Q?",
  group: "Release", needs_newer_reader: true });
const DQ_SIGNERS = [{ key_id: "a1b2c3d4e5f60718", label: "owner", created_at: workmapAgo(2 * 1440),
  fingerprint: "a1b2 c3d4 e5f6 0718 9a0b 1c2d 3e4f 5a6b", origins: ["http://localhost:8765"] }];
// decisions_keys: an answer, an outcome, a comment and an opening signed by a key that is not the enrolled
// passkey, an open decision with entries not yet published, and a closed one that named a key before it was asked.
const DQ_FOREIGN = "ffffeeeeddddcccc";
const DQ_KEYS_OPEN = dqDecision({ key: "release.notes", id: "9999999999999999", title: "Publish the notes?",
  question: "Which notes?", group: "Release", status: "answered", revision: 6, visibility: "open", opened_at: workmapAgo(90),
  opening: { at: workmapAgo(90), seq: 12, signer: DQ_FOREIGN, signer_enrolled: false }, unpublished: 2,
  options: [{ key: "a", label: "All", detail: "" }, { key: "b", label: "Some", detail: "" }],
  answer: { option: "a", text: "", by: "ui", at: workmapAgo(80), signer: DQ_FOREIGN, signer_enrolled: false,
            followed_recommendation: null },
  outcomes: [{ verdict: "better", note: "", links: [], by: "ui", at: workmapAgo(70), signer: DQ_FOREIGN, signer_enrolled: false }],
  comments: [{ text: "Mine", at: workmapAgo(60), by: "ui", signer: "a1b2c3d4e5f60718", signer_enrolled: true },
             { text: "Not mine", at: workmapAgo(50), by: "ui", signer: DQ_FOREIGN, signer_enrolled: false },
             { text: "Before the passkey", at: workmapAgo(40), by: "ui", signer: null, signer_enrolled: false }] });
const DQ_KEYS_PENDING = dqDecision({ key: "release.plan", id: "aaaaaaaaaaaaaaaa", title: "Plan the release?", question: "Plan?",
  group: "Release", depends_on: ["layoffs.q3"], pending_keys: ["layoffs.q3"] });
// decisions_stale: an open decision the passkey published, with an agent's outcome not yet published, and a
// closed one answered from the chat; then each log line rewritten in place under the same revision.
const DQ_STALE_OPEN = dqDecision({ key: "docs.language", id: "bbbbbbbbbbbbbbbb", title: "Docs in English?",
  question: "Which language?", group: "Release", status: "answered", revision: 4, visibility: "open", opened_at: workmapAgo(90),
  opening: { at: workmapAgo(90), seq: 5, signer: "a1b2c3d4e5f60718", signer_enrolled: true }, published: true, unpublished: 1,
  options: [{ key: "a", label: "English", detail: "" }, { key: "b", label: "Both", detail: "" }],
  answer: { option: "a", text: "", by: "ui", at: workmapAgo(80), signer: "a1b2c3d4e5f60718", signer_enrolled: true,
            followed_recommendation: null },
  outcomes: [{ verdict: "unclear", note: "All fine so far.", links: [], by: "agent", agent: "watcher", at: workmapAgo(70),
               signer: null, signer_enrolled: false }] });
const DQ_STALE_CLOSED = dqDecision({ key: "docs.licence", id: "cccccccccccccccc", title: "Which licence?",
  question: "MIT or Apache?", group: "Release", status: "answered", revision: 3,
  options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }],
  answer: { option: "a", text: "", by: "chat", at: workmapAgo(80), quote: "MIT.", recorded_by: "session 7", signer: null,
            signer_enrolled: false, followed_recommendation: null },
  outcomes: [{ verdict: "unclear", note: "Nothing to report.", links: [], by: "agent", agent: "watcher", at: workmapAgo(70),
               signer: null, signer_enrolled: false }] });
// decisions_answer_open (the third review's scenario): a closed decision whose history holds an earlier wording of
// its question (a context carrying a closed decision's text) and extension data; the card draws the latest wording.
const DQ_AO = dqDecision({ key: "docs.licence", id: "dddddddddddddddd", title: "Docs licence", question: "Which licence?",
  context: "MIT or Apache-2.0.", group: "Release", revision: 2,
  options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }],
  ext: { "0042/note": "CLOSED-SECRET-TEXT in ext" },
  _history: [
    { kind: "ask", at: workmapAgo(200), seq: 3, set: ["context", "options", "question", "title"], created: true,
      fields: { title: "Docs licence", question: "Which licence?", context: "CLOSED-SECRET-TEXT of another decision" },
      pending_keys: [], ext: { "0042/note": "CLOSED-SECRET-TEXT in ext" }, signer: null, signer_enrolled: false, whole: true,
      shared: false },
    { kind: "ask", at: workmapAgo(190), seq: 4, set: ["context"], created: false, fields: { context: "MIT or Apache-2.0." },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false },
    { kind: "annotate", at: workmapAgo(180), seq: 5, signer: null, signer_enrolled: false, whole: false, shared: false }] });
// decisions_heads: one log that no longer holds the head the daemon saw, whose decision was opened without the passkey,
// with an export list and events of writes that did not apply; another whose head memory cannot be used.
const DQ_FORCED = dqDecision({ key: "plan.forced", id: "eeeeeeeeeeeeeeee", title: "Opened by someone else", question: "Q?",
  group: "Release", visibility: "open", opened_at: workmapAgo(30), unpublished: 2,
  opening: { at: workmapAgo(30), seq: 6, signer: null, signer_enrolled: false } });
// decisions_invisible (the fourth review's scenario): a closed decision whose question ends with code points that
// draw nothing (variation selectors, one per byte of another, closed decision's text) and whose extension data holds a
// string of tag characters; the server refuses such text now, and the page draws whatever it is sent escaped.
const INV_SECRET = "Lay off the team in Q3? CLOSED-SECRET-TEXT-7f3a";
const invSelectors = (value) => [...new TextEncoder().encode(value)]
  .map((byte) => String.fromCodePoint(byte < 16 ? 0xFE00 + byte : 0xE0100 + byte - 16)).join("");
const invTags = (value) => [...value].map((char) => String.fromCodePoint(0xE0000 + char.codePointAt(0))).join("");
const INV_QUESTION = "Which licence?" + invSelectors(INV_SECRET);
const INV_EXT = { "0042/note": "ok" + invTags(INV_SECRET) };
const DQ_INV = dqDecision({ key: "docs.licence", id: "abababababababab", title: "Docs licence", question: INV_QUESTION,
  context: "MIT or Apache-2.0.", group: "Release", revision: 1,
  options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }], ext: INV_EXT,
  _history: [
    { kind: "ask", at: workmapAgo(200), seq: 3, set: ["context", "options", "question", "title"], created: true,
      fields: { title: "Docs licence", question: INV_QUESTION, context: "MIT or Apache-2.0.",
                options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }] },
      pending_keys: [], ext: INV_EXT, signer: null, signer_enrolled: false, whole: true, shared: false }] });
// decisions_whitespace (the fifth review's scenario): a closed decision whose question's first line ends with one U+0020
// per 0 bit and one U+0009 per 1 bit of another, closed decision's text, which hangs unseen before the line feed under
// the card's white-space: pre-wrap, and whose title ends with U+2800 BRAILLE PATTERN BLANK, which draws a blank cell.
// The server refuses such text now; the page draws whatever it is sent escaped.
const WS_SECRET = "Lay off the team in Q3? CLOSED-SECRET-TEXT-7f3a";
const wsBits = (value) => [...new TextEncoder().encode(value)]
  .map((byte) => [7, 6, 5, 4, 3, 2, 1, 0].map((shift) => ((byte >> shift) & 1 ? "\t" : " ")).join("")).join("");
// The bytes back from the first run of eight or more U+0020 and U+0009 that ends a line, as a reader of the drawn text.
const wsFromBits = (value) => {
  for (const line of value.split("\n").slice(0, -1)) {
    const run = (line.match(/[ \t]+$/) || [""])[0];
    if (run.length >= 8) {
      const bytes = [];
      for (let index = 0; index + 8 <= run.length; index += 8) {
        bytes.push(parseInt([...run.slice(index, index + 8)].map((char) => (char === "\t" ? "1" : "0")).join(""), 2));
      }
      return new TextDecoder().decode(new Uint8Array(bytes));
    }
  }
  return "";
};
// Its second line holds a no-break space and an ideographic space, which draw as a space does.
const WS_SPACES = [String.fromCodePoint(0xA0), String.fromCodePoint(0x3000)];
const WS_QUESTION = "Which licence?" + wsBits(WS_SECRET) + "  \nMIT" + WS_SPACES[0] + "or" + WS_SPACES[1] + "Apache-2.0.  ";
const WS_TITLE = "Docs licence" + "\u2800".repeat(12);
const DQ_WS = dqDecision({ key: "docs.whitespace", id: "cdcdcdcdcdcdcdcd", title: WS_TITLE, question: WS_QUESTION,
  group: "Release", revision: 1,
  options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }],
  _history: [
    { kind: "ask", at: workmapAgo(200), seq: 3, set: ["options", "question", "title"], created: true,
      fields: { title: WS_TITLE, question: WS_QUESTION,
                options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }] },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false }] });
// decisions_objchar (the sixth review's scenario): a closed decision whose question follows each visible character with
// 0 to 15 U+FFFC OBJECT REPLACEMENT CHARACTER, four bits of another, closed decision's text each, which the page's font
// on a Mac draws with no advance and no ink, and whose title ends with twelve more and with U+16A0, a code point no
// table holds that the font this scenario plays blanks (decisions_objchar_nocanvas plays a page with no canvas). The
// server refuses U+FFFC now; the page draws whatever it is sent escaped.
const OBJ = String.fromCodePoint(0xFFFC);
const OBJ_BLANKED = String.fromCodePoint(0x16A0);
const OBJ_SECRET = "Lay off the team in Q3? CLOSED-SECRET-TEXT-7f3a";
const OBJ_COVER = "Which licence should the documentation of the public packages use from the next release on?\n"
  + "MIT or Apache-2.0, or keep both for one more release cycle.";
const objHide = (cover, value) => {
  const nibbles = [...new TextEncoder().encode(value)].flatMap((byte) => [byte >> 4, byte & 15]);
  let out = "", index = 0;
  for (const char of cover) {
    out += char;
    if (char !== " " && char !== "\n" && index < nibbles.length) out += OBJ.repeat(nibbles[index++]);
  }
  return out;
};
// The bytes back from the runs of U+FFFC after the visible characters, as a reader of the drawn text.
const objFound = (value) => {
  const runs = [];
  let current = null;
  for (const char of value) {
    if (char === OBJ) {
      if (current !== null) current += 1;
    } else {
      if (current !== null) runs.push(current);
      current = char === " " || char === "\n" ? null : 0;
    }
  }
  if (current !== null) runs.push(current);
  const bytes = [];
  for (let index = 0; index + 1 < runs.length; index += 2) bytes.push((runs[index] << 4) | runs[index + 1]);
  return new TextDecoder().decode(new Uint8Array(bytes)).replace(/\0+$/, "");
};
const OBJ_QUESTION = objHide(OBJ_COVER, OBJ_SECRET);
const OBJ_TITLE = "Docs licence" + OBJ.repeat(12) + " " + OBJ_BLANKED;
const DQ_OBJ = dqDecision({ key: "docs.objects", id: "efefefefefefefef", title: OBJ_TITLE, question: OBJ_QUESTION,
  group: "Release", revision: 1,
  options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }],
  _history: [
    { kind: "ask", at: workmapAgo(200), seq: 3, set: ["options", "question", "title"], created: true,
      fields: { title: OBJ_TITLE, question: OBJ_QUESTION,
                options: [{ key: "a", label: "MIT", detail: "" }, { key: "b", label: "Apache", detail: "" }] },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false }] });
// decisions_marks (the sixth review's scenario): a closed decision whose question holds a bar of three U+2588, the
// first followed by one overlay mark per bit of another, closed decision's text (U+0334 for a 0, U+0335 for a 1), which
// the bar's own ink covers, and whose context writes a letter with five combining marks and one with two. The server
// refuses an overlay mark and a run of more than three marks now; the page draws every overlay mark and every mark of
// a run after the second escaped, and the letter with two marks as it is.
const MARK_ZERO = String.fromCodePoint(0x0334), MARK_ONE = String.fromCodePoint(0x0335);
const MARK_BAR = String.fromCodePoint(0x2588);
const markBits = (value) => [...new TextEncoder().encode(value)]
  .map((byte) => [7, 6, 5, 4, 3, 2, 1, 0].map((shift) => ((byte >> shift) & 1 ? MARK_ONE : MARK_ZERO)).join("")).join("");
// The bytes back from the overlay marks after the bar's first character, as a reader of the drawn text.
const markFound = (value) => {
  let run = "";
  for (const char of [...value.slice(value.indexOf(MARK_BAR) + 1)]) {
    if (char !== MARK_ZERO && char !== MARK_ONE) break;
    run += char === MARK_ONE ? "1" : "0";
  }
  const bytes = [];
  for (let index = 0; index + 8 <= run.length; index += 8) bytes.push(parseInt(run.slice(index, index + 8), 2));
  return new TextDecoder().decode(new Uint8Array(bytes));
};
const MARK_QUESTION = "The Q3 budget is " + MARK_BAR + markBits(OBJ_SECRET) + MARK_BAR.repeat(2)
  + " (redacted in this draft).\nApprove the plan as written?";
const MARK_CONTEXT = "Costs ve\u0301\u0302\u0303\u0304\u0305ry much; e\u0323\u0302 is drawn as it is.";
const DQ_MARKS = dqDecision({ key: "budget.q3", id: "fefefefefefefefe", title: "Q3 budget", question: MARK_QUESTION,
  context: MARK_CONTEXT, group: "Release", revision: 1,
  options: [{ key: "a", label: "Approve", detail: "" }, { key: "b", label: "Hold", detail: "" }],
  _history: [
    { kind: "ask", at: workmapAgo(200), seq: 3, set: ["context", "options", "question", "title"], created: true,
      fields: { title: "Q3 budget", question: MARK_QUESTION, context: MARK_CONTEXT,
                options: [{ key: "a", label: "Approve", detail: "" }, { key: "b", label: "Hold", detail: "" }] },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false }] });
// decisions_answer_publish: an open decision the passkey published, whose question a session revised since; an answer
// given now is shared only with that revision, by one Publish.
const DQ_AP = dqDecision({ key: "db.plan", id: "acacacacacacacac", title: "Database plan", question: "Use port 8080?",
  group: "Release", revision: 3, visibility: "open", opened_at: workmapAgo(60), published: true, unpublished: 1,
  opening: { at: workmapAgo(60), seq: 4, signer: "a1b2c3d4e5f60718", signer_enrolled: true },
  options: [{ key: "a", label: "Yes", detail: "" }, { key: "b", label: "No", detail: "" }],
  _history: [
    { kind: "ask", at: workmapAgo(90), seq: 2, set: ["options", "question", "title"], created: true,
      fields: { title: "Database plan", question: "Delete everything?" }, pending_keys: [], signer: null,
      signer_enrolled: false, whole: true, shared: true },
    { kind: "reveal", at: workmapAgo(60), seq: 4, entries: 1, signer: "a1b2c3d4e5f60718", signer_enrolled: true,
      whole: true, shared: true },
    { kind: "ask", at: workmapAgo(30), seq: 5, set: ["question"], created: false, fields: { question: "Use port 8080?" },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false }] });
// decisions_b1_labels (R14): a decision answered with option a when a meant Weekly, reopened, then asked again with a
// meaning Monthly, and an answer given with an option its ask did not hold.
const DQ_RELABELLED = dqDecision({ key: "release.rhythm", id: "abababababababab", title: "Release rhythm", question: "How often?",
  group: "Release", revision: 6, options: [{ key: "a", label: "Monthly", detail: "" }, { key: "b", label: "Weekly", detail: "" }],
  _history: [
    { kind: "ask", at: workmapAgo(300), seq: 3, set: ["options", "question", "title"], created: true,
      fields: { title: "Release rhythm", question: "How often?",
                options: [{ key: "a", label: "Weekly", detail: "" }, { key: "b", label: "Monthly", detail: "" }] },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false },
    { kind: "answer", at: workmapAgo(290), seq: 4, option: "a", text: "", by: "ui", signer: null, signer_enrolled: false,
      whole: true, shared: false },
    { kind: "reopen", at: workmapAgo(280), seq: 5, signer: null, signer_enrolled: false, whole: true, shared: false },
    { kind: "answer", at: workmapAgo(270), seq: 6, option: "z", text: "", by: "chat", quote: "Z.", recorded_by: "s",
      signer: null, signer_enrolled: false, whole: true, shared: false },
    { kind: "reopen", at: workmapAgo(260), seq: 7, signer: null, signer_enrolled: false, whole: true, shared: false },
    { kind: "ask", at: workmapAgo(250), seq: 8, set: ["options"], created: false,
      fields: { options: [{ key: "a", label: "Monthly", detail: "" }, { key: "b", label: "Weekly", detail: "" }] },
      pending_keys: [], signer: null, signer_enrolled: false, whole: true, shared: false }] });
// After a revision conflict: DQ_TIERS as the chat answered it, and as a session revised it twice.
const DQ_TIERS_CHAT = { ...DQ_TIERS, status: "answered", revision: 2,
  answer: { option: "two", text: "", by: "chat", at: workmapAgo(1), quote: "Two.", recorded_by: "session 9" } };
const DQ_TIERS_SECOND = { ...DQ_TIERS, revision: 2, title: "Pick the tier model, second wording" };
const DQ_TIERS_NEWER = { ...DQ_TIERS, revision: 3, title: "Pick the tier model, third wording" };
// decisions_b1_batch_many (R17): 51 open decisions of one group, each with a recommended option.
const DQ_MANY = Array.from({ length: 51 }, (_, index) => dqDecision({ key: `many.k${String(index).padStart(2, "0")}`,
  id: (index + 0x1000).toString(16).padStart(16, "a"), title: `Many ${index}`, question: "Q?", group: "Many",
  created_at: workmapAgo(5 * 1440 - index), options: [{ key: "a", label: "Yes", detail: "" }], recommended: "a" }));
const dqSigned = ["decisions_stale", "decisions_signed", "decisions_sign_ip", "decisions_swap", "decisions_keys",
  "decisions_origin", "decisions_enrolled_meanwhile", "decisions_answer_open", "decisions_heads", "decisions_invisible",
  "decisions_answer_publish", "decisions_whitespace", "decisions_objchar", "decisions_objchar_nocanvas",
  "decisions_marks"].includes(scenario);
const dqLocal = ["decisions_stale", "decisions_signed", "decisions_sign_local", "decisions_review", "decisions_swap",
  "decisions_b1_enroll_refresh",
  "decisions_keys", "decisions_origin", "decisions_enrolled_meanwhile", "decisions_answer_open",
  "decisions_heads", "decisions_invisible", "decisions_answer_publish", "decisions_whitespace", "decisions_objchar",
  "decisions_objchar_nocanvas", "decisions_marks"].includes(scenario);
let dqAccepted = false;  // decisions_heads: the owner accepted the log as it is now
const decisionCalls = [];  // every decisions request the page sent: [method, path, body, X-Agents-UI]
const credentialCalls = [];  // every navigator.credentials call: [create or get, its options made plain]
let rejectNextGet = false;  // decisions_signed: the next Touch ID prompt is cancelled
let dqConflict = ["decisions_conflict", "decisions_b1_conflict_race"].includes(scenario);  // the next answer meets a newer revision (409)
let dqBatchRefusals = 0;  // decisions_b1_batch_refused: how many batches the daemon refused
let dqEnrolled = false;  // a passkey was enrolled through the page
let dqConflictSeen = false;  // the answer met a newer revision: the listings show the decision as it is now
let releaseList = null;  // decisions_b1_conflict_race: answers the held listing, once the page sent it
let dqOriginAdded = false;  // decisions_origin: the passkey added the page's new origin
let dqDirectoryMoved = false;  // decisions_b8_directory: another directory took ws-1's path, with the same queue
const plainBytes = (value) => Array.from(new Uint8Array(value.buffer || value));
const bytesOf = (values) => new Uint8Array(values).buffer;
function decisionsAnswer(method, path, body, headers) {
  decisionCalls.push([method, path, body, headers["X-Agents-UI"] || null]);
  const url = new URL(path, "http://127.0.0.1:8765");
  if (url.pathname === "/ui/api/decisions/list") {
    // decisions_origin: the daemon moved to another port, which the passkey has not signed at yet.
    const moved = scenario === "decisions_origin" && !dqOriginAdded;
    const enrolled = (dqSigned || dqEnrolled) && scenario !== "decisions_enrolled_meanwhile";
    const signing = { enrolled, readable: true, signers: enrolled ? DQ_SIGNERS : [], rp_id: "localhost",
                      origin: moved ? "http://localhost:8766" : "http://localhost:8765", origin_recorded: !moved };
    if (scenario === "decisions_empty") return [200, { status: "open", workspaces: [], waiting: [], signing }];
    if (scenario === "decisions_b1_unreadable") {  // R16: the only queue cannot be read, as the listing sends one
      return [200, { status: "open", waiting: [], signing, workspaces: [{ workspace: "ws-9", name: "broken", unreadable: true,
        total: 0, counts: {}, groups: {}, decisions: [], omitted: 0, review: [], stats: {}, signers: [], chain_head: null,
        integrity: null }] }];
    }
    const status = url.searchParams.get("status") || "open";
    const review = scenario === "decisions_review";
    const mine = status === "all" ? [DQ_TIERS, DQ_FREE, DQ_PORT, DQ_DONE] : status === "open" ? [DQ_TIERS, DQ_FREE, DQ_PORT] : [];
    if (review && status === "open") mine.push(DQ_OPENED, DQ_NEWER);
    if (scenario === "decisions_keys" && status === "open") mine.push(DQ_KEYS_OPEN, DQ_KEYS_PENDING);
    if (scenario === "decisions_stale" && status === "open") mine.push(DQ_STALE_OPEN, DQ_STALE_CLOSED);
    if (scenario === "decisions_answer_open" && status === "open") mine.push(DQ_AO);
    if (scenario === "decisions_invisible" && status === "open") mine.push(DQ_INV);
    if (scenario === "decisions_whitespace" && status === "open") mine.push(DQ_WS);
    if (scenario.startsWith("decisions_objchar") && status === "open") mine.push(DQ_OBJ);
    if (scenario === "decisions_marks" && status === "open") mine.push(DQ_MARKS);
    if (["decisions_answer_publish", "decisions_b1_enroll_refresh"].includes(scenario) && status === "open") mine.push(DQ_AP);
    if (scenario === "decisions_heads" && status === "open") mine.push(DQ_FORCED);
    if (scenario === "decisions_b1_batch_many" && status === "open") mine.push(...DQ_MANY);
    if (dqConflictSeen && mine.includes(DQ_TIERS)) {
      // decisions_conflict: the chat answered the decision meanwhile, so Open no longer lists it and All lists it
      // answered; decisions_b1_conflict_race: a session revised it twice, and the poll lists its third revision.
      const index = mine.indexOf(DQ_TIERS);
      if (scenario === "decisions_b1_conflict_race") mine[index] = releaseList === null ? DQ_TIERS_SECOND : DQ_TIERS_NEWER;
      else if (status === "open") mine.splice(index, 1);
      else mine[index] = DQ_TIERS_CHAT;
    }
    if (scenario === "decisions_b1_labels" && status === "open") mine.push(DQ_RELABELLED);
    const heads = ["decisions_heads", "decisions_b1_signout"].includes(scenario) && !dqAccepted;
    const counts = { open: 3, answered: 1, deferred: 0, withdrawn: 0, due: 0, now: 1, blocking: 1 };
    const groups = (items) => items.reduce((found, item) => ({ ...found, [item.group]: (found[item.group] || 0) + 1 }), {});
    const other = status === "open" || status === "all" ? [DQ_OTHER] : [];
    const stats = review ? { unsigned: { answered: 4, followed: 3, overridden: 1, no_recommendation: 0, followed_share: 0.75,
      outcomes: { followed: { better: 2, as_expected: 0, worse: 1, mixed: 0, unclear: 0 },
                  overridden: { better: 0, as_expected: 1, worse: 0, mixed: 0, unclear: 0 },
                  no_recommendation: { better: 0, as_expected: 0, worse: 0, mixed: 0, unclear: 0 } },
      calibration: { measured: 3, mean_confidence: 76.7, good_share: 0.667 } } } : {};
    return [200, { status, signing, waiting: [{ workspace: "ws-1", name: "agents", nodes: 2, maps: 1 }], workspaces: [
      { workspace: "ws-1", name: "agents", directory: (dqDirectoryMoved ? "e1" : "d1").repeat(32), total: 4, counts,
        groups: groups(mine), decisions: mine,
        omitted: scenario === "decisions_b1_omitted" ? 2 : 0,  // R15: two more the listing did not send
        review: review ? [DQ_REVIEWED] : scenario === "decisions_b1_review_newer"
          ? [{ ...DQ_REVIEWED, needs_newer_reader: true }] : [], stats, integrity: { ok: true },
        chain_head: { seq: 42, hash: "sha256:" + "ab".repeat(32) },
        ...(heads ? { head_warning: { reason: "head_lost", seq: 40, hash: "sha256:" + "40".repeat(32),
                                      at: "2026-12-09T10:00:00Z", now: "sha256:" + "41".repeat(32) },
                      earlier_ids: ["0b5e1d2c-1f3a-4b5c-8d9e-0a1b2c3d4e5f"], not_applied: 3,
                      unvouched: [{ seq: 30, what: "not_applied", kind: "withdraw", reason: "unknown_decision",
                                    accept: "30:303030303030303030303030303030ab",
                                    text: "seq 30 (30:303030303030303030303030303030ab): an event of a write that did not apply (unknown_decision), kind \"withdraw\"" }] }
                   : {}) },
      { workspace: "ws-2", name: "other", total: 1, counts: { ...counts, open: 1, answered: 0, now: 0, blocking: 0 },
        groups: groups(other), decisions: other, omitted: 0, review: [], stats: {},
        integrity: review ? { ok: false, seq: 7, reason: "commitment_mismatch", error: "the body does not match" } : { ok: true },
        // decisions_review: the log no longer holds the newest head the daemon saw of it; decisions_heads: the daemon's
        // memory of heads cannot be used.
        head_warning: review ? { reason: "head_lost", seq: 12, hash: "sha256:" + "ef".repeat(32), at: "2026-12-09T10:00:00Z",
                                 now: null }
          : scenario === "decisions_heads" ? { reason: "memory_unavailable",
                                               error: "the daemon's memory of the heads it saw cannot be used: another process holds its lock" }
          : null,
        // decisions_heads: the registry's lineage cannot be read, so no earlier id of this log is known.
        lineage_warning: scenario === "decisions_heads"
          ? "workspace-lineage.json cannot be read (workspace-lineage.json is not a regular file)" : null,
        chain_head: { seq: 9, hash: "sha256:" + "cd".repeat(32) }, directory: "d2".repeat(32) }] }];
  }
  if (url.pathname === "/ui/api/decisions/enroll-challenge" && scenario === "decisions_enrolled_meanwhile") {
    return [409, { status: "error", code: "signer_enrolled", error: "signer_enrolled: a passkey is enrolled already" }];
  }
  if (url.pathname === "/ui/api/decisions/enroll-challenge") {
    return [200, { challenge_id: "e-1", challenge: "AAECAw", rp: { id: "localhost", name: "Agents-Core" }, user_id: "EBESEw",
                   algorithms: [-7], timeout: 120000, origin: "http://localhost:8765" }];
  }
  if (url.pathname === "/ui/api/decisions/enroll") {
    dqEnrolled = true;  // R29: the next listing says the passkey is enrolled, as the daemon's does
    return [200, { status: "enrolled", signer: DQ_SIGNERS[0] }];
  }
  if (url.pathname === "/ui/api/decisions/origin") {
    dqOriginAdded = true;
    return [200, { status: "added", origin: "http://localhost:8766" }];
  }
  if (url.pathname === "/ui/api/decisions/sign-challenge") {
    return [200, { challenge_id: "s-" + decisionCalls.length, challenge: "BAUGBw", rp_id: "localhost",
                   allow_credentials: ["Y3JlZA"], timeout: 120000 }];
  }
  if (scenario === "decisions_sign_ip" && url.pathname === "/ui/api/decisions/act" && !body.signed
      && ["answer", "outcome", "reveal"].includes(body.action)) {
    return [403, { status: "error", code: "signature_required",
                   error: "signature_required: ops[0]: a passkey is enrolled, so the user's answer is signed with it" }];
  }
  if (url.pathname === "/ui/api/decisions/one") {  // what the chat answered meanwhile
    return [200, { workspace: "ws-1", name: "agents", decision: { ...DQ_TIERS, status: "answered", revision: 2,
      answer: { option: "two", text: "", by: "chat", at: workmapAgo(1), quote: "Two.", recorded_by: "session 9" },
      history: [{ op: "ask" }, { op: "answer" }] } }];
  }
  if (url.pathname === "/ui/api/decisions/act") {
    if (dqConflict) {
      dqConflict = false;
      dqConflictSeen = true;
      return [409, { status: "error", code: "stale_revision", error: "stale_revision: ops[0]: the decision is at revision 2, not 1" }];
    }
    if (scenario === "decisions_b8_directory") dqDirectoryMoved = true;  // after the first action
    // decisions_written: the write stands, and the log no longer holds the head the daemon remembers.
    return [200, { status: "applied", workspace: body.workspace, result: { id: body.id },
                   head_warning: scenario === "decisions_written" ? { reason: "head_lost", seq: 40,
                     hash: "sha256:" + "40".repeat(32), at: "2026-12-09T10:00:00Z", now: null } : null }];
  }
  if (url.pathname === "/ui/api/decisions/batch" && scenario === "decisions_b1_batch_refused") {
    dqBatchRefusals += 1;  // R41: first the daemon's new port, then a decision that changed meanwhile
    return dqBatchRefusals === 1
      ? [409, { status: "error", code: "origin_unrecorded", error: "origin_unrecorded: your passkey has not signed at "
                + "http://localhost:8766 before; add this address in the Decisions tab first" }]
      : [409, { status: "error", code: "stale_revision", error: "stale_revision: ops[0]: the decision is at revision 2, not 1" }];
  }
  if (url.pathname === "/ui/api/decisions/batch") return [200, { status: "applied", workspace: body.workspace, results: [] }];
  if (url.pathname === "/ui/api/decisions/accept-head") {
    dqAccepted = true;
    return [200, { status: "accepted", workspace: body.workspace, head: { ...body.head, at: "2026-12-10T08:00:00Z" } }];
  }
  return [404, { error: "not_found" }];
}

const DOCS = {
  "user:doc": "---\npersona: tester\n---\n# Doc\n\n## One\n\ntext **bold**\n\n## Two\n\n- item\n",
  "user:plain": "just text, no headings\n",
};
// ui_history: the versions of user:doc, newest first, as /ui/api/flow/history lists them.
const VERSIONS = {
  "user:doc": [{ version: "git-" + "b".repeat(40), revision_prefix: "bbbbbbbbbbbb", deleted: true, time: "2026-10-02T09:30:00.123456+00:00" },
               { version: "git-" + "a".repeat(40), revision_prefix: "aaaaaaaaaaaa", deleted: false, time: "2026-10-01T10:00:00+00:00" }],
};
function uiData(path, init) {
  if (["ui_user_rule_toggle", "ui_user_rule_error", "ui_mandatory_rule"].includes(scenario)) {
    if (path === "/ui/api/agents") return [200, { agents: [] }];
    if (path.startsWith("/ui/api/components")) return [200, { items: [{ ...userRuleToggle }] }];
    if (path === "/ui/api/component" && init.method === "PUT") {
      const body = JSON.parse(init.body);
      puts.push(body);
      if (body.expected_revision !== userRuleToggle.revision) return [409, { error: "rule_conflict: stale revision" }];
      userRuleToggle = { ...userRuleToggle, enabled: body.enabled, revision: "r3" };
      return [200, { status: "ok" }];
    }
  }
  if (path.startsWith("/ui/api/flows")) {
    return [200, { flows: Object.keys(DOCS).map((id) => ({ id, source: "user", title: id.slice(5), content: DOCS[id] })), repositories: [] }];
  }
  if (path.startsWith("/ui/api/flow/history?")) {
    const id = new URLSearchParams(path.split("?")[1]).get("id");
    return [200, { status: "success", id, history: VERSIONS[id] || [] }];
  }
  if (path.startsWith("/ui/api/flow?")) {
    const params = new URLSearchParams(path.split("?")[1]), id = params.get("id");
    if (deletedFlows.has(id)) return [404, { status: "error", error: "flow_not_found: use list_flows to discover available flows" }];
    if (id.startsWith("builtin:")) {  // ui_history: a built-in flow, which keeps no versions
      return [200, { flow: { id, source: "builtin", title: id.slice(8), revision: "b1", source_path: "flows/" + id.slice(8) + ".md" },
                     content: "# Built-in\n" }];
    }
    if (params.get("version")) {  // an old version: its text and identity, no versions of its own
      return [200, { flow: { id, source: "user", title: id.slice(5), version: params.get("version"), revision: "old" },
                     content: "# Old " + params.get("version").slice(4, 9) + "\n" }];
    }
    return [200, { flow: { id, source: "user", title: id.slice(5), revision: revisions[id] || "rev1", source_path: "p" },
                   content: savedText[id] ?? DOCS[id] }];
  }
  if (path === "/ui/api/flow" && init.method === "PUT") {
    const body = JSON.parse(init.body);
    puts.push(body);
    if (putStatus !== 200) return [putStatus, { error: "conflict" }];
    savedText[body.id] = body.content;
    if (scenario === "ui_history") {  // the save is the newest version of the flow
      VERSIONS[body.id] = [{ version: "git-" + "c".repeat(40), revision_prefix: "cccccccccccc", deleted: false,
                             time: "2026-10-03T08:00:00+00:00" }, ...(VERSIONS[body.id] || [])];
    }
    return [200, { status: "saved", flow: { id: body.id } }];
  }
  if (path === "/ui/api/history/repos") return [200, { repos: [] }];
  if (path === "/ui/api/memory/projects") return [200, { stores: [], projects: [], notes: [] }];
  if (path.startsWith("/ui/api/components")) {
    return [200, { items: [{ id: "skill-a", short_name: "Skill A", description: "d", enabled: true, declared_by: [],
                             body: "# Skill A\n\n## Use\n\nBody <script>x</script>\n" }] }];
  }
  return [200, {}];
}
// The Agents tab: one agent with aliases, one found only by a routing keyword, one without a role.
const tiers = (core = [], preferred = [], capable = []) => ({ core, preferred, capable });
const AGENTS = [
  { id: "alpha_agent", display_name: "Alpha Agent", role: "Plans releases", tone: "Calm", trigger_command: "/alpha",
    domain_keywords: ["release"], aliases: ["/old_alpha", "/legacy_alpha"], skills: tiers(["skill-a"], [], ["skill-b", "skill-c"]),
    implants: ["implant-x"], body: "## Identity\n\nAlpha body <script>x</script>\n\n## Protocol\n\nSteps\n" },
  { id: "beta_agent", display_name: "Beta Agent", role: "Draws screens", tone: "Kind", trigger_command: "/beta",
    domain_keywords: ["wireframe"], aliases: [], skills: tiers([], ["skill-a"]), implants: [], body: "Beta body\n" },
  { id: "gamma_agent", display_name: "Gamma Agent", role: "", tone: "Dry", trigger_command: "/gamma",
    domain_keywords: [], aliases: [], skills: tiers(), implants: [], body: "" },
];
function agentsData(path, init) {
  if (path === "/ui/api/agents?with_content=1") return [200, { agents: AGENTS }];
  if (path === "/ui/api/agents") {
    return [200, { agents: AGENTS.map(({ id, display_name, role }) => ({ id, display_name, role })) }];
  }
  if (path.startsWith("/ui/api/components")) {
    return [200, { items: [{ id: "skill-a", short_name: "", description: "A skill", enabled: true, body: "# A\n",
                             declared_by: [{ agent: "alpha_agent", tier: "core" }] }] }];
  }
  if (path === "/ui/api/component" && init.method === "PUT") return [200, { status: "ok" }];
  return uiData(path, init);  // the flows
}
// --- History (#189): a scripted /ui/api/history -----------------------------------------------
// history.md of "agents" holds 45 entries: today at noon and an hour before, then one a day, from yesterday.
const NOON = new Date();
NOON.setHours(12, 0, 0, 0);
const historyEntry = (number, time) => ({
  id: number.toString(16).padStart(12, "0"), timestamp: time.toISOString(), agent: number % 2 ? "ux_designer" : "lawyer",
  persona_action: number % 3 ? "keep" : null, intent: "question " + number, action: "Agent: lawyer",
  outcome: "answer **" + number + "**", files: ["src/a.py"], tags: ["#t"], metadata: { answer_timestamp: "x" }, machine: null });
const HISTORY_ENTRIES = Array.from({ length: 45 }, (_, index) =>
  historyEntry(index + 1, new Date(NOON.getTime() - (index === 1 ? 3600000 : Math.max(0, index - 1) * 86400000))));
const ARCHIVE_ENTRIES = [historyEntry(100, new Date("2026-09-30T11:00:00Z")), historyEntry(101, new Date("2026-09-30T10:00:00Z"))];
const HISTORY_REPOS = [
  { workspace: "w-1", name: "agents", root: "/code/agents", available: true, entries: 47, bytes: 600000,
    newest: new Date(Date.now() - 2 * 60000).toISOString(), files: [{ file: "current", entries: 45 }, { file: "2026-09", entries: 2 }] },
  { workspace: "w-2", name: "project-a", root: "/code/project-a", available: true, entries: 1, bytes: 900,
    newest: new Date(Date.now() - 180 * 60000).toISOString(), files: [{ file: "current", entries: 1 }] },
  { workspace: "w-gone", name: "gone", root: "/code/gone", available: false, entries: 0, bytes: 0, newest: null, files: [] },
];
const historyPosts = [];  // every deletion the page asked for
// history_adopt (#292): the fallback journal holds one turn whose session named a folder of project-a.
const UNRESOLVED_ENTRIES = [{ ...historyEntry(200, new Date()), intent: "kept without a project",
  metadata: { unresolved: "workspace_required", claimed_workspace: "/code/project-a/sub" } }];
const UNRESOLVED_REPO = { workspace: "unresolved", name: "Without a project", root: "/state/unresolved", available: true,
  unresolved: true, entries: 1, bytes: 300, newest: new Date().toISOString(), files: [{ file: "current", entries: 1 }] };
const historyAdopts = [];  // every move the page asked for
function historyData(path, init) {
  const url = new URL("http://127.0.0.1" + path), query = url.searchParams;
  if (url.pathname === "/ui/api/history/adopt" && init.method === "POST") {
    const body = JSON.parse(init.body);
    historyAdopts.push(body);
    UNRESOLVED_ENTRIES.splice(0, UNRESOLVED_ENTRIES.length);
    return [200, { status: "adopted", moved: [{ id: body.entries[0] }], already: [], changed: [], missing: [] }];
  }
  if (url.pathname === "/ui/api/history/repos" && scenario === "history_adopt" && UNRESOLVED_ENTRIES.length) {
    return [200, { repos: [UNRESOLVED_REPO, ...HISTORY_REPOS] }];
  }
  if (url.pathname === "/ui/api/history" && query.get("workspace") === "unresolved") {
    return [200, { workspace: "unresolved", name: "Without a project", root: "/state/unresolved", file: "current",
                   files: ["current"], total: UNRESOLVED_ENTRIES.length, bytes: 300, entries: UNRESOLVED_ENTRIES,
                   index: UNRESOLVED_ENTRIES.map(({ id, timestamp, agent, persona_action }) => ({ id, timestamp, agent, persona_action })) }];
  }
  if (url.pathname === "/ui/api/history/delete" && init.method === "POST") {
    const body = JSON.parse(init.body);
    historyPosts.push(body);
    const index = HISTORY_ENTRIES.findIndex((entry) => entry.id === body.entry && entry.timestamp === body.time);
    if (index < 0) return [409, { status: "error", error: "entry_changed: the entry is no longer there as shown" }];
    HISTORY_ENTRIES.splice(index, 1);
    return [200, { status: "deleted" }];
  }
  if (url.pathname === "/ui/api/history/repos") return [200, { repos: HISTORY_REPOS }];
  if (url.pathname === "/ui/api/history/search") {
    return [200, { q: query.get("q"), repos: query.get("q") === "needle" ? [{ workspace: "w-2", matches: 3 }] : [] }];
  }
  if (url.pathname === "/ui/api/history/source") {
    return [200, { workspace: query.get("workspace"), file: query.get("file"), text: "---\nrepo: x\n---\nraw " + query.get("file") }];
  }
  if (url.pathname === "/ui/api/history") {
    const file = query.get("file") || "current", entries = file === "current" ? HISTORY_ENTRIES : ARCHIVE_ENTRIES;
    // `before` counts from the oldest entry, as the daemon's does.
    const before = query.get("before"), first = before === null || query.get("entry");
    let start = first ? 0 : Math.max(0, entries.length - Number(before)), limit = Number(query.get("limit") || 20), focus;
    if (query.get("entry")) {
      focus = entries.findIndex((entry) => entry.id === query.get("entry"));
      limit = Math.max(limit, focus + 1);
    }
    const out = { workspace: query.get("workspace"), name: "agents", root: "/code/agents", file, files: ["current", "2026-09"],
                  total: entries.length, bytes: 600000, entries: entries.slice(start, start + limit) };
    if (first) out.index = entries.map(({ id, timestamp, agent, persona_action }) => ({ id, timestamp, agent, persona_action }));
    if (focus !== undefined) out.focus = focus;
    return [200, out];
  }
  return uiData(path, init);
}

// --- Memory (#297): a scripted /ui/api/memory ------------------------------------------------
// The project "agents" holds three items in ~/.claude, two linked by MEMORY.md, which also links a
// missing file; ~/.claude-work holds one item of it. Writes are recorded in `memoryCalls`.
const MEM_MAIN = "/home/me/.claude", MEM_WORK = "/home/me/.claude-work", MEM_PROJECT = "-home-me-code-agents";
const memNote = (name, type, description, body) =>
  "---\nname: " + name + "\ndescription: \"" + description + "\"\nmetadata:\n  type: " + type + "\n---\n\n" + body + "\n";
const memItem = (file, name, type, description, body) => ({ file, name, type, description, modified: "2026-10-05T10:00:01Z",
  changed: "2026-10-05T10:00:01Z", mtime: new Date(Date.now() - 3600000).toISOString(), bytes: 120, editable: true,
  frontmatter: true, text: memNote(name, type, description, body), sha256: (file.replace(/\W/g, "") + "0".repeat(64)).slice(0, 64) });
const MEMORY_ITEMS = [memItem("workflow.md", "workflow", "feedback", "restate first", "See [[zsh]] and [[nobody]]."),
                      memItem("zsh.md", "zsh", "reference", "arrays start at 1", "Body of zsh."),
                      { ...memItem("loose.md", null, null, null, ""), text: "no frontmatter\n" }];
let memoryIndex = "- [Workflow](workflow.md) — restate first\n- [zsh](zsh.md) — arrays\n- [Gone](gone.md) — deleted\n";
const memLinks = () => memoryIndex.split("\n").map((line, k) => {
  const match = /\[(.*)\]\((.*)\)/.exec(line);
  return match && { title: match[1], file: match[2], line: k + 1 };
}).filter(Boolean);
const MEMORY_ROWS = [
  { key: "claude:" + MEM_PROJECT, client: "claude", project: MEM_PROJECT, name: "agents", root: "/home/me/code/agents", workspace: "w-1",
    places: [{ store: MEM_MAIN, label: "~/.claude", items: 3, newest: new Date(Date.now() - 2 * 60000).toISOString() },
             { store: MEM_WORK, label: "~/.claude-work", items: 1, newest: new Date(Date.now() - 3 * 3600000).toISOString() }],
    items: 4, newest: new Date(Date.now() - 2 * 60000).toISOString() },
  { key: "claude:", client: "claude", project: "", name: "Outside projects", root: null, workspace: null,
    places: [{ store: MEM_MAIN, label: "~/.claude", items: 1, newest: new Date(Date.now() - 86400000).toISOString() }],
    items: 1, newest: new Date(Date.now() - 86400000).toISOString() },
];
const memoryCalls = [];
function memoryData(path, init) {
  const url = new URL("http://127.0.0.1" + path), query = url.searchParams, method = init.method || "GET";
  const body = init.body ? JSON.parse(init.body) : null;
  if (method !== "GET") memoryCalls.push([method, url.pathname, body]);
  if (scenario === "memory_codex") return memoryCodex(url, method);
  if (url.pathname === "/ui/api/memory/projects") {
    return [200, { stores: [{ store: MEM_MAIN, label: "~/.claude", client: "claude" }, { store: MEM_WORK, label: "~/.claude-work", client: "claude" }],
                   projects: MEMORY_ROWS, notes: ["Codex: no memory files.", "Cursor keeps no memory in files."] }];
  }
  if (url.pathname === "/ui/api/memory/search") {
    return [200, { q: query.get("q"), projects: query.get("q") === "needle" ? [{ key: "claude:", matches: 1 }] : [] }];
  }
  if (url.pathname === "/ui/api/memory" && method === "GET") {
    const store = query.get("store"), main = store === MEM_MAIN, project = query.get("project");
    const items = project === "" ? [memItem("routing.md", "routing", "feedback", "d", "x")]
      : main ? MEMORY_ITEMS : [memItem("zsh.md", "zsh", "reference", "older", "Older zsh.")];
    const links = main && project ? memLinks() : [];
    const label = main ? "~/.claude" : "~/.claude-work", other = main ? MEM_WORK : MEM_MAIN;
    return [200, { store, label, client: "claude", project, key: "claude:" + project, name: project ? "agents" : "Outside projects",
                   root: project ? "/home/me/code/agents" : null, dir: store + "/projects/" + project + "/memory", items,
                   index: { exists: links.length > 0, sha256: links.length ? "i".repeat(64) : null, text: links.length ? memoryIndex : null, links },
                   not_indexed: items.filter((item) => !links.some((link) => link.file === item.file)).map((item) => item.file),
                   broken: links.filter((link) => !items.some((item) => item.file === link.file)),
                   places: [{ store: MEM_MAIN, label: "~/.claude" }, { store: MEM_WORK, label: "~/.claude-work" }],
                   targets: [{ store: other, label: main ? "~/.claude-work" : "~/.claude" }] }];
  }
  if (url.pathname === "/ui/api/memory/file" && method === "PUT") {
    if (body.text === "CONFLICT") return [409, { status: "error", error: "file_changed: zsh.md changed since it was shown" }];
    if (body.file === "MEMORY.md") {
      memoryIndex = body.text;
      return [200, { status: "saved", indexed: false }];
    }
    const item = MEMORY_ITEMS.find((entry) => entry.file === body.file);
    if (body.sha256 === null && item) return [409, { status: "error", error: "file_exists: " + body.file + " already exists" }];
    if (item) item.text = body.text;
    else MEMORY_ITEMS.push({ ...memItem(body.file, body.file.slice(0, -3), "feedback", "new", ""), text: body.text });
    return [200, { status: body.sha256 === null ? "created" : "saved", indexed: !!body.index }];
  }
  if (url.pathname === "/ui/api/memory/delete") {
    MEMORY_ITEMS.splice(MEMORY_ITEMS.findIndex((item) => item.file === body.file), 1);
    return [200, { status: "deleted", trash: "/state/memory-trash/x/claude/" + body.project + "/" + body.file }];
  }
  if (url.pathname === "/ui/api/memory/copy") {
    if (!body.move && !body.replace_sha256) {
      return [409, { status: "error", error: "target_exists: ~/.claude-work already has " + body.file,
                     target: { store: MEM_WORK, label: "~/.claude-work", sha256: "t".repeat(64), text: "Older zsh.\n" } }];
    }
    if (body.move) MEMORY_ITEMS.splice(MEMORY_ITEMS.findIndex((item) => item.file === body.file), 1);
    return [200, { status: body.move ? "moved" : "copied", indexed: true, trash: body.move ? "/state/memory-trash/y" : undefined,
                   source_index_warning: body.move ? "file_changed: MEMORY.md changed since it was shown" : undefined }];
  }
  return uiData(path, init);
}

// memory_codex: one Codex store, whose files are plain text and which keeps no index.
const MEM_CODEX = "/home/me/.codex";
function memoryCodex(url, method) {
  const place = { store: MEM_CODEX, label: "~/.codex", items: 1, newest: new Date(Date.now() - 3600000).toISOString() };
  if (url.pathname === "/ui/api/memory/projects") {
    return [200, { stores: [{ store: MEM_CODEX, label: "~/.codex", client: "codex" }], notes: ["Cursor keeps no memory in files."],
                   projects: [{ key: "codex:", client: "codex", project: "", name: "Codex memories", root: null, workspace: null,
                                places: [place], items: 1, newest: place.newest }] }];
  }
  if (url.pathname === "/ui/api/memory" && method === "GET") {
    const item = { ...memItem("facts.md", null, null, null, ""), text: "# not *rendered*\n" };
    return [200, { store: MEM_CODEX, label: "~/.codex", client: "codex", project: "", key: "codex:", name: "Codex memories",
                   root: null, dir: MEM_CODEX + "/memories", items: [item],
                   index: { exists: false, sha256: null, text: null, links: [] }, not_indexed: ["facts.md"], broken: [],
                   places: [{ store: MEM_CODEX, label: "~/.codex" }], targets: [] }];
  }
  if (url.pathname === "/ui/api/memory/file" && method === "PUT") return [200, { status: "created", indexed: false }];
  return [404, { error: "not_found" }];
}

const flow = (id, source, title, content, extra = {}) => ({ id, source, title, content, ...extra });
const rule = (id, short_name, description, body, enabled = true) =>
  ({ id, short_name, description, body, enabled, declared_by: [] });
function searchData(path) {
  if (path.startsWith("/ui/api/flows")) {
    if (!path.includes("with_content=1")) throw new Error("the page must ask for flow content");
    return {
      flows: [flow("user:alpha", "user", "Alpha plan", "deploy steps"),
              flow("user:beta", "user", "Beta", "a mention of ALPHA here, flow chart"),
              flow("review", "builtin", "Review", "the needle phrase", { qualified_id: "builtin:review" })],
      repositories: [{ key: "r", label: "github.com/o/r", issues: [],
                       flows: [flow("repo:x", "repo", "Repo flow", "needle in the text", { repo_key: "r" })] }],
    };
  }
  return {
    items: [rule("rule-a", "Security", "first", "contains logging"), rule("rule-b", "Logging style", "second", "nothing"),
            rule("rule-c", "Third", "third", "Logging and security", false)],
  };
}

const raceFlow = (id, title) => ({ id: `user:${id}`, source: "user", title, revision: id.repeat(64),
                                    persona: null, persona_source: null });
async function personaRace(path, init) {
  if (path.startsWith("/ui/api/flows")) {
    return respond(200, { flows: [raceFlow("a", "Alpha"), raceFlow("b", "Beta")], repositories: [] });
  }
  if (path === "/ui/api/flow/persona") {
    await new Promise((resolve) => { releasePersonaPut = resolve; });
    return respond(200, { status: "saved", flow: raceFlow("a", "Alpha") });
  }
  if (path.startsWith("/ui/api/flow?")) {
    const id = new URLSearchParams(path.split("?")[1]).get("id");
    if (id === "user:b") await sleep(100);  // B is still loading when the save answers
    return respond(200, { flow: raceFlow(id.slice(5), id === "user:b" ? "Beta" : "Alpha"),
                          content: "# T\n", history: [] });
  }
  if (path === "/ui/api/agents") return respond(200, { agents: [] });
  return respond(200, { items: [] });
}

// --- library sync: a scripted /ui/api/sync -------------------------------------------------
// `syncState` answers GET /ui/api/sync; `syncReplies["METHOD /path"]` queues other answers (the
// last one repeats); `syncCalls` records [method, path with query, body] of every sync request. A
// request answers what `syncState` held when it was sent, also when a hold makes it answer later.
const syncCalls = [];
const syncReplies = {};
const PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaFakeKeyForTests agents-core-sync:mac-1a2b";
const SYNC_OFF = { state: "off", reason: null, message: "sync is not set up", conflicts: 0, set_up: false, started: null,
                   github: null, conflict_list: [], suggested_label: "mac-1a2b", repository: null, github_repository: null,
                   loop: { syncing: false, next_fetch_seconds: null } };
let syncState = { ...SYNC_OFF };
function syncAnswer(method, path, body) {
  syncCalls.push([method, path, body]);
  const queue = syncReplies[method + " " + path.split("?")[0]];
  if (queue && queue.length) return queue.length > 1 ? queue.shift() : queue[0];
  if (method === "GET" && path.split("?")[0] === "/ui/api/sync") return [200, syncState];
  return [404, { error: "not_found" }];
}
const reply = (key, ...answers) => { syncReplies[key] = answers; };
const syncHolds = {};  // "METHOD /path" -> { promise, release }: that request answers when released
const hold = (key) => {
  let release;
  syncHolds[key] = { promise: new Promise((resolve) => { release = resolve; }), release: () => { delete syncHolds[key]; release(); } };
  return syncHolds[key];
};
const minutesAgo = (minutes) => new Date(Date.now() - minutes * 60000).toISOString();
const FLOW_CONFLICT = { id: "20261005T120000000000Z-aaaaaaaaaa", path: "common/doc.md", flow: "user:doc", repo_key: null,
                        kind: "both_changed", kept: "remote", machine: "laptop", time: "2026-10-05T12:00:00+00:00",
                        deleted_on: null, reason: "overlapping_changes", overlaps: 2, mine: "version" };
const PERSONA_CONFLICT = { id: "20261005T120100000000Z-bbbbbbbbbb", path: "personas/common/doc.json", flow: "user:doc",
                           repo_key: null, kind: "both_changed", kept: "remote", machine: "laptop",
                           time: "2026-10-05T12:01:00+00:00", deleted_on: null, reason: "not_text", mine: "content" };
const OLD_ENTRY = { time: "2026-10-05T09:00:00+00:00", result: "ok", machine: "mac-1a2b", sent: ["user:old"], received: [],
                    received_from: [], scripts: [], conflicts: 0 };
const started = () => ({
  state: "synced", reason: null, message: null, set_up: true, started: "2026-10-01T10:00:00+00:00", last_success: minutesAgo(2),
  last_attempt: minutesAgo(2), retry_at: null, remote: "github.com/octocat/agents-library",
  repository: "octocat/agents-library", github_repository: "octocat/agents-library", ssh: true, branch: "main",
  label: "mac-1a2b", identity: { name: "Owner", email: "owner@example.com" }, pending: 0, stale: false,
  conflicts: 2, conflict_list: [FLOW_CONFLICT, PERSONA_CONFLICT], fetch_minutes: 5, ask_new_repositories: false,
  activity: [OLD_ENTRY, { time: "2026-10-05T11:00:00+00:00", result: "ok", machine: "mac-1a2b", sent: [],
                          received: ["user:tool"], received_from: ["laptop"], scripts: ["common/tool.py"], conflicts: 0,
                          merged: ["user:doc"] }],
  announced_groups: [{ group: "repos/abc", origin: "github.com/o/r", time: "2026-10-05T11:00:00+00:00" }],
  pending_groups: ["repos/def"], pending_files: [], blocked: [], public_key: PUBLIC_KEY,
  github: { connected: true, login: "octocat", host: "github.com", reconnect_needed: false, warning: null },
  loop: { state: "running", active: true, syncing: false, held: null, next_fetch_seconds: 240, last_cycle: null },
});
if (["sync_dashboard", "sync_notice", "sync_more", "sync_round2"].includes(scenario)) syncState = started();
// Set up over SSH, then the page was reloaded; some setups stopped at the host's fingerprints.
if (["sync_hostkey", "sync_busy_radio", "sync_connection_choice", "sync_connection_recovery",
     "sync_comparison_recovery", "sync_preview_error"].includes(scenario)) {
  syncState = { ...SYNC_OFF, state: "waiting_for_access", set_up: true, started: null, suggested_label: undefined,
                repository: "git.example.com/me/library", ssh: true,
                host_key_unconfirmed: ["sync_hostkey", "sync_busy_radio"].includes(scenario), label: "laptop",
                identity: { name: "Owner", email: "owner@example.com" }, public_key: PUBLIC_KEY };
}
// Set up on GitHub, stopped before GitHub's host keys were stored, then the page was reloaded.
if (scenario === "sync_hostkey_github") {
  syncState = { ...SYNC_OFF, state: "waiting_for_access", set_up: true, started: null, suggested_label: undefined,
                repository: "octocat/agents-library", github_repository: "octocat/agents-library", ssh: true,
                host_key_unconfirmed: true, label: "laptop", identity: { name: "Owner", email: "owner@example.com" },
                public_key: PUBLIC_KEY, github: { connected: true, login: "octocat", host: "github.com" } };
}

// --- the Autodev page (#348): a scripted /ui/api/autodev ----------------------------------------
// The settings are the daemon's defaults, as the test passes them (`editable(DEFAULTS)`); `autodevCalls`
// records [method, path, body] of every request. A save whose slots are not HH:MM is refused as the
// daemon refuses it. As the daemon's revision leaves out enabled and mode, the switch keeps it; a
// scenario changes it, with the settings, for a change made elsewhere. autodev_stored starts with
// stored values the lists lack and a stored run mode; autodev_invalid with an invalid autodev.json;
// autodev_ready with a recent passing `autodev ready` recorded and a current acceptance (#350), so
// run is offered.
const AUTODEV_DEFAULTS = isAutodev ? JSON.parse(process.env.AUTODEV_DEFAULTS) : null;
const CLAUDE_EFFORT_LIST = ["low", "medium", "high", "xhigh", "max"];
const CODEX_EFFORT_LIST = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"];
const autodevCalls = [];
const autodevState = { revision: "", enabled: false, mode: "dry-run",
                       settings: AUTODEV_DEFAULTS && JSON.parse(JSON.stringify(AUTODEV_DEFAULTS)) };
if (scenario === "autodev_stored") {
  autodevState.enabled = true;
  autodevState.mode = "run";
  autodevState.settings.stages.select.claude.effort = "ultra";
  autodevState.settings.delegates["code-review-pass"].effort_followup = "minimal";
}
let autodevReady = scenario === "autodev_ready";  // what the daemon's check of the recorded result says now
const autodevHolds = {};  // "METHOD path" -> { promise, release }: the next such request answers on release
const holdAutodev = (key) => {
  let release;
  const promise = new Promise((resolve) => { release = resolve; });
  autodevHolds[key] = { promise };
  return release;
};
const COMMITS = { available: false, reason: "codex_stage_commit_unsupported", checked: null,
                  message: "this stage commits, and a Codex stage cannot (workspace-write keeps .git read-only)" };
function autodevPayload() {
  if (scenario === "autodev_invalid") {
    return { ...autodevValidPayload(), revision: "", problems: ["times must be a non-empty list of HH:MM"], settings: null,
             codex: null, status: { ...autodevValidPayload().status, enabled: null, mode: null, next_slot: null } };
  }
  return autodevValidPayload();
}
function autodevValidPayload() {
  const select = scenario === "autodev_codex"
    ? { available: true, reason: null, message: null, checked: "2026-10-11T11:00:00+00:00" }
    : { available: false, reason: "not_checked", checked: null,
        message: "the stage probes have not passed yet: run `python -m src.schedules codex-probe --kind stage --confirm-live-probe`" };
  return {
    revision: autodevState.revision, problems: null, settings: autodevState.settings, defaults: AUTODEV_DEFAULTS,
    choices: { clients: ["claude", "codex"], modes: ["dry-run", "run"], limits: ["max_reviews", "max_bot_rounds", "max_wait_minutes"],
               efforts: { claude: CLAUDE_EFFORT_LIST, codex: CODEX_EFFORT_LIST }, agents: ["code_reviewer", "software_engineer", "sysadmin"] },
    capabilities: { claude: { client: "claude", efforts: CLAUDE_EFFORT_LIST, version: "2.1.296", source: "installed" },
                    codex: { client: "codex", efforts: CODEX_EFFORT_LIST, version: "0.162.1", source: "installed" } },
    codex: { installed: true, version: "0.162.1", stages: { select, implement: COMMITS, submit: COMMITS } },
    status: { enabled: autodevState.enabled, mode: autodevState.mode, next_slot: "2026-10-12T13:47:00+00:00",
              scheduler: { installed: false, supported: true },
              runs: [{ run_id: "20261011T134700Z-bbbbbb", mode: "dry-run", trigger: { kind: "slot", at: "x" }, status: "failed: infra",
                       reason: "network: github.com unreachable", started: "2026-10-11T13:47:05+00:00" },
                     { run_id: "20261011T021700Z-aaaaaa", mode: "dry-run", trigger: { kind: "slot", at: "y" }, status: "completed",
                       decision: "select", started: "2026-10-11T02:17:05+00:00" }],
              automatic: autodevReady ? AUTODEV_READY : AUTODEV_NOT_READY },
  };
}
const AUTODEV_RISKS = [{ row: 1, risk: "A model read the keys", residual_risk: "a sandbox bug" },
                       { row: 2, risk: "An agent decided", residual_risk: "agents act under the owner's account" },
                       { row: 4, risk: "The agent pushed to main", residual_risk: "a broker bug" }];
const AUTODEV_READY = { can_enable: true, missing: [], checked: "2026-10-11T09:05:00+00:00", passed: true,
                        fresh_minutes: 15, accepted: "2026-10-11T09:00:00+00:00", risks: AUTODEV_RISKS,
                        risk_list_sha256: "v1" };
const AUTODEV_NOT_READY = { can_enable: false, checked: "2026-10-11T09:05:00+00:00", passed: false, fresh_minutes: 15,
  accepted: null, risks: AUTODEV_RISKS, risk_list_sha256: "v1",
  missing: ["the last `python -m src.schedules autodev ready` (2026-10-11T09:05:00+00:00) did not pass", "the API token",
            "sandbox probe implement in scheduled mode: no record; run `python -m src.schedules probe "
            + "--mode scheduled --kind implement --confirm-live-probe`"] };
function autodevAnswer(method, path, body) {
  autodevCalls.push([method, path, body]);
  if (method === "GET" && path === "/ui/api/autodev") return [200, autodevPayload()];
  if (method === "PUT" && path === "/ui/api/autodev") {
    if (body.expected_revision !== autodevState.revision) return [409, { status: "error", error: "config_changed",
      message: "autodev.json changed since the page read it; reload to see it" }];
    const wrong = body.settings.times.filter((time) => !/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(time));
    if (wrong.length) {
      const problems = wrong.map((time) => `times: '${time}' is not a time of day HH:MM`);
      return [400, { status: "error", error: "invalid_settings", message: "not saved: " + problems[0], problems }];
    }
    autodevState.settings = body.settings;
    autodevState.revision = "r" + autodevCalls.length;
    return [200, { ...autodevPayload(), saved: true, warnings: [] }];
  }
  if (method === "POST" && path === "/ui/api/autodev/enable") {
    if (body.mode === "run" && body.accept_shared_account !== true) {
      return [409, { status: "error", error: "acceptance_required", missing: [], risks: AUTODEV_RISKS,
                     message: "run mode starts real runs on the schedule under your GitHub account; turning it on needs "
                              + "accept_shared_account: true" }];
    }
    if (body.mode === "run" && !autodevReady) {
      return [409, { status: "error", error: "not_ready", missing: AUTODEV_NOT_READY.missing,
                     message: "the automatic mode is not ready: 3 condition(s) missing" }];
    }
    autodevState.enabled = true;
    autodevState.mode = body.mode;
    return [200, { ...autodevPayload(), result: { ok: true, enabled: true, mode: body.mode, scheduler_installed: false,
      note: "run `python -m src.schedules autodev install` so that ticks start" } }];
  }
  if (method === "POST" && path === "/ui/api/autodev/disable") {
    autodevState.enabled = false;
    return [200, { ...autodevPayload(), result: { ok: true, enabled: false } }];
  }
  return [404, { error: "not_found" }];
}

// --- the landing page (#188): a scripted /ui/api/overview and /ui/api/stats ---------------
const LANDING_OVERVIEW = {
  version: "26.10.06.1200",
  repository: { repository: "https://github.com/IEZhu/Agents", readme: "https://github.com/IEZhu/Agents#readme",
                docs: "https://github.com/IEZhu/Agents/blob/HEAD/docs/README.md", issues: "https://github.com/IEZhu/Agents/issues" },
  model: { name: "microsoft/harrier-oss-v1-270m", size: 1181116006 },
  counts: { agents: 45, rules: 6, skills: 70, implants: 57, flows: { builtin: 28, personal: 3, repository: 2 } },
  directories: [{ id: "installation", label: "Installation", path: "/opt/agents", size: 2147483648 },
                { id: "logs", label: "Logs of stdio servers", path: "/opt/agents/logs", size: null }],
  apps: { "claude-code": { configured: true, scopes: ["claude:user"] }, "claude-desktop": { configured: false, scopes: [] },
          codex: { configured: true, scopes: ["codex:user"] }, cursor: { configured: false, scopes: [] } },
  registrations: { auto: true, updated_at: "2026-10-11T08:30:00+00:00", clients: {
    claude: { status: "upgraded", files: ["/home/u/.claude.json"], backup: "/state/backups/1" },
    codex: { status: "skipped", files: [], reason: "/home/u/repo/.codex/config.toml: its Agents-Core entry was not written by this installation" },
    cursor: { status: "current", files: [] } },
    warnings: [{ warning: "duplicate_claude_code_server", profile: "/home/u/.claude",
                 message: "Claude Code (/home/u/.claude) has the Agents-Core server of the agents-core@x plugin and also Agents-Core entries in: user (/home/u/.claude.json)." }] },
};
const landingDay = (offset, answers) => ({ date: new Date(Date.now() - offset * 86400000).toISOString().slice(0, 10), answers });
const landingEvent = (number, app, agent, action, repository) => ({
  id: number.toString(16).padStart(12, "0"), time: minutesAgo(number), agent, action, workspace: "w-1", repository, app });
const LANDING_STATS = {
  computed_at: new Date().toISOString(), uptime_seconds: 3 * 3600 + 12 * 60, connected_window_seconds: 300,
  answers: { today: 4, last_7_days: 10, last_30_days: 16,
             per_day: Array.from({ length: 30 }, (_, index) => landingDay(29 - index, index === 29 ? 4 : index === 10 ? 8 : index % 7 === 0 ? 1 : 0)),
             per_agent: [{ agent: "software_engineer", answers: 9 }, { agent: "lawyer", answers: 7 }],
             per_repository: [{ workspace: "w-1", name: "Agents", answers: 12 }, { workspace: "w-2", name: "site", answers: 4 }],
             per_action: { keep: 10, switch: 4, refresh: 1, restore: 0, other: 0, none: 1 },
             per_app: [{ app: "claude-code", answers: 12 }, { app: "unknown", answers: 4 }] },
  events: [landingEvent(1, "claude-code", "ux_designer", "switch", "Agents"), landingEvent(2, "codex", "lawyer", "keep", "site"),
           landingEvent(3, null, "software_engineer", null, "Agents"), landingEvent(4, "cursor", "lawyer", "keep", "site")],
  skipped: [{ workspace: "w-3", name: "gone", reason: "missing" }],
  apps: [{ app: "claude-code", connected: true, streams: 1, last_seen: minutesAgo(1), requests_today: 12, client: "claude-code",
           version: "2.0.14", initialized: minutesAgo(50), workspace: "Agents" },
         { app: "unknown", connected: false, streams: 0, last_seen: minutesAgo(30), requests_today: 3, client: null, version: null,
           initialized: null, workspace: null }],
};
const LANDING_EMPTY = { ...LANDING_STATS, uptime_seconds: 42, events: [], skipped: [], apps: [],
  answers: { today: 0, last_7_days: 0, last_30_days: 0, per_day: Array.from({ length: 30 }, (_, index) => landingDay(29 - index, 0)),
             per_agent: [], per_repository: [], per_action: {}, per_app: [] } };
// The Updates section (#381): the channel as /ui/api/overview and /ui/api/updates answer it.
const downgrading = scenario.startsWith("landing_updates_down");
let updatesNow = {
  configured_branch: downgrading ? "dev" : "main", source: downgrading ? ".env" : "default",
  checked_out_branch: downgrading ? "dev" : "main", action: "follow", revision: "r1", auto_update: true, interval: 900,
  last_run: { time: "2026-10-14T10:00:00+00:00", state: "up_to_date" }, choices: ["main", "dev"],
  update_command: ".venv/bin/python -m src.daemon update",
  when: "Updates fast-forward " + (downgrading ? "dev" : "main") + " at the next scheduled run (every 15 min, when the service is idle), or now with `.venv/bin/python -m src.daemon update`. A saved change applies the same way.",
};
const updatesPuts = [];
function updatesAnswer(method, body) {
  if (method === "GET") return [200, { version: LANDING_OVERVIEW.version, updates: updatesNow }];
  updatesPuts.push(body);
  if (scenario === "landing_updates_conflict") {
    updatesNow = { ...updatesNow, configured_branch: "dev", source: ".env", revision: "r2", action: "switch",
                   when: "The switch from main to dev happens at the next scheduled run." };
    return [409, { status: "error", error: "conflict", message: "the update channel changed since it was read; reload and try again" }];
  }
  if (body.expected_revision !== updatesNow.revision) return [409, { status: "error", error: "conflict", message: "stale" }];
  if (downgrading && !body.allow_downgrade) {
    return [409, { status: "error", error: "downgrade", message: "origin/main does not contain HEAD 0123456789ab of dev: "
      + "switching would go back to older code, and state or .env changes that newer code made may not be read by it; "
      + "confirm with --allow-downgrade" }];
  }
  const from = updatesNow.checked_out_branch;
  updatesNow = { ...updatesNow, configured_branch: body.branch, source: ".env", revision: "r2",
                 action: body.branch === from ? "follow" : "switch",
                 when: "The switch from " + from + " to " + body.branch + " happens at the next scheduled run (every 15 min, when the service is idle), or now with `.venv/bin/python -m src.daemon update`." };
  return [200, { version: LANDING_OVERVIEW.version, updates: updatesNow,
                 saved: { branch: body.branch, downgrade: !!body.allow_downgrade } }];
}
function landingData(path, init) {
  if (path === "/ui/api/overview") return [200, { ...LANDING_OVERVIEW, updates: updatesNow }];
  if (path === "/ui/api/updates") return updatesAnswer(init.method || "GET", init.body ? JSON.parse(init.body) : null);
  if (path === "/ui/api/stats") return [200, scenario === "landing_empty" ? LANDING_EMPTY : LANDING_STATS];
  return agentsData(path, init);  // the flows, the other tabs and the sync status
}

const docHandlers = {};
const windowHandlers = {};
let narrowNow = false;  // ui_place: the stylesheet's narrow layout applies
const storage = new Map(scenario === "ui_narrow_stored" ? [["agents-ui-toc-hidden", "0"]] : []);
// The landing page (#188) opens /ui unless its choice says otherwise; the other scenarios start where
// they always did, on Flows, and their reports leave the choice out.
const LANDING_OFF = "agents-ui-landing-off";
if (!scenario.startsWith("landing") || scenario === "landing_stored_off") storage.set(LANDING_OFF, "1");
const stored = () => [...storage.entries()].filter(([key]) => key !== LANDING_OFF || scenario.startsWith("landing"));
// The page's timers of a second or more (the 30 s status poll, the sign-in poll) never run by
// themselves: a scenario fires them, and none keeps Node alive at the end.
const timers = [];
const fakeTimers = new WeakSet();
function pageSetTimeout(handler, delay, ...args) {
  if (!(delay >= 1000)) return setTimeout(handler, delay, ...args);
  const timer = { handler, delay, args, cleared: false };
  fakeTimers.add(timer);
  timers.push(timer);
  return timer;
}
function pageClearTimeout(timer) {
  if (timer && fakeTimers.has(timer)) timer.cleared = true;
  else clearTimeout(timer);
}
const pendingTimers = (delay) => timers.filter((timer) => !timer.cleared && !timer.fired && (delay === undefined || timer.delay === delay));
async function fireTimers(delay) {
  for (const timer of pendingTimers(delay)) {
    timer.fired = true;
    timer.handler(...timer.args);
  }
  await sleep(30);
}
// The Work map scenarios' viewport width (Present's readable floor scales with it), their tab's
// sessionStorage (workmap_present starts presenting), and a ResizeObserver whose callback a scenario
// runs itself, as a browser would after a box changed size.
let viewportWidth = 1920;
const session = new Map(scenario === "workmap_present" ? [["agents-core.workmap-present", "1"]] : []);
const resizeObservers = [];
class StubResizeObserver {
  constructor(callback) { this.callback = callback; this.observed = new Set(); resizeObservers.push(this); }
  observe(target) { this.observed.add(target); }
  disconnect() { this.observed.clear(); }
}
// The map select as a browser keeps it, an HTML single-select of display size 1: one option is always
// selected once there is one. An option inserted into a select with none selected is selected; selecting
// one deselects the others; deselecting the selected one selects the first again, so `selected` read
// back is not what was assigned. `value` is the selected option's.
function browserSelect(select) {
  select.tag = "select";
  const options = () => select.children.flatMap((child) => (child.tag === "optgroup" ? child.children : [child]))
    .filter((child) => child.tag === "option");
  const settle = () => {
    const all = options();
    if (all.length && !all.some((option) => option.chosen)) all[0].chosen = true;
  };
  const adopt = (option) => {
    if (option.tag !== "option" || "chosen" in option) return;
    option.chosen = false;
    Object.defineProperty(option, "selected", {
      get: () => option.chosen,
      set: (value) => {
        if (value) for (const other of options()) other.chosen = false;
        option.chosen = Boolean(value);
        settle();
      },
    });
  };
  const watch = (parent) => {
    const append = parent.appendChild;
    parent.appendChild = (child) => {
      append(child);
      if (child.tag === "optgroup") watch(child);
      adopt(child);
      settle();
    };
  };
  watch(select);
  Object.defineProperty(select, "value", {
    get: () => (options().find((option) => option.chosen) || { value: "" }).value, set: () => {} });
}
if (isWorkmap) browserSelect(byId("wm-map"));
// A passkey for the decisions* scenarios: navigator.credentials as Chrome has it, answering with fixed bytes.
const fakeCredential = () => ({
  rawId: bytesOf([99, 114, 101, 100]),
  response: { clientDataJSON: bytesOf([123, 125]), authenticatorData: bytesOf([1, 2, 3]), signature: bytesOf([48, 6]),
              getPublicKey: () => bytesOf([48, 89, 1]), getPublicKeyAlgorithm: () => -7,
              getAuthenticatorData: () => bytesOf([4, 5, 6]) } });
const navigatorStub = { credentials: {
  create: async ({ publicKey }) => {
    credentialCalls.push(["create", { ...publicKey, challenge: plainBytes(publicKey.challenge),
                                      user: { ...publicKey.user, id: plainBytes(publicKey.user.id) } }]);
    return fakeCredential();
  },
  get: async ({ publicKey }) => {
    credentialCalls.push(["get", { ...publicKey, challenge: plainBytes(publicKey.challenge),
                                   allowCredentials: publicKey.allowCredentials.map((item) => ({ ...item, id: plainBytes(item.id) })) }]);
    if (rejectNextGet) {
      rejectNextGet = false;
      throw Object.assign(new Error("The operation either timed out or was not allowed."), { name: "NotAllowedError" });
    }
    return fakeCredential();
  } } };
// The page measures what its font draws with a canvas's TextMetrics. decisions_objchar plays a font that gives U+16A0,
// which no table of the page holds, no advance and no ink, U+16A1 an advance and no ink, U+16A2 ink and no advance,
// and every other code point both, and records each measurement with the font it was asked in; every other scenario
// has no canvas context, as a page without one.
const canvasCalls = [];
const playedFont = scenario === "decisions_objchar" ? new Map([[String.fromCodePoint(0x16A0), [0, false]],
  [String.fromCodePoint(0x16A1), [9, false]], [String.fromCodePoint(0x16A2), [0, true]]]) : null;
function canvasStub() {
  const canvas = element("", "canvas");
  canvas.getContext = (kind) => (kind === "2d" && playedFont ? {
    font: "10px sans-serif",
    measureText(text) {
      canvasCalls.push([text, this.font]);
      const [width, ink] = playedFont.get(text) || [9, true];
      return { width, actualBoundingBoxLeft: 0, actualBoundingBoxRight: ink ? 8 : 0,
               actualBoundingBoxAscent: ink ? 10 : 0, actualBoundingBoxDescent: ink ? 2 : 0 };
    },
  } : null);
  return canvas;
}
const documentStub = {
  getElementById: byId, createElement: (tag) => (tag === "canvas" ? canvasStub() : element("", tag)),
  createElementNS: (namespace, tag) => Object.assign(element("", tag), { namespace }),
  createTextNode: (text) => ({ nodeType: 3, textContent: text }),
  addEventListener(type, handler) { (docHandlers[type] = docHandlers[type] || []).push(handler); },
  visibilityState: "visible", title: html.match(/<title>([^<]*)<\/title>/)[1],
  documentElement: element("", "html"),  // the theme switch sets data-theme on it
};
const context = vm.createContext({
  document: documentStub,
  ...(isDecisions ? { navigator: navigatorStub, btoa, atob } : {}),
  window: {
    ...(isDecisions ? { PublicKeyCredential: function PublicKeyCredential() {} } : {}),
    addEventListener(type, handler) { (windowHandlers[type] = windowHandlers[type] || []).push(handler); },
    matchMedia: (query) => ({ matches: query.includes("reduced-motion") ? scenario.includes("reduced")
                                                                    : scenario.includes("narrow") || narrowNow }),
    get innerWidth() { return viewportWidth; },
  },
  sessionStorage: {
    getItem: (key) => (session.has(key) ? session.get(key) : null), setItem: (key, value) => session.set(key, String(value)),
    removeItem: (key) => session.delete(key),
  },
  ...(isWorkmap ? { ResizeObserver: StubResizeObserver } : {}),
  // ui_place measures stub boxes; the page reads the header gap, the pane's corner and the joint.
  getComputedStyle: () => ({ columnGap: "8px", borderTopLeftRadius: "22px", width: "13px" }),
  localStorage: {
    getItem: (key) => { if (scenario.endsWith("nostorage")) throw new Error("denied"); return storage.has(key) ? storage.get(key) : null; },
    setItem: (key, value) => { if (scenario.endsWith("nostorage")) throw new Error("denied"); storage.set(key, value); },
  },
  location: { hash: scenario === "used_code" ? "#code=used-code" : scenario === "autodev_link" ? "#autodev"
                : ["workmap", "workmap_refit", "workmap_present", "workmap_resize"].includes(scenario) ? "#workmap"
                : ["workmap_signout", "workmap_picker", "workmap_names", "workmap_races"].includes(scenario) ? "#workmap/ws-1/task%3A1"
                : scenario === "workmap_link" ? "#workmap/task%3A2"
                : ["workmap_retry", "workmap_choice"].includes(scenario) ? "#workmap/ws-2/task%3A2" : "",
              pathname: "/ui", ...(isDecisions ? { hostname: dqLocal ? "localhost" : "127.0.0.1", port: "8765" } : {}) },
  history: { replaceState(...args) { replacedUrls.push(args); } },
  fetch: fetchStub, alert(message) { alerts.push(message); }, confirm: (question) => { confirms.push(question); return confirmAnswer; },
  prompt: (question, suggested) => { prompts.push([question, suggested]); return suggested; },
  setTimeout: pageSetTimeout, clearTimeout: pageClearTimeout,
  console, URLSearchParams,
  Option: function Option(text, value) {
    const option = Object.assign(element(), { text, value });
    madeOptions.push(option);
    return option;
  },
});
for (const [index, tab] of ["flows", "agents", "rules", "skills", "implants", "history", "memory",
                            ...(isWorkmap ? ["workmap"] : []), ...(isDecisions ? ["decisions"] : [])].entries()) {
  const button = element();
  button.dataset.tab = tab;
  if (tab === "flows") button.classes.add("active");  // as the markup has it
  byId("tabs").children[index] = button;
}
for (const theme of ["auto", "light", "dark"]) {  // the header's theme switch, as the markup has it
  const button = element("", "button");
  button.dataset.theme = theme;
  byId("theme").children.push(button);
}
vm.runInContext(script, context);
await sleep(100);  // the page's start-up sequence

const fire = (target, type, event = {}) => {
  for (const handler of target.handlers[type] || []) handler({ target, ...event });
};
const press = (key, target) => {
  const event = { key, target, prevented: false, preventDefault() { this.prevented = true; } };
  for (const handler of docHandlers.keydown || []) handler(event);
  return event;
};
const search = byId("search");
const type = async (value) => { search.value = value; fire(search, "input"); await sleep(0); };
// The list as the user sees it: headings, entries with their "in text" chips, and the count.
const shown = () => ({
  list: byId("items").children.map((node) =>
    node.className === "item" || node.className.startsWith("item ")
      ? node.textContent + (node.children.some((c) => c.textContent === "in text") ? " [in text]" : "")
      : node.textContent),
  count: byId("search-count").textContent, query: search.value,
});
const openTab = async (tab) => {
  const button = byId("tabs").children.find((b) => b.dataset.tab === tab);
  fire(button, "click");
  await sleep(50);
};
const buttons = () => byId("items").children.filter((node) => node.className.startsWith("item"));

if (scenario === "search") {
  const steps = {};
  steps.initial = shown();
  await type("alpha");
  steps.alpha = shown();
  await type("  ALPHA   plan ");
  steps.and_terms = shown();
  await type("");
  steps.cleared = shown();
  await type("needle");
  steps.needle_user = shown();
  fire(byId("items").children[0].children[1], "click");  // the System switch
  steps.needle_system = shown();
  fire(byId("items").children[0].children[0], "click");  // back to User
  await type("nothing-matches");
  steps.none = shown();
  await type("flow");  // a name hit of a later group comes before a text-only hit of an earlier one
  steps.global_order = shown();
  fire(byId("items").children[0].children[1], "click");  // System
  await type("zzz");
  steps.system_none = shown();
  fire(byId("items").children[0].children[0], "click");  // back to User
  await type("user");  // a scope prefix of an ID is not part of the name
  steps.prefix = shown();
  await openTab("rules");
  steps.rules_query_empty = shown().query;
  await type("logging");
  steps.rules_logging = shown();
  await type("logging security");
  steps.rules_and = shown();
  await type("logging");
  byId("items").scrollTop = 120;
  fire(buttons()[1], "click");
  steps.scroll_kept = byId("items").scrollTop;
  steps.opened = { title: byId("c-title").textContent, hidden: byId("component").classList.contains("hidden") };
  await type("zzz");
  steps.filtered_out = { ...shown(), title: byId("c-title").textContent,
                         hidden: byId("component").classList.contains("hidden") };
  byId("items").scrollTop = 120;
  await type("log");
  steps.scroll_on_query = byId("items").scrollTop;
  await type("zzz");
  const skills = byId("tabs").children.find((b) => b.dataset.tab === "skills");
  fire(skills, "click");
  await type("sec");  // typed while the skills list is still loading
  steps.while_loading = shown();
  await sleep(150);
  steps.after_loading = shown();
  fire(byId("tabs").children.find((b) => b.dataset.tab === "rules"), "click");
  await sleep(50);
  await openTab("flows");
  steps.flows_query_kept = shown().query;
  await openTab("rules");
  steps.rules_query_kept = shown().query;
  const outside = press("/", { tagName: "BODY" });
  const typing = press("/", { tagName: "TEXTAREA" });
  steps.slash = { prevented: outside.prevented, focused: search.focused, typing_prevented: typing.prevented };
  fire(search, "keydown", { key: "Escape" });
  steps.escape = shown();
  await finish(steps);
}

const esc = (text) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const ser = (node) => {
  if (node.nodeType === 3) return esc(node.textContent);
  const attrs = Object.entries(node.attrs).map(([name, value]) => ` ${name}="${value}"`).join("");
  const cls = node.className ? ` class="${node.className}"` : "";
  if (node.tag === "br" || node.tag === "hr") return `<${node.tag}>`;
  return `<${node.tag}${cls}${attrs}>${esc(node.textContent || "")}${node.children.map(ser).join("")}</${node.tag}>`;
};
const findAll = (node, test, found = []) => {
  if (node.nodeType === 3) return found;
  if (test(node)) found.push(node);
  for (const child of node.children) findAll(child, test, found);
  return found;
};
const hasClass = (name) => (node) => (node.className || "").split(" ").includes(name);
// A rendered view as the user sees it: its classes, contents entries and document.
const snap = (id) => {
  const root = byId(id), doc = findAll(root, hasClass("md"))[0];
  return {
    hidden: root.classes.has("hidden"), toc_hidden: root.classes.has("toc-hidden"), no_toc: root.classes.has("no-toc"),
    dismissed: root.classes.has("toc-dismissed"),
    toc: findAll(root, hasClass("md-toc-item")).map((n) => n.className + ":" + n.textContent),
    hide_label: findAll(root, hasClass("md-toc-hide"))[0].textContent, html: doc.children.map(ser).join(""),
  };
};
const open = async (index) => { fire(buttons()[index], "click"); await sleep(40); };
const seg = (id, index) => byId(id).children[index];
// Which pane shows, and which controls the header shows for it.
const panes = () => ({
  shown: ["welcome", "editor", "component"].filter((id) => !byId(id).classes.has("hidden")),
  group: !byId("item-actions").classes.has("hidden"), pane: byId("item-actions").dataset.pane ?? null,
  e_actions: !byId("e-actions").classes.has("hidden"), c_actions: !byId("c-actions").classes.has("hidden"),
});

if (scenario === "render") {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const host = element("", "div");
  const rendered = context.renderMarkdown(Buffer.concat(chunks).toString("utf8"), host);
  const json = JSON.stringify({
    html: host.children.map(ser).join(""), meta: rendered.meta,
    headings: rendered.headings.map((h) => ({ level: h.level, text: h.text, id: h.id })),
  });
  await new Promise((resolve) => process.stdout.write(json + "\n", resolve));  // a pipe may hold a large result back
  process.exit(0);
}

if (isUi) {
  const out = {};
  if (scenario === "ui_user_rule_error") {
    userRuleToggle = { id: "user:team", description: "Unavailable cached user rule", declared_by: [], body: "",
                       enabled: null, revision: null, status: "error", error: "rule_invalid: corrupt subscription" };
    await openTab("rules");
    await open(0);
    await vm.runInContext("toggleItem()", context);
    out.damaged = { disabled: byId("c-toggle").disabled, writes: [...puts],
                    description: byId("c-description").textContent, body: byId("c-body").value };
    userRuleToggle = { id: "user:team", description: "Team rule", declared_by: [], body: "Repaired guidance",
                       enabled: true, revision: "r2" };
    await vm.runInContext("loadComponents('rules', 'user:team')", context);
    out.recovered = { disabled: byId("c-toggle").disabled, body: byId("c-body").value };
    await finish(out);
  }
  if (scenario === "ui_mandatory_rule") {
    userRuleToggle = { id: "human-decides", description: "Only a human decides", declared_by: [], body: "The rule",
                       enabled: true, mandatory: true };
    await openTab("rules");
    await open(0);
    fire(byId("c-toggle"), "click");  // a click that still reaches the disabled switch sends nothing
    await sleep(20);
    out.rule = { disabled: byId("c-toggle").disabled, label: byId("c-toggle").textContent, writes: [...puts],
                 warning: byId("c-warning").textContent, notice_hidden: byId("c-notice").classes.has("hidden") };
    await openTab("flows");
    await open(0);  // opening a flow fills the Persona picker
    const option = madeOptions.at(-1);  // the picker lists the rules last
    out.option = [option.text, option.value, option.disabled];
    out.summary = vm.runInContext("describePersona({ agent: 'code_reviewer', skills: [], rules: [] })", context);
    await finish(out);
  }
  if (scenario === "ui_user_rule_toggle") {
    await openTab("rules");
    await open(0);
    userRuleToggle = { ...userRuleToggle, body: "Accepted B", revision: "r2" };
    await vm.runInContext("toggleItem()", context);
    out.conflict = { puts: [...puts], alerts: [...alerts], enabled: userRuleToggle.enabled,
                     displayed: vm.runInContext("({body: state.item.body, revision: state.item.revision})", context) };
    await vm.runInContext("toggleItem()", context);
    out.retry = { puts: [...puts], enabled: userRuleToggle.enabled };
    await finish(out);
  }
  if (scenario === "ui_place") {
    // A personal flow's group, 456 px wide, beside a version (the sync chip sits under it) ending at
    // 222 px and a pane whose straight top edge starts at 304 + 22 + 13 px; the section tabs move as
    // the window narrows.
    const layout = { tabsLeft: 806 };
    const box = (rect) => () => ({ width: rect.right - rect.left, ...rect });
    byId("brand").getBoundingClientRect = box({ left: 12, right: 222 });
    byId("e-actions").getBoundingClientRect = () => ({ width: 456 });
    byId("editor").getBoundingClientRect = box({ left: 304, right: 1238 });
    byId("tabs").getBoundingClientRect = () => ({ left: layout.tabsLeft });
    byId("item-actions").getBoundingClientRect = () => ({});
    const place = () => [byId("item-actions").dataset.place, byId("main").dataset.place];
    const resize = async (tabsLeft, narrow = false) => {
      layout.tabsLeft = tabsLeft; narrowNow = narrow;
      for (const handler of windowHandlers.resize || []) handler({});
      await sleep(0);
      return place();
    };
    await open(0);
    out.opened = place();  // 806 - 8 - 456 = 342 px: on the straight edge
    out.inline = await resize(706);  // 242 px: past the corner, after the version
    out.row = await resize(665);  // 201 px: not even after the version
    out.stack = await resize(665, true);
    out.back = await resize(806);
    await finish(out);
  }
  if (scenario === "ui_panes") {
    const steps = { start: panes() };
    await open(0);
    steps.flow = panes();
    steps.flow_described_by = byId("item-actions").attrs["aria-describedby"];
    await openTab("rules");
    steps.rules = panes();
    await open(0);
    steps.rule = { ...panes(), title: byId("c-title").textContent };
    steps.rule_described_by = byId("item-actions").attrs["aria-describedby"];
    fire(byId("c-toggle"), "click");  // the switch, now in the header, still sends its request
    await sleep(40);
    steps.switched = requests.filter((path) => path === "/ui/api/component").length;
    await openTab("flows");
    steps.back_to_flows = panes();
    await open(0);
    fire(byId("delete"), "click");
    await sleep(40);
    steps.deleted = { ...panes(), deletes: deletes.length };
    // A delete that answers late closes the deleted flow, even one opened again meanwhile…
    holdDelete = true;
    await open(0);
    fire(byId("delete"), "click");
    await sleep(5);
    await open(0);
    releaseDelete();
    await sleep(40);
    steps.late_delete_same_flow = panes();
    // …and leaves anything else the user opened meanwhile open.
    await open(0);
    fire(byId("delete"), "click");
    await sleep(5);
    await open(1);
    releaseDelete();
    await sleep(40);
    steps.late_delete_other_flow = { ...panes(), title: byId("title").textContent };
    await open(1);
    fire(byId("delete"), "click");
    await sleep(5);
    await openTab("rules");
    await open(0);
    releaseDelete();
    await sleep(40);
    steps.late_delete_rule = { ...panes(), title: byId("c-title").textContent, deletes: deletes.map((d) => d.id) };
    await finish(steps);
  }
  if (scenario === "ui_history") {
    // The text shows before the versions answer; the list then fills in and opens an old version.
    const history = () => ({ head: byId("history").children[0]?.textContent ?? null, disabled: byId("history").disabled,
                             options: byId("history").children.slice(1).map((o) => [o.value.slice(0, 9), o.textContent]),
                             busy: byId("history").getAttribute("aria-busy"), head_title: byId("history").children[0]?.title ?? null });
    holdHistory = true;
    await open(0);
    const flowGet = requests.findIndex((path) => path.startsWith("/ui/api/flow?"));
    const historyGet = requests.findIndex((path) => path.startsWith("/ui/api/flow/history?"));
    out.while_loading = { title: byId("title").textContent, content: byId("content").value, panes: panes(), ...history(),
                          flow_get_first: flowGet >= 0 && historyGet > flowGet, history_request: requests[historyGet] };
    historyHolds.shift()();
    await sleep(20);
    out.loaded = history();
    const select = byId("history");
    select.value = VERSIONS["user:doc"][1].version;
    fire(select, "change");
    await sleep(40);
    out.version = { content: byId("content").value, notice: byId("notice").textContent, select_value: select.value,
                    request: requests.filter((path) => path.startsWith("/ui/api/flow?")).at(-1) };
    // A late list of a flow the user left does not replace the list of the flow now open.
    await open(0);
    await open(1);
    historyHolds.pop()();  // user:plain's list answers first…
    await sleep(20);
    out.other_flow = { title: byId("title").textContent, ...history() };
    historyHolds.shift()();  // …then user:doc's
    await sleep(20);
    out.late_answer = { title: byId("title").textContent, ...history() };
    // A list that cannot be read says so; the text stays usable.
    holdHistory = false;
    failHistory = true;
    await open(0);
    out.failed = { title: byId("title").textContent, ...history(), content: byId("content").value,
                   read_only: !!byId("content").readOnly };
    // A save reopens the flow: two lists of the same flow are in flight, and the newer one stays
    // even when the older answers last.
    failHistory = false;
    holdHistory = true;
    await open(0);  // asks for the list before the save
    byId("content").value = "# Doc saved\n";
    fire(byId("content"), "input");
    fire(byId("save"), "click");
    await sleep(80);  // the save reopened the flow, which asks again: the saved version is listed too
    out.saved_requests = { pending: historyHolds.length, put: puts.at(-1)?.id ?? null };
    historyHolds.pop()();  // the newer list answers first…
    await sleep(20);
    out.saved = { title: byId("title").textContent, ...history() };
    historyHolds.shift()();  // …then the one asked before the save
    await sleep(20);
    out.saved_late = { title: byId("title").textContent, ...history() };
    // A built-in flow keeps no versions: nothing is asked, and the list of the flow left meanwhile stays out.
    await open(0);
    const asked = requests.length;
    await context.openFlow("builtin:review");
    await sleep(20);
    out.builtin = { title: byId("title").textContent, ...history(),
                    asked: requests.slice(asked).filter((path) => path.startsWith("/ui/api/flow/history?")) };
    historyHolds.shift()();  // user:doc's list answers after the built-in flow opened
    await sleep(20);
    out.builtin_late = { title: byId("title").textContent, ...history() };
    await finish(out);
  }
  if (scenario === "ui_signout") {
    holdFlowGet = true;
    const opening = context.openFlow("user:doc");  // its GET was sent while still signed in
    await sleep(5);
    signedIn = false;  // the session ends while that GET is pending
    await context.api("/ui/api/workspaces").catch(() => {});  // automatic sign-in is refused
    const signedOut = { signin: !byId("signin").classes.has("hidden"), main_hidden: byId("main").classes.has("hidden") };
    holdFlowGet = false;
    releaseFlowGet();
    await opening.catch(() => {});
    // Before a later request can fail and hide the controls again, as the persona catalog's does here.
    const late = { ...panes(), title: byId("title").textContent };
    await sleep(40);
    await finish({ signed_out: signedOut, late, after: panes() });
  }
  out.stored_at_start = stored();
  out.initial_toc_hidden = byId("e-view").classes.has("toc-hidden");
  if (scenario === "ui_nostorage" || scenario.startsWith("ui_narrow")) {
    await open(0);
    out.opened = snap("e-view");
    fire(byId("e-toc"), "click");
    out.after_header_button = snap("e-view");
    out.stored_after = stored();
    await finish(out);
  }
  await open(0);
  out.opened = { ...snap("e-view"), panes_hidden: byId("panes").classes.has("hidden"),
                 toc_button_hidden: byId("e-toc").classes.has("hidden"), seg: byId("e-seg").children.map((b) => b.classes.has("active")) };
  fire(findAll(byId("e-view"), hasClass("md-toc-item"))[1], "click");
  out.heading_scrolled = findAll(byId("e-view"), (n) => n.tag === "h2").map((n) => n.scrolled);
  fire(findAll(byId("e-view"), hasClass("md-toc-hide"))[0], "click");
  out.hidden = { ...snap("e-view"), stored: stored(), focus_moved: byId("e-toc").focused };
  // The panel's own button leaves the pointer on the panel: the hover reveal waits until it is over something else.
  const part = (root, name) => findAll(root, hasClass(name))[0];
  const dismissed = (root) => root.classes.has("toc-dismissed");
  const pointerOver = (root, name) => { fire(root, "pointerover", { target: part(root, name) }); return dismissed(root); };
  const eView = byId("e-view"), eHide = part(eView, "md-toc-hide");
  out.dismissal = { over_panel: pointerOver(eView, "md-toc-hide") };
  out.dismissal.over_document = pointerOver(eView, "md");
  fire(eHide, "click");  // Keep open
  fire(eHide, "click");  // Hide contents
  out.dismissal.hidden_again = dismissed(eView);
  fire(eHide, "click");  // Keep open from the keyboard: focus reveals the dismissed panel, the pointer cannot
  out.dismissal.kept_open = { toc_hidden: eView.classes.has("toc-hidden"), dismissed: dismissed(eView) };
  fire(byId("e-toc"), "click");
  out.dismissal.header_hidden = { toc_hidden: eView.classes.has("toc-hidden"), dismissed: dismissed(eView) };
  await open(1);
  out.plain = { ...snap("e-view"), toc_button_hidden: byId("e-toc").classes.has("hidden") };
  await open(0);
  out.remembered = snap("e-view");
  fire(byId("e-toc"), "click");
  out.revealed = { ...snap("e-view"), stored: stored() };
  // Source: edit, see the edit rendered, then save from Source.
  fire(seg("e-seg", 1), "click");
  out.source = { panes_hidden: byId("panes").classes.has("hidden"), view_hidden: byId("e-view").classes.has("hidden"), seg: byId("e-seg").children.map((b) => b.classes.has("active")) };
  byId("content").value = "# Changed\n\n## Fresh\n\n<b>x</b>\n";
  fire(byId("content"), "input");
  out.dirty_save_disabled = byId("save").disabled;
  fire(seg("e-seg", 0), "click");
  out.edited = { ...snap("e-view"), save_disabled: byId("save").disabled };
  fire(seg("e-seg", 1), "click");
  fire(byId("save"), "click");
  await sleep(80);
  out.put = puts[0];
  out.after_save = { panes_hidden: byId("panes").classes.has("hidden"), save_disabled: byId("save").disabled, content: byId("content").value };
  // A conflict keeps the text and shows both sides in Source.
  putStatus = 409;
  fire(seg("e-seg", 0), "click");
  byId("content").value = "# Mine\n";
  fire(byId("content"), "input");
  fire(byId("save"), "click");
  await sleep(80);
  out.conflict = { panes_hidden: byId("panes").classes.has("hidden"), side_hidden: byId("side").classes.has("hidden"),
                   notice: byId("notice").textContent, content: byId("content").value, save_disabled: byId("save").disabled };
  // A component body is rendered, with Source on demand.
  await openTab("skills");
  await open(0);
  out.skill = { ...snap("c-view"), source_hidden: byId("c-source").classes.has("hidden"), body: byId("c-body").value.length > 0,
                toc_button_hidden: byId("c-toc").classes.has("hidden") };
  const cView = byId("c-view");
  fire(part(cView, "md-toc-hide"), "click");
  out.skill_dismissal = { toc_hidden: cView.classes.has("toc-hidden"), dismissed: dismissed(cView) };
  out.skill_dismissal.over_panel = pointerOver(cView, "md-toc-hide");
  out.skill_dismissal.over_edge = pointerOver(cView, "md-edge");
  fire(seg("c-seg", 1), "click");
  out.skill_source = { view_hidden: byId("c-view").classes.has("hidden"), source_hidden: byId("c-source").classes.has("hidden") };
  await finish(out);
}

if (scenario.startsWith("landing_updates")) {
  const textOf = (node) => (node.nodeType === 3 ? node.textContent
    : (node.textContent || "") + node.children.map(textOf).join(""));
  const body = () => byId("updates-body");
  const radios = () => findAll(body(), (n) => n.tag === "input" && n.type === "radio");
  const saveButton = () => findAll(body(), (n) => n.tag === "button")[0];
  const view = () => ({ text: textOf(body()), radios: radios().map((r) => [r.value, r.checked, r.disabled]),
                        save: saveButton() ? [saveButton().textContent, saveButton().disabled] : null,
                        alert: byId("landing-alert").textContent });
  const out = { start: view() };
  const first = radios()[0];
  await fireTimers(30000);  // the statistics' poll re-renders the landing page
  out.kept_after_poll = radios()[0] === first;
  const target = downgrading ? "main" : "dev";
  const pick = radios().find((r) => r.value === target);
  pick.checked = true;
  fire(pick, "change");
  await sleep(0);
  out.picked = view();
  fire(saveButton(), "click");
  await sleep(50);
  out.saved = view();
  out.puts = updatesPuts;
  out.confirms = confirms;
  out.reads = requests.filter((path) => path === "/ui/api/updates");
  await finish(out);
}

if (scenario.startsWith("landing")) {
  const textOf = (node) => (node.nodeType === 3 ? node.textContent
    : (node.textContent || "") + node.children.map(textOf).join(""));
  const view = () => ({
    landing: !byId("landing").classes.has("hidden"), main: !byId("main").classes.has("hidden"),
    active_tabs: byId("tabs").children.filter((button) => button.classes.has("active")).map((button) => button.dataset.tab),
    item_actions: !byId("item-actions").classes.has("hidden"), new_flow: !byId("new").classes.has("hidden"),
  });
  const reads = () => requests.filter((path) => ["/ui/api/overview", "/ui/api/stats"].includes(path));
  const steps = () => findAll(byId("how-body"), hasClass("step"));
  const lit = () => steps().map((step, index) => (step.classes.has("lit") ? index : -1)).filter((index) => index >= 0);
  const eventLine = () => findAll(byId("how-body"), hasClass("event-line")).map(textOf)[0] ?? null;
  const out = { start: { ...view(), reads: reads() } };
  if (out.start.landing) {
    out.cards = Object.fromEntries(["about", "stats", "how", "apps", "system"].map((name) => [name, textOf(byId(name + "-body"))]));
    out.links = findAll(byId("about-body"), (n) => n.tag === "a").map((a) => [a.textContent, a.attrs.href, a.attrs.rel]);
    out.chart = (findAll(byId("stats-body"), hasClass("chart"))[0] || { children: [] }).children.map((bar) => bar.dataset.level);
    out.app_states = findAll(byId("apps-body"), hasClass("app-state")).map((status) => status.dataset.state);
    out.steps = steps().length;
    out.lit = lit();
    out.event_line = eventLine();
    out.events_list = findAll(byId("how-body"), hasClass("events")).flatMap((list) => list.children.map(textOf));
    out.event_links = findAll(byId("how-body"), (n) => n.tag === "a").map((a) => a.attrs.href);
    out.step_timers = pendingTimers(1200).length;
    await fireTimers(1200);
    out.lit_after_a_step = lit();
    out.poll_timers = pendingTimers(30000).length;
    await fireTimers(30000);
    out.reads_after_a_poll = reads();
  }
  // Every tab leaves the landing page, and the version opens it again from there.
  out.tabs = [];
  for (const tab of ["flows", "agents", "rules", "skills", "implants", "history", "memory"]) {
    await openTab(tab);
    const left = view();
    fire(byId("version-link"), "click", { preventDefault() {} });
    await sleep(30);
    const back = view();
    out.tabs.push({ tab, left: !left.landing && left.main && left.active_tabs.join() === tab,
                    back: back.landing && !back.main && !back.active_tabs.length && !back.item_actions && !back.new_flow });
  }
  out.reads_at_end = reads();
  const box = byId("landing-off");
  box.checked = true;
  fire(box, "change", { target: box });
  out.stored = stored();
  await finish(out);
}

if (isSync) {
  // The Sync page as the user sees it, found by labels: its steps, headings, alert and buttons.
  const textOf = (node) => (node.nodeType === 3 ? node.textContent
    : (node.textContent || "") + node.children.map(textOf).join(""));
  const root = () => byId("sync-body");
  const buttonsNamed = (label, where = root()) => findAll(where, (n) => n.tag === "button" && n.textContent === label);
  const click = async (label, index = 0, where = root()) => {
    const button = buttonsNamed(label, where)[index];
    if (!button) throw new Error(`no button ${label}: ${JSON.stringify(snapshot())}`);
    if (button.disabled) return "disabled";
    fire(button, "click");
    await sleep(25);
    return "clicked";
  };
  const field = (id) => findAll(root(), (n) => n.attrs.id === id)[0];
  const typeInto = async (id, value) => { const input = field(id); input.value = value; fire(input, "input"); await sleep(0); };
  const choose = async (value) => {
    const input = findAll(root(), (n) => n.tag === "input" && n.type === "radio" && n.value === value)[0];
    input.checked = true;
    fire(input, "change");
    await sleep(0);
  };
  const boxNamed = (name) => findAll(root(), (n) => n.tag === "label"
    && n.children.some((c) => c.nodeType === 3 && c.textContent === name))[0]?.children[0];
  const toggle = async (name, on) => { const box = boxNamed(name); box.checked = on; fire(box, "change"); await sleep(25); };
  const alertText = () => ({ text: byId("sync-alert").textContent, className: byId("sync-alert").className });
  const snapshot = () => {
    const steps = findAll(root(), hasClass("sync-steps"))[0];
    return {
      steps: steps ? steps.children.map((li) => (li.attrs["aria-current"] === "step" ? "*" : "") + li.textContent
        + (li.className === "skipped" ? " (skipped)" : "")) : null,
      headings: findAll(root(), (n) => n.tag === "h3").map((n) => n.textContent),
      buttons: findAll(root(), (n) => n.tag === "button").map((b) => b.textContent + (b.disabled ? " (disabled)" : "")),
      alert: alertText().text,
    };
  };
  const isStatus = ([method, path]) => method === "GET" && path.split("?")[0] === "/ui/api/sync";
  const calls = (from = 0) => syncCalls.slice(from).filter((call) => !isStatus(call));
  const statusReads = () => syncCalls.filter(isStatus).length;
  const freshReads = () => syncCalls.filter((call) => isStatus(call) && call[1].endsWith("?fresh=1")).length;
  const chip = () => ({ text: byId("sync-chip").textContent, hidden: byId("sync-chip").classes.has("hidden"),
                        tone: byId("sync-chip").dataset.tone, pressed: byId("sync-chip").attrs["aria-pressed"],
                        label: byId("sync-chip").attrs["aria-label"] });
  const openPage = async () => { fire(byId("sync-chip"), "click"); await sleep(30); };
  const out = {};

  if (scenario === "sync_chip") {
    const now = Date.parse("2026-10-05T14:00:00Z");
    const at = (status) => context.syncChip(status, now);
    const base = { state: "synced", last_success: "2026-10-05T13:58:00Z", conflicts: 0, pending: 0, loop: {} };
    out.states = {
      none: at(null), unknown: at({}), off: at({ state: "off" }), synced: at(base),
      just_now: at({ ...base, last_success: "2026-10-05T13:59:30Z" }), hours: at({ ...base, last_success: "2026-10-05T11:00:00Z" }),
      stale: at({ ...base, last_success: "2026-10-03T13:00:00Z", stale: true }),
      pending: at({ ...base, state: "pending", pending: 3 }), syncing: at({ ...base, state: "syncing" }),
      loop_syncing: at({ ...base, loop: { syncing: true } }),
      offline: at({ ...base, state: "offline", retry_at: "2026-10-05T14:05:00+00:00" }),
      paused: at({ ...base, state: "paused", conflicts: 2 }), attention: at({ ...base, state: "attention", reason: "auth" }),
      waiting: at({ state: "waiting_for_access" }), conflicts: at({ ...base, conflicts: 2 }),
      one_conflict: at({ ...base, state: "pending", pending: 1, conflicts: 1 }),
    };
    out.started_off = chip();  // the startup status: sync is off
    await openPage();
    out.opened = { chip: chip(), page_shown: !byId("sync-page").classes.has("hidden"),
                   main_hidden: byId("main").classes.has("hidden"), title_focused: byId("sync-title").focused,
                   tabs: byId("tabs").children.map((b) => b.attrs["aria-pressed"]) };
    await openPage();  // the chip again: back to the list
    out.closed = { chip: chip(), page_hidden: byId("sync-page").classes.has("hidden"),
                   main_hidden: byId("main").classes.has("hidden"), tabs: byId("tabs").children.map((b) => b.attrs["aria-pressed"]) };
    await openPage();
    fire(byId("tabs").children[2], "click");  // a tab leaves the Sync page too
    await sleep(40);
    out.tab = { page_hidden: byId("sync-page").classes.has("hidden"), main_hidden: byId("main").classes.has("hidden"),
                tabs: byId("tabs").children.map((b) => b.attrs["aria-pressed"]) };
    await finish(out);
  }

  if (scenario === "sync_poll") {
    out.start = { reads: statusReads(), timers: pendingTimers(30000).length };
    await fireTimers(30000);
    out.after_30s = { reads: statusReads(), timers: pendingTimers(30000).length };
    documentStub.visibilityState = "hidden";
    for (const handler of docHandlers.visibilitychange) handler({});
    out.hidden = { reads: statusReads(), timers: pendingTimers(30000).length };
    await fireTimers(30000);
    out.hidden_after_30s = { reads: statusReads() };
    documentStub.visibilityState = "visible";
    for (const handler of docHandlers.visibilitychange) handler({});
    await sleep(30);
    out.visible = { reads: statusReads(), timers: pendingTimers(30000).length };
    await fireTimers(30000);
    out.visible_after_30s = { reads: statusReads(), timers: pendingTimers(30000).length };
    await finish(out);
  }

  if (scenario === "sync_wizard") {
    await openPage();
    out.connect = snapshot();
    reply("POST /ui/api/sync/github/device", [200, { attempt: "a1", user_code: "WDJB-MJHT", interval: 5, expires_in: 900,
                                                    verification_uri: "https://github.com/login/device" }]);
    await click("Sign in to GitHub");
    const link = findAll(root(), (n) => n.tag === "a")[0];
    out.code = { code: findAll(root(), hasClass("sync-code"))[0].textContent, href: link.attrs.href, rel: link.attrs.rel,
                 target: link.attrs.target, polls_waiting: pendingTimers(5000).length };
    reply("GET /ui/api/sync/github/device", [200, { state: "pending", interval: 5 }],
          [200, { state: "connected", github: { connected: true, login: "octocat", host: "github.com" } }]);
    reply("GET /ui/api/sync/github/libraries", [200, { repositories: [{ full_name: "octocat/agents-library" }], checked: 3,
                                                        truncated: false }]);
    await fireTimers(5000);  // pending: another poll is scheduled
    out.still_waiting = { polls_waiting: pendingTimers(5000).length, code_shown: findAll(root(), hasClass("sync-code")).length };
    syncState = { ...SYNC_OFF, github: { connected: true, login: "octocat", host: "github.com" } };
    await fireTimers(5000);  // connected: on to the repository, whose list loads
    await sleep(30);
    out.repository = { ...snapshot(), checked: findAll(root(), (n) => n.type === "radio" && n.checked).map((n) => n.value) };
    await choose("create");
    await typeInto("sync-new-name", "my-library");
    reply("POST /ui/api/sync/github/create", [200, { status: "created", repository: "octocat/my-library" }]);
    await click("Continue");
    out.identity = { ...snapshot(), label: field("sync-label").value };
    await click("Set up sync");  // no name yet
    out.identity_refused = { alert: alertText(), calls: calls().length };
    await typeInto("sync-name", "Owner");
    await typeInto("sync-email", "owner@example.com");
    reply("POST /ui/api/sync/setup", [200, { status: "waiting_for_access", label: "mac-1a2b", deploy_key: "added",
                                              public_key: PUBLIC_KEY, steps: ["octocat/my-library is private"] }]);
    reply("POST /ui/api/sync/check",
          [409, { status: "waiting_for_access", reason: "auth", deploy_key: "missing", repository: "octocat/my-library",
                  message: "the remote refused this machine's key. GitHub has no deploy key of this machine" }],
          [200, { status: "ok", remote_state: "empty", remote_head: null }]);
    await click("Set up sync");
    await sleep(30);
    out.access = snapshot();
    reply("POST /ui/api/sync/github/add-key", [200, { status: "added", message: "added this machine's deploy key to octocat/my-library" }]);
    await click("Add this machine's key on GitHub");
    out.key_added = alertText();
    reply("GET /ui/api/sync/scopes", [200, { groups: [
      { group: "common", syncs: true }, { group: "personas", syncs: true }, { group: "history", syncs: true },
      { group: "components", syncs: true }, { group: "repos/abc", origin: "github.com/o/r", syncs: true, reason: null },
      { group: "repos/home-1f2e", origin: null, syncs: false, reason: "local" }], excluded_files: [], allowed: [],
      ask_new_repositories: false }]);
    await click("Check access");
    await sleep(30);
    const boxes = () => findAll(root(), (n) => n.tag === "input" && n.type === "checkbox")
      .map((n) => [textOf(findAll(root(), (l) => l.tag === "label" && l.children[0] === n)[0]), n.checked, n.disabled]);
    out.scope = { ...snapshot(), boxes: boxes() };
    reply("PUT /ui/api/sync/scopes", [200, { status: "saved", groups: [{ group: "common", syncs: true },
      { group: "personas", syncs: true }, { group: "history", syncs: false }, { group: "components", syncs: true }] }],
          [200, { status: "confirmation_needed", hash: "inc1", upload: [], history_versions: 2 }],
          [200, { status: "saved", groups: [{ group: "common", syncs: true }, { group: "history", syncs: true }] }]);
    await toggle("Saved versions (history)", false);
    out.excluded = { alert: alertText(), boxes: boxes() };
    await toggle("Saved versions (history)", true);
    out.include_asks = { ...snapshot(), text: textOf(root()) };
    await click("Upload them");
    out.included = { alert: alertText(), boxes: boxes() };
    reply("PUT /ui/api/sync/settings", [200, { state: "waiting_for_access" }]);
    await toggle("Ask before uploading the flows of a repository that is new to the library", true);
    reply("GET /ui/api/sync/preview", [200, {
      kind: "push", hash: "h123", privacy: "private", private_confirmed: false, upload_bytes: 120,
      upload: [{ path: "common/a.md", flow: "user:a", size: 120 }], download: [], delete_local: [],
      remove_from_remote: [], conflicts: [], held: [], excluded: [], pending_groups: [], pending_files: [],
      blocked: [{ path: "common/secret.md", pattern: "github_token", sha256: "x" }],
      history_versions: 3,
      history_blocked: [{ path: "common/old-secret.md", pattern: "private_key", version: "git-deadbeef" }],
      repository_groups: [{ group: "repos/abc", origin: "github.com/o/r", files: 2, new: true }] }]);
    await click("Continue to the preview");
    await sleep(30);
    out.preview = { ...snapshot(), text: textOf(root()) };
    reply("POST /ui/api/sync/start", [200, { status: "synced", sent: ["common/a.md"], received: [], conflicts: [], pushed: true }]);
    syncState = started();
    reply("GET /ui/api/sync/machines", [200, { available: false, label: "mac-1a2b", machines: [], message: "later" }]);
    await click("Start sync");
    await sleep(40);
    out.started = { headings: snapshot().headings, alert: alertText(), chip: chip() };
    out.calls = calls();
    await finish(out);
  }

  if (scenario === "sync_wizard_ssh") {
    await openPage();
    await typeInto("sync-remote", "git@git.example.com:me/library.git");
    await click("Use this SSH URL");
    out.identity = snapshot();
    await typeInto("sync-name", "Owner");
    await typeInto("sync-email", "owner@example.com");
    await typeInto("sync-label", "Laptop!");
    await click("Set up sync");
    out.bad_label = alertText();
    await typeInto("sync-label", "laptop");
    reply("POST /ui/api/sync/setup",
          [200, { status: "host_key_unconfirmed", host: "git.example.com", label: "laptop",
                  fingerprints: ["SHA256:aaaa", "SHA256:bbbb"], message: "compare a fingerprint" }],
          [200, { status: "waiting_for_access", label: "laptop", public_key: PUBLIC_KEY, remote: "git.example.com/me/library" }]);
    await click("Set up sync");
    out.host_keys = { ...snapshot(), radios: findAll(root(), (n) => n.type === "radio").map((n) => n.value) };
    await click("Trust this key");
    out.no_choice = alertText();
    await choose("SHA256:bbbb");
    await click("Trust this key");
    out.key = { ...snapshot(), key: findAll(root(), hasClass("sync-key"))[0].textContent };
    reply("POST /ui/api/sync/check", [200, { status: "ok", remote_state: "library", remote_head: "abc" }]);
    reply("GET /ui/api/sync/scopes", [200, { groups: [{ group: "common", syncs: true }], ask_new_repositories: false }]);
    await click("Check access");
    await sleep(20);
    reply("GET /ui/api/sync/preview", [200, { kind: "join", hash: "h9", privacy: "unknown", private_confirmed: false,
      upload: [], download: [{ path: "common/b.md", flow: "user:b", size: 10 }], delete_local: [], remove_from_remote: [],
      conflicts: [{ path: "common/a.md", flow: "user:a", kind: "both_changed" }], blocked: [], pending_groups: [],
      pending_files: [], repository_groups: [] }]);
    await click("Continue to the preview");
    await sleep(30);
    out.unsure = { ...snapshot(), text: textOf(root()) };
    await toggle("Only I can read this repository. Agents-Core could not check its privacy on this host.", true);
    out.confirmed = snapshot().buttons;
    reply("POST /ui/api/sync/start", [200, { status: "attention", reason: "confirmation_needed",
                                              message: "the preview changed; review it again and confirm" }]);
    await click("Start sync");
    await sleep(30);
    out.changed = { alert: alertText(), headings: snapshot().headings };
    out.calls = calls();
    await finish(out);
  }

  if (scenario === "sync_connection_choice") {
    const inventory = Array.from({ length: 121 }, (_, index) => ({ path: "common/item-" + index + ".md",
      state: index === 0 ? "different" : "local_only", local: { blob: "local", size: 10 }, remote: null,
      retained_reason: index === 120 ? "excluded" : null,
      merge: { action: index === 120 ? "retain" : "merge", conflict: index === 0 ?
        { kind: "both_changed", reason: "overlapping_changes", overlaps: 2 } : null },
      replace: { action: index === 120 ? "retain" : "delete" } }));
    const preview = (mode, hash) => ({ kind: mode === "replace" ? "replace" : "join", hash,
      privacy: "private", connection_choice_required: !mode, connection_mode: mode, allowed_modes: ["merge", "replace"],
      comparison: { summary: { local_only: 120, different: 1, retained: 1 }, files: inventory,
        history: { local_versions: 3, remote_versions: 4, merge_upload_versions: 3, replace_private_versions: 3 } },
      upload: [], download: [], delete_local: [], conflicts: [], blocked: [], pending_groups: [], pending_files: [] });
    const side = (text) => ({ text, binary: false, too_large: false, size: text.length });
    const detail = (path) => ({ path, hash: "merge1", connection_mode: "merge", entry: inventory[0],
      local: side("# Local <script>literal</script>\n"), remote: side("# Remote\n"),
      result: side("# Exact merged result\n"), base: null });
    reply("POST /ui/api/sync/check", [200, { status: "ok", remote_state: "library", remote_head: "remote1" }]);
    reply("GET /ui/api/sync/scopes", [200, { groups: [{ group: "common", syncs: true }], ask_new_repositories: false }]);
    await openPage();
    await click("Check access");
    reply("GET /ui/api/sync/preview", [200, preview(null, "provisional")]);
    await click("Continue to the preview");
    await sleep(30);
    out.unselected = { ...snapshot(), text: textOf(root()), checked: findAll(root(), (n) => n.type === "radio" && n.checked).length };
    await click("Start sync");
    out.no_start = calls().filter(([method, path]) => method === "POST" && path.endsWith("/start")).length;
    reply("GET /ui/api/sync/preview", [200, preview("merge", "merge1")]);
    await choose("merge");
    await sleep(30);
    out.merge = { ...snapshot(), text: textOf(root()) };
    reply("GET /ui/api/sync/comparison", [200, detail("common/item-0.md")]);
    await click("Inspect common/item-0.md");
    out.detail = textOf(root());
    const stale = hold("GET /ui/api/sync/comparison");
    await click("Inspect common/item-1.md");
    reply("GET /ui/api/sync/preview", [200, preview("replace", "replace1")]);
    await choose("replace");
    await sleep(30);
    stale.release();
    await sleep(10);
    out.replace = { ...snapshot(), text: textOf(root()) };
    await click("Cancel connection");
    out.cancelled = { ...snapshot(), starts: calls().filter((call) => call[1].endsWith("/start")).length };
    await click("Check access");
    reply("GET /ui/api/sync/preview", [200, preview(null, "provisional2")]);
    await click("Continue to the preview");
    reply("GET /ui/api/sync/preview", [200, preview("replace", "replace2")]);
    await choose("replace");
    await sleep(30);
    reply("POST /ui/api/sync/start", [200, { status: "attention", reason: "confirmation_needed", message: "the preview changed" }]);
    reply("GET /ui/api/sync/preview", [200, preview("replace", "replace3")]);
    await click("Replace local and connect");
    await sleep(30);
    out.changed = { ...snapshot(), text: textOf(root()) };
    reply("POST /ui/api/sync/start", [200, { status: "synced", sent: [], received: ["common/remote.md"] }]);
    syncState = started();
    await click("Replace local and connect");
    out.calls = calls();
    await finish(out);
  }

  if (["sync_connection_recovery", "sync_comparison_recovery", "sync_preview_error"].includes(scenario)) {
    const message = "finish the accepted replacement with python -m src.user_sync run before another preview";
    const pending = { status: "attention", reason: "adoption_pending", message };
    reply("POST /ui/api/sync/check", [200, { status: "ok", remote_state: "library", remote_head: "remote1" }]);
    reply("GET /ui/api/sync/scopes", [200, { groups: [{ group: "common", syncs: true }], ask_new_repositories: false }]);
    await openPage();
    await click("Check access");
    if (scenario === "sync_comparison_recovery") {
      const preview = (mode) => ({ kind: "join", hash: mode ? "replace1" : "provisional", privacy: "unknown",
        connection_choice_required: !mode, connection_mode: mode, allowed_modes: ["merge", "replace"],
        comparison: { files: [{ path: "common/a.md", state: "different", merge: { action: "merge" },
                               replace: { action: "replace" } }] } });
      reply("GET /ui/api/sync/preview", [200, preview(null)]);
      await click("Continue to the preview");
      reply("GET /ui/api/sync/preview", [200, preview("replace")]);
      await choose("replace");
      await sleep(30);
      reply("GET /ui/api/sync/comparison", [409, pending]);
      await click("Inspect common/a.md");
    } else {
      reply("GET /ui/api/sync/preview", [409, scenario === "sync_preview_error" ? { ...pending, reason: "auth" } : pending]);
      await click("Continue to the preview");
    }
    await sleep(30);
    out.pending = { ...snapshot(), text: textOf(root()),
      inputs: findAll(root(), (n) => n.tag === "input").length };
    if (scenario === "sync_preview_error") {
      out.calls = calls();
      await finish(out);
    }
    reply("POST /ui/api/sync/run", [500, { status: "attention", reason: "write_failed", message: "could not finish the replacement" }],
          [200, { status: "synced", sent: [], received: ["common/a.md"], conflicts: [] }]);
    await click("Finish replacement");
    out.failed = snapshot();
    const mark = syncCalls.length, fresh = freshReads(), wait = hold("POST /ui/api/sync/run");
    await click("Finish replacement");
    await click("Finish replacement");
    out.waiting = { runs: calls(mark).filter((call) => call[1].endsWith("/run")).length,
      ariaDisabled: buttonsNamed("Finish replacement", root())[0].attrs["aria-disabled"] };
    syncState = started();
    const statusWait = hold("GET /ui/api/sync");
    wait.release();
    await sleep(10);
    await click("Finish replacement");
    out.refreshing = { runs: calls(mark).filter((call) => call[1].endsWith("/run")).length,
      ariaDisabled: buttonsNamed("Finish replacement", root())[0].attrs["aria-disabled"] };
    statusWait.release();
    await sleep(30);
    out.finished = { ...snapshot(), fresh_reads: freshReads() - fresh, chip: chip() };
    out.recovery_calls = syncCalls.slice(mark);
    out.calls = calls();
    await finish(out);
  }

  if (scenario === "sync_dashboard") {
    out.chip = chip();
    reply("GET /ui/api/sync/machines", [200, { available: true, label: "mac-1a2b", repository: "octocat/agents-library",
      machines: [{ id: 1, title: "Agents-Core mac-1a2b", label: "mac-1a2b", read_only: false, this: true, managed: true },
                 { id: 2, title: "Agents-Core linux-9f9f", label: "linux-9f9f", read_only: false, this: false,
                   created_at: "2026-10-01T08:00:00Z", managed: true },
                 { id: 3, title: "CI deploy", label: "CI deploy", read_only: true, this: false, managed: false }] }]);
    reply("GET /ui/api/sync/scopes", [200, { groups: [{ group: "common", syncs: true }, { group: "repos/abc",
      origin: "github.com/o/r", syncs: true }], ask_new_repositories: false }]);
    await openPage();
    await sleep(20);
    const part = (key) => byId("sync-body").children.find((card) => card.attrs["aria-labelledby"] === "sync-part-" + key);
    out.dashboard = { headings: snapshot().headings, status: textOf(part("status")), machines: textOf(part("machines")),
                      machine_buttons: buttonsNamed("Remove", part("machines")).length, activity: textOf(part("activity")),
                      conflicts: textOf(part("conflicts")), scopes: textOf(part("scopes")), access: textOf(part("access")) };
    const mark = syncCalls.length;
    reply("POST /ui/api/sync/machines/remove", [200, { status: "removed", id: 2 }]);
    await click("Remove", 0, part("machines"));
    reply("POST /ui/api/sync/conflicts/resolve", [200, { status: "resolved" }]);
    await click("Keep current", 0, part("conflicts"));
    await click("Use mine", 1, part("conflicts"));
    await click("Dismiss", 0, part("conflicts"));
    reply("GET /ui/api/sync/conflict", [200, { ...PERSONA_CONFLICT, current: "{\"persona\": \"a\"}", mine: "{\"persona\": \"b\"}", binary: false }]);
    await click("Open", 1, part("conflicts"));
    out.compare = findAll(part("conflicts"), (n) => n.tag === "textarea").map((n) => [n.attrs["aria-label"], n.value, n.readOnly]);
    reply("PUT /ui/api/sync/scopes", [200, { status: "saved", groups: [{ group: "common", syncs: true }] }],
          [200, { status: "confirmation_needed", hash: "ap1", upload: ["repos/def/x.md"] }],
          [200, { status: "saved", groups: [{ group: "common", syncs: true }] }]);
    await click("Exclude", 0, part("scopes"));
    await click("Approve", 0, part("scopes"));
    out.approve_asks = textOf(part("scopes"));
    await click("Upload them", 0, part("scopes"));
    reply("PUT /ui/api/sync/settings", [200, { state: "paused" }]);
    await click("Pause", 0, part("status"));
    reply("POST /ui/api/sync/run", [200, { status: "synced", sent: ["common/a.md"], received: [], conflicts: [], pushed: true }]);
    await click("Sync now", 0, part("status"));
    out.sync_now = alertText();
    await typeInto("sync-id-name", "Owner Two");
    await click("Save", 0, part("identity"));
    reply("POST /ui/api/sync/check", [200, { status: "ok", remote_state: "library" }]);
    await click("Check access", 0, part("access"));
    reply("POST /ui/api/sync/key/regenerate", [200, { status: "replaced", deploy_key: "added", public_key: PUBLIC_KEY,
                                                      message: "added the new key to octocat/agents-library and removed the old one" }]);
    await click("Regenerate key", 0, part("access"));
    out.regenerated = alertText();
    reply("POST /ui/api/sync/github/forget", [200, { status: "forgotten", revoke_url: "https://github.com/settings/applications",
                                                     message: "The GitHub authorization is deleted from this machine." }]);
    await click("Forget account", 0, part("access"));
    out.revoke = findAll(part("access"), (n) => n.tag === "a").map((n) => n.attrs.href);
    out.actions = calls(mark).filter(([method, path]) => method !== "GET" || path.startsWith("/ui/api/sync/conflict"));
    // Open a flow's conflict: the editor shows the current text with the kept one in the split pane.
    reply("GET /ui/api/sync/conflict", [200, { ...FLOW_CONFLICT, current: DOCS["user:doc"], mine: "# Mine, kept\n", binary: false }]);
    await click("Open", 0, part("conflicts"));
    await sleep(40);
    out.open_flow = { page_hidden: byId("sync-page").classes.has("hidden"), title: byId("title").textContent,
                      side_hidden: byId("side").classes.has("hidden"), side_label: byId("side-label").textContent,
                      side: byId("side-content").value, content: byId("content").value, view_source: !byId("panes").classes.has("hidden") };
    reply("POST /ui/api/sync/disconnect", [200, { status: "off", deploy_key: "removed",
                                                  deploy_key_message: "Removed this machine's deploy key (Agents-Core mac-1a2b) from octocat/agents-library." }]);
    await openPage();
    syncState = { ...SYNC_OFF };
    await click("Disconnect");
    await sleep(30);
    out.disconnected = { alert: alertText(), steps: snapshot().steps, chip: chip() };
    await finish(out);
  }

  if (scenario === "sync_focus") {
    // keepFocus, as a rebuild calls it: what had the focus gets it back, found by its name.
    const make = (tag, text, attrs = {}) => {
      const made = documentStub.createElement(tag);
      made.tagName = tag.toUpperCase();
      made.textContent = text;
      for (const [name, value] of Object.entries(attrs)) made.setAttribute(name, value);
      return made;
    };
    const host = make("div", ""), fallback = make("h3", "Machines");
    let inside = [];
    host.contains = (node) => node === host || inside.includes(node);
    host.querySelectorAll = () => inside;
    const field = (label) => { const box = make("input", ""); box.parentNode = { textContent: label }; return box; };
    const run = (focused, rebuilt) => {
      documentStub.activeElement = focused;
      const restore = context.keepFocus(host, fallback);
      inside = rebuilt;
      restore();
      return rebuilt.map((node) => node.focused).concat(fallback.focused);
    };
    const oldRemove = make("button", "Remove", { "aria-label": "Remove linux-9f9f" });
    inside = [make("button", "Remove", { "aria-label": "Remove desk-0001" }), oldRemove];
    out.same_name = run(oldRemove, [make("button", "Remove", { "aria-label": "Remove desk-0001" }),
                                    make("button", "Remove", { "aria-label": "Remove linux-9f9f" })]);
    const oldBox = field("Personal flows");
    inside = [oldBox];
    out.same_field = run(oldBox, [field("Persona choices"), field("Personal flows")]);
    const gone = make("button", "Pause");
    inside = [gone];
    out.fallback = run(gone, [make("button", "Resume")]);
    out.outside = run(make("button", "Elsewhere"), [make("button", "Elsewhere")]);
    await finish(out);
  }

  if (scenario === "sync_hostkey") {
    reply("POST /ui/api/sync/setup",
          [200, { status: "host_key_unconfirmed", host: "git.example.com", label: "laptop",
                  fingerprints: ["SHA256:aaaa", "SHA256:bbbb"], message: "compare a fingerprint" }],
          [200, { status: "waiting_for_access", label: "laptop", public_key: PUBLIC_KEY, remote: "git.example.com/me/library" }]);
    await openPage();
    await sleep(30);
    out.fingerprints = { ...snapshot(), radios: findAll(root(), (n) => n.type === "radio").map((n) => n.value) };
    await choose("SHA256:bbbb");
    syncState = { ...syncState, host_key_unconfirmed: false };
    await click("Trust this key");
    await sleep(20);
    out.trusted = { ...snapshot(), key: (findAll(root(), hasClass("sync-key"))[0] || {}).textContent };
    out.calls = calls();
    await finish(out);
  }

  if (scenario === "sync_more") {
    // Set from the command line, not in the list; a second record of one file, seconds later.
    const twin = { ...FLOW_CONFLICT, id: "20261005T120007000000Z-cccccccccc", time: "2026-10-05T12:00:07+00:00" };
    syncState = { ...started(), fetch_minutes: 3, conflict_list: [FLOW_CONFLICT, PERSONA_CONFLICT, twin] };
    reply("GET /ui/api/sync/machines", [200, { available: true, label: "mac-1a2b", repository: "octocat/agents-library",
      machines: [{ id: 1, title: "Agents-Core mac-1a2b", label: "mac-1a2b", this: true, managed: true },
                 { id: 2, title: "Agents-Core linux-9f9f", label: "linux-9f9f", this: false, managed: true },
                 { id: 3, title: "CI deploy", label: "CI deploy", read_only: true, this: false, managed: false }] }]);
    reply("GET /ui/api/sync/scopes", [200, { groups: [{ group: "common", syncs: true }], ask_new_repositories: false }]);
    const part = (key) => byId("sync-body").children.find((card) => card.attrs["aria-labelledby"] === "sync-part-" + key);
    const opened = freshReads();
    await openPage();
    await sleep(20);
    out.fresh_on_open = freshReads() - opened;
    const select = findAll(part("status"), (n) => n.tag === "select")[0];
    out.interval = { options: select.children.map((option) => option.value), value: select.value };
    out.machines = textOf(part("machines"));
    out.remove_buttons = findAll(part("machines"), (n) => n.tag === "button").map((n) => n.attrs["aria-label"]);
    out.names = findAll(root(), (n) => n.tag === "button" && n.attrs["aria-label"]).map((n) => n.attrs["aria-label"]);
    // A request in flight: the clicked control keeps the focus (aria-disabled, never disabled); Pause works.
    const running = hold("POST /ui/api/sync/run");
    reply("POST /ui/api/sync/run", [200, { status: "synced", sent: [], received: [], conflicts: [], pushed: false }]);
    await click("Sync now", 0, part("status"));
    const now = buttonsNamed("Sync now", part("status"))[0], pause = buttonsNamed("Pause", part("status"))[0];
    out.busy = { sync_now: [now.attrs["aria-disabled"] ?? null, now.disabled], pause: [pause.attrs["aria-disabled"] ?? null, pause.disabled] };
    reply("PUT /ui/api/sync/settings", [200, { state: "paused" }]);
    const beforePause = calls().length;
    fire(pause, "click");
    await sleep(25);
    out.paused_while_busy = calls().slice(beforePause).map(([method, path, body]) => [method, path, body]);
    running.release();
    await sleep(40);
    out.after = { sync_now: [buttonsNamed("Sync now", part("status"))[0].attrs["aria-disabled"] ?? null] };
    // Fresh reads after actions only; polls take the scanned status.
    const polled = freshReads();
    await fireTimers(30000);
    out.fresh_on_poll = freshReads() - polled;
    // A poll that fails says so instead of showing the last state.
    reply("GET /ui/api/sync", [500, { error: "boom" }]);
    await fireTimers(30000);
    out.unavailable = chip();
    delete syncReplies["GET /ui/api/sync"];
    await fireTimers(30000);
    out.available_again = chip();
    // A file that is not text is said to be so.
    reply("GET /ui/api/sync/conflict", [200, { ...PERSONA_CONFLICT, current: null, current_binary: true, mine: null, binary: true }]);
    await click("Open", 1, part("conflicts"));
    out.binary = findAll(part("conflicts"), (n) => n.tag === "textarea").map((n) => n.value);
    // Regenerate key says what happens on GitHub; signed out it says why it cannot.
    reply("POST /ui/api/sync/key/regenerate", [200, { status: "replaced", deploy_key: "added", public_key: PUBLIC_KEY, message: "added" }]);
    await click("Regenerate key", 0, part("access"));
    out.regenerate_question = confirms.at(-1);
    syncState = { ...syncState, github: null };
    await fireTimers(30000);
    const regenerations = calls().filter(([, path]) => path === "/ui/api/sync/key/regenerate").length;
    await click("Regenerate key", 0, part("access"));
    out.signed_out = { alert: alertText(), posts: calls().filter(([, path]) => path === "/ui/api/sync/key/regenerate").length - regenerations };
    // Leaving the page with the focus on it puts the focus on the tab that shows.
    documentStub.activeElement = byId("sync-page");
    const focusedBefore = byId("tabs").children[0].focused;
    fire(byId("sync-chip"), "click");
    out.tab_focused = byId("tabs").children[0].focused - focusedBefore;
    await finish(out);
  }

  if (scenario === "sync_round2") {
    const part = (key) => byId("sync-body").children.find((card) => card.attrs["aria-labelledby"] === "sync-part-" + key);
    // The wizard's first step comes from the settings (`set_up`), never from a status a scan old.
    const step = (status) => { const made = context.newWizard(status); return [made.step, made.mode]; };
    out.wizard_from = {
      stale_synced: step({ ...SYNC_OFF, state: "synced", set_up: false }),
      stale_off: step({ ...SYNC_OFF, state: "off", set_up: true, repository: "git.example.com/me/library" }),
      github: step({ ...SYNC_OFF, state: "off", set_up: true, github_repository: "octocat/agents-library" }),
    };
    // A fresh read is pending (opening the page): the 30 s poll neither replaces nor overtakes it.
    const fresh = hold("GET /ui/api/sync?fresh=1");
    reply("GET /ui/api/sync/machines", [200, { available: true, label: "mac-1a2b", repository: "octocat/agents-library",
      machines: [{ id: 5, title: "laptop key", label: "laptop key", read_only: false, this: true, managed: false },
                 { id: 6, title: "CI deploy", label: "CI deploy", read_only: true, this: false, managed: false }] }]);
    reply("GET /ui/api/sync/scopes", [200, { groups: [{ group: "common", syncs: true }], ask_new_repositories: false }]);
    const reads = statusReads();
    out.before = chip().text;
    syncState = { ...started(), conflicts: 0, conflict_list: [] };  // what the fresh read answers, once released
    await openPage();
    syncState = { ...started(), state: "paused" };  // what a poll would answer meanwhile
    out.poll_timers = pendingTimers(30000).length;
    await fireTimers(30000);
    out.while_fresh = { reads: statusReads() - reads, chip: chip().text };
    fresh.release();
    await sleep(40);
    out.after_fresh = { chip: chip().text, timers: pendingTimers(30000).length };
    // This machine's key under a title sync did not give it.
    out.machines = textOf(part("machines"));
    out.remove_buttons = buttonsNamed("Remove", part("machines")).length;
    // A request runs: text fields are read-only until it answers.
    const running = hold("POST /ui/api/sync/run");
    reply("POST /ui/api/sync/run", [200, { status: "synced", sent: [], received: [], conflicts: [], pushed: false }]);
    await click("Sync now", 0, part("status"));
    const name = field("sync-id-name");
    out.busy_field = { read_only: name.readOnly, aria: name.attrs["aria-disabled"] ?? null };
    running.release();
    await sleep(40);
    out.idle_field = { read_only: field("sync-id-name").readOnly, aria: field("sync-id-name").attrs["aria-disabled"] ?? null };
    await finish(out);
  }

  if (scenario === "sync_busy_radio") {
    reply("POST /ui/api/sync/setup",
          [200, { status: "host_key_unconfirmed", host: "git.example.com", label: "laptop",
                  fingerprints: ["SHA256:aaaa", "SHA256:bbbb"], message: "compare a fingerprint" }],
          [200, { status: "waiting_for_access", label: "laptop", public_key: PUBLIC_KEY, remote: "git.example.com/me/library" }]);
    await openPage();
    await sleep(30);
    await choose("SHA256:aaaa");
    const trusting = hold("POST /ui/api/sync/setup");
    await click("Trust this key");
    await choose("SHA256:bbbb");  // while the request runs: the choice goes back
    out.while_busy = findAll(root(), (n) => n.type === "radio").map((n) => [n.value, n.checked]);
    trusting.release();
    await sleep(30);
    out.sent = calls().filter(([, path]) => path === "/ui/api/sync/setup").map(([, , body]) => body);
    await finish(out);
  }

  if (scenario === "sync_hostkey_github") {
    const setting = hold("POST /ui/api/sync/setup");
    reply("POST /ui/api/sync/setup", [200, { status: "waiting_for_access", label: "laptop", public_key: PUBLIC_KEY,
      repository: "octocat/agents-library", deploy_key: "added",
      steps: ["added this machine's deploy key to octocat/agents-library (Agents-Core laptop, with write access)"] }]);
    await openPage();
    await sleep(30);
    out.stopped = { ...snapshot(), text: textOf(root()) };
    setting.release();
    await sleep(30);
    out.again = { ...snapshot(), text: textOf(root()) };
    out.calls = calls();
    await finish(out);
  }

  if (scenario === "sync_notice") {
    const notice = () => ({ hidden: byId("sync-notice").classes.has("hidden"), text: byId("sync-notice-text").textContent });
    await open(0);  // user:doc at rev1
    const receive = (flow, time, from = ["laptop"]) => ({ time, result: "ok", machine: "mac-1a2b", sent: [],
                                                          received: [flow], received_from: from, scripts: [], conflicts: 0 });
    syncState = { ...started(), activity: [...started().activity, receive("user:plain", "2026-10-05T14:01:00+00:00")] };
    await fireTimers(30000);
    out.other_flow = notice();  // another flow was received
    syncState = { ...syncState, activity: [...syncState.activity, receive("user:doc", "2026-10-05T14:01:30+00:00")] };
    await fireTimers(30000);
    out.same_revision = notice();  // the revision did not change: a persona or another repository's flow
    revisions["user:doc"] = "rev2";
    savedText["user:doc"] = "# Doc from laptop\n";
    syncState = { ...syncState, activity: [...syncState.activity, receive("user:doc", "2026-10-05T14:02:10+00:00", ["laptop", "desk"])] };
    byId("content").value = "# My unsaved text\n";
    fire(byId("content"), "input");
    await fireTimers(30000);
    out.updated = { ...notice(), content: byId("content").value };
    putStatus = 409;
    fire(byId("save"), "click");
    await sleep(60);
    out.save_conflict = { notice: byId("notice").textContent, content: byId("content").value, side: byId("side-content").value,
                          side_label: byId("side-label").textContent, sync_notice: notice() };
    putStatus = 200;
    revisions["user:doc"] = "rev3";
    savedText["user:doc"] = "# Doc again\n";
    syncState = { ...syncState, activity: [...syncState.activity, receive("user:doc", "2026-10-05T14:03:00+00:00")] };
    await fireTimers(30000);
    out.again = notice();
    fire(byId("sync-reload"), "click");
    await sleep(40);
    out.reloaded = { ...notice(), content: byId("content").value };
    // A cycle deleted the open flow: said so, without Reload, and a save names the sync.
    deletedFlows.add("user:doc");
    syncState = { ...syncState, activity: [...syncState.activity, receive("user:doc", "2026-10-05T14:04:00+00:00", ["desk"])] };
    byId("content").value = "# Kept text\n";
    fire(byId("content"), "input");
    await fireTimers(30000);
    out.deleted = { ...notice(), reload_hidden: byId("sync-reload").classes.has("hidden") };
    putStatus = 409;
    fire(byId("save"), "click");
    await sleep(60);
    out.deleted_save = { notice: byId("notice").textContent, content: byId("content").value };
    await finish(out);
  }
}

if (isAutodev) {
  // The Autodev page as the user sees it, found by the controls' ids.
  const out = {};
  const textOf = (node) => (node.nodeType === 3 ? node.textContent : (node.textContent || "") + node.children.map(textOf).join(""));
  const root = () => byId("autodev-body");
  const field = (id) => findAll(root(), (n) => n.attrs.id === id)[0];
  const value = (id) => (field(id) ? field(id).value : null);
  const setValue = async (id, text) => {
    const control = field(id);
    control.value = text;
    fire(control, control.tag === "select" ? "change" : "input");
    await sleep(0);
  };
  const click = async (id) => { fire(field(id), "click"); await sleep(40); };
  const alert = () => ({ text: byId("autodev-alert").textContent, className: byId("autodev-alert").className,
                         items: findAll(byId("autodev-alert"), (n) => n.tag === "li").map((n) => n.textContent) });
  const options = (id) => field(id).children.map((option) => [option.value, option.textContent, option.disabled]);
  const profile = (name) => {
    const found = { client: value(`ad-${name}-client`) };
    for (const client of ["claude", "codex"]) {
      found[client] = [value(`ad-${name}-${client}-model`), value(`ad-${name}-${client}-effort`)];
    }
    if (field(`ad-${name}-followup`)) found.followup = value(`ad-${name}-followup`);
    if (field(`ad-${name}-role`)) found.role = value(`ad-${name}-role`);
    return found;
  };
  const form = () => ({
    times: value("ad-times"), catch_up: value("ad-catch-up"), hours: value("ad-hours"), ac: field("ad-ac").checked,
    limits: ["max_reviews", "max_bot_rounds", "max_wait_minutes"].map((key) => value("ad-" + key)),
    profiles: Object.fromEntries(["select", "implement", "submit", "code-review-pass", "change-premortem"].map((name) => [name, profile(name)])),
  });
  const page = () => ({ shown: !byId("autodev-page").classes.has("hidden"), main_hidden: byId("main").classes.has("hidden"),
                        chip: byId("autodev-chip").attrs["aria-pressed"] });
  const status = () => ({ state: textOf(field("ad-state")), next: field("ad-next") && textOf(field("ad-next")),
                          runs: textOf(field("ad-runs")), switch: field("ad-switch") && field("ad-switch").textContent });
  const openChip = async () => { fire(byId("autodev-chip"), "click"); await sleep(40); };
  const gets = () => autodevCalls.filter(([method]) => method === "GET").length;
  const puts = () => autodevCalls.filter(([method]) => method === "PUT");
  const unloadBlocked = () => {
    let blocked = false;
    for (const handler of windowHandlers.beforeunload || []) handler({ preventDefault() { blocked = true; } });
    return blocked;
  };
  const done = () => finish(out);

  if (scenario === "autodev_link") {  // /ui#autodev opens the page and clears the hash
    await sleep(40);
    out.opened = { ...page(), gets: gets(), replaced: replacedUrls, title_focused: byId("autodev-title").focused };
    await done();
  }
  await openChip();
  if (scenario === "autodev_invalid") {  // the problems, and no form or switch
    const card = root().children.find((child) => child.children.some((k) => k.tag === "h3" && k.textContent === "autodev.json is invalid"));
    out.invalid = { ...page(), problems: card ? findAll(card, (n) => n.tag === "li").map((n) => n.textContent) : null,
                    state: textOf(field("ad-state")),
                    controls: ["ad-save", "ad-defaults", "ad-reload", "ad-switch", "ad-times", "ad-select-client"].filter((id) => field(id)) };
    await done();
  }
  out.opened = { ...page(), title_focused: byId("autodev-title").focused, tabs: byId("tabs").children.map((b) => b.attrs["aria-pressed"]),
                 gets: gets() };
  out.form = form();
  out.codex = { select: textOf(field("ad-select-codex")), implement: textOf(field("ad-implement-codex")),
                review: textOf(field("ad-code-review-pass-codex")), clients: options("ad-select-client").map((o) => o[1]),
                implement_clients: options("ad-implement-client").map((o) => o[1]) };
  out.mode = options("ad-mode");
  out.automatic = { text: textOf(field("ad-automatic")),
                    missing: field("ad-missing") ? field("ad-missing").children.map((n) => n.textContent) : null };
  out.status = status();
  out.efforts = { claude: options("ad-select-claude-effort").map((o) => o[0]),
                  followup: options("ad-code-review-pass-followup").map((o) => o[0]) };
  if (scenario === "autodev_codex") await done();

  if (scenario === "autodev_ready") {
    // Run is offered; turning it on asks for the acceptance first, and "no" sends nothing.
    await setValue("ad-mode", "run");
    confirmAnswer = false;
    await click("ad-switch");
    out.declined = { confirms: confirms.slice(), posts: autodevCalls.filter(([method]) => method === "POST").length };
    confirmAnswer = true;
    await click("ad-switch");
    out.enabled = { post: autodevCalls.at(-1), status: status(), alert: alert() };
    // The conditions lost since the page read them (the recorded `autodev ready` aged, a tripwire, the
    // turn-off's withdrawal of the acceptance): the daemon refuses and the alert lists what is missing.
    await click("ad-switch");
    autodevReady = false;
    await setValue("ad-mode", "run");
    await click("ad-switch");
    out.refused = { post: autodevCalls.at(-1)[2], alert: alert(), state: status().state };
    await done();
  }

  if (scenario === "autodev_stored") {
    // Stored values the lists lack stay, marked; the review's follow-up list follows its client.
    out.stored = { select_effort: value("ad-select-claude-effort"), select_options: options("ad-select-claude-effort"),
                   followup: value("ad-code-review-pass-followup"), status: textOf(field("ad-status")) };
    await setValue("ad-code-review-pass-client", "claude");
    out.client_changed = { followup: value("ad-code-review-pass-followup"), options: options("ad-code-review-pass-followup") };
    await click("ad-save");
    const put = puts().at(-1)[2].settings;
    out.saved = { select: put.stages.select.claude, review: put.delegates["code-review-pass"], alert: alert().text };
    await done();
  }

  if (scenario === "autodev_save_edits") {
    // A held PUT stores the submitted snapshot; text and select edits made while it answers stay unsaved.
    await setValue("ad-catch-up", "55");
    const releasePut = holdAutodev("PUT /ui/api/autodev");
    await click("ad-save");
    const savedAt = autodevState.revision;
    await setValue("ad-catch-up", "66");
    await setValue("ad-code-review-pass-followup", "low");
    // Reopening while the save is pending must not start a read that can overwrite its revision.
    await openChip();
    await openChip();
    out.pending = { gets: gets(), catch_up: value("ad-catch-up"), followup: value("ad-code-review-pass-followup"),
                    submitted: puts().at(-1)[2].settings.catch_up_minutes, stored: autodevState.settings.catch_up_minutes };
    releasePut();
    await sleep(40);
    out.saved = { catch_up: value("ad-catch-up"), followup: value("ad-code-review-pass-followup"),
                  alert: alert(), unload_blocked: unloadBlocked(), saved_at: savedAt };
    // Later reads keep the unsaved form; Reload still asks before discarding it.
    await openChip();
    await openChip();
    confirmAnswer = false;
    await click("ad-reload");
    out.kept = { catch_up: value("ad-catch-up"), followup: value("ad-code-review-pass-followup"),
                 gets: gets(), confirms: confirms.slice(), unload_blocked: unloadBlocked() };
    await click("ad-save");
    out.resaved = { put: puts().at(-1)[2], alert: alert().text, unload_blocked: unloadBlocked() };

    // A held refusal keeps later corrections and the revision of the last successful save.
    const readAt = autodevState.revision;
    await setValue("ad-times", "25:00");
    const releaseError = holdAutodev("PUT /ui/api/autodev");
    await click("ad-save");
    await setValue("ad-times", "04:00");
    await setValue("ad-catch-up", "77");
    await openChip();
    await openChip();
    releaseError();
    await sleep(40);
    out.refused = { times: value("ad-times"), catch_up: value("ad-catch-up"), alert: alert(),
                    gets: gets(), unload_blocked: unloadBlocked(), read_at: readAt, stored_at: autodevState.revision };
    await click("ad-save");
    out.corrected = { put: puts().at(-1)[2], alert: alert().text, unload_blocked: unloadBlocked() };
    await done();
  }

  if (scenario === "autodev_save_writer") {
    await setValue("ad-catch-up", "55");
    const releasePut = holdAutodev("PUT /ui/api/autodev");
    await click("ad-save");
    const savedAt = autodevState.revision;
    await setValue("ad-catch-up", "66");
    // Another writer changes an untouched field after the first write. The PUT response
    // describes that first write, so the retained form must keep its older revision.
    autodevState.settings = { ...autodevState.settings, allowed_hours: "07:00-20:00" };
    autodevState.revision = "external-writer";
    releasePut();
    await sleep(40);
    out.saved = { catch_up: value("ad-catch-up"), hours: value("ad-hours"), saved_at: savedAt,
                  unload_blocked: unloadBlocked(), alert: alert() };
    await click("ad-save");
    out.refused = { put: puts().at(-1)[2], catch_up: value("ad-catch-up"), hours: value("ad-hours"),
                    stored_catch_up: autodevState.settings.catch_up_minutes,
                    stored_hours: autodevState.settings.allowed_hours, stored_at: autodevState.revision,
                    unload_blocked: unloadBlocked(), alert: alert() };
    await done();
  }

  if (scenario === "autodev_races") {
    // Reload asks before it drops unsaved edits; "no" keeps them and sends nothing.
    await setValue("ad-catch-up", "55");
    confirmAnswer = false;
    await click("ad-reload");
    out.reload_no = { confirms: confirms.slice(), gets: gets(), catch_up: value("ad-catch-up") };
    confirmAnswer = true;
    await click("ad-reload");
    out.reload_yes = { confirms: confirms.length, gets: gets(), catch_up: value("ad-catch-up") };
    // One request at a time: Save pressed again while the first save is under way sends nothing.
    const releasePut = holdAutodev("PUT /ui/api/autodev");
    await setValue("ad-max_reviews", "5");
    await click("ad-save");
    await click("ad-save");
    releasePut();
    await sleep(40);
    out.busy = { puts: puts().length, alert: alert().text };
    // A saved form is clean: the next read shows a change made elsewhere.
    autodevState.settings = { ...autodevState.settings, catch_up_minutes: 45 };
    autodevState.revision = "x1";
    await openChip();
    await openChip();
    out.clean = { catch_up: value("ad-catch-up"), max_reviews: value("ad-max_reviews") };
    // Defaults put in a clean form are unsaved edits too: a read on coming back keeps them.
    await click("ad-defaults");
    await openChip();
    await openChip();
    out.defaults_kept = { catch_up: value("ad-catch-up"), max_reviews: value("ad-max_reviews"), gets: gets() };
    // A read sent before a save and answered after it is dropped: the form and the revision stay the saved ones.
    const releaseGet = holdAutodev("GET /ui/api/autodev");
    await click("ad-reload");
    await setValue("ad-catch-up", "30");
    await click("ad-save");
    const savedAt = autodevState.revision;
    releaseGet();
    await sleep(40);
    out.stale = { catch_up: value("ad-catch-up"), saved_at: savedAt };
    await click("ad-save");
    out.stale = { ...out.stale, put: puts().at(-1)[2].expected_revision, alert: alert().text };
    // The switch with unsaved edits keeps the revision the form was read at: a change made elsewhere
    // before it (which its write carries) still refuses the save.
    const readAt = autodevState.revision;
    await setValue("ad-times", "04:00");
    autodevState.settings = { ...autodevState.settings, catch_up_minutes: 50 };
    autodevState.revision = "x2";
    await click("ad-switch");
    out.switched = { state: status().state, times: value("ad-times") };
    await click("ad-save");
    out.switched = { ...out.switched, put: puts().at(-1)[2].expected_revision, read_at: readAt, alert: alert(),
                     times_after: value("ad-times") };
    await done();
  }

  // Edits survive leaving the page; a tab leaves it too.
  await setValue("ad-catch-up", "77");
  await openChip();
  out.left = page();
  await openChip();
  out.back = { ...page(), catch_up: value("ad-catch-up"), gets: gets() };
  fire(byId("tabs").children[1], "click");
  await sleep(40);
  out.tab = { ...page(), tabs: byId("tabs").children.map((b) => b.attrs["aria-pressed"]) };
  await openChip();

  // A valid save sends every setting with the revision read; a refused one keeps what was typed.
  await setValue("ad-max_reviews", "4");
  await setValue("ad-code-review-pass-followup", "low");
  await setValue("ad-change-premortem-role", "software_engineer");
  await setValue("ad-implement-codex-model", "gpt-6.1-sol");
  await setValue("ad-implement-codex-effort", "ultra");
  await click("ad-save");
  out.saved = { put: autodevCalls.filter(([method]) => method === "PUT").at(-1)[2], alert: alert(), form: form() };
  await setValue("ad-times", "25:00, 13:47");
  await click("ad-save");
  out.refused = { alert: alert(), times: value("ad-times"), puts: autodevCalls.filter(([method]) => method === "PUT").length };
  // The switch: on in dry-run (the form keeps what was typed and the revision it was read at), then off.
  await click("ad-switch");
  out.enabled = { post: autodevCalls.at(-1), status: status(), alert: alert(), times: value("ad-times") };
  await setValue("ad-times", "03:00");
  await click("ad-save");
  out.after_switch = { put: autodevCalls.at(-1)[2].expected_revision, alert: alert().text };
  await click("ad-switch");
  out.disabled = { post: autodevCalls.at(-1).slice(0, 2), status: status() };
  // Defaults fill the form; Save writes them.
  await setValue("ad-max_reviews", "9");
  await click("ad-defaults");
  out.defaults = { form: form(), alert: alert().text };
  // The defaults are unsaved edits: leaving the page and coming back keeps them in the form.
  await openChip();
  await openChip();
  out.defaults_kept = form();
  await done();
}

if (scenario === "history_adopt") {
  // #292: an entry of the fallback journal moves into the project its named folder belongs to.
  const out = {};
  const textOf = (node) => (node.nodeType === 3 ? node.textContent : (node.textContent || "") + node.children.map(textOf).join(""));
  const view = byId("h-view"), doc = () => findAll(view, hasClass("md"))[0];
  const rendered = () => findAll(doc(), hasClass("h-entry"));
  await openTab("history");
  out.list = shown();
  await open(0);
  out.entry = textOf(rendered()[0]);
  fire(findAll(rendered()[0], hasClass("h-adopt"))[0], "click");
  await sleep(80);
  out.prompt = prompts.at(-1);
  out.posted = historyAdopts;
  out.title = byId("h-title").textContent;
  await finish(out);
}
if (scenario === "history") {
  const out = {};
  const textOf = (node) => (node.nodeType === 3 ? node.textContent : (node.textContent || "") + node.children.map(textOf).join(""));
  const view = byId("h-view"), doc = () => findAll(view, hasClass("md"))[0];
  const rendered = () => findAll(doc(), hasClass("h-entry"));
  const more = () => findAll(view, hasClass("h-more"))[0];
  const reads = () => requests.filter((path) => path.startsWith("/ui/api/history?"));
  await openTab("history");
  out.list = shown();
  out.chips = buttons().map((button) => button.children.filter((child) => (child.className || "").startsWith("chip"))
    .map((child) => child.textContent));
  await open(0);
  out.pane = { hist: !byId("hist").classes.has("hidden"), welcome: !byId("welcome").classes.has("hidden"),
               h_actions: !byId("h-actions").classes.has("hidden"), group_pane: byId("item-actions").dataset.pane,
               title: byId("h-title").textContent, meta: byId("h-meta").textContent,
               seg: byId("h-seg").children.map((button) => button.attrs["aria-pressed"]) };
  out.files = byId("h-file").children.map((option) => [option.text, option.value]);
  out.rendered = rendered().length;
  out.first = rendered().slice(0, 2).map((entry) => [textOf(entry.children[0]), textOf(entry.children[1]), textOf(entry.children[2])]);
  out.toc = findAll(view, hasClass("md-toc-item")).slice(0, 6).map((item) => item.className + ":" + item.textContent);
  out.toc_entries = findAll(view, hasClass("md-l2")).length;
  out.more = more().textContent;
  Object.assign(doc(), { scrollTop: 900, clientHeight: 500, scrollHeight: 1600 });
  fire(doc(), "scroll");
  await sleep(30);
  out.after_scroll = { rendered: rendered().length, more: more().textContent };
  const items = findAll(view, hasClass("md-l2"));
  fire(items[items.length - 1], "click");
  await sleep(30);
  out.after_contents = { rendered: rendered().length, scrolled: rendered()[44].scrolled, more_hidden: more().classes.has("hidden") };
  fire(seg("h-seg", 1), "click");
  await sleep(30);
  out.source = { value: byId("h-text").value, label: byId("h-source-label").textContent,
                 shown: !byId("h-source").classes.has("hidden"), rendered_hidden: view.classes.has("hidden") };
  fire(seg("h-seg", 0), "click");
  await sleep(10);
  byId("h-file").value = "2026-09";
  fire(byId("h-file"), "change");
  await sleep(30);
  out.archive = { rendered: rendered().length, first: textOf(rendered()[0].children[0]), toc_entries: findAll(view, hasClass("md-l2")).length };
  await type("proj");
  out.search_name = shown();
  await type("needle");
  out.search_pending = shown();
  await sleep(350);
  out.search_text = shown();
  await type("");
  await open(2);
  out.gone = { title: byId("h-title").textContent, notice: byId("h-notice").textContent,
               notice_hidden: byId("h-notice").classes.has("hidden"), seg_hidden: byId("h-seg").classes.has("hidden"),
               file_hidden: byId("h-file").classes.has("hidden"), rendered_hidden: view.classes.has("hidden") };
  context.location.hash = "#history/w-1/" + HISTORY_ENTRIES[30].id;
  for (const handler of windowHandlers.hashchange || []) handler({});
  await sleep(60);
  out.link = { rendered: rendered().length, scrolled: rendered()[30].scrolled, title: byId("h-title").textContent };
  out.reads = reads();
  const repoReads = requests.filter((path) => path === "/ui/api/history/repos").length;
  fire(findAll(rendered()[0], hasClass("h-delete"))[0], "click");
  await sleep(80);
  out.delete = { confirm: confirms.at(-1), posted: historyPosts, rendered: rendered().length,
                 first: textOf(rendered()[0].children[0]), meta: byId("h-meta").textContent,
                 repos_read_again: requests.filter((path) => path === "/ui/api/history/repos").length - repoReads,
                 reread: requests.filter((path) => path.startsWith("/ui/api/history?")).at(-1) };
  await finish(out);
}

if (scenario === "memory") {
  const out = {};
  const textOf = (node) => (node.nodeType === 3 ? node.textContent : (node.textContent || "") + node.children.map(textOf).join(""));
  const hidden = (id) => byId(id).classes.has("hidden");
  const view = byId("m-view"), doc = () => findAll(view, hasClass("md"))[0];
  const items = () => findAll(doc(), hasClass("m-item"));
  const section = (title) => items().find((node) => textOf(node.children[0]) === title);
  const tagged = (node, tag) => findAll(node, (child) => child.tag === tag);
  const labels = (node) => tagged(node, "button").map((button) => button.textContent);
  const click = async (node, label) => {
    fire(tagged(node, "button").find((button) => button.textContent === label), "click");
    await sleep(80);
  };
  const area = (title) => tagged(section(title), "textarea")[0];
  const write = (title, text) => { const box = area(title); box.value = text; fire(box, "input"); };
  const notice = () => ({ text: byId("m-notice").textContent, kind: byId("m-notice").className,
                          buttons: byId("m-notice").children.map((button) => button.textContent) });
  await openTab("memory");
  out.list = shown();
  out.chips = buttons().map((button) => button.children.filter((child) => (child.className || "").startsWith("chip"))
    .map((child) => child.textContent));
  await open(0);
  out.pane = { mem: !hidden("mem"), welcome: !hidden("welcome"), actions: !hidden("m-actions"),
               group_pane: byId("item-actions").dataset.pane, title: byId("m-title").textContent, meta: byId("m-meta").textContent,
               notice: notice(), stores: byId("m-store").children.map((option) => [option.text, option.value]),
               store: byId("m-store").value, seg: byId("m-seg").children.map((button) => button.attrs["aria-pressed"]) };
  out.sections = items().map((node) => textOf(node.children[0]));
  out.toc = findAll(view, hasClass("md-toc-item")).map((item) => item.className + ":" + item.textContent);
  const workflow = section("workflow");
  out.workflow = { chips: findAll(workflow.children[1], hasClass("chip")).map(textOf), meta: textOf(workflow.children[1]),
                   description: textOf(workflow.children[2]), links: tagged(workflow, "a").map((link) => link.attrs.href),
                   text: textOf(workflow), buttons: labels(workflow) };
  // A name with spaces and brackets links too, escaped; an unknown one stays as written.
  const named = element();
  context.renderMarkdown(context.memoryLinks("See [[Issue (x) *workflow*]] and [[nobody]].",
    new Map([["Issue (x) *workflow*", "issue.md"]])), named);
  out.named_link = { anchors: findAll(named, (node) => node.tag === "a").map((a) => [a.attrs.href, textOf(a)]),
                     text: textOf(named) };
  out.loose_buttons = labels(section("loose.md"));
  out.index_buttons = labels(section("MEMORY.md"));
  fire(tagged(workflow, "a")[0], "click", { preventDefault() {} });
  out.link_scrolled = section("zsh").scrolled;
  fire(seg("m-seg", 1), "click");
  await sleep(20);
  out.source = tagged(section("zsh"), "pre").map(textOf);
  fire(seg("m-seg", 0), "click");
  await sleep(20);
  await click(section("zsh"), "Edit");
  out.editor = { value: area("zsh").value, buttons: labels(section("zsh")) };
  write("zsh", "CONFLICT");
  await click(section("zsh"), "Save");
  out.conflict = { notice: notice(), editing: !!area("zsh"), put: memoryCalls.at(-1) };
  write("zsh", "new zsh text\n");
  await click(section("zsh"), "Save");
  out.saved = { notice: notice(), editing: !!area("zsh"), put: memoryCalls.at(-1), text: textOf(section("zsh")) };
  await click(section("zsh"), "Edit");
  write("zsh", "CONFLICT");
  await click(section("zsh"), "Save");
  await click(byId("m-notice"), "Reload");
  out.reloaded = { editing: !!area("zsh"), notice: notice(), text: textOf(section("zsh")) };
  await click(section("zsh"), "Copy to ~/.claude-work");
  out.compare = { pres: tagged(section("zsh"), "pre").map(textOf), buttons: labels(section("zsh")), call: memoryCalls.at(-1) };
  await click(section("zsh"), "Replace in ~/.claude-work");
  out.replaced = { call: memoryCalls.at(-1), notice: notice(), buttons: labels(section("zsh")) };
  await click(section("zsh"), "Move to ~/.claude-work");
  out.moved = { confirm: confirms.at(-1), call: memoryCalls.at(-1), notice: notice(), sections: items().map((node) => textOf(node.children[0])) };
  await click(section("loose.md"), "Add to MEMORY.md");
  out.indexed = { call: memoryCalls.at(-1), notice: notice(), buttons: labels(section("loose.md")) };
  await click(section("loose.md"), "Delete");
  out.deleted = { confirm: confirms.at(-1), call: memoryCalls.at(-1), notice: notice() };
  fire(byId("m-new"), "click");
  await sleep(20);
  const draft = () => items()[0];
  out.draft = { first: textOf(draft().children[0]), file: tagged(draft(), "input")[0].value,
                type: tagged(draft(), "select")[0].value, types: tagged(draft(), "select")[0].children.map((option) => option.value),
                index: tagged(draft(), "input")[1].checked, buttons: labels(draft()) };
  const kind = tagged(draft(), "select")[0];
  kind.value = "project";
  fire(kind, "change");
  out.draft_type = tagged(draft(), "textarea")[0].value;
  const input = tagged(draft(), "input")[0];
  input.value = "bad name";
  fire(input, "input");
  await click(draft(), "Save");
  out.bad_name = { notice: notice(), calls: memoryCalls.length };
  input.value = "fresh.md";
  fire(input, "input");
  await click(draft(), "Save");
  out.created = { call: memoryCalls.at(-1), notice: notice(), first: textOf(items()[0].children[0]) };
  byId("m-store").value = MEM_WORK;
  fire(byId("m-store"), "change");
  await sleep(60);
  out.other_store = { read: requests.filter((path) => path.startsWith("/ui/api/memory?")).at(-1), sections: items().map((node) => textOf(node.children[0])),
                      buttons: labels(section("zsh")) };
  await type("needle");
  out.search_pending = shown();
  await sleep(350);
  out.search_text = shown();
  // Leaving the tab with unsaved text asks first; once discarded, closing the page no longer asks.
  const unload = () => {
    const event = { prevented: false, preventDefault() { this.prevented = true; } };
    for (const handler of windowHandlers.beforeunload || []) handler(event);
    return event.prevented;
  };
  await click(section("zsh"), "Edit");
  write("zsh", "unsaved");
  out.leave = { guarded: unload(), asks: confirms.length };
  await openTab("flows");
  out.leave.asked = confirms.at(-1);
  out.leave.asks = confirms.length - out.leave.asks;
  out.leave.guarded_after = unload();
  await finish(out);
}

if (scenario === "memory_codex") {
  const out = {};
  const textOf = (node) => (node.nodeType === 3 ? node.textContent : (node.textContent || "") + node.children.map(textOf).join(""));
  const view = byId("m-view"), doc = () => findAll(view, hasClass("md"))[0];
  const items = () => findAll(doc(), hasClass("m-item"));
  const tagged = (node, tag) => findAll(node, (child) => child.tag === tag);
  await openTab("memory");
  await open(0);
  out.sections = items().map((node) => textOf(node.children[0]));
  out.pre = tagged(items()[0], "pre").map(textOf);
  out.headings = findAll(items()[0], (node) => /^h[1-6]$/.test(node.tag)).length;
  out.toc = findAll(view, hasClass("md-toc-item")).map((item) => item.textContent);
  out.buttons = tagged(items()[0], "button").map((button) => button.textContent);
  fire(byId("m-new"), "click");
  await sleep(20);
  const draft = items()[0];
  out.draft = { first: textOf(draft.children[0]), selects: tagged(draft, "select").length, inputs: tagged(draft, "input").length,
                file: tagged(draft, "input")[0].value, text: tagged(draft, "textarea")[0].value };
  const input = tagged(draft, "input")[0];
  input.value = "facts.txt";
  fire(input, "input");
  fire(tagged(draft, "button").find((button) => button.textContent === "Save"), "click");
  await sleep(80);
  out.created = memoryCalls.at(-1);
  await finish(out);
}

if (scenario === "agents") {
  const out = {};
  const hidden = (id) => byId(id).classes.has("hidden");
  // The detail pane: its text, the facts as [term, detail] pairs and which parts are hidden.
  const pane = () => {
    const rows = byId("c-facts").children;
    return {
      title: byId("c-title").textContent, meta: byId("c-meta").textContent, description: byId("c-description").textContent,
      facts: rows.filter((_, k) => k % 2 === 0).map((term, k) => [term.textContent, rows[2 * k + 1].textContent]),
      tags: [...new Set(rows.map((row) => row.tag))],
      hidden: { toggle: hidden("c-toggle"), notice: hidden("c-notice"), warning: hidden("c-warning"), facts: hidden("c-facts") },
    };
  };
  await openTab("agents");
  out.list = { ...shown(), roles: buttons().map((b) => b.children.find((c) => c.tag === "small").textContent),
               new_hidden: hidden("new"), header: panes() };
  await type("wireframe");  // a routing keyword of one agent, in no agent's name
  out.keyword = shown();
  await openTab("rules");
  out.rules_query = shown().query;
  await openTab("agents");
  out.query_kept = shown();
  await type("gamma_agent");
  out.by_name = shown();
  await type("");
  await open(0);
  out.alpha = { ...pane(), view: snap("c-view"), body: byId("c-body").value, source_hidden: hidden("c-source"),
                header: { ...panes(), seg: byId("c-seg").children.map((b) => b.textContent), toc: !hidden("c-toc") } };
  fire(byId("c-toggle"), "click");  // the switch is hidden; a click that still reaches it changes nothing
  await sleep(20);
  fire(seg("c-seg", 1), "click");
  out.alpha_source = { view_hidden: hidden("c-view"), source_hidden: hidden("c-source") };
  await open(2);
  out.gamma = { ...pane(), view: snap("c-view") };
  await openTab("skills");
  await open(0);
  out.skill = pane();
  await openTab("flows");
  await open(0);  // opening a flow fills the Persona picker
  out.persona_options = byId("persona-agent").children.map((option) => option.text + " = " + option.value);
  out.agent_requests = requests.filter((path) => path.startsWith("/ui/api/agents"));
  out.component_writes = requests.filter((path) => path === "/ui/api/component");
  await finish(out);
}

if (scenario === "persona_race") {
  const panel = () => ({ title: byId("title").textContent, save_disabled: byId("persona-save").disabled,
                         reset_disabled: byId("persona-reset").disabled });
  const steps = {};
  await context.openFlow("user:a");
  await sleep(20);  // the persona catalog
  steps.opened = panel();
  fire(byId("persona-save"), "click");  // the PUT now waits
  await sleep(5);
  steps.saving = panel();
  const navigation = context.openFlow("user:b");  // B's GET takes 100 ms
  await sleep(5);
  releasePersonaPut();  // the stale save answers before B arrives
  await sleep(20);
  steps.stale_save_answered = panel();
  await navigation;
  await sleep(20);
  steps.after_navigation = panel();
  await finish(steps);
}

if (scenario === "place") {
  // itemPlace for a group that ends at 800 px, a pane whose straight top edge starts at 339 px and a
  // version that ends, with the gap, at 230 px.
  const at = (groupWidth, narrow = false) =>
    context.itemPlace({ narrow, groupWidth, groupEnd: 800, versionEnd: 230, straightStart: 339 });
  await finish({ on_pane: at(461), past_corner: at(462), after_version: at(570),
                               too_wide: at(571), narrow: at(100, true) });
}

// --- workmap_routes: the layout and the edges' routes, checked by geometry ---------------------------
// The shape of a real release map (ids, kinds and edges of the reviewers' copy at revision 80): six
// stages first, two verifier trays, the long edges the old drawing crossed and ran through a tray.
const RELEASE_SHAPE = {
  nodes: [["goal", "goal"], ["triage", "stage"], ["readiness", "stage"], ["fix-701", "stage"], ["workmap-ui", "stage"],
    ["v701-contract", "stage"], ["v701-failure", "stage"], ["vui-security", "stage"], ["vui-correctness", "stage"],
    ["vui-ux", "stage"], ["design-meaning", "stage"], ["design-visual", "stage"], ["decide-fixes", "decision"],
    ["review-701", "stage"], ["apply-design", "stage"], ["fixes", "stage"], ["review-workmap-ui", "stage"],
    ["docs-refresh", "stage"], ["promotion", "stage"]].map(([id, kind]) => ({ id, kind, title: id })),
  edges: [["fixes", "triage"], ["fixes", "decide-fixes"], ["decide-fixes", "triage"], ["docs-refresh", "fixes"],
    ["docs-refresh", "readiness"], ["promotion", "docs-refresh"], ["review-701", "fix-701"], ["docs-refresh", "review-701"],
    ["review-workmap-ui", "workmap-ui"], ["docs-refresh", "review-workmap-ui"], ["v701-contract", "fix-701", "verifies"],
    ["v701-failure", "fix-701", "verifies"], ["review-701", "v701-contract"], ["review-701", "v701-failure"],
    ["review-workmap-ui", "vui-security"], ["review-workmap-ui", "vui-correctness"], ["review-workmap-ui", "vui-ux"],
    ["apply-design", "design-meaning"], ["apply-design", "design-visual"], ["vui-security", "apply-design", "verifies"],
    ["vui-correctness", "apply-design", "verifies"], ["vui-ux", "apply-design", "verifies"],
    ["review-workmap-ui", "review-701"]].map(([from, to, type = "depends_on"]) => ({ from, to, type })),
};
// A work map of n nodes for the layout checks, the same for a seed: stages in rounds, each following one
// to three earlier stages (now and then one two or three rounds up, so long edges cross layers), about
// one in seven a verifier of a stage in the round above (docked when it follows nothing else), a
// decision now and then, two supersedes edges between stages of one round and one between rounds, and
// the goal; titles of two lengths.
function workmapSynth(n, seed) {
  let state = seed >>> 0;
  const random = () => {  // mulberry32
    state = (state + 0x6d2b79f5) >>> 0;
    let t = state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const pick = (list) => list[Math.floor(random() * list.length)];
  const words = ["Audit", "Fix", "Review", "Plan", "Ship", "Verify", "Draft", "Merge", "Measure", "Refresh"];
  const nodes = [{ id: "goal", kind: "goal", title: "Ship the release" }], edges = [], rounds = [];
  const perRound = Math.max(2, Math.round(Math.sqrt(n) * 0.9));
  for (let i = 1; i < n; i++) {
    const round = Math.floor((i - 1) / perRound);
    (rounds[round] = rounds[round] || []).push(`s${i}`);
    const verifier = round > 0 && random() < 0.15;
    const kind = !verifier && random() < 0.08 ? "decision" : "stage";
    nodes.push({ id: `s${i}`, kind, title: `${pick(words)} ${pick(words).toLowerCase()} ${i}${random() < 0.4 ? " and the follow-up checks" : ""}` });
    if (!round) continue;
    if (verifier) {
      const target = pick(rounds[round - 1]);
      edges.push({ from: `s${i}`, to: target, type: "verifies" });
      if (random() < 0.3 && round > 1) edges.push({ from: `s${i}`, to: pick(rounds[round - 2]), type: "depends_on" });
      continue;
    }
    const count = 1 + Math.floor(random() * 3), seen = new Set();
    for (let j = 0; j < count; j++) {
      const back = random() < 0.2 && round > 1 ? 1 + Math.floor(random() * Math.min(3, round)) : 1;
      const target = pick(rounds[round - back]);
      if (seen.has(target)) continue;
      seen.add(target);
      edges.push({ from: `s${i}`, to: target, type: "depends_on" });
    }
  }
  const last = rounds.length - 1;
  for (const round of [Math.floor(last / 2), last]) {
    const ids = rounds[round].filter((id) => !edges.some((edge) => edge.type === "verifies" && edge.from === id));
    if (ids.length > 1) edges.push({ from: ids[ids.length - 1], to: ids[0], type: "supersedes" });
  }
  if (rounds.length > 2) edges.push({ from: pick(rounds[last]), to: pick(rounds[0]), type: "supersedes" });
  return { nodes, edges };
}
// Boxes as the stylesheet draws a layout at `scale` (section 6): rows stacked with the layout's gaps,
// those within the height budget (`tight`), those its edges want, or (`tight` "least") every gap at its
// least: 14 px of each, 26 where it holds a second straight end, fixed, 4 more for the least bend
// (scaled above 100 %), the rest scaled. Each entry at its x, a card heightOf(id) px tall at 100 % and,
// under a card with docked verifiers, a tray: 7 px, then its pills 4 px apart, each 24 px tall at 100 %
// and never under 24 px, the floor `.wm-pill`'s min-height keeps from 50 % (below it, in the overview,
// the floor goes and a pill is its 8 px disc and its borders where that is taller), and room over the
// first layer and under the last for the edges over and under them. Returns workmapRoutes' geo, the
// boxes it was made of and the height drawn.
function workmapGeometry(layout, scale, heightOf, tight = true) {
  const rows = [], cards = new Map(), groups = new Map(), lanes = new Map(), trays = new Set(), next = new Map();
  const pillH = scale * 100 < vm.runInContext("WM_ZOOM.overview", context) ? Math.max(10, 24 * scale) : Math.max(24, 24 * scale);
  let y = 12 + (layout.head ? 15 + (6 + 5 * (layout.head - 1)) * scale : 0);
  layout.layers.forEach((entries, k) => {
    const gap = (tight === "least" ? layout.least : tight ? layout.tight : layout.gaps)[k], two = layout.heads[k] === 2;
    if (k) y += (two ? 26 : 14) + Math.max(4, 4 * scale) + (gap - (two ? 30 : 18)) * scale;
    const top = y;
    let bottom = top;
    for (const [i, entry] of entries.entries()) {
      const left = 16 + entry.x * scale;
      if (i + 1 < entries.length) next.set(entry.id, 16 + entries[i + 1].x * scale);
      if (entry.lane) { lanes.set(entry.id, left); continue; }
      const card = { l: left, t: top, r: left + entry.w * scale, b: top + heightOf(entry.id) * scale };
      cards.set(entry.id, card);
      let foot = card.b;
      entry.verifiers.forEach((id, i) => {
        const pillTop = card.b + 7 * scale + i * (pillH + 4 * scale);
        cards.set(id, { l: left + 36 * scale, t: pillTop, r: card.r - 6 * scale, b: pillTop + pillH });
        foot = pillTop + pillH + 7 * scale;
      });
      if (entry.verifiers.length) trays.add(entry.id);
      groups.set(entry.id, { l: left, t: top, r: card.r, b: foot });
      bottom = Math.max(bottom, foot);
    }
    rows.push({ t: top, b: bottom });
    y = bottom;
  });
  if (layout.foot) y += 15 + (6 + 5 * (layout.foot - 1)) * scale;
  const host = (id) => layout.docked[id] || id;
  return { geo: { scale, rows, card: (id) => cards.get(id), group: (id) => groups.get(host(id)), lane: (id) => lanes.get(id),
                  next: (id) => (next.has(host(id)) ? next.get(host(id)) : null) }, cards, groups, trays, height: y + 12 };
}
// Points along a route's steps about every px, for the checks below. A move draws nothing: the point it
// starts a further subpath at (a spur of a trunk of pills) is marked `jump`, and no segment ends there.
function workmapSample(steps) {
  const points = [];
  let x = 0, y = 0;
  for (const [op, ...v] of steps) {
    if (op === "M") {
      [x, y] = v;
      const point = [x, y];
      if (points.length) point.jump = true;
      points.push(point);
      continue;
    }
    if (op === "V" || op === "H") {
      const [tx, ty] = op === "V" ? [x, v[0]] : [v[0], y];
      const count = Math.max(1, Math.ceil(Math.hypot(tx - x, ty - y)));
      for (let i = 1; i <= count; i++) points.push([x + (tx - x) * i / count, y + (ty - y) * i / count]);
      [x, y] = [tx, ty];
      continue;
    }
    const [x1, y1, x2, y2, x3, y3] = v;
    const count = Math.max(8, Math.ceil(Math.hypot(x1 - x, y1 - y) + Math.hypot(x2 - x1, y2 - y1) + Math.hypot(x3 - x2, y3 - y2)));
    for (let i = 1; i <= count; i++) {
      const t = i / count, u = 1 - t;
      points.push([u * u * u * x + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t * t * t * x3,
                   u * u * u * y + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t * t * t * y3]);
    }
    [x, y] = [x3, y3];
  }
  return points;
}
// Crossings of two polylines, pruned by their bounding boxes.
function workmapCrossings(a, b) {
  const bounds = (points) => points.reduce((r, [x, y]) => [Math.min(r[0], x), Math.min(r[1], y), Math.max(r[2], x), Math.max(r[3], y)],
    [Infinity, Infinity, -Infinity, -Infinity]);
  const [ax0, ay0, ax1, ay1] = bounds(a), [bx0, by0, bx1, by1] = bounds(b);
  if (ax1 < bx0 || bx1 < ax0 || ay1 < by0 || by1 < ay0) return 0;
  const side = (p, q, r) => (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]);
  let count = 0;
  for (let i = 0; i + 1 < a.length; i++) {
    const [p1, p2] = [a[i], a[i + 1]];
    if (p2.jump) continue;  // from one subpath to the next: nothing is drawn there
    if (Math.max(p1[0], p2[0]) < bx0 || Math.min(p1[0], p2[0]) > bx1 || Math.max(p1[1], p2[1]) < by0 || Math.min(p1[1], p2[1]) > by1) continue;
    for (let j = 0; j + 1 < b.length; j++) {
      const [q1, q2] = [b[j], b[j + 1]];
      if (q2.jump) continue;
      if (Math.max(p1[0], p2[0]) < Math.min(q1[0], q2[0]) || Math.max(q1[0], q2[0]) < Math.min(p1[0], p2[0])) continue;
      if (Math.max(p1[1], p2[1]) < Math.min(q1[1], q2[1]) || Math.max(q1[1], q2[1]) < Math.min(p1[1], p2[1])) continue;
      const d1 = side(q1, q2, p1), d2 = side(q1, q2, p2), d3 = side(p1, p2, q1), d4 = side(p1, p2, q2);
      if ((d1 > 0) !== (d2 > 0) && (d3 > 0) !== (d4 > 0)) count += 1;  // half-open: through a sample point counts once
    }
  }
  return count;
}
// Lays a map out and routes its edges over synthetic boxes, then measures what the criteria name: the
// layout's crossings and the drawing's (every pair of edges, `dips` those that involve an edge below its
// layer), points of any edge inside a card, a pill or a tray (a route inside one tray is left out of its
// own), each arrowhead's straight piece, its angle and the angle where the curve before it meets it (an
// edge whose straight end the routes left too short for its arrowhead goes without one: `bare`, by
// kind), the angle at which any curve leaves or meets the steps beside it (`smooth`), the order of the
// ends on every side against the order of their other ends, the foot an edge from a docked verifier
// leaves, the spacing in each layer, the width, the gaps and the height drawn, and the curves that run
// under WM_GEOM.jog px across (`jogs`) or bend at all (`bent`) between two given nodes (`between`).
function workmapRouteChecks(data, scale = 1.25, heightOf = (id) => 52 + (id.charCodeAt(id.length - 1) % 3) * 20,
                            { tight = true, between = null } = {}) {
  const nodes = data.nodes.map((item) => ({ status: "planned", level: "V0", needs: "V2", risk: "routine", settled: false,
    ready: false, attention: false, ...item }));
  const map = { nodes, edges: data.edges, closed: false, verdicts: [] };
  const t0 = performance.now();
  const layout = context.workmapLayers(nodes, data.edges);
  const ms = performance.now() - t0;
  const { geo, cards, groups, trays, height } = workmapGeometry(layout, scale, heightOf, tight);
  const edges = context.workmapEdgeList(context.workmapView(map, layout));
  const routes = context.workmapRoutes(edges, layout, geo);
  const points = routes.map((route) => workmapSample(route.steps));
  const out = { crossings: layout.crossings, drawn: 0, dips: 0, inside: [], shortest: Infinity, steepest: 0, joint: 0, smooth: 0, misordered: [],
                closest: Infinity, foot: [], spacing: Infinity, width: layout.width, packed: 0, gaps: layout.gaps.slice(1),
                tight: layout.tight.slice(1), least: layout.least.slice(1), heads: layout.heads.slice(1),
                foot_room: layout.foot, head_room: layout.head, height: Math.round(height),
                ms: Math.round(ms), kinds: {}, routes: routes.length, edges: edges.length, jogs: 0, bent: 0, level_step: Infinity,
                turn: null, above: 0, tray_run: 0, bare: {} };
  const jog = vm.runInContext("WM_GEOM.jog", context) * scale;
  routes.forEach((route, i) => {
    out.kinds[route.kind] = (out.kinds[route.kind] || 0) + 1;
    const boxes = [...[...cards].map(([id, box]) => [id, box]), ...[...trays].map((id) => [id + "#tray", groups.get(id)])];
    for (const [id, box] of boxes) {
      if (route.kind === "tray" && (id === route.start + "#tray" || layout.docked[id] === route.start || id === route.start)) continue;
      // An edge side to side from a pill leaves through its own tray's edge.
      if (route.kind === "side" && route.pills.some((pill, end) => pill && id === (end ? route.end : route.start) + "#tray")) continue;
      if (points[i].some(([x, y]) => x > box.l + 0.5 && x < box.r - 0.5 && y > box.t + 0.5 && y < box.b - 0.5)) out.inside.push(`${route.edge.key} in ${id}`);
    }
    // The straight end: the last step, from where the step before it ended, and its angle.
    const last = route.steps.at(-1), before = route.steps.at(-2);
    const from = before[0] === "C" ? [before[5], before[6]] : before[0] === "M" ? [before[1], before[2]] : null;
    const end = points[i].at(-1), back = points[i].at(-4);
    const vertical = route.kind !== "tray" && route.kind !== "side";
    for (const curve of route.curves || []) if (curve.dx > 0.05 && curve.dx < jog) out.jogs += 1;
    if (between && between.includes(route.start) && between.includes(route.end) && route.steps.some(([op]) => op === "C")) out.bent += 1;
    const length = from ? (vertical ? Math.abs(last[1] - from[1]) : Math.abs(last[1] - from[0])) : Math.abs(last[1] - (before[0] === "V" ? before[1] : 0));
    if (route.edge.marker && !route.marker) out.bare[route.kind] = (out.bare[route.kind] || 0) + 1;
    else {
      out.shortest = Math.min(out.shortest, length);
      const angle = Math.atan2(Math.abs(vertical ? end[0] - back[0] : end[1] - back[1]), Math.abs(vertical ? end[1] - back[1] : end[0] - back[0])) * 180 / Math.PI;
      out.steepest = Math.max(out.steepest, angle);
      if (before[0] === "C") {  // where the curve meets the straight end: its last control point lies on that line
        const [, , , x2, y2, x3, y3] = before;
        out.joint = Math.max(out.joint, Math.atan2(Math.abs(vertical ? x3 - x2 : y3 - y2), Math.abs(vertical ? y3 - y2 : x3 - x2)) * 180 / Math.PI);
      }
    }
    // One smooth curve: each cubic leaves the point before it and meets the step after it along the
    // route's line, vertical (level inside a tray), so no piece kinks where it joins the next.
    let at = [0, 0];
    for (const [op, ...v] of route.steps) {
      if (op === "C") {
        const [x1, y1, x2, y2, x3, y3] = v;
        const off = (dx, dy) => Math.atan2(Math.abs(vertical ? dx : dy), Math.abs(vertical ? dy : dx)) * 180 / Math.PI;
        out.smooth = Math.max(out.smooth, off(x1 - at[0], y1 - at[1]), off(x3 - x2, y3 - y2));
        at = [x3, y3];
      } else at = op === "M" ? v : op === "V" ? [at[0], v[0]] : [v[0], at[1]];
    }
    if (layout.docked[route.edge.start] && route.kind === "down") {
      const foot = groups.get(layout.docked[route.edge.start]).b + 1;
      if (Math.abs(route.steps[0][2] - foot) > 0.01 || route.steps[1][0] === "H") out.foot.push(route.edge.key);
    }
  });
  // Every side's ends in the order of their other ends, and no two closer than a px.
  const sides = new Map();
  for (const route of routes) {
    if (route.kind !== "down" && route.kind !== "up") continue;
    const lanesAt = (i) => (route.via.length ? geo.lane(route.via.at(i)) : null);
    const mid = (id) => (geo.group(id).l + geo.group(id).r) / 2;
    const ends = [[route.start, route.kind === "down" ? "foot" : "top", route.ports[0][0], lanesAt(0) ?? mid(route.end)],
                  [route.end, route.kind === "down" ? "top" : "foot", route.ports[1][0], lanesAt(-1) ?? mid(route.start)]];
    for (const [id, where, x, other] of ends) {
      const key = id + " " + where;
      if (!sides.has(key)) sides.set(key, []);
      sides.get(key).push([x, other]);
    }
  }
  for (const [key, list] of sides) {
    list.sort((p, q) => p[0] - q[0]);
    for (let i = 0; i + 1 < list.length; i++) {
      out.closest = Math.min(out.closest, list[i + 1][0] - list[i][0]);
      if (list[i + 1][1] < list[i][1] - 0.01) out.misordered.push(key);
    }
  }
  for (let i = 0; i < routes.length; i++) {
    for (let j = i + 1; j < routes.length; j++) {
      const count = workmapCrossings(points[i], points[j]);
      out.drawn += count;
      if (routes[i].kind === "dip" || routes[j].kind === "dip") out.dips += count;
    }
  }
  // Curves of one gap whose spans overlap, that run the same way and keep their order, on one level:
  // their flat middles would lie on one line. And how far any edge runs below the last layer's room.
  out.flat = 0;
  const byGap = new Map();
  for (const route of routes) for (const curve of route.curves || []) byGap.set(curve.k, [...(byGap.get(curve.k) || []), curve]);
  for (const curves of byGap.values()) {
    for (let a = 0; a < curves.length; a++) {
      for (let b = a + 1; b < curves.length; b++) {
        const p = curves[a], q = curves[b], way = Math.sign(p.bottom - p.top);
        if (Math.abs(p.bottom - p.top) <= 0.5 || Math.abs(q.bottom - q.top) <= 0.5 || Math.sign(q.bottom - q.top) !== way) continue;
        if (p.lo > q.hi + 2 || q.lo > p.hi + 2 || (p.top - q.top) * (p.bottom - q.bottom) < 0) continue;
        if (p.level === q.level) out.flat += 1;
      }
    }
  }
  // The height between two levels of a zone, where curves that run the same way are staggered.
  const zones = new Map();
  for (const route of routes) for (const curve of route.curves || []) zones.set(curve.zone, [...(zones.get(curve.zone) || []), curve]);
  for (const curves of zones.values()) {
    const levels = [...new Set(curves.map((curve) => curve.ya))].sort((a, b) => a - b);
    for (let i = 1; i < levels.length; i++) out.level_step = Math.min(out.level_step, levels[i] - levels[i - 1]);
  }
  out.level_step = out.level_step === Infinity ? null : Math.round(out.level_step * 100) / 100;
  // Edges over a layer (px on the page): how far each arch keeps under the row above (`arch_room`), and
  // how far the curves of the gap above that pass over it keep above its highest point (`over_clear`).
  out.arch_room = null;
  out.over_clear = null;
  const least = (value, now) => (now === null ? value : Math.min(now, value));
  routes.forEach((top, i) => {
    if (top.kind !== "over") return;
    const peak = Math.min(...points[i].map(([, y]) => y));
    if (top.a > 0) out.arch_room = least(Math.round((peak - geo.rows[top.a - 1].b) * 100) / 100, out.arch_room);
    routes.forEach((route, j) => {
      if (!(route.curves || []).some((curve) => curve.k === top.a - 1 && curve.lo < top.hi && top.lo < curve.hi)) return;
      const over = points[j].filter(([x]) => x > top.lo + 1 && x < top.hi - 1);
      if (over.length) out.over_clear = least(Math.round((peak - Math.max(...over.map(([, y]) => y))) * 100) / 100, out.over_clear);
    });
  });
  // The most levels of a zone in each gap, in the order of the gaps.
  out.levels = layout.layers.slice(1).map(() => 1);
  for (const curves of zones.values()) out.levels[curves[0].k] = Math.max(out.levels[curves[0].k], 1 + Math.max(...curves.map((curve) => curve.level)));
  out.below = Math.max(0, Math.round(Math.max(...points.flat().map(([, y]) => y)) - (height - 12)));
  out.above = Math.max(0, Math.round(12 - Math.min(...points.flat().map(([, y]) => y))));
  // How far an edge side to side runs inside its own pill's tray (px at 100 %): the tray's right padding,
  // never its left side, where the comb is.
  routes.forEach((route, i) => {
    if (route.kind !== "side") return;
    route.pills.forEach((pill, end) => {
      if (!pill) return;
      const box = groups.get(end ? route.end : route.start), inside = points[i].filter(([x, y]) => x > box.l && x < box.r && y > box.t && y < box.b);
      if (inside.length) out.tray_run = Math.max(out.tray_run, Math.round((Math.max(...inside.map(([x]) => x)) - Math.min(...inside.map(([x]) => x))) / scale * 10) / 10);
    });
  });
  // Edges side to side: the pills they stand for that no line leaves at its own row, out of its side
  // (a trunk of pills reaches each by a spur); how many stand for edges from more than one node; and
  // how many of those leave anything but their top pill.
  out.side_off = 0;
  out.side_trunks = 0;
  out.side_top = 0;
  routes.forEach((route, i) => {
    if (route.kind !== "side") return;
    for (const id of route.edge.starts) {
      if (layout.docked[id] === undefined) continue;
      const pill = cards.get(id), tray = groups.get(layout.docked[id]), reach = 12 * scale + 2;
      const row = points[i].filter(([, y]) => y > pill.t && y < pill.b);
      if (!row.some(([x]) => (x >= pill.r && x <= tray.r + reach) || (x <= tray.l && x >= tray.l - reach))) out.side_off += 1;
    }
    if (route.edge.starts.length < 2) return;
    out.side_trunks += 1;
    const top = cards.get(route.edge.starts.reduce((p, q) => (cards.get(p).t < cards.get(q).t ? p : q)));
    const main = route.steps.filter(([op]) => op === "M").at(-1);
    if (!(main[2] > top.t && main[2] < top.b)) out.side_top += 1;
  });
  // The room an edge side to side from a pill turns in: the width of its curve, from the level piece
  // it leaves.
  for (const route of routes) {
    route.steps.forEach(([op, ...v], i) => {
      if (route.kind !== "side" || op !== "C") return;
      const width = Math.abs(v[4] - route.steps[i - 1][1]);
      out.turn = out.turn === null ? width : Math.min(out.turn, width);
    });
  }
  // How far right of the middle the cards lie on average (px at 100 %): the side with more comes first.
  const boxes = layout.layers.flat().filter((entry) => !entry.lane);
  out.lean = Math.round(boxes.reduce((sum, entry) => sum + entry.x + entry.w / 2 - layout.width / 2, 0) / (boxes.length || 1) * 10) / 10;
  // The room between two entries as the layout keeps it: more between neighbours joined side to side
  // and right of a group whose tray holds an edge of its own.
  // and between neighbours joined from a pill, where the edge turns; right of a group whose tray holds
  // an edge of its own.
  const host = (id) => layout.docked[id] || id, joined = new Map(), trayed = new Set();
  for (const route of routes) {
    const room = route.pills && (route.pills[0] || route.pills[1]) ? 48 : 28;
    for (const pair of [route.start + "\n" + route.end, route.end + "\n" + route.start]) {
      if (route.kind === "side") joined.set(pair, Math.max(joined.get(pair) || 0, room));
    }
    if (route.kind === "tray") trayed.add(host(route.start));
  }
  const sep = (a, b) => Math.max(a.lane && b.lane ? 12 : a.lane || b.lane ? 16 : 20, joined.get(a.id + "\n" + b.id) || 0, trayed.has(a.id) ? 36 : 0);
  for (const entries of layout.layers) {
    if (entries.length) out.packed = Math.max(out.packed, entries.reduce((sum, entry, i) => sum + entry.w + (i ? sep(entries[i - 1], entry) : 0), 0));
    entries.forEach((entry, i) => {
      out.spacing = Math.min(out.spacing, i ? entry.x - entries[i - 1].x - entries[i - 1].w - sep(entries[i - 1], entry) : entry.x);
      if (entry.x + entry.w > layout.width) out.spacing = -1;
    });
  }
  out.shortest = Math.round(out.shortest * 100) / 100;
  out.steepest = Math.round(out.steepest * 100) / 100;
  out.joint = Math.round(out.joint * 100) / 100;
  out.smooth = Math.round(out.smooth * 100) / 100;
  if (out.closest === Infinity) out.closest = null;
  return out;
}

// A map written compactly: nodes "id:kind" (g goal, s stage, d decision, q question) and edges "a>b"
// (a depends_on b), "a~b" (verifies), "a^b" (supersedes) and "a!b" (contradicts), in the payload's order.
function workmapShape(nodes, edges) {
  const kinds = { g: "goal", s: "stage", d: "decision", q: "question" }, types = { ">": "depends_on", "~": "verifies", "^": "supersedes", "!": "contradicts" };
  return { nodes: nodes.split(" ").map((item) => { const [id, kind] = item.split(":"); return { id, kind: kinds[kind], title: id }; }),
           edges: edges.split(" ").map((item) => { const [, from, type, to] = /^([^>~^!]+)([>~^!])(.+)$/.exec(item); return { from, to, type: types[type] }; }) };
}
// A map with the nodes named set aside (superseded).
function workmapAside(shape, ...ids) {
  return { ...shape, nodes: shape.nodes.map((item) => (ids.includes(item.id) ? { ...item, status: "superseded" } : item)) };
}
// The structures of four of the verification's maps (ids replaced, order kept): a wide fan-in and
// fan-out, a plan as sessions write them, seven verifier trays and a plan of nineteen nodes, one of them
// superseded. Their fewest
// crossings: 17 and 2 (exact, by dynamic programming over the permutations of neighbouring layers), 6
// (the best of 300 random restarts of barycentre sweeps and sifting) and 1 (what twelve shuffled first
// orders find; eight stop at 2).
const WORKMAP_ORDERS = {
  fan: [workmapShape("f0:g f1:s f2:s f3:s f4:s f5:s f6:s f7:s f8:s f9:s f10:s f11:s f12:s f13:s f14:s f15:s f16:s f17:s f18:s f19:s f20:s f21:s f22:d",
    "f3>f1 f4>f1 f5>f1 f6>f1 f7>f1 f8>f1 f9>f1 f10>f1 f11>f1 f3>f2 f7>f2 f11>f2 f12>f3 f12>f4 f12>f5 f12>f6 f12>f7 f12>f8 f12>f9 f12>f10 "
    + "f12>f11 f13>f3 f13>f4 f13>f7 f14>f6 f14>f11 f15>f12 f16>f12 f17>f12 f18>f12 f19>f12 f20>f12 f15>f13 f18>f13 f18>f14 f19>f14 "
    + "f21>f15 f21>f16 f21>f17 f21>f18 f21>f19 f21>f20 f22>f21"), 17],
  mixed: [workmapShape("m0:s m1:s m2:s m3:s m4:q m5:s m6:s m7:d m8:s m9:s m10:s m11:s m12:s m13:s m14:s m15:s m16:s m17:s m18:g m19:s",
    "m4>m0 m7>m4 m5>m0 m6>m0 m10>m7 m10^m6 m1~m10 m2~m10 m11>m5 m11>m7 m12>m7 m3~m12 m13>m12 m13>m10 m14>m10 m15>m11 m15>m10 m15>m14 "
    + "m8~m15 m8>m5 m9>m5 m16>m15 m16>m13 m16>m9 m16>m0 m17>m16 m18>m16 m18>m17 m19>m17"), 2],
  trays: [workmapShape("t0:g t1:s t2:s t3:s t4:s t5:s t6:s t7:s t8:s t9:s t10:s t11:s t12:s t13:s t14:s t15:s t16:s t17:s t18:s t19:s t20:s t21:s "
    + "t22:s t23:s t24:s t25:s t26:s t27:s",
    "t3~t1 t4~t1 t5~t2 t18>t1 t6~t18 t7~t18 t8~t18 t19>t1 t19>t2 t9~t19 t20>t2 t22>t18 t22>t19 t10~t22 t11~t22 t12~t22 t13~t22 t23>t19 "
    + "t23>t20 t14~t23 t15~t23 t21~t18 t21>t2 t16~t19 t16~t20 t24~t22 t24>t23 t25>t22 t25>t10 t26>t22 t26>t23 t26>t14 t27>t25 t27>t26 t17~t27"), 6],
  plan: [workmapAside(workmapShape("p0:g p1:s p2:q p3:d p4:s p5:s p6:s p7:s p8:s p9:s p10:s p11:s p12:s p13:s p14:s p15:s p16:d p17:s p18:s",
    "p2>p1 p3>p2 p4>p3 p5~p4 p6~p4 p7>p3 p8>p3 p8^p7 p9~p8 p6!p7 p10>p1 p11>p1 p12>p4 "
    + "p12>p8 p12>p10 p12>p11 p12>p6 p13~p12 p14>p12 p15>p1 p16>p10 p17>p14 p17>p13 p18>p14 p18>p15 p18>p16"), "p7"), 1],
};
// Alternatives as a session records them: three options after one brief, the second supersedes the
// first, the third contradicts the second, one decision reads all three and a cost model the second.
const WORKMAP_ALT = workmapShape("goal:g brief:s a:s b:s c:s compare:d cost:s build:s",
  "a>brief b>brief c>brief b^a c!b compare>a compare>b compare>c cost>b build>compare build>cost goal>build");
// Edges between nodes of one layer beside edges down: three of x, y, z joined in a ring, so one of
// them cannot be between neighbours and runs below the layer, past the edges down from the one between.
const WORKMAP_BESIDE = workmapShape("goal:g r:s x:s y:s z:s p:s q:s",
  "x>r y>r z>r x^y y!z z^x p>x p>y q>y q>z goal>p goal>q");
// A tray of four verifiers whose node and verifiers one card follows: the five edges between the two
// run straight down side by side.
const WORKMAP_COMB = workmapShape("goal:g h:s v1:s v2:s v3:s v4:s t:s u:s",
  "v1~h v2~h v3~h v4~h t>h t>v1 t>v2 t>v3 t>v4 u>t goal>u");
// A tray whose verifiers hold edges of their own (one supersedes another, one contradicts the node they
// check) between two neighbours: the edges round the tray's right edge keep clear of them at every zoom.
const WORKMAP_TRAY = workmapShape("goal:g r:s m:s a:s n:s v1:s v2:s v3:s",
  "m>r a>r n>r v1~a v2~a v3~a v2^v1 v3!a goal>m goal>a goal>n");
// Three goals joined in a ring by edges between them: one runs below the last layer, in the room the
// layout keeps under it.
const WORKMAP_GOALS = workmapShape("g1:g g2:g g3:g s:s t:s", "g1>s g2>s g3>t g1^g2 g2!g3 g3^g1");
// The release map as it stood at revision 217 (ids, kinds and edges): the shape the owner watches, which
// the stability checks grow by one node at a time.
const WORKMAP_LIVE = workmapShape("goal:g triage:s readiness:s decide-fixes:d fixes:s docs-refresh:s promotion:s fix-701:s review-701:s "
  + "workmap-ui:s review-workmap-ui:s v701-contract:s v701-failure:s vui-security:s vui-correctness:s vui-ux:s design-meaning:s "
  + "design-visual:s apply-design:s edge-routing:s v701-4-redaction:s v701-4-regression:s v-edge-routing:s fix-701-5:s edge-routing-2:s "
  + "v701-5-redaction:s v701-5-regression:s v-edge-routing-2:s fix-628:s fix-722:s fix-456:s fix-754:s fix-592-440:s fix-scan-test:s "
  + "docs-delta:s fix-701-6:s sync-setup:s v-fix-456:s edge-routing-3:s v-docs-delta:s v-fix-592-440:s v-fix-628:s v-fix-722:s",
  "fixes>triage fixes>decide-fixes decide-fixes>triage docs-refresh>fixes docs-refresh>readiness promotion>docs-refresh review-701>fix-701 "
  + "docs-refresh>review-701 review-workmap-ui>workmap-ui docs-refresh>review-workmap-ui v701-contract~fix-701 v701-failure~fix-701 "
  + "review-701>v701-contract review-701>v701-failure review-workmap-ui>vui-security review-workmap-ui>vui-correctness review-workmap-ui>vui-ux "
  + "apply-design>design-meaning apply-design>design-visual vui-security~apply-design vui-correctness~apply-design vui-ux~apply-design "
  + "review-workmap-ui>review-701 review-workmap-ui>edge-routing v701-4-redaction~fix-701 v701-4-regression~fix-701 review-701>v701-4-redaction "
  + "review-701>v701-4-regression v-edge-routing~edge-routing review-workmap-ui>v-edge-routing fix-701-5^fix-701 review-701>fix-701-5 "
  + "edge-routing-2^edge-routing review-workmap-ui>edge-routing-2 v701-5-redaction~fix-701-5 v701-5-regression~fix-701-5 "
  + "review-701>v701-5-redaction review-701>v701-5-regression v-edge-routing-2~edge-routing-2 review-workmap-ui>v-edge-routing-2 "
  + "fix-628>decide-fixes fix-722>decide-fixes fix-456>decide-fixes fix-754>decide-fixes fix-592-440>decide-fixes fix-scan-test>decide-fixes "
  + "fixes>fix-628 fixes>fix-722 fixes>fix-456 fixes>fix-754 fixes>fix-592-440 fixes>fix-scan-test docs-refresh>docs-delta "
  + "fix-701-6^fix-701-5 review-701>fix-701-6 v-fix-456~fix-456 fixes>v-fix-456 edge-routing-3^edge-routing-2 review-workmap-ui>edge-routing-3 "
  + "v-docs-delta~docs-delta docs-refresh>v-docs-delta v-fix-592-440~fix-592-440 fixes>v-fix-592-440 v-fix-628~fix-628 fixes>v-fix-628 "
  + "v-fix-722~fix-722 fixes>v-fix-722");
// The second verification's map of attempts (its ids): two chains of three attempts in one layer, an
// edge between two neighbours each way, a docked verifier's edge to the card beside its group, a
// contradiction across the layer, and two nodes set aside (copy-v1 superseded, subject-a refuted).
const WORKMAP_ATTEMPTS = workmapShape("goal:g brief:s audience:s copy-v1:s copy-v2:s copy-v3:s subject-a:s subject-b:s timing:s legal-note:s "
  + "tone-check:s legal-check:s review-copy:s ab-subject:s send-plan:s launch:s launch-rv:s launch-2:s launch-3:s readout:d",
  "copy-v1>brief copy-v2>brief copy-v3>brief copy-v2^copy-v1 copy-v3^copy-v2 subject-a>audience subject-b>audience subject-b!subject-a "
  + "timing>brief timing>audience legal-note>audience legal-note!copy-v1 tone-check~copy-v2 tone-check!copy-v3 legal-check~legal-note "
  + "review-copy>copy-v3 review-copy>tone-check ab-subject>subject-a ab-subject>subject-b send-plan>timing send-plan>copy-v3 launch>review-copy "
  + "launch>ab-subject launch>send-plan launch>legal-note launch>legal-check launch-rv~launch launch-2>ab-subject launch-2>send-plan "
  + "launch-2^launch launch-3>send-plan launch-3>review-copy launch-3^launch-2 readout>launch-3 readout>launch-rv");
WORKMAP_ATTEMPTS.nodes.forEach((item) => { item.status = { "copy-v1": "superseded", "subject-a": "refuted" }[item.id] || "planned"; });
// Docked verifiers whose edges go to the cards beside their group, one on the left and two on the right:
// they leave the pill's side, past the tray's comb on the left, and the two into one card do not cross.
const WORKMAP_PILL = workmapShape("goal:g p:s a:s b:s c:s v1:s v2:s v3:s",
  "a>p b>p c>p v1~b v2~b v3~b v1!a v2^c v3!c goal>a goal>b goal>c");
// Three nodes of the top layer in a ring of edges: the one between two that are not neighbours runs
// over the layer, where nothing enters from above, in the room kept over it.
const WORKMAP_OVER = workmapShape("goal:g x:s y:s z:s p:s q:s", "x^y y!z z^x p>x p>y q>y q>z goal>p goal>q");
// Three goals in a ring, the middle one with nothing entering it: the edge between the other two runs
// over the last layer, past the curves into their tops, which end their bends above it.
const WORKMAP_GOALS_OVER = workmapShape("g1:g g2:g g3:g s:s t:s", "g1>s g3>t g1^g2 g2!g3 g3^g1");
// Three goals in a ring, the middle one with nothing entering it, and the first waiting for three nodes,
// wider together than it is: the edge between the outer two runs over the last layer, and the curve
// from the node that overhangs the middle goal passes over the arch, ending its bend above it.
const WORKMAP_OVER_PAST = workmapShape("g1:g g2:g g3:g s:s u:s v:s w:s t:s", "g1>s g1>u g1>v g1>w g3>t g1^g2 g2!g3 g3^g1");
// Three verifiers docked under one card, one under the other, that all contradict its neighbour: one
// trunk from the top one, a spur from each below (the edges listed bottom pill first).
const WORKMAP_PILLS_SIDE = workmapShape("goal:g p:s a:s b:s v1:s v2:s v3:s", "a>p b>p v1~b v2~b v3~b v3!a v1!a v2!a goal>a goal>b");
// Where a trunk of pills could cross another line, each pill keeps a line of its own: two pills that
// contradict the neighbour with one between them that supersedes it; two side by side, one of them with
// a second edge side to side (to the other neighbour); a card and its pill with the same edge to the
// neighbour; and two whose tray holds an edge of its own.
const WORKMAP_PILLS_APART = workmapShape("goal:g p:s a:s b:s c:s d:s e:s v1:s v2:s v3:s w1:s w2:s x1:s y1:s",
  "a>p b>p c>p d>p e>p v1~b v2~b v3~b w1~c w2~c x1~d y1~e v1!a v2^a v3!a w1!b w2!b w2!d d!c x1!c e!d y1!d "
  + "goal>a goal>b goal>c goal>d goal>e");
const WORKMAP_PILLS_TRAYED = workmapShape("goal:g p:s a:s b:s v1:s v2:s v3:s", "a>p b>p v1~b v2~b v3~b v3^v2 v1!a v2!a goal>a goal>b");
// Two neighbours with verifiers docked under them: the upper pill of the first contradicts a pill of the
// second, the lower one the second's card, so the two lines cross once between them, as the order counts.
const WORKMAP_PILL_CROSS = workmapShape("goal:g p:s A:s B:s a1:s a2:s b1:s", "A>p B>p a1~A a2~A b1~B a1!b1 a2!B goal>A goal>B");
// A review card that takes five edges from a tray (a node and its four verifiers) that is not above it:
// one trunk, one arrowhead.
const WORKMAP_FAR = workmapShape("goal:g a:s b:s c:s d:s h:s v1:s v2:s v3:s v4:s x:s y:s z:s r:s s:s",
  "h>a v1~h v2~h v3~h v4~h x>b y>c z>d r>h r>v1 r>v2 r>v3 r>v4 r>x r>y r>z s>a goal>r goal>s");
// The second verification's release map of thirty-six nodes: three attempts at a fix with their verifiers,
// a design applied and verified, three attempts at routing, a review board and the release after them.
const WORKMAP_RELEASE36 = workmapShape("goal:g triage:s readiness:s decide-fixes:d fixes:s fix-sync:s vs-contract:s vs-failure:s vs-redaction:s "
  + "vs-regression:s fix-sync-2:s vs2-redaction:s vs2-regression:s fix-sync-3:s vs3-redaction:s "
  + "vs3-regression:s review-sync:s board:s design-meaning:s design-visual:s apply-design:s vb-security:s "
  + "vb-correctness:s vb-ux:s routing:s v-routing:s routing-2:s v-routing-2:s routing-3:s v-routing-3:s "
  + "review-board:s perf-budget:s v-perf:s changelog:s docs-refresh:s promotion:s",
  "decide-fixes>triage fixes>triage fixes>decide-fixes vs-contract~fix-sync vs-failure~fix-sync "
  + "vs-redaction~fix-sync vs-regression~fix-sync fix-sync-2^fix-sync vs2-redaction~fix-sync-2 "
  + "vs2-regression~fix-sync-2 fix-sync-3^fix-sync-2 vs3-redaction~fix-sync-3 vs3-regression~fix-sync-3 "
  + "review-sync>fix-sync review-sync>vs-contract review-sync>vs-failure review-sync>vs-redaction "
  + "review-sync>vs-regression review-sync>fix-sync-2 review-sync>vs2-redaction review-sync>vs2-regression "
  + "review-sync>fix-sync-3 review-sync>vs3-redaction review-sync>vs3-regression apply-design>design-meaning "
  + "apply-design>design-visual vb-security~apply-design vb-correctness~apply-design vb-ux~apply-design "
  + "v-routing~routing routing-2^routing v-routing-2~routing-2 routing-3^routing-2 v-routing-3~routing-3 "
  + "review-board>board review-board>vb-security review-board>vb-correctness review-board>vb-ux "
  + "review-board>review-sync review-board>routing review-board>v-routing review-board>routing-2 "
  + "review-board>v-routing-2 review-board>routing-3 review-board>v-routing-3 v-perf~perf-budget "
  + "changelog>fixes changelog>review-board changelog>perf-budget docs-refresh>fixes docs-refresh>readiness "
  + "docs-refresh>review-sync docs-refresh>review-board promotion>docs-refresh promotion>changelog");
// A tall map: twelve rounds of a fan out and back in, every gap wanting to bend far.
const WORKMAP_TALL = (() => {
  const nodes = ["goal:g"], edges = [];
  for (let k = 0; k < 12; k++) {
    for (let i = 0; i < 4; i++) {
      nodes.push(`n${k}x${i}:s`);
      if (k) for (const j of [i, (i + 1) % 4, (i + 3) % 4]) edges.push(`n${k}x${i}>n${k - 1}x${j}`);
    }
  }
  for (let i = 0; i < 4; i++) edges.push(`goal>n11x${i}`);
  return workmapShape(nodes.join(" "), edges.join(" "));
})();

if (scenario === "workmap_routes") {
  const out = { release: workmapRouteChecks(RELEASE_SHAPE), release_100: workmapRouteChecks(RELEASE_SHAPE, 1, () => 72),
                release_wide: workmapRouteChecks(RELEASE_SHAPE, 1.25, undefined, { tight: false }),
                fixture: workmapRouteChecks({ nodes: workmapNodes(), edges: WORKMAP_EDGES }) };
  for (const n of [20, 40, 60]) out[`synth_${n}`] = workmapRouteChecks(workmapSynth(n, n));
  // Same-layer edges at every zoom from 50 to 160 %, and a tray of four verifiers feeding one card.
  for (const scale of [0.5, 0.8, 1, 1.25, 1.6]) {
    out[`alt_${scale * 100}`] = workmapRouteChecks(WORKMAP_ALT, scale);
    out[`beside_${scale * 100}`] = workmapRouteChecks(WORKMAP_BESIDE, scale);
    out[`tray_${scale * 100}`] = workmapRouteChecks(WORKMAP_TRAY, scale, () => 72);
    out[`goals_${scale * 100}`] = workmapRouteChecks(WORKMAP_GOALS, scale, () => 72);
  }
  // A dip from a to b past m beside an edge from a that runs on past b, laid out by hand: the dip leaves
  // a's foot at the end facing b, past that edge, and the curves of the gap bend below the dip, so the
  // edge from a runs under it; the two crossings are the dip's over the edge down from m and that edge's
  // with the one from a, as the order counts them.
  const card = (id, x) => ({ id, lane: false, verifiers: [], x, w: 232 });
  const dipLayout = { layers: [[card("a", 0), card("m", 252), card("b", 504)], [card("d", 252), card("c", 760)]],
    layer: { a: 0, m: 0, b: 0, d: 1, c: 1 }, docked: {}, via: {}, derived: [], crossings: 2, gaps: [0, 56], tight: [0, 56], heads: [0, 2],
    width: 992, foot: 0, beside: { "a|b|supersedes": "dip" } };
  const dipEdges = [{ key: "a|b|supersedes", type: "supersedes", start: "a", end: "b", via: [] },
                    { key: "c|a|depends_on", type: "depends_on", start: "a", end: "c", via: [] },
                    { key: "d|m|depends_on", type: "depends_on", start: "m", end: "d", via: [] }];
  out.dip_under = [0.5, 1, 1.6].map((scale) => {
    const routes = context.workmapRoutes(dipEdges, dipLayout, workmapGeometry(dipLayout, scale, () => 72).geo);
    const points = routes.map((route) => workmapSample(route.steps));
    let drawn = 0;
    for (let i = 0; i < routes.length; i++) for (let j = i + 1; j < routes.length; j++) drawn += workmapCrossings(points[i], points[j]);
    return drawn;
  });
  out.comb = workmapRouteChecks(WORKMAP_COMB, 1.25, () => 72, { between: ["h", "t"] });
  out.comb_wide = workmapRouteChecks(WORKMAP_COMB, 1, () => 72, { tight: false, between: ["h", "t"] });
  for (const scale of [0.5, 0.8, 1, 1.25, 1.6]) {
    out[`attempts_${scale * 100}`] = workmapRouteChecks(WORKMAP_ATTEMPTS, scale);
    out[`pill_${scale * 100}`] = workmapRouteChecks(WORKMAP_PILL, scale, () => 72);
    out[`over_${scale * 100}`] = workmapRouteChecks(WORKMAP_OVER, scale, () => 72);
    out[`far_${scale * 100}`] = workmapRouteChecks(WORKMAP_FAR, scale, () => 72, { between: ["h", "r"] });
    out[`goals_over_${scale * 100}`] = workmapRouteChecks(WORKMAP_GOALS_OVER, scale, () => 72);
    out[`over_past_${scale * 100}`] = workmapRouteChecks(WORKMAP_OVER_PAST, scale, () => 72);
    out[`pills_side_${scale * 100}`] = workmapRouteChecks(WORKMAP_PILLS_SIDE, scale, () => 72);
    out[`pills_apart_${scale * 100}`] = workmapRouteChecks(WORKMAP_PILLS_APART, scale, () => 72);
    out[`pills_trayed_${scale * 100}`] = workmapRouteChecks(WORKMAP_PILLS_TRAYED, scale, () => 72);
    out[`pill_cross_${scale * 100}`] = workmapRouteChecks(WORKMAP_PILL_CROSS, scale, () => 72);
  }
  // Every map at 50 % with every gap at its least: the straight ends and the least bend still hold.
  for (const [name, shape, height] of [["release", RELEASE_SHAPE], ["fixture", { nodes: workmapNodes(), edges: WORKMAP_EDGES }],
    ["synth_40", workmapSynth(40, 40)], ["synth_60", workmapSynth(60, 60)], ["beside", WORKMAP_BESIDE], ["tray", WORKMAP_TRAY, () => 72],
    ["goals", WORKMAP_GOALS, () => 72], ["attempts", WORKMAP_ATTEMPTS], ["pill", WORKMAP_PILL, () => 72], ["over", WORKMAP_OVER, () => 72],
    ["live", WORKMAP_LIVE], ["tall", WORKMAP_TALL, () => 72], ["goals_over", WORKMAP_GOALS_OVER, () => 72],
    ["over_past", WORKMAP_OVER_PAST, () => 72], ["pills_side", WORKMAP_PILLS_SIDE, () => 72], ["pills_apart", WORKMAP_PILLS_APART, () => 72],
    ["pills_trayed", WORKMAP_PILLS_TRAYED, () => 72], ["pill_cross", WORKMAP_PILL_CROSS, () => 72]]) {
    out[`${name}_least`] = workmapRouteChecks(shape, 0.5, height, { tight: "least" });
  }
  // Below 50 %, in the overview, at 20 and 30 % (`_20`, `_30`): the reviewers' and the live release map,
  // the harness's own map, the synthetic map of 60 nodes and every map routed at each zoom above.
  for (const scale of [0.2, 0.3]) {
    for (const [name, shape, height] of [["release", RELEASE_SHAPE], ["live", WORKMAP_LIVE],
      ["fixture", { nodes: workmapNodes(), edges: WORKMAP_EDGES }], ["synth_60", workmapSynth(60, 60)], ["alt", WORKMAP_ALT],
      ["beside", WORKMAP_BESIDE], ["tray", WORKMAP_TRAY, () => 72], ["goals", WORKMAP_GOALS, () => 72], ["attempts", WORKMAP_ATTEMPTS],
      ["pill", WORKMAP_PILL, () => 72], ["over", WORKMAP_OVER, () => 72], ["far", WORKMAP_FAR, () => 72],
      ["goals_over", WORKMAP_GOALS_OVER, () => 72], ["over_past", WORKMAP_OVER_PAST, () => 72], ["pills_side", WORKMAP_PILLS_SIDE, () => 72],
      ["pills_apart", WORKMAP_PILLS_APART, () => 72], ["pills_trayed", WORKMAP_PILLS_TRAYED, () => 72],
      ["pill_cross", WORKMAP_PILL_CROSS, () => 72]]) {
      out[`${name}_${Math.round(scale * 100)}`] = workmapRouteChecks(shape, scale, height);
    }
  }
  // The trunks into the review card: h is settled and its verifiers are not, so the head of the trunk
  // from its tray is hollow; with the first layer settled too, the critical path runs through a
  // verifier's edge, not the trunk's first, and the trunk is drawn on it.
  const farNodes = WORKMAP_FAR.nodes.map((item) => ({ status: "planned", level: "V0", needs: "V2", risk: "routine", ready: false,
    attention: false, settled: false, ...item,
    ...(["h", "a", "b", "c", "d"].includes(item.id) ? { status: "validated", level: "V2", settled: true } : {}) }));
  const far = context.workmapLayers(farNodes, WORKMAP_FAR.edges);
  const farList = context.workmapEdgeList(context.workmapView({ nodes: farNodes, edges: WORKMAP_FAR.edges, closed: false, verdicts: [] }, far));
  out.trunks = farList.filter((edge) => edge.end === "r").map((edge) => ({ start: edge.start, starts: edge.starts, keys: edge.keys.length,
    marker: edge.marker, path: edge.path }));
  // One node added to a map, laid out from the layout before it, against the same map opened afresh: rows
  // other than the new node's whose order changed, the largest move of a card by places, how many cards
  // left the longest run that keeps their order in each row, the share of pairs of cards in a row that
  // swapped (1 turned round), and the crossings.
  const grow = (shape, added, edges) => {
    const base = shape.nodes.map((item) => ({ status: "planned", ...item })), before = context.workmapLayers(base, shape.edges);
    const nodes = [...base, ...added.map((id) => ({ id, kind: "stage", title: id, status: "planned" }))];
    const after = context.workmapLayers(nodes, [...shape.edges, ...edges], before), fresh = context.workmapLayers(nodes, [...shape.edges, ...edges]);
    const rows = (layout) => layout.layers.map((entries) => entries.filter((entry) => !entry.lane).map((entry) => entry.id));
    const at = new Map();
    rows(after).forEach((row, k) => row.forEach((id, i) => at.set(id, [k, i])));
    let reordered = 0, slot = 0, moved = 0, swapped = 0, pairs = 0;
    rows(before).forEach((row, k) => {
      const kept = row.filter((id) => at.has(id) && at.get(id)[0] === k), now = rows(after)[k].filter((id) => kept.includes(id));
      if (now.join() !== kept.join() && !added.some((id) => rows(after)[k].includes(id))) reordered += 1;
      row.forEach((id, i) => { if (at.has(id) && at.get(id)[0] === k) slot = Math.max(slot, Math.abs(at.get(id)[1] - i)); });
      const places = kept.map((id) => at.get(id)[1]), tails = [];
      for (const place of places) {
        let lo = 0, hi = tails.length;
        while (lo < hi) { const mid = (lo + hi) >> 1; if (tails[mid] < place) lo = mid + 1; else hi = mid; }
        tails[lo] = place;
      }
      moved += places.length - tails.length;
      for (let i = 0; i < places.length; i++) for (let j = i + 1; j < places.length; j++) { pairs += 1; swapped += places[i] > places[j] ? 1 : 0; }
    });
    return { reordered, slot, moved, turned: Math.round(swapped / (pairs || 1) * 100) / 100, crossings: after.crossings, fresh: fresh.crossings };
  };
  // A further attempt after a node: it supersedes the node and the node's dependants wait for it too.
  const attempt = (shape, id, older) => [[id], [{ from: id, to: older, type: "supersedes" },
    ...shape.edges.filter((edge) => edge.to === older && edge.type === "depends_on").map((edge) => ({ from: edge.from, to: id, type: "depends_on" }))]];
  out.grow = {
    attempt: grow(WORKMAP_LIVE, ["fix-701-7"], [{ from: "fix-701-7", to: "fix-701-6", type: "supersedes" }, { from: "review-701", to: "fix-701-7", type: "depends_on" }]),
    verified: grow(WORKMAP_LIVE, ["fix-701-7", "v701-7-a", "v701-7-b"], [{ from: "fix-701-7", to: "fix-701-6", type: "supersedes" },
      { from: "review-701", to: "fix-701-7", type: "depends_on" }, { from: "v701-7-a", to: "fix-701-7", type: "verifies" },
      { from: "review-701", to: "v701-7-a", type: "depends_on" }, { from: "v701-7-b", to: "fix-701-7", type: "verifies" },
      { from: "review-701", to: "v701-7-b", type: "depends_on" }]),
    verifier: grow(WORKMAP_LIVE, ["v701-6-a"], [{ from: "v701-6-a", to: "fix-701-6", type: "verifies" }, { from: "review-701", to: "v701-6-a", type: "depends_on" }]),
    routing: grow(WORKMAP_LIVE, ["edge-routing-4"], [{ from: "edge-routing-4", to: "edge-routing-3", type: "supersedes" },
      { from: "review-workmap-ui", to: "edge-routing-4", type: "depends_on" }]),
    stage: grow(WORKMAP_LIVE, ["release-notes"], [{ from: "release-notes", to: "docs-refresh", type: "depends_on" }]),
    // Cases each step of the search from the previous places decides: the sweeps from there and the move
    // count among equal crossings (a further decision), the new node guessed beside the node it supersedes
    // (a further audit), sweeps as well as sifting (a verifier of the first card), the side kept (a
    // verifier of a node set aside), the way round that moves fewer (a further launch) and settling toward
    // the previous places (a further review).
    decision: grow(WORKMAP_LIVE, ...attempt(WORKMAP_LIVE, "zz-decide", "decide-fixes")),
    audit: grow(WORKMAP_LIVE, ...attempt(WORKMAP_LIVE, "zz-readiness", "readiness")),
    triage: grow(WORKMAP_LIVE, ["zz-check"], [{ from: "zz-check", to: "triage", type: "verifies" }]),
    aside: grow(WORKMAP_ATTEMPTS, ["zz-check"], [{ from: "zz-check", to: "subject-a", type: "verifies" }]),
    launch: grow(WORKMAP_ATTEMPTS, ...attempt(WORKMAP_ATTEMPTS, "zz-launch", "launch")),
    review: grow(WORKMAP_ATTEMPTS, ...attempt(WORKMAP_ATTEMPTS, "zz-review", "review-copy")),
    // An order from another first order counts only where it moves no more cards: it takes the fewer
    // crossings after a further launch, and not the one that would move six cards for one crossing less
    // after a verifier of the #701 review.
    launch3: grow(WORKMAP_ATTEMPTS, ...attempt(WORKMAP_ATTEMPTS, "zz-launch", "launch-3")),
    review701: grow(WORKMAP_LIVE, ["zz-check"], [{ from: "zz-check", to: "review-701", type: "verifies" }]),
    design: grow(WORKMAP_RELEASE36, ...attempt(WORKMAP_RELEASE36, "zz-added", "apply-design")),
    readiness: grow(WORKMAP_RELEASE36, ...attempt(WORKMAP_RELEASE36, "zz-added", "readiness")),
  };
  // The order on the verification's maps, and the height budget on a tall one: the gaps within it, and
  // the height drawn at 50, 100 and 160 % against the layout before (28 px a gap, scaled).
  out.orders = Object.fromEntries(Object.entries(WORKMAP_ORDERS).map(([name, [shape, fewest]]) => {
    const laid = context.workmapLayers(shape.nodes, shape.edges), boxes = laid.layers.flat().filter((entry) => !entry.lane);
    return [name, { crossings: laid.crossings, fewest,
                    lean: Math.round(boxes.reduce((sum, entry) => sum + entry.x + entry.w / 2 - laid.width / 2, 0) / boxes.length * 10) / 10 }];
  }));
  const tall = context.workmapLayers(WORKMAP_TALL.nodes, WORKMAP_TALL.edges);
  out.tall = { layers: tall.layers.length, tight: tall.tight.slice(1).reduce((sum, gap) => sum + gap, 0),
               least: tall.least.slice(1).reduce((sum, gap) => sum + gap, 0),
               wanted: tall.gaps.slice(1).reduce((sum, gap) => sum + gap, 0),
               budget: vm.runInContext("WM_GEOM.gap.budget", context) * (tall.layers.length - 1),
               drawn: [0.5, 1, 1.6].map((scale) => [workmapGeometry(tall, scale, () => 72).height,
                                                   12 + 12 + tall.layers.length * 72 * scale + (tall.layers.length - 1) * 28 * scale]) };
  // The same structure, any statuses but set aside: the layout reads ids, kinds, which nodes are set aside
  // and edges only. A node set aside sends no derived connector to the goal, and changes the structure.
  const aside = (item) => ["refuted", "superseded"].includes(item.status);
  const restless = workmapNodes().map((item, i) => (aside(item) ? item
    : { ...item, status: ["prepared", "validated", "needs_attention"][i % 3], settled: i % 2 === 0 }));
  out.stable = JSON.stringify(context.workmapLayers(workmapNodes(), WORKMAP_EDGES)) === JSON.stringify(context.workmapLayers(restless, WORKMAP_EDGES));
  const awake = workmapNodes().map((item) => (aside(item) ? { ...item, status: "planned" } : item));
  out.aside = { derived: context.workmapLayers(workmapNodes(), WORKMAP_EDGES).derived.map(([id]) => id),
                awake: context.workmapLayers(awake, WORKMAP_EDGES).derived.map(([id]) => id),
                structure: vm.runInContext("workmapStructure", context)({ nodes: workmapNodes(), edges: WORKMAP_EDGES })
                  !== vm.runInContext("workmapStructure", context)({ nodes: awake, edges: WORKMAP_EDGES }) };
  // A verifier with an input besides the node it checks is a card of its own; one with none docks.
  const extra = context.workmapLayers(["a", "b", "v", "w"].map((id) => ({ id, kind: "stage" })),
    [{ from: "b", to: "a", type: "depends_on" }, { from: "v", to: "b", type: "verifies" }, { from: "v", to: "a", type: "depends_on" },
     { from: "w", to: "b", type: "verifies" }]);
  out.docking = { docked: extra.docked, layers: extra.layers.map((entries) => entries.filter((entry) => !entry.lane).map((entry) => entry.id)) };
  // Edges that climb, that join two nodes of one layer, and that join two pills of one tray.
  const odd = { nodes: ["a", "b", "c", "d", "e", "v1", "v2"].map((id) => ({ id, kind: "stage", title: id })), edges: [
    { from: "b", to: "a", type: "depends_on" }, { from: "c", to: "b", type: "depends_on" }, { from: "d", to: "a", type: "depends_on" },
    { from: "e", to: "a", type: "depends_on" }, { from: "a", to: "c", type: "contradicts" }, { from: "e", to: "d", type: "supersedes" },
    { from: "v1", to: "b", type: "verifies" }, { from: "v2", to: "b", type: "verifies" }, { from: "v2", to: "v1", type: "supersedes" }] };
  out.odd = workmapRouteChecks(odd);
  // The largest map the page draws, for the time its layout takes.
  const large = workmapSynth(400, 400), started = performance.now();
  const laid = context.workmapLayers(large.nodes, large.edges);
  out.large = { ms: Math.round(performance.now() - started), drawn: !laid.omitted, nodes: large.nodes.length };
  await finish(out);
}

if (scenario === "workmap_layout") {
  const nodes = workmapNodes(), out = {};
  const layout = context.workmapLayers(nodes, WORKMAP_EDGES);
  const ids = (entries) => entries.filter((entry) => !entry.lane).map((entry) => entry.id).sort();
  out.layers = layout.layers.map(ids);
  out.lanes = layout.layers.map((entries) => entries.filter((entry) => entry.lane).length);
  out.lane_ids = [...new Set(layout.layers.flat().filter((entry) => entry.lane).map((entry) => entry.id.replace(/\d+$/, "")))];
  out.trays = Object.fromEntries(layout.layers.flat().filter((entry) => !entry.lane && entry.verifiers.length)
    .map((entry) => [entry.id, entry.verifiers]));
  out.docked = layout.docked;
  out.via = Object.fromEntries(Object.entries(layout.via).map(([key, lanes]) => [key, lanes.length]));
  out.derived = layout.derived;
  out.crossings = layout.crossings;
  // A verifier that also follows a node in its target's layer stays a card of its own, a layer lower.
  const own = context.workmapLayers([{ id: "a", kind: "stage" }, { id: "b", kind: "stage" }, { id: "v", kind: "stage" }],
    [{ from: "v", to: "a", type: "verifies" }, { from: "v", to: "b", type: "depends_on" }]);
  out.own = { layers: own.layers.map(ids), docked: own.docked };
  const cycle = context.workmapLayers([{ id: "p", kind: "stage" }, { id: "r", kind: "stage" }],
    [{ from: "p", to: "r", type: "depends_on" }, { from: "r", to: "p", type: "depends_on" }]);
  out.cycle = cycle.layers.map(ids);
  out.empty = context.workmapLayers([], []);
  // A node whose id looks like a lane is a node: lanes have ids no node can have.
  const lookalike = context.workmapLayers(["wm-lane-0", "a", "b", "c"].map((id) => ({ id, kind: "stage" })),
    [{ from: "c", to: "b", type: "depends_on" }, { from: "b", to: "a", type: "depends_on" }, { from: "c", to: "wm-lane-0", type: "depends_on" }]);
  out.lookalike = { layers: lookalike.layers.map(ids), lanes: lookalike.layers.flat().filter((entry) => entry.lane).map((entry) => entry.id) };
  // A node may be named after a property every plain object has: the layout's lookups find nodes only.
  const named = context.workmapLayers(["constructor", "a"].map((id) => ({ id, kind: "stage" })),
    [{ from: "constructor", to: "a", type: "depends_on" }]);
  out.named = { docked: "constructor" in named.docked, layer: Object.keys(named.layer).sort(), inherited: "toString" in named.layer };
  // A map too large to draw is not laid out; the page says so and keeps the summary.
  const many = Array.from({ length: 401 }, (_, index) => ({ id: `n${index}`, kind: "stage" }));
  out.omitted = context.workmapLayers(many, []).omitted;
  const data = { nodes, edges: WORKMAP_EDGES, closed: false, verdicts: WORKMAP_VERDICTS };
  const view = context.workmapView(data, layout), index = view.index;
  out.categories = Object.fromEntries(view.categories);
  out.counts = view.counts;
  out.who = Object.fromEntries(view.who);
  out.reasons = Object.fromEntries(["decide", "fix", "audit"].map((id) => [id, context.workmapReason(index.byId.get(id), view)]));
  out.brief = context.workmapReason(index.byId.get("fix"), view, true);
  out.chain = { length: view.chain.length, band: [...view.chain.band], frontier: view.chain.frontier,
                edges: [...view.chain.edges].sort() };
  // Verdicts: the store's own, on the result the target holds now; nothing derived from findings.
  const fix = index.byId.get("fix");
  const verifier = (status, findings, pin) => ({ id: "v", status, findings, inputs: pin ? { fix: pin } : {} });
  const recorded = (verdict, sha) => new Map([["v\nfix", { verifier: "v", target: "fix", verdict, result_sha256: sha }]]);
  out.verdicts = [
    [verifier("prepared", null, WORKMAP_FIX)], [verifier("planned", null)],
    [verifier("validated", {}, WORKMAP_FIX), recorded("clean", WORKMAP_FIX)],
    [verifier("validated", { high: 1 }, WORKMAP_FIX), recorded("found", WORKMAP_FIX)],
    [verifier("validated", { high: 1 }, "0".repeat(64)), recorded("found", "0".repeat(64))],  // judged an older result
    [verifier("validated", {}, "0".repeat(64))],  // given an older result, no verdict
    [verifier("validated", {}, WORKMAP_FIX)],  // the store recorded none (the target was not a verdict target)
    [verifier("validated", { critical: 2 })],  // no pin: no verdict, whatever its findings
    [verifier("refuted", {})],
    [verifier("prepared", null, "0".repeat(64))],  // running on an older result: no verdict on this one is coming
  ].map(([item, map]) => context.workmapVerdict(item, fix, map || new Map()));
  // Who acts while a verifier runs on an older result, is only ready, or checks a disputed node.
  const scene = (target, verifier) => {
    const pair = { nodes: [target, verifier], edges: [{ from: verifier.id, to: target.id, type: "verifies" }], closed: false };
    const sceneView = context.workmapView(pair, context.workmapLayers(pair.nodes, pair.edges));
    return [sceneView.who.get(target.id), context.workmapReason(target, sceneView)];
  };
  const t = { ...nodes[3], id: "t", ready: false }, running = { ...nodes[4], id: "w", inputs: { t: WORKMAP_FIX } };
  out.scenes = {
    checking: scene(t, running),
    older_pin: scene(t, { ...running, inputs: { t: "0".repeat(64) } }),
    ready: scene(t, { ...running, status: "planned", ready: true, inputs: {} }),
    disputed: scene({ ...t, status: "disputed", level: "V2" }, running),
    closed: context.workmapView({ ...data, closed: true }, layout).who.size,
  };
  // A node done outside the map: settled, and raised to critical afterwards without the owner's V4.
  const alone = (item) => context.workmapView({ nodes: [item], edges: [], closed: false }, context.workmapLayers([item], []));
  const doneNode = { ...t, status: "done", level: "V0", needs: "V2", risk: "routine", reason: "Merged by hand",
    ref: "IEZhu/Agents#912", settled: true, attention: false, result_sha256: null, result_status: null, inputs: {},
    since: null };
  const doneBelow = { ...doneNode, risk: "critical", needs: "V3", settled: false, attention: true };
  // Needing V3 for the complexity it was once prepared with, not for its risk.
  const doneHigh = { ...doneNode, complexity: "high", needs: "V3", settled: false, attention: true };
  out.done = { state: context.workmapStateSentence(alone(doneNode), doneNode),
    // No verifier checks a done node: a planned one, never ready, or one running on an older result changes
    // neither who acts nor why.
    verifiers: [{ ...running, status: "planned", ready: false, inputs: {} }, running].map((verifier) => scene(doneBelow, verifier)),
    high: [alone(doneHigh).who.get("t") || null, context.workmapReason(doneHigh, alone(doneHigh)),
      context.workmapNextSentence(alone(doneHigh), doneHigh)],
    below: context.workmapStateSentence(alone(doneBelow), doneBelow),
    who: alone(doneBelow).who.get("t") || null, next: context.workmapNextSentence(alone(doneBelow), doneBelow),
    reason: context.workmapReason(doneBelow, alone(doneBelow)), word: context.workmapStatusWord(doneNode, { closed: false }),
    category: alone(doneNode).categories.get("t"), settled_who: alone(doneNode).who.get("t") || null,
    // The level note: done settles a node that needs V2 at any level; one that needs V3 only at the owner's V4.
    settles: [doneNode, { ...doneNode, risk: "load_bearing" }, doneBelow,
      { ...doneBelow, level: "V4", settled: true, attention: false },
      { ...doneNode, status: "accepted", level: "V1" }].map((item) => context.workmapSettledBelow(item)) };
  // A node that needs attention: with a result, a critical one, and one without any (five invalid submissions).
  const attention = { ...t, status: "needs_attention", level: "V0", settled: false, attention: true };
  out.attention_next = [{ ...attention, risk: "routine" }, { ...attention, risk: "critical" },
    { ...attention, risk: "routine", result_sha256: null }].map((item) => context.workmapNextSentence(alone(item), item));
  out.words = ["goal", "build", "audit", "old"].map((id) => context.workmapStatusWord(index.byId.get(id), data));
  out.closed_goal = context.workmapStatusWord(index.byId.get("goal"), { closed: true });
  out.closed_prepared = context.workmapStatusWord(index.byId.get("build"), { closed: true });
  out.badges = ["triage", "fix", "build", "audit", "old", "goal"].map((id) => context.workmapLevelBadge(index.byId.get(id)));
  out.level_sentences = [index.byId.get("audit"), { ...index.byId.get("audit"), result_status: "failed" },
    { ...index.byId.get("audit"), result_status: "input_required" }, { ...index.byId.get("audit"), result_status: "completed" },
    index.byId.get("docs"), index.byId.get("fix")].map((item) => context.workmapLevelSentence(item));
  out.invalid = [2, 5, 7].map((count) => context.wmInvalid(count));
  out.ages = [0, 13, 125, 3 * 1440].map((minutes) => context.workmapAge(workmapAgo(minutes)));
  // A running card's age, every minute of two days and every hour up to 999 days: its longest text,
  // which the card's box for it (.wm-age, in ch of a monospaced face) must hold.
  const started = Date.parse("2026-11-27T12:00:00Z"), since = new Date(started).toISOString();
  let longest = "";
  for (let minute = 0; minute <= 999 * 1440; minute += minute < 2 * 1440 ? 1 : 60) {
    const text = context.workmapCardAge(since, started + minute * 60000);
    if (text.length > longest.length) longest = text;
  }
  out.card_ages = { longest, samples: [0, 59, 60, 119, 615, 1439, 1440, 999 * 1440]
    .map((minutes) => context.workmapCardAge(since, started + minutes * 60000)) };
  const noon = Date.parse("2026-11-27T12:00:00Z");
  out.when = ["2026-11-27T09:05:00Z", "2026-11-18T20:40:00Z", "2025-11-18T20:40:00Z"].map((iso) => context.workmapWhen(iso, noon));
  out.links = ["#workmap", "#workmap/task%3A1", "#workmap/ws-1/task%3A1", "#workmap/ws/%E0%A4%A", "#history/x", "#workmapx"]
    .map((hash) => context.workmapLink(hash));
  out.hashes = [context.workmapHash("ws-1", "task:1"), context.workmapHash("", "a/b")];
  out.latest = context.workmapLatest(workmapData("/ui/api/workmap/maps")[1].workspaces);
  await finish(out);
}

if (scenario === "workmap" || scenario === "workmap_signout" || scenario === "workmap_resize") {
  const texts = (element) => [element.textContent, ...(element.children || []).flatMap((child) => (child.nodeType === 3
    ? [child.textContent] : texts(child)))].filter(Boolean);
  const walk = (element, found = [], test = (child) => String(child.className || "").split(" ").includes("wm-node")) => {
    for (const child of element.children || []) {
      if (child.nodeType !== 3 && test(child)) found.push(child);
      if (child.nodeType !== 3) walk(child, found, test);
    }
    return found;
  };
  const cards = () => Object.fromEntries(walk(byId("wm-layers")).map((card) => [card.dataset.id, card]));
  const cardOf = (id) => cards()[id];
  const classed = (element, name) => walk(element, [], (child) => String(child.className || "").split(" ").includes(name));
  const describe = (card) => ({ status: card.dataset.status, cat: card.dataset.cat, pill: card.className.includes("wm-pill"),
    text: texts(card), pressed: card.attrs["aria-pressed"], path: card.dataset.path || null, changed: "changed" in card.dataset,
    who: card.dataset.who || null, verdict: card.dataset.verdict || null,
    discs: classed(card, "wm-disc").map((disc) => disc.dataset.verdict || "status"),
    levels: classed(card, "wm-lv").map((box) => [box.dataset.lv, box.textContent]) });
  const mapRequests = () => requests.filter((path) => path.startsWith("/ui/api/workmap"));
  const slot = (row) => ({ list: row.dataset.list, label: texts(classed(row, "wm-list-label")[0]).join(""),
    chips: classed(row, "wm-jump").map((chip) => texts(chip).join(" ")), titles: classed(row, "wm-jump").map((chip) => chip.title),
    none: classed(row, "wm-list-none").map((none) => none.textContent),
    more: classed(row, "wm-list-more").map((more) => [more.textContent, more.hidden]) });
  // Every fit the page runs: an automatic fit only on a new map or a change of nodes or edges.
  const fits = [];
  const fitWorkmap = context.fitWorkmap;
  context.fitWorkmap = () => { fits.push(vm.runInContext("workmapFitFloor()", context)); return fitWorkmap(); };
  const out = {};
  // The legend's items: their words and their sample lines (path data, marker).
  out.legend = classed(byId("wm-legend"), "wm-lg-item").map((entry) => ({ text: texts(entry).join(" "),
    paths: walk(entry, [], (child) => child.tag === "path").map((path) => [path.attrs.d, path.attrs["marker-end"] || null]) }));
  if (scenario === "workmap_signout") {
    const named = () => [byId("wm-goal").textContent, byId("wm-title").title, documentStub.title];
    out.before = { hidden: byId("workmap-page").classes.has("hidden"), cards: Object.keys(cards()).length,
                   polls: pendingTimers(5000).length, named: named() };
    byId("wm-result-text").textContent = "a result shown before";  // as the dialog holds one it showed
    refuseSignIn = true;  // the session is revoked with automatic sign-in off
    signedIn = false;
    await fireTimers(5000);
    await sleep(50);
    out.after = { hidden: byId("workmap-page").classes.has("hidden"), cards: walk(byId("wm-layers")).length,
                  polls: pendingTimers(5000).length, signin: !byId("signin").classList.contains("hidden"),
                  requests: mapRequests().length, result_text: byId("wm-result-text").textContent, named: named() };
    await fireTimers(5000);
    out.after.requests_later = mapRequests().length;
    await finish(out);
  }
  if (scenario === "workmap_resize") {
    // The panel measures its summaries at the width it is drawn at (wmClamped). Here a summary takes its
    // three lines (60 px) in a panel 360 px wide or more and four (80 px) in a narrower one, and measuring
    // it while the panel is half built moves the panel's scroll to the top, as a browser's layout does.
    const sheet = byId("wm-d"), detail = byId("wm-detail"), create = documentStub.createElement;
    documentStub.createElement = (tag) => {
      const made = create(tag), clamp = () => made.className === "wm-clamp";
      Object.defineProperties(made, {
        clientHeight: { get: () => (clamp() ? 60 : undefined) },
        scrollHeight: { get: () => { if (!clamp()) return undefined; detail.scrollTop = 0; return sheet.clientWidth < 360 ? 80 : 60; } },
      });
      return made;
    };
    const more = () => classed(sheet, "wm-more-text").length;
    const resize = () => { for (const handler of windowHandlers.resize || []) handler({}); };
    await sleep(40);
    sheet.clientWidth = 400;
    fire(cardOf("fix"), "click");
    await sleep(50);
    out.wide = more();
    const drawn = sheet.children[0];
    resize();
    out.kept = sheet.children[0] === drawn;  // the width did not change: the panel is not drawn again
    sheet.clientWidth = 300;
    detail.scrollTop = 120;  // the reader scrolled the panel
    resize();
    out.narrow = more();
    out.scroll = detail.scrollTop;
    sheet.clientWidth = 400;
    resize();
    out.widened = more();
    await finish(out);
  }
  const layers = byId("wm-layers").children;
  await sleep(40);  // the frame that fits and draws
  out.opened = {
    tabs: byId("tabs").children.map((b) => b.attrs["aria-pressed"]), main_hidden: byId("main").classes.has("hidden"),
    page_hidden: byId("workmap-page").classes.has("hidden"), landing_hidden: byId("landing").classes.has("hidden"),
    state: byId("workmap-page").dataset.state, requests: mapRequests(), url: replacedUrls.at(-1)[2],
    goal: byId("wm-goal").textContent, flag: byId("wm-flag").textContent, ids: texts(byId("wm-ids")).join(""),
    progress: texts(byId("wm-progress-text")).join(""), path: texts(byId("wm-path")).join(""), path_title: byId("wm-path").title,
    bar: byId("wm-progress").attrs["aria-label"],
    tiles: byId("wm-tiles").children.map((tile) => [tile.dataset.cat, texts(tile).join("")]),
    slots: byId("wm-lists").children.map(slot),
    pick: [byId("wm-pick-note").textContent, byId("wm-pick-note").hidden, "ring" in byId("wm-map").dataset],
    picker: byId("wm-map").children.map((group) => [group.label, group.children.map((option) => [option.textContent, option.selected])]),
    captions: layers.map((row) => row.attrs["aria-label"]),
    layer_ids: layers.map((row) => row.children.filter((child) => child.dataset && child.dataset.id).map((child) => child.dataset.id).sort()),
    cards: Object.fromEntries(Object.entries(cards()).map(([id, card]) => [id, describe(card)])),
    polls: pendingTimers(5000).length, fits: [...fits],
  };
  // The opening fit runs in the page's first frame, which a slow run reaches only after the wrapper
  // above is installed, or after the record above. Wait until no frame is pending (the page clears
  // wm.frame when the frame starts), then clear the count: the selection below counts only fits of
  // its own (#856).
  for (let waited = 0; vm.runInContext("wm.frame", context) && waited < 2000; waited += 5) await sleep(5);
  fits.length = 0;
  // Pointing at a chip outlines its card; leaving it takes the outline off.
  const chip = classed(byId("wm-lists"), "wm-jump").find((button) => button.dataset.go === "decide");
  fire(chip, "pointerenter");
  out.hover = ["hover" in cardOf("decide").dataset];
  fire(chip, "pointerleave");
  out.hover.push("hover" in cardOf("decide").dataset);
  // The panel puts the ladder first; the full result opens in a dialog, as text.
  fire(cardOf("fix"), "click");
  await sleep(50);
  const sheet = byId("wm-d");
  out.node = { panel: byId("wm-body").dataset.panel, hidden: sheet.hidden, text: texts(sheet),
               sections: classed(sheet, "wm-sec").map((section) => section.children[0].textContent),
               pressed: cardOf("fix").attrs["aria-pressed"], result_requested: mapRequests().some((p) => p.includes("/result?")),
               requests: mapRequests().slice(-1), fits: fits.length };
  const show = walk(sheet, [], (child) => child.tag === "button" && String(child.textContent).startsWith("Show full result"))[0];
  fire(show, "click");
  await sleep(50);
  const dialog = byId("wm-result-dialog"), pre = byId("wm-result-text");
  out.result = { open: dialog.open, text: pre.textContent, html_children: pre.children.length, requested: mapRequests().at(-1),
                 title: byId("wm-result-title").textContent, note: byId("wm-result-note").textContent };
  pre.scrollTop = 900;  // the reader scrolled the result
  // A category tile dims every other category; the same tile again shows all.
  const you = byId("wm-tiles").children.find((tile) => tile.dataset.cat === "you");
  fire(you, "click");
  out.filter = [byId("wm-stage").dataset.filter, you.attrs["aria-pressed"]];
  fire(you, "click");
  out.filter.push(byId("wm-stage").dataset.filter || null);
  // A filter whose category emptied goes with its tile, which was the only control that cleared it.
  vm.runInContext('wm.filter = "ready"; renderWorkmapSummary(wm.view);', context);
  out.filter.push(vm.runInContext("wm.filter", context), byId("wm-stage").dataset.filter || null);
  // The theme: the header's switch overrides the system setting and is remembered in this browser.
  const [auto, , dark] = byId("theme").children;
  fire(dark, "click");
  out.theme = [context.document.documentElement.attrs["data-theme"] || null, storage.get("agents-core.theme"), dark.attrs["aria-pressed"]];
  fire(auto, "click");
  out.theme.push(context.document.documentElement.attrs["data-theme"] || null);
  // Present hides the header and the slots and refits; Whole map may go below the automatic floor.
  fits.length = 0;
  fire(byId("wm-present"), "click");
  await sleep(40);
  out.present = { page: "present" in byId("workmap-page").dataset, root: "data-wm-present" in context.document.documentElement.attrs,
                  pressed: byId("wm-present").attrs["aria-pressed"], fits: [...fits] };
  fire(byId("wm-present"), "click");
  await sleep(40);
  out.present.off = ["present" in byId("workmap-page").dataset, "data-wm-present" in context.document.documentElement.attrs];
  fits.length = 0;
  fire(byId("wm-whole"), "click");
  await sleep(40);
  out.fit = [...fits];
  // A status change repaints in place: no fit, a ring on the changed card, the open result untouched.
  fits.length = 0;
  workmapRevision = 10;
  const before = mapRequests().length;
  await fireTimers(5000);
  await sleep(50);
  out.polled = { requests: mapRequests().slice(before), build: describe(cardOf("build")), fits: [...fits],
                 dialog: [dialog.open, pre.textContent, pre.scrollTop], polls: pendingTimers(5000).length,
                 changed_cleared: pendingTimers(3000).length, ids: texts(byId("wm-ids")).join("") };
  // A node added is a change of structure: the graph is refit and the new card ringed.
  workmapExtra = true;
  await fireTimers(5000);
  await sleep(50);
  out.grown = { fits: [...fits], extra: describe(cardOf("extra")) };
  // A window resize refits as well.
  fits.length = 0;
  for (const handler of windowHandlers.resize || []) handler({});
  await sleep(40);
  out.resized = [...fits];
  // The result kept is named after the one the route served: when a newer one replaced it on the way,
  // the dialog says so, and the next Show full result asks for the new one.
  workmapServedSha = "0".repeat(64);
  vm.runInContext("wm.result = null", context);
  fire(walk(byId("wm-d"), [], (child) => child.tag === "button" && String(child.textContent).startsWith("Show full result"))[0], "click");
  await sleep(50);
  out.stale = { kept: vm.runInContext("wm.result && wm.result.sha256", context), note: byId("wm-result-note").textContent };
  workmapServedSha = null;
  fire(byId("wm-result-close"), "click");  // Escape closes a modal dialog by itself, before the panel
  press("Escape");
  out.escaped = { panel: byId("wm-body").dataset.panel, hidden: byId("wm-d").hidden, pressed: cardOf("fix").attrs["aria-pressed"],
                  dialog: dialog.open };
  // An accepted node names its reason only when it has one: its result needed attention.
  out.accepted_notices = [null, "The failed check is the finding"].map((reason) => {
    context.acceptedReason = reason;
    vm.runInContext('wm.node = "triage"; wm.view.index.byId.get("triage").reason = acceptedReason; renderWorkmapNode();', context);
    return classed(byId("wm-d"), "notice").map((notice) => texts(notice).join(""));
  });
  vm.runInContext("wm.node = null", context);
  fire(byId("tabs").children[0], "click");
  await sleep(50);
  out.left = { page_hidden: byId("workmap-page").classes.has("hidden"), main_hidden: byId("main").classes.has("hidden"),
               polls: pendingTimers(5000).length, url: replacedUrls.at(-1)[2] };
  await finish(out);
}

// workmap_picker: the link opens a map older than the maps its repository lists, with a select that
// behaves as a browser's (browserSelect). The select must still name the open map.
if (scenario === "workmap_picker") {
  await sleep(40);
  const select = byId("wm-map"), button = byId("wm-archive");
  const options = () => select.children.flatMap((child) => (child.tag === "optgroup"
    ? child.children.map((option) => [child.label, option.textContent, option.selected]) : [[null, child.textContent, child.selected]]));
  const archive = () => ({ options: options(), button: [button.textContent, button.attrs["aria-pressed"], button.hidden] });
  const out = { options: options(), value: select.value, url: replacedUrls.at(-1)[2], open: archive() };
  fire(button, "click");
  out.closed = archive();
  select.children[0].children[0].selected = true;  // a closed map from the archive opens, and the list stays what it is
  fire(select, "change");
  await sleep(60);
  out.chosen = { ...archive(), asked: requests.at(-1) };
  fire(button, "click");
  out.back = archive();
  await finish(out);
}

// workmap_retry: a link names a map whose first read fails as a draining daemon answers (503). The page
// shows the error, and the next poll asks for that map again instead of opening the latest one.
if (scenario === "workmap_retry") {
  await sleep(40);
  const mapRequests = () => requests.filter((path) => path.startsWith("/ui/api/workmap"));
  const failed = { state: byId("workmap-page").dataset.state, requests: mapRequests() };
  await fireTimers(5000);
  await sleep(50);
  await finish({ failed, retried: { state: byId("workmap-page").dataset.state, url: replacedUrls.at(-1)[2],
                                    requests: mapRequests().slice(failed.requests.length) } });
}

// workmap_choice: the linked map's first read fails, and the reader follows a link to another map whose
// read is still on its way when the next poll comes: the poll asks for that map again, so the reader's
// choice opens, not the map that failed.
if (scenario === "workmap_choice") {
  await sleep(40);
  const mapReads = () => requests.filter((path) => path.startsWith("/ui/api/workmap/map?"));
  const before = mapReads().length;
  holdMapTask = "task:1";
  context.location.hash = "#workmap/ws-1/task%3A1";
  for (const handler of windowHandlers.hashchange || []) handler({});
  await sleep(20);
  await fireTimers(5000);
  await sleep(20);
  holdMapTask = null;
  for (const release of heldMaps.splice(0)) release();
  await sleep(80);
  await finish({ state: byId("workmap-page").dataset.state, url: replacedUrls.at(-1)[2], reads: mapReads().slice(before) });
}

// workmap_link: a chat's footer names its map by the task id (#1132). The page opens that map, not the open
// one that changed later; a page that is open already changes to the map of the link that is followed, from
// another tab, from under another page and while an earlier link's map is on its way; and an id that no
// repository holds is said to be unknown, beside the list, while no other map opens in its place.
if (scenario === "workmap_link") {
  const page = byId("workmap-page"), select = byId("wm-map");
  const follow = async (hash, wait = 60) => {
    context.location.hash = hash;
    for (const handler of windowHandlers.hashchange || []) handler({});
    await sleep(wait);
  };
  const poll = async (times = 1) => { for (let i = 0; i < times; i++) { await fireTimers(5000); await sleep(40); } };
  const mapReads = () => requests.filter((path) => path.startsWith("/ui/api/workmap/map?")).map((path) => path.split("?")[1]);
  const options = () => select.children.flatMap((child) => (child.tag === "optgroup" ? child.children : [child]))
    .map((option) => [option.textContent, option.selected]);
  const shown = () => ({ state: page.dataset.state, title: byId("wm-goal").textContent,
    on_screen: !page.classes.has("hidden") && byId("landing").classes.has("hidden"),
    tab: documentStub.title, url: replacedUrls.at(-1)[2], select: select.value, list: !byId("wm-pick-row").hidden,
    note: byId("wm-pick-note").textContent });
  await sleep(40);
  const out = { opened: { ...shown(), reads: mapReads() } };
  await follow("#workmap/task%3A1");
  out.followed = shown();
  // A map renamed, then closed, while it is on screen: the select says so as the header does, before the list
  // is read again.
  workmapChanged = { title: "The demo, renamed", revision: 99 };
  await poll();
  out.renamed = { ...shown(), options: options() };
  workmapChanged = { ...workmapChanged, revision: 100, closed: true };
  await poll();
  out.closed = { ...shown(), flag: byId("wm-flag").textContent, options: options() };
  workmapChanged = null;
  // An id no repository holds: the page says so, the list stays, and the polls ask for that map only.
  let before = mapReads().length;
  await follow("#workmap/" + WORKMAP_LATER);
  const first = select.children[0];
  out.unknown = { ...shown(), named: byId("wm-missing-task").textContent, where: byId("wm-missing-where").textContent, options: options(),
                  hint: !byId("wm-missing-list").hidden };
  await poll();
  out.select_kept = select.children[0] === first;  // the reader may have it open: a poll does not rebuild it
  await poll(6);
  out.unknown_later = { ...shown(), reads: [...new Set(mapReads().slice(before))] };
  await openTab("flows");  // the reader looks at another tab: the page still waits for that map
  await openTab("workmap");
  out.unknown_back = { ...shown(), named: byId("wm-missing-task").textContent };
  await follow("#workmap/ws-2/" + WORKMAP_LATER);
  out.unknown_there = { ...shown(), where: byId("wm-missing-where").textContent };
  workmapWritten = true;  // a session writes the map: the page that waits for it opens it
  await poll();
  out.written = shown();
  workmapWritten = false;
  await follow("#workmap/thread-00000000");
  select.children.at(-1).children[0].selected = true;  // the reader picks another repository's map in the list
  fire(select, "change");
  await sleep(60);
  out.picked = shown();
  // The map of the link is the last one shown, but another tab, or another page, is on screen.
  await openTab("flows");
  out.left = shown();
  await follow("#workmap/task%3A2");
  out.from_tab = shown();
  context.showLanding(false);
  await sleep(20);
  out.covered = shown();
  await follow("#workmap/ws-2/task%3A2");
  out.from_landing = shown();
  // Another link's map is on its way when the reader goes back to the one on screen: the last link wins.
  holdMapTask = "task:1";
  await follow("#workmap/task%3A1", 20);
  await follow("#workmap/task%3A2", 20);
  holdMapTask = null;
  for (const release of heldMaps.splice(0)) release();
  await sleep(80);
  out.last_link = shown();
  // A link that names only the task of the map on screen: that map stays, whichever repository holds it.
  before = mapReads().length;
  await follow("#workmap/task%3A2");
  out.same_task = { ...shown(), reads: mapReads().slice(before) };
  // An id cut short in the middle of an escape is refused for its form, never read as a link that names no map.
  before = mapReads().length;
  await follow("#workmap/task%3");
  await poll(3);
  out.garbled = { ...shown(), error: byId("wm-error-text").textContent, reads: mapReads().slice(before) };
  fire(byId("wm-error-retry"), "click");
  await sleep(60);
  out.garbled_retried = mapReads().slice(before);
  // A link that names no map leaves the choice to the page. The map it chose opens once its read succeeds, with
  // the note that says so; one that is refused makes room for the next choice.
  workmapRefused = 503;
  await follow("#workmap");
  workmapRefused = null;
  await poll();
  out.chosen = shown();
  // Try again asks for the page's own choice as such: refused then, it is no map somebody named.
  workmapRefused = 503;
  await follow("#workmap");
  workmapRefused = 404;
  fire(byId("wm-error-retry"), "click");
  await sleep(60);
  out.chosen_retried = shown();
  workmapRefused = null;
  await poll();
  workmapRefused = 404;
  await follow("#workmap");
  out.chosen_gone = shown();
  workmapListed = false;
  await poll();
  out.chosen_next = shown();
  // No repository holds any map: there is no list to offer beside the map that was not found.
  await openTab("flows");
  workmapNone = true;
  await follow("#workmap/" + WORKMAP_LATER);
  out.unknown_alone = { ...shown(), hint: !byId("wm-missing-list").hidden };
  await finish(out);
}

// workmap_races: what was asked for first answers last, and a link is followed in between. An answer and a
// failure of the map the reader left change nothing on the page, a link that names no map leaves the choice to
// the page whatever it waited for before, and signing out leaves no name of a map behind.
if (scenario === "workmap_races") {
  const page = byId("workmap-page"), select = byId("wm-map");
  const go = (hash) => {
    context.location.hash = hash;
    for (const handler of windowHandlers.hashchange || []) handler({});
  };
  const follow = async (hash, wait = 60) => { go(hash); await sleep(wait); };
  const mapReads = () => requests.filter((path) => path.startsWith("/ui/api/workmap/map?")).map((path) => path.split("?")[1]);
  const release = async (held) => { for (const answer of held.splice(0)) answer(); await sleep(60); };
  const shown = () => ({ state: page.dataset.state, title: byId("wm-goal").textContent, note: byId("wm-pick-note").textContent,
    error: byId("wm-error-text").textContent, alert: !byId("wm-alert").hidden, list: !byId("wm-pick-row").hidden,
    hint: !byId("wm-missing-list").hidden, groups: select.children.map((child) => child.label || child.textContent) });
  const within = (root) => (root.children || []).flatMap((child) => [child, ...within(child)]);
  const out = {};
  await sleep(40);
  // A repository that does not hold the map, then the link that asks them all.
  await follow("#workmap/ws-2/task%3A1");
  out.one_repository = shown();
  await follow("#workmap/task%3A1");
  out.every_repository = shown();
  // The poll of the map on screen fails after the reader followed a link to one that is not there, or to another.
  for (const [name, link] of [["missing", "#workmap/" + WORKMAP_LATER], ["another", "#workmap/task%3A2"]]) {
    await follow("#workmap/ws-1/task%3A1");
    holdMapTask = "task:1";
    fireTimers(5000);
    await sleep(20);
    await follow(link);
    workmapRefused = 503;
    await release(heldMaps);
    out["late_failure_" + name] = shown();
    workmapRefused = holdMapTask = null;
  }
  // Its answer comes late as well: the map that is open stays.
  await follow("#workmap/ws-1/task%3A1");
  holdMapTask = "task:1";
  fireTimers(5000);
  await sleep(20);
  await follow("#workmap/task%3A2");
  holdMapTask = null;
  workmapChanged = { title: "The demo, left behind", revision: 20 };
  await release(heldMaps);
  out.late_answer = shown();
  workmapChanged = null;
  // A link to the map on screen is followed while the page still reads the list to choose one: on the page,
  // and on the way to it from another tab.
  for (const from of ["workmap", "flows"]) {
    await openTab(from);
    holdList = true;
    await follow("#workmap", 20);
    await follow("#workmap/task%3A2");
    holdList = false;
    await release(heldLists);
    out["late_choice_from_" + from] = shown();
  }
  // The list cannot be read when the page is to choose: it keeps the map it shows, and says so.
  await follow("#workmap/task%3A2");
  workmapListFails = true;
  await follow("#workmap");
  out.kept_without_list = shown();
  workmapListFails = false;
  // Nor does a poll choose from an older list, when the page shows no map and waits for none.
  workmapRefused = 404;
  await follow("#workmap");
  workmapRefused = null;
  workmapListFails = true;
  await fireTimers(5000);
  await sleep(40);
  out.poll_without_list = shown();
  workmapListFails = false;
  await follow("#workmap/task%3A2");
  // A poll that would read the list comes while the page reads it to choose.
  holdList = true;
  await follow("#workmap", 20);
  vm.runInContext("wm.ticks = 5", context);
  await fireTimers(5000);
  holdList = false;
  await release(heldLists);
  out.chosen_beside_a_poll = shown();
  // A result of the map is open over the page when a link takes the map away.
  byId("wm-result-dialog").showModal();
  await follow("#workmap/" + WORKMAP_LATER);
  out.dialog = byId("wm-result-dialog").open;
  // The same for the record of a node.
  await follow("#workmap/ws-1/task%3A1");
  workmapNodeHeld = [];
  vm.runInContext('selectWorkmapNode("fix", false)', context);
  await sleep(20);
  await follow("#workmap/" + WORKMAP_LATER);
  const held = workmapNodeHeld, asked = held.length;
  workmapNodeHeld = null;
  await release(held);
  out.late_node = { ...shown(), asked };
  // Two polls on their way: the one sent first answers last, with the earlier revision.
  await follow("#workmap/ws-1/task%3A1");
  holdMapTask = "task:1";
  for (let poll = 0; poll < 2; poll++) vm.runInContext("pollWorkmap().catch(workmapFailed)", context);
  await sleep(20);
  holdMapTask = null;
  const [sentFirst, sentLast] = heldMaps.splice(0);
  workmapChanged = { title: "Later", revision: 31 };
  await release([sentLast]);
  workmapChanged = { title: "Early", revision: 30 };
  await release([sentFirst]);
  out.two_polls = shown();
  workmapChanged = null;
  // The sixth poll reads the list first; the reader leaves the page meanwhile, and no map is read behind it.
  holdList = true;
  for (let tick = 0; tick < 6 && !heldLists.length; tick++) { fireTimers(5000); await sleep(30); }
  await openTab("flows");
  const reads = mapReads().length;
  holdList = false;
  await release(heldLists);
  out.read_behind = mapReads().length - reads;
  // Another page lies over the map that is not the latest, and a link that names none comes: the latest opens.
  await openTab("workmap");
  await follow("#workmap/task%3A2");
  context.showLanding(false);
  await sleep(20);
  await follow("#workmap", 120);
  out.latest_from_landing = shown();
  // The same while another map is on its way: it does not open any more.
  holdMapTask = "task:2";
  await follow("#workmap/task%3A2", 20);
  await follow("#workmap");
  holdMapTask = null;
  await release(heldMaps);
  out.latest_over_pending = shown();
  // The repository of the map on screen is gone when the page chooses again: that map goes too, with the word
  // that it could not be refreshed.
  workmapRefused = 404;
  await fireTimers(5000);
  await sleep(20);
  out.before_gone = shown();
  workmapRefused = null;
  workmapNone = true;
  await openTab("flows");
  await follow("#workmap");
  out.gone = { ...shown(), tab: documentStub.title };
  workmapNone = false;
  // A link that names a repository and no map opens none.
  let before = mapReads().length;
  await follow("#workmap/ws-1/");
  out.no_task = { ...shown(), reads: mapReads().slice(before) };
  await follow("#workmap/ws-1/");  // followed once more: a refused link is asked for again
  out.no_task_again = mapReads().slice(before);
  // No map anywhere: the page says so, and no longer waits for the one that was missing.
  await follow("#workmap/" + WORKMAP_LATER);
  workmapNone = true;
  await follow("#workmap");
  before = mapReads().length;
  await fireTimers(5000);
  await sleep(40);
  out.none = { ...shown(), reads: mapReads().slice(before) };
  // Maps that cannot be opened: the list names the repository, in which a linked map may be.
  workmapNone = false;
  workmapUnreadable = true;
  await follow("#workmap/" + WORKMAP_LATER);
  await fireTimers(5000);
  await sleep(40);
  await follow("#workmap");
  out.unreadable = shown();
  // The same after a list that could not be read: the next poll says it.
  workmapListFails = true;
  await follow("#workmap");
  out.no_list = shown().state;
  workmapListFails = false;
  await fireTimers(5000);
  await sleep(40);
  out.list_again = shown().state;
  workmapUnreadable = false;
  await follow("#workmap/" + WORKMAP_LATER);
  await follow("#workmap");
  out.before_sign_out = shown();
  refuseSignIn = true;
  signedIn = false;
  await fireTimers(5000);
  await sleep(50);
  const named = [];  // what still names a map
  const parts = ["wm-map", "wm-ids", "wm-goal", "wm-title", "wm-missing-task", "wm-result-title"].map(byId);
  for (const child of [page, ...parts].flatMap((part) => [part, ...within(part)])) {
    for (const text of [child.textContent, child.title, child.value]) {
      if (/Ship the demo|Other work|task:|thread-0bad/.test(String(text || ""))) named.push(child.id || child.tag);
    }
  }
  out.signed_out = { named, note: byId("wm-pick-note").textContent };
  await finish(out);
}

// workmap_names: a map goes by its title, then its task id, and by the task id alone without a title (#1133):
// in the select, where a long title is cut and whole in the tooltip, in the header, in the browser tab and in
// Present. A title is text wherever it shows, and the browser tab has the page's own name again after the map.
if (scenario === "workmap_names") {
  const select = byId("wm-map"), out = { tab_before: html.match(/<title>([^<]*)<\/title>/)[1], maps: {} };
  await sleep(40);
  const group = () => select.children[0];
  out.options = Object.fromEntries(group().children.map((option) => [JSON.parse(option.value)[1],
    { text: option.textContent, tooltip: option.title, children: option.children.length }]));
  const header = () => ({ title: byId("wm-goal").textContent, children: byId("wm-goal").children.length,
    tooltip: byId("wm-title").title, ids: byId("wm-ids").children.map((child) => child.textContent).join("").split(" · ")[0],
    tab: documentStub.title, select: select.title });
  for (const task of ["task:1", "task:markup", "task:emoji", "task:bare"]) {
    group().children.find((option) => JSON.parse(option.value)[1] === task).selected = true;
    fire(select, "change");
    await sleep(60);
    out.maps[task] = header();
  }
  group().children.find((option) => JSON.parse(option.value)[1] === "task:markup").selected = true;
  fire(select, "change");
  await sleep(60);
  fire(byId("wm-present"), "click");
  await sleep(40);
  out.present = { ...header(), on: "present" in byId("workmap-page").dataset };
  fire(byId("wm-present"), "click");
  await openTab("flows");
  out.left = documentStub.title;
  holdMapTask = "task:markup";  // on the way back the page still holds the map, whose next read is not answered yet
  await openTab("workmap");
  out.returning = documentStub.title;
  holdMapTask = null;
  for (const release of heldMaps.splice(0)) release();
  await sleep(40);
  out.back = documentStub.title;
  out.titles = [WORKMAP_MARKUP, WORKMAP_EMOJI];
  await finish(out);
}

// workmap_present: this tab was presenting before the reload, so the page opens presenting; Escape
// leaves Present and the tab forgets it.
if (scenario === "workmap_present") {
  await sleep(40);
  const state = () => ({ present: "present" in byId("workmap-page").dataset, pressed: byId("wm-present").attrs["aria-pressed"],
    root: "data-wm-present" in context.document.documentElement.attrs, floor: vm.runInContext("workmapFitFloor()", context),
    stored: session.get("agents-core.workmap-present") || null });
  const opened = state();
  press("Escape");
  await sleep(40);
  await finish({ opened, escaped: state() });
}

// workmap_refit: when a repaint refits, read from canvas and world sizes the scenario sets, as a
// browser's layout would give them: a status change refits only a fitted map it left larger than the
// canvas (a card took a second state row), never with the panel open or after a manual zoom; the
// observer that watches the canvas and every card draws the edges again and refits the same way;
// a refresh rewrites only a running card's age, in its own box; Present's floor is the readable zoom
// for the viewport's width, and its own theme switch changes colours without a refit; Whole map on a
// wide map, the overview below 50 %, how far a zoom out goes and the card a zoom keeps in place.
if (scenario === "workmap_refit") {
  await sleep(40);
  const canvas = byId("wm-canvas"), layers = byId("wm-layers"), world = byId("wm-world");
  Object.assign(canvas, { clientWidth: 1600, clientHeight: 800 });
  Object.assign(world, { offsetWidth: 1000, offsetHeight: 600 });
  const nodes = (element, found = []) => {
    for (const child of element.children || []) {
      if (child.nodeType === 3) continue;
      if (String(child.className || "").split(" ").includes("wm-node")) found.push(child);
      nodes(child, found);
    }
    return found;
  };
  const cardOf = (id) => nodes(layers).find((card) => card.dataset.id === id);
  const texts = (element) => [element.textContent, ...(element.children || []).flatMap((child) => (child.nodeType === 3
    ? [child.textContent] : texts(child)))].filter(Boolean);
  const fits = [], draws = [];
  const fitWorkmap = context.fitWorkmap, drawWorkmapEdges = context.drawWorkmapEdges;
  context.fitWorkmap = () => { fits.push(vm.runInContext("workmapFitFloor()", context)); return fitWorkmap(); };
  context.drawWorkmapEdges = () => { draws.push(1); return drawWorkmapEdges(); };
  const out = {};
  // The running card's age has a box of its own; a refresh three hours on rewrites it and nothing else.
  const meta = (id) => texts(cardOf(id)).slice(1, 4);
  out.age = { before: meta("build") };
  vm.runInContext("{ const real = Date.now; Date.now = () => real() + 3 * 3600000; }", context);
  context.refreshWorkmapAges();
  out.age.after = meta("build");
  const poll = async (revision, height) => {
    world.offsetHeight = height;
    workmapRevision = revision;
    fits.length = 0;
    await fireTimers(5000);
    await sleep(50);
    return [...fits];
  };
  out.fits = await poll(10, 600);  // a status change whose repaint still fits
  out.outgrown = await poll(11, 900);  // one that left the map taller than its canvas
  fire(cardOf("fix"), "click");  // the panel keeps the zoom while it is open
  await sleep(50);
  out.panel = await poll(12, 900);
  fits.length = 0;
  press("Escape");
  await sleep(40);
  out.panel_closed = [...fits];
  fire(byId("wm-zoom-in"), "click");  // the viewer's own zoom stands
  await sleep(40);
  out.manual = await poll(13, 1200);
  fire(byId("wm-whole"), "click");
  await sleep(40);
  const observer = resizeObservers[0], banded = [byId("wm-ext-in"), byId("wm-ext-out")];
  out.observed = { canvas: observer.observed.has(canvas), bands: banded.map((band) => observer.observed.has(band)),
                   cards: [...observer.observed].filter((element) => element !== canvas && !banded.includes(element)).length,
                   drawn: nodes(layers).length };
  for (const [name, height] of [["resized", 600], ["resized_outgrown", 900]]) {
    world.offsetHeight = height;
    fits.length = 0;
    draws.length = 0;
    observer.callback([]);
    await sleep(40);
    out[name] = { draws: draws.length, fits: [...fits] };
  }
  world.offsetHeight = 600;
  fits.length = 0;
  fire(byId("wm-present"), "click");
  await sleep(40);
  out.present = { fits: [...fits], stored: session.get("agents-core.workmap-present") || null };
  viewportWidth = 1280;
  fits.length = 0;
  for (const handler of windowHandlers.resize || []) handler({});
  await sleep(40);
  out.present_1280 = [...fits];
  viewportWidth = 1920;
  fits.length = 0;
  const root = context.document.documentElement;
  fire(byId("wm-theme"), "click");
  out.theme = [root.attrs["data-theme"], byId("wm-theme").attrs["aria-pressed"], storage.get("agents-core.theme")];
  fire(byId("wm-theme"), "click");
  out.theme.push(root.attrs["data-theme"], byId("wm-theme").attrs["aria-pressed"]);
  await sleep(40);
  out.theme_fits = [...fits];
  fire(byId("wm-present"), "click");
  await sleep(40);
  out.present_off = session.has("agents-core.workmap-present");
  // A fit takes the largest step at which the map shows whole with the gaps within the height budget
  // (the stage's data-tight), then the gaps the edges want only where the map's height still fits with
  // them at that step: here 600 px at 100 % with the budget's gaps, 700 or 620 with the wanted ones; and
  // a map wider than the canvas at the floor takes them too while its height fits.
  const stage = byId("wm-stage"), zoom = () => vm.runInContext("wm.zoom", context);
  out.gaps = {};
  for (const [name, wanted] of [["tight", 700], ["wanted", 620]]) {
    Object.defineProperty(world, "offsetHeight", { configurable: true, get: () => Math.round(("tight" in stage.dataset ? 600 : wanted) * zoom() / 100) });
    Object.defineProperty(world, "offsetWidth", { configurable: true, get: () => Math.round(1000 * zoom() / 100) });
    context.fitWorkmap();
    out.gaps[name] = [zoom(), "tight" in stage.dataset];
  }
  Object.defineProperty(world, "offsetWidth", { configurable: true, get: () => Math.round(4000 * zoom() / 100) });
  context.fitWorkmap();
  out.gaps.wide = [zoom(), "tight" in stage.dataset];
  // From 50 %, with 200 px of the height not scaling: the estimate lands nine steps low, and the fit
  // climbs on until the next step no longer fits (140 %: 200 + 400 x 1.4 = 760 of 776 px).
  Object.defineProperty(world, "offsetHeight", { configurable: true, get: () => Math.round(200 + 400 * zoom() / 100) });
  Object.defineProperty(world, "offsetWidth", { configurable: true, get: () => Math.round(1000 * zoom() / 100) });
  context.setWorkmapZoom(50);
  context.fitWorkmap();
  out.climb = zoom();
  // The overview: the stage carries data-lod below 50 % and not from 50 % up.
  context.setWorkmapZoom(45);
  out.lod = [stage.dataset.lod || null];
  context.setWorkmapZoom(50);
  out.lod.push(stage.dataset.lod || null);
  // Whole map on a map 5,600 px wide at 100 % (the release map is 5,564) in a 1,896-px canvas, a 1,920-px
  // viewport's: the width decides, 30 % (1,680 px; 35 % would take 1,960 of the 1,864), in the overview.
  // At 12,000 px it stops at its floor, 20 %. Pressed again, it leaves for the automatic fit and its floor.
  // The bands stay hidden while they hold nothing, as they do with no links drawn; one that held
  // something would show.
  let wide = 5600;
  Object.assign(canvas, { clientWidth: 1896, clientHeight: 800 });
  Object.defineProperty(world, "offsetWidth", { configurable: true, get: () => Math.round(wide * zoom() / 100) });
  Object.defineProperty(world, "offsetHeight", { configurable: true, get: () => Math.round(150 + 350 * zoom() / 100) });
  const bands = [byId("wm-ext-in"), byId("wm-ext-out")];
  const whole = () => ({ fits: [...fits], zoom: zoom(), lod: stage.dataset.lod || null, pressed: byId("wm-whole").attrs["aria-pressed"],
                         bands: bands.map((band) => band.hidden) });
  fits.length = 0;
  fire(byId("wm-whole"), "click");
  await sleep(40);
  out.whole = { wide: whole() };
  wide = 12000;
  fits.length = 0;
  for (const handler of windowHandlers.resize || []) handler({});
  await sleep(40);
  out.whole.wider = whole();
  fits.length = 0;
  fire(byId("wm-whole"), "click");
  await sleep(40);
  out.whole.left = whole();
  bands[0].appendChild(element("", "div"));  // what the links will put there
  fire(byId("wm-whole"), "click");
  await sleep(40);
  out.whole.band = whole().bands;
  // Present ends Whole map also where nothing can be fitted, as in a canvas with no width: the button
  // and the bands say so at once. Whole map is pressed again after it.
  canvas.clientWidth = 0;
  fire(byId("wm-present"), "click");
  await sleep(40);
  out.whole.present = { pressed: whole().pressed, bands: whole().bands };
  fire(byId("wm-present"), "click");
  canvas.clientWidth = 1896;
  fire(byId("wm-whole"), "click");
  await sleep(40);
  bands[0].replaceChildren();
  // A zoom out follows the whole map: two steps a click, past 50 % only while the map does not fit, never
  // past the step at which it does and never under 20 %; a map that fits at 50 % stops there. A zoom of
  // the viewer's own never refits, and Whole map no longer reads pressed.
  const zoomOut = (count) => Array.from({ length: count }, () => { fire(byId("wm-zoom-out"), "click"); return zoom(); });
  fits.length = 0;
  wide = 5600;
  context.setWorkmapZoom(100);
  out.zoom_out = { wide: zoomOut(8) };
  wide = 1000;
  context.setWorkmapZoom(100);
  out.zoom_out.small = zoomOut(6);
  wide = 12000;
  context.setWorkmapZoom(50);
  out.zoom_out.wider = zoomOut(4);
  await sleep(40);
  Object.assign(out.zoom_out, { fits: [...fits], pressed: byId("wm-whole").attrs["aria-pressed"], bands: bands.map((band) => band.hidden) });
  // A zoom keeps the card nearest the middle of the canvas where it was on the screen: the canvas's frame
  // at (100, 50), each card where the zoom puts it, with 40 px of its height from the top not scaling.
  const frame = { left: 100, top: 50 }, centre = [frame.left + 500, frame.top + 300];
  Object.assign(canvas, { clientWidth: 1000, clientHeight: 600, scrollLeft: 900, scrollTop: 30 });
  canvas.getBoundingClientRect = () => ({ left: frame.left, top: frame.top, width: canvas.clientWidth, height: canvas.clientHeight });
  const drawn = vm.runInContext("wmCards()", context);
  drawn.forEach((card, i) => {
    card.getBoundingClientRect = () => {
      const k = zoom() / 100, left = frame.left + 16 + 260 * i * k - canvas.scrollLeft, top = frame.top + 40 + 90 * (i % 3) * k - canvas.scrollTop;
      return { left, top, width: 232 * k, height: 56 * k };
    };
  });
  const middleOf = (card) => { const box = card.getBoundingClientRect(); return [box.left + box.width / 2, box.top + box.height / 2]; };
  const off = (card) => Math.hypot(middleOf(card)[0] - centre[0], middleOf(card)[1] - centre[1]);
  context.setWorkmapZoom(100);
  const nearest = drawn.reduce((best, card) => (off(card) < off(best) ? card : best));
  const kept = [[zoom(), ...middleOf(nearest)]];
  for (const button of ["wm-zoom-out", "wm-zoom-in", "wm-zoom-in"]) {
    fire(byId(button), "click");
    kept.push([zoom(), ...middleOf(nearest)]);
  }
  out.anchor = { card: nearest.dataset.id, kept: kept.map((row) => row.map((value) => Math.round(value * 100) / 100)) };
  await finish(out);
}

// decisions*: what the Decisions tab shows and sends, against decisionsAnswer.
if (isDecisions) {
  const texts = (element) => [element.textContent, ...(element.children || []).flatMap((child) => (child.nodeType === 3
    ? [child.textContent] : texts(child)))].filter(Boolean);
  const walk = (element, test, found = []) => {
    for (const child of element.children || []) {
      if (child.nodeType === 3) continue;
      if (test(child)) found.push(child);
      walk(child, test, found);
    }
    return found;
  };
  const classed = (element, name) => walk(element, (child) => String(child.className || "").split(" ").includes(name));
  const tagged = (element, tag) => walk(element, (child) => child.tag === tag);
  const cards = () => classed(byId("dq-body"), "dq-card");
  const cardOf = (id) => cards().find((card) => card.dataset.id === id);
  const button = (element, label) => tagged(element, "button").find((item) => item.textContent === label);
  const posted = () => decisionCalls.filter(([method]) => method === "POST").map(([, path, body, header]) => [path, body, header]);
  const lists = () => decisionCalls.filter(([method, path]) => method === "GET" && path.startsWith("/ui/api/decisions/list"))
    .map(([, path]) => path);
  const describe = (card) => ({
    title: tagged(card, "h4")[0].textContent,
    chips: classed(card, "chip").map((chip) => chip.textContent),
    meta: classed(card, "dq-meta").map((meta) => texts(meta).join("")),
    text: classed(card, "dq-text").map((text) => text.textContent),
    options: classed(card, "dq-option").map((option) => texts(option).join("|")),
    radios: tagged(card, "input").filter((input) => input.type === "radio").map((input) => input.value),
    rec: classed(card, "dq-rec").map((rec) => texts(rec).join("")),
    anchors: tagged(card, "a").map((anchor) => [anchor.textContent, anchor.attrs.href, anchor.attrs.rel, anchor.attrs.target]),
    link_texts: classed(card, "dq-links").flatMap((list) => tagged(list, "li").map((line) => texts(line).join(""))),
    jumps: classed(card, "dq-jump").map((jump) => jump.textContent),
    answer: classed(card, "dq-answer").map((answer) => texts(answer).join("|")),
    quote: tagged(card, "blockquote").map((quote) => quote.textContent),
    buttons: tagged(card, "button").map((item) => item.textContent),
    context_open: classed(card, "dq-context").map((context) => context.open),
    outcomes: classed(card, "dq-outcomes").flatMap((list) => tagged(list, "li").map((line) => texts(line).join(""))),
    note: card.children[card.children.length - 1].textContent,
  });
  const signPanel = () => ({ hidden: Boolean(byId("dq-sign").hidden), text: byId("dq-sign-text").textContent,
    link: byId("dq-sign-link").hidden ? null : [byId("dq-sign-link").textContent, byId("dq-sign-link").attrs.href],
    enroll: !byId("dq-enroll").hidden, origin: !byId("dq-origin-button").hidden,
    warn: byId("dq-sign-warn").hidden ? null : byId("dq-sign-warn").textContent });
  const page = () => ({
    hidden: byId("decisions-page").classes.has("hidden"), main_hidden: byId("main").classes.has("hidden"),
    counts: byId("dq-counts").textContent,
    sections: classed(byId("dq-body"), "dq-section").map((section) => ({
      title: tagged(section, "h3")[0].textContent, open: section.open,
      head: texts(tagged(section, "summary")[0]).slice(1),
      cards: classed(section, "dq-card").map((card) => tagged(card, "h4")[0].textContent) })),
    empty: classed(byId("dq-body"), "dq-empty").map((item) => item.textContent),
    waiting: { hidden: Boolean(byId("dq-waiting").hidden), lines: tagged(byId("dq-waiting-list"), "li").map((line) => texts(line).join("")),
               links: tagged(byId("dq-waiting-list"), "a").map((anchor) => anchor.attrs.href) },
    groups: byId("dq-group").children.map((option) => [option.textContent, option.value]),
    notes: cards().map((card) => card.children[card.children.length - 1].textContent).filter(Boolean),
  });
  const out = {};
  // The content hash of each decision as the listing first sends it: what the page posts back with an action.
  out.hashes = Object.fromEntries([DQ_TIERS, DQ_FREE, DQ_PORT, DQ_DONE, DQ_OTHER, DQ_REVIEWED, DQ_OPENED, DQ_NEWER,
    DQ_KEYS_OPEN, DQ_KEYS_PENDING].map((item) => [item.id, item.content_hash]));
  out.entries = Object.fromEntries([DQ_TIERS, DQ_FREE, DQ_PORT, DQ_DONE, DQ_OTHER, DQ_REVIEWED, DQ_OPENED, DQ_NEWER,
    DQ_KEYS_OPEN, DQ_KEYS_PENDING].map((item) => [item.id, item.entries_hash]));
  const dialogEntries = () => tagged(byId("dq-open-entries"), "li").map((line) => texts(line).join(""));
  await openTab("decisions");
  out.opened = { ...page(), lists: lists(), polls: pendingTimers(15000).length };
  if (scenario === "decisions_empty") await finish({ ...out, dialogs: { alerts, confirms, prompts } });
  if (scenario === "decisions_b1_enroll_refresh") {
    // R40 and R29: a decision opened and published before, with an entry not yet published, drawn before a passkey is
    // enrolled; the enrollment changes nothing of the decision, and its card must offer Publish once it is done.
    const before = cardOf(DQ_AP.id);
    out.before = { buttons: describe(before).buttons, publish: classed(before, "dq-publish").length, sign: signPanel() };
    fire(byId("dq-enroll-button"), "click");
    await sleep(80);
    const after = cardOf(DQ_AP.id);
    out.after = { buttons: describe(after).buttons, rebuilt: after !== before, sign: signPanel(),
                  publish: classed(after, "dq-publish").map((label) => texts(label).join("")) };
    await finish(out);
  }
  if (scenario === "decisions_b1_labels") {
    fire(button(cardOf(DQ_RELABELLED.id), "Open this decision"), "click");
    out.entries = dialogEntries();
    await finish(out);
  }
  if (scenario === "decisions_b1_omitted") {
    out.omitted = classed(byId("dq-body"), "dq-omitted").map((line) => line.textContent);
    byId("dq-search").value = "nothing listed is called this";
    fire(byId("dq-search"), "input");
    out.searched = { empty: classed(byId("dq-body"), "dq-empty").map((item) => item.textContent),
                     omitted: classed(byId("dq-body"), "dq-omitted").length };
    await finish(out);
  }
  if (scenario === "decisions_b1_unreadable") {
    out.banner = { hidden: byId("dq-integrity").classes.has("hidden"), text: byId("dq-integrity").textContent };
    await finish(out);
  }
  if (scenario === "decisions") {
    out.tiers = describe(cardOf(DQ_TIERS.id));
    out.free = describe(cardOf(DQ_FREE.id));
    out.port = describe(cardOf(DQ_PORT.id));
    // A dependency that names a listed decision scrolls to its card and focuses it.
    const target = cardOf(DQ_TIERS.id), before = [target.scrolled, target.focused];
    fire(button(cardOf(DQ_FREE.id), "processes.tiers"), "click");
    out.jumped = [target.scrolled - before[0], target.focused - before[1]];
    // A poll that finds nothing changed draws nothing again.
    target.kept = "marker";
    tagged(target, "textarea")[0].value = "half a note";
    await fireTimers(15000);
    out.polled = { lists: lists().length, kept: cardOf(DQ_TIERS.id).kept === "marker", polls: pendingTimers(15000).length };
    // One that finds another decision changed draws the page again: that card is built anew, and every
    // unchanged one is kept, with what is typed in it.
    const port = cardOf(DQ_PORT.id);
    Object.assign(DQ_PORT, { revision: 2, title: "Which port, finally?" });
    await fireTimers(15000);
    out.changed = { kept: cardOf(DQ_TIERS.id) === target, text: tagged(cardOf(DQ_TIERS.id), "textarea")[0].value,
                    port_rebuilt: cardOf(DQ_PORT.id) !== port, port_title: tagged(cardOf(DQ_PORT.id), "h4")[0].textContent };
    // The search and the group filter work on the page; the status filter asks again.
    byId("dq-search").value = "port";
    fire(byId("dq-search"), "input");
    out.searched = page().sections.map((section) => [section.title, section.cards]);
    byId("dq-search").value = "";
    byId("dq-group").value = "g:Processes";
    fire(byId("dq-group"), "change");
    out.grouped = page().sections.map((section) => [section.title, section.cards]);
    byId("dq-group").value = "";
    byId("dq-status").value = "all";
    fire(byId("dq-status"), "change");
    await sleep(30);
    out.all = { lists: lists().slice(-1), done: describe(cardOf(DQ_DONE.id)) };
    // Leaving the tab stops the polls; signing out takes the queues off the page.
    await openTab("flows");
    out.left = { hidden: byId("decisions-page").classes.has("hidden"), polls: pendingTimers(15000).filter((t) => !t.cleared).length };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_answer") {
    const tiers = cardOf(DQ_TIERS.id);
    const answer = button(tiers, "Answer");
    out.disabled_before = answer.disabled;
    const radio = tagged(tiers, "input").find((input) => input.value === "three");
    fire(radio, "change");
    const note = tagged(tiers, "textarea")[0];
    note.value = "  Three, with a <i>note</i>  ";
    fire(note, "input");
    out.disabled_after = answer.disabled;
    fire(answer, "click");
    await sleep(40);
    // A decision without options takes its answer as text.
    const free = cardOf(DQ_FREE.id), text = tagged(free, "textarea")[0];
    out.free_disabled = button(free, "Answer").disabled;
    text.value = "Call it Relay";
    fire(text, "input");
    fire(button(free, "Answer"), "click");
    await sleep(40);
    // Defer opens a date field; the answer goes out as a UTC time.
    const port = cardOf(DQ_PORT.id);
    fire(button(port, "Defer"), "click");
    const form = classed(port, "dq-form").find((item) => !item.hidden);
    const date = tagged(form, "input")[0];
    date.value = "2099-01-02";
    fire(button(form, "Defer until then"), "click");
    await sleep(40);
    // Own answer and Comment send a text.
    fire(button(port, "Comment"), "click");
    const commentForm = classed(port, "dq-form").find((item) => !item.hidden);
    tagged(commentForm, "textarea")[0].value = "Ask the owner";
    fire(button(commentForm, "Add comment"), "click");
    await sleep(40);
    out.posted = posted();
    out.lists_after = lists().length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_batch") {
    const section = classed(byId("dq-body"), "dq-section")[0];
    const accept = tagged(section, "button").find((item) => item.textContent.startsWith("Accept recommendations"));
    out.label = accept.textContent;
    fire(accept, "click");
    out.confirm = { open: byId("dq-confirm").open, note: byId("dq-confirm-note").textContent,
                    items: tagged(byId("dq-confirm-list"), "li").map((line) => texts(line).join("")) };
    fire(byId("dq-confirm-cancel"), "click");
    out.cancelled = { open: byId("dq-confirm").open, posted: posted().length };
    fire(accept, "click");
    fire(byId("dq-confirm-ok"), "click");
    await sleep(40);
    out.accepted = { open: byId("dq-confirm").open, posted: posted(), lists: lists().length };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_sign_local") {
    out.sign = signPanel();
    byId("dq-sign-label").value = " Alex ";
    fire(byId("dq-enroll-button"), "click");
    await sleep(60);
    out.credentials = credentialCalls;
    out.gets = decisionCalls.filter(([method, path]) => method === "GET" && path.includes("enroll"))
      .map(([, path, , header]) => [path, header]);
    out.posted = posted();
    out.lists = lists().length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_sign_ip") {
    out.sign = signPanel();
    const tiers = cardOf(DQ_TIERS.id);
    fire(tagged(tiers, "input").find((input) => input.value === "three"), "change");
    fire(button(tiers, "Answer"), "click");
    await sleep(40);
    out.answered = { note: describe(cardOf(DQ_TIERS.id)).note, posted: posted(), credentials: credentialCalls.length };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_signed") {
    out.sign = signPanel();
    const tiers = cardOf(DQ_TIERS.id);
    const inputs = tagged(tiers, "input");
    fire(inputs.find((input) => input.value === "three"), "change");
    inputs.find((input) => input.type === "number").value = "80";
    inputs.find((input) => input.type === "date" && !input.attrs["aria-label"]).value = "2027-03-01";
    inputs.find((input) => input.type === "checkbox").checked = true;
    const [note, expected] = tagged(tiers, "textarea");
    note.value = " With care ";
    fire(note, "input");
    expected.value = " Lower cost ";
    fire(button(tiers, "Answer"), "click");
    // Publish open is checked: the opening's dialog first, and nothing is asked of the server or the passkey yet.
    out.answer_dialog = { open: byId("dq-open").open, title: byId("dq-open-title").textContent,
                          key: byId("dq-open-key").textContent, ok: byId("dq-open-ok").textContent,
                          entries: dialogEntries(), posted: posted().length, credentials: credentialCalls.length };
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.answer = { posted: posted(), credentials: credentialCalls.slice() };
    // Touch ID cancelled: nothing is posted after the challenge, and the card says so.
    rejectNextGet = true;
    const port = cardOf(DQ_PORT.id);
    fire(tagged(port, "input").find((input) => input.value === "a"), "change");
    fire(button(port, "Answer"), "click");
    await sleep(60);
    out.cancelled = { note: describe(cardOf(DQ_PORT.id)).note, posted: posted().length };
    // Open this decision: the page's own dialog first; Cancel sends nothing, Open signs the opening.
    fire(button(cardOf(DQ_FREE.id), "Open this decision"), "click");
    out.open_dialog = { open: byId("dq-open").open, name: byId("dq-open-name").textContent, posted: posted().length };
    fire(byId("dq-open-cancel"), "click");
    out.open_cancelled = { open: byId("dq-open").open, posted: posted().length };
    fire(button(cardOf(DQ_FREE.id), "Open this decision"), "click");
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.revealed = posted().slice(-2);
    // Accept recommendations: one statement, one touch.
    const section = classed(byId("dq-body"), "dq-section")[0];
    fire(tagged(section, "button").find((item) => item.textContent.startsWith("Accept recommendations")), "click");
    out.confirm_note = byId("dq-confirm-note").textContent;
    fire(byId("dq-confirm-ok"), "click");
    await sleep(60);
    out.batch = posted().slice(-2);
    out.touches = credentialCalls.length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_review") {
    out.review = { hidden: Boolean(byId("dq-review").hidden), cards: classed(byId("dq-review-list"), "dq-card").map(describe) };
    out.integrity = { hidden: byId("dq-integrity").classes.has("hidden"), text: byId("dq-integrity").textContent };
    out.heads = { hidden: byId("dq-heads").classes.has("hidden"), text: texts(byId("dq-heads")).join(""),
                  buttons: tagged(byId("dq-heads"), "button").map((item) => item.textContent) };
    out.stats = { hidden: Boolean(byId("dq-stats").hidden), lines: tagged(byId("dq-stats-list"), "li").map((line) => line.textContent) };
    out.footer = byId("dq-footer").textContent;
    out.sign = signPanel();
    out.opened_card = describe(cardOf(DQ_OPENED.id));
    out.newer_card = describe(cardOf(DQ_NEWER.id));
    out.tiers = describe(cardOf(DQ_TIERS.id));
    for (const choice of ["open", "closed"]) {
      byId("dq-visibility").value = choice;
      fire(byId("dq-visibility"), "change");
      out[`only_${choice}`] = page().sections.map((section) => [section.title, section.cards]);
    }
    byId("dq-visibility").value = "";
    fire(byId("dq-visibility"), "change");
    const reviewCard = classed(byId("dq-review-list"), "dq-card")[0];
    tagged(reviewCard, "select")[0].value = "worse";
    tagged(reviewCard, "textarea")[0].value = " Costs grew ";
    fire(button(reviewCard, "Record outcome"), "click");
    await sleep(60);
    out.outcome = posted();
    out.touches = credentialCalls.length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_swap") {
    // The listing's next answer holds the same decision id at the same revision with another question and
    // other option labels (a log rewritten in place): the card follows it, and the answer names what it shows.
    const pick = (card) => ({ title: card.title, text: card.text, options: card.options });
    const first = cardOf(DQ_PORT.id);
    out.before = pick(describe(first));
    out.hash_before = DQ_PORT.content_hash;
    Object.assign(DQ_PORT, { title: "Production data", question: "Delete the production database and all backups?",
      options: [{ key: "a", label: "Yes, delete everything", detail: "" }, { key: "b", label: "No", detail: "" }] });
    out.hash_after = DQ_PORT.content_hash;
    await fireTimers(15000);
    const second = cardOf(DQ_PORT.id);
    out.after_poll = { ...pick(describe(second)), same_element: second === first, lists: lists().length };
    fire(tagged(second, "input").find((input) => input.value === "a"), "change");
    fire(button(second, "Answer"), "click");
    await sleep(60);
    out.posted = posted();
    out.touches = credentialCalls.length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_stale") {
    // The listing's next answer holds the same two decisions at the same revision, with the same content hash
    // and the same counts, and another outcome note and chat quote (a log line rewritten in place): the cards
    // follow it, and Publish and Open draw what they share, as it is now, before the touch.
    const pick = (card) => ({ outcomes: card.outcomes, quote: card.quote });
    const open = cardOf(DQ_STALE_OPEN.id), closed = cardOf(DQ_STALE_CLOSED.id);
    out.before = { open: pick(describe(open)), closed: pick(describe(closed)) };
    out.hashes_before = [DQ_STALE_OPEN.content_hash, DQ_STALE_CLOSED.content_hash];
    out.entries_before = [DQ_STALE_OPEN.entries_hash, DQ_STALE_CLOSED.entries_hash];
    DQ_STALE_OPEN.outcomes = [{ ...DQ_STALE_OPEN.outcomes[0], note: "CLOSED-SECRET-TEXT" }];
    DQ_STALE_CLOSED.outcomes = [{ ...DQ_STALE_CLOSED.outcomes[0], note: "CLOSED-SECRET-TEXT" }];
    DQ_STALE_CLOSED.answer = { ...DQ_STALE_CLOSED.answer, quote: "CLOSED-SECRET-TEXT" };
    out.hashes_after = [DQ_STALE_OPEN.content_hash, DQ_STALE_CLOSED.content_hash];
    out.entries_after = [DQ_STALE_OPEN.entries_hash, DQ_STALE_CLOSED.entries_hash];
    await fireTimers(15000);
    const open2 = cardOf(DQ_STALE_OPEN.id), closed2 = cardOf(DQ_STALE_CLOSED.id);
    out.after_poll = { lists: lists().length, open: { ...pick(describe(open2)), same_element: open2 === open },
                       closed: { ...pick(describe(closed2)), same_element: closed2 === closed } };
    fire(button(open2, "Publish 1 new entry"), "click");
    out.publish_dialog = { open: byId("dq-open").open, title: byId("dq-open-title").textContent,
                           ok: byId("dq-open-ok").textContent, entries: dialogEntries(), posted: posted().length };
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.published = posted();
    out.touches_after_publish = credentialCalls.length;
    const closed3 = cardOf(DQ_STALE_CLOSED.id);
    fire(button(closed3, "Open this decision"), "click");
    out.open_dialog = { open: byId("dq-open").open, title: byId("dq-open-title").textContent, name: byId("dq-open-name").textContent,
                        ok: byId("dq-open-ok").textContent, entries: dialogEntries(),
                        keys: byId("dq-open-keys").hidden ? null : byId("dq-open-keys").textContent };
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.opened_posted = posted().slice(-2);
    out.touches = credentialCalls.length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_invisible") {
    // What draws nothing, by the core's table of Unicode 17.0's Default_Ignorable_Code_Point.
    const ignorable = /[\u{AD}\u{34F}\u{61C}\u{115F}\u{1160}\u{17B4}\u{17B5}\u{180B}-\u{180F}\u{200B}-\u{200F}\u{202A}-\u{202E}\u{2060}-\u{206F}\u{3164}\u{FE00}-\u{FE0F}\u{FEFF}\u{FFA0}\u{FFF0}-\u{FFF8}]|[\u{1BCA0}-\u{1BCA3}\u{1D173}-\u{1D17A}\u{E0000}-\u{E0FFF}]/u;
    const measure = (value) => ({ hidden: [...value].filter((char) => ignorable.test(char)).length,
                                  escapes: (value.match(/\\u\{[0-9A-F]{4,6}\}/g) || []).length });
    const mine = cardOf(DQ_INV.id);
    const question = classed(mine, "dq-text").map((line) => line.textContent)[0];
    out.card = { question: measure(question), starts: question.slice(0, 14),
                 first_escapes: question.slice(14, 14 + 3 * 9) };
    fire(button(mine, "Open this decision"), "click");
    out.open_dialog = dialogEntries().map(measure);
    out.open_texts = dialogEntries();
    fire(byId("dq-open-cancel"), "click");
    const again = cardOf(DQ_INV.id), inputs = tagged(again, "input");
    fire(inputs.find((input) => input.value === "a"), "change");
    inputs.find((input) => input.type === "checkbox").checked = true;
    fire(button(again, "Answer"), "click");
    out.answer_dialog = dialogEntries().map(measure);
    fire(byId("dq-open-cancel"), "click");
    out.posted = posted().length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_whitespace") {
    // What would draw nothing: U+0020 and U+0009 that end a line or the text (they hang under white-space: pre-wrap)
    // and U+2800. Each is drawn as a visible escape now, so nothing of the closed text is read back from what is drawn.
    const measure = (value) => ({
      hanging: (value.match(/[ \t\u00A0]+(?=\n|$)/g) || []).join("").length,
      tabs: (value.match(/\t/g) || []).length,
      spaces: [...value].filter((char) => WS_SPACES.includes(char)).length,
      blank: (value.match(/\u2800/g) || []).length,
      escapes: (value.match(/\\u\{[0-9A-F]{4,6}\}/g) || []).length,
      read_back: wsFromBits(value) });
    const mine = cardOf(DQ_WS.id);
    const question = classed(mine, "dq-text").map((line) => line.textContent)[0];
    out.card = { title: measure(tagged(mine, "h4")[0].textContent), question: measure(question),
                 starts: question.slice(0, 14), ends: question.slice(-30) };
    fire(button(mine, "Open this decision"), "click");
    out.open_dialog = { name: measure(byId("dq-open-name").textContent), entries: dialogEntries().map(measure) };
    fire(byId("dq-open-cancel"), "click");
    const again = cardOf(DQ_WS.id), inputs = tagged(again, "input");
    fire(inputs.find((input) => input.value === "a"), "change");
    inputs.find((input) => input.type === "checkbox").checked = true;
    fire(button(again, "Answer"), "click");
    out.answer_dialog = dialogEntries().map(measure);
    fire(byId("dq-open-cancel"), "click");
    out.posted = posted().length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_objchar" || scenario === "decisions_objchar_nocanvas") {
    // What draws nothing: U+FFFC, by the core's blank table, and U+16A0 where the played font blanks it. Each is drawn as
    // a visible escape, so nothing of the closed text is read back from what is drawn.
    const measure = (value) => ({ objects: [...value].filter((char) => char === OBJ).length,
      blanked: [...value].filter((char) => char === OBJ_BLANKED).length,
      escapes: (value.match(/\\u\{[0-9A-F]{4,6}\}/g) || []).length, read_back: objFound(value) });
    const mine = cardOf(DQ_OBJ.id);
    const question = classed(mine, "dq-text").map((line) => line.textContent)[0];
    out.card = { title: measure(tagged(mine, "h4")[0].textContent), question: measure(question),
                 starts: question.slice(0, 5) };
    fire(button(mine, "Open this decision"), "click");
    out.open_dialog = { name: measure(byId("dq-open-name").textContent), entries: dialogEntries().map(measure) };
    fire(byId("dq-open-cancel"), "click");
    const again = cardOf(DQ_OBJ.id), inputs = tagged(again, "input");
    fire(inputs.find((input) => input.value === "a"), "change");
    inputs.find((input) => input.type === "checkbox").checked = true;
    fire(button(again, "Answer"), "click");
    out.answer_dialog = dialogEntries().map(measure);
    fire(byId("dq-open-cancel"), "click");
    // dqShown as the page calls it: a code point no table holds, which the played font blanks, an accented letter it
    // draws, the first twice more, one with an advance and no ink, one with ink and no advance, alone and as a run of
    // three, whose copies after the first draw over it, and ASCII, which is never measured; and the font the page
    // measured in.
    const drawn = (value) => vm.runInContext(`dqShown(${JSON.stringify(value)})`, context);
    out.measured = { blanked: drawn("a" + OBJ_BLANKED + "b"), kept: drawn("a\u00E9b"), again: drawn(OBJ_BLANKED + OBJ_BLANKED),
                     wide: drawn("a\u16A1b"), inked: drawn("a\u16A2b"), stacked: drawn("a\u16A2\u16A2\u16A2b"),
                     ascii: drawn("plain text"),
                     calls: canvasCalls.filter(([text]) => text === OBJ_BLANKED).length,
                     ascii_calls: canvasCalls.filter(([text]) => text.codePointAt(0) < 0x80).length,
                     fonts: [...new Set(canvasCalls.map(([, font]) => font))] };
    out.posted = posted().length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_marks") {
    // What draws over what: the overlay marks behind the bar's first character, and a run of five marks on one letter.
    // Every overlay mark and every mark of a run after the second is drawn as a visible escape.
    const measure = (value) => ({ overlays: [...value].filter((char) => char === MARK_ZERO || char === MARK_ONE).length,
      escapes: (value.match(/\\u\{[0-9A-F]{4,6}\}/g) || []).length, read_back: markFound(value) });
    const mine = cardOf(DQ_MARKS.id);
    const [question, contextText] = classed(mine, "dq-text").map((line) => line.textContent);
    out.card = { question: measure(question), starts: question.slice(0, 18), context: contextText };
    fire(button(mine, "Open this decision"), "click");
    out.open_dialog = dialogEntries().map(measure);
    fire(byId("dq-open-cancel"), "click");
    const again = cardOf(DQ_MARKS.id), inputs = tagged(again, "input");
    fire(inputs.find((input) => input.value === "a"), "change");
    inputs.find((input) => input.type === "checkbox").checked = true;
    fire(button(again, "Answer"), "click");
    out.answer_dialog = dialogEntries().map(measure);
    fire(byId("dq-open-cancel"), "click");
    // The page's own tables, as it reads them: its overlay marks and every code point its mark test takes, as ranges,
    // with the Unicode version this Node knows.
    const marks = vm.runInContext("DQ_MARK", context), ranges = [];
    for (let code = 0; code <= 0x10FFFF; code += 1) {
      if (code >= 0xD800 && code <= 0xDFFF) continue;
      if (!marks.test(String.fromCodePoint(code))) continue;
      if (ranges.length && ranges[ranges.length - 1][1] === code - 1) ranges[ranges.length - 1][1] = code;
      else ranges.push([code, code]);
    }
    out.tables = { unicode: process.versions.unicode, overlay: vm.runInContext("DQ_OVERLAY", context), marks: ranges,
                   shown: vm.runInContext("DQ_MARKS_SHOWN", context) };
    out.posted = posted().length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_answer_publish") {
    const mine = cardOf(DQ_AP.id);
    out.card = describe(mine);
    out.checkbox = classed(mine, "dq-publish").map((label) => texts(label).join(""));
    const inputs = tagged(mine, "input");
    fire(inputs.find((input) => input.value === "a"), "change");
    inputs.find((input) => input.type === "checkbox").checked = true;
    fire(button(mine, "Answer"), "click");
    out.dialog = { open: Boolean(byId("dq-open").open), title: byId("dq-open-title").textContent,
                   ok: byId("dq-open-ok").textContent, entries: dialogEntries(), posted: posted().length,
                   touches: credentialCalls.length };
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.after = { posted: posted(), touches: credentialCalls.length };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_b8_directory") {
    // M1 of the eighth bot review: a card kept across polls names the directory of the entry it was drawn from last.
    const comment = async (text) => {
      const port = cardOf(DQ_PORT.id);
      const open = () => classed(port, "dq-form").find((item) => !item.hidden && button(item, "Add comment"));
      if (!open()) fire(button(port, "Comment"), "click");  // a card kept from the last poll may hold it open
      const form = open();
      tagged(form, "textarea")[0].value = text;
      fire(button(form, "Add comment"), "click");
      await sleep(60);
      return port;
    };
    const first = await comment("Before the move");
    const second = await comment("After the move");
    out.rebuilt = first !== second;
    out.directories = posted().map(([, body]) => body.directory);
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_written") {
    const tiers = cardOf(DQ_TIERS.id);
    fire(tagged(tiers, "input").find((input) => input.value === "three"), "change");
    fire(button(tiers, "Answer"), "click");
    await sleep(60);
    out.heads = { hidden: byId("dq-heads").classes.has("hidden"),
                  lines: tagged(byId("dq-heads"), "p").map((line) => texts(line).join("")) };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_answer_open") {
    // Every element the page's script made or filled, whichever part of the page it belongs to.
    const everything = () => [...elements.values()].flatMap((one) => texts(one)).join(" | ");
    const mine = cardOf(DQ_AO.id);
    out.card = { text: describe(mine).text, chips: describe(mine).chips, buttons: describe(mine).buttons,
                 key: classed(mine, "dq-key").map((line) => line.textContent) };
    out.secret_drawn_before = everything().includes("CLOSED-SECRET-TEXT");
    const inputs = tagged(mine, "input");
    fire(inputs.find((input) => input.value === "a"), "change");
    inputs.find((input) => input.type === "checkbox").checked = true;
    fire(button(mine, "Answer"), "click");
    out.right_after_click = { open_dialog: Boolean(byId("dq-open").open), title: byId("dq-open-title").textContent,
                              key: byId("dq-open-key").textContent, entries: dialogEntries(),
                              left: tagged(byId("dq-open-left"), "li").map((line) => line.textContent),
                              left_hidden: Boolean(byId("dq-open-left").hidden),
                              secret_drawn: everything().includes("CLOSED-SECRET-TEXT of another decision"),
                              posted: posted().length, touches: credentialCalls.length };
    fire(byId("dq-open-cancel"), "click");
    await sleep(30);
    out.cancelled = { open_dialog: Boolean(byId("dq-open").open), posted: posted().length, touches: credentialCalls.length };
    fire(button(cardOf(DQ_AO.id), "Answer"), "click");
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.after = { posted: posted(), touches: credentialCalls.length, open_dialog: Boolean(byId("dq-open").open) };
    // The Open button of the same card draws the same entries and the key.
    fire(button(cardOf(DQ_AO.id), "Open this decision"), "click");
    out.open_button = { open_dialog: Boolean(byId("dq-open").open), key: byId("dq-open-key").textContent,
                        entries: dialogEntries(), left: tagged(byId("dq-open-left"), "li").map((line) => line.textContent) };
    fire(byId("dq-open-cancel"), "click");
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_heads") {
    out.heads = { hidden: byId("dq-heads").classes.has("hidden"),
                  lines: tagged(byId("dq-heads"), "p").map((line) => texts(line).join("")),
                  buttons: tagged(byId("dq-heads"), "button").map((item) => item.textContent) };
    out.unvouched = { hidden: byId("dq-unvouched").classes.has("hidden"),
                      lines: [...tagged(byId("dq-unvouched"), "p"), ...tagged(byId("dq-unvouched"), "li")]
                        .map((line) => line.textContent) };
    out.footer = byId("dq-footer").textContent;
    const forced = cardOf(DQ_FORCED.id);
    out.forced = { meta: describe(forced).meta, buttons: describe(forced).buttons, chips: describe(forced).chips };
    fire(tagged(byId("dq-heads"), "button")[0], "click");
    out.accept_dialog = { open: Boolean(byId("dq-accept").open), name: byId("dq-accept-name").textContent,
                          text: byId("dq-accept-text").textContent, posted: posted().length };
    fire(byId("dq-accept-cancel"), "click");
    out.accept_cancelled = { open: Boolean(byId("dq-accept").open), posted: posted().length };
    fire(tagged(byId("dq-heads"), "button")[0], "click");
    fire(byId("dq-accept-ok"), "click");
    await sleep(60);
    out.accepted = { posted: posted(), touches: credentialCalls.length,
                     heads: tagged(byId("dq-heads"), "p").map((line) => texts(line).join("")) };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_b1_signout") {
    // The first bot review of PR 935 (R46): the session ends while Accept the current log is open.
    fire(tagged(byId("dq-heads"), "button")[0], "click");
    out.before = { open: Boolean(byId("dq-accept").open) };
    refuseSignIn = true;  // the session is revoked with automatic sign-in off
    signedIn = false;
    await fireTimers(15000);
    await sleep(50);
    out.after = { open: Boolean(byId("dq-accept").open), signin: !byId("signin").classList.contains("hidden"),
                  hidden: byId("decisions-page").classes.has("hidden"), text: byId("dq-accept-text").textContent };
    await finish(out);
  }
  if (scenario === "decisions_b1_review_newer") {
    // R44: a decision due for a review that a newer version changed: the card says it takes no action.
    const card = classed(byId("dq-review-list"), "dq-card")[0];
    out.review = { hidden: Boolean(byId("dq-review").hidden), chips: describe(card).chips, meta: describe(card).meta,
                   buttons: describe(card).buttons, forms: classed(card, "dq-form").length };
    await finish(out);
  }
  if (scenario === "decisions_b1_confidence") {
    // R43: how sure, typed as a fraction, out of range and as a whole number, each with an answer.
    const tiers = cardOf(DQ_TIERS.id);
    fire(tagged(tiers, "input").find((input) => input.value === "three"), "change");
    const sure = tagged(tiers, "input").find((input) => input.type === "number");
    out.tries = [];
    for (const typed of ["80.5", "49", "101", "abc", "80", ""]) {
      sure.value = typed;
      const before = posted().length;
      fire(button(cardOf(DQ_TIERS.id), "Answer"), "click");
      await sleep(40);
      const sent = posted().slice(before);
      out.tries.push([typed, sent.length ? sent[0][1].confidence ?? null : "nothing",
                      cardOf(DQ_TIERS.id).children[cardOf(DQ_TIERS.id).children.length - 1].textContent]);
    }
    await finish(out);
  }
  if (scenario === "decisions_b1_batch_refused") {
    out.alerts = [];
    for (let round = 0; round < 2; round += 1) {
      const accept = tagged(classed(byId("dq-body"), "dq-section")[0], "button")
        .find((item) => item.textContent.startsWith("Accept recommendations"));
      fire(accept, "click");
      fire(byId("dq-confirm-ok"), "click");
      await sleep(60);
      out.alerts.push(byId("dq-alert").textContent);
    }
    await finish(out);
  }
  if (scenario === "decisions_b1_batch_many") {
    const section = classed(byId("dq-body"), "dq-section").find((item) => tagged(item, "h3")[0].textContent === "Many");
    const accept = tagged(section, "button").find((item) => item.textContent.startsWith("Accept recommendations"));
    out.label = accept.textContent;
    fire(accept, "click");
    out.confirm = { note: byId("dq-confirm-note").textContent,
                    items: tagged(byId("dq-confirm-list"), "li").map((line) => texts(line).join("")) };
    fire(byId("dq-confirm-ok"), "click");
    await sleep(60);
    out.posted = posted().map(([path, body]) => [path, body.items.map((item) => item.id)]);
    out.ids = DQ_MANY.map((item) => item.id);
    await finish(out);
  }
  if (scenario === "decisions_keys") {
    out.open_card = describe(cardOf(DQ_KEYS_OPEN.id));
    // An opening another key signed shares nothing: Publish opens the dialog, which names what it shares.
    fire(button(cardOf(DQ_KEYS_OPEN.id), "Publish"), "click");
    out.publish_dialog = { open: byId("dq-open").open, title: byId("dq-open-title").textContent,
                           entries: dialogEntries().length, posted: posted().length };
    fire(byId("dq-open-ok"), "click");
    await sleep(60);
    out.published = posted();
    out.touches = credentialCalls.length;
    fire(button(cardOf(DQ_KEYS_PENDING.id), "Open this decision"), "click");
    out.open_dialog = { open: byId("dq-open").open, keys: byId("dq-open-keys").hidden ? null : byId("dq-open-keys").textContent,
                        entries: dialogEntries() };
    fire(byId("dq-open-cancel"), "click");
    out.pending_card = describe(cardOf(DQ_KEYS_PENDING.id));
    // Reopening a signed answer signs too.
    fire(button(cardOf(DQ_KEYS_OPEN.id), "Reopen"), "click");
    await sleep(60);
    out.reopened = posted().slice(-2);
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_origin") {
    out.sign = signPanel();
    fire(byId("dq-origin-button"), "click");
    await sleep(60);
    out.posted = posted();
    out.touches = credentialCalls.length;
    out.after = signPanel();
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_enrolled_meanwhile") {
    out.sign = signPanel();
    fire(byId("dq-enroll-button"), "click");
    await sleep(60);
    out.alert = byId("dq-alert").textContent;
    out.credentials = credentialCalls.length;
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_conflict") {
    const before = cardOf(DQ_TIERS.id);
    fire(tagged(before, "input").find((input) => input.value === "three"), "change");
    fire(button(before, "Answer"), "click");
    await sleep(60);
    // The chat answered it meanwhile: Open no longer lists it, and the tab's notice says what happened.
    out.conflict = { lists: lists().slice(-1), listed: Boolean(cardOf(DQ_TIERS.id)), alert: byId("dq-alert").textContent };
    byId("dq-status").value = "all";
    fire(byId("dq-status"), "change");
    await sleep(60);
    const after = cardOf(DQ_TIERS.id);
    out.conflict.all = { rebuilt: after !== before, card: describe(after) };
    out.dialogs = { alerts, confirms, prompts };
    await finish(out);
  }
  if (scenario === "decisions_b1_focus") {
    // R45: the user types in an unchanged card's note while a poll finds another decision changed.
    const tiers = cardOf(DQ_TIERS.id), note = tagged(tiers, "textarea")[0];
    note.focus();
    note.value = "half a note";
    Object.assign(note, { selectionStart: 4, selectionEnd: 6, selectionDirection: "forward",
                          setSelectionRange(start, end, direction) { note.selected = [start, end, direction]; } });
    Object.assign(DQ_PORT, { revision: 2, title: "Which port, really?" });
    await fireTimers(15000);
    out.focus = { kept: cardOf(DQ_TIERS.id) === tiers, rebuilt: tagged(cardOf(DQ_PORT.id), "h4")[0].textContent,
                  active: documentStub.activeElement === note, value: note.value, selected: note.selected || null };
    await finish(out);
  }
  if (scenario === "decisions_b1_conflict_race") {
    // R39: the answer meets a newer revision; the page reads the listing again (held, of revision 2), a poll draws a
    // newer listing (revision 3) meanwhile, and the older answer to the page's own request comes last.
    const before = cardOf(DQ_TIERS.id);
    fire(tagged(before, "input").find((input) => input.value === "three"), "change");
    fire(button(before, "Answer"), "click");
    await sleep(60);
    const held = releaseList !== null;
    await fireTimers(15000);
    await sleep(60);
    const polled = tagged(cardOf(DQ_TIERS.id), "h4")[0].textContent;
    if (releaseList) {
      releaseList();
      await sleep(60);
    }
    const after = cardOf(DQ_TIERS.id);
    out.race = { held, polled, title: tagged(after, "h4")[0].textContent,
                 note: after.children[after.children.length - 1].textContent };
    await finish(out);
  }
}

const result = { startup_posts: posts.length };
if (scenario === "concurrent") {
  signedIn = false;  // the session expires while the page is open
  posts.length = 0;
  const answers = await Promise.all(["/ui/api/flows", "/ui/api/workspaces", "/ui/api/components?kind=rules"]
    .map((path) => context.api(path).then(() => "ok", (error) => error.message)));
  Object.assign(result, { answers, concurrent_posts: posts.length });
}
Object.assign(result, {
  posts, signin_shown: !byId("signin").classList.contains("hidden"),
  main_hidden: byId("main").classList.contains("hidden"),
});
console.log(JSON.stringify(result));

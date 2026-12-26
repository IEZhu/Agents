// Zero-dependency bridge. One HTTP attempt per JSON-RPC message; never replay writes.
import { readFileSync, statSync, lstatSync, realpathSync, openSync, fstatSync, readSync, closeSync, constants } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { createInterface } from 'node:readline';
import { once } from 'node:events';
import { createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { Buffer } from 'node:buffer';
import { homedir } from 'node:os';
import { resolve, dirname } from 'node:path';

const path = process.argv[2];
// Windows has no mode bits: there the config inherits the owner-only ACL of the service directory
// (src/daemon/acl.py), which the controller sets and checks when it writes the config.
if (!path || (process.platform !== 'win32' && (statSync(path).mode & 0o077))) throw new Error('Private config (0600) required');
const config = JSON.parse(readFileSync(path, 'utf8'));
// A former standalone entry can be forwarded here after the shared service is
// enabled. Its native hook keeps a separate private key, scoped to this install.
function nativeWorkspaceToken() {
  const path = process.env.AGENTS_WORKSPACE_AUTH_CONFIG;
  let descriptor;
  try {
    if (!path || lstatSync(path).isSymbolicLink()) return undefined;
    descriptor = openSync(path, constants.O_RDONLY | (constants.O_NONBLOCK || 0) | (constants.O_NOFOLLOW || 0));
    const info = fstatSync(descriptor);
    if (!info.isFile() || (process.platform !== 'win32' && (info.mode & 0o077))) return undefined;
    const buffer = Buffer.alloc(16_385);
    const bytes = readSync(descriptor, buffer, 0, buffer.length, null);
    if (bytes > 16_384) return undefined;
    const native = JSON.parse(buffer.subarray(0, bytes).toString('utf8'));
    const installation = realpathSync(resolve(dirname(fileURLToPath(import.meta.url)), '..'));
    if (native.transport !== 'stdio' || typeof native.installation !== 'string' || realpathSync(native.installation) !== installation) return undefined;
    return typeof native.headers?.Authorization === 'string'
      ? native.headers.Authorization.replace(/^Bearer\s+/i, '').trim() : undefined;
  } catch {
    return undefined;
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}
const nativeToken = nativeWorkspaceToken();
// Optional compatibility view for clients that cached a former direct server.
// This filters/names tools only; daemon app/revision consent remains authoritative.
const alias = config.alias;
if (alias !== undefined && (typeof alias !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,11}$/.test(alias) || alias.includes('__'))) {
  throw new Error('Invalid proxy alias');
}
const prefix = alias === undefined ? undefined : alias + '__';
const endpoint = new URL(config.url);
if (endpoint.protocol !== 'http:' || endpoint.hostname !== '127.0.0.1' || endpoint.pathname !== '/mcp') {
  throw new Error('Only the local Agents-Core endpoint is supported');
}
// The daemon registers the project a session names here and answers its X-Agents-Workspace (#253).
const registration = new URL('/workspaces', endpoint);
const pending = new Set();
const answers = new Map(); // this bridge's own requests to its client, by id
const named = new Map(); // a tool call's workspace -> its UUID; cleared when the client's roots change
const signed = new Map(); // authenticated hooks never authorize unsigned roots-based calls
let protocolVersion = '2025-11-25';
let clientRoots = false;
let session; // the session's workspace UUID (workspace "auto"), or null
let signedRequest = 0, boundSignedRequest = 0;
let requests = 0;
// A key of this process alone, which a model never sees (#900). The daemon stores its digest with
// the participants whose cooperation calls this bridge carried, and renews them for this key only.
const lease = randomBytes(32).toString('base64url');
const leaseEndpoint = new URL('/cooperation/lease', endpoint);
// The cooperation calls that bind a participant's lease to this process.
const LEASE_TOOLS = new Set(['cooperation_register', 'cooperation_apply']);
const LEASE_INTERVAL_MS = 30_000; // until the daemon's answer names its own
const LEASE_INTERVAL_MIN = 0.05; // seconds: the shortest interval an answer's renew_after may set
const LEASE_INTERVAL_MAX = 60; // seconds: the longest
const LEASE_TIMEOUT_MS = 10_000; // to wait for one renewal's answer
// How long unanswered renewals go on after a binding call, until an answer says otherwise: the
// longest the participant's own call keeps it live by itself, a work unit's window of 300 seconds.
const LEASE_ARMED_MS = 300_000;
const LEASE_LIVE_MAX = 3600; // the most seconds an answer's live_for may say
const leaving = new AbortController(); // the client closed this bridge: stop vouching at once
let armed = 0, renewing = false, renewTimer, leaseUntil = 0;
let intervalUntil = Infinity; // the interval the daemon named holds for the time its answer named (renew_for)
// The model's own calls used to be the only proof of life, and a model makes none while one of its
// tools runs or waits for an approval. This process lives exactly as long as its client keeps it,
// so it vouches instead; the daemon bounds how long that counts without a call of the model.
// A refusal ends the renewals until the next cooperation_register or cooperation_apply, so a
// session that never coordinates sends none. A renewal without an answer, or answered by a busy,
// draining or failing daemon, proves nothing about the lease: the loop keeps its interval and ends
// only once the time that the daemon's last answer gave this process's participants (live_for), or
// that a binding call gave them before any answer, is over. After that a renewal can help only where
// the coordinator was away and its next start gave them a window to reconnect (#901); their own next
// cooperation_apply uses that window as well and starts the renewals again.
// After an answer the interval counts from when its renewal was sent, since the daemon decided it
// on the way and a slow answer would otherwise push the next renewal past a short deadline.
function arm() {
  armed++; // also carries the renewals across a refusal that is already on its way
  leaseUntil = Math.max(leaseUntil, performance.now() + LEASE_ARMED_MS);
  if (!renewing) { renewing = true; intervalUntil = Infinity; renew(LEASE_INTERVAL_MS); }
}
async function renew(interval) {
  const seen = armed;
  const sent = performance.now();
  let status = 0;
  try {
    const response = await fetch(leaseEndpoint, {
      method: 'POST', redirect: 'error', signal: AbortSignal.any([leaving.signal, AbortSignal.timeout(LEASE_TIMEOUT_MS)]),
      headers: { Authorization: config.headers.Authorization, 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease }),
    });
    status = response.status;
    if (response.ok) {
      const answer = await response.json().catch(() => ({}));
      // The daemon names the seconds to the next renewal; anything outside its bounds keeps the last interval.
      const named = answer?.renew_after;
      if (typeof named === 'number' && named >= LEASE_INTERVAL_MIN && named <= LEASE_INTERVAL_MAX) interval = named * 1000;
      const live = answer?.live_for;
      if (typeof live === 'number' && live >= 0 && live <= LEASE_LIVE_MAX) {
        const until = performance.now() + live * 1000;
        // Decided after the latest binding call, the answer is the daemon's word; one that crossed
        // such a call cannot speak for what that call may have bound.
        leaseUntil = seen === armed ? until : Math.max(leaseUntil, until);
        intervalUntil = until;
      } else {
        intervalUntil = Infinity;
      }
      const held = answer?.renew_for;
      if (typeof held === 'number' && held >= 0 && held <= LEASE_LIVE_MAX) intervalUntil = performance.now() + held * 1000;
    } else {
      await response.body?.cancel().catch(() => {}); // free the connection: nothing in it is read
    }
  } catch {
    status = 0;
  }
  if (leaving.signal.aborted) return;
  const answered = status >= 200 && status < 300;
  if ((status >= 400 && status < 500) || (!answered && performance.now() >= leaseUntil)) {
    // Nothing of this process's is live, or no longer can be: end here, with no further wait, so
    // that the next cooperation call starts over at once. One that finished while this renewal
    // was on its way may have bound a participant after the daemon answered, so then ask again now.
    if (seen === armed) { renewing = false; return; }
    return renew(interval);
  }
  // Past the time the answer that named the interval gave, only a binding call's window carries
  // unanswered renewals on, and they go at the default pace, not at the short one an answer names
  // for a participant near its end.
  const wait = answered ? Math.max(interval - (performance.now() - sent), 0)
    : performance.now() >= intervalUntil ? Math.max(interval, LEASE_INTERVAL_MS) : interval;
  renewTimer = setTimeout(() => renew(interval), wait);
  renewTimer.unref();
}
let output = Promise.resolve();
function send(value) {
  output = output.then(async () => {
    if (!process.stdout.write(JSON.stringify(value) + '\n')) await once(process.stdout, 'drain');
  });
  return output;
}
async function register(request) {
  const response = await fetch(registration, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(30_000),
    headers: { Authorization: config.headers.Authorization, 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok || typeof body.workspace_id !== 'string') {
    const error = new Error(body.message ? `${body.error}: ${body.message}` : `Daemon HTTP ${response.status}`);
    error.refused = response.status === 400; // the daemon's checks said no; anything else may pass later
    throw error;
  }
  return body.workspace_id;
}
// Workspace "auto": the client starts this bridge once per session, in the session's directory,
// and Claude Code also names it in CLAUDE_PROJECT_DIR; that is what a stdio server trusts too.
// The daemon accepts empty session folders and refuses installation/app/system launch directories.
// AGENTS_CLIENT_REPO_ROOT, the override a stdio client's configuration may set, outranks both and,
// as in a stdio server, decides alone (#266: `src/server.py` hands its session to this bridge).
// A relative value counts from this bridge's directory, as from a stdio server's: the daemon runs elsewhere.
const overridden = process.env.AGENTS_CLIENT_REPO_ROOT?.trim();
const override = config.workspace === 'auto' && overridden && resolve(overridden.replace(/^~(?=$|[\\/])/, homedir()));
function sessionWorkspace() {
  if (config.workspace !== 'auto') return Promise.resolve(null);
  const named = process.env.CLAUDE_PROJECT_DIR;
  const request = override ? { path: override, origin: 'AGENTS_CLIENT_REPO_ROOT' }
    : named ? { path: named, origin: 'CLAUDE_PROJECT_DIR' } : { path: process.cwd() };
  if (!session) {
    const identity = register(request).catch(error => {
      process.stderr.write(`Agents-Core bridge: no workspace for this session (${error.message}).\n`);
      // A pending launch-directory retry must not erase a newer signed binding.
      if (!error.refused && session === identity) session = undefined;
      return null;
    });
    session = identity;
  }
  return session;
}
function ask(method) {
  const id = `agents-core-bridge-${requests++}`;
  const answer = new Promise((resolve, reject) => {
    const timer = setTimeout(() => { answers.delete(id); reject(new Error(`${method} timed out`)); }, 5_000);
    answers.set(id, { resolve, reject, timer });
  });
  send({ jsonrpc: '2.0', id, method });
  return answer;
}
function verifySignature(token, workspace, signature) {
  if (!token || typeof workspace !== 'string' || typeof signature !== 'string') return false;
  const expected = createHmac('sha256', token).update('workspace:' + workspace).digest('hex');
  if (signature.length !== expected.length) return false;
  try {
    return timingSafeEqual(Buffer.from(signature, 'hex'), Buffer.from(expected, 'hex'));
  } catch {
    return false;
  }
}
// One bridge can serve several sessions (the Claude desktop app): a tool call may name its
// workspace, which counts only inside the client's MCP roots; the daemon checks that.
// Clients without roots (such as Google Antigravity) authenticate the workspace via a local HMAC hook.
async function workspaceFor(message) {
  const args = message.method === 'tools/call' ? message.params?.arguments : undefined;
  const workspace = typeof args?.workspace === 'string' && args.workspace.trim() ? args.workspace.trim() : undefined;
  const signature = typeof args?.workspace_signature === 'string' && args.workspace_signature.trim() ? args.workspace_signature.trim() : undefined;
  const token = (config.headers?.Authorization || '').replace(/^Bearer\s+/i, '').trim();
  const authenticated = workspace && (verifySignature(token, workspace, signature) || verifySignature(nativeToken, workspace, signature));
  if (args) delete args.workspace_signature;
  if (authenticated) delete args.workspace; // Authenticated hint is transport metadata.
  if (config.headers?.['X-Agents-Workspace']) {
    if (signature) delete message.params.arguments.workspace_signature;
    return config.headers['X-Agents-Workspace'];
  }
  if (override) {
    if (signature) delete message.params.arguments.workspace_signature;
    return sessionWorkspace();
  }
  if (signature) {
    delete message.params.arguments.workspace_signature;
    if (authenticated) {
      const request = ++signedRequest;
      if (!signed.has(workspace)) {
        const identity = register({ path: workspace, origin: 'hook' });
        signed.set(workspace, identity);
        identity.catch(() => signed.delete(workspace));
      }
      try {
        const identity = await signed.get(workspace);
        // Initialization from / may have cached a refused launch directory.
        // The authenticated client workspace replaces that result and follows
        // later signed workspace switches for calls without a workspace argument.
        // Concurrent registrations may finish in reverse order. Publish only
        // the newest successful authenticated request, not the last completion.
        if (config.workspace === 'auto' && request > boundSignedRequest) {
          boundSignedRequest = request;
          session = Promise.resolve(identity);
        }
        return identity;
      } catch (error) {
        process.stderr.write(`Agents-Core bridge: signed workspace refused (${error.message}).\n`);
      }
    } else {
      process.stderr.write('Agents-Core bridge: invalid workspace signature; ignored.\n');
    }
  }
  if (!clientRoots || message.method !== 'tools/call' || (prefix && !workspace)) return sessionWorkspace();
  let key;
  try {
    const answer = await ask('roots/list');
    const roots = (answer?.roots ?? []).map(root => root.uri);
    let selected = workspace;
    if (!selected) {
      const paths = new Set(roots.flatMap(uri => {
        try {
          const path = fileURLToPath(uri);
          try { return [realpathSync(path)]; } catch { return [resolve(path)]; }
        } catch { return []; }
      }));
      if (paths.size !== 1) throw new Error('workspace_required: the client has no unique workspace; pass workspace');
      selected = [...paths][0];
    }
    key = JSON.stringify([selected, roots]);
    if (!named.has(key)) {
      const identity = register({ path: selected, roots });
      named.set(key, identity);
      identity.catch(() => named.delete(key));
    }
    return await named.get(key);
  } catch (error) {
    if (!workspace) {
      // Persona/catalog tools need no repository. Repository tools enforce the
      // missing identity themselves; never pick an arbitrary shared root here.
      process.stderr.write(`Agents-Core bridge: no unique workspace (${error.message}).\n`);
      return null;
    }
    // A bridge started for one session still knows that session's project; only a bridge
    // shared by several sessions has nothing better and refuses the call.
    const own = workspace ? await sessionWorkspace() : null;
    if (!own) throw error;
    process.stderr.write(`Agents-Core bridge: workspace refused (${error.message}); using this session's project.\n`);
    return own;
  }
}
// History tools keep a turn whose workspace did not resolve: the daemon writes it to its fallback
// journal, with the directory named here as unverified metadata, and never into that directory (#292).
const HISTORY_TOOLS = new Set(['log_interaction', 'read_history']);
const MAX_CLAIM = 4096; // the daemon leaves a longer claim out
function claimedWorkspace(message) {
  const args = message.params?.arguments;
  const named = typeof args?.workspace === 'string' && args.workspace.trim();
  const claim = named || override || process.env.CLAUDE_PROJECT_DIR || process.cwd();
  if (claim.length > MAX_CLAIM) return undefined;
  try {
    return encodeURIComponent(claim); // a header is ASCII
  } catch {
    return undefined; // a lone surrogate
  }
}
async function forward(message) {
  const hasId = Object.hasOwn(message, 'id');
  if (prefix && message.method === 'tools/call') {
    if (typeof message.params?.name !== 'string') {
      if (hasId) await send({ jsonrpc: '2.0', id: message.id, error: { code: -32602, message: 'Tool name required' } });
      return;
    }
    message.params.name = prefix + message.params.name;
  }
  if (prefix && /^(prompts|resources)\//.test(message.method)) {
    if (hasId) await send({ jsonrpc: '2.0', id: message.id, error: { code: -32601, message: 'This proxy view exposes tools only' } });
    return;
  }
  if (message.method === 'initialize') clientRoots = Boolean(message.params?.capabilities?.roots);
  if (message.method === 'notifications/roots/list_changed') named.clear();
  const tool = message.method === 'tools/call' ? message.params?.name : undefined;
  let workspace, refused;
  try {
    workspace = await workspaceFor(message);
  } catch (error) {
    if (!HISTORY_TOOLS.has(tool)) {
      if (hasId) await send({ jsonrpc: '2.0', id: message.id, error: { code: -32602, message: `Agents-Core refused the workspace: ${error.message}` } });
      return;
    }
    refused = /^workspace_(required|invalid|unsafe)\b/.exec(error.message)?.[0];
    process.stderr.write(`Agents-Core bridge: workspace refused (${error.message}); the turn goes to the fallback journal.\n`);
  }
  const claim = HISTORY_TOOLS.has(tool) && !workspace && !config.headers?.['X-Agents-Workspace']
    ? claimedWorkspace(message) : undefined;
  try {
    if (message.method === 'initialize') {
      // The upstream stateless transport cannot make server-to-client requests.
      message.params = { ...message.params, capabilities: {} };
      protocolVersion = message.params.protocolVersion || protocolVersion;
    }
    const response = await fetch(endpoint, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(120_000),
      headers: { ...config.headers, ...(workspace && { 'X-Agents-Workspace': workspace }),
        ...(claim && { 'X-Agents-Claimed-Workspace': claim }), ...(refused && { 'X-Agents-Workspace-Refused': refused }),
        ...(LEASE_TOOLS.has(tool) && { 'X-Agents-Lease': lease }), 'Content-Type': 'application/json',
        Accept: 'application/json, text/event-stream', 'MCP-Protocol-Version': protocolVersion },
      body: JSON.stringify(message),
    });
    if (!response.ok) throw new Error(`Daemon HTTP ${response.status}`);
    if (response.status === 202 || response.status === 204) return;
    if (!(response.headers.get('content-type') || '').includes('application/json')) {
      throw new Error('Expected stateless JSON response');
    }
    const result = await response.json();
    if (hasId) {
      if (result.id !== message.id) throw new Error('Mismatched response ID');
      if (message.method === 'initialize' && result.result?.protocolVersion) protocolVersion = result.result.protocolVersion;
      if (prefix && message.method === 'initialize' && result.result) {
        result.result.serverInfo = { ...result.result.serverInfo, name: alias };
        result.result.capabilities = { tools: result.result.capabilities?.tools || {} };
        result.result.instructions = `Tools for ${alias} through the shared Agents-Core daemon. Do not start another upstream server.`;
      }
      if (prefix && message.method === 'tools/list' && Array.isArray(result.result?.tools)) {
        result.result.tools = result.result.tools.filter(tool => tool.name?.startsWith(prefix))
          .map(tool => ({ ...tool, name: tool.name.slice(prefix.length) }));
      }
      await send(result);
    }
  } catch (error) {
    if (hasId) await send({ jsonrpc: '2.0', id: message.id, error: {
      code: -32000, message: 'Agents-Core unavailable or response uncertain; no automatic retry. Read state before repeating a write.',
    } });
    process.stderr.write('Agents-Core bridge: upstream request failed; not replayed.\n');
  }
  // Also after an uncertain answer: the call may have been accepted.
  if (LEASE_TOOLS.has(tool)) arm();
}
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of input) {
  if (!line.trim()) continue;
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    message = undefined;
  }
  // The client's answer to one of this bridge's own requests.
  if (message?.jsonrpc === '2.0' && !Object.hasOwn(message, 'method') && answers.has(message.id)) {
    const { resolve, reject, timer } = answers.get(message.id);
    answers.delete(message.id);
    clearTimeout(timer);
    if (message.error) reject(new Error(message.error.message || 'client error'));
    else resolve(message.result);
    continue;
  }
  if (!message || Array.isArray(message) || message.jsonrpc !== '2.0' || typeof message.method !== 'string') {
    await send({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Invalid JSON-RPC message' } });
    continue;
  }
  if (pending.size >= 32) {
    if (Object.hasOwn(message, 'id')) await send({ jsonrpc: '2.0', id: message.id, error: { code: -32000, message: 'busy' } });
    continue;
  }
  const task = forward(message);
  pending.add(task);
  task.finally(() => pending.delete(task));
}
await Promise.allSettled(pending);
leaving.abort();
clearTimeout(renewTimer);
await output;

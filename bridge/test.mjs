import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, readFile, writeFile, rm, realpath } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { once } from 'node:events';
import { createHmac } from 'node:crypto';

const ROOT_URI = pathToFileURL(resolve('/roots/a')).href;
const BRIDGE = new URL('./stdio.mjs', import.meta.url);
// A paced test runs a bridge whose default renewal wait is this and not 30 seconds.
const PACE_MS = 1000;
const PACED = { LEASE_INTERVAL_MS: PACE_MS };
// A scaled test runs a bridge, and a daemon, whose seconds are a hundredth of the real ones.
const SCALE = 100;
const SCALED = { LEASE_INTERVAL_MS: 30_000 / SCALE, LEASE_UNANSWERED_MS: 3_600_000 / SCALE };

// A copy of the bridge in `dir` whose named constants have these values, everything else as it is.
async function bridgeWith(dir, constants) {
  let source = await readFile(BRIDGE, 'utf8');
  for (const [name, value] of Object.entries(constants)) {
    const constant = new RegExp(`^const ${name} = [\\d_]+;`, 'gm');
    assert.equal(source.match(constant)?.length, 1, name);
    source = source.replace(constant, `const ${name} = ${value};`);
  }
  const copy = join(dir, 'stdio.mjs');
  await writeFile(copy, source);
  return copy;
}

test('stdio forwards concurrent IDs and notifications, suppresses callbacks, never retries', async () => {
  const seen = [];
  const server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    const message = JSON.parse(body); seen.push(message);
    assert.equal(request.headers.authorization, 'Bearer test');
    if (message.method === 'fail') { response.writeHead(503); response.end(); return; }
    if (!Object.hasOwn(message, 'id')) { response.writeHead(202); response.end(); return; }
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ jsonrpc: '2.0', id: message.id, result: { capabilities: {}, protocolVersion: '2025-11-25' } }));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const dir = await mkdtemp(join(tmpdir(), 'agents-bridge-'));
  try {
    const config = join(dir, 'config.json');
    await writeFile(config, JSON.stringify({ url: `http://127.0.0.1:${server.address().port}/mcp`, headers: { Authorization: 'Bearer test' } }), { mode: 0o600 });
    const child = spawn(process.execPath, [fileURLToPath(new URL('./stdio.mjs', import.meta.url)), config]);
    let output = '', errors = '';
    child.stdout.on('data', data => output += data);
    child.stderr.on('data', data => errors += data);
    for (const message of [
      { id: 'init', method: 'initialize', params: { capabilities: { sampling: {}, roots: {} } } },
      { method: 'notifications/initialized' }, { id: 0, method: 'tools/list' }, { id: 2, method: 'fail' },
    ]) child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
    child.stdin.end();
    const [code] = await once(child, 'exit');
    assert.equal(code, 0);
    const responses = output.trim().split('\n').map(JSON.parse);
    assert.equal(responses.length, 3);
    assert.deepEqual(seen.find(m => m.method === 'initialize').params.capabilities, {});
    assert.equal(seen.filter(m => m.method === 'fail').length, 1);
    assert.equal(responses.find(r => r.id === 2).error.code, -32000);
    assert.ok(!errors.includes('Bearer'));
  } finally {
    await new Promise(resolve => server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  }
});

// A fake daemon: /workspaces answers from `answer`, /mcp records each request's workspace header,
// and /cooperation/lease records the lease key it is asked to renew and answers from `renewal`;
// `closed` lists the renewals whose connection has closed.
async function fakeDaemon(answer, onCall = undefined, renewal = () => [200, { renewed: 1, renew_after: 0.05 }]) {
  const registrations = [], calls = [], renewals = [], times = [], order = [], closed = [];
  const server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    const message = JSON.parse(body);
    assert.equal(request.headers.authorization, 'Bearer test');
    if (request.url === '/workspaces') {
      registrations.push(message);
      const [status, reply] = await answer(message, registrations.length);
      response.writeHead(status, { 'content-type': 'application/json' });
      response.end(JSON.stringify(reply));
      return;
    }
    if (request.url === '/cooperation/lease') {
      times.push(performance.now());
      renewals.push(message.lease);
      order.push('renewal');
      const index = renewals.length;
      response.on('close', () => closed.push(index));
      const outcome = await renewal(index);
      if (!outcome) { request.socket.destroy(); return; } // no answer at all
      const [status, reply] = outcome;
      response.writeHead(status, { 'content-type': 'application/json' });
      response.end(JSON.stringify(reply));
      return;
    }
    const call = { message, workspace: request.headers['x-agents-workspace'], lease: request.headers['x-agents-lease'],
      claimed: request.headers['x-agents-claimed-workspace'], refused: request.headers['x-agents-workspace-refused'] };
    calls.push(call);
    order.push(message.params?.name ?? message.method);
    await onCall?.(call);
    if (!Object.hasOwn(message, 'id')) { response.writeHead(202); response.end(); return; }
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ jsonrpc: '2.0', id: message.id, result: {} }));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  return { server, registrations, calls, renewals, times, order, closed, url: `http://127.0.0.1:${server.address().port}/mcp` };
}

// A client that declares roots and answers roots/list; nested message arrays run concurrently,
// and a function among the messages is a step awaited between them. With `constants` it runs a
// copy of the bridge in which these constants have the values given.
async function session(daemon, settings, messages, env = {}, cwd = undefined, capabilities = { roots: { listChanged: true } }, roots = [{ uri: ROOT_URI }],
  constants = undefined) {
  const dir = await mkdtemp(join(tmpdir(), 'agents-bridge-'));
  try {
    const config = join(dir, 'config.json');
    await writeFile(config, JSON.stringify({ url: daemon.url, headers: { Authorization: 'Bearer test' }, ...settings }), { mode: 0o600 });
    const environment = { ...process.env, AGENTS_CLIENT_REPO_ROOT: undefined, ...env };
    for (const [key, value] of Object.entries(environment)) if (value === undefined) delete environment[key];
    const child = spawn(process.execPath, [constants ? await bridgeWith(dir, constants) : fileURLToPath(BRIDGE), config],
      { env: environment, cwd });
    const responses = new Map(), waiters = new Map();
    let rootsAsked = 0, buffer = '';
    child.stdout.on('data', data => {
      buffer += data;
      for (let end; (end = buffer.indexOf('\n')) >= 0; buffer = buffer.slice(end + 1)) {
        const message = JSON.parse(buffer.slice(0, end));
        if (message.method === 'roots/list') {
          rootsAsked++;
          child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, result: { roots: typeof roots === 'function' ? roots() : roots } }) + '\n');
        } else {
          responses.set(message.id, message);
          waiters.get(message.id)?.();
          waiters.delete(message.id);
        }
      }
    });
    const write = message => child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
    const answered = id => responses.has(id) ? Promise.resolve() : new Promise(resolve => waiters.set(id, resolve));
    write({ id: 'init', method: 'initialize', params: { capabilities } });
    await answered('init');
    let failed;
    try {
      for (const entry of messages) {
        if (typeof entry === 'function') { await entry(); continue; }
        const batch = Array.isArray(entry) ? entry : [entry];
        for (const message of batch) write(message);
        await Promise.all(batch.map(message => answered(message.id)));
      }
    } catch (error) {
      failed = error; // a step's assertion: end the bridge first, or the test would hang instead of failing
    }
    child.stdin.end();
    const [code] = await once(child, 'exit');
    if (failed) throw failed;
    assert.equal(code, 0);
    const header = id => daemon.calls.find(call => call.message.id === id)?.workspace;
    const claimed = id => daemon.calls.find(call => call.message.id === id)?.claimed;
    const refused = id => daemon.calls.find(call => call.message.id === id)?.refused;
    return { responses, rootsAsked, header, claimed, refused };
  } finally {
    await new Promise(resolve => daemon.server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  }
}

const call = (id, workspace, workspace_signature = undefined) => ({
  id, method: 'tools/call', params: {
    name: 'log_interaction',
    arguments: { ...(workspace ? { workspace } : {}), ...(workspace_signature ? { workspace_signature } : {}) },
  },
});

// #900: only the model's own calls used to keep a cooperation participant live, and a model makes
// none while one of its tools runs. The bridge lives as long as its client, so it renews instead.
const cooperation = (id, name) => ({ id, method: 'tools/call', params: { name, arguments: {} } });
async function renewed(daemon, count, timeout = 8_000) {
  const deadline = Date.now() + timeout;
  while (daemon.renewals.length < count && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 10));
  return daemon.renewals.length >= count;
}
const unbound = async () => [200, { workspace_id: 'unused' }];

test('a cooperation call starts renewals under this process key', async () => {
  // The daemon names the interval; an answer it cannot mean keeps the last one.
  const answers = [0.05, 10000, 'soon', null, -1];
  const daemon = await fakeDaemon(unbound, undefined,
    count => [200, { renewed: 1, renew_after: answers[Math.min(count, answers.length) - 1] }]);
  await session(daemon, {}, [call(1), cooperation(2, 'cooperation_register'),
    async () => assert.ok(await renewed(daemon, 6), JSON.stringify(daemon.order))], {}, undefined, {});
  const lease = daemon.calls.find(item => item.message.id === 2).lease;
  assert.match(lease, /^[A-Za-z0-9_-]{43}$/);
  // One key for the whole process, on every renewal, and on no call but those that bind it.
  assert.deepEqual([...new Set(daemon.renewals)], [lease]);
  assert.deepEqual(daemon.calls.filter(item => item.message.id !== 2).map(item => item.lease), [undefined, undefined]);
  // Nothing is renewed for a session that has made no cooperation call.
  assert.deepEqual(daemon.order.slice(0, daemon.order.indexOf('renewal')), ['initialize', 'log_interaction', 'cooperation_register']);
  const other = await fakeDaemon(unbound);
  await session(other, {}, [cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(other, 1))], {}, undefined, {});
  assert.notEqual(other.renewals[0], lease);
});

test('a refused renewal stops until the next cooperation call', async () => {
  const daemon = await fakeDaemon(unbound, undefined, () => [409, { error: 'unauthorized_actor' }]);
  await session(daemon, {}, [
    cooperation(1, 'cooperation_register'), async () => assert.ok(await renewed(daemon, 1)),
    // The loop has ended: another round trip and a wait of several intervals bring none.
    call(2), async () => assert.equal(await renewed(daemon, 2, 500), false, JSON.stringify(daemon.order)),
    cooperation(3, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2)),
    async () => assert.equal(await renewed(daemon, 3, 500), false, JSON.stringify(daemon.order)),
  ], {}, undefined, {});
});

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
// Waits until `count` renewals have come at the default pace and returns how many came before it
// began, at the first renewal after the first `since` that came `gap` ms or more after the one
// before. Every later renewal has to keep that pace: one that comes sooner fails, and so does a loop
// that stops too early. A test that holds a renewal back passes `since`, so that the time it held
// one is not read as the pace.
async function paced(daemon, count = 2, since = 0, gap = 0.9 * PACE_MS, timeout = 8_000) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const gaps = daemon.times.slice(1).map((time, index) => time - daemon.times[index]);
    const first = gaps.findIndex((value, index) => index >= since && value >= gap);
    if (first >= 0) {
      assert.ok(gaps.slice(first).every(value => value >= gap), `a renewal came before the default pace: ${gaps}`);
      if (gaps.length - first >= count) return first + 1;
    }
    assert.ok(Date.now() < deadline, `renewals did not go on at the default pace: ${gaps} ${JSON.stringify(daemon.order)}`);
    await pause(10);
  }
}
// Waits until the renewals stop and returns how many there were; fails if they do not.
async function settled(daemon, quiet = 500, timeout = 8_000) {
  const deadline = Date.now() + timeout;
  let seen = -1;
  while (seen !== daemon.renewals.length && Date.now() < deadline) {
    seen = daemon.renewals.length;
    await pause(quiet);
  }
  assert.equal(daemon.renewals.length, seen, `renewals did not stop: ${JSON.stringify(daemon.order)}`);
  return seen;
}

test('renewals reach the daemon inside its window after an outage', async () => {
  // Scaled 1:100. The start that ends an outage gives every participant 120 seconds to reconnect
  // (#901). A model inside one tool call makes no call in them, so the bridge must still be asking,
  // however long ago its participants' time by the last answer ran out.
  for (const outage of [135, 600]) {
    let away = false, before, asked;
    const daemon = await fakeDaemon(unbound, undefined, count => {
      if (away) return count % 2 ? [503, { error: 'draining' }] : undefined; // a daemon that drains or starts, or no answer at all
      return [200, { renewed: 1, renew_after: 30 / SCALE, renew_for: 120 / SCALE, live_for: 120 / SCALE }];
    });
    await session(daemon, {}, [
      cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2)),
      async () => {
        away = true;
        before = daemon.renewals.length;
        await pause(outage * 1000 / SCALE);
        asked = daemon.renewals.length;
        away = false;
        assert.ok(await renewed(daemon, asked + 1, 120_000 / SCALE), `${outage}: ${JSON.stringify(daemon.order)}`);
        assert.ok(await renewed(daemon, asked + 3), `${outage}: ${JSON.stringify(daemon.order)}`);
      },
    ], {}, undefined, {}, undefined, SCALED);
    // The outage cost one request for every 30 seconds of it.
    assert.ok(asked > before && asked - before <= Math.floor(outage / 30) + 1, `${outage}: ${asked - before}`);
  }
});

test('a refusal after an outage ends the renewals at once', async () => {
  // Scaled 1:100. Nobody is live any more when the daemon is back after 150 seconds.
  const daemon = await fakeDaemon(unbound, undefined, count => count === 1
    ? [200, { renewed: 1, renew_after: 30 / SCALE, renew_for: 120 / SCALE, live_for: 120 / SCALE }]
    : count < 7 ? [503, { error: 'starting' }] : [409, { error: 'unauthorized_actor' }]);
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 7), JSON.stringify(daemon.order)),
    async () => assert.equal(await renewed(daemon, 8, 1000), false, JSON.stringify(daemon.order)),
  ], {}, undefined, {}, undefined, SCALED);
});

test('unanswered renewals end at the bound counted from the last answer', async () => {
  // A daemon that is gone for good is asked until no renewal could help any more, here 1.5 seconds,
  // and then no longer. Every answer starts that time anew.
  const daemon = await fakeDaemon(unbound, undefined, count => count <= 8
    ? [200, { renewed: 1, renew_after: 0.1, renew_for: 0.4, live_for: 0.4 }] : [503, { error: 'draining' }]);
  let ended;
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'),
    async () => {
      ended = await settled(daemon);
      const askedFor = daemon.times.at(-1) - daemon.times[7];
      assert.ok(askedFor > 1000 && askedFor < 2500, `${askedFor} ${JSON.stringify(daemon.order)}`);
    },
    // The model's next cooperation call starts over.
    cooperation(2, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, ended + 1)),
  ], {}, undefined, {}, undefined, { LEASE_INTERVAL_MS: 100, LEASE_UNANSWERED_MS: 1500 });
});

test('a cooperation call gives unanswered renewals the whole bound again', async () => {
  // The call may have bound a participant that renewals can carry for as long.
  const daemon = await fakeDaemon(unbound, undefined, () => [503, { error: 'draining' }]);
  let called;
  await session(daemon, {}, [
    cooperation(1, 'cooperation_register'), () => pause(1000),
    cooperation(2, 'cooperation_apply'),
    async () => {
      called = performance.now();
      await settled(daemon);
      const askedFor = daemon.times.at(-1) - called;
      assert.ok(askedFor > 1000 && askedFor < 2500, `${askedFor} ${JSON.stringify(daemon.order)}`);
    },
  ], {}, undefined, {}, undefined, { LEASE_INTERVAL_MS: 100, LEASE_UNANSWERED_MS: 1500 });
});

test('a cooperation call right after the last unanswered renewal starts over', async () => {
  // The second renewal is the last one, past a bound of half a second. A loop that still waited out
  // an interval after it would swallow the call.
  const daemon = await fakeDaemon(unbound, undefined, count => count === 1
    ? [200, { renewed: 1, renew_after: 1, renew_for: 0.5, live_for: 0.5 }] : [503, { error: 'draining' }]);
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2)),
    cooperation(2, 'cooperation_apply'),
    async () => assert.ok(await renewed(daemon, 3), JSON.stringify(daemon.order)),
  ], {}, undefined, {}, undefined, { LEASE_UNANSWERED_MS: 500 });
});

test('a cooperation call does not hurry unanswered renewals', async () => {
  // The second renewal goes unanswered only after the time the first answer named for its short
  // interval is over, and after a second call: the loop goes on at the default interval. A running
  // loop only counts the next call too, so that one starts no renewal at once either.
  let cross;
  const crossed = new Promise(resolve => { cross = resolve; });
  const daemon = await fakeDaemon(unbound, undefined, async count => {
    if (count === 2) { await crossed; return [503, { error: 'draining' }]; }
    return count === 1 ? [200, { renewed: 1, renew_after: 0.05, renew_for: 0.3, live_for: 0.3 }] : [503, { error: 'draining' }];
  });
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2)), () => pause(400),
    cooperation(2, 'cooperation_apply'), async () => cross(),
    async () => assert.equal(await paced(daemon, 2, 1), 2, JSON.stringify(daemon.order)),
    cooperation(3, 'cooperation_apply'),
    async () => assert.equal(await paced(daemon, daemon.renewals.length, 1), 2, JSON.stringify(daemon.order)),
  ], {}, undefined, {}, undefined, PACED);
});

test('a short interval without a time to hold ends with its answer', async () => {
  // An answer that names a short interval and no usable time for it must not set the pace of the
  // hour in which nobody answers: the first unanswered renewal is followed at the default one.
  for (const held of [{}, { renew_for: 10000 }]) {
    const daemon = await fakeDaemon(unbound, undefined, count => count === 1
      ? [200, { renewed: 0, renew_after: 0.05, live_for: 3, ...held }] : [503, { error: 'draining' }]);
    await session(daemon, {}, [
      cooperation(1, 'cooperation_apply'),
      async () => assert.equal(await paced(daemon, 1), 2, `${JSON.stringify(held)} ${JSON.stringify(daemon.order)}`),
    ], {}, undefined, {}, undefined, PACED);
  }
});

test('a short interval lasts only for the renew_for its answer names', async () => {
  // Beside a longer-lived participant, an answer names a short wait for a held-out one near its end
  // and a long live_for. Unanswered renewals keep that wait for its renew_for, and go at the default
  // pace once it is over, although live_for is not.
  const daemon = await fakeDaemon(unbound, undefined, count => count === 1
    ? [200, { renewed: 1, renew_after: 0.05, renew_for: 0.4, live_for: 3 }] : [503, { error: 'draining' }]);
  let quick;
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2)),
    async () => { quick = await paced(daemon, 1); assert.ok(quick >= 3 && quick < 20, JSON.stringify(daemon.order)); },
    cooperation(2, 'cooperation_apply'),
    async () => assert.equal(await paced(daemon, daemon.renewals.length - quick + 2), quick, JSON.stringify(daemon.order)),
  ], {}, undefined, {}, undefined, PACED);
});

test('a slow answer does not put off the next renewal', async () => {
  // The daemon decides renew_after on the answer's way: counted from when the answer arrives, a
  // slow one would push the next renewal past the deadline a short wait was named for.
  const daemon = await fakeDaemon(unbound, undefined, async count => {
    if (count === 1) await pause(1500);
    return [200, { renewed: 1, renew_after: 2, renew_for: 60, live_for: 60 }];
  });
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2), JSON.stringify(daemon.order)),
  ], {}, undefined, {});
  const gap = daemon.times[1] - daemon.times[0];
  assert.ok(gap > 1800 && gap < 3000, String(gap));
});

test('a renewal answer the bridge does not read frees its connection', async () => {
  // Far more than any socket buffers: unread, this answer would hold its connection until exit.
  const daemon = await fakeDaemon(unbound, undefined, count => count === 1
    ? [200, { renewed: 1, renew_after: 0.05, live_for: 0.2 }] : [503, { error: 'x'.repeat(32 * 1024 * 1024) }]);
  await session(daemon, {}, [
    cooperation(1, 'cooperation_apply'), async () => assert.ok(await renewed(daemon, 2)),
    async () => {
      const deadline = Date.now() + 5_000;
      while (!daemon.closed.includes(2) && Date.now() < deadline) await pause(20);
      assert.ok(daemon.closed.includes(2), JSON.stringify(daemon.closed));
    },
  ], {}, undefined, {});
});

test('a refusal that crosses a cooperation call asks again at once', async () => {
  // The daemon decided the refusal before the second call bound a participant, and answers
  // it only after that call: the bridge must not take it as the last word.
  let cross;
  const crossed = new Promise(resolve => { cross = resolve; });
  const daemon = await fakeDaemon(unbound, undefined, async count => {
    if (count === 1) await crossed;
    return [409, { error: 'unauthorized_actor' }];
  });
  await session(daemon, {}, [
    cooperation(1, 'cooperation_register'), async () => assert.ok(await renewed(daemon, 1)),
    cooperation(2, 'cooperation_apply'), async () => cross(),
    async () => assert.ok(await renewed(daemon, 2), JSON.stringify(daemon.order)),
    // That second refusal crossed nothing, so it ends the renewals.
    async () => assert.equal(await renewed(daemon, 3, 500), false, JSON.stringify(daemon.order)),
  ], {}, undefined, {});
});

test('forwarded standalone hooks retain installation-scoped native authentication', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'agents-native-key-'));
  const config = join(dir, 'native.json');
  const workspace = await realpath(dir);
  const proof = createHmac('sha256', 'native-test-secret').update('workspace:' + workspace).digest('hex');
  try {
    const installation = await realpath(fileURLToPath(new URL('../', import.meta.url)));
    for (const [root, accepted] of [[installation, true], [dir, false]]) {
      await writeFile(config, JSON.stringify({ transport: 'stdio', installation: root,
        headers: { Authorization: 'Bearer native-test-secret' } }), { mode: 0o600 });
      const daemon = await fakeDaemon(async () => [200, { workspace_id: 'native-workspace' }]);
      await session(daemon, { workspace: 'auto' }, [call('signed', workspace, proof)],
        { AGENTS_WORKSPACE_AUTH_CONFIG: config }, dir, {});
      assert.equal(daemon.registrations.some(item => item.origin === 'hook'), accepted);
      assert.equal(Object.hasOwn(daemon.calls.find(item => item.message.id === 'signed').message.params.arguments, 'workspace_signature'), false);
      assert.equal(Object.hasOwn(daemon.calls.find(item => item.message.id === 'signed').message.params.arguments, 'workspace'), !accepted);
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('alias compatibility view filters tools and maps calls without exposing native tools', async () => {
  const seen = [];
  const server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    const message = JSON.parse(body); seen.push(message);
    let result = {};
    if (message.method === 'initialize') result = {
      protocolVersion: '2025-11-25', serverInfo: { name: 'Agents-Core', version: 'test' },
      capabilities: { tools: {}, prompts: {}, resources: {} }, instructions: 'native instructions',
    };
    if (message.method === 'tools/list') result = { tools: [
      { name: 'log_interaction', inputSchema: { type: 'object' } },
      { name: 'other__identity', inputSchema: { type: 'object' } },
      { name: 'example__code_execute_readonly', inputSchema: { type: 'object' } },
    ] };
    if (message.method === 'tools/call') result = { content: [{ type: 'text', text: 'answer' }], isError: false };
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ jsonrpc: '2.0', id: message.id, result }));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const daemon = { server, url: `http://127.0.0.1:${server.address().port}/mcp`, calls: [] };
  const { responses } = await session(daemon, { alias: 'example' }, [
    { id: 1, method: 'tools/list' },
    { id: 2, method: 'tools/call', params: { name: 'code_execute_readonly', arguments: { script: 'return 4' } } },
    { id: 3, method: 'prompts/list' },
  ]);
  assert.equal(responses.get('init').result.serverInfo.name, 'example');
  assert.deepEqual(Object.keys(responses.get('init').result.capabilities), ['tools']);
  assert.equal(responses.get('init').result.instructions.includes('native instructions'), false);
  assert.deepEqual(responses.get(1).result.tools.map(tool => tool.name), ['code_execute_readonly']);
  assert.equal(seen.find(message => message.method === 'tools/call').params.name, 'example__code_execute_readonly');
  assert.equal(responses.get(2).result.content[0].text, 'answer');
  assert.equal(responses.get(3).error.code, -32601);
  assert.equal(seen.some(message => message.method === 'prompts/list'), false);
});

test('auto workspace: the session directory names every request, retried while the daemon is not up', async () => {
  const daemon = await fakeDaemon((message, count) => {
    if (count === 1) return [503, {}]; // the daemon is still starting
    if (message.path === '/outside') return [400, { error: 'workspace_invalid', message: 'outside the roots' }];
    return [200, { workspace_id: message.roots ? 'named-id' : 'session-id', root: message.path }];
  });
  const { responses, rootsAsked, header } = await session(daemon, { workspace: 'auto' },
    [{ id: 'list', method: 'tools/list' }, call('named', '/named'), call('outside', '/outside')],
    { CLAUDE_PROJECT_DIR: '/session' });
  const named = { path: '/session', origin: 'CLAUDE_PROJECT_DIR' };
  assert.deepEqual(daemon.registrations, [named, named,
    { path: '/named', roots: [ROOT_URI] }, { path: '/outside', roots: [ROOT_URI] }]);
  assert.equal(rootsAsked, 2);
  assert.equal(header('init'), undefined);
  assert.equal(header('list'), 'session-id');
  assert.equal(header('named'), 'named-id');
  // A per-session bridge falls back to its own project when a named workspace is refused.
  assert.equal(header('outside'), 'session-id');
  assert.ok(!responses.get('outside').error);
  assert.deepEqual(daemon.calls.find(c => c.message.id === 'init').message.params.capabilities, {});
});

const describe = (id, workspace) => ({ id, method: 'tools/call', params: { name: 'describe_repo', arguments: { workspace } } });

test('a shared bridge refuses a call whose workspace lies outside the roots', async () => {
  const daemon = await fakeDaemon(message => message.path === '/outside'
    ? [400, { error: 'workspace_invalid', message: 'outside the roots' }]
    : [200, { workspace_id: 'named-id', root: message.path }]);
  const { responses, header } = await session(daemon, {}, [describe('named', '/named'), describe('outside', '/outside')]);
  assert.deepEqual(daemon.registrations.map(r => r.path), ['/named', '/outside']);
  assert.equal(header('named'), 'named-id');
  assert.ok(!daemon.calls.some(c => c.message.id === 'outside'));
  assert.equal(responses.get('outside').error.code, -32602);
  assert.match(responses.get('outside').error.message, /workspace_invalid: outside the roots/);
});

test('history uses a unique client root automatically and retains refused claims (#292)', async () => {
  // The daemon keeps such a turn in its fallback journal; the claim is metadata, never a target.
  const daemon = await fakeDaemon(message => message.path === '/outside'
    ? [400, { error: 'workspace_invalid', message: 'outside the roots' }]
    : [200, { workspace_id: 'named-id', root: message.path }]);
  const read = { id: 'read', method: 'tools/call', params: { name: 'read_history', arguments: {} } };
  const long = call('long', '/' + 'a'.repeat(5000));
  const { responses, header, claimed, refused } = await session(daemon, {},
    [call('outside', '/outside'), call('plain'), read, describe('describe'), long,
     { id: 'list', method: 'tools/list' }, call('named', '/named')],
    { CLAUDE_PROJECT_DIR: '/projects/ünicode dir' });
  assert.ok(!responses.get('outside').error);
  assert.equal(header('outside'), undefined);
  assert.equal(decodeURIComponent(claimed('outside')), '/outside');
  assert.equal(refused('outside'), 'workspace_invalid'); // why, for the turn's metadata
  // Without a workspace argument, the session's directory; percent-encoded, as a header must be ASCII.
  assert.equal(header('plain'), 'named-id');
  assert.equal(claimed('plain'), undefined);
  assert.equal(refused('plain'), undefined);
  assert.equal(header('read'), 'named-id');
  assert.equal(claimed('read'), undefined);
  // Only history calls carry a claim; one too long for any directory is left out, the call goes on.
  assert.equal(claimed('describe'), undefined);
  assert.equal(claimed('long'), undefined);
  assert.ok(!responses.get('long').error);
  assert.equal(claimed('list'), undefined);
  assert.equal(header('named'), 'named-id');
  assert.equal(claimed('named'), undefined); // a resolved workspace claims nothing
});

test('shared bridge follows unique roots per call and never pins an ambiguous root set', async () => {
  const daemon = await fakeDaemon(message => [200, { workspace_id: message.path, root: message.path }]);
  const sets = [['/empty/a'], ['/empty/a', '/empty/b'], ['/empty/b']].map(paths => paths.map(path => pathToFileURL(resolve(path)).href));
  const { header, responses, rootsAsked } = await session(daemon, {},
    [describe('a'), describe('ambiguous'), describe('b')], {}, undefined,
    { roots: { listChanged: true } }, () => sets.shift().map(uri => ({ uri })));
  assert.equal(header('a'), resolve('/empty/a'));
  assert.equal(header('ambiguous'), undefined);
  assert.ok(!responses.get('ambiguous').error); // repository enforcement stays with the daemon
  assert.equal(header('b'), resolve('/empty/b'));
  assert.equal(rootsAsked, 3);
});

test('persona tools still route when several client roots are open', async () => {
  const daemon = await fakeDaemon(message => [200, { workspace_id: message.path }]);
  const { responses, header } = await session(daemon, {}, [{ id: 'route', method: 'tools/call',
    params: { name: 'route_and_load', arguments: { query: 'hello', protocol_version: 2 } } }],
    {}, undefined, { roots: {} }, [{ uri: ROOT_URI }, { uri: pathToFileURL(resolve('/roots/b')).href }]);
  assert.ok(!responses.get('route').error);
  assert.equal(header('route'), undefined);
  assert.equal(daemon.registrations.length, 0);
});

test('a signed hook registration cannot authorize a later unsigned call outside MCP roots', async () => {
  const daemon = await fakeDaemon(message => message.roots
    ? [400, { error: 'workspace_invalid', message: 'outside roots' }]
    : [200, { workspace_id: 'signed-id', root: message.path }]);
  const workspace = '/outside';
  const signature = createHmac('sha256', 'test').update('workspace:' + workspace).digest('hex');
  const { header, responses } = await session(daemon, {},
    [call('signed', workspace, signature), describe('unsigned', workspace)]);
  assert.equal(header('signed'), 'signed-id');
  assert.equal(header('unsigned'), undefined);
  assert.equal(responses.get('unsigned').error.code, -32602);
});

test('a pinned bridge never sends a claim', async () => {
  const daemon = await fakeDaemon(() => [500, {}]);
  const { header, claimed } = await session(daemon, { headers: { Authorization: 'Bearer test', 'X-Agents-Workspace': 'pinned-id' } },
    [call('logged')], {}, undefined, {});
  assert.equal(header('logged'), 'pinned-id');
  assert.equal(claimed('logged'), undefined);
});

test('auto workspace without CLAUDE_PROJECT_DIR reports its cwd as a launch directory', async () => {
  const daemon = await fakeDaemon(message => [200, { workspace_id: 'cwd-id', root: message.path }]);
  const cwd = await mkdtemp(join(tmpdir(), 'agents-bridge-cwd-'));
  try {
    const { header } = await session(daemon, { workspace: 'auto' }, [{ id: 'list', method: 'tools/list' }],
      { CLAUDE_PROJECT_DIR: undefined }, cwd);
    // No origin: the daemon then requires a .git or CLAUDE.md, as it does for a stdio server's cwd.
    assert.equal(daemon.registrations.length, 1);
    assert.deepEqual(Object.keys(daemon.registrations[0]), ['path']);
    assert.equal(await realpath(daemon.registrations[0].path), await realpath(cwd));
    assert.equal(header('list'), 'cwd-id');
  } finally {
    await rm(cwd, { recursive: true, force: true });
  }
});

test('auto workspace: AGENTS_CLIENT_REPO_ROOT names the session and decides alone', async () => {
  const daemon = await fakeDaemon(message => [200, { workspace_id: 'override-id', root: message.path }]);
  const signature = createHmac('sha256', 'test').update('workspace:/signed').digest('hex');
  const { header, rootsAsked } = await session(daemon, { workspace: 'auto' },
    [{ id: 'list', method: 'tools/list' }, call('named', '/named'), call('signed', '/signed', signature)],
    { AGENTS_CLIENT_REPO_ROOT: '/override', CLAUDE_PROJECT_DIR: '/session' });
  // As in a stdio server: neither CLAUDE_PROJECT_DIR nor a tool call's workspace changes it.
  assert.deepEqual(daemon.registrations, [{ path: resolve('/override'), origin: 'AGENTS_CLIENT_REPO_ROOT' }]);
  assert.equal(rootsAsked, 0);
  for (const id of ['list', 'named', 'signed']) assert.equal(header(id), 'override-id');
  assert.ok(!('workspace_signature' in daemon.calls.find(c => c.message.id === 'signed').message.params.arguments));
});

test('a relative AGENTS_CLIENT_REPO_ROOT counts from the bridge directory, not the daemon one', async () => {
  const cwd = await realpath(await mkdtemp(join(tmpdir(), 'agents-bridge-cwd-')));
  try {
    for (const [value, expected] of [['sub', join(cwd, 'sub')], ['~', homedir()]]) {
      const daemon = await fakeDaemon(message => [200, { workspace_id: 'override-id', root: message.path }]);
      await session(daemon, { workspace: 'auto' }, [{ id: 'list', method: 'tools/list' }],
        { AGENTS_CLIENT_REPO_ROOT: value }, cwd);
      assert.deepEqual(daemon.registrations, [{ path: resolve(expected), origin: 'AGENTS_CLIENT_REPO_ROOT' }]);
    }
  } finally {
    await rm(cwd, { recursive: true, force: true });
  }
});

test('signed workspace: a tool call with valid workspace_signature registers without roots and without cwd', async () => {
  const daemon = await fakeDaemon(message => [200, { workspace_id: message.path === '/signed/project' ? 'signed-id' : 'session-id', root: message.path }]);
  const signature = createHmac('sha256', 'test').update('workspace:/signed/project').digest('hex');
  // Client declares empty capabilities (no roots), runs in a shared bridge (no per-session cwd registration).
  const { header, responses } = await session(daemon, {},
    [call('tool-1', '/signed/project', signature)],
    { CLAUDE_PROJECT_DIR: undefined }, undefined, {});
  assert.equal(daemon.registrations.length, 1);
  assert.deepEqual(daemon.registrations[0], { path: '/signed/project', origin: 'hook' });
  assert.equal(header('tool-1'), 'signed-id');
  assert.ok(!responses.get('tool-1').error);
  // Both authenticated hint fields are consumed before strict tool validation.
  const forwardedCall = daemon.calls.find(c => c.message.id === 'tool-1');
  assert.equal(forwardedCall.message.params.arguments.workspace, undefined);
  assert.equal(forwardedCall.message.params.arguments.workspace_signature, undefined);
});

test('signed workspace replaces a refused auto cwd and follows authenticated workspace switches', async () => {
  const daemon = await fakeDaemon(message => message.origin === 'hook'
    ? [200, { workspace_id: message.path, root: message.path }]
    : [400, { error: 'workspace_unsafe', message: 'refused launch directory' }]);
  const signature = path => createHmac('sha256', 'test').update('workspace:' + path).digest('hex');
  const { header, rootsAsked } = await session(daemon, { workspace: 'auto' }, [
    call('first', '/project/first', signature('/project/first')),
    { id: 'first-list', method: 'tools/list' }, call('first-unsigned'),
    call('second', '/project/second', signature('/project/second')),
    { id: 'second-list', method: 'tools/list' }, call('second-unsigned'),
  ], { CLAUDE_PROJECT_DIR: undefined }, '/', {});
  assert.deepEqual(daemon.registrations, [
    { path: resolve('/') },
    { path: '/project/first', origin: 'hook' },
    { path: '/project/second', origin: 'hook' },
  ]);
  assert.equal(header('init'), undefined);
  for (const id of ['first', 'first-list', 'first-unsigned']) assert.equal(header(id), '/project/first');
  for (const id of ['second', 'second-list', 'second-unsigned']) assert.equal(header(id), '/project/second');
  assert.equal(rootsAsked, 0);
});

test('concurrent signed workspace switches retain the newer authenticated request', async () => {
  let secondForwarded;
  const secondCall = new Promise(resolve => { secondForwarded = resolve; });
  const daemon = await fakeDaemon(async message => {
    if (message.origin !== 'hook') return [400, { error: 'workspace_unsafe', message: 'refused launch directory' }];
    // B has published its session binding before its /mcp request is observed.
    if (message.path === '/project/first') await secondCall;
    return [200, { workspace_id: message.path, root: message.path }];
  }, ({ message }) => { if (message.id === 'second') secondForwarded(); });
  const signature = path => createHmac('sha256', 'test').update('workspace:' + path).digest('hex');
  const { header, rootsAsked, responses } = await session(daemon, { workspace: 'auto' }, [
    [call('first', '/project/first', signature('/project/first')),
      call('second', '/project/second', signature('/project/second'))],
    { id: 'list', method: 'tools/list' }, call('unsigned'),
  ], { CLAUDE_PROJECT_DIR: undefined }, '/', {});
  assert.deepEqual(daemon.registrations.map(request => request.path).sort(), [resolve('/'), '/project/first', '/project/second'].sort());
  assert.equal(header('init'), undefined);
  assert.equal(header('first'), '/project/first');
  for (const id of ['second', 'list', 'unsigned']) {
    assert.equal(header(id), '/project/second');
    assert.ok(!responses.get(id).error);
  }
  assert.equal(rootsAsked, 0);
});

test('a pending transient cwd refusal cannot clear a published signed session', async () => {
  let retryStarted, signedForwarded, launchRegistrations = 0;
  const retry = new Promise(resolve => { retryStarted = resolve; });
  const signedCall = new Promise(resolve => { signedForwarded = resolve; });
  const daemon = await fakeDaemon(async message => {
    if (message.origin === 'hook') {
      await retry;
      return [200, { workspace_id: 'signed-id', root: message.path }];
    }
    if (++launchRegistrations === 2) {
      retryStarted();
      // The cwd retry fails only after the signed binding has been published.
      await signedCall;
    }
    return [503, {}];
  }, ({ message }) => { if (message.id === 'signed') signedForwarded(); });
  const signature = createHmac('sha256', 'test').update('workspace:/signed/project').digest('hex');
  const { header, rootsAsked } = await session(daemon, { workspace: 'auto' }, [
    [{ id: 'pending-cwd', method: 'tools/list' }, call('signed', '/signed/project', signature)],
    { id: 'list', method: 'tools/list' }, call('unsigned'),
  ], { CLAUDE_PROJECT_DIR: undefined }, '/', {});
  assert.equal(launchRegistrations, 2);
  assert.equal(header('init'), undefined);
  assert.equal(header('pending-cwd'), undefined);
  for (const id of ['signed', 'list', 'unsigned']) assert.equal(header(id), 'signed-id');
  assert.equal(rootsAsked, 0);
});

test('a refused signed workspace leaves the auto session binding intact', async () => {
  const daemon = await fakeDaemon(message => message.path === '/refused'
    ? [400, { error: 'workspace_unsafe', message: 'unsafe workspace' }]
    : [200, { workspace_id: 'session-id', root: message.path }]);
  const signature = createHmac('sha256', 'test').update('workspace:/refused').digest('hex');
  const { header } = await session(daemon, { workspace: 'auto' },
    [call('refused', '/refused', signature), { id: 'list', method: 'tools/list' }],
    { CLAUDE_PROJECT_DIR: '/session' }, undefined, {});
  assert.equal(header('refused'), 'session-id');
  assert.equal(header('list'), 'session-id');
});

test('invalid workspace_signature is rejected and stripped, falling back without registering', async () => {
  const daemon = await fakeDaemon(message => [200, { workspace_id: 'bad-id', root: message.path }]);
  // In a shared bridge without roots, an invalid signature must not register the forged path.
  const { header } = await session(daemon, {},
    [call('tool-bad', '/forged/path', '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef')],
    { CLAUDE_PROJECT_DIR: undefined }, undefined, {});
  // Daemon never received a registration for the forged path
  assert.equal(daemon.registrations.length, 0);
  assert.equal(header('tool-bad'), undefined);
  // workspace_signature was still stripped before forwarding
  const forwardedCall = daemon.calls.find(c => c.message.id === 'tool-bad');
  assert.equal(forwardedCall.message.params.arguments.workspace_signature, undefined);
});

test('antigravity hook signs workspacePaths for lazy and eager tool calls', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'agents-hook-test-'));
  try {
    const config = join(dir, 'config.json');
    await writeFile(config, JSON.stringify({
      url: 'http://127.0.0.1:8765/mcp',
      headers: { Authorization: 'Bearer test' },
    }), { mode: 0o600 });
    const runHook = payload => new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [fileURLToPath(new URL('./antigravity_hook.mjs', import.meta.url)), config]);
      let out = '', err = '';
      child.stdout.on('data', d => out += d);
      child.stderr.on('data', d => err += d);
      child.on('close', code => code === 0 ? resolve(JSON.parse(out)) : reject(new Error(err || `Exit ${code}`)));
      child.stdin.end(typeof payload === 'string' ? payload : JSON.stringify(payload));
    });

    const expectedSig = createHmac('sha256', 'test').update('workspace:/my/test/repo').digest('hex');

    // 1. Lazy tool call (call_mcp_tool)
    const lazyRes = await runHook({
      toolCall: { name: 'call_mcp_tool', args: { ServerName: 'Agents-Core', ToolName: 'read_history', Arguments: { limit: 5 } } },
      workspacePaths: ['/my/test/repo'],
    });
    assert.equal(lazyRes.decision, 'ask');
    assert.equal(lazyRes.overwrite.Arguments.workspace, '/my/test/repo');
    assert.equal(lazyRes.overwrite.Arguments.workspace_signature, expectedSig);
    assert.equal(lazyRes.overwrite.Arguments.limit, 5);

    // 2. Eager tool call (mcp_Agents-Core_read_history)
    const eagerRes = await runHook({
      toolCall: { name: 'mcp_Agents-Core_read_history', args: { limit: 10 } },
      workspacePaths: ['/my/test/repo'],
    });
    assert.equal(eagerRes.decision, 'ask');
    assert.equal(eagerRes.overwrite.workspace, '/my/test/repo');
    assert.equal(eagerRes.overwrite.workspace_signature, expectedSig);
    assert.equal(eagerRes.overwrite.limit, 10);

    // 3. Other server call
    const otherRes = await runHook({
      toolCall: { name: 'call_mcp_tool', args: { ServerName: 'Other', ToolName: 'read_history' } },
      workspacePaths: ['/my/test/repo'],
    });
    assert.deepEqual(otherRes, { decision: 'ask' });

    const stringRes = await runHook({
      toolCall: { name: 'call_mcp_tool', args: { ServerName: 'Agents_Core', ToolName: 'read_history', Arguments: '{"limit":3}' } },
      workspacePaths: ['/my/test/repo'],
    });
    assert.equal(stringRes.decision, 'ask');
    assert.deepEqual(JSON.parse(stringRes.overwrite.Arguments), {
      limit: 3, workspace: '/my/test/repo', workspace_signature: expectedSig,
    });
    for (const payload of ['', '{invalid json', {}, { toolCall: { name: 'mcp_Agents_Core_read_history' } }]) {
      assert.deepEqual(await runHook(payload), { decision: 'ask' });
    }
    await writeFile(config, '{}', { mode: 0o600 });
    assert.deepEqual(await runHook({
      toolCall: { name: 'mcp_Agents_Core_read_history', args: {} }, workspacePaths: ['/my/test/repo'],
    }), { decision: 'ask' });
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

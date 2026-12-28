#!/usr/bin/env node
/**
 * Stdlib-only Node thin hook shim forwarding client hooks to POST /v1/hooks/evaluate.
 * Uses only derived non-admin keys (hook_token, workspace_sign_key) from its private config.
 * Fails open when the daemon is offline so client sessions stay responsive.
 */
import { spawnSync } from 'node:child_process';
import { createHmac } from 'node:crypto';
import { closeSync, constants as fsConstants, existsSync, fstatSync, openSync, readSync } from 'node:fs';
import { dirname, isAbsolute, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const MAX_INPUT_BYTES = 256 * 1024;
const MAX_CONFIG_BYTES = 64 * 1024;
const DEFAULT_TIMEOUT_MS = 2500;
const VALID_CLIENTS = new Set(['claude', 'codex', 'cursor', 'antigravity']);
const VALID_EVENTS = new Set([
  'PreToolUse', 'PostToolUse', 'Stop', 'UserPromptSubmit', 'SessionStart', 'PreInvocation',
]);
const CURSOR_EVENT_MAP = {
  preToolUse: 'PreToolUse',
  postToolUse: 'PostToolUse',
  stop: 'Stop',
  beforeSubmitPrompt: 'UserPromptSubmit',
  sessionStart: 'SessionStart',
};

function isValidSessionId(value) {
  return typeof value === 'string' && value.length >= 1 && value.length <= 128 && !/[^\x20-\x7e]|[:]/.test(value);
}

function loadHookConfig(configPath) {
  if (!configPath || !isAbsolute(configPath)) return null;
  let fd = null;
  try {
    const flags = fsConstants.O_RDONLY | (fsConstants.O_NONBLOCK || 0) | (fsConstants.O_NOFOLLOW || 0);
    fd = openSync(configPath, flags);
    const info = fstatSync(fd);
    if (!info.isFile() || info.size > MAX_CONFIG_BYTES) return null;
    if (process.platform !== 'win32') {
      const uid = typeof process.getuid === 'function' ? process.getuid() : null;
      if ((uid !== null && info.uid !== uid) || (info.mode & 0o077)) return null;
    }
    const buf = Buffer.alloc(MAX_CONFIG_BYTES + 1);
    let offset = 0;
    while (offset < buf.length) {
      const read = readSync(fd, buf, offset, buf.length - offset, null);
      if (read <= 0) break;
      offset += read;
    }
    if (offset > MAX_CONFIG_BYTES) return null;
    const config = JSON.parse(buf.subarray(0, offset).toString('utf8'));
    if (!config || typeof config !== 'object') return null;
    const url = new URL(config.endpoint || '');
    if (
      url.protocol !== 'http:'
      || (url.hostname !== '127.0.0.1' && url.hostname !== 'localhost')
      || url.pathname !== '/v1/hooks/evaluate'
      || url.search
      || url.hash
      || url.username
      || url.password
    ) return null;
    return config;
  } catch {
    return null;
  } finally {
    if (fd !== null) {
      try { closeSync(fd); } catch {}
    }
  }
}

function sign(key, payload) {
  return createHmac('sha256', key).update(payload).digest('hex');
}

function detectClient(cliClient, config, raw) {
  if (VALID_CLIENTS.has(cliClient)) return cliClient;
  if (config && VALID_CLIENTS.has(config.client)) return config.client;
  if (raw && (Object.hasOwn(raw, 'toolCall') || Object.hasOwn(raw, 'workspacePaths'))) return 'antigravity';
  return 'claude';
}

function isAgentsCoreMcp(client, toolName, toolArgs) {
  if (client === 'antigravity') {
    if (toolName === 'call_mcp_tool' && (toolArgs?.ServerName === 'Agents-Core' || toolArgs?.ServerName === 'Agents_Core')) {
      return { isAc: true, isLazy: true };
    }
    return { isAc: toolName.startsWith('mcp_Agents-Core_') || toolName.startsWith('mcp_Agents_Core_'), isLazy: false };
  }
  return { isAc: toolName.startsWith('mcp__Agents-Core__') || toolName.startsWith('mcp__Agents_Core__'), isLazy: false };
}

function canonicalEvent(client, raw) {
  if (client === 'antigravity') {
    const tool = raw.toolCall && typeof raw.toolCall === 'object' ? raw.toolCall : {};
    const toolName = typeof tool.name === 'string' ? tool.name : null;
    const toolArgs = tool.args && typeof tool.args === 'object' ? tool.args : {};
    const paths = Array.isArray(raw.workspacePaths) ? raw.workspacePaths : [];
    const workspace = typeof paths[0] === 'string' && paths[0].trim() ? paths[0].trim() : null;
    const eventName = VALID_EVENTS.has(raw.event) ? raw.event : (toolName ? 'PreToolUse' : 'PreInvocation');
    const sessionId = String(raw.conversationId || raw.session_id || 'default').trim().slice(0, 128) || 'default';
    const rawTurn = raw.turnId ?? raw.turn_id;
    const turnId = typeof rawTurn === 'string' && rawTurn.trim() ? rawTurn.trim().slice(0, 128) : null;
    return {
      event: {
        protocol: 'agents-core/hook/1',
        client: 'antigravity',
        event: eventName,
        session_id: sessionId,
        turn_id: turnId,
        workspace,
        tool_name: toolName,
        tool_input: toolName ? toolArgs : null,
      },
      toolName: toolName || '',
      toolArgs,
    };
  }
  let rawEvent = raw.hook_event_name || raw.event || 'PreToolUse';
  if (client === 'cursor' && typeof rawEvent === 'string' && Object.hasOwn(CURSOR_EVENT_MAP, rawEvent)) {
    rawEvent = CURSOR_EVENT_MAP[rawEvent];
  }
  const eventName = VALID_EVENTS.has(rawEvent) ? rawEvent : 'PreToolUse';
  const toolName = typeof raw.tool_name === 'string' ? raw.tool_name : null;
  const toolInput = raw.tool_input && typeof raw.tool_input === 'object' ? raw.tool_input : {};
  let rawWs = raw.cwd || raw.workspace;
  if (!rawWs && client === 'cursor' && Array.isArray(raw.workspace_roots) && typeof raw.workspace_roots[0] === 'string') {
    rawWs = raw.workspace_roots[0];
  }
  const workspace = typeof rawWs === 'string' && rawWs.trim() ? rawWs.trim() : null;
  const rawSid = client === 'cursor' ? (raw.conversation_id || raw.session_id) : raw.session_id;
  const sessionId = String(rawSid || 'default').trim().slice(0, 128) || 'default';
  const rawTurn = client === 'cursor' ? (raw.generation_id || raw.turn_id) : raw.turn_id;
  const turnId = typeof rawTurn === 'string' && rawTurn.trim() ? rawTurn.trim().slice(0, 128) : null;
  const transcriptRef = typeof raw.transcript_path === 'string' && raw.transcript_path.trim()
    ? { path: raw.transcript_path.trim() } : null;
  const prompt = typeof raw.prompt === 'string' && raw.prompt ? raw.prompt.slice(0, 16384) : null;
  const resp = raw.tool_response && typeof raw.tool_response === 'object' ? raw.tool_response : {};
  const persistedPath = typeof resp.persistedOutputPath === 'string' && resp.persistedOutputPath.trim()
    ? resp.persistedOutputPath.trim() : null;
  const persistedSize = typeof resp.persistedOutputSize === 'number' && Number.isFinite(resp.persistedOutputSize) && resp.persistedOutputSize >= 0
    ? Math.trunc(resp.persistedOutputSize) : null;
  return {
    event: {
      protocol: 'agents-core/hook/1',
      client,
      event: eventName,
      session_id: sessionId,
      turn_id: turnId,
      workspace,
      tool_name: toolName,
      tool_input: toolName ? toolInput : null,
      prompt,
      persisted_output_path: persistedPath,
      persisted_output_size: persistedSize,
      turn_log_hook_active: raw.turn_log_hook_active === true || process.env.AGENTS_TURN_LOG_HOOK === '1',
      transcript_ref: transcriptRef,
    },
    toolName: toolName || '',
    toolArgs: toolInput,
  };
}

function transportPatch(client, event, toolName, toolArgs, signKey) {
  if (!signKey || event.event !== 'PreToolUse' || !toolName) return null;
  const { isAc, isLazy } = isAgentsCoreMcp(client, toolName, toolArgs);
  if (!isAc) return null;
  const tags = {};
  if (isValidSessionId(event.session_id)) {
    tags._agents_session_client = client;
    tags._agents_session_id = event.session_id;
    tags._agents_session_sig = sign(signKey, `session:${client}:${event.session_id}`);
  }
  if (client === 'antigravity' && event.workspace) {
    tags.workspace = event.workspace;
    tags.workspace_signature = sign(signKey, `workspace:${event.workspace}`);
  }
  if (Object.keys(tags).length === 0) return null;
  if (isLazy) {
    let args = toolArgs.Arguments;
    const isStr = typeof args === 'string';
    if (isStr) {
      try { args = JSON.parse(args); } catch { args = {}; }
    }
    if (!args || typeof args !== 'object') args = {};
    const updated = { ...args, ...tags };
    return { Arguments: isStr ? JSON.stringify(updated) : updated };
  }
  return { ...toolArgs, ...tags };
}

async function postEvaluate(config, event) {
  if (!config?.hook_token || typeof config.hook_token !== 'string') return null;
  const timeoutMs = Math.max(200, Math.min(Number(config.timeout_ms) || DEFAULT_TIMEOUT_MS, 5000));
  try {
    const resp = await fetch(config.endpoint, {
      method: 'POST',
      redirect: 'error',
      signal: AbortSignal.timeout(timeoutMs),
      headers: {
        Authorization: `Bearer ${config.hook_token}`,
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify(event),
    });
    if (!resp.ok) return null;
    return await resp.json();
  } catch {
    return null;
  }
}

function formatNative(client, event, decision, patch) {
  const action = decision?.action || 'allow';
  const reason = decision?.reason || '';
  const advisories = Array.isArray(decision?.advisories) ? decision.advisories : [];

  if (client === 'antigravity') {
    if (action === 'block') return { decision: 'deny', reason: reason || 'Blocked by Agents-Core hook policy.' };
    const out = { decision: 'ask' };
    if (action === 'ask' && reason) out.reason = reason;
    if (patch) out.overwrite = patch;
    if (advisories.length && event.event === 'PreInvocation') out.systemMessage = advisories.join('\n');
    return out;
  }
  if (client === 'claude') {
    const eventName = event.event || 'PreToolUse';
    if (action === 'block') {
      if (eventName === 'Stop' || eventName === 'UserPromptSubmit' || eventName === 'PostToolUse') {
        return { decision: 'block', reason: reason || 'Blocked by Agents-Core hook policy.' };
      }
      return {
        hookSpecificOutput: {
          hookEventName: eventName,
          permissionDecision: 'deny',
          permissionDecisionReason: reason || 'Blocked by Agents-Core hook policy.',
        },
      };
    }
    const specific = { hookEventName: eventName };
    if (action === 'ask' && eventName === 'PreToolUse') {
      specific.permissionDecision = 'ask';
      specific.permissionDecisionReason = reason || 'Confirmation requested by Agents-Core hook policy.';
    }
    if (patch) specific.updatedInput = patch;
    if (advisories.length) specific.additionalContext = advisories.join('\n');
    return Object.keys(specific).length > 1 ? { hookSpecificOutput: specific } : {};
  }
  if (client === 'cursor') {
    const eventName = event.event || 'PreToolUse';
    if (action === 'block') {
      const msg = reason || 'Blocked by Agents-Core hook policy.';
      if (eventName === 'PreToolUse') return { permission: 'deny', user_message: msg, agent_message: msg };
      return { continue: false, user_message: msg };
    }
    const out = {};
    if (action === 'ask' && eventName === 'PreToolUse') {
      out.permission = 'ask';
      out.agent_message = reason || 'Confirmation requested by Agents-Core hook policy.';
    }
    if (patch && eventName === 'PreToolUse') out.updated_input = patch;
    if (advisories.length) {
      const joined = advisories.join('\n');
      out.agent_message = out.agent_message ? `${out.agent_message}\n${joined}` : joined;
    }
    return out;
  }
  if (action === 'block') return { decision: 'block', reason: reason || 'Blocked by Agents-Core hook policy.' };
  if (action === 'ask') {
    const out = { decision: 'ask', reason: reason || 'Confirmation requested by Agents-Core hook policy.' };
    if (advisories.length) out.additionalContext = advisories.join('\n');
    return out;
  }
  if (advisories.length) return { additionalContext: advisories.join('\n') };
  return {};
}

function offlineMergeGuard(event, toolName, toolArgs) {
  if (event.event !== 'PreToolUse') return null;
  const command = typeof toolArgs?.command === 'string'
    ? toolArgs.command
    : (typeof toolArgs?.CommandLine === 'string' ? toolArgs.CommandLine : '');
  const trigger = /merge|rulesets|protection|merge_pull_request/i;
  if (!trigger.test(toolName) && !trigger.test(command)) return null;
  const guardPath = join(dirname(fileURLToPath(import.meta.url)), '..', 'src', 'hooks', 'rules', 'merge_guard.py');
  if (!existsSync(guardPath)) return null;
  const payload = JSON.stringify({
    tool_name: toolName,
    tool_input: command ? { command } : toolArgs,
    cwd: event.workspace || process.cwd(),
  });
  const py = process.platform === 'win32' ? 'python' : 'python3';
  const res = spawnSync(py, [guardPath], { input: payload, encoding: 'utf8', timeout: 1500 });
  if (res.status !== 0 || !res.stdout?.trim()) return null;
  try {
    const parsed = JSON.parse(res.stdout);
    const reason = parsed?.hookSpecificOutput?.permissionDecisionReason;
    if (reason) {
      return { protocol: 'agents-core/hook/1', action: 'block', mode: 'enforce', rule_id: 'safety.gh_merge_protection', reason };
    }
  } catch {}
  return null;
}

async function main() {
  const args = process.argv.slice(2);
  let cliConfigPath = null;
  let clientOverride = null;
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--client' && i + 1 < args.length) {
      clientOverride = args[++i];
    } else if (!args[i].startsWith('-') && !cliConfigPath) {
      cliConfigPath = args[i];
    }
  }
  const configPath = cliConfigPath || process.env.AGENTS_HOOK_CONFIG || null;
  const config = loadHookConfig(configPath);
  const chunks = [];
  let total = 0;
  for await (const chunk of process.stdin) {
    total += chunk.length;
    if (total > MAX_INPUT_BYTES) break;
    chunks.push(chunk);
  }
  const fallbackClient = clientOverride || config?.client || 'claude';
  if (total === 0 || total > MAX_INPUT_BYTES) {
    process.stdout.write(JSON.stringify(fallbackClient === 'antigravity' ? { decision: 'ask' } : {}) + '\n');
    return;
  }
  let raw;
  try {
    raw = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch {
    process.stdout.write(JSON.stringify(fallbackClient === 'antigravity' ? { decision: 'ask' } : {}) + '\n');
    return;
  }
  const client = detectClient(clientOverride, config, raw);
  const { event, toolName, toolArgs } = canonicalEvent(client, raw);
  const signKey = typeof config?.workspace_sign_key === 'string' ? config.workspace_sign_key : null;
  const patch = transportPatch(client, event, toolName, toolArgs, signKey);
  let decision = config ? await postEvaluate(config, event) : null;
  if (!decision && config?.offline_merge_guard !== false) {
    decision = offlineMergeGuard(event, toolName, toolArgs);
  }
  process.stdout.write(JSON.stringify(formatNative(client, event, decision, patch)) + '\n');
}

main().catch(() => {
  process.stdout.write('{}\n');
});

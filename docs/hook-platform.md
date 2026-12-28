# Centralized hook platform (Phase 0 foundation)

The shared daemon exposes a dedicated hook evaluation endpoint (`POST /v1/hooks/evaluate`)
so thin client shims (`bridge/hook_shim.py` and `bridge/hook_shim.mjs`) can share one
policy store, one bounded session event ledger, and consistent rule evaluation across
Claude Code, Codex, Cursor, and Antigravity without copying business logic into each
client.

## Endpoint and lifecycle

- **Route:** `POST /v1/hooks/evaluate` on the local daemon (`127.0.0.1:<port>`).
- **Warmup independence:** serves while `state` is `starting` or `ready` on its own
  bounded `ThreadPoolExecutor`, so client hooks do not stall waiting for embedding
  warmup. Returns `503` while `draining` or `failed`.
- **Drain and auto-update:** active hook evaluations are tracked separately in
  `health().hook_inflight`. Both `Service.lifespan` shutdown, `Controller._drain`, and
  `autoupdate._precheck` wait for or defer on `hook_inflight`.

## Least-privilege tokens and rotation

Hook shims never hold the daemon's master admin bearer token. Instead,
`src/hooks/tokens.py` derives two domain-separated HMAC-SHA256 keys from it:

- `hook_token = HMAC(master_token, "scope:hook-eval")`: accepted only by
  `POST /v1/hooks/evaluate` and rejected with `401` on `/mcp`, `/admin/*`,
  `/workspaces`, and `/health`.
- `workspace_sign_key = HMAC(master_token, "scope:workspace-sign")`: signs native
  `workspace_signature` and ephemeral `_agents_session_*` transport tags injected on
  Agents-Core MCP calls. Verification accepts both `workspace_sign_key` and the legacy
  master token during rolling upgrades.

`src/daemon/rotation.py` rotates derived `hook_token` and `workspace_sign_key` values
under `<state>/hooks/*.json` atomically alongside the master token.

## Authoritative local policy

`<state>/hooks/policy.json` (0700 directory, 0600 file on POSIX; owner-only DACL on
Windows; symlinks and FIFOs refused via `read_state_json`) is the single source of truth
for rule modes (`off`, `shadow`, `advisory`, `enforce`, defaulting to `shadow`) and
SHA-256 consent records for optional user rule files. Synced `flows/.user/` folders never
override local enforcement modes.

## Session correlation and shims

To correlate stateless HTTP MCP calls with client hook events without cross-session bleed
in shared workspaces, `bridge/hook_shim.{py,mjs}` injects signed `_agents_session_*`
transport fields on `PreToolUse` calls targeting Agents-Core MCP tools. Both
`src/stdio_workspace.py` and `bridge/stdio.{py,mjs}` strip those fields before strict
tool argument validation and forward verified `X-Agents-Session: <client>:<session_id>`
headers to the daemon's `SessionEventLedger`.

Both shims use only language standard libraries (no `.venv` dependency), fail open on
daemon unavailability (except `PreToolUse` merge-protection checks, which invoke the
zero-dependency `src/hooks/rules/merge_guard.py` directly when offline unless
`offline_merge_guard` is `false`), and preserve Antigravity's native confirmation policy
(`"ask"`, never `"allow"`, on pass-through).

## Built-in safety rules (Phase 1)

`HookEngine` registers five public, English-only safety rules by default (all starting in
`shadow` mode until enabled in `<state>/hooks/policy.json`):

| Rule ID | Event | Behavior when enforced / advisory |
|---|---|---|
| `safety.gh_merge_protection` | `PreToolUse` | Blocks `gh pr merge --admin`, REST/GraphQL pull-request merges via `gh api`/`curl`, ruleset or branch-protection mutations, and MCP `merge_pull_request` using the shell lexer in `src/hooks/rules/merge_guard.py`. |
| `safety.gh_api_paginate` | `PreToolUse` | Blocks unpaginated `GET` `gh api` reads on pull-request reviews/comments, issue comments, and repository rulesets missing `--paginate`. |
| `safety.git_restore_dirty` | `PreToolUse` | Blocks `git checkout` / `git restore` over uncommitted tracked edits on the first attempt and permits an explicit resend of the identical command in the same session. |
| `safety.search_output_cut` | `PostToolUse` | Advises when a truncated search command (`grep`, `rg`, `find`, `fd`, `git grep`, etc.) sets `persisted_output_path`, reminding the model that truncated output cannot prove absence. |
| `safety.named_flow` | `UserPromptSubmit` | Strips injected system/worker blocks and advises calling `list_flows` + `run_flow` when the user prompt names a workflow or built-in/repo/user flow ID. |

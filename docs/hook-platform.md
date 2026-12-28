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

## Stateful protocol-core rules (Phase 2, `#928`)

`HookEngine` also registers seven stateful protocol-core rules keyed by
`(client, session_id)` in `SessionEventLedger` (so parallel sessions in the same
workspace stay isolated; all rules default to `shadow` mode until enabled locally):

| Rule ID | Event | Behavior when enforced / advisory |
|---|---|---|
| `protocol.persona_activation` | `PreToolUse` | Blocks the first substantive work tool once per session if no `route_and_load`, `get_agent_context`, `refresh_persona_context`, or `run_flow` activation has been observed. |
| `protocol.describe_repo` | `PreToolUse` | Blocks writes (advises reads) once per git repository (sharing `.git` `commondir` across linked worktrees without running `git`) until `describe_repo` has been recorded for that repository. |
| `protocol.cooperation_register` | `PostToolUse` | Advises registering a bounded scope via `cooperation_register` after `git worktree add/remove`, `git branch -d/-D`, or `gh pr create` when unregistered. |
| `protocol.claim_window` | `PreToolUse` | Guards foreground long waits (`sleep >= 60s` or sleeping loops, once per command digest) and advises when a long build/test command runs while a cooperation claim window is open (bypassable via `CLAIM_WINDOW_OK=1` or background execution). |
| `protocol.pr_review_before_create` | `PreToolUse` | Advises running `list_flows` + `run_flow("builtin:pr-review")` before `gh pr create` or `gh pr ready` when no `run_flow` has been recorded. |
| `protocol.workmap_discipline` | `PreToolUse` | Advises calling `workmap_view` before `workmap_update` in sessions that have not inspected the current map revision yet. |
| `protocol.stop_turn_checks` | `Stop` | Checks that turns with an active Agents-Core persona called `log_interaction` (at most once per turn). Automatically suppressed whenever built-in `turn_log_hook.py` is active (`AGENTS_TURN_LOG_HOOK=1`, `turn_log_hook_active=true`, or the turn-log notice in the session ledger). |

## Consented declarative user rules and unified shim installer (Phase 3, `#579`)

- **Consented user rules (`src/hooks/user_rules.py`):** optional declarative rules in
  `flows/.user/hooks/rules.yaml` (namespaced under `user.*`, read-only `advise`/`block`
  actions only, linear regex validation rejecting nested quantifiers, backreferences, and
  lookarounds) are loaded **only** when the file's exact SHA-256 digest is approved in
  `<state>/hooks/policy.json` (`user_rules_consent`). Any synced edit invalidates consent
  immediately until locally re-approved via `approve_user_rules` or
  `python -m src.hooks.install --state-dir <state> --approve-user-rules <path>`.
- **Unified shim installer (`src/hooks/install.py`):** writes private
  `<state>/hooks/<client>-hooks.json` with derived `hook_token` and `workspace_sign_key`
  (never the master token) and registers Claude Code, Codex, Cursor, or Antigravity hook
  entries pointing directly to `<install_root>/bridge/hook_shim.{py,mjs}` using a runtime
  outside `<install_root>/.venv` whenever available. Existing user hooks are preserved and
  `uninstall_hook_shim` removes only Agents-Core shim entries.

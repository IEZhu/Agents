# Rules Directory

Universal rules are short, always-on directives that every agent receives. They
set the floor for honesty and fit. Guidance that depends on the agent, domain or
register belongs in a [skill](../skills/README.md) listed in the agent's
`core_skills`, `preferred_skills` or `capable_skills`.
[`src/engine/rules.py`](../src/engine/rules.py) loads built-ins from
`rules/rule-*.mdc`; this README is not a rule. Protocol 2 bundles and compact
workers also include enabled [URL-subscribed user rules](../docs/user-rules.md)
from the local cache, separately from the built-in collection.

## Active rules

In load order:

| Priority | Name | File | Description |
|---:|---|---|---|
| 10 | `no-fabrication` | [rule-no-fabrication.mdc](rule-no-fabrication.mdc) | Confirm load-bearing specifics this turn, or mark them. |
| 15 | `serve-the-request` | [rule-serve-the-request.mdc](rule-serve-the-request.mdc) | The request outranks persona and skill defaults. |
| 20 | `honest-uncertainty` | [rule-honest-uncertainty.mdc](rule-honest-uncertainty.mdc) | Calibrate confidence on judgment calls. |
| 25 | `derived-values` | [rule-derived-values.mdc](rule-derived-values.mdc) | Re-derive values you computed; the check fixes mismatches only. |
| 30 | `anti-sycophancy` | [rule-anti-sycophancy.mdc](rule-anti-sycophancy.mdc) | Don't agree to agree. Push back on errors. |
| 40 | `agent-cooperation` | [rule-agent-cooperation.mdc](rule-agent-cooperation.mdc) | Coordinate intersecting agent work within existing authorization. |
| 45 | `thread-status` | [rule-thread-status.mdc](rule-thread-status.mdc) | Keep the current chat's emoji title aligned with task state where supported. |
| 90 | `language-match` | [rule-language-match.mdc](rule-language-match.mdc) | Match the language of the last message. |
| 95 | `answer-timestamp` | [rule-answer-timestamp.mdc](rule-answer-timestamp.mdc) | Start the final answer with the time returned by `log_interaction`. |

The rule files are authoritative. Update this table when a rule is added,
removed, renamed or reprioritized.

## Loading

- Every protocol 2 persona bundle includes all enabled rules, whatever the agent
  or tier (under the headless client profile, all but `agent-cooperation` and
  `thread-status`, see below), in `rules_block`, which follows `persona_block` and precedes the skill and
  implant blocks. There is no semantic retrieval or index. The block states that a
  rule wins where persona, skill or implant text conflicts with it. The descriptor's
  `rules_loaded` and the footer's `Rules` list the rule names. The footer's last
  segment, `Agents-Core <version>` (a link to the web UI under the shared daemon),
  follows the labelled lists and is not a rule. A flow persona that lists `rules`
  gets exactly those rules, including switched-off built-ins. Named `user:` rules
  must be enabled; an empty list gives an
  empty `rules_block` ([flow personas](../flows/README.md#choose-a-flows-agent-and-components)).
- Rules are sorted by `priority` (ascending), then by `name`.
- Bundle assembly re-reads the files for every bundle in strict mode. An invalid
  rule, a duplicate `name` or an empty rule set makes every activation that uses
  the default rules return `ERROR`; a flow's exact list validates only the rules it
  names. The shared daemon runs the same check during warmup and does not become
  ready when it fails. The per-query enrichment path used by the evaluation harnesses
  skips an invalid file with a logged error and keeps the loaded set for the life
  of the process.
- `RULES_ENABLED=0` in the environment or the installation `.env` disables the
  layer for diagnostics: bundles carry an empty `rules_block`, and the footer shows
  `—` for `Rules`. See [environment variables](../docs/configuration.md#environment-variables).
- Under the headless client profile (`AGENTS_CLIENT_PROFILE=headless`, for one-shot
  runs with no chat UI and no peer sessions), bundles also leave out
  `agent-cooperation` and `thread-status`, `HEADLESS_OMITTED_RULES` in
  [`src/engine/rules.py`](../src/engine/rules.py), as if they were switched off in
  the web UI: they leave `rules_block`, `rules_loaded` and the footer. A flow
  persona's exact rule list and the per-query evaluation path are not affected.
  See [environment variables](../docs/configuration.md#environment-variables).
- With the shared daemon, the local web UI (`.venv/bin/python -m src.daemon flows-ui`,
  tab *Rules*) can switch single rules off for the whole installation. A switched-off
  built-in rule leaves persona bundles and the footer unless a flow persona names it; its
  file is untouched, and switching every rule off gives an empty
  `rules_block` like `RULES_ENABLED=0`. The per-query path used by the evaluation
  harnesses ignores the switches. See [Flow editor](../docs/shared-mcp-daemon.md#flow-editor).

## Task-scoped worker collection

[`subagents/`](subagents/README.md) contains a separate mandatory rule collection
for `get_subagent_context`. The conversation loader's root-only glob does not
load these files. They define assignment scope, permitted action mode, missing
input, completion and effort limits, and the exact result format.

Worker preparation keeps installation-enabled non-presentation universal rules
but excludes `answer-timestamp`, `language-match` and `thread-status`; assignment language and the
result format control worker output. It also excludes `agent-cooperation` with
the selection reason `worker_equivalent`: the mandatory `worker-cooperation`
rule supplies its task-scoped equivalent, even when conversation rules are off.
Worker scope rules do not depend on those presentation rules and are not added
as applicability fields to universal files.
The worker package supplies the role without a new conversation activation,
footer, or per-answer log call. Parent logging follows protocol 2 as before.

`agent-cooperation` asks conversations to coordinate intersecting work through
authorized records/channels. The optional [cooperation service](../docs/agent-cooperation/README.md)
is disabled by default; the rule grants no permissions, requires no messaging to
unrelated chats and preserves independent work when coordination is unavailable.
New activations and explicit refreshes receive changed rules; an existing `keep`
retains its applied bundle. Exact flow rule selections remain exact.

`thread-status` updates the current chat through a supported client rename capability.
The optional [thread-status hooks](../docs/thread-status.md) deliver the policy and
current identity even without a new persona activation. They do not add a title API
to a client surface that has none. Compact workers cannot rename their parent's chat.

Edit the worker collection and its focused validation checks when changing the
worker contract. Do not add worker names to the universal `_EXPECTED_RULE_NAMES`
set. See [compact profiles](../agents/README.md#compact-worker-profiles) and the
[subagent specification](../docs/subagent-contract.md).

## Frontmatter

```yaml
---
name: no-fabrication    # Required, unique; letters, digits, "_" or "-"
description: Confirm load-bearing specifics this turn, or mark them.  # Text, shown under the rule heading
priority: 10            # Integer, default 50; lower values load first
category: accuracy      # Text, default "general"; not used for loading or rendering
---
# No fabrication
Rule body (required). A leading H1 is dropped when rendered under "### Rule: <name>".
```

`applies_to` and `exclude_agents` are rejected: a directive that should not reach
every agent is a skill.

## Adding or editing a rule

1. Name the file `rule-<name>.mdc` after its `name` field. Keep the text short:
   every bundle carries every rule in full.
2. Adding, removing or renaming a rule changes every agent's behavior. Update
   `_EXPECTED_RULE_NAMES` in [`tests/test_rules.py`](../tests/test_rules.py) in
   the same commit. `rule-no-fabrication.mdc` must also keep the phrases in
   `_NO_FABRICATION_LOAD_BEARING_PHRASES` and stay byte-identical to the A/B
   fixture `evals/fixtures/rule-no-fabrication.compressed.mdc`.
3. Run `LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_rules.py -q`.
4. No reindex or daemon restart is needed. The installation that serves the client
   reads the edited files when it builds the next bundle: a new activation, a
   `force_reload` restore or `refresh_persona_context`. The bundle revision covers
   the rules text, so a refresh returns `SUCCESS` with the new rules instead of
   `NO_CHANGE`; a local `keep` retains the rules the client already applied. See
   [routing](../docs/routing_flow.md) for the refresh contract.

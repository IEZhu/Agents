# Persona and request routing

This is the current routing contract. For setup and operations, start with the
[documentation map](README.md); for a repeatable update, use the
[documentation refresh process](../flows/documentation-refresh.md).

Protocol 2 keeps the active persona in the client conversation. The model assesses
whether its current scope fits each new request. A fitting role continues without
routing, catalog lookup, enrichment, or a server-side suitability check.

```mermaid
flowchart TD
    Q[User request] --> Known{Role and instructions available?}
    Known -->|Role name only| Restore[Direct load with force_reload]
    Known -->|No role| Route[Semantic route with keyword check]
    Known -->|Yes| Fit{Current specialization fits?}
    Fit -->|Yes| Skills{Additional skills needed?}
    Skills -->|No| Keep[Keep role locally]
    Skills -->|Yes| Refresh[Refresh same role]
    Fit -->|No, known requested role| Direct[Direct agent load]
    Fit -->|No, implicit change| Route
    Route --> Choice{Confident cached decision?}
    Choice -->|No, substantive request| Pick[ROUTE_REQUIRED: client selects from a shortlist]
    Choice -->|No, standalone greeting or acknowledgement| Meta[Load universal_agent]
    Choice -->|Yes| Bundle[Assemble and validate full bundle]
    Choice -->|No, headless profile and one clear leader| Bundle
    Meta --> Bundle
    Pick --> Direct
    Direct --> Bundle
    Restore --> Bundle
    Refresh --> Bundle
    Bundle --> Apply[Apply scoped replacement, preserve conversation]
    Keep --> Answer[Answer and log attribution]
    Apply --> Answer
```

Protocol 2 is the only protocol. `route_and_load` and `get_agent_context` default
to `protocol_version=2`, and clients pass it explicitly; any other value returns
`ERROR` without loading a persona. `refresh_persona_context` and `log_interaction`
take no `protocol_version`. Slash prompts always return protocol 2 bundles. Choosing HTTP or stdio
does not select a persona protocol.

Persona and worker preparation tools return instructions and contracts; the
current model composes the answer and the host launches native workers. The
optional `local_*` HTTP tools provide one bounded local completion under separate
owner configuration, capabilities and budgets. They do not replace activation
or the prepare/spawn/validate exchange; see [local inference operations](shared-mcp-daemon.md#local-inference).

## Delegated workers

The separate [subagent API](subagent-contract.md) uses
`agents-core/subagent/1`; it does not replace conversation persona protocol 2.
Every AI delegation, including a reviewer, verifier or parallel worker, requires `get_subagent_context` before the host's spawning tool. Supply the canonical role, task, acceptance criteria, relevant context, scope/non-goals and result type; require `status: prepared`. Start the worker with the receipt's `launch` text and only necessary task materials and keep its `contract_revision`; with `delivery="inline"`, retain the original `contract` and forward `worker_context` unchanged ([compact exchange](subagent-contract.md#compact-exchange)). Use a fresh worker without inherited history when supported (Codex collaboration: `fork_turns="none"`). Do not substitute a full persona or parent transcript. Preparation does not mutate the parent's descriptor or routing cache. The parent rates the assignment with `complexity`, passes `client` (its host: `claude`, `codex` or `cursor`) and launches the worker with the `execution.spawn` arguments of the receipt or, with `delivery="inline"`, of the package; a returned `escalation` names the complexity for a new attempt ([model tiers](subagent-model-tiers.md)).

The always-on surfaces (the managed section, the server instructions, the `SUCCESS`
instruction and the memory reminder) state the trigger only: delegate through
`get_subagent_context`, validate through `validate_subagent_result`, require
`valid: true`, read both descriptions first, and the fallback when either is
unavailable. The procedure sits in the tools' descriptions, which a client that
defers tool definitions loads when it selects the tool (#734,
`protocol_text.TOOL_PARTS`): how much to delegate, the complexity rubric,
launching and keeping the contract, and the artifact rules in
`get_subagent_context`; the result reference, repeated validation and escalation
in `validate_subagent_result`. The cooperation and local inference procedures
sit in `cooperation_register` and `local_context_create` the same way.

The prepared package supplies the worker's task role. That worker returns its
result in the package's format (plain text by default) without a second full
activation, inherited parent descriptor, footer, timestamp or `log_interaction`
call. Worker rules require it to honor scope and allowed actions, report missing
input, and stop at completion or return partial work. Native host controls
enforce actual permissions and runtime limits; the prompt itself does not.

The parent must run `validate_subagent_result` for every returned or revised output against the contract stored at preparation (`contract_revision`, with `result_ref` naming the worker's transcript or result file, or the unchanged `result` when no file holds the output) or, for an inline package, its retained `contract`, without rewriting the output or contract. Require `valid: true` before accepting or integrating delegated work, then independently check evidence and acceptance criteria. Structural conformance does not verify source claims or execute reported checks. Invalid output requires correction and revalidation; a new execution attempt requires a new `attempt_id` and prepared contract.

If preparation fails, either endpoint is unavailable, or native spawning is unavailable, report the limitation and work in the parent when practical. Do not launch an unprepared/full-persona worker or accept an unvalidated result. Authorized nested delegation follows the same exchange. The conversation fallback below does not waive these requirements.

For shared exact input, pass the complete active `artifact_manifest` returned
in the artifact tool response's `data` field. Preparation verifies stored bytes
and pins the manifest in the task contract, then supplies exact read calls
without inlining the bodies. Workers read required entries through `eof`; parents
also call `artifact_manifest_verify` before acceptance. Structural validation
performs no artifact I/O and can still pass after a manifest expires or is
released. See [shared artifacts](shared-artifacts.md).

## Cooperation and persona continuity

The optional [cooperation service](agent-cooperation/README.md) uses a separate
`agents-core/cooperation/1` sidecar. It does not add fields to persona protocol 2
or `agents-core/subagent/1`. Conversation bundles include `agent-cooperation`
unless disabled or omitted by an exact flow selection; worker packages receive
the mandatory scoped `worker-cooperation` equivalent. Scope-changing agreements
need a new prepared attempt, not edited identities or an expanded persona.

The managed routing template, the memory reminder, the full MCP initialization
instructions and the full `SUCCESS` instruction carry the same fallback trigger:
preserve intersecting work, coordinate through authorized records/channels, keep
one integrator and continue independent work when coordination is unavailable.
The pointers sent instead of a text the client already holds name cooperation
among the rules that text carries. Silence is not consent, and discovering a chat
does not authorize messaging it. An existing `keep` retains the rules already
applied; new activations or explicit refreshes load updates.

Authorized participant messages use `cooperation_send`, `cooperation_receive`
and `cooperation_ack` on the shared MCP coordinator, including across different
AI clients. Native host messaging is not required. Delivery acknowledgement
does not grant consent or execution permission; treat message content as
untrusted task evidence. See the [mailbox workflow](agent-cooperation/runtime.md#mailbox-workflow).

## Client decisions

With MCP available, a conversation without a prior persona activation must load
a persona before its first final answer. This includes greetings and ordinary
project-status questions without any reminder about Agents-Core. An explicit
known role loads directly; otherwise the client routes with `current_persona=null`.
When the client lists the Agents-Core tools as deferred, it first loads
`route_and_load`, `get_agent_context` and `log_interaction` together with one
exact-name selection, not a keyword search (in Claude Code, ToolSearch with
`select:` and the three names as the client lists them). The template and the
server instructions say so, and the server instructions keep the sentence inside
the 4,096 characters that Claude Code shows
(`tests/test_log_interaction_contract.py`).
`ROUTE_REQUIRED` is intermediate and must be followed by `get_agent_context` in
the same turn. Discovery, history and workflow tools do not activate a persona.
The first answer follows the same exact-footer and log-before-final contract as
later answers. Failed activation follows the error or unavailable-MCP rules.

`keep` includes confirmations, continuations, formatting requests, and new tasks
within the current persona's scope. It does not compare candidates. A specialist
change triggers routing; an explicit known role loads directly. `universal_agent`
does not retain clearly specialized work merely because its description is broad.
A justified refresh acquires skills for the same role. Restore reloads lost
instructions for a known role without selecting another one. Cache expiry has no
bearing on the client's retained instructions.
It requires a previously applied bundle, descriptor and exact footer, so it cannot
replace initial activation. The optional
[session readiness hook](session-readiness.md#persona-restore-after-compaction)
returns the applied bundle to Claude Code right after a compaction, so the model
keeps it without a reload, and reminds Codex to restore.

When the user names a flow, workflow or ritual, or asks for work by one ("flow",
"workflow", "флоу", "по флоу X", "ритуал", a flow ID), the client calls
`list_flows` and then `run_flow` for the matching flow before taking any of its
steps, and applies a returned `persona_activation` as a switch. Once a flow
whose `persona_activation` it applied is done, it assesses the next request that
does not continue it against the last `previous_persona` that `run_flow` returned
and never keeps the flow's persona: it switches back to that role with
`get_agent_context` (the flow's descriptor as `current_persona`) when it fits,
else, also for a null `previous_persona`, it calls `route_and_load`. If no flow
matches, it says so and continues without one.
It does not improvise a procedure that an installed flow covers.

See the complete [client protocol](../scripts/templates/routing-protocol-core.md).
The installers switched to version 2 on 2026-09-26, and protocol 1 was removed on
2026-09-29. The switch rests on two measurements:
in 30 days of telemetry under v1, 96% of routed turns returned ROUTE_REQUIRED and
73% of ROUTE_REQUIRED calls ended with the model re-picking the agent it already
had, re-sending its prompt ([telemetry analysis](../evals/telemetry/README.md));
in the dialogue evaluation, v2 made no selection calls on continuing turns and
switched roles correctly in every completed case. Server contract tests alone do
not establish support for a client and model; see the
[measured results and remaining validation gaps](records/persona-switch-eval-results.md).

## API

| Call | Behavior |
|---|---|
| `route_and_load(query, protocol_version=2, current_persona=..., workspace=None)` | Uses semantic cache and keyword validation; no sticky binding or sampling. A cache miss lists a [ranked shortlist](#a-cache-miss), and under the headless profile may load the clear leader itself |
| `get_agent_context(agent_name, query, protocol_version=2, current_persona=..., force_reload=False, workspace=None)` | Loads an explicit role; same-agent calls return `NO_CHANGE` before enrichment unless restoring |
| `refresh_persona_context(query, current_persona=...)` | Rebuilds the same role's bundle; identical revision returns `NO_CHANGE` |
| `log_interaction(..., persona=..., persona_action=..., idempotency_key?)` | Leniently records persona attribution (`client-reported`, `unverified` or `mismatch`) and waits for the local journal commit. `history.state: durably_accepted` confirms persistence, not indexing or Git sync. Optional keys replay the original receipt and timestamp, reject changed payloads unless `revises` replaces the earlier entry, and require a trusted workspace. Unkeyed calls keep content deduplication and fallback behavior. Langfuse stays asynchronous. A history failure is returned immediately and appears in `history_last_error`. See [acceptance guarantees](memory-acceptance.md). |

When the semantic cache has no decision, `route_and_load` loads `universal_agent`
instead of returning `ROUTE_REQUIRED` for a standalone greeting,
acknowledgement or capability question, such as `hi`, `ok`, `thanks`, `continue`
or `what can you do`. Arbitrary short strings and greeting prefixes do not
qualify: `SQL?`, `Taxes?`, and greetings followed by a task remain substantive.
Such a request returns `NO_CHANGE` only when the supplied descriptor is already
`universal_agent`; with a specialist descriptor it switches to `universal_agent`.
A specialist survives acknowledgements because the client keeps it locally and
does not route them.

### A cache miss

Every installation starts with an empty routing cache, so a first activation is
usually a miss, and before #734 it listed the whole catalog (46 agents, about 7,000
characters) that every later model call of the session then re-read. Now a miss
that is not a meta query is ranked first (`SemanticRouter.cold_ranking`,
`src/engine/router.py`):

- By the cosine similarity between the query and each agent's embedded catalog
  card (display name, role, slash command and domain keywords), keyword hits
  breaking ties, once the cards are current and the embedding model is already
  loaded in the process. The first such request starts a background build of the
  cards, which never loads the model itself; they persist as the `agent_cards`
  store beside the routing cache. Each card carries a hash of its text and the
  model fingerprint, so a model or catalog change rebuilds them, and
  `python -m src.reindex` builds them with the other indexes, which a one-shot
  run needs because it never waits for the background build.
- Otherwise by keyword hits alone, which lists only the agents with a hit. An
  embedding failure, or a failed build for the rest of the process, falls back to
  the same ranking.

For an embedding ranking, `ROUTE_REQUIRED` then lists the first `ROUTER_SHORTLIST_SIZE` agents (default 8; see
[configuration](configuration.md#environment-variables)), `universal_agent`
always among them: it takes the last place when the ranking did not include it
within the size. Its `instruction` adds that these are the N of M agents closest
to the request and that any other canonical agent may still be loaded with
`get_agent_context` (`list_agents` shows all). The whole catalog is still listed
when the size is 0, when the cards are not ready (a ranking by keyword hits alone,
which matched nothing for most measured queries and left out the right agent for
some of the rest, never shortens the list), when the shortlist would leave nobody out, and for a cache hit that the
keyword check rejected without naming another agent.

With the headless profile (`AGENTS_CLIENT_PROFILE=headless`) a miss may skip the
round trip. When the embedding ranking exists and its first agent's similarity
leads the second's by at least `ROUTER_COLD_RESOLVE_MARGIN` (default 0.05; 0
turns it off), the server loads that agent as `get_agent_context` would and
returns its `SUCCESS` with `alternatives`: the next three ranked agents, each with
`name` and `role`. A keyword ranking alone never resolves a miss, because one
incidental keyword can lead, and an interactive session always chooses for itself.
The choice is the server's, so it is not learned into the routing cache; a model
that switches to an alternative with `get_agent_context` trains it as usual. If
the leader is already the active persona the response is `NO_CHANGE` without
alternatives, and if its activation fails the response falls back to the
shortlist. The protocol tells the client to treat `alternatives` as optional
switches: load one only when it clearly fits the request better. The default
margin is provisional: it rests on the 72-query Russian labelled set, and
[`evals/scripts/measure_cold_ranker.py`](../evals/scripts/measure_cold_ranker.py)
measures a ranker's precision and coverage per margin
(`tests/test_cold_routing.py` covers both the shortlist and the resolution).

Pass a relevant `chat_history` excerpt when a routed request depends on earlier
facts. The server does not need the whole conversation. Agent slash prompts load
explicit roles; `/ask` requests routing. Both return the same bundles as the
tools; pass `current_persona` as descriptor JSON when available. MCP prompt
arguments are transported as strings, for example
`{"query": "Explain a dictionary", "current_persona": "{...}"}`. An optional
`protocol_version` argument accepts only `"2"`; other values return the unsupported
version message without loading a persona.

`SUCCESS` contains `protocol_version`, `request_id`, `persona`,
`replaces_activation_id`, `footer`, an application `instruction` with its
`instruction_revision`, and separate
`persona_block`, `rules_block`, `skills_block`, `implants_block`, the `clock`
sentence described below, and, when the
headless profile resolved a cache miss itself, `alternatives` (see
[a cache miss](#a-cache-miss)). The descriptor
contains canonical `agent`, unique `activation_id`, full SHA-256 `bundle_revision`,
metadata `scope`, and the loaded component lists: `skills_loaded` (skill file IDs),
`implants_loaded` (each implant's `short_name`, or its file ID when none is
declared) and `rules_loaded` (the names of the laws and the rules). The footer shows these
lists, without the [laws](../rules/README.md#laws-laiws), which are in every bundle, then a
plain Markdown segment `Agents-Core <version>`. The base number is the root
`VERSION` value in `YY.MM.DD.HHMM`, shared with the plugin and
[calendar release tag](releases.md#release-pipeline). The runtime adds `-dev`
on the integration branch `dev` and `-dirty` for uncommitted tracked changes,
as in `26.10.14.1146-dev-dirty`. Source archives can read `VERSION` without Git.
Legacy checkouts without that file retain the UTC commit-time calculation;
an unreadable or invalid version returns `unknown`. `src/version.py` computes
the value once per process. Under the shared daemon the version text is a link,
`[Agents-Core <version>](http://127.0.0.1:<port>/ui)`, to the web UI; standalone stdio
servers show the version as plain text. A stdio server of a service installation
serves through the service
([stdio servers](shared-mcp-daemon.md#stdio-servers-of-a-service-installation)), so its
footer has the link. The footer contains no HTML.
The segment belongs to the installation, so it is not part of the descriptor or
the revision. A `NO_CHANGE` response rebuilds its footer in the current process,
but clients keep the footer saved with the active activation, so its segment
stays as issued until the next `SUCCESS`.
The revision reflects the issued texts, resolved imports, the component lists and
their order, plus the agent identity and scope used by the local suitability
assessment.
It is neither a conversation identifier nor an authentication token.

Every `SUCCESS` and every `NO_CHANGE` carries `clock`, one sentence with the
server's local date and UTC offset: `Today is 2026-12-24 (UTC+01:00) by the
Agents-Core server clock. For date reasoning, not the answer's time line.`
Nothing else in an answer tells the model the date; the only time the server gave
before was the timestamp `log_interaction` returns at the end of a turn, which is
the time line the second sentence refers to (rule `answer-timestamp`) and which a
session logged by a Stop hook never receives. The field stays outside the four
blocks and the descriptor: the revision hashes the blocks, so a date inside one
would change `bundle_revision` every day and a refresh of an unchanged bundle
would never answer `NO_CHANGE` again. `ROUTE_REQUIRED` and `ERROR` carry no
`clock`. `today` in `src/engine/clock.py` reads the date and `clock_sentence` in
`src/engine/persona.py` words the field; the protocol text does not mention it,
and no rule uses the date yet (#869).

The full `instruction` (worker mode, the first-work and owning-session rules,
delegation, artifacts, cooperation, progress messages and the final answer) comes
with a conversation's first activation (`current_persona` null) and with a restore
(`force_reload=True`). A later `SUCCESS` of the same conversation, a switch or a
refresh, carries a short pointer to it instead, with the same
`instruction_revision` and the names of the rules it stands for; a client that
lost the full text restores it (#433), and `run_flow` takes `force_reload=True`
with `current_persona` for a flow's persona. Where the client already holds the
managed routing section, every `SUCCESS` but a restore, the first activation
included, carries a second pointer that names that section instead of claiming an
earlier full text (#734): under the headless client profile
(`AGENTS_CLIENT_PROFILE=headless`), whose installation puts the section in place,
and over HTTP where the check behind the Codex initialization pointer (described
below) verified every checkout. Claude Code is not verified that way, because
`claude --bare` skips `CLAUDE.md` while still taking this server's entry through
`--mcp-config`; over stdio, which carries no client identity to verify, only the
headless profile sends the section pointer. The section pointer says that the
managed routing section, headed `Agents-Core Persona Protocol — version 2`,
holds the full rules, names the rules it stands for, and tells a client that has
neither that section nor the full instruction of this `instruction_revision` in
context to fetch the full text with `force_reload=True`
(`SECTION_POINTER` and `_instruction` in `src/engine/persona.py`). The headless
profile cannot check the file, so it relies on its installation having put the
section in place. In every other case a first activation carries the full text and
a later `SUCCESS` the pointer to it. With `AGENTS_TURN_LOG_HOOK=1` and the headless profile the full instruction and both pointers end by leaving the log to the
Stop hook instead of `log_interaction`, with their own `instruction_revision`; otherwise they yield to the turn-log notice that an interactive session's own hook puts beside a prompt (#701, [turn logging](memory.md#turn-logging-by-a-stop-hook)), and the latest `SUCCESS` or `NO_CHANGE` decides over the server instructions. A `NO_CHANGE` instruction carries the same decision. `route_and_load` and `get_agent_context` take the optional `workspace` argument and forward it with the request context, so over HTTP and in a stdio server shared by several sessions the repository context is resolved from the caller's own workspace. A `SUCCESS` or `NO_CHANGE` carries `repo_context` only where there is something to report: the first activation of a caller in a workspace it has not been told about, a pending `needs_summary` until the summary is written, a described workspace whose repository hash moved or whose managed section was deleted, and a workspace that could not be resolved at all (`status` `unavailable`, which never describes the installation checkout in its place and is recorded like a described one, so it is reported once and not on every activation). A described checkout whose `CLAUDE.md` resolves outside it is refused before that file is opened, with `status` `workspace_unsafe` and `code` `memory_path_escapes_workspace`: a report embeds that file's managed section, so a symlink leaving the checkout would return the description of a tree outside the grant. The refusal names the path inside the checkout and not the target it resolves to, describes no repository in its place, and is recorded per caller like an unresolved workspace; it is the containment rule `describe_repo` already applies to a session's memory root, applied to the checkout a report actually reads. A later activation of the same caller in the same unchanged workspace carries nothing. Who has been told is decided per caller, the registered workspace over HTTP and the resolved context's origin over stdio, because one process serves several sessions: the Claude desktop app starts a single stdio server for all of its Code sessions, and the daemon serves every session on the machine. Two sessions can still share one identity — two HTTP sessions registered for the same workspace, or two Code sessions of one stdio server — and then a described repository is reported to one of them and not to both, which `describe_repo` answers on request. Neither transport offers anything stabler: nothing in an HTTP request separates two sessions of one workspace, and a stdio process runs a single MCP session over its one pipe pair, whose initialize handshake and per-request `_meta` carry no session identifier (`src/engine/persona.py`, `_caller_identity`). What the repository last said is a separate record, shared by those sessions and consulted before the repository is looked up again, so a repeat activation stats a handful of paths instead of hashing the tree. That record holds only what is true of the checkout; the `workspace_id`, the `registered_workspace` and the persistence advice that follows from the caller's own memory root are composed after it is read, because one checkout can be one session's registered workspace and another registration's granted checkout at the same time. A described report carries the stored section's head capped at 800 characters, `describe_repo` the whole head; a pending one carries `repo_hash`, `repo_path` and, over HTTP, the `workspace_id` its own instruction needs, and advises no write where `write_repo_summary` would refuse one. A `workspace` no authorized root covers — neither the registered root nor an owner-registered checkout grant such as a linked worktree of the same repository — is answered with the `workspace_mismatch` report, never described. A report of an owner-registered checkout that is not the memory root, which is what a linked worktree's session has, describes that checkout and not the main checkout history normalizes it to: the `repo_path`, `repo_hash` and preview are the described checkout's, `registered_workspace` names the memory root beside them, and no summary write is advised from there, because `write_repo_summary` resolves its `repo_path` inside the memory root. A first activation's `SUCCESS` also
lists in `warnings` each managed routing section that differs from the
installation's template among the files the client loads and the server can
resolve: for Claude Code the registered workspace's `CLAUDE.md` and
`~/.claude/CLAUDE.md`; for Codex the workspace's `AGENTS.md` and
`~/.codex/AGENTS.md`, each replaced by a nonempty `AGENTS.override.md` beside it;
for Antigravity only its plugin rules; all of them when the client is unknown or
bridged over stdio; none for Cursor and standalone Claude Desktop. Global files
resolve through the server's environment (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`), so
a session started with another profile is warned about the server's profile
files. Other sessions' linked worktrees are not checked. Each warning names the
command that refreshes the file, and a file that matches the committed template
while the running server serves an older one asks for a restart instead. The
check only reads the files; the slash prompts and a flow's `persona_activation`
carry the same warnings. `ROUTE_REQUIRED`
candidates carry `name`, `display_name` and `role`; the slash command
(`trigger_command`) is for people and stays out of them. A workspace that is a plain
folder (no git work tree, no `CLAUDE.md` or `AGENTS.md` of its own) reports no `repo_context`
at all, as `describe_repo` answers `not_a_repository` there (#734).
On the shared service a first `SUCCESS` and a restored one also carry `timers`, one text about
the project's [timers](watches.md#what-a-chat-hears-without-asking) that wait for somebody, and
only when there is one.

Over HTTP the server instructions answered at `initialize` keep their opening
lines, the rules only they state (the answer language and footer, the workspace
header and history errors, the flow tools) and the MCP-unavailable fallback, and
point to the managed section for the rest when the request names
`X-Agents-Client: codex`, its workspace identity has registered checkouts, and the
`AGENTS.md` of the registered root, of each registered checkout and of the same
directory in the main checkout and every linked worktree of their repositories
holds the current template, with the section ending within the file's first
32 KiB (the default `project_doc_max_bytes` the code assumes for Codex; a lower
user setting is not detected) and no nonempty `AGENTS.override.md` beside any of
them. A repository whose worktrees cannot be listed, or that has more than 50
linked worktrees, keeps the full text.
Every other case, stdio and Claude Code included, gets the full text: Claude Code
shows only the first 4,096 characters of the instructions (2,048 before v2.1.296),
which both texts spend alike. Only the workspace file decides, since a global file
may belong to a different profile than the client's.

Over stdio, `route_and_load`, `get_agent_context`, `refresh_persona_context`,
`log_interaction`, `describe_repo`, the three work-map tools and the two decision
tools (`SINGLE_ENCODED_TOOLS` in `src/server.py`) return their JSON object as
structured content, with the same JSON text unchanged as text content (#734).
FastMCP would give a handler that returns text the structured content
`{"result": <text>}`, and Claude Code shows the model `JSON.stringify` of the
structured content, so a bundle's Markdown would arrive escaped twice: every
quote, backslash and newline once for the object and again for the text inside it.
These ten tools list the output schema of any object, which the object and the
former wrapper both satisfy. The shared service keeps the
`{"result": <text>}` form, because its clients reach a restarted process without
listing the tools again and one holding the former schema would reject a result
without `result`; a text that is not one finite JSON object keeps the wrapper too
(`tests/test_single_encoded_results.py`).

`route_and_load`, `get_agent_context` and `refresh_persona_context` declare
`anthropic/maxResultSizeChars` at Claude Code's ceiling of 500,000 characters, as
`run_flow` and `get_flow` do ([flows](../flows/README.md)). A bundle at tier `deep`
can pass Claude Code's default of 50,000 shown characters (`src/result_size.py`);
without the declaration Claude Code saves such a result to a file and shows the
model its first 2 KB and the file's path, so the model has to read the four
blocks back in parts before it can apply them. No limit in code keeps a bundle
below the ceiling (a URL user rule alone may hold 64 KiB, and up to 32 can be
subscribed), so the value is the ceiling: a bundle over it still goes to a file,
and Claude Code can apply limits of its own. The declaration also replaces
`MAX_MCP_OUTPUT_TOKENS` for these tools, and a connected client reads it only when
it lists the tools again: reconnect the server (`/mcp`) after an update. It covers
tool results only; the agent slash prompts and `/ask` return their bundles as
prompts.

The client applies a response only if `replaces_activation_id` matches its active
activation (null for first load). Replayed activations are no-ops; stale responses
are ignored. Missing mandatory components produce `ERROR` with no partial
activation. A failed request leaves the previous state available. These application
rules belong to the client: the server cannot enforce the state of another app.

On every `SUCCESS`, replace `persona_block`, `rules_block`, `skills_block`, and
`implants_block`, including empty blocks. This replaces changed or removed rules
on switches, restores and refreshes instead of retaining stale instructions.
Preserve higher-priority instructions, facts, goals, constraints, permissions,
conversation history and tool results. This is logical revocation; MCP cannot erase earlier client
messages. No cache clearing, shared active-agent variable or conversation reset is
involved. Use the last successful footer on `keep`; logs record self-reported
activation and revision rather than proving behavioral compliance.

Keep the complete descriptor and exact footer in retained conversation context,
including summaries used during compaction. Losing a temporary tool variable
does not remove an activation that remains in the conversation. Before sending
the final answer, compose it with the saved footer and call `log_interaction`
with that exact text (without a time line), the current user request verbatim
apart from the redactions below, the descriptor, and the action (`keep`, `switch`,
`refresh`, or `restore`). Before the call, replace secrets and capability values
in every logged field with safe references and omit prohibited personal details.
Then
deliver the answer with the returned `timestamp` as its first line, followed by
an empty line, when the footer lists the `answer-timestamp` rule; with the rule
switched off or without a `timestamp`, add no line.

Text shown to the user before the final answer of a turn is a progress message
(#432; the "Progress messages" section of the protocol, with its compact form in
the server instructions, the `SUCCESS` instruction and the memory reminder). It
carries no footer or time line and is not logged, so the history keeps one entry
per turn, and it stays within one to three lines: what is done, what runs now, and
what the user will be asked next, if anything. It reports only changes since the
previous message and pastes no tool output, worker package or file contents. The
message that ends the turn is the final answer, with the footer and the log that
"Finish each answer" requires, however short: a status sent while a background
worker, a timer or another session is still running (#454), which also reports
only the changes since the previous status, and a question that ends the turn to
wait for the reply. A question asked through a host tool whose answer returns
within the turn does not end it. The compact form lies beyond the 2,048
characters that older Claude Code shows of the server instructions and is cut by
the 4,096 that current versions show, so Claude Code reads the definition from
the managed section and the `SUCCESS` instruction.

## Enrichment and storage

Agent metadata declares core, preferred and capable skills, plus preferred
implants. Tier inference selects lite, standard or deep depth; an inferred lite
request is promoted to standard when the agent declares preferred implants.
Clients cannot pass a tier, and no route forces one, so the
[meta route](#api) also yields a standard `universal_agent` bundle with its
preferred implants. A session-scoped bundle is kept through `NO_CHANGE`, so a
conversation that opens with a greeting does not stay on a lite bundle.
Mandatory rules and core skills are distinct from extra retrieved components.
Standard and deep tiers select relevant extras under the agent's declared skill
constraints. Refresh reads current source content before calculating its revision.

`RULES_ENABLED=0` disables the shared rules layer except the
[laws](../rules/README.md#laws-laiws), `human-decides` and `laiws`, that nothing below
leaves out of a bundle either. The web UI's installation-wide
switches (`flows/.user/components.json`, read on every build) leave a switched-off
rule, skill or implant out of persona bundles: its block, its `*_loaded` entry, its
footer entry and therefore `bundle_revision`; with every other rule off, `rules_block`
holds the laws alone. A flow persona's exact component lists and the per-query path ignore the
switches; see the [flow editor](shared-mcp-daemon.md#flow-editor). The optional intent classifier
is off by default (`INTENT_CLASSIFIER_ENABLED=0`). When enabled, it can contribute
the initial bundle tier. Per-query skill/implant budgets, persona-format
suppression and `IMPLANT_NEED_GATE` apply only to the per-query enrichment path
(`server._load_and_enrich`) that the evaluation harnesses use, because a bundle
persists across later requests until a switch, restore, or refresh.

Under the headless client profile (`AGENTS_CLIENT_PROFILE=headless`, #734) a
bundle is trimmed, because a one-shot run re-reads it on every later model call
(`src/engine/persona_bundle.py`, `src/engine/rules.py`). A `deep` tier is lowered
to `standard`; the implant count is the standard tier's two, which the agent's
declared implants fill first in declaration order but no longer raise; and
`agent-cooperation` and `thread-status` (`HEADLESS_OMITTED_RULES`) are left out of
`rules_block`, `rules_loaded` and the footer as if switched off in the web UI,
because a one-shot run has no chat title to keep and no peer sessions to coordinate
with. A flow persona's exact rule list is unchanged, with the laws added as always
([rules](../rules/README.md#loading)).

The semantic router uses `NumpyVectorStore`, local ONNX Runtime embeddings and a
bounded persistent routing cache. Every `SUCCESS` other than a restore, a refresh
or a flow's `persona_activation` stores the query and the loaded agent: routed loads, `get_agent_context` calls
(including selections after `ROUTE_REQUIRED`), agent slash prompts and the meta
route to `universal_agent`; an agent that the headless profile loaded from a cache
miss without a model choice is the exception and is not stored
([a cache miss](#a-cache-miss)). `route_and_load` then reuses a stored decision without
`ROUTE_REQUIRED` for a query within cosine distance `1 - ROUTER_SIMILARITY_THRESHOLD`
(0.05 by default), unless keyword validation overrides or rejects it. The cache
keeps its 500 newest entries; [Runtime and project boundaries](#runtime-and-project-boundaries)
says where it lives. The embedding model and thresholds come from
`src/engine/config.py`; no external model is called to decide `keep`. The
enriched-prompt TTL cache of the per-query path is separate from client persona state.

## Runtime and project boundaries

Both transports use the tools defined in `src/server.py`; HTTP excludes
`clear_session_cache`. Protocol handlers live in
`src/engine/persona.py`; `src/engine/persona_bundle.py` assembles fresh blocks and
their revision. `src/schemas/protocol.py` defines the descriptors and responses.
Each client conversation owns its activation; the shared HTTP daemon does not
hold one global active persona for all clients.

The daemon keeps derived router and history indexes in private service state;
its routing cache is shared by all HTTP clients and workspaces.
Standalone startup leases separate `data/stdio/` slots for concurrent processes
when process locking is available, each with its own routing cache; without it,
startup uses temporary derived storage. Skill and implant indexes are installation
data. The bounded enriched-prompt cache is process-local. Over stdio,
`clear_session_cache()` clears it; for HTTP, use
`.venv/bin/python -m src.daemon clear-cache`. Neither clears the routing cache.
Cache clearing is an administrative action and is not required for persona changes.

HTTP repository memory uses `X-Agents-Workspace` with a registered workspace
UUID. Global connections can route and load personas without that header; memory
without a resolved project uses the fallback behavior below. A tool's `workspace`
argument cannot replace a registered HTTP identity. Repository-scoped tools refuse a
`workspace` outside it with `workspace_mismatch`; history tools answer for the registered
workspace and add `workspace_note`. A path that resolves to an authorized root under
another spelling is that one directory, so it is answered for that root with the same
note instead of being refused; only the filesystem's own identity check decides that,
so two directories whose names differ only in case stay apart. Managed user-scope stdio
bridges register the session's safe existing directory automatically, including an
empty folder, and attach the header. They use Node when available and the
standard-library Python bridge otherwise.

Over stdio, non-empty `AGENTS_CLIENT_REPO_ROOT` decides alone. Otherwise a client
with MCP roots is checked per request: a sole distinct local root is selected
when `workspace` is omitted; several roots require an explicit `workspace` inside
a current declared root. With no usable root, an unverified model path cannot
enable memory. This selection reports `workspace.source` as
`workspace` and is never pinned as the process's first or last project. When the client does not declare
roots, use an existing `CLAUDE_PROJECT_DIR` or the launch directory; an unverified
model path cannot rebind that process. Directory resolution finds the nearest
`.git`, `CLAUDE.md` or `AGENTS.md`, or uses the safe existing directory itself.
Ordinary empty session folders need no per-project migration. Filesystem roots,
home and system/program directories are refused with `workspace_unsafe`;
automatic launch inference also rejects installation, runtime, application and
editor-extension directories. An unavailable cwd reports `workspace_required`
without selecting the installation (full resolution order:
[Repository Memory](memory.md)). The results of
`log_interaction` and `read_history` report `workspace` and `pid`, and
`history_last_error` after a failed history write. A `read_history` listing shows
long texts as previews and stays under Claude Code's 50,000-character limit; a
shortened entry carries `truncated`, `offset` reads the entries a listing left out,
and `read_history(entry_id=...)` returns an entry whole
([details](memory.md)). Without a resolved project, both use
the installation's fallback journal and say so in `instruction`. On `workspace_required`,
`workspace_unsafe` or `workspace_invalid` from another memory tool, keep routing and
report unavailable memory without retrying logging in a loop. For `needs_summary`, preserve `workspace_id`,
`repo_path`, and `repo_hash` in the follow-up write. See
[memory and errors](shared-mcp-daemon.md#memory-and-errors).

Repository workflows use the same workspace identity. `list_flows()`,
`get_flow`, `save_flow`, `delete_flow` and `set_flow_persona` handle built-in and
personal (`user:`) flows without a workspace; repository (`repo:`) flows and
`run_flow(...)` require one over HTTP. Over stdio they use the resolved client
root. Without a usable workspace, `run_flow` fails with `workspace_required`,
`workspace_unsafe` or `workspace_invalid`, and `get_flow`, `save_flow` or
`delete_flow` on a `repo:` flow fail with `repo_scope_unavailable`; neither falls
back to the installation. `run_flow` returns instructions bound to the caller's
`repo_path`. When the flow names a persona (in its frontmatter or chosen with
`set_flow_persona`), the result also carries `persona_activation`, a protocol 2
response built from the flow's title and `request`: pass `current_persona` to
`run_flow` and apply the activation as a switch before executing. It is compared
with the current activation by `bundle_revision`, not by agent name, and never
trains the routing cache; a later `refresh_persona_context` rebuilds the agent's
default bundle. A flow's `activation_id` starts with `flow-`. Beside the
activation, `previous_persona` returns the `current_persona` received (null
without one), the role the client switches back to once the flow is done; it is
absent when that descriptor is already a flow's activation, and
`get_agent_context` for a flow activation's own agent never answers `NO_CHANGE`:
it returns a new activation without the `flow-` mark, even with the same bundle;
a `refresh_persona_context` or a `force_reload` restore of that activation keeps
the mark. The current model then
executes the flow with its own tools. Loading a flow does not route or complete
the task. See the
[workflow contract](../flows/README.md#through-agents-core-mcp) and
[flow personas](../flows/README.md#choose-a-flows-agent-and-components).

## Startup and readiness

Over stdio the server answers `initialize` and `tools/list` right after cheap
setup (configuration, tool registration, the router's agent scan). Loading the
skill and implant stores, the embedding model and the rules cache happens in one
background daemon thread (`src/engine/readiness.py`) that `src/stdio_runtime.py`
starts before the Personal startup hook and `mcp.run()`. The Langfuse library is
imported on first traced call, never before the handshake. Startup logs carry a
timestamp and PID, and one line reports the PID, working directory, code
revision and per-phase durations when readiness completes.

Tools that need retrieval wait for readiness for at most `WARMUP_WAIT_SECONDS`
(default 20): `route_and_load`, `get_agent_context`, `refresh_persona_context`,
`load_implants`, `read_history` with `query`, `run_flow` when the selected flow
declares a persona, and the `ask` and per-agent prompts. Past the cap, persona tools return `ERROR` (for `run_flow`, in `persona_activation`) whose message starts with
`warming_up` (the bundle was not applied; retry in a few seconds), `load_implants`
and `read_history` return a `warming_up` text or status, and prompts embed the
same error in their message. Once this installation has completed a warmup, the
hint adds how long starts usually take here, how long this one has run and when to
retry ([warmup time](validated-claims.md#other-uses-of-the-filter)); it never changes
the cap. A failed initialization is stored and reported by
every gated call instead of hanging (`ERROR` from persona tools and prompts, an
error text from `load_implants`, `status: "error"` from `read_history`); the stdio process then needs a
restart once the cause is fixed. `read_history` with `query` waits as long again for
its history index and then returns the same status with the progress of the refresh,
which goes on in the background ([history index](memory-subsystem-spec.md#42-historymd-append-only-repo-root)).
Either way its answer lists the newest entries meanwhile. `list_agents`, `list_flows`,
`log_interaction`, recency `read_history` and its lookup by `entry_id` never wait; `log_interaction`
reports `langfuse: {"status": "skipped", "reason": "warming_up"}` while startup
runs. In stdio, a failed embedding or rules warmup is only logged, as before.
The HTTP daemon runs the same initializer, strict, before it reports ready, so
`/health` stays 503 until it completes and any failure marks the service failed.

## Compatibility

| Client instructions | Server | Result |
|---|---|---|
| Protocol 1 | Current | Calls omit `protocol_version` and receive protocol 2 bundles the instructions do not describe (an unknown `context_hash` is ignored); reinstall the instructions |
| Protocol 2 | Current | Conditional routing, structured bundles, no sampling |
| Protocol 2 | Predates protocol 2 | One incompatibility notice, then answers without an activated persona until the server is updated |

When MCP is unavailable, its footer and logging requirements have an explicit
fallback. A retained valid bundle keeps its descriptor and exact footer when
available; unavailable logging is skipped. A manually loaded prompt is attributed
as a manual role, without a fabricated descriptor, footer or component list. No bundle
brings the [priority-zero rule](../rules/README.md#priority-zero-human-decides) to such a
session, so the fallback names its file and states it in one sentence.
Once MCP returns, reload a manually loaded role or a retained role missing its
descriptor or exact footer through `get_agent_context` with `protocol_version=2` and
`force_reload=True`, using the last real descriptor if retained or null if none
exists. Resume normal attribution after that successful activation. A retained
MCP bundle with its descriptor and exact footer needs no reactivation solely
because connectivity returns.

## Installation, migration and rollback

`./scripts/init_repo.sh` (Windows: `scripts\init_repo.bat`) installs the protocol.
The [one-command `install.sh`](install.md#one-command-install-macos-and-linux)
(macOS and Linux) clones or updates the checkout (default `~/.agents-core`) and
runs `scripts/init_repo.sh --yes`, which accepts the global instruction and
routing-reminder prompts without asking.

Instruction installation and refresh (`scripts/install_instructions.py`, Codex
detection and target files) are described in
[Codex instruction installation](install.md#codex-instruction-installation);
they do not register MCP connections. On macOS, the shared daemon's
`migrate --clients codex` configures Codex's connection (see
[daemon installation and client migration](shared-mcp-daemon.md#installation-and-client-migration));
for standalone stdio, add the `[mcp_servers."Agents-Core"]` entry from
[Codex configuration](install.md#codex-configtoml) manually.

Client connections for Google Antigravity (`~/.gemini/config/mcp_config.json`), Cursor
(`~/.cursor/mcp.json`) and Claude Desktop (`claude_desktop_config.json`) are configured
during setup (`scripts/init_repo.sh` or `scripts\init_repo.bat`) or migrated to the shared daemon (see
[shared daemon client migration](shared-mcp-daemon.md#installation-and-client-migration)
and [alternate client configurations](shared-mcp-daemon.md#alternate-client-configurations)).
Standalone setup reserves a unique `<file>.backup.<unique-suffix>` snapshot before
updating an existing client file, so repeated runs never overwrite a prior backup.
A failed backup prevents the affected file's update. Both installers preserve an
existing MCP configuration that contains invalid JSON, report the affected path
and refuse its registration update. Unix setup stops
with a nonzero exit status when a client registration fails; it does not print
the successful initialization summary. Repair the file or restore a backup
before rerunning setup. A missing file can still be created.
Standalone Antigravity setup also installs the native plugin, startup rules and
workspace hook in the active native profile. A stable owner-private signing key
lives at `data/native-workspace/antigravity.json` in the installation; only its
absolute path is added as `AGENTS_WORKSPACE_AUTH_CONFIG` to the MCP entry.
Custom transports, external profiles and existing shared-service connections are
preserved. The hook, registry, rules, key and registration use one backed-up,
journaled update. Repeat setup reuses the signing key.
For Antigravity, user-scope migration provisions a stdio bridge
(`bridges/antigravity-auto.json`) and an Antigravity plugin
(`~/.gemini/config/plugins/agents-core`) with a `PreToolUse` lifecycle hook.
The plugin also installs `rules/AGENTS.md` from the canonical managed routing
template. Antigravity merges these plugin rules into its active rule set before
the first response, so bootstrap does not depend on the model first discovering
or choosing an MCP tool. The rules require initial activation, completing
`ROUTE_REQUIRED`, the exact footer and logging before final output.
The same migration registers and enables `plugins.agents-core` in
`~/.gemini/config/config.json`, preserving other plugins, user settings and
existing custom fields. The registry, manifest, hooks and rules share the migration's
backup, rollback and restore. Rules outside the managed markers are preserved;
malformed marker pairs or registry objects stop migration before files are changed.
Rerun user-scope migration and restart Antigravity for existing installations;
verify a fresh chat without a role, footer or logging reminder. Installer and
server tests verify delivered instructions, not guaranteed compliance by every model.
Because Antigravity launches stdio MCP servers from `/` without project
environment variables or MCP roots, the lifecycle hook authenticates the active
workspace path (`workspacePaths[0]`) using an HMAC-SHA256 signature keyed by the
daemon bearer token, or the standalone installation key (`workspace_signature`).
Standalone consumes this metadata before strict tool argument validation and
binds the verified directory to that one request, resetting it on completion or
error. It never pins a shared process to a previous standalone request. If a
former standalone entry later forwards through the shared service, the bridge
also verifies its installation-bound native key while keeping the daemon's
separate HTTP credentials. The hook returns `decision: "ask"`
to preserve Antigravity's approval policy, including the user's **Always Allow**
choice. Unless a non-empty `AGENTS_CLIENT_REPO_ROOT` overrides the auto session,
the stdio bridge verifies the signature and registers the workspace
with `origin: "hook"`: a safe existing folder needs no `.git`, `CLAUDE.md` or
`AGENTS.md` marker; unsafe system, program, filesystem-root and home directories
are refused. The signature authenticates the local hook's client-supplied path;
an unsigned model claim grants no workspace authority. The supplied bridge and
lifecycle hook use Node when available and standard-library Python otherwise.
A rootless client launched from `/` needs that trusted hook or an explicit project
binding; Python fallback does not infer a project from `/`.
After successful verification and registration, the auto bridge binds the
session to that workspace and attaches `X-Agents-Workspace` to tool requests.
Later authenticated workspace switches update the binding, so calls without a
`workspace` argument follow the active project (#260). A non-empty
`AGENTS_CLIENT_REPO_ROOT` remains authoritative: it selects the auto session
workspace before signature verification, so signed calls do not register or
change that binding.

The installers and `scripts/install_instructions.py` use the same Claude profile:
`$CLAUDE_CONFIG_DIR` when that variable is non-empty, otherwise `~/.claude`. It
holds `CLAUDE.md` and `memory/`. A non-empty `CLAUDE_CONFIG_DIR`, an existing
profile directory or `~/.claude.json`, or an available `claude` command counts as
a detected Claude client.

`scripts/install_instructions.py` also refreshes an existing Antigravity plugin's `~/.gemini/config/plugins/agents-core/rules/AGENTS.md`; select it with `--clients antigravity`. It skips an absent rules file and does not provision or enable the plugin or change connection settings and hooks. Cursor and standalone Claude Desktop receive the shared contract in MCP initialization rather than a global file managed by this command; reconnect them after a server instruction update. Fresh sessions are needed for changed client startup rules.

The checked-in `CLAUDE.md` uses the same managed section. Global installation does
not modify this tracked file. The protocol text has one source, the section files
in `src/engine/protocol/`: each holds one protocol section with its variants side
by side (`full` for the instruction files, `compact` for the text that the MCP
instructions, the `SUCCESS` instruction and the memory reminder share, and a
surface's own wording where it needs one); the `pointer` section holds the short
texts sent instead of one the client already holds. `src/engine/protocol_text.py` composes
every surface, in an order that keeps the per-turn rules inside the first 2,048
characters of the MCP instructions, all that Claude Code showed before v2.1.296.
The 4,096 characters it shows now add the first-work rule, the validation trigger
(validate every output, require `valid: true`, read both tools' descriptions, and
the fallback when an endpoint is unavailable) and the exact-name loading sentence.
The delegation exchange itself no longer has to fit there: its procedure is in
the descriptions of `get_subagent_context` and `validate_subagent_result`
(`TOOL_PARTS`), which Claude Code shows in full once tool search loads them.
After editing a section, run
`.venv/bin/python -m src.engine.protocol_text --write` (or use
`.venv\Scripts\python.exe` on Windows): it regenerates the template, the memory
reminder and this checkout's managed section, replacing only the text between the
markers; `--check` lists stale files. `tests/test_protocol_text.py` fails on a
stale file and on a sentence the source states in two places, and
`tests/test_log_interaction_contract.py` on a server instruction that leaves its
window.

Both installers replace only the marked routing section and back up changed
files. The shared instruction writer retains the three newest backups per file
whose names end in `.backup.<timestamp>`, accepting both the legacy 10-digit
seconds and the current nanosecond format of 19 digits or, once the counter
reaches it, more. It removes older matching regular files after a successful
write or an unchanged-content check. An unchanged update creates no backup.
Backup creation reserves a distinct name even when the clock returns a timestamp
already in use, and the snapshot is created private and takes the original's mode
and timestamps only once its bytes are in place, so a private instruction file is
never readable by others while it is copied. A backup of content the installer
did not write, which only
[`install_review_config.py --force`](review-config.md) creates, is named
`.backup.kept.<timestamp>` and stays out of that rotation: it is the only copy of
those bytes, so, like a backup you named yourself, you remove it. Named manual
backups, other filename formats and symlink backups are
preserved; MCP configuration backups use separate logic.
Malformed routing markers stop the update without rewriting the target. A
symlinked instruction, reminder or index file is refused unchanged; update its
target manually.

Each write opens the destination's parent directory and the destination itself
once and runs the backup, the temporary file, the rename and the pruning against
those descriptors, so a directory replaced by a symlink or another node put at the
destination after a caller's check cannot move the write or feed the backup
content from elsewhere. The destination is refused, with nothing written, when it
is not a regular file, a FIFO for instance, or when it carries a second hard
link, whose content the backup would copy and whose other name the write would
break. The managed section is rendered from the bytes that same descriptor reads.
A descriptor pins a node and not a name, so the write compares the destination's
identity again immediately before the rename and refuses when another node has
taken the name, leaving that file and the snapshot of the bytes it read. It opens
the name again for that comparison, because a descriptor stat and a path stat do
not agree about the change time everywhere: on Windows with Python 3.14 the
descriptor reports the change time of one untouched file and the path reports its
creation time. A name it can no longer open the same way is refused as well, and
the device and inode of the name itself, which the two calls do agree on, must
still match the node that was opened, so a symlink that took the name where
O_NOFOLLOW does not exist is refused rather than replaced. That narrows the
window rather than closing it: no portable rename refuses an unexpected
destination.
Pinning the parent directory needs the `dir_fd` arguments of the platform's
`openat` family and is therefore POSIX-only; on Windows the steps run against the
path, as they did before.

The installers migrate `feedback_agents_core_routing.md` in the Claude profile's
`memory/` directory only when its bytes exactly match the current template or a
previously generated one in
[`scripts/templates/legacy/`](../scripts/templates/legacy/README.md), including the
protocol 1 reminder; the old protocol 1 index line is replaced too. A changed reminder or index
entry is preserved with a warning naming the file and manual correction. Windows
migrates an existing reminder but never creates one when absent. Other project
memory is untouched.

When migrating from protocol 1, search the instructions and memory you maintain for
`always route_and_load`, `Before answering ANY user query`, and equivalent
unconditional routing rules. Replace those conflicts with local suitability
assessment. The server cannot scan a remote client's home directory or override
user instructions through tool output.

Protocol 1 cannot be rolled back to on a current server. Restoring older
instructions from backups requires checking out a server revision before
2026-09-29 as well. Preserve all unrelated user content and conversation history;
restoring a whole backup over subsequent user edits requires merging those edits
first.

## Validation

Run deterministic contract and migration tests from the checkout root:

```bash
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_persona_protocol.py tests/test_persona_bundle.py tests/test_install_instructions.py tests/test_installer_instructions.py tests/test_codex_instructions.py tests/test_protocol_migration.py tests/test_protocol_text.py tests/test_instruction_pointers.py tests/test_flow_result_size.py tests/test_cooperation_instructions.py tests/test_log_interaction_contract.py tests/test_log_interaction_async.py tests/test_cold_routing.py tests/test_single_encoded_results.py tests/test_readiness.py tests/test_version.py -q
```

See [tests/README.md](../tests/README.md) for the full suite, model prerequisites,
and optional integration tests. These checks validate server and migration
contracts; they do not by themselves validate a client's behavior. The dialogue
runner in `evals/runners/run_persona_dialogues.py` drives real Codex/Claude sessions,
retains protocol instructions and records actual MCP traces. Evaluate Russian and
English continuations, role switches, retained facts, recovery and failures with
three independent repeats for each claimed client/model combination. Report
unnecessary routing/refresh calls, missed switches, tool-result sizes and latency;
never infer successful behavior solely from the server returning valid JSON.

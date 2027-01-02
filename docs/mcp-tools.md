# MCP tool index

Use this index to find the maintained behavior reference for every tool served by
the main Agents-Core server. Start with the [agent guide](agent-guide.md) for a
task-oriented introduction. The connected server's `tools/list` schema supplies
the exact arguments and defaults for the installed revision; this page does not
replace that schema or grant permission to call a mutating tool.

The registrations live in [server.py](../src/server.py),
[artifact tools](../src/artifacts/tools.py), [timer tools](../src/watch/tools.py) and
[local inference tools](../src/local_inference/tools.py). The optional
[document OCR server](../src/mcp_servers/document_ocr/README.md) has its own
connection and tools. Agent slash commands and `/ask` are MCP prompts rather
than tools; see [routing](routing_flow.md).

The static index and its badge count native registered tools. The
[MCP proxy](mcp-proxy.md) adds app-scoped HTTP/stdio aliases from cached upstream
catalogs, such as `blincho__get_status`; those dynamic names are not part of this
denominator. Their schemas and availability depend on the confirmed upstream
revision, the local app selection and an MCP reconnect. The proxy reuses the
existing daemon endpoint; dynamic aliases do not add native registrations.

## Personas and discovery

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `list_agents` | Inspect installed role metadata; does not activate a persona | [Agent catalog](../agents/README.md) |
| `route_and_load` | Initial role selection or a needed specialization switch; finish `ROUTE_REQUIRED` with a load | [Routing protocol](routing_flow.md) |
| `get_agent_context` | Load an explicitly selected role, or restore it with the retained descriptor | [Routing protocol](routing_flow.md) |
| `refresh_persona_context` | Refresh components for the same role; replace a complete changed bundle | [Routing protocol](routing_flow.md) |
| `load_implants` | Retrieve cognitive strategies by query or task type; does not activate a persona | [Implants](../implants/README.md) |
| `clear_session_cache` | Administrative shared-cache reset; unnecessary for role switches | [Routing protocol](routing_flow.md) |

## Repository context and turn history

Pass the caller's absolute `workspace` where supported. HTTP uses the registered
workspace header; a `workspace` argument does not rebind that connection. It is covered
by the registered root or by one of the owner-registered physical checkouts beside it, so a
session in a linked worktree of the registered repository is answered for that repository,
and a path that resolves to one of those roots under another spelling is answered for it
too, with the note instead of a refusal.
`describe_repo`, `write_repo_summary`, `run_flow` and `list_flows` (`scope=repo`) refuse an
argument outside all of them with `workspace_mismatch`, and so does `claim_record`, which
then writes nothing; `get_flow`, `save_flow`, `delete_flow` and `set_flow_persona` keep
answering for `builtin:` and `user:` flows and carry the same code and both roots when a
`repo:` flow is wanted; `log_interaction`, `read_history`, `read_shared_memory` and
`claim_lookup` answer for the registered workspace and add `workspace_note`; the two
activation tools report it in `repo_context`, whose description is the checkout the
session runs in and which is reported once per caller. The nine
cooperation tools do follow the argument as the physical checkout, inside an
owner-registered checkout grant. Stdio has its own root-selection rules. See
[workspace targeting](routing_flow.md).

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `describe_repo` | Read context or return `needs_summary`, or `not_a_repository` for a folder that is neither a git work tree nor marked by its own `CLAUDE.md` or `AGENTS.md`. `up-to-date` and `needs_summary` carry `graph`, an overview of the links between folders; `node="<file or folder>"` returns that node's neighbours with `file:line` instead (`status: "node"`, or an error `unknown_node` with `similar` paths). Does not write project files | [Repository memory](memory.md), [the repository graph](memory.md#the-repository-graph) |
| `write_repo_summary` | Explicitly persist a description using its repository fingerprint; refuses installation/source roots and plain folders (`not_a_repository`) | [Repository memory](memory.md) |
| `read_history` | Read recent, semantic or exact-entry history, optionally by exact `tag` and between `since` and `until` (a bounded answer repeats the range it applied in `range`); inspect returned workspace and errors. Recent and entry reads return `metadata` with any turn record; semantic reads do not, and fold a turn's copies into one row (`copies`) and rank a replaced entry below its replacement (`superseded_by`). Every answer carries the server's `now` and every entry its `as_of`, `as_of_source` and `age_days` | [Memory operations](shared-mcp-daemon.md#memory-and-errors), [turn records](turn-records.md), [dates in answers](memory.md#dates-in-answers), [actuality](memory.md#actuality) |
| `read_shared_memory` | Read the AI clients' native memory on this machine (Claude Code, Codex), recent, searched or one fact with as much text as fits, with each fact's sources and its `as_of`, `as_of_source` and `age_days` against the answer's `now`; read-only, skips files with a detected credential and counts them in `skipped` | [Shared memory](shared-memory.md), [dates in answers](memory.md#dates-in-answers) |
| `claim_record` | Append one verdict (`confirmed` or `refuted`, level `V1`..`V4`) about a factual claim to the workspace's validated-claims store, optionally with the date of its evidence (`observed_at`, `source_date`), an end of validity (`valid_until`) and the claim it replaces (`supersedes`); returns the claim's filtered state and whether the verdict contradicts what the store believed. Append-only; never overwrites | [Validated claims](validated-claims.md) |
| `claim_lookup` | Read one claim with its newest verdicts, or list claims by text and state (`supported`, `stale`, `contested`, `uncertain`, `refuted`) with the probability it holds now, its due date, the importance levels it can be reused for, and its age and `freshness` against the answer's `now`; read-only | [Validated claims](validated-claims.md), [dates in answers](memory.md#dates-in-answers) |
| `log_interaction` | Record the exact composed answer (without the time line) and the verbatim request, both with secrets and capability values replaced by safe references and prohibited personal details omitted, together with the retained persona attribution, before delivery; the caller reads `history.state` for `durably_accepted`, because a failed write or a key conflict returns an error instead. An optional closed `record` keeps the turn's numbers; an invalid one is refused and nothing is written; an optional closed `actuality` says how current the answer is and which entries it `supersedes`, and is refused the same way; `journal=false` keeps the turn out of the journal, also for a Stop hook that logs turns, on a server that knows the parameter: only a `history.status` of `withheld` says nothing was written, and an older server writes the turn | [Call and results](memory-acceptance.md#the-log_interaction-call), [routing protocol](routing_flow.md), [turn records](turn-records.md), [actuality](memory.md#actuality) |

## Decisions for the user

A question that needs the user's decision goes into the workspace's decision queue with
its options, a recommendation and links, and the user answers it in the Decisions tab of
the [web UI](shared-mcp-daemon.md#flow-editor), signed with a passkey once one is
enrolled. The queue is a tamper-evident hash chain ([specification](decisions-spec/0000-core.md)).
The tools resolve the workspace as the work-map tools do: `decision_update` refuses a
`workspace` argument outside the registered root with `workspace_mismatch` and then writes
nothing, and `decision_view` answers for the registered workspace and adds
`workspace_note`.

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `decision_update` | Ask, revise or withdraw a decision (an ask may name `follows_from`; one that names an `action {tool, input}` asks about exactly that call, which the [gate](human-gate.md) then holds until the human approved it), record an answer the user gave in the chat (`answer_from_chat`, with the user's words verbatim and who recorded them), or record an `outcome` an agent saw (verdict, note, links, the agent); every operation takes an optional `ext`, whose strings, like every text, hold no character that draws nothing or no ink, no tab or space other than U+0020, no overlay mark and no more than three combining marks in a row, and start and end with no space and hold no two in a row (a text keeps line breaks and up to 12 spaces of indentation, a `url` is printable ASCII); 1 to 50 operations applied together or not at all; append-only, refused with `chain_broken` while the log fails its check, with `store_busy` while another process holds its lock longer than ten seconds, and with `memory_unavailable`, nothing written, while the daemon's memory of the heads it saw cannot be held for the write; an applied write answers the head it produced (`chain_head`), which the daemon remembers, and `head_warning` when the log no longer holds the head it remembered or the memory could not be written after the append. The user's own actions (answer, defer, comment, reopen, accept recommendations, the user's outcome, opening a decision, publishing what followed an opening) belong to the web UI and are refused with `ui_only`; agents never sign, and what an agent adds to an opened decision stays private until the user publishes it | [Decision queue](decisions.md) |
| `decision_view` | List the open decisions (with the deferred ones now due), the answered, deferred, withdrawn or `review_due` ones, or those answered since a time, priority now first; read one decision with its history, outcomes, comments, `follows_from` and `led_to`; or `mode: stats`, counts per signer key with no text; every history entry carries its own text, its signer and `signer_enrolled`, which says whether the passkey enrolled in this installation (its whole public key) signed it, and an opened decision says whether that passkey's opening or publish shares it (`published`); it reads with the registry id this installation's registry holds for the workspace, which every signed statement must name, and answers it as `workspace_id`, or null with `workspace_id_note` for a directory the registry does not know, whose statements are then held to no workspace, and `lineage_note` when the registry's lineage cannot be read, so that no earlier id was taken; every answer carries `chain_head` and `integrity`, and `head_warning` when the log no longer holds the newest head the daemon saw of it or that memory cannot be used; read-only | [Decision queue](decisions.md#reading-the-queue) |

## Timers

The shared service keeps timers for its sessions. All four tools answer for the registered
workspace and refuse a `workspace` argument outside it with `workspace_mismatch`; a server
without the service refuses them with `service_unavailable`.

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `watch_create` | Set a timer with a purpose, at a time or after a number of seconds up to 366 days ahead, optionally for a step of a work map; a time without an offset is the computer's local time on that date. Returns the `wait_command` whose end wakes the chat. It starts nothing itself | [Durable timers](watches.md) |
| `watch_list` | List the project's timers: by default those that wait and those that fired and were not closed, with `waited_on` for one that a command waits for now and `taken_at` for one that a chat has in hand; `lost` counts the open timers of projects whose folder is gone, and `state: lost` lists them | [Durable timers](watches.md) |
| `watch_read` | Read timers by id; with `take` a fired one goes to one chat for six hours, so that two do not act on it. Notes when a fired one was first told to somebody | [Durable timers](watches.md) |
| `watch_cancel` | Close timers: a waiting one is cancelled, a fired one marked handled; a closed one stays readable for 30 days | [Durable timers](watches.md) |

## Reusable flows and user rules

Flow mutations concern personal/repository copies or overlays. Editing a built-in
source file for a repository contribution belongs in a development worktree.
URL rules are separate subscriptions; changes do not alter already issued
persona bundles. Read before editing and use the current revision for tools
that require optimistic concurrency.

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `list_flows` | Discover built-in, personal and repository procedures and overrides, with the flows of [attached libraries](../flows/README.md#attached-libraries) and those two libraries hold (`overlaps`), which are not applied | [Workflow catalog](../flows/README.md) |
| `get_flow` | Read current text, upstream text or a saved version before an edit; `library` names one attached library's copy, as in `save_flow` and `delete_flow` | [Workflow library](../flows/README.md) |
| `run_flow` | Return a user-requested procedure bound to its target; `needs_execution` requires the current model to execute it. A flow persona's `persona_activation` comes with `previous_persona`, the caller's `current_persona` (null without one), the role to switch back to once the flow is done; it is absent when that descriptor is already a flow's activation (`activation_id` starting with `flow-`) | [Workflow execution](../flows/README.md) |
| `save_flow` | Save complete Markdown to a personal or repository flow with the expected revision | [Workflow library](../flows/README.md) |
| `delete_flow` | Remove a requested local flow; saved history remains | [Workflow library](../flows/README.md) |
| `set_flow_persona` | Set or reset the user's agent/component overlay without copying built-in text | [Flow personas](../flows/README.md) |
| `list_user_rules` | List subscriptions and cached refresh errors without fetching sources | [User rules](user-rules.md) |
| `get_user_rule` | Read accepted content, revision and cached versions | [User rules](user-rules.md) |
| `subscribe_user_rule` | Fetch and validate a requested HTTPS MDC rule; token values stay outside arguments | [User rules](user-rules.md) |
| `refresh_user_rule` | Explicitly fetch an existing subscription; a failed fetch preserves accepted content | [User rules](user-rules.md) |
| `set_user_rule_enabled` | Enable or disable an accepted subscription without a fetch | [User rules](user-rules.md) |
| `rollback_user_rule` | Restore a cached content hash without a fetch; preserve the enabled state | [User rules](user-rules.md) |
| `delete_user_rule` | Remove the subscription and cached versions; local rollback is unavailable | [User rules](user-rules.md) |

## Delegated tasks and exact artifacts

Preparation does not launch a worker. The host launches it with the receipt's
`launch` text (inline delivery: the compact package), and the parent keeps the
receipt's `contract_revision` (inline: the original contract). Structural
validation and artifact integrity checks have different purposes; neither
proves that a worker's conclusions are correct.

The three artifact readers, `artifact_manifest_get`, `artifact_read` and
`artifact_manifest_verify`, take an optional `workspace` and refuse one outside
the registered root with `workspace_mismatch`, as `get_subagent_context` and
`workmap_update` do, while `workmap_view` answers for the registered workspace
and adds `workspace_note`; the other three artifact tools take no `workspace`.

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `get_subagent_context` | Prepare one scoped assignment and its contract, after a preflight that refuses a brief which contradicts the result format or names a worktree cut from the wrong parent and warns about a relative write path; by default store the package in a private file and return a receipt with the worker's `launch` text; plain-text or JSON result format; optional model-tier selection | [Worker contract](subagent-contract.md), [brief preflight](subagent-contract.md#brief-preflight), [model tiers](subagent-model-tiers.md) |
| `validate_subagent_result` | Validate every returned/revised result (text or JSON, or a `result_ref` to a result file or worker transcript) against the contract stored at preparation (`contract_revision`) or retained from an inline package; read-only: it never writes workspace or work-map state, and its only write is a line of the installation's local usage ledger (rejection codes and a transcript's usage counters, on by default) | [Worker contract](subagent-contract.md), [ledger](subagent-model-tiers.md#ledger) |
| `workmap_update` | Write a task's work map: add nodes and edges, set the parent's own statuses (`done` with a reason and a `ref` for work finished before the map or outside it, `accepted` on a `needs_attention` result with a reason), carry the open nodes of another map into it, give the map a title, close it; up to 50 operations applied together, refused on a stale `expected_revision`; append-only, and server-owned statuses are refused | [Work map plan](workmap-plan.md) |
| `workmap_view` | List the workspace's work maps by title, or read one top-down within a character budget, only the nodes changed after a revision, one node's record, a node's stored result, or a fixed sample of its evidence to spot-check; read-only; its description carries the rule that a thread working on an open map links that map by its task id in its answer footer | [Work map plan](workmap-plan.md#web-view-and-footer-link) |
| `workmap_submit` | Submit the result of a package bound to a work-map node by its `contract_revision`: validate it as `validate_subagent_result` does and record it on the node, the first valid result once, with the usage counters of a transcript it was read from; a refusal keeps `valid: true`, names its code and, when no resubmission changes it, the reason | [Work-map binding](subagent-contract.md#work-map-binding), [usage records](workmap-plan.md#usage-records) |
| `artifact_publish` | Publish immutable UTF-8 task data in the workspace store | [Shared artifacts](shared-artifacts.md) |
| `artifact_manifest_create` | Pin selected artifacts, hashes and purposes for a task | [Shared artifacts](shared-artifacts.md) |
| `artifact_manifest_get` | Read the exact active pinned manifest | [Shared artifacts](shared-artifacts.md) |
| `artifact_read` | Read verified UTF-8 byte slices through `next_offset` until `eof` | [Shared artifacts](shared-artifacts.md) |
| `artifact_manifest_verify` | Recheck access, active lifetime and every pinned artifact before acceptance | [Shared artifacts](shared-artifacts.md) |
| `artifact_manifest_release` | End future access without deleting stored bytes | [Shared artifacts](shared-artifacts.md) |

## Cooperation between executions

The owner must enable one shared daemon authority. Capabilities remain private.
Declarations and resource claims coordinate participants; they do not fence
filesystem writes or grant host permissions. Complete request/response schemas
are available as `agents-core://cooperation/schema` from the connected server, each
model defined once and referenced as `#/schemas/<Name>` within that one document, and one
model with its references alone from `agents-core://cooperation/schema/{name}`. Each tool
lists an open output schema naming its own closed one there rather than the closure itself,
and validates every response against its model before sending it.

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `cooperation_register` | Register a bounded execution scope and retain its private capability | [Runtime operations](agent-cooperation/runtime.md) |
| `cooperation_read` | Read paginated public state/events at a consistent revision | [Runtime operations](agent-cooperation/runtime.md) |
| `cooperation_apply` | Apply an authenticated revision/generation-checked metadata action | [Runtime operations](agent-cooperation/runtime.md) |
| `cooperation_send` | Persist an authorized private message; delivery is not consent | [Mailbox workflow](agent-cooperation/runtime.md#mailbox-workflow) |
| `cooperation_receive` | Read pending private inbox messages without acknowledging them | [Mailbox workflow](agent-cooperation/runtime.md#mailbox-workflow) |
| `cooperation_ack` | Acknowledge delivery without accepting work, artifacts or agreements | [Mailbox workflow](agent-cooperation/runtime.md#mailbox-workflow) |
| `cooperation_request_status` | Inspect request delivery separately from declared processing state | [Request tracking](agent-cooperation/runtime.md#request-tracking-and-event-waits) |
| `cooperation_request_update` | Update a request with its current revision and a stable operation ID | [Request tracking](agent-cooperation/runtime.md#request-tracking-and-event-waits) |
| `cooperation_wait` | Await bounded durable notifications with a separate cursor; never wakes an idle model | [Event waits](agent-cooperation/runtime.md#request-tracking-and-event-waits) |

## Optional local completions

The shared HTTP daemon brokers these tools only when the owner enables and
configures the capability. Status reads start no model. Context and grant
capabilities stay outside prompts and logs. Generation is one bounded textual
completion, with explicit polling and cancellation; it is not a native worker
or a tool-execution loop.

| Tool | Purpose and boundary | Reference |
|---|---|---|
| `local_inference_status` | Read enablement, readiness, capabilities and owner limits | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_context_create` | Capture immutable shared text, allowed files or a pinned manifest without starting a model | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_context_grant` | Create a separate bounded access grant; caps do not reserve shared credits | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_context_revoke` | Revoke a child grant and fence its active work | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_generate` | Submit one idempotently identified bounded completion and receive its job ID | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_generation_result` | Read retained job state/output; disconnecting a poll does not cancel it | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_generation_cancel` | Explicitly cancel a job for all pollers | [Local inference operations](shared-mcp-daemon.md#local-inference) |
| `local_context_release` | Release a context and fence its jobs and future access | [Local inference operations](shared-mcp-daemon.md#local-inference) |

## Keep the index current

From the repository root, run:

```bash
.venv/bin/python scripts/check_docs.py
```

The check compares these tool rows with production decorators and the artifact
and local-inference registration lists, without importing the server or starting
models. It also rejects a stale [MCP API docs badge](badges/mcp-api-docs.svg);
regenerate it with `--update-badge` after changing tool/index coverage. The
[quality guide](quality-checks.md) defines the metric's limits.
The checker also checks tracked Markdown links, images and heading/explicit HTML
anchors. Supply paths to include newly created untracked documents before
staging. It does not fetch external URLs, validate arbitrary HTML navigation or
prove semantic documentation coverage; use the
[documentation refresh](../flows/documentation-refresh.md) for that review.

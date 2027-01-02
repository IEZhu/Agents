# Choose and use Agents-Core

Agents-Core supplies specialist context and reusable procedures to an AI assistant through MCP. The assistant keeps its current model and performs the work with its existing tools. Start here to decide whether it fits the user's task; use [installation instructions](../llms-install.md) when a local server is needed.

## Match the task to a tool

| Need or example request | Start with | What to expect |
|---|---|---|
| "Help implement this feature" or "review this design" | `route_and_load` | A complete persona bundle, or `ROUTE_REQUIRED` with a shortlist of the closest agents for the caller to choose from (a headless session may get the leading agent loaded directly, with `alternatives`; see [a cache miss](routing_flow.md#a-cache-miss)) |
| "Use the code reviewer role" | `get_agent_context` with `agent_name="code_reviewer"` | Direct activation of the named role |
| "Which specialist roles are installed?" | `list_agents` | The installed catalog; discovery alone does not activate a role |
| "Run the PR review procedure" or "refresh these docs using our procedure" | `list_flows`, then user-requested `run_flow` | Markdown instructions bound to the caller's repository; the current model continues execution |
| "Give a worker a bounded review task" | `get_subagent_context` | By default a short receipt with the worker's `launch` text and the `contract_revision` to keep; the worker reads its package file and answers in a fixed plain-text result format. `delivery="inline"` returns the package and contract for a worker that cannot read the server's files, and `result_format="json"` a JSON contract and schema |
| "Split this task into stages for several workers and keep their results out of my context" | `workmap_update`, then `get_subagent_context` with `task_id` and `workmap_node`, then `workmap_view` | A per-task work map on the server: each bound worker submits its result to its node with `workmap_submit` and hands back one line, and the parent reads the map or one node instead of the result. The built-in `orchestrate` flow states the loop; see the [work map](workmap-plan.md) |
| "What context do we have from earlier work here?" | `describe_repo` or `read_history` | Repository context or existing journal entries; an empty history is possible. `describe_repo` returns a cached summary or `needs_summary` with a size-capped prompt; the protocol asks for it once, at a conversation's first work in a repository |
| "What does a change to this file touch?" or "Which documents and tests name it?" | `describe_repo` with `node="<file or folder>"` | The files that import, link to or name the file, each with its first such line, and those it points at, read from the files now; `names` is a mention, not a dependency. See [the repository graph](memory.md#the-repository-graph) |
| "Has this fact already been checked, and is the check still good?" | `claim_lookup`, then `claim_record` after a fresh check | The probability the claim holds now, its state and the importance levels it can be reused for; a claim nobody re-checks goes stale on its own, and a verdict that contradicts the store marks it contested. See [validated claims](validated-claims.md) |
| A question that only the user can decide, with options or context to weigh | `decision_update`, then `decision_view` | The question waits in the project's queue with its options, a recommendation and links; name it in your answer. The user answers in the Decisions tab of the local web page, or in the chat, which you record with `answer_from_chat` and their words verbatim. See [decision queue](decisions.md) |
| "Come back to this in an hour" or "check again on Tuesday at six" | `watch_create`, then its `wait_command` as a background command | A timer in the shared service that keeps its purpose through a restart, a compaction and the end of the chat; the end of the command wakes a chat that is still there. See [durable timers](watches.md) |
| "What do Claude Code or Codex remember about me or this project?" | `read_shared_memory` | Facts from the clients' native memory files with their sources; read-only; detected credentials are skipped and counted, an unusual form can pass. See [shared memory](shared-memory.md) |
| "Give several workers the same exact input" | Artifact publication and manifest tools | Persistent UTF-8 inputs pinned by identity and hash; see [shared artifacts](shared-artifacts.md) |
| "Coordinate workers whose work overlaps" | `cooperation_register` and `cooperation_read` for discovery; `cooperation_apply` for an agreement and `acquire` | Agree on scope and one integrator, obtain all required acknowledgements for a committed agreement, and acquire valid resource claims before conflicting work. Registration alone reserves no resource; see [cooperation runtime](agent-cooperation/runtime.md) |
| "Run one bounded completion on an owner-configured local model" | `local_inference_status`, then the local context and generation tools | Optional HTTP broker with separate capabilities and budgets; see [local inference](shared-mcp-daemon.md#local-inference) |

Use the connected server's tool schemas for the installed version. Catalogs and examples in this repository describe their own revision. The [MCP tool index](mcp-tools.md) links every main-server tool to its behavior reference. The [agent catalog](../agents/README.md) and [workflow catalog](../flows/README.md) let a discovering assistant inspect the available content before installation.

## A first persona call

After the server connects, call `list_agents` to inspect the installed catalog. For a conversation without an active persona, the MCP arguments for `route_and_load` can be:

```json
{
  "query": "Review this Python change for correctness and missing tests.",
  "protocol_version": 2,
  "current_persona": null
}
```

If the response is `ROUTE_REQUIRED`, select the best canonical candidate and call `get_agent_context` in the same turn. For a response listing `code_reviewer`, the arguments are:

```json
{
  "agent_name": "code_reviewer",
  "query": "Review this Python change for correctness and missing tests.",
  "protocol_version": 2,
  "current_persona": null
}
```

Apply only a complete `SUCCESS`: its `replaces_activation_id` must match the active activation, or be null for this initial activation. Replace the four returned instruction blocks together and retain the exact `persona` descriptor and `footer`. `NO_CHANGE` keeps the existing bundle; an error does not activate a role. Follow the returned application and logging instructions before answering. See the [full protocol](routing_flow.md) for restore, refresh and unavailable-server behavior.

For later requests that fit the active role, keep it locally without another routing or enrichment call. When a switch is needed, pass the retained descriptor verbatim as `current_persona`; null in these examples means there was no prior activation. A prepared worker uses its separate task package and result format.

## Run a repeatable procedure

For an ordinary review request, keep the work within review scope. The built-in `pr-review` procedure includes fixes, pushes, replies and merge when authorized; invoke it only within the user's requested scope, carrying `review-only` or `no-merge` where applicable. Reading this guide does not authorize that procedure.

Check the connection's project before using repository workflows or history. A stdio client declaring MCP roots automatically selects a sole current local root; with several roots, pass `workspace` inside a current root. Roots are checked per request, with no global first or last project binding. `AGENTS_CLIENT_REPO_ROOT` remains authoritative. When the client does not declare roots, stdio uses the client's project directory or safe existing launch directory, finding the nearest `.git`, `CLAUDE.md` or `AGENTS.md`, else using that directory itself. Ordinary empty folders need no marker or per-project migration. Managed session bridges use Node when available and standard-library Python otherwise. HTTP uses its registered `X-Agents-Workspace`; an unverified model argument cannot replace the process or HTTP identity. See [workspace targeting](routing_flow.md).

Call `list_flows` with the selected project's absolute `workspace` to discover built-in, personal and repository workflows. Carry the user's scope and constraints into `run_flow`. This example explicitly selects the built-in documentation procedure after the connection is bound to that project:

```json
{
  "flow": "builtin:documentation-refresh",
  "request": "Refresh this repository's documentation to match the current source.",
  "workspace": "/absolute/path/to/project",
  "current_persona": null
}
```

Replace the path with the actual caller project, and replace null with the retained descriptor when a persona is already active. If `persona_activation` is returned, apply it before executing the workflow. `needs_execution` means the current model must continue the returned instructions using its tools. The tool does not itself run commands, edit files, start a background job or complete the task. Check that the returned `repo_path` matches the intended project before executing; correct a mismatched connection first. The [workflow guide](../flows/README.md) explains scoped IDs and personal overrides.

## Delegate a bounded assignment

Use `get_subagent_context` with a canonical role, one task, concrete `acceptance_criteria`, relevant `context`, explicit `scope` and `non_goals`, and an explicit `result_type` for the desired result schema. The API defaults to `generic` when this argument is omitted; this delegation workflow requires an explicit choice.
Rate `complexity` as `low` for mechanical, fully specified work, `standard` for bounded work in one module, or `high` for ambiguous, cross-cutting or risky work. Pass the launching host as `client` (`claude`, `codex` or `cursor`). The server may raise the requested tier; see [model tiers](subagent-model-tiers.md). Omitting `complexity` leaves model selection to the host.

1. Require `status: prepared` and keep the receipt's `contract_revision`; the server keeps the package file and the contract ([compact exchange](subagent-contract.md#compact-exchange)). A correction keeps that contract; a new attempt has its own receipt.
2. Start a fresh native worker with the receipt's `launch` text, plus only necessary task materials; the worker reads the package file and answers in plain text. When the receipt has `execution.spawn`, launch the worker with exactly those arguments. The host launches it and enforces permissions and runtime limits. Keep the parent's persona unchanged. Only for a worker that cannot read the server's files, request `delivery="inline"`, retain `contract` and forward `worker_context` unchanged.
3. Validate every returned or revised output with `validate_subagent_result(contract_revision=..., result_ref=...)`, naming the worker's transcript or result file, or pass the unchanged output as `result` when no file holds it. An inline package is validated with its retained `contract` instead of `contract_revision`. Never retype the output.
4. Require `valid: true`, then independently assess source evidence, reported checks and acceptance criteria. Structural validity alone does not verify correctness. For a contract prepared with `complexity`, `validate_subagent_result` may return `escalation`. It already comes with the first `valid: false` response; then return the diagnostics for one correction and act on the escalation only if the corrected output is still invalid. For a `failed` or `partial` status or a failed check, prepare a new attempt with a new `attempt_id` at the escalation's `complexity`.

For staged work, write a [work map](workmap-plan.md) with `workmap_update` and prepare each stage's package with `task_id` and `workmap_node`, adding `workmap_inputs` to pin earlier stages' stored results as artifacts. A bound worker submits its result with `workmap_submit` and hands back one line, which carries no result: read the map with `workmap_view` instead of validating that line. A worker that cannot reach the server hands back its full result; validate it by `result_ref` and record it with `workmap_submit` while its node is still `prepared` ([work-map binding](subagent-contract.md#work-map-binding)).

If preparation, validation or native spawning is unavailable, report that limitation and do practical work in the parent. The [worker contract](subagent-contract.md) covers result statuses and retries. Pinned [artifact manifests](shared-artifacts.md) support shared exact input without copying it into every assignment.

Artifact-backed preparation verifies the active manifest and stored bytes, but the worker still reads every required input completely. The parent also verifies the manifest before acceptance; structural result validation does not check artifact storage. Optional local inference produces one textual completion and does not launch a native worker or execute its output.

## Requirements, data and limits

- **Runtime:** Python 3.11 to 3.14; on macOS and Linux setup [downloads a private copy](install.md#python) when it finds none. The default installation downloads an embedding model of about 1.1 GB from Hugging Face and builds local indexes. Setup needs network access; the core server needs no external API key.
- **Connection:** a local stdio process or the shared local service. The Claude Code plugin launches a separately installed server on macOS or Linux. Windows uses direct server setup. Follow the [installation guide](../llms-install.md) for paths, supported setup and connection verification.
- **Execution:** the host client provides file access, shell commands, native workers and its model. Personas and workflow text guide that model; they do not enforce a sandbox or guarantee task quality. Where the [gate](human-gate.md) is installed in Claude Code, a send asks the user first unless they allowed the tool, and an action you marked as one on a person's life, health or reputation is refused until they approved exactly this one. You mark it by asking: `decision_update` with the exact `action {tool, input}`. Where the [merge guard](merge-guard.md) is installed in Claude Code, Cursor or Codex (there once you trust the hook in `/hooks`), a command is refused that would merge a pull request without its required reviews and checks, or change the rules that require them. Optional local inference has separate [configuration and limits](shared-mcp-daemon.md#local-inference).
- **Workspace:** pass the selected project's absolute `workspace` to memory and workflow tools, with the transport-specific binding described above. Check the returned target before using repository context. Automatic launch inference rejects installation/runtime trees, application and editor-extension runtimes, home and system directories; an unavailable cwd does not select the installation. Clients without a usable directory, root or trusted hook need an explicit project binding. The supplied Antigravity lifecycle hook also has a Python fallback; native UI behavior needs separate client verification. Owner overrides and fixed registered identities remain authoritative.
- **Persistence:** `describe_repo` reads context; `write_repo_summary` explicitly writes a managed summary. `log_interaction` writes turn attribution and `read_history` reads existing entries. `claim_record` appends verdicts to the workspace's `data/claims/claims.jsonl` and `claim_lookup` reads them; `read_shared_memory` never writes the clients' memory files and keeps only its chunk vectors with their text hashes, under the installation's `data/memory/`. `workmap_update` and `workmap_submit` append to the workspace's `data/workmap/`, and `workmap_view` reads it; `decision_update` appends to its `data/decisions/`, and `decision_view` reads it. A tiered worker's preparation and validation leave a line of counters and hashes, without text, in the installation's usage ledger ([ledger](subagent-model-tiers.md#ledger)). User libraries, artifacts and cooperation records have their own local stores. Read each tool's contract before a write.
- **Network and privacy:** setup/model downloads and configured updates use the network. Optional tracing, library sync, subscribed rule sources and configured inference have separate data paths. Inspect the [privacy policy](../plugins/agents-core/README.md#privacy-policy), [artifact storage contract](shared-artifacts.md) and relevant configuration before enabling them. The host model provider's own data handling still applies.
- **Publication:** the [distribution ledger](distribution.md) distinguishes published listings from pending submissions and packaging work. Installation commands, a plugin manifest or a directory submission do not establish acceptance in another catalog.

The compact discovery index is [llms.txt](../llms.txt). Contributors should start with [AGENTS.md](../AGENTS.md); the complete reference map is [docs/README.md](README.md).

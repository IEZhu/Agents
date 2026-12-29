# Model workflows

`flows/` contains reusable Markdown instructions that a model follows to complete
a defined task. Each flow describes its inputs, execution steps, checks, and
expected result. Start with [AGENTS.md](../AGENTS.md) for repository instructions
and the [documentation map](../docs/README.md) for supporting references.

Use [bounded execution and evidence reuse](../docs/flow-execution.md) when running
these flows: batch independent reads, retain source-bound evidence, and let one
monitor wait without repeated model polling. This does not relax any flow gate.

## Delegated workers

Every flow that launches an AI reviewer, verifier or other worker follows the [mandatory delegation contract](../docs/routing_flow.md#delegated-workers): call `get_subagent_context` and require `status: prepared`. With the default file delivery, start a fresh native worker with the receipt's `launch` text and keep the receipt's `contract_revision`; the inline package has no `launch` text (see below). For every returned or revised output, call `validate_subagent_result` with `contract_revision` and `result_ref` (the worker's transcript or result file; `result` only when no file holds the output; for an inline package, the retained `contract` instead of `contract_revision`) and require `valid: true` before using it, then check evidence and acceptance criteria. Only for a worker that cannot read the server's files, request `delivery="inline"`, retain the returned `contract` and start the worker with `worker_context` unchanged. No endpoint failure permits unprepared delegation or unvalidated acceptance; report the limitation and work in the parent when practical. Flow-specific requirements for an independent review remain unsatisfied when no validated independent review ran.

When a flow is task material for a prepared worker, as [code-review-pass](code-review-pass.md) and [change-premortem](change-premortem.md) are for the workers of an [autodev](autodev.md) run, and every stage flow for the workers of its cloud run [on a work map](autodev-map.md), the package and the worker rules govern: the flow's persona frontmatter, its exact component lists, a personal overlay and its steps about `run_flow` and role activation do not apply. The worker gets a compact role from the package and returns only the result in the package's format; the flow contributes its method where it does not conflict.

## Available flows

| Flow | Purpose | Result |
|---|---|---|
| [Shared local inference and KV cache](shared-kv-inference.md) | Reconcile the existing Agents-Core implementation, then implement requested local-inference or Redis snapshot gaps in an authorized worktree | Reviewable implementation, focused tests and a capability/evaluation report |
| [Environment auto-configuration](environment-autoconfigure.md) | Audit installed AI clients and reconcile their environment with the current RTK, TokenSave and CodeGraph stack | Verified configuration changes, private backups, rollback steps and explicit compatibility limits |
| [Documentation refresh](documentation-refresh.md) | Inventory public surfaces and review documentation for people and AI against current source | Reviewed changes on a separate branch, a coverage record, navigation/tool-index checks and explicit validation limits |
| [Consistency audit](consistency-audit.md) | Find what the instructions and documentation of the current branch say wrongly about themselves: contradictions, gaps, ambiguity, broken or empty references and terminology drift, by a mechanical pass and a subject-indexed reading pass, each candidate verified against the recorded state | A findings report with quotes, severity, confidence, a proposed resolution or an owner decision, and a coverage record; in `fix` mode, the authority-settled fixes on a branch the target's contributor rules allow |
| [PR/MR review](pr-review.md) | Review the diff, handle bot findings one push per round until they converge, and keep the description current | A merged request or a precise blocker, with a report in the invocation language |
| [PR/MR queue](pr-queue.md) | Order several open requests, prove the order merges on a throwaway branch, check the integrated tree, then run `pr-review` per item | One merge chain for the owner, each item with its head, checks and remaining blocker |
| [Issue agent](issue-agent.md) | Verify an owner's `/agent` comment, keep trusted state in the issue, and dispatch; bot reviews never trigger a session | The command's result and an updated state comment |
| [Issue plan](issue-plan.md) | `/agent plan` / `replan`: validate requirements, ask questions, write a versioned plan with a pre-mortem | A Markdown plan comment or open questions |
| [Issue implementation](issue-implementation.md) | `/agent run_plan` / `run`: implement, self-review, independent review, pre-mortem, PR and the full bot review cycle in the same session | A pull request with review results or a precise blocker, left unmerged |
| [Thread close](thread-close.md) | Close a conversation: inventory what it produced, verify each result against the current state with evidence levels (V0 claimed to V4 accepted), audit the thread for its own errors and for how it used every installed tool, with a patch for each miss, check disclosure boundaries before external lookup, writes and patch proposals, and secure unsaved work | A report with per-artifact levels and a patch list; in apply mode memory updates at V2 or above, plus one `#thread-close` history entry only when safe logging is authorized (otherwise the logging step remains incomplete) |
| [A/B eval](ab-eval.md) | Evaluate a change (rule, skill, implant, prompt, setting or embedding model) on hosted models and Opus with blind judging and statistics | A recorded result, a recommendation and an unmerged pull request |
| [Verifier accuracy](verifier-accuracy.md) | Build a known-answer control set, run verifiers on it through the worker exchange with the answers sandboxed out of their reach, and fit `c` and `b` per family; the pilot first, the full run only on the owner's go-ahead | A report of cost, blinding, statuses and bands, with nothing applied to the claim filter |
| [Autodev](autodev.md) | The self-development pipeline: gate, selection, implementation with reviews and a pre-mortem, then a pull request in `pr-review`'s autodev mode; describes the runner's stages and an interactive run | One pull request left for the owner, `autodev:blocked`, or a dry-run decision |
| [Autodev on a work map](autodev-map.md) | The pipeline as an unattended cloud run: one coordinating session keeps a work map, launches one prepared worker at a time, decides by tables from facts it checked itself, and makes every write to GitHub | One pull request left for the owner, or a task ended for the owner, with its map persisted |
| [Autodev gate](autodev-gate.md) | The gate rules of the runner's code in words, and how a cloud run applies them by hand: select, resume or wait | A decision with its reason |
| [Autodev selection](autodev-select.md) | Pick the most useful issue the owner labelled `autodev:ready` or `autodev:next`: admission filters, readiness and WSJF, read-only | The stage's structured output: decision, issue, slice and the top-five scores |
| [Autodev implementation](autodev-implement.md) | Implement the slice, have workers review it until clean, run a pre-mortem and hand the commits over, without pushing | The stage's structured output with the branch, head, checks, reviews and pull request sections |
| [Code review pass](code-review-pass.md) | Review one commit range against the acceptance criteria, as a delegated worker or directly | A `ReviewPayload` |
| [Change pre-mortem](change-premortem.md) | Name the three to five likeliest reasons a merged change breaks, as a delegated worker or directly | A `ReviewPayload` with one finding per risk |
| [Autodev retrospective](autodev-retro.md) | Measure the autodev pipeline from its run records, the maps and journal of its cloud runs, and its pull requests (design 12 metrics, lead time, rework, cost), find where runs stall and propose changes, read-only and started by the owner | A report with the metrics, the diagnosis and at most five proposals; one issue only on request |
| [Review config rollout](review-config-rollout.md) | Install the shared CodeRabbit configuration and the review-discipline section in one repository, with its real base branches, then prove a review arrives | A pull request left for the owner, with the stacks installed and the first review's outcome |
| [Open-source tuning](open-source-tuning.md) | Tune a skill, implant or agent, or create one, from free and legally available sources, or from a defect this installation's own run produced: probe the gap, extract only the delta, verify facts, wire it to its owners and hand probe cases to A/B eval | A tuned component with its `sources`, a probe case set and a pull request against `dev` |
| [Orchestrate staged work](orchestrate.md) | Split a task into stages on a work map, delegate each stage to a prepared worker bound to its node, and keep only the map in the parent's context | A closed map whose nodes are validated, verified or accepted, and a report from its view |
| [Event Storming (Big Picture)](event-storming.md) | Run a Big Picture Event Storming on a work map: actors and evidence from the user's sources, one worker per confirmed role in the chaos rounds, merge and tally workers that check each round, a verified timeline with hot spots, and a vote by each role's pain | The stage results on a closed map, and in the user's folder a Markdown report (the timeline, the voted hot spots, the parent's marks and the workers that ran) beside the log of the workers launched |
| [Legal reference refresh](legal-reference-refresh.md) | Re-verify a jurisdiction, labour or investment skill whose freshness test came due: one research line per skill from primary sources only, a separate line instructed to refute each claim, a gap critic, then new `as_of` and `review_on` dates | Refreshed skills with a per-claim record, an explicit limits-of-verification section and a pull request against `dev` |

Built-in flows declare their persona: `documentation-refresh` and
`consistency-audit` run as `tech_writer`, `issue-plan` and `event-storming` as
`system_architect`, `issue-implementation` as
`software_engineer`, `pr-review` as `code_reviewer`, `thread-close` as
`investigative_analyst`, `ab-eval` as `ai_senior_engineer`, `verifier-accuracy`
as `data_analyst`, `autodev-select`
as `product_manager`, `autodev-implement` as `software_engineer`,
`code-review-pass` as `code_reviewer`, `change-premortem` as `sysadmin`,
`autodev-retro` as `engineering_manager`, `review-config-rollout` as
`devops_engineer`, `open-source-tuning` as
`agent_builder` and `legal-reference-refresh` as `lawyer`, each
with an exact list of skills and implants (see
[choosing a flow's agent](#choose-a-flows-agent-and-components)). The
`issue-agent` and `autodev` dispatchers, the `autodev-map` coordinator and the
`autodev-gate` rules have none.

The three issue flows run in a Claude Code cloud routine that a GitHub Actions
bridge starts for the owner's `/agent` comments, not from a local request. See
[issue agent setup](../docs/cloud-runs.md#issue-agent).

`environment-autoconfigure` runs as `sysadmin`, `shared-kv-inference` as
`software_engineer` and `pr-queue` as `code_reviewer`, each with that agent's
default components.
`environment-autoconfigure` audits and repairs the current host only when
explicitly invoked; it is not an installation hook for ordinary conversations.
The configured stack and platform determine versions and supported integrations.

## Run a flow

Point the model to the file in the repository and ask it to execute the workflow:

```text
Run flows/documentation-refresh.md.
```

To handle a pull request or merge request through merge:

```text
Run flows/pr-review.md for <PR or MR URL>.
```

Add `no-merge` to stop before merging.

To take several open requests to the same target branch in sequence:

```text
Run flows/pr-queue.md for <PR or MR URLs>.
```

Add optional scope, a starting revision, or a branch when needed:

```text
Run flows/documentation-refresh.md for routing documentation and AI instructions.
Use origin/dev as the base and agent/docs-routing-refresh as the branch.
```

Use an absolute file path and identify the target repository when the file is in
another checkout. The model reads and executes the flow in the current session,
using the defaults in that file for omitted optional inputs.

### Through Agents-Core MCP

The caller does not need a local copy of `flows/`. Ask the model:

```text
Use Agents-Core to run documentation-refresh in this repository.
```

To audit and configure the local AI environment:

```text
Use Agents-Core to run builtin:environment-autoconfigure. Check what is installed and
reconcile compatible clients with the current stack.
```

Add `audit-only` to inspect and report changes without applying them.

The model discovers installed workflows with `list_flows()` and calls:

```text
run_flow(flow="documentation-refresh")
run_flow(flow="flows/pr-review.md", request="Review <PR or MR URL>. no-merge")
```

`flow` accepts an ID from `list_flows` (bare or scope-qualified, such as
`user:<id>`), `ID.md`, or `flows/ID.md`. `request` carries scope, URLs and
constraints as text. The default target is the caller's workspace;
optional `repo_path` selects an existing directory within that workspace.
Absolute paths outside it and escaping symlinks are rejected.

- **HTTP / shared daemon:** the connection must supply a registered workspace
  UUID in `X-Agents-Workspace`, including when `repo_path` is provided. A global
  connection without it can list flows but cannot start one. See
  [workspace setup](../docs/shared-mcp-daemon.md#installation-and-client-migration).
- **Stdio:** the target is `AGENTS_CLIENT_REPO_ROOT` when set; otherwise the
  call's `workspace` (the caller's working directory) when it lies inside the
  client's MCP roots, as one server process can serve several sessions; otherwise the
  nearest `.git` or `CLAUDE.md` at or above `CLAUDE_PROJECT_DIR` (exported by
  Claude Code) or the server's working directory. A `CLAUDE_PROJECT_DIR` without
  a marker is used as named; a working directory without a marker is refused
  with `workspace_required`. A root (including the override) that is a filesystem
  root, the home directory, or a system or program directory (such as
  `%SystemRoot%` or `%ProgramFiles%` on Windows, `/usr` or `/etc` on POSIX) is
  refused with `workspace_unsafe`. Set the variable to one project's directory
  when the client launches MCP from another directory. An unavailable working
  directory fails instead of falling back to the installation.

`list_flows` returns `status="success"` and a `flows` array. Each item contains
`id`, `title`, `source_path`, a SHA-256 `revision` and its `source`; built-in
items also carry `qualified_id` (`builtin:<id>`). See
[personal and repository flows](#personal-and-repository-flows) for the other
sources and fields. A flow that cannot be loaded is left out of `flows` and
reported in an `issues` array of `{id, error}` entries. `run_flow` returns
`status="needs_execution"`, the flow's metadata under `flow`, the full `content`,
`repo_path`, `workspace_id` (null on stdio), `request`, and execution `instruction`;
a flow with a persona adds `persona_activation` and, unless `current_persona`
is already a flow's activation, `previous_persona`
([flow personas](#choose-a-flows-agent-and-components)).
Its `flow` has the listing's fields, except that `flow.id` is always
scope-qualified (`builtin:<id>` for a built-in) and the listing-only
`qualified_id` and `overridden_by` are absent.
`run_flow` and `get_flow` declare `anthropic/maxResultSizeChars` in their
`tools/list` entries. Claude Code then moves their results to a file only above
500,000 characters, its ceiling, instead of above 50,000: `pr-review` with its
persona bundle, about 70,000 characters, reaches the model in the conversation
rather than as a file it has to read in parts. The declaration also replaces
`MAX_MCP_OUTPUT_TOKENS` for these two tools, and Claude Code can still apply limits
of its own. A result can pass the ceiling when two flows near the 256 KiB limit, a
long version history or a persona that selects many components come together.
Claude Code reads the declaration when it lists the tools: after an update of the
service, reconnect the server (`/mcp`), since a new session can reuse a cached tool
list.
The client model must continue through the flow's completion criteria using its
own tools. Loading the bundle reads files only: it does not perform the workflow,
start a background job, sample a model, or grant permission for extra actions.
The active conversation and target repository instructions still apply.

Source Markdown links resolve relative to `flow.source_path`. For `user:` and
`repo:` flows that file is in the personal library, not beside the built-ins; see
[personal and repository flows](#personal-and-repository-flows). Operational
paths, edits, branches, tests and PR/MR actions belong to `repo_path`. Read the
target's own `AGENTS.md` and other applicable instructions. Source
references explain Agents-Core and do not impose its project conventions on
another repository. Use the target's tools when installation helpers are absent
from the client filesystem. If the target is inaccessible, report the blocker.

On failure, `run_flow` returns `status="error"` with an `error` string that starts
with a code, usually followed by a colon and an explanation: `flow_invalid` for
an invalid name or an empty or oversized file, `flow_not_found` for a missing
flow, `flow_unreadable` for a file that cannot be read as UTF-8, and
`workspace_required`, `workspace_unsafe` or `workspace_invalid` for a missing,
unsafe or invalid caller workspace. Match the code prefix, not the whole string; the flow management
errors below use the same format. An unusable `repo_path` (outside the
workspace, through an escaping symlink, or not an existing directory) is an
exception: it returns the uncoded message
`repo_path must be an existing directory within workspace`. `list_flows` rejects
an unknown `scope` with `flow_invalid`, but a missing workspace does not fail it:
it still lists built-in and personal flows and reports `repo.status="unavailable"`.
Correct the selection or connection before trying again.

Adding a valid Markdown file exposes it through these generic MCP tools on the
next call, without registering another tool or restarting the server. It does
not create a slash command or a scheduled task. Content is read fresh each time;
the revision identifies the exact instructions supplied to the model.

## Choose a flow's agent and components

A flow can name the agent it runs as and, optionally, the exact skills,
implants and rules of that agent's bundle. The flow declares a default in YAML
frontmatter before its title:

```markdown
---
persona:
  agent: code_reviewer
  skills: [skill-dev-clean-code]  # exactly these
  implants: []                    # none
  # rules omitted: the usual rules apply
---
# Review a pull request
```

An omitted list keeps the agent's own selection for that kind (retrieval and
the agent's declared skills and implants, minus components switched off in the
web UI). A list is exact: nothing is retrieved or added, the agent's skill policy
does not restrict it, an empty list loads nothing, and components switched off
in the web UI still load when a flow names them, except
[URL-subscribed user rules](../docs/user-rules.md), which must be enabled.
Rules are named as in the footer (`no-fabrication`, `user:team-conventions`),
skills and implants by file ID (`skill-web-search`, `implant-iteration-budget`);
unknown IDs are rejected on save. `user:` IDs are valid only in the rules list.

Each user can replace that choice for any flow, built-in ones included, without
copying its text: `set_flow_persona(flow, agent, skills, implants, rules)` or the
**Persona** panel of the [flow editor](../docs/shared-mcp-daemon.md#flow-editor).
The choice is stored in `flows/.user/personas/` and replaces the whole
frontmatter declaration; calling it without `agent` runs the flow without a
persona, and `reset=true` restores the frontmatter. It returns `status` `saved`
or `reset` with the flow's metadata; components without `agent`, or `reset=true`
with any of them, are `flow_invalid`. `list_flows` and `get_flow`
report the effective `persona` and `persona_source` (`frontmatter`, `overlay` or
null). An invalid declaration or an unreadable overlay does not hide the flow:
it is listed with `persona_error`, and `run_flow` refuses it with `flow_invalid`.
Saving a choice repairs an invalid declaration or a malformed overlay;
`reset=true` removes an overlay, including a symlinked one without touching its
target, which a saved choice cannot replace. `run_flow` also refuses a persona that
names an agent or component that no longer exists. Frontmatter is recognized only as a
closed block that parses as a YAML mapping, so a flow may still open with a
Markdown rule (`---`); a block that mentions `persona:` but is not valid YAML is
`flow_invalid`.

The persona is role guidance under the flow, not a replacement for it: the
flow's steps, permissions and required outputs (comments, reports, reply style)
take precedence over the persona's own workflow rules, clarifying questions and
`## Output Format`. The persona contributes domain expertise and judgment.

`run_flow` then also returns `persona_activation`, a protocol 2 response for that
persona built from the flow's title and `request`. Pass `current_persona` to
`run_flow` and apply the activation as a switch before executing the flow:
`SUCCESS` replaces the four blocks and footer, `NO_CHANGE` keeps them, and
`ERROR` keeps the previous persona and must be reported. While retrieval is still
starting, that `ERROR` starts with `warming_up`; call `run_flow` again after a few
seconds ([startup and readiness](../docs/routing_flow.md#startup-and-readiness)). The activation is
compared by `bundle_revision`, not by agent name: the same agent with other
components is a new activation. A flow's choice never trains the router cache
that `route_and_load` shares between users. A flow without a persona returns no
activation. A later `refresh_persona_context`, or a restore with
`get_agent_context(force_reload=True)`, rebuilds the agent's default bundle, not
the flow's exact lists; it stays a flow's activation (see below).

Beside the activation, `previous_persona` returns the `current_persona` that
`run_flow` received (null without one): the role to go back to. A flow's
activation has an `activation_id` starting with `flow-`, kept by a refresh or a
`force_reload` restore of it, and `run_flow` called with such a descriptor, for
another flow or for the same one again (a `NO_CHANGE` or a `force_reload`
restore), returns no `previous_persona`, so the last one returned names the role
from before the first flow. Once a flow whose `persona_activation` you applied is
done, assess the next request that does not continue it against the last
`previous_persona` that `run_flow` returned, never keep the flow's persona:
switch back to that role with `get_agent_context` (the flow's descriptor as
`current_persona`) when it fits, else call `route_and_load`. Loading the flow
persona's own agent from a flow's activation never answers `NO_CHANGE`: it is a
new activation without the `flow-` mark, so switching back to that agent replaces
the flow's lists with the agent's own bundle, even when the two are the same.

### Without Agents-Core MCP

A session without the MCP server, or one told not to use it (such as the cloud
routine of the issue agent), gets no `persona_activation`, but can load the same persona from a checkout of
this repository. Read every file from the default branch (for example
`git show origin/main:agents/<agent>/system_prompt.mdc`), never from a pull
request's working tree: a PR may change the persona files, and its author must
not choose the reviewer's instructions. Read the flow's frontmatter, then, in
this order and each without its frontmatter:

1. `agents/<agent>/system_prompt.mdc`;
2. each `skills/<id>.mdc` from `persona.skills`, else the agent's `core_skills`;
3. each `implants/<id>.mdc` from `persona.implants`, else the agent's
   `preferred_implants`;
4. each rule from `persona.rules` (`rules/rule-<name>.mdc`), else every
   `rules/rule-*.mdc`, in the rules' `priority` order.

Follow them as role guidance under the flow, the user's request and the target
repository's instructions (see the precedence above). Keep the framing the MCP
bundle adds around these files (`src/engine/rules.py`, `src/engine/implants.py`):
each rule's description is part of it, and where persona, skill or implant text
conflicts with a rule, the rule wins; implants are reasoning patterns to use only
where they help, never claims about checks that were not run. The persona belongs to the
flow whose steps are being executed: switch when a flow calls another one, and
return to the caller's persona, or to none, when that flow's steps are done.
This is a manual fallback: there is no descriptor, footer or `log_interaction`
attribution, and none should be invented. Exact lists name the same components
as the MCP bundle, but the content can differ: MCP renders a skill's short
`compiled` text at the standard tier, while the files hold the full bodies. An
omitted list loads fewer components than MCP, which also retrieves by relevance,
and the default rules ignore the web UI's switches, which do not exist there.

## Personal and repository flows

Besides the built-in flows in this directory, each user keeps their own flows,
managed from chat or, with the shared macOS daemon, the
[local editor](../docs/shared-mcp-daemon.md#flow-editor):

| Source | ID | Stored in the installation | Visible |
|---|---|---|---|
| Built-in | `pr-review` (also `builtin:pr-review`) | `flows/<id>.md`, tracked in git | Everywhere, read-only |
| Personal | `user:<id>` | `flows/.user/common/<id>.md` | In every repository |
| Repository | `repo:<id>` | `flows/.user/repos/<repo-key>/<id>.md` | Only in that repository |

`flows/.user` is ignored by git (the repository ignores every dot-directory), so
saving a flow never dirties or switches a branch, neither in this installation nor
in the caller's repository. Installation updates fast-forward and leave it alone.
`AGENTS_USER_FLOWS_DIR` moves the library, including persona choices and the web
UI's component switches (`components.json`), elsewhere; use an absolute path,
because a relative value is resolved against the server's working directory (the
client's launch directory over stdio). The repository key is the
normalized `origin` remote without credentials, for example
`github.com-owner-project`, so clones of one remote share their flows; without a
remote it is the folder name plus a path hash. Each repository folder keeps the
origin in `.repo.json` and this machine's clone path in `.repo.local.json`; a
folder without an origin belongs to this machine only. Installation creates a
managed local Git repository inside the library, even with `--yes` and without
remote access or SSH. The library root holds `.agents-library.json`, `.gitignore`
and `.gitattributes`; Git records local versions on private refs before each
save or deletion returns. This never changes the installation's branch or the
caller's repository. Connecting [sync between machines](../docs/user-sync.md)
reuses that repository and publishes only permitted files and versions. Once sync is set up (setup offers it;
later `python -m src.user_sync setup`, or the Sync page of the daemon's settings),
personal and repository flows, persona choices, the switches and the flows'
history reach your other machines whenever both sides sync: with the shared
daemon at its fetch interval (5 minutes by default) and shortly after a save,
one cycle for a burst of saves; without it at the interval of the scheduled run
that setup offers (`python -m src.user_sync schedule enable`, 5 minutes by
default), and otherwise only in the cycle that a save made through Agents-Core
starts about ten seconds later.
Repository folders without an origin stay on this machine.
`repo:` flows need the caller's workspace, like `run_flow`; without one,
`get_flow`, `save_flow` and `delete_flow` return `repo_scope_unavailable` for them.

### Attached libraries

`AGENTS_FLOW_LIBRARIES` attaches more libraries of the same layout, for example a
team's library with its own Git repository and sync, beside the personal one:
`name=/absolute/path` entries separated by `;` or new lines, such as
`AGENTS_FLOW_LIBRARIES=team=/srv/team-library`. The name is a lowercase ID other
than `personal`; each directory must exist and must neither be nor contain nor lie
inside another library. `list_flows` reports every library in `libraries` and an
entry it could not attach there with `library_invalid`.

The `user:` and `repo:` flows of every library join under the same IDs, and each
flow names its `library`. Libraries must not overlap: a flow that two libraries
hold is applied from neither. `list_flows` leaves it out of `flows` and lists it in
`overlaps` with the libraries that hold it, `run_flow` and every tool without
`library` refuse it with `flow_overlap`, and a bare ID that overlaps never falls
back to a built-in of the same name: the built-in is marked `overridden_by`. An ID
under `overlaps` is ambiguous, not absent, so a named flow there is reported to the
user rather than skipped. To resolve an overlap, read each copy with
`get_flow(flow, library=...)` and delete or rename all copies but one with
`delete_flow(flow, revision, library=...)`.

A save, deletion or persona choice goes to the library that holds the flow, and is
committed in that library's own Git repository. A new flow goes to the personal
library unless `save_flow(..., library=...)` names another; saving an ID that
another library already holds is refused with `flow_overlap`, and so is a `library`
that is not attached. Two processes that create one ID in two libraries at the same
moment, or a sync that brings another machine's copy, leave an overlap like any
other: both copies are kept, and the flow applies again once all but one are
deleted. A deleted flow keeps its versions in its library, where
`get_flow` still finds them. Each library syncs
with its own remote: run sync with that library and its own state directory
([Several libraries](../docs/user-sync.md#several-libraries)). The web editor and
the overview's counts show the personal library only. The revision a save or delete
checks is the text's hash, which does not name a library: with several libraries
attached, pass `library` to pin a change to the copy that was read.

Ask in chat, for example "save this as my flow", "save it only for this
repository", "change pr-review for me" or "restore the previous version". The
model uses these tools and says which scope it chose:

| Tool | Purpose |
|---|---|
| `list_flows(scope="all")` | `all`, `builtin`, `user` or `repo`; `repo` reports whether the repository scope is available |
| `get_flow(flow, version=None, library=None)` | Text, revision and saved versions; for a local copy of a built-in, `upstream` holds the current built-in text; `library` reads one copy of an overlapping flow |
| `save_flow(flow, content, scope="user", expected_revision=None, override=False, library=None)` | Create (no revision) or update (revision from `get_flow`) a personal or repository flow; `library` names where a new flow goes |
| `delete_flow(flow, expected_revision, library=None)` | Delete a personal or repository flow; its text stays in history; `library` picks one copy of an overlapping flow |

A bare name resolves `repo:`, then `user:`, then the built-in. Built-in flows are
never edited in place; saving or deleting `builtin:<id>` returns `flow_read_only`.
Saving the same ID with `override=true` creates a local copy that replaces it for
this user (`user:`) or this repository (`repo:`). The listing marks the built-in
`overridden_by` and the copy `overrides`. When the built-in text later changes,
the copy reports `upstream_changed` until it is saved again; deleting the copy
restores the built-in. Without `override=true`, reusing a built-in ID is rejected
(`flow_shadows_builtin`), so a bare name never silently changes meaning;
`override=true` without a built-in of that ID is `flow_invalid`. Pass
`override=true` on every save of the copy while the built-in exists; a plain save
is accepted only after the built-in is removed, and it drops the copy's
`overrides` mark.

A copy, like every `user:` and `repo:` flow, lives in the personal library, not
beside the built-ins, and its `source_path` points there. Relative links kept
from the built-in text, such as `../AGENTS.md` or `documentation-refresh.md`,
therefore resolve against the copy's location and miss their targets. Follow
them from the built-in's `source_path` (from `list_flows` or
`get_flow("builtin:<id>")`), or change them to absolute paths when editing the
copy.

`save_flow` returns `status` `created`, `saved` or `unchanged` with the flow
metadata; `delete_flow` returns `status="deleted"` with the scoped `id` and the
archived `version`, and also removes that flow's persona choice. Every save or
delete keeps the previous text in the library's Git history. Restoration creates
a new commit and keeps the earlier versions. To restore, read the text with
`get_flow(flow, version=...)` and pass it to `save_flow` with the current
revision from `get_flow(flow)`, not the old version's `revision`; omit
`expected_revision` when the flow was deleted, and pass `override=true` for a copy
of a built-in. A deleted flow and its history list disappear from `list_flows`,
`get_flow(flow)` and the editor, so keep the `version` that `delete_flow` returns;
otherwise inspect `refs/agents-core/history` and the synchronized
`refs/agents-core/incoming/*` in `flows/.user/.git`. New version
IDs are `git-<commit ID>`. Earlier `.history/common/<id>/` and
`.history/repos/<repo-key>/<id>/` snapshots are migrated automatically, preserving
their timestamps and version IDs as aliases in Git metadata; their files are
removed only after the imported texts have been verified. Migration can resume
after interruption and does not duplicate versions. The library format is
versioned so an older sync client refuses it instead of recreating snapshots.
An update with an outdated
`expected_revision` returns `flow_conflict` with the current revision instead of
overwriting a change made from another chat or the editor.
Writes are atomic, and a file lock (`flock` on macOS and Linux, `LockFileEx` on
Windows) serializes them across processes, so concurrent clients get
`flow_conflict` instead of overwriting each other. On a Windows file system
without byte-range locks, such as some network shares, the lock covers only one
server process, so avoid editing the same flow there from two clients at once.

## Author a flow

Keep one workflow per top-level `.md` file. Use lowercase letters, digits and
single hyphens between words, such as `documentation-refresh.md`, and add it to
the catalog above. `list_flows` silently skips a top-level file whose name breaks
this rule, and `run_flow` rejects such a name with `flow_invalid`; after adding a
flow, check that `list_flows()` shows it without a `persona_error`. `README.md` is documentation, not a
runnable flow. Flows must be nonempty UTF-8 files of at most 256 KiB; source
symlinks must stay within `flows/`. Absolute paths, traversal and nested source
directories are rejected.

Each flow must specify:

1. **Goal and result:** the task it completes and the output the user receives.
2. **Inputs and defaults:** required context, optional scope, and default choices.
3. **Steps:** ordered actions with links to authoritative sources and instructions.
4. **Validation:** appropriate checks and how to report unavailable or failed checks.
5. **Done criteria:** observable conditions for completion and the final report.

Write flows in English under the
[documentation language policy](documentation-refresh.md#documentation-language).
Link to shared protocols and references instead of maintaining duplicate copies.
Retire a flow's text on recorded evidence that it is unexecutable as written or
contradicts another instruction, or when it restates a passage that stays in the
file: the shortened text then names that passage, and the change is checked to
leave every obligation stated once. Producing no findings in a run is never a
reason to remove a check.
Before adding or updating a flow, review its examples, relative links, and
completion criteria so another model can execute it from the file path alone.
Write steps for the caller's repository. Mark project-specific examples and
checks explicitly, and keep source references separate from target operations.

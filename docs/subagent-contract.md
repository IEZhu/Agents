# Task-scoped subagent context and exchange contract

This reference describes the implemented worker API; the ordinary persona protocol
remains version 2. The mandatory delegation guidance was updated on 2026-10-11, the
compact exchange added on 2026-10-24, text-result diagnostics collected on 2026-11-06,
the truncation marker and diagnostic order added on 2026-11-14, and the brief preflight
added on 2026-12-23.
Tracking: [Issue #291](https://github.com/IEZhu/Agents/issues/291).

## Problem and goals

Agents-Core currently assembles a persona for an entire conversation. Delegated
workers need a smaller package for one assignment, explicit boundaries, and a
result their parent can validate without interpreting a free-form report.

Provide a dedicated context tool, authored compact versions of all shipped
personas, a task-specific component policy, worker-only rules, and a versioned
exchange contract with an actual validation tool. Preparing a worker must not
switch the parent's persona or update the session routing cache. Every artifact,
instruction, test description, issue and implementation document is English.

## Scope and architecture

The two worker MCP tools are:

- `get_subagent_context`: prepare instructions and an immutable task contract;
  by default store both in private files and return a short receipt.
- `validate_subagent_result`: validate a result against the task contract: the
  copy the server stored at preparation (`contract_revision`) or the one the
  parent retained from an inline package. It is read-only: it never writes
  workspace or work-map state, and its only write is a line of the installation's
  local [usage ledger](subagent-model-tiers.md#ledger).

A package bound to a work-map node adds a third, `workmap_submit`, which validates
the same way and records the result on the node ([work-map binding](#work-map-binding)).

These tools do not launch models, manage execution sessions, follow arbitrary
task references or artifact URLs, install instructions or restart the daemon.
When `artifact_manifest` is supplied, the MCP preparation endpoint verifies its
active workspace binding and all selected stored bytes before preparing the
package, in the `workspace` the request names if it names one, which each
`artifact_read` call the package prints then names too. It does not inline those
bytes; the native worker reads them through `artifact_read`. Without a manifest,
preparation does not resolve artifact storage.
The pure builder and result validator perform no artifact I/O. See
[shared artifacts](shared-artifacts.md) for publication, required reads and the
parent's separate integrity check before acceptance.
The host supplies its native spawning, cancellation, permissions and execution
budget controls. The contract is inspired by A2A's task/message/artifact model;
this release does not implement an A2A network transport or claim wire compatibility.

Use a separate task-scoped builder and schemas. Reuse low-level fresh source
loading, component retrieval and hashing where appropriate; preserve session
persona loading, the seven-key `PersonaDescriptor`, and its `NO_CHANGE` behavior.
Use a separate worker descriptor/envelope instead of adding fields to that model.

## Preparation request

The public tool accepts these named arguments, with simple documented MCP input
types and internal strict validation. Arrays contain strings, not comma-separated
text. Preserve the repository's client-compatible schema conventions.

| Argument | Contract |
|---|---|
| `agent_name` | Required canonical existing persona name |
| `task` | Required nonempty assignment |
| `acceptance_criteria` | Required nonempty list of concrete completion criteria |
| `task_id` | Optional caller ID; generate one when omitted |
| `attempt_id` | Nonempty string, default `1`; caller changes it for a new attempt |
| `context` | Relevant facts and reference strings, default empty; never the whole parent transcript by default |
| `scope` | Explicit area/actions to work within, default empty |
| `non_goals` | Explicit excluded work, default empty |
| `result_type` | `generic`, `review`, `implementation`, or `research`; default `generic` |
| `artifact_manifest` | Optional complete active manifest (`data` from `artifact_manifest_create` or `artifact_manifest_get`); pins exact inputs and adds required read instructions. Requires a valid workspace; omit `task_id` to inherit the manifest task or supply the same ID. |
| `max_skills` | Default 3, range 0..5 |
| `max_implants` | Default 0, range 0..2 |
| `max_context_chars` | Default 24000, range 2000..64000; complete worker-context character budget |
| `complexity` | Optional `low`, `standard` or `high`; returns `execution` with the worker's model tier ([model tiers](subagent-model-tiers.md)) |
| `client` | Optional `claude`, `codex` or `cursor`, the parent's host; pass it with `complexity`, otherwise the server falls back to the `X-Agents-Client` header or, over stdio, MCP `clientInfo` |
| `delivery` | Optional `file` (default) or `inline`; `file` stores the package and contract and returns a receipt, `inline` returns the full package ([compact exchange](#compact-exchange)); another value returns `invalid_delivery` |
| `result_format` | Optional `text` (default) or `json`; `text` gives the worker a plain-text assignment and result template, `json` the JSON contract, result schema and envelope for structured-output runners |

Empty required text, unknown roles or types, invalid bounds and oversized input
return a structured error, never a partial usable bundle. Bound individual input
strings, list lengths and total request size; document the concrete bounds in the
API reference. Do not coerce booleans into integer budgets or objects into text.

## Brief preflight

Part of the format rejections is created by the brief itself: a task text that bans the em
dash, bans headings or demands JSON contradicts the fixed result format, and a worker that
obeys it returns a result the validator rejects
([issue #895](https://github.com/IEZhu/Agents/issues/895)). `get_subagent_context`
therefore checks every valid request before it prepares anything
(`src/engine/subagent_preflight.py`). The checks are deterministic: fixed English patterns
over the brief's own words first, then read-only git queries about a worktree the brief
names. No model reads the brief, so a pattern can miss a paraphrase or a brief in another
language, and can match a sentence that only mentions the rule.

A finding gets one of two answers, by what it leaves open. A **refusal** is a preparation
error with the finding's own code, for a brief that has to change before a worker can
succeed. A **warning** is an entry of `warnings` on the receipt (inline: on the package),
for a package that may be right as it stands. Each is a diagnostic `{path, code, message}`
whose `path` names the entry, such as `$.scope[1]`.

| Code | Answer | Found when |
|---|---|---|
| `brief_forbids_separator` | refusal | `result_format` is `text` and an entry bans the em dash, which the format requires in its ` — ` separator |
| `brief_forbids_headings` | refusal | `result_format` is `text` and an entry bans headings, which the format uses for its `## ` sections |
| `brief_demands_json` | refusal | `result_format` is `text` and an entry demands a JSON reply |
| `worktree_base_mismatch` | refusal | a worktree the brief names by absolute path is not cut from the parent the same sentence states |
| `relative_write_path` | warning | a path the brief names for writing is not absolute |

**The brief against the result format.** The entries of `task`, `acceptance_criteria`,
`scope` and `non_goals` are read. `context` holds facts and references, which may quote
such a rule without giving it, and is not read. A ban is a prohibition (such as "no",
"never", "without", "avoid", "do not use", "must not contain", or "are not allowed" after
the thing) whose object is the em dash (by that name, as "long dash", "dash separator",
`U+2014` or the quoted character) or headings. A JSON demand is "JSON only", "only JSON",
a sentence that opens with reply, respond or answer and names JSON, or a statement that
"your answer" is to be JSON. A sentence that only mentions the thing, such as "keep the em
dash separator", "no heading changes" or "the endpoint must return JSON", is no conflict.
A JSON package has none of the three to contradict, so these three are not checked for
`result_format="json"`; the path checks below apply to both formats. The separator rule
is read from the format itself: it exists while the separator the format writes
(`WRITE_SEPARATOR` in `src/engine/subagent_text.py`) holds an em dash.

The patterns cannot tell a rule for the work product ("no em dashes in the page") from a
rule for the reply. The audit the issue quotes does not say which kind its briefs held,
only that five of six `separator_required` rejections followed a brief that banned the em
dash. Such an entry is therefore refused either way, and an entry that names the result
format (the words "result format", "result's format", "result template" or "format of the
result") is taken to have settled its relation to it and is not refused, as in
`No em dashes in the page; the result format is unchanged.` That is also the sentence a
worker needs to read next to the ban. It settles its own entry only.

**Write paths.** `task` and `scope` are read. A write path is the path after "worktree",
after "output directory" (also `dir`, `folder`, `path`, `file`), or after "to", "into",
"under" or "as" when a verb of writing (write, save, store, export, dump) governs that
preposition in the same sentence with an object of at most six words. A word counts as a
path when it holds a separator and a lowercase letter, which leaves out a date and a
choice of formats such as `CSV/TSV`, and is not one of a few fixed choices such as
`and/or` or `stdout/stderr`; a file name with an extension counts too, `a.py` and
`report-1.md` included but not an abbreviation such as `e.g.`, and after "in" and
"inside" only a word with a separator does. Paths are read from the brief as written: a
typographic apostrophe stays in a path (`/repos/O’Neil`), and typographic quotes around
one are quotes. A path is absolute when it is so on POSIX or on Windows; a path starting
with `~` is not, because only a shell expands it, as for `result_ref`. A placeholder, a
variable or a URL (`{dir}/x`, `$RUN/x`, `https://...`) is not judged. A relative write
path is warned about and not refused: it is right whenever the worker runs where the
parent expects, which the server cannot see.

**The base of a named worktree.** A worktree is checked when the brief names it as
`worktree <absolute path>` (a path with spaces goes between backticks) and the same
sentence goes on to state its parent: `cut from <ref>`, `branched from`, `forked from`,
`created from`, `based on`, `parent: <ref>` or `base: <ref>`, optionally followed by a
commit, as in `worktree /repos/w1 (branch fix-7, cut from origin/dev 50ec1523)`. The
parent belongs to the worktree it follows, up to the next worktree the sentence names:
in `worktree /repos/base and worktree /repos/fix (cut from feature)` it is stated for
`/repos/fix` only. The ref is the whole word, as git allows `feature+api`; a word in
revision syntax, such as `feature~1` or `feature@{upstream}`, leaves the worktree
unchecked rather than being cut down to the name it starts with. With a commit the check
is exact: the worktree's `HEAD` has to contain it. With a ref alone, a worktree that
contains the ref's tip passes, and so does one that is only behind it; it is refused
when it holds none of the commits the ref has beyond the repository's default
branch (`origin/HEAD`, else `origin/main`, `origin/master`, `main` or `master`), which is
what a worktree cut from the default branch looks like. History cannot tell that from a
worktree cut from the parent before the parent had those commits, or whose base the
default branch has since taken in; there the brief is right, and the commit after the ref
pins the check. A ref that is the default branch itself has no such commits, so under it
only a commit can show a wrong base: state the commit whenever the base matters. The first
three named worktrees are checked. Whatever git cannot answer leaves the worktree
unchecked and the package prepared: a directory that is absent on the server's machine, is
no repository or is one git distrusts, a parent the repository does not know, no default
branch, no git, a query that takes over three seconds, or an inspection that has not
finished within five seconds in all. The inspection, from resolving the caller's
workspace to the last git query, runs in a thread of its own that the preparation stops
waiting for at that deadline, so a stalled filesystem holds neither the server's event
loop nor a shared worker; at most four such threads run at once, and while four are held
nothing more is inspected and no workspace is resolved for it. A worktree the host
creates when it launches the worker does not exist at preparation and cannot be checked
here.

**Only the workspace's repository.** A worktree is inspected only when the caller's
workspace repository lists it as a checkout: the workspace itself, the main checkout (the
directory that holds the repository's `.git` directory), or a linked worktree, wherever it
lies, whose checkout the repository's own list names (`.git/worktrees/*/gitdir`, absolute
or relative to the entry). The path the brief names is compared with these as a string,
normalized (on Windows also case-folded) but never resolved, and is never touched itself,
so a worktree has to be named as the list records it, which is how `git worktree list`
prints it: a symlink to a checkout, or another spelling of one, is skipped. A match is
inspected at the checkout as recorded, never at the brief's spelling, which a symlink
followed by a parent component (`/repos/main/link/..`) can lead elsewhere than its
normalized string. A recorded checkout is first confirmed from its own side: a linked
worktree's `.git` file has to name its entry back, and the main checkout's `.git` has to
be the common directory, as the system follows the workspace's own pointers to it, the
way git does; the list of linked worktrees is read from there too. The workspace itself
is inspected as the root it is. A UNC or device path (`\\server\share\...`,
`//server/share/...`, `\\?\...`, `\\.\...`) is skipped before any lookup, even where the
list names it, since on Windows a lookup there can contact another machine. The workspace
is the session's own root, resolved as for a call that names no `workspace` (over HTTP,
the registered root): the resolution looks a named workspace up before it checks that the
registration or the client's MCP roots cover it, so the argument is never resolved for
the preflight, and one that starts with two separators skips the inspection before
anything is resolved. A stdio client with several MCP roots, where only the argument
would pick one, therefore gets no worktree inspected. The repository is the one that root
is a checkout of, never one above it. Any other directory is skipped without a
diagnostic: it is never looked up and git never runs in it, so no answer tells anything
about another repository's refs. A caller whose workspace does not resolve, or is no
checkout, gets no worktree inspected.

**Only where the caller is authorized.** The repository's list associates a checkout with
the workspace; it does not authorize the caller for that checkout. A listed checkout is
therefore inspected only where a root the session is already authorized for covers it:
over HTTP the registered memory root or a physical checkout its owner registered beside
it, the roots that also decide whether a call may name a `workspace`; over stdio the
client's own MCP roots, from the very answer the resolution checked the root against;
otherwise the root alone (an `AGENTS_CLIENT_REPO_ROOT` override, a hook's proof, the
server's start directory). A root covers a checkout as it covers a named workspace: the
checkout, resolved, lies inside it. The recorded checkout is compared with the roots as a
string first, before it is confirmed, so a checkout outside every root is never looked up,
git never runs in it and no answer tells anything about its `HEAD`; the check runs in the
inspection's thread, within its deadline. A linked worktree outside the registered
checkout that no owner registration names, such as one a parent cut for a worker under a
cache directory, is therefore not checked, and neither is the main checkout of a stdio
client whose only MCP root is a linked worktree of it.

**Order and effect.** The patterns run first: a brief they refuse is answered without
touching the disk, and git is asked only for a brief whose words pass. The MCP endpoint
preflights before it resolves the work map, publishes `workmap_inputs` or verifies an
`artifact_manifest`, so a refusal publishes no package, stores no contract, adds nothing
to the tier ledger and leaves a bound node as it was. One refusal lists every entry it
found, within the limit of 20 diagnostics. A request that is not valid, its
`workmap_node`, `workmap_inputs` and `artifact_manifest` included, is answered with its
own diagnostics and is not preflighted. A brief without a finding prepares exactly as
it did before the preflight existed: neither its receipt nor its package has a `warnings`
field. Warnings are advice to the parent and appear in neither the contract nor
`worker_context`. `prepare_subagent` runs the same patterns for a caller that does not go
through the MCP endpoint, such as the autodev runner; having no workspace, it inspects no
worktree unless that caller passes the preflight of one
(`subagent_preflight.check(request, workspace)`, with a `Workspace` that names the roots
the caller is granted, or with the root alone, which grants that root only).

## Prepared package

A successful response has `protocol: agents-core/subagent/1` and
`status: prepared`. By default it is the short receipt of the
[compact exchange](#compact-exchange); with `delivery="inline"` it is the full
package, which holds:

- `task_id`, `attempt_id`, and a fresh `bundle_id` for tracing.
- A worker descriptor with canonical agent identity, component manifest and
  `bundle_revision` (SHA-256 of the delivered reusable instructions and schemas).
- The original task `contract`, including task text, context, scope, non-goals,
  acceptance criteria with stable generated IDs, result type, budgets and, for a
  text package, `result_format: "text"` (JSON contracts omit the field).
  When supplied, it also retains the complete `artifact_manifest`; model-tier
  fields are retained as `execution` when `complexity` is supplied.
  `prepared_at` is the server's local date and UTC offset on the day of
  preparation, as `2026-12-24 (UTC+01:00)`
  ([the day of preparation](#the-day-of-preparation)).
- `contract_revision`: SHA-256 of canonical JSON for the contract, including
  its protocol/version, task/attempt IDs and `prepared_at`. This is a consistency
  fingerprint, not authentication or a signature.
- One ready-to-forward `worker_context` containing each effective instruction
  block, the assignment and the result format once: a plain-text assignment and
  filled-in result template for `result_format="text"`, the JSON contract and
  JSON Schema for `"json"`. Avoid returning another full copy of each prompt
  block alongside this string.
- `result_schema`: machine-readable JSON Schema for the selected result type,
  returned in both formats; only a JSON `worker_context` embeds it.
- Actual character count of the complete `worker_context`, selected/omitted
  component IDs and selection reasons. Do not call character estimates exact
  model tokens. Compact component counts are defaults to evaluate, not quality
  guarantees.
- `warnings`, present only when the [brief preflight](#brief-preflight) found
  something that does not refuse the package.

The model-facing context must clearly name the worker role, task/attempt IDs,
the contract revision (the text form states it whole and asks the worker to check its
result with `validate_subagent_result` before replying, or, for a package bound to a
work-map node, to submit it with `workmap_submit`; only the JSON form also names the
bundle revision), the day of preparation, the complete result shape, and the rules
for missing input, incomplete work and finishing. It directs the worker to use
this package without activating a full conversation persona. Parent descriptors
visible in inherited history are references, not the worker's activation.

### The day of preparation

A package told its worker no date (#869). Preparation now reads the server clock
once (`today` in `src/engine/clock.py`) and puts the local date and UTC offset into
the contract as `prepared_at`. The text assignment states it on the line after the
one that names the task, the attempt and the contract, and before the `tier:` line
of a tiered package:

```text
## Assignment
task: review-42 · attempt: 1 · contract: <64 lowercase hex characters> · role: code_reviewer · result: review
prepared: 2026-12-24 (UTC+01:00)
```

The line costs a text package 33 characters, its line break included; a JSON
package carries the same value as `prepared_at` in its contract.
`contract_revision` covers the field, so a contract
whose date was changed or removed after preparation answers
`contract_revision_mismatch`, and a value in another form is a schema error at
`$.contract.prepared_at`. The date belongs to the contract and not to the reusable
instructions: `bundle_revision` is the same on every day, while the same request
prepared on another day has another `contract_revision`. Two preparations of one
request still yield one contract while the server's date and UTC offset stay the
same, which is why the field holds a date and no time. A contract prepared before
the field existed has no `prepared_at`; it validates as before and keeps the
revision it was stored under.

Every AI delegation, including reviewers, verifiers and parallel workers, requires `get_subagent_context` and `status: prepared` before native spawning. The parent launches a fresh worker without inherited history when supported (Codex: `fork_turns="none"`) with the receipt's `launch` text and only necessary task materials (with inline delivery: the unchanged `worker_context`). It keeps the receipt's `contract_revision` (inline: the original contract) and its descriptor, and validates every returned or revised output unchanged against that contract, by reference where a file holds it ([compact exchange](#compact-exchange)). A worker must not replace the authoritative contract. `valid: true` is required before acceptance or integration, followed by independent evidence and acceptance-criteria checks.

The parent also decides how much to delegate, and the description of `get_subagent_context` states that bound (`delegation.md`'s `tool-prepare` variant in `src/engine/protocol/`, rendered by `protocol_text.tool_description`; the protocol section [Delegated worker mode](../scripts/templates/routing-protocol-core.md) only requires the exchange and tells the parent to read that description first): proportionality is judged against the work, so a part earns its own worker when it can run while the parent works elsewhere, needs a reader outside the conversation's assumptions or would otherwise crowd the parent's context, and the number of workers follows the number of such parts rather than the budget a host makes available. Delegated work stays within the assignment the user gave: an option or keyword that enables orchestration chooses how to delegate, not how much or what, and adds no repository, branch, service or unrequested review to the assignment. An extra worker that re-judges, re-verifies or re-edits another worker's output belongs to a check the user asked for or a risk that warrants one. None of this changes the preparation, launch and validation steps above. For staged work it can keep a [work map](workmap-plan.md) instead, following the built-in `orchestrate` flow, so that only node summaries reach its context.

## Work-map binding

A package prepared with `workmap_node` (and `task_id`, the map's task ID) is bound to that
node of the [work map](workmap-plan.md) in the session's workspace. The server
writes `{node, root}` into the contract, so the binding is fingerprinted; `root` is the
workspace the server resolved, never a caller's value. A bound package uses
`result_format` text. Preparation refuses a closed map (`map_closed`), a goal or a node
that is not `planned`, `prepared`, `needs_attention` or `disputed`
(`node_not_preparable`), a result type other than `review` for a node that `verifies`
others (`invalid_request`), and a contract that already has a result or reached five
invalid submissions (`attempt_reused`: prepare a new attempt with a new `attempt_id`); a
map it cannot read or write answers `workmap_unavailable`. `workmap_inputs` names up to
ten nodes, each `validated`, `verified`, `accepted` or `disputed` with a stored result
(`input_not_ready` otherwise), whose results the server publishes and pins as artifacts
for the worker. Each `artifact_read` call the package prints names the `workspace` the
request named, so a worker on a connection with no project bound of its own reads the
inputs in the workspace they were pinned in; the call is an instruction, not part of the
contract. The brief is [preflighted](#brief-preflight) and the request's fields,
the node and its inputs are checked first, before anything is published; the agent
profile, the request's size and the context budget are checked after the inputs are
published, so a request refused there can leave published input artifacts behind. `attempt_reused` needs the contract's revision, so it is found
once the package is assembled. The node becomes `prepared` only after the contract is
stored. The map keeps one contract per `attempt_id`, and the contract holds
[the day of preparation](#the-day-of-preparation): an unchanged request reproduces the
node's contract only while the server's date and UTC offset are those of that
preparation. Once either has changed it has another revision and is refused with
`attempt_reused` like any changed package, whether or not the attempt has a result.

The package tells the worker to submit its result with `workmap_submit(contract_revision,
result)` and to hand back one line, `submitted <task>/<node> <sha> <status>`; if the call
cannot reach the server it tries once more after about a minute and then hands back the
full result. `workmap_submit` validates exactly as `validate_subagent_result` does and
answers the same fields; a valid submission is stored and recorded on the node, and the
response carries the receipt `workmap: {task_id, node, status, level, revision,
duplicate, refused, reason}`. The first valid submission is final for the contract: the same
result again is accepted with `duplicate: true` and no new event. A structurally valid
result the map refuses keeps `valid: true`, and `workmap.refused` names the code, with
the node's status, level and revision as the map holds them when it could be read. Three
codes are final for the contract: `already_submitted` (a different result is already
recorded for it), `stale_contract` (the node was prepared again since) and
`node_not_open` (the map is closed or the node no longer takes a result), and
`workmap.reason` says why; the worker then answers `not recorded <task>/<node> <code>`
instead of resubmitting. A corrected result is therefore written under a new attempt's
contract, which the parent prepares before it asks for the correction. Any other
code, `workmap_unavailable` (the map could not be read or written) or the store's own
`store_full`, `unsafe_store`, `unknown_map`, `key_collision` or `unknown_node`, makes the
worker submit once more and, refused again, hand back the full result, so that the
parent still holds a result the map could not keep. A contract that is not bound to a
node answers `valid: false` with `workmap_unbound`.

A bound contract's submissions are recorded on its node: a valid result once, and an
invalid one counted toward the limit while the node still takes it. Five invalid
submissions send the node's still `prepared` attempt to `needs_attention`, and the node
record shows the codes of the last invalid submission. An invalid submission for a
contract that has its result, for a contract the node was prepared again since, or for a
closed or settled node is refused and writes nothing. Only a review result, one that
carries findings, gives a verdict to the nodes its node `verifies`. A submission the node
took whose output the server read from a Claude Code transcript also leaves that
transcript's usage counters on the node, as a
[usage record](workmap-plan.md#usage-records): numbers and a model id, with the
submission's rejection codes when it was invalid.

`validate_subagent_result` records nothing on a map, for a bound contract as for any
other: it stays read-only, so a worker's own check of a draft and the parent's
validation never change the map. Its only write is a line of the installation's local
[usage ledger](subagent-model-tiers.md#ledger), never workspace or map state. Only a
contract the server stored records anything on a map: `workmap_submit` takes
no inline contract, and a bound package whose contract cannot be stored is refused with
`exchange_unwritable` for either delivery. The parent reads the node with `workmap_view`,
not the result, and neither validates nor submits the one-line hand-back: it carries no
result, so it only answers `valid: false`, and `workmap_submit` would count it as an
invalid submission while the node still takes one. It validates a full hand-back by
`result_ref`; while the map is open and the node is `prepared` or `needs_attention` with
no result recorded, `workmap_submit` with the same `result_ref` validates it the same way
and records it with `hand-back: full`, or refuses it as `stale_contract` when that
contract is no longer the node's current attempt. The result counts as recorded only when
`workmap_submit` answers `valid: true` without `workmap.refused`.

`get_subagent_context` finds the map in its `workspace` argument, resolved as
`workmap_update` resolves it: over stdio against the client's MCP roots, so a session
with several roots binds the map of the root it names, and over HTTP within the registered
workspace, where a path outside it is refused with `workspace_mismatch` before anything is
written. Since each `artifact_read` call the package prints names that `workspace`, it is
checked first as the artifact readers check theirs: anything but text of at most 4096
characters is refused with `workspace_invalid` before anything is resolved.

## Compact exchange

The exchange is built so that the parent's context carries as little of it as possible
and the model never retypes it: JSON in a parent's context is paid again on every later
request, and a parent that copies a package or result into a tool call pays output tokens
for it and can alter it (#453).

**File delivery (default).** `get_subagent_context` writes `worker_context` to
`data/subagent-exchange/<contract_revision>.md` in the installation and the
contract to `<contract_revision>.contract.json` beside it (0700 directory, 0600
files; they hold task text and stay on this machine). Preparing a package removes
files older than seven days; validation by `contract_revision` then returns
`contract_unknown`, so validate a result within that time. The tool returns a
receipt of under 2,000 characters instead of the package: `protocol`, `status`,
`delivery: file`, `task_id`, `attempt_id`, `contract_revision`, `context_path`,
`context_chars`, `context_sha256`, `launch`, `descriptor`, with `complexity`,
`execution`, and, when the context budget dropped components, `omitted`, their
`<kind>/<id>` (the receipt carries no selection list, so nothing else would say
a skill was traded for the budget). A [brief preflight](#brief-preflight) warning
adds `warnings`, which can take the receipt past that size.
The parent starts the worker with `launch` as its prompt (the worker
reads the package file itself), keeps `contract_revision`, and never holds the
package or the contract. If the files cannot be written, file delivery returns
`exchange_unwritable`. An unbound package can then retry with `delivery="inline"`; a
package bound with `workmap_node` needs its stored contract in either delivery, so retry it
only once the exchange storage can be written again. `delivery="inline"` returns
the full package as before, for a worker that cannot read the server's files
(another machine); the parent then retains `contract` and forwards
`worker_context` unchanged. The server still stores the files when it can, so
`contract_revision` also validates an inline package on the same installation.
The tool is therefore no longer read-only: it writes these private files.

**Plain-text format (default).** With `result_format="text"` the package carries the
assignment as plain text (task, acceptance criteria with their IDs, context, scope,
non-goals, pinned artifacts, the whole contract revision,
[the day of preparation](#the-day-of-preparation)) and a
filled-in result template instead of the JSON contract and JSON Schema. Measured on
`code_reviewer` in [PR #509](https://github.com/IEZhu/Agents/pull/509), the package
shrank from 14,481 to 11,528 characters. The worker answers:

```text
task: review-42
attempt: 1
contract: 3f2a9c01b7de
status: completed

## summary
Checked the parser diff and its two callers.

## findings
- high src/parser.py:88 — An empty token list now raises IndexError.[^e1]
  fix: Return early when the list is empty.

## checks
- passed: Ran the parser tests.[^e2]

## evidence
[^e1]: src/parser.py:88 — tokens[0] without a length check
[^e2]: pytest tests/test_parser.py -q — 31 passed
```

The header lines are `task`, `attempt`, `contract` (at least 12 hex characters of the
revision), `status` and, for `input_required`, `question`. Sections are `summary`, the
payload (`items`, `conclusions`, `findings` or `changes`), `checks`, `evidence`,
`artifacts`, `limitations`, `remaining_work` and `question`; empty ones are omitted. A
list item starts with `- `, continuation lines are indented, a finding's recommendation
follows on a two-space-indented `fix:` line, and `[^id]` cites an evidence entry.

A worker that fills an empty section instead of omitting it does not lose the result:
`checks`, `artifacts`, `limitations` or `remaining_work` whose only item is `none`, in any
case and with or without a full stop, is read as empty. So `completed` accepts it, while
`partial` with such a `remaining_work` and `failed` with such `limitations` are rejected
like a missing section. Any other wording is an item, `none` next to another item
included, and so is `none` in the payload, where it can be the answer. A JSON result
has an empty list for this, so `none` in it stays an item.

The separator between the two parts of a line has one source, `SEPARATORS` in
`src/engine/subagent_text.py`, and the block below is written from it by
`src.engine.subagent_contract_text`, so this document states the rule rather than a copy
of it. It is the text the rendered package puts in front of a worker; the labelled
examples that follow it there are each run through the parser they illustrate by
`tests/test_subagent_exchange.py`, which is how the conditions in these sentences are
checked instead of being described twice.

<!-- >>> separator rule (managed by src.engine.subagent_contract_text) >>> -->
> Where the form shows ' — ', write exactly that: one space, an em dash (U+2014) and one
> space. Not a plain hyphen, not an en dash '–', not nothing at all. It has to stand in
> the line's own text, outside any `code span`, because that is where it is looked for.
> Every evidence line, finding, changes item and artifacts item needs one. ' -- ' (the
> spelling accepted before this contract named one) still separates a line where no ' — '
> appears outside a code span, but do not write it. A line where none of them appears
> outside a code span is reported as separator_required.
<!-- <<< separator rule <<< -->

A code span is a run of backticks closed by a run of the same length, the rule Markdown
itself uses, so a span opened with two backticks may hold a single backtick, and a run
that nothing closes is literal text. A finding whose `fix:` line is missing or empty is
rejected as `recommendation_required`, and one that merely confirms something needs that
line too, saying what to keep: the typed payload keeps `recommendation` required, so a
parent is never handed a review item whose recommendation it has to chase. Evidence IDs
are unique; in a text result a repeated citation of one ID inside a single item counts
once, including a finding's explanation and its `fix:` line together, and does not fail
validation. A JSON result keeps the stricter rule and reports
`duplicate_evidence_reference` for a reference repeated within one item. The rendered
result format shows an evidence example with several locations, states both of those line
shapes with a counter-example of each — together they discarded six of eight worker runs
in one measured task (#526) — and closes with a pre-reply check for the separator, the
`fix:` lines and the 4,000-character limit per text.
`src/engine/subagent_text.py` parses this into the same closed result model, filling the
protocol, the full contract revision and the bundle revision from the contract, so every
structural rule below applies unchanged; a text result may sit in one code fence.
`result_format="json"` keeps the JSON contract, schema and envelope for
structured-output runners: the autodev launcher passes `result_schema` to the CLI's
`--json-schema`. The validator accepts both forms for any contract.

**Validation by reference.** `validate_subagent_result` takes the contract as
`contract_revision` (the stored copy, whose fingerprint is rechecked) or `contract`, and
the output as `result_ref` or `result`, exactly one of each. `result_ref` is an absolute
path the server reads as given, so a path beginning with `~` is answered
`invalid_result_ref`: a result file, or the final assistant message of a Claude Code
agent transcript (`agent-<id>.jsonl` in `projects/<project>/<session>/subagents/` under the
Claude Code configuration directory — `CLAUDE_CONFIG_DIR` when it is set, otherwise
`.claude` in the home directory — for a background agent and in that directory's
`workflows/wf_<id>/` subdirectory for a Workflow agent, or that agent's `.output` file
while it is not empty) or of a Codex `rollout-*.jsonl`. A `SubagentHandback` in that message is the result on its own: the text
blocks beside it are the worker's narration and are dropped, unless its message is empty or
blank, which carries no result and leaves those text blocks the result.
A result file must lie under a temporary directory or the exchange directory; a
transcript (`.jsonl`, `.output`) may also lie in a `~/.claude*` or `~/.codex` home
(`CLAUDE_CONFIG_DIR`, `CODEX_HOME`), whose settings and credentials stay
unreadable. Any file named `*.jsonl` or `*.output` is read as a transcript, so
give a plain result file another suffix such as `.md`. A result file may hold up
to 512,000 bytes, a transcript up to 64 MiB. A file without a result yet returns
`result_ref_empty`: the worker may still be running. A Claude Code transcript is such
a file while its worker waits on a tool call: the last assistant record that carries
text or states a stop reason has `stop_reason` `tool_use`, hands no result back,
belongs to a message that handed none back, and holds either no tool call or a call
other than `SubagentHandback`. A record whose calls are all `SubagentHandback`, even a
blank one, ends the run and counts as its message handing back, so no later record of
that message reopens the wait and the text beside a blank hand-back is the result
whichever record carries it. Claude Code writes each content block of a message as its
own record stamped with the message's stop reason, so the thinking and text records of
a message that calls a tool say `tool_use` while the record of the call may not be
written yet or be half written.
The text before the call narrates a step, so it is not judged as the result and the
answer carries no `escalation`; validate again when the worker has finished. A Codex
rollout, and a Claude Code transcript whose records state no stop reason, are read by
the final assistant message alone. These are files the parent
could read itself; the server only parses them. A diagnostic about a line of the result
quotes that line, as with any result, and no other record is ever echoed. Of a
Claude Code transcript it also counts the
[usage counters](subagent-model-tiers.md#usage-counters-and-rejection-codes), which
the usage ledger and, through `workmap_submit`, a work-map node keep as numbers and a
model id, never as text. A
stored contract must carry the revision it is filed under. The response adds
`result_sha256`, the SHA-256 of the exact text (or canonical JSON of a result
object) it checked.

## Model tiers

With `complexity`, preparation resolves a model tier for the launching client and
records it in the contract as `execution`, covered by `contract_revision`. The
receipt's (inline: the package's) `execution.spawn` holds the arguments for the
host's launching tool (`Agent`, `spawn_agent` or `Task`), and validation of such
a contract returns `escalation`, the next tier, when a result fell short.
Without `complexity` the package, contract and validation response keep the
shape described here. Tiers, floors, model resolution and the usage ledger are
specified in [Model tiers for delegated workers](subagent-model-tiers.md).

## Authored compact personas and component selection

Ship `agents/<name>/subagent.mdc` for every existing persona with a matching
`agent` identity in YAML frontmatter, ordered `skills` and `implants` candidate
IDs, and an authored English body of at most 250 words. The body retains the
specialization's operational judgment and critical domain boundaries, without
dialogue ceremony, compulsory broad workflows or user-facing response templates.
Do not create compact roles by truncating or generating summaries at request time.

Candidate skills and implants must be declared by the corresponding full persona.
Use the assignment to select relevant candidates, within the requested caps,
with deterministic tie-breaking. Respect installation component switches. Do not
reuse exact `ComponentSelection` as an authorization policy: that API deliberately
bypasses the ordinary allowlist and toggles for flow selections.

Skills use their authored `compiled` instructions; a title/description is not a
substitute. Missing required compact text is an explicit preparation error.
Default zero implants. For explicitly enabled implants, use fresh complete source
instructions within the package budget; never substitute a vague `one_liner` for
the operational method. The package is compact primarily by choosing fewer
components. Optional components may be omitted whole, lowest priority first,
with the omission recorded; never truncate any component mid-instruction.

Missing/invalid compact profiles fail explicitly rather than silently loading a
full persona. The mandatory role, common rules, worker rules, assignment and
result contract must fit the budget together. If they do not fit, return a
`context_budget_exceeded` error; never silently remove mandatory safeguards.

## Worker rules

Every package carries the universal rule
[`human-decides`](../rules/README.md#priority-zero-human-decides), whatever the switches and
`RULES_ENABLED` say; a package without room for it is not prepared. A worker has no human to
ask, so `worker-input` tells it to return an act that waits for a signature as `input_required`,
with what it prepared, and an answer as usual. The parent asks the user to sign.
Keep the other installation-enabled non-presentation universal rules (including honesty
and uncertainty). Omit `answer-timestamp`, `language-match` and `thread-status`: they
govern conversation presentation and chat titles, rather than the task worker.
Language requirements can be stated in the assignment. The output is the data
contract, not a chat answer with a footer.
Universal `agent-cooperation` is also omitted, with selection reason
`worker_equivalent`; mandatory `worker-cooperation` supplies its scoped equivalent.
All five base worker rules remain mandatory when conversation rules are disabled.
An artifact-backed assignment also requires `worker-artifacts`, regardless of
component switches. Its manifest and complete read instructions count toward the
same context budget; preparation fails if they cannot fit. It tells the worker
to follow `next_offset` through `eof` for every required entry and return
`input_required` or `partial` if the worker cannot read input required for completion. See
[the artifact workflow](shared-artifacts.md#native-worker-workflow).

Add a dedicated `rules/subagents/` collection, loaded only by the worker builder;
do not add unsupported applicability metadata to existing universal rules.
The short worker rule set must cover:

1. Stay within the assignment and stated scope. Report relevant adjacent issues
   briefly without doing unrequested work.
2. Honor the requested operation, e.g. review/analysis does not authorize edits.
3. Keep the assigned specialization and component package. Do not spawn further
   workers or broaden the task unless the assignment explicitly allows it.
4. Return `input_required` with the concrete missing dependency when critical
   information is unavailable. Distinguish harmless assumptions from blockers.
5. Stop when completion criteria are met; return usable partial work and what
   remains if the allocated effort is exhausted. A prompt is not a runtime meter.
6. Return the result in the package's format (plain text by default, the JSON
   envelope for `result_format="json"`) with concise evidence and limitations;
   omit greetings, user-facing narration, timestamps, footers and the search
   transcript.
7. Never present suggested checks as executed. Preserve failed/not-run checks,
   uncertainty and incomplete work even when the result must be short.
8. Preserve intersecting work and report it to the parent through an authorized
   channel. With a usable coordinator, conflicting edits require a committed
   agreement and current claims. A sidecar never changes the prepared contract:
   changed assignments need a newly prepared attempt. Without an intermediate
   channel, use the existing partial/input_required envelope; add no result fields.

The optional [cooperation service](agent-cooperation/README.md) passes its
`agents-core/cooperation/1` sidecar as task material alongside the receipt's
`launch` text (inline delivery: the unchanged `worker_context`). The parent keeps
the receipt's `contract_revision` (inline: the original contract) and validates
every returned or revised result before integration. Neither the sidecar nor a
peer message grants permission or replaces that validation.

The managed routing template, its checked-in CLAUDE.md copy, memory reminder,
MCP initialization and APPLY_INSTRUCTION must explicitly recognize this worker
mode before the first-answer/full-persona rule. A valid worker package supplies
its role. The worker returns its result without a second full activation
or per-answer conversation footer/log call; parent interaction logging remains
under the existing v2 contract. If preparation fails, either worker endpoint is unavailable, or the host cannot spawn a worker, report the limitation and do the work in the parent when practical. Do not launch an unprepared/full-persona worker or accept unvalidated output. Ordinary conversation fallback does not waive this requirement; explicitly authorized nested delegation follows the same exchange.

## Worker result

All result types share a closed envelope (unknown keys are rejected):

```json
{
  "protocol": "agents-core/subagent/1",
  "task_id": "review-42",
  "attempt_id": "1",
  "bundle_revision": "<64 lowercase hex characters>",
  "contract_revision": "<64 lowercase hex characters>",
  "status": "completed",
  "result": {"summary": "No actionable findings in the requested diff.", "findings": []},
  "evidence": [],
  "artifacts": [],
  "checks": [],
  "limitations": [],
  "remaining_work": [],
  "question": null
}
```

The sample demonstrates shape only; an empty evidence list is not proof of a
successful review. Concrete evidence items have stable IDs and nonempty reference
and description fields. Artifacts identify a path/URI and purpose. Checks identify
what was checked, `passed`/`failed`/`not_run`, and evidence references where present.
These are worker-reported assertions. Do not dereference them during validation.

Typed payloads:

- `generic`: nonempty `summary` and `items` (strings).
- `review`: nonempty `summary` and `findings` (severity, location, explanation,
  recommendation and evidence IDs). Severity is a fixed documented enum.
- `implementation`: nonempty `summary` and `changes` (path and description).
- `research`: nonempty `summary` and `conclusions` (claim and evidence IDs).

Use the same typed payload even for partial/error statuses; it can describe the
work completed or the failure. `completed` requires no `remaining_work` or
`question`; `input_required` requires a nonempty question; `partial` requires
nonempty remaining work; `failed` requires a nonempty limitation explaining the
failure. Unknown/dangling evidence IDs are rejected. A valid completed envelope
does not establish the truth of the completion claim.

## Result validation

`validate_subagent_result` accepts the contract as the receipt's `contract_revision` or the
original contract object from an inline package (including the expected bundle revision),
and the output as `result_ref`, the text result, the parsed result object or a raw JSON
string ([compact exchange](#compact-exchange)). Raw JSON must be exactly one JSON object;
markdown fences, duplicate keys, non-finite numbers, trailing prose and oversized payloads
are errors. A text result follows the text format strictly, apart from one optional
surrounding code fence. No silent repair or coercion into a valid result.

Validate protocol version, contract fingerprint, task and attempt identity,
expected bundle revision, the closed envelope, selected typed payload, status
invariants and evidence references. Bound nesting, arrays, strings, total payload
size and diagnostic output. No caller-provided executable schema or remote `$ref`
resolution in v1: JSON Schemas come only from the fixed built-in result models.

One validation of a text result reports every per-line format error it found instead of
stopping at the first: `invalid_item`, `invalid_evidence`, `separator_required`,
`invalid_severity`, `invalid_check` and `recommendation_required` are collected across the
whole result, within the same limit of 20 diagnostics. Identity and status diagnostics are
reported ahead of the per-line ones, so the cap drops a format error rather than the diagnostic
that decides the parent's next action. A response whose diagnostics were cut carries
`truncated` with `produced`, the number that stage produced before the cap; its absence
states that `errors` holds every problem **that stage** found, so a correction round that fixes
them expects no fresh set from the same stage, while a response carrying the marker will have
more to report once those are fixed. It says nothing about the stages that did not run: a result
whose format errors are repaired is answered next by the status invariants and the evidence
references, with or without the marker, which is why a parent returns the diagnostics it has
rather than treating a marker-free response as the whole account of the result. `produced`
counts diagnostics and not distinct problems, so one habit repeated down a list — a hundred
findings each missing the same five fields — reports 500 rather than one. A line whose error was collected is
skipped rather than guessed — the result is invalid either way, and nothing is repaired —
and its diagnostic keeps that line's own position, such as `$.result.result.changes[2]`.
A run of consecutive
lines that belong to no item and to no evidence entry is one diagnostic, because it is one
problem, and such a line takes no position of its own; a second malformed `[^id]:` line is
its own diagnostic. Schema and size errors join the same response whenever the text can
still be parsed, so a string over 4,000 characters or a list over its cap is reported
together with the format errors, at the position of the line that holds it rather than of
the shortened list. A size diagnostic names both the allowed and the actual size, in the text
and the JSON form alike: `array_too_large` gives the list's path and its length, and
`string_too_long` or `string_too_short` names the string's own length, as in
`String should have at most 4000 characters, not 4500`, and puts it before the quoted line
when a text result's diagnostic quotes one, so a worker knows how much to cut without counting. The identity reads the header alone, so a wrong `task:` or `attempt:`
is reported in that same response; the status invariants and the evidence references are
not, because they would only describe the lines that were skipped, and they run once the
format is clean. Whole-result errors still stop parsing with a single diagnostic,
because they leave the result's structure or identity uninterpretable: `unknown_section`,
`duplicate_section`, `invalid_header`, `duplicate_header`, `header_required` and
`identity_mismatch`. A `separator_required` diagnostic names the shape that was expected,
not the sections it covers, because the quoted line now says which one it is. Every
diagnostic about one line also quotes that line, collapsed onto one line and shortened to
120 characters, so a correction needs no guess about which of a long result's lines
failed; a schema or size error on a list item quotes its line too.
Quoting is all that happens to it: a reference inside the line stays a reference and is
never read, so validation stays structural.

Return `valid: true/false`, a bounded list of errors with field paths and error
codes, `verification: structural_only`, `truncated` when the cap dropped
diagnostics, `result_sha256` when the result could be read and, for a contract
prepared with `complexity`, possibly `escalation`.
Validation reads only the stored contract and `result_ref` and does not write
project memory, workspace or work-map state or mutate persona state; its only write
is a line of the installation's local
[usage ledger](subagent-model-tiers.md#ledger). It does not prove claims, rerun
tests, open artifacts, establish authorization or mark the issue complete. The
parent assesses evidence and acceptance criteria before integrating the work.

The MCP preparation and validation tools validate their `StrictModel` responses
server-side, while their listed MCP `outputSchema` is an open object so stateless-HTTP
clients accept additive optional fields across rolling daemon updates without re-listing
tools. That listing is distinct from `result_schema`, which remains closed
(`additionalProperties: false`) for worker output; test both through the actual MCP
registration/call layer.

## API limits and examples

Text values are nonblank and at most 4,000 characters. Assignment lists contain
at most 50 strings; acceptance criteria require at least one. Canonical agent
names use lowercase letters, digits and underscores, start with a letter or
digit, and are at most 80 characters. Task, attempt and evidence IDs are at most
128 characters: start with an ASCII letter or digit, then use letters, digits,
underscore, dot, colon or hyphen. Hashes are 64 lowercase hexadecimal characters.
The preparation request is limited to 48,000 canonical JSON characters, measured
on the original arguments before MCP parsing, including unknown fields. Both
worker tools reject unknown top-level arguments with bounded structured errors;
misspelled fields are never silently discarded. This check does not change other
tools' argument handling.

Results are limited to 128,000 characters of text or raw/canonical JSON, 12
nesting levels, 10,000 JSON nodes and 100 keys per object. Result arrays hold at
most 100 items; the shared text lists (`items`, `limitations`, `remaining_work`)
hold at most 50. Object keys are at most 128 characters. Validation returns at
most 20 diagnostics, with paths up to 256 characters, codes up to 80 and messages
up to 240. The retained contract is limited to 64,000 canonical JSON characters.
Text and raw JSON strings are supported for `result`; `contract` must be an
object. These limits count Unicode characters, not tokens or UTF-8 bytes.

For a focused review, call `get_subagent_context` with these arguments. This
example uses Codex; set `client` to the actual launching host.

```json
{
  "agent_name": "code_reviewer",
  "task_id": "review-42",
  "attempt_id": "1",
  "task": "Review the supplied parser diff for correctness regressions.",
  "acceptance_criteria": [
    "Inspect changed parsing paths and their callers.",
    "Report actionable findings with evidence or explain the coverage limits."
  ],
  "scope": ["Read-only review of the supplied diff and relevant callers."],
  "non_goals": ["Do not edit files or undertake unrelated refactoring."],
  "context": ["The parent will attach the diff and relevant source files."],
  "result_type": "review",
  "complexity": "high",
  "client": "codex"
}
```

Keep the receipt's `contract_revision` and start a fresh native worker with its `launch`
text and the actual diff/source materials (inline delivery: retain the returned `contract`
verbatim and send `worker_context`). The MCP response's context count
covers `worker_context`; additional host instructions, attachments, tool results
and generated output are outside that count. Copy only the necessary context.

A text result names `task`, `attempt` and the contract revision prefix; a JSON envelope
copies `protocol`, `task_id`, `attempt_id`, `bundle_revision` and `contract_revision` from
the assignment contract. Review
findings use `severity` (`critical`, `high`, `medium`, `low`, `info`), `location`,
`explanation`, `recommendation` and `evidence_ids`. Evidence items use `id`,
`reference` and `description`; checks use `name`, `status` and `evidence_ids`;
artifacts use `path` and `purpose`. Findings and conclusions, as well as checks,
must reference supplied evidence IDs. An empty list is allowed and does not
establish the quality or completeness of the work.

Call `validate_subagent_result` with `contract_revision` and `result_ref` set to the
worker's transcript or result file (or `result` set to its unmodified output; `contract`
for an inline package). The following is the success shape, not a claim that the worker's
conclusions are true:

```json
{"valid": true, "errors": [], "verification": "structural_only", "result_sha256": "<64 hex>"}
```

On `valid: false`, inspect `errors[].path`, `code` and `message`, return concrete diagnostics for correction, and validate the revised output again. A new execution attempt requires a new package with a different `attempt_id` and its matching receipt or retained contract. Never rewrite identities or the parent contract to make an invalid result pass. A missing, failed or unavailable validation is not success. Require `valid: true`, then independently verify evidence and acceptance criteria before accepting, integrating, citing as verified, or marking the delegated work complete. Validation opens no path or URI except the stored contract of `contract_revision` and `result_ref`, and never one named inside a result.

In Claude Code that correction round depends on the kind of worker the parent launched. A
Workflow agent cannot be resumed: `SendMessage` to it answers `No transcript found for
agent ID`, so even a failure on format alone needs a new attempt with a new `attempt_id`,
which repeats the whole task at full cost. A background `Agent` worker does receive the
diagnostics through `SendMessage` and revises the result it already produced, so prefer
it whenever a correction round matters, and launch with the tool named in the receipt's
`execution.spawn`. In the reproductions recorded for
[issue #526](https://github.com/IEZhu/Agents/issues/526), eight of nine Workflow review
workers failed validation on format alone on 2026-10-26 and each failure became a new
attempt, while on 2026-11-05 five of seven background `Agent` workers failed on format
and all five revisions validated after one `SendMessage`.

Component selection uses lexical overlap between task/criteria/scope/context
and each eligible component's ID, description and keywords, with profile order
breaking ties. This deterministic ranking needs no embedding model or router
cache; it is not a semantic relevance guarantee. Only authored profile candidates
belonging to the full role are eligible. Selected skills deliver their `compiled`
text; selected implants deliver complete source instructions.

Preparation errors have `status: error` and bounded `errors`, with no usable
partial bundle. Examples include `unknown_agent`, `compact_profile_missing`,
`invalid_profile`, `component_not_allowed`, `missing_component_text`,
`worker_rules_missing`, `context_budget_exceeded` and `invalid_source`, plus
strict field-validation diagnostics. A brief the [preflight](#brief-preflight)
refuses returns `brief_forbids_separator`, `brief_forbids_headings`,
`brief_demands_json` or `worktree_base_mismatch`, each at the entry that holds it.
Invalid JSON or result identity failures
instead return `valid: false` from the validation tool.
Preparation can also return `invalid_delivery` or, for file delivery,
`exchange_unwritable`. Validation by reference returns `valid: false` with
`contract_required` or `result_required` unless exactly one of
`contract`/`contract_revision` and one of `result`/`result_ref` is given;
`invalid_revision`, `contract_unknown` or `contract_revision_mismatch` for the
stored contract; and `invalid_result_ref`, `result_ref_missing`,
`result_ref_outside`, `result_ref_too_large`, `result_ref_unreadable`,
`invalid_text` or `result_ref_empty` for the file. A text result that breaks the
format reports `unknown_section`, `duplicate_section`, `invalid_header`,
`duplicate_header`, `header_required` or `identity_mismatch` on its own, and collects
`separator_required`, `invalid_item`, `invalid_evidence`, `invalid_severity`,
`invalid_check` and `recommendation_required` for every offending line in one response,
each quoting that line, merged with the schema errors
([result validation](#result-validation)).
Artifact-backed preparation can also fail with `worker_artifact_rule_missing`,
workspace errors, `artifact_unavailable` or `integrity_error`; it returns no
usable partial package. A later release or expiry does not make an otherwise
matching result envelope structurally invalid, so the parent's separate
`artifact_manifest_verify` remains required.

See the [recorded validation and size comparison](records/subagent-validation-results.md)
for measured coverage and limits. Compact profiles do not guarantee a smaller
complete package for every role; model quality and total token cost need a
separate evaluation.

## Acceptance criteria

- Both new tools are discoverable with useful parameter types/descriptions and
  structured output; errors do not expose a partial prepared package.
- Every shipped persona has a valid authored compact profile. Declared component
  references exist, belong to that role, and the 250-word limit is checked.
- Default worker packages contain no implants and at most three relevant skills;
  explicit caps, disabled components and whole-package budgets are honored.
- Preparation is isolated from parent activation, v2 caches and shared runtime state.
- Revisions change when applicable profile, component, rule, schema or contract
  content changes; replayed results for another task/attempt/contract are rejected.
- Positive and negative tests cover every payload and status, malformed JSON,
  extra fields, wrong identifiers, duplicate keys, evidence references, bounds,
  budget errors and disabled/missing components through pure and MCP APIs.
- Worker instruction distribution agrees across templates, server instructions
  and activation guidance; previous routing reminders remain migratable.
- README/API/agent/rules/test documentation and the documentation map are updated.
- Record measured package sizes versus ordinary persona bundles for representative
  roles. Do not claim lower total token use or equal task quality without a model
  evaluation; define a follow-up evaluation measuring quality, scope adherence,
  schema validity and total tokens including retries.

## References

- [A2A task, message and artifact model](https://a2a-protocol.org/latest/specification/)
- [MCP tool structured content and output schemas](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)
- [Anthropic: multi-agent delegation](https://www.anthropic.com/engineering/multi-agent-research-system)
- [Anthropic: effective context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)

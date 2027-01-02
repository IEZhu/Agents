# Work map: a parent's top-down view of verified delegated work

**Status:** proposal of 2026-11-25, implemented in one pull request: the store, the views, the tools `workmap_update`, `workmap_view` and `workmap_submit` (see [MCP tools](mcp-tools.md)), the binding of a package to a node, the worker's own submission, verifier verdicts, the [`orchestrate` flow](../flows/orchestrate.md) and the measurement script `evals/scripts/workmap_context.py`. The design below states the behaviour as built; the [Work-map binding](subagent-contract.md#work-map-binding) section of the subagent contract is its reference. Its one load-bearing assumption, that a worker can reach the server's tools itself, was checked in Claude Code on that date ([spike](#spike-of-2026-11-25)); Codex and Cursor workers are unchecked. Later pull requests added the evidence sample of `workmap_view` (`detail="evidence"`, #999), usage records with their cost line (#893, #1001), the outcome line (#1000), the loop and stall signals (#898), failure classes (#894), `done` for work outside the map (#808) and `carry` (#973); the sections below describe them as built. Builds on
the [task-scoped subagent contract](subagent-contract.md), [shared artifacts](shared-artifacts.md)
and [validated claims](validated-claims.md).

A parent session that splits work into stages should hold a map of that work, not the
work itself: which stages exist, what each depends on, which results are in and how well
each was checked. Workers do the stages; their full results, format corrections and
evidence stay between the worker, the server and, where the risk warrants one, an
independent verifier. The parent's context then carries a top-down view that grows by
a line per stage instead of by a full result per stage.

## Problem

Four things put intermediate work into the parent's context today, or keep the state of
the work nowhere else.

1. **The hand-back is the whole result.** The launch text tells the worker to "reply with
   only the result it specifies" (`launch_text` in
   [src/engine/subagent_exchange.py](../src/engine/subagent_exchange.py)), and the host
   delivers that reply to the parent; Claude Code shows it as the agent's hand-back
   message. In the spike below, the two hand-backs of one
   trivial worker were about 2,700 and 3,400 characters, and both stay in the parent's context
   for the rest of the session. A review or research result with evidence is larger.
2. **The correction loop runs through the parent.** On `valid: false` the parent sends the
   diagnostics back and receives a second full result. The spike needed one such round.
3. **The parent must assess the evidence itself.** `validate_subagent_result` is
   structural, and the protocol then asks the parent to check evidence and acceptance
   criteria independently, which means reading them.
4. **The state of the work lives in the parent's conversation.** "Preparation and
   validation hold no state; the parent's working set is the state"
   ([delegation reliability plan](delegation-reliability-plan.md)). Compaction or a new
   session loses which stages are done, what depends on what and how sure each result is.

What already works is the other half: validation by reference (#453) means the parent
never retypes a result, and `validate_subagent_result` answers with `valid`, `errors` and
`result_sha256` only.

## Goals and non-goals

Goals:

- The parent holds a map: per stage a title, a summary of at most 300 characters, a
  status, a verification level and references. Nothing else of a stage's work enters
  the parent's context unless it asks for it by name.
- A worker submits its result to the server and corrects its own format errors; its
  hand-back to the parent is one line.
- Verification is proportional to risk: every result is structurally valid and carries
  the worker's own checks (V2); a stage marked critical, or prepared with
  `complexity=high`, also gets an independent verifier (V3).
- A stage's input from an earlier stage travels from server to worker as a pinned
  artifact, never through the parent.
- The map is durable: it survives compaction and session restarts, and another session in
  the same workspace can read it.
- The same procedure works in Claude Code and Codex, and falls back to today's exchange
  where a worker cannot reach the server.

Non-goals:

- Launching workers. The host still owns execution, models and limits; no tool spawns.
- Semantic verification by the server. Validation stays structural; verification is a
  verifier worker's job.
- Coordination across machines (#690) and resource scheduling (#723).
- Editing a map from a page. The daemon's web UI shows maps read-only on its Work map tab
  ([Web view and footer link](#web-view-and-footer-link)); only the tools write them.
- Replacing validated claims. The map is about one task's stages; a fact that outlives
  the task still goes to `claim_record`.

## Spike of 2026-11-25

One prepared worker (task `workmap-spike-worker-mcp`, `complexity=low`, launched with the
receipt's `Agent` arguments on `haiku`) was asked to call two Agents-Core tools itself.

- **A Claude Code worker reaches the server's tools.** It loaded `list_flows` and
  `validate_subagent_result` with `ToolSearch` and called them: one `list_flows` call
  (43 flows returned) and two `validate_subagent_result` calls, as its transcript shows.
- **The package does not give the worker its full contract revision.** It shows the
  12-character `contract` id, so the worker's first self-validation failed with
  `invalid_revision`. Given the 64-character revision, it returned `valid: true`.
- **Self-validation alone proves nothing about what the parent receives.** The worker
  validated a draft and then replied with a different text: the parent's own validation
  by `result_ref` produced a different `result_sha256`. Hence the rule below that the
  submitted bytes are the result and the reply is only a receipt.
- **The hand-back's own validation failed once.** The first reply said `completed` with
  remaining work (`completed_incomplete`); the corrected reply passed. Under this design
  that round happens between the worker and the server.
- Not checked: Codex `spawn_agent` workers, Cursor `Task` workers and the autodev runner's
  sandboxed CLI workers.

## Design

### Data model

One map per workspace and `task_id`. It holds nodes and edges, and once `set_title` gave it
one, a title of at most 120 characters. Until then the title of the first goal created stands
in for it, and a map with neither goes by its task id.

| Node field | Content |
|---|---|
| `id` | Parent-assigned slug, 1–40 characters of `a-z`, `0-9` and `-`, unique in the map |
| `kind` | `goal`, `stage`, `decision` or `question` |
| `title` | At most 120 characters |
| `summary` | At most 300 characters; the parent's intent until a result arrives, then the result's own summary cut to 300 |
| `risk` | `routine`, `load_bearing` (default) or `critical`, the importance scale of validated claims |
| `status` | See the table below |
| `level` | `V0` to `V4`, the thread-close and claims scale: V0 claimed, V1 read, V2 executed, V3 independently reviewed, V4 accepted by the owner |
| `failure_class` | Why the node's work failed, as the parent tagged it: one of the ten [failure classes](#failure-classes), or none |
| `refs` | `contract_revision` and `attempt_id` of the current attempt, the `inputs` pinned for it as `{node: result_sha256}`, and the recorded `result_sha256` |
| `ref` | Only on a `done` node: where the work done outside the map can be checked, one token of at most 300 characters: a commit of 7 to 40 lowercase hex digits, a journal entry id (12 hex digits), an issue or pull request as `owner/repo#12`, or an `https://` link such as a GitHub issue or pull request (`invalid_request` for anything else, such as `chat`) |
| `checks` | Counts only: passed, failed, not run; plus the count of limitations and of findings by severity |
| `handback`, `result_status`, `question`, `escalation` | Whether the result arrived as the worker's one line or in full, the worker's own status, its question cut to 300 characters and the escalation validation named |
| `usage` | Only once `workmap_submit` counted a submission of the node ([usage records](#usage-records)): one entry per attempt, in the order the attempts were prepared, `{attempt_id, contract_revision, valid, rejection_codes, counters}` |
| `carried` | Only on a node a `carry` copied from another map: that map's `task_id`, its revision at the copy, and the node's status and complexity there |

An edge is `{from, to, type}` with `type` one of `depends_on`, `verifies`, `supersedes`
and `contradicts`. A `depends_on` cycle is refused, and so is a `depends_on` edge onto a
goal, which never settles.

| Status | Set by | Meaning |
|---|---|---|
| `planned` | parent | Defined, not yet prepared |
| `prepared` | server, on a preparation bound to the node | A package exists; the server does not know whether a worker runs |
| `validated` | server, on a valid submission with status `completed` and no failed check | Level V2 when at least one check passed, V1 when none did; V2 is the worker's own report, since the server reruns no check |
| `needs_attention` | server, on a valid submission with status `partial`, `failed` or `input_required` or with a failed check, or on the fifth invalid submission for the node's current, still `prepared` attempt | The parent decides: new attempt, acceptance with a reason when the recorded result stands as it is, re-plan or ask the user. A node that holds a result is not verified or marked `done` from here; a new attempt leads to a verdict |
| `verified` | server, as the verdict of a verifier's `validated` submission without a `critical` or `high` finding | Level V3 |
| `disputed` | server, as the verdict of a verifier's `validated` submission with a `critical` or `high` finding | A finding is not a refutation; the parent decides |
| `accepted` | parent, only on a `validated`, `verified` or already `accepted` node, or with a reason of at most 300 characters on a `needs_attention` one that holds a result (`invalid_transition` otherwise) | Level stays, so a result accepted from `needs_attention` stays V0, and the node keeps the reason until another status replaces it; V4 only when the user accepted it, and accepting an `accepted` node again with V4 is how a later acceptance by the user is recorded |
| `done` | parent, with a reason and a `ref`, only on a stage, decision or question in a parent status that holds no result and verifies no other node: `planned`, `blocked`, `refuted`, `superseded` or already `done` (`invalid_transition` otherwise) | Work done before the map or outside it, such as a merged pull request or a step the parent did by hand; a check that never ran is set aside instead. Level V0, or V4 when the call carries the user's acceptance; marking a `done` node done again is how its `ref` is corrected or that V4 added |
| `refuted`, `superseded`, `blocked` | parent | With a reason of at most 300 characters |

Server-owned statuses cannot be written by `workmap_update`: a parent cannot mark
unchecked work as validated. `done` keeps that rule: it is the parent's record that work
exists, not a check of it. It holds no result, so it is never `validated` or `verified`,
never a package's input (`workmap_inputs` refuses it with `input_not_ready`, naming its
`ref` for the task text to carry instead) and never what a verifier checks; the views show
it as `done outside`. A node that holds a worker's result is accepted, verified or
attempted again instead, and a `prepared` node, or a `needs_attention` one whose attempt
may still submit, is set aside first. A node that `verifies` others is never marked done,
and a done node takes no `verifies` edge (`invalid_request`). Three states are derived when the view is rendered and never
stored. A node is **settled**, so that a dependant may build on it, when it is `validated`,
`verified`, `accepted` or `done` at the level it needs (V3 for a `critical` node or one ever
prepared with `complexity=high`, otherwise V2); acceptance settles a `routine` or
`load_bearing` node at any level, while an accepted `critical` node still needs V3 or V4.
An accepted node takes no verdict, so `workmap_update` refuses to accept a `critical` node
below V3 unless the acceptance carries the user's V4 (`invalid_transition`).

A `needs_attention` node that holds a result is accepted only with a reason, because a failed
check is not always a defect of the result: it can be the finding itself, such as a control that
did not hold or a source that refused access, and an honest second attempt would only report it
again. The reason is the parent's record that it read the result and why it stands. The
acceptance changes nothing the worker reported: the failed checks, the worker's own status and V0
stay on the record, and the outcome line counts the node below its needed level on the parent's
judgement. A `critical` node still needs the user's V4. A node five invalid submissions sent there
holds no result, so there is nothing to accept, and a `disputed` one is not accepted either.

A done node
takes no verdict either: it settles a node that needs V2 at any level, and one that needs V3
only at the user's V4; without that V4 it is recorded but stays unsettled under
`needs attention:`. Its level is that V4 or V0, never a level earlier work reached.
A planned node other than a goal is **ready** when every `depends_on` target is settled and every node it
`verifies` is `validated`, `verified`, `accepted` or `disputed` and holds a result, the
inputs a verifier's package could take, so a verifier of a `done` node is never ready. A node is **stale** when anything it depends on is
`refuted`, `superseded` or `disputed`, never `done`, so finished work keeps its `depends_on`
edges without unsettling its dependants. The view's `needs attention:` list names the
`needs_attention` and `disputed` nodes and every `validated`, `verified`, `accepted` or `done`
node below the level it needs (an `accepted` `critical` node below V3 without V4 comes
from a risk raised after the acceptance, or from a map written before that acceptance was
refused, a `done` one when it needs V3 and lacks the user's V4), which readies no
dependant and does not change on its own. The parent has three ways out: a verifier for a
`validated`, `verified` or `disputed` node, acceptance where acceptance settles the node (a
`routine` or `load_bearing` one, or a `critical` one with the user's V4), or a new attempt; a
`done` node is marked done again with the user's V4 or set back to `planned`. A `validated` node is not preparable, so a new
attempt starts by setting it back with `workmap_update` to `planned`, which the map takes
from `validated`; the node keeps its old level and result until the new package is
prepared. The list also names every node that loops or stalls, whatever its status
([Loops and stalls](#loops-and-stalls)).

### Storage

`<workspace>/data/workmap/<key>.jsonl`, an append-only event log, with the exact text of
each submitted result beside it in `<key>.results.jsonl`. The key is the first 16
hexadecimal characters of the SHA-256 of the task ID, so the dots and colons a task ID may
hold never reach a file name, and the first event names the task. It follows the validated-claims store in everything that matters for safety: anchored
opens that refuse links, private permissions, an exclusive lock per write, a torn last
line never glued to the next event, a size cap and refusal of a `workspace` outside the
registered root (#576). Those helpers live in `src/safe_store.py`, which the claims store
and the work-map store share. The events of one change are written together and each
carries the change's last revision, so a torn write applies none of them. A
[usage record](#usage-records) is a line of the same log without a revision: it is no
event, and the fold reads it only once the events are applied. The size cap of 20 MiB
bounds each file whole, usage records included, and is also all a read accepts. The
usage records have a share of that cap to themselves, so no usage record takes room from
an event ([budgets](#usage-records)).

The map keeps its own copy of each result because the exchange directory prunes packages
after seven days, after which `contract_revision` no longer resolves. Every write keeps a
`.gitignore` holding `*` in `data/workmap/`, so a repository that does not ignore `data/`
never stages a map or a worker's result; this repository ignores `data/` anyway. Nothing
under it is part of the user-library sync, so a map of a work repository stays on the
machine that made it.

### Tools

Two new tools and two changed ones.

**`workmap_update(task_id, ops, expected_revision?, workspace?)`** applies up to 50
operations atomically: `add_node`, `update_node` (title, summary, risk, a parent-owned
status with the reason it needs, and with `done` its `ref`), `add_edge`, `remove_edge`, `carry`,
`set_title`, `close`. It returns the new
`revision` and the changed node ids, not the map. The first call creates the map; with
`expected_revision=0` it is refused with `revision_conflict` when a map of that `task_id`
already exists, and any other `expected_revision` refuses a stale write the same way. A
server-owned status is refused with `status_reserved`, `accepted` on a node that is not
`validated`, `verified` or `accepted`, nor `needs_attention` with a result, with
`invalid_transition`, `accepted` on that last one without a reason with `invalid_request`,
`done` on a goal, on a node
that holds a result, on one in a server status or on one that `verifies` others with
`invalid_transition`, `done` without a reason or a valid `ref`, or a `ref` with any other
status, with `invalid_request`, a `depends_on` cycle with `cycle`, a
`depends_on` edge onto a goal or a `verifies` edge from a done node with `invalid_request`,
`done`, `carry`, or an acceptance with a reason, while the shared service's update has not
committed with `update_in_progress` (see the rollout of `done` and of that acceptance under
Rollback), and any write to a closed map with
`map_closed`. The parent sets level `V4` only together with `accepted` or `done`. `update_node` also
takes a [`failure_class`](#failure-classes): one outside the closed set is refused with
`invalid_request`, and one on a node the operation leaves `accepted` or `done` with
`invalid_transition`.

`set_title {title}` names the map wherever maps are listed: a chat gives its map the chat's own
title, without a status sign, and sets it again when the chat is renamed. A title passes the
checks of a node's title. None of these texts is searched for secrets, so write none into a
title, which the browser's tab and history show as well. It is kept with the goal, or with the
first node of a map without one, and the answer names that node as changed. So a map needs a
node before it takes a title; the title may stand anywhere in the call that adds the first one.
A closed map keeps its title and takes no other (`map_closed`).

`{"op": "carry", "from": "<task_id>", "except": ["<id>", ...]}` starts a map from another
map of the same workspace, or adds that map's open work to one that exists, so a map kept
per day or per shift is not written again node by node (#973). It reads the other map,
open or closed, and never writes it.

- **What it copies.** Every node no dependant can build on yet: one that is not settled as
  defined above, not `refuted`, not `superseded` and not named in `except`. So a
  `validated` node below the level it needs is copied and a settled one stays behind, as a
  `done` one does unless it needs V3 and still waits for the user's V4. Each comes with its id, kind, title, risk and the parent's own summary, in the order the
  nodes were created, and with every edge of any type between two copied nodes.
- **What it leaves.** No contract, result or level, and nothing a result set: the worker
  of an attempt belongs to the map it ran in. What a node needs stays: its risk, and the
  highest complexity it was prepared with, so a node that needed V3 because it was once
  prepared as `high` still does. A result left behind stays in the other map:
  `workmap_inputs` cannot pin it here, so read it there with
  `workmap_view(node=..., detail="result")`, or finish the stage that needs it there. The
  other map's own title stays there too, open or closed: a map without one goes by the first
  goal it holds, a copied one included, until `set_title` names it, which may stand in the
  same call, before the carry or after it.
- **The status a node arrives with.** `planned` stays `planned` and `blocked` stays
  `blocked` with its reason, unless it also loses what it needs (below). A `needs_attention` or `disputed` node waited for the
  parent's decision, and a copied `done` node waited for the user's, so it arrives `blocked` too, with the reason `Carried from <task_id>
  at revision <n>, where it was <status>: decide there, then set it to planned`: copied as
  `planned` it would be listed as ready and a new worker launched in place of that
  decision. A `done` node's reference stays in the other map: once the user has accepted
  the work, mark the copy `done` here with that `ref` and level V4. A node that loses what it needs (see "Edges that are cut") arrives `blocked`
  as well, with the reason `Carried from <task_id> at revision <n> without <ids>, which it
  needed there: plan it again, then set it to planned`, which names as many of the lost
  ids as the reason's 300 characters hold and counts the rest. Every other status
  (`prepared`, `validated`, an `accepted` node below the level it needs) becomes `planned`
  at V0, and such a node is ready once nothing it depends on is unsettled here. While a
  copied node is still `planned` or `blocked` and no attempt has been prepared for it
  here, its line in the map view ends with `(was <status>)` when a worker or an acceptance
  had given it another status in the map it came from.
- **Edges that are cut.** An edge with an end left behind is not copied. A copied node
  therefore no longer waits for a dependency that was settled, which is the point; it also
  no longer waits for one that was left behind unsettled, because it was refuted,
  superseded or named in `except`, and no longer shows `stale`; and a copied verifier of a
  node left behind has nothing to verify. Such a node would be listed as ready, so it
  arrives `blocked` with a reason that names what it lost. One that arrives blocked for
  another reason as well gets one reason that names both, the lost ids first: `Carried
  from <task_id> at revision <n>, where it was <status>, without <ids>: decide there, plan
  it again, then set it to planned` for a node that waited for the parent, and `Carried
  from <task_id> at revision <n> without <ids>, which it needed there, and blocked there:
  <reason>` for one the parent had blocked, its reason cut with `…` to the room left
  beside the first lost id and the count of the rest; the map it came from keeps that
  reason whole. When not even one id fits, a reason gives their count. So the map itself
  keeps every node to plan again, past the answer's cap and after the other map moves on.
  The answer names those nodes in `replan`: re-plan them, or add the edge again with
  `add_edge` when this map has the node, then set them to `planned`.
- **What it records.** Each copied node holds `carried`: the map it came from, that map's
  revision, and the node's status and complexity there; `workmap_view` shows the first
  three on the node's record. A node carried again names the map it was copied from last,
  so a reader follows it back one map at a time.
- **What it answers.** `carried` beside `revision`: `{from, revision, closed, nodes,
  edges, edges_left_out, left_out: {except, settled, refuted, superseded}, replan, was}`.
  `closed` says whether the map it read is closed. `was` holds the copied nodes whose
  status the copy replaced, by that status (`prepared`, `validated`, `needs_attention`,
  `verified`, `disputed`, `accepted`, `done`), each present only when it names a node. Every list
  is `{count, ids}` with every id counted and the first 50 named. The copied nodes are not
  listed otherwise, and `changed` names only what the call's other operations touched.
- **Before and after.** The other map is never written, so it stays open with the same
  open nodes, and the server cannot tell whether a worker of a `prepared` node still runs:
  its result is recorded in the map it was prepared in, or refused for good once that map
  is closed, and never reaches the copy. So first wait for the attempts still running
  there, or decide what to do with them; accept there what only waits for acceptance; do
  there the spot checks (step 6 of the [orchestrate flow](../flows/orchestrate.md)) still
  owed for the settled nodes that open ones depend on, since a copy has neither those
  nodes nor the edges to them, so nothing in this map asks for the check;
  then carry, read `was` and `replan` before launching anything, and, when `closed` says
  the other map is still open, close it with `close` and `expected_revision` set to the
  answer's `carried.revision`, so that no reader takes it for the day's live work. That
  is the revision the copy read, and every write to the other map advances it, a package
  prepared there or a result recorded there included, so the close is refused with
  `revision_conflict` when the map changed after the copy: an attempt prepared there in
  between would otherwise be stranded, its result refused on the closed map while this
  map holds no contract for it. Then read the other map, settle what changed as before
  the carry, bring this map's copies of the nodes it changed in line, and close it at its
  new revision before launching anything here. A settled node left behind has no copy: when
  the other map refuted or disputed it since, block the copies of the nodes that depend on
  it there (`needed by` in its record), which look ready here, until they are planned again. After a carry in parts (below), close it
  at the first part's `carried.revision`, the lowest, so that a write made there between
  the parts refuses the close as well.
- **What it refuses.** A `from` that names no map (`unknown_map`) or this map itself, an
  `except` id the other map does not have (`unknown_node`), a second `carry` in one call,
  a copied id this map already has (name it in `except`), a carry that would copy
  nothing, and a call that carries and would write more than 1 MiB, a twentieth of the
  log's 20 MiB cap: all `invalid_request` unless a code is given. Carry such a map in
  parts: part of it with the rest named in `except`, then the rest in another call that
  names the first part in `except`. A carry whose answer was lost and that is sent again is
  refused because its nodes are here; the refusal names the lowest revision they were
  copied at, the one to close the other map at. A `carry` is also refused with
  `update_in_progress` while the shared service's update has not committed ([rollback](#rollback)). No edge between the two parts is copied, of any
  type, and the answers only count them in `edges_left_out`; a node that loses a
  dependency or the node it verifies to the other part arrives blocked and is named in
  `replan`, as in "Edges that are cut", while a `contradicts` or `supersedes` edge is
  simply gone. Once both parts are in the map, read those edges in the other map and add
  them again with `add_edge`. As with every operation, a refused call changes no map.

The store writes a carry as the events the parent's own operations write (`add_node` with
the origin, `update_node` for a blocked node, `add_edge`) in one commit, so a torn write
applies none of it and a reader that knows no `carry` folds the map all the same. A torn
write still leaves its bytes in the log, and only archiving the log by hand frees them.
The parent's other operations write at most one event each, 50 to a call, while a carry
writes one per copied node and edge, and one more for each node that arrives blocked, so
the 1 MiB bound limits what one carrying call, written or torn, takes from the room the
map's running attempts need for their results. It reserves no room: a carry within the
bound into a map near its cap can still take the last of it, as any write can, and a
result then refused with `store_full` survives only in the worker's full hand-back.

**`workmap_view(task_id?, node?, since?, detail?, budget?, workspace?)`** renders text,
never the raw event log.

- Without `task_id`: the maps of the workspace, the most recently changed first, one line
  each, `<task_id> · revision <n> · <title> · <count per status>` with
  `· closed` after the revision of a closed map and `done outside` counting the `done`
  nodes, as many as fit 3,000 characters, then
  `… <n> more maps: name a task_id to read one`; `total` counts them all.
- With `task_id`: the top-down view within `budget` characters (3,000 by default, 500 to
  8,000): a header `map <task_id> · revision <n>`, the outcome line below it, the
  [cost line](#cost-line) once a node holds usage counters, then one line per node in
  dependency order,
  `[<status> <level>] <id>: <title> (after <ids>) (verifies <ids>) — <summary>`
  with `stale` after the level of a stale node, `done outside` as the status of a `done`
  node and `(was <status>)` before the summary of a node a `carry` copied from a worker's,
  an accepted or a `done` status, then the `ready:` and `needs attention:`
  lists, each naming at most ten nodes and counting the rest (`and <n> more`). When the
  budget runs short the summaries go first, then the last nodes, counted in
  `… <n> more nodes: read them with since or node`.
- The outcome line says how much of the map's outcome rests on the parent's own
  judgement:

  ```text
  outcome: <a> of <n> accepted at their needed level (<w> on the worker's check, <v> verified), <b> below it on the parent's judgement, <u> accepted by the user (V4); <o> done outside the map; <d> parent decision nodes feed <s> stages; <x> set aside
  ```

  `n` counts the nodes in status `accepted`. Of them, `a` reached the level their
  dependants need (V2, or V3 for a `critical` node or one ever prepared with
  `complexity=high`): `w` at V2, the worker's own passed check, and `v` at V3, accepted
  after a verifier's clean verdict. `b` counts those accepted below that level, which no
  check or verifier brought there: the parent's acceptance alone settles them, except a
  `critical` one, which stays under `needs attention:`. `u` counts those accepted with the
  user's V4, which counts in neither `a` nor `b`. `o` counts the `done` nodes, work done
  before the map or outside it that no worker of the map checked, so each rests on the
  parent's word, or on the user's where it carries V4. `d` counts the `decision` nodes, in
  any status, that at least one `stage` depends on, and `s` the distinct stages that
  depend on them; `x` counts the `refuted`, `superseded` and `blocked` nodes. The line is
  computed from the fold, so nothing new is stored, and like the two lists it covers the
  whole map, also under `since`. It is left out while nothing is accepted, done or set aside.
  It counts against the budget like the header: when the budget cannot hold it beside the
  header, the note on nodes left out and the shortest form of the two lists,
  `outcome: read the map with a larger budget` stands in for it, so a view without the
  line always means that nothing is accepted, done or set aside.
- With `since`, a revision: only the nodes changed after it, under a second header line
  `changed after revision <since>: <k> of <n> nodes`. A `since` below 0 or past the map's
  revision is held at that end, which selects the same nodes and keeps the header short
  enough for the outcome line or its stand-in at the smallest budget. The parent re-reads
  the map this way after each hand-back instead of paying for the whole view again, so
  this view leaves the cost line out.
- Under the two lists of a map that has a node looping or stalled:
  `loops and stalls: <n> nodes`, then one line per node, `- <id>: <reason>; <reason>`, and
  `- and <n> more` for those the budget leaves out
  ([Loops and stalls](#loops-and-stalls)).
- With `node`: that node's record within 2,000 characters, opening with
  `node <id> (<kind>, risk <risk>, needs <V2 or V3>) [<status> <level>]`, then its title,
  summary, reason, `ref: <ref>` of a `done` node, `carried from <task_id> at revision <n>, where it was <status>` on a
  node a `carry` copied, relations, references (`contract_revision`, `attempt_id`, the pinned
  `inputs`, `result_sha256`), check, limitation and finding counts, `hand-back: line` or
  `full`, the worker's `result status`, its `question` and the escalation validation
  named, as `escalation: complexity <c>, reason <r>, tier <t>`, each cut to 300
  characters, and `invalid submissions: <n> (codes <codes>)` in any status once the node's
  current contract has one; the codes are those of the last invalid submission, not of
  all of them. Last come the [usage records](#usage-records), one line per attempt that
  has one, the newest attempt first: `usage (attempt <id>): responses <n>, input tokens
  <n>, output tokens <n>, cache read <n>, cache creation <n>, tool calls <n>, model <id>,
  duration <n> s · recorded with a result that was valid`, or `invalid (codes <codes>)`.
  Before them stands `usage records: full, so this map keeps no further counters` once
  the map's usage records have spent their budget.
- With `node` and `detail="result"`: the stored result itself. This is the explicit escape
  hatch, the one call that brings a stage's work into the parent's context.
- With `node` and `detail="evidence"`: a fixed sample of the stored result's evidence for
  the parent's spot check (#999), never the whole result. Up to ten items, each
  `{id, reference, description, cited_by, cited_by_total}`, `cited_by` holding the first
  three conclusions, findings or checks that cite it (an empty list when nothing does;
  a finding's text holds its explanation and its fix line, whose citations its ids
  include: each long part keeps at least half of the room the label and the fix-line
  mark leave (the explanation's half rounded down), what a short one does not need goes
  to the other, and a finding longer than the 400 characters is
  cut, so the parent reads it in the result before counting the item); references
  are cut to 500 characters with their spacing kept, since the parent opens them as
  written, and descriptions and citing texts, whitespace folded, to 300 and 400. The
  items are the evidence ids ordered by the SHA-256 of `<result_sha256>:<id>`, the first
  ten, so the same result always gives the same sample and the parent cannot pick the easy
  ones; the worker writes the text that hash is taken of, so the order guards against the
  parent's choice, not against a worker that shapes its own text. The answer adds
  `result_type` (which the map does not keep; null for a text without its payload section,
  such as a review that found nothing, which every type would parse), `result_sha256` and
  `evidence_total`; a result without evidence answers an empty `sample` with a `note`,
  which for a research, review or null type says that it cannot pass the check, a node
  without a result `no_result`, and a stored text the worker-result parser no longer reads
  whole `unreadable_result`. The sample is read from the stored text alone, so
  it outlives the prepared contract, and nothing is stored.

**`get_subagent_context`** gains two optional arguments, both requiring `task_id` to name
the map, and a bound package uses `result_format` text.

- `workmap_node`: the node this package serves. The map must exist and be open
  (`map_closed`), and the node must exist and be a `planned`, `prepared`,
  `needs_attention` or `disputed` node other than a goal (`node_not_preparable`); a node
  that `verifies` others is prepared only with `result_type` `review` (`invalid_request`).
  Preparing a node again is a new attempt and needs a new `attempt_id`: an unchanged
  request reproduces a contract that already has a result, or reached five invalid
  submissions, and is refused with `attempt_reused`. The binding `{node, root}` goes into
  the contract, so it is fingerprinted; `root` is the workspace the server resolved for
  the session, never a caller's value. The node becomes `prepared`, keeping the highest
  complexity it was ever prepared with (a new attempt after an escalation passes the
  escalation's complexity, which the node record shows), and a bound package states the full
  `contract_revision` and the submission instruction below. A map that cannot be read or
  written answers `workmap_unavailable`. A bound package needs its stored contract, so
  when the exchange directory cannot store it the request is refused with
  `exchange_unwritable` for either delivery, before the node is marked.
- `workmap_inputs`: up to 10 distinct node ids whose stored results the worker needs. The
  server publishes each as an artifact under a manifest bound into the contract, exactly as
  a caller-supplied `artifact_manifest` is, so a verifier or a dependent stage reads its
  input from the server; it is not combined with `artifact_manifest`. Each input must be
  `validated`, `verified`, `accepted` or `disputed` and hold a stored result
  (`input_not_ready` otherwise; for a `done` node the refusal names its `ref`). The node's `prepared` event records the pinned inputs as
  `{node: result_sha256}`. The request's fields, the node and its inputs are checked
  first, before anything is published; the agent profile, the request's size and the
  context budget are checked after the inputs are published, so a request refused there
  can leave published input artifacts behind. `attempt_reused` needs the contract's
  revision, which exists only once the package is assembled, so it is found after that and
  before the node is marked.

**`workmap_submit(contract_revision, result | result_ref)`** validates exactly as
`validate_subagent_result` does, which keeps its arguments, its structural checks and its
read-only annotation and records nothing on a map: its only write is a line of the
installation's own [usage ledger](subagent-model-tiers.md#ledger). When the contract `workmap_submit` loaded by
`contract_revision` is bound to a node, a valid result is also stored and recorded on the
node, and the response adds the receipt
`workmap: {task_id, node, status, level, revision, duplicate, refused, reason}`: the node's
status and level, the map's revision, `duplicate` true when this contract's
identical result (the same `result_sha256`) was already recorded and is accepted again
without a new event, and `refused`, present only when the map did not take a valid result,
with `reason` when that refusal is final. A refusal keeps `valid: true`, since the result is structurally valid, and the
receipt then reports the node as the map holds it, when the map could be read. The
refusal codes are `already_submitted` (a different result is already recorded for this
contract), `stale_contract` (the node was prepared again since), `node_not_open` (the map
is closed, or the node is neither `prepared` nor in `needs_attention` from this
contract's own invalid submissions) and `workmap_unavailable` (the map could not be read
or written), and the store's own `unknown_map`, `unknown_node`, `key_collision`,
`store_full` and `unsafe_store`. The first three are final for the contract, and the receipt's
`reason` says why the refusal stands and, for `already_submitted` on an open map, how the node
takes another result; the other texts may name a path of the store, so the receipt leaves
them out. After any other code the worker submits once more and then hands back its full
result. `workmap_submit`
takes no inline `contract`: a caller can fingerprint a contract it wrote itself, so only a
contract the server stored at preparation may name the workspace to write to. Who calls it does not matter: the worker
(preferred) or the parent by `result_ref` (fallback). The first valid submission for a
contract is final, so a worker cannot change a result after the parent has read its node.
A new attempt is a new package with a new `attempt_id`, as today. So a correction round on a
recorded result starts with that package: a text corrected under the spent contract is refused
as `already_submitted`, and under the new contract as `valid: false` with `identity_mismatch`,
because it still names the old attempt. The refusals of the spent node, `already_submitted`,
`invalid_transition` for `accepted` and `done`, and `input_not_ready` for a `needs_attention`
input, each name that way on, and for a `needs_attention` node that holds a result also the
parent's acceptance of it as recorded. A bound contract's
submissions are recorded on its node: a valid result once, and an invalid one counted
toward the limit while the node still takes it. An invalid submission is counted against
its contract with its diagnostic codes, not their text, and the fifth sends the node to
`needs_attention` while that contract's attempt is still `prepared`. Only a submission the
node could still take is counted: for a contract that has its result, one that was
prepared again, or a node that is settled, set aside or closed, an invalid one is refused
(`already_submitted`, `stale_contract` or `node_not_open`) and writes nothing. The node
record shows the codes of the last invalid submission. Only a review result, one that
carries findings (counted by severity, none when it found none), gives a verdict, so a
generic result of a node that gained a `verifies` edge after its preparation gives none.
With the result the node keeps the worker's own status, its question cut to 300
characters and the escalation validation named.

### Worker submission

A bound package replaces the last sentence of the launch text with "Submit the result and
reply exactly as it says." and adds one paragraph to the package's result format:

> This result is recorded on node `<node>` of the work map of task `<task_id>`. Submit
> only your finished result: the first valid submission is final. Submit it with the
> Agents-Core tool `workmap_submit(contract_revision="<64 hex>", result=<your complete
> result text>)`. If it answers `valid: false`, correct the result as its errors say and
> submit again. When it answers `valid: true` without `workmap.refused`, reply with
> exactly one line: `submitted <task_id>/<node> <the first 12 characters of
> result_sha256> <status>`. If `workmap.refused` is `already_submitted`, `stale_contract`
> or `node_not_open`, do not resubmit; reply with one line: `not recorded
> <task_id>/<node> <that code>`. If it is `workmap_unavailable`, `store_full`,
> `unsafe_store`, `unknown_map`, `key_collision` or any other code, submit the same result
> once more; if it is refused again, reply with the full result, so the parent can
> validate it by `result_ref`. If the call cannot reach the server, wait about a minute
> and try once more; if it still fails, reply with the full result. If the tool is not
> available to you, reply with the full result instead.

The reply line carries no work, and the parent neither validates nor submits it: either
would only answer `valid: false`, and a submission would count as an invalid one while
the node still takes it. The parent calls `workmap_view(task_id, since=<last revision>)` or reads the node instead. This changes one protocol duty for bound packages
only, as the description of `validate_subagent_result` states: the server's record of a
valid submission against the contract the parent prepared takes the place of the parent's
own `validate_subagent_result` call. The parent trusts the node, never the reply line, so
a worker that claims a submission it did not make leaves its node `prepared`. Where a
worker cannot reach the server (a sandboxed runner, a host without MCP in its workers),
the fallback is today's exchange: the full result arrives, the parent reads the node and
validates the result by `result_ref`, and only while the node is still `prepared` submits
it with `workmap_submit` by the same `result_ref`, which records it. The parent's context then holds that result, which the node marks
as `hand-back: full`.

### Usage records

What a stage cost is counted where the server can see it (#893). When `workmap_submit`
reads a submission by `result_ref` from a Claude Code transcript, the server counts that
transcript's
[usage counters](subagent-model-tiers.md#usage-counters-and-rejection-codes): model
responses by message id, the four token counts, tool calls, the model and the duration.
A usage record keeps them on the node, with whether the submission was valid and the
codes an invalid one was rejected with. It holds numbers, a model id, the node id, the
contract revision and diagnostic codes, and nothing else of the transcript: no text, no
tool input and no path.

- Only `workmap_submit` writes one, with a submission the node took whose output came
  from such a transcript: a valid result, or an invalid submission that was counted. A
  submission the node refuses still writes nothing. It does so whether the usage ledger
  is on or off.
- A submission whose result names another task, attempt, bundle or contract is counted
  as invalid and keeps no counters, neither on the node nor in the ledger: its transcript
  is not known to be this attempt's worker's, and may be another worker's handed in by
  mistake. This holds whichever check rejected it. Validation reports the first stage that
  failed, so a result that also breaks the text format, the schema or the size limit can
  be rejected without `identity_mismatch`; the server therefore also reads the identity the
  result gives itself, a text result's header lines and a JSON object's top-level fields as
  far as they parse, and keeps no counters when any value there is not the contract's. A
  field it cannot read names nothing, so a result whose identity cannot be read at all is
  counted as before.
- The result or the invalid count and the usage record are two writes. When the second
  fails, the submission stays recorded and its answer does not change. The same result
  again is a duplicate that records no second result and still offers its counters, which
  the node keeps when they would take the place of the attempt's entry (below): a retry
  restores what the failed write lost. An invalid submission sent again is counted again,
  as every invalid one is, and restores its counters the same way.
- `validate_subagent_result` never writes one, and nothing else on a map: its only write
  is the installation's own [usage ledger](subagent-model-tiers.md#ledger), which holds
  the same counters for a contract prepared with `complexity`.
- An inline result, a plain result file and a Codex rollout yield no counters. A worker
  that submits its own result does so inline, so the default one-line hand-back records
  none: counters reach a node when the parent submits a full hand-back by `result_ref`.

A usage record is a line of the map's log with `op: usage` and no revision. It is no
event: it changes no status, level, invalid count or revision, and a server that predates
it skips the line as it skips any other line that is no event. Since no log grows past
the 20 MiB that server reads too (below), maps stay readable across versions. A closed
map takes none, and a record is kept only for a contract that was prepared on its node,
the current attempt or an earlier one. The fold gives each node its records as `usage`,
one entry per attempt. `valid` and `rejection_codes` describe the submission those
counters were recorded with, not the node's result. A node without a record has no
`usage` at all, so a missing count is never read as zero.

An attempt's usage never moves backwards. Because a submission's event and its usage
record are two writes, the usage records of two submissions of one contract can land in
either order, so the attempt's entry is chosen by rank, not by its last line. A valid
submission's record comes before any invalid one's. A record names no transcript, but a
contract holds at most one result, so its valid records are all reads of the transcript
that ends in that result, while an invalid submission may come from any transcript,
another worker's included, with more responses than the accepted one. Of two records
alike in that, a later read of the same transcript holds everything an earlier one did:
the entry is the one with the most responses, then with the larger of the other counts
in the order the node record shows them, then with the longer duration. A record that
would not take the entry's place is not written, so an older read that arrives late, an
invalid submission's record that lands after the result's and the same submission again
all add nothing.

Usage records take no room from events, and a log never grows past what a read accepts.
The size cap of 20 MiB (`MAX_STORE_BYTES`) bounds the whole log, usage records included,
and a read refuses a larger file whole, as it did before there were usage records. Of
the cap the usage records may hold 1 MiB (`USAGE_MAX_BYTES`) and everything else the
remaining 19 MiB. An event is charged only for what is no usage record, so it is taken,
or refused with `store_full`, exactly as it would be on the same log without its usage
records, and the two budgets together never pass the cap. A usage record is written only
while its budget still has 16 KiB free (`USAGE_RECORD_MAX`), more than the longest record
takes, so a spent budget refuses every further record alike, whatever its length. The
submission is then recorded as ever and its answer does not change: the server logs the
counters it did not keep under the code `usage_full`, and every node record of that map
says `usage records: full, so this map keeps no further counters`. A spent budget refuses
a valid result's record too: where an invalid submission's record was the last one the
budget took, the node keeps showing it, so a valid submission's record comes first only
among the records the log holds. A record that would
take the file past the cap is refused with `store_full` and logged the same way. That
happens only where everything else already fills more than the events' 19 MiB, as the
previous version may leave a log ([rollback](#rollback)) or torn lines may leave a full
one.

Both budgets count whole records. A write cut short by a crash leaves a fragment that
parses as no record of either kind and stays in the log as any torn line does, so the
events' budget pays for it, the fragment of a usage record included: at most one
record's length, 16 KiB, for each interrupted usage write, the newline the next write
adds to end it counted. The submission sent again writes the record whole and restores
its counters, but the fragment's bytes stay spent. The cap still holds; the events have
that much less of their 19 MiB.

### Cost line

What a staged run cost is the total of its usage records (#1001). Once a node holds
usage counters, the whole view, `workmap_view(task_id)` without `since`, gives one line
below its outcome line, or below the header while there is none:

`cost: <w> workers (<a> attempts), <n> input tokens, <n> output tokens, <n> cache read,
<n> cache creation, <n> tool calls, <n> s of worker time · <k> without counters`

- The workers are the nodes that hold counters, and the attempts are their `usage`
  entries. Every attempt that has an entry is added, whatever the submission it was
  recorded with: an invalid submission's usage counts as a valid one's does, and so does
  the usage of a node set aside since and of a closed map.
- The four token counts and the tool calls are the counters of those names added up,
  under the names the node record gives them; a count of one names its noun in the
  singular (`1 worker (1 attempt)`, `1 tool call`). Responses and models stay in the node
  records, which show each attempt on a line of its own.
- The worker time is the attempts' durations added up. Workers that ran side by side each
  count in full, so it is the time the workers spent, not the time the run took.
- A count the server does not have is named and never added as zero.
  `<k> without counters` counts the other nodes a package was ever prepared for, whose
  workers left no usage record, or none yet; it is left out when there is none.
  `<a> of <m> attempts` takes the place of `<a> attempts` when the counted workers ran
  `<m>` attempts and only `<a>` of them hold counters.
  `(<j> attempts without a duration)` follows the worker time when `<j>` of the counted
  attempts have none, and the line names no time when none of them has one.
- A map where no node holds counters has no cost line, also when its workers ran: the
  view never states a cost of zero. A worker that submits its own result leaves no
  counters ([usage records](#usage-records)), so a map whose workers all did has no line.
- The line belongs to the header: when the budget runs short, the summaries and the last
  nodes go first and the two lists take what it leaves. Only a line longer than the
  budget holds beside the header, the note on nodes left out and the lists at their
  shortest is cut, and it then ends in `…`.
- The view of the changed nodes (`since`) leaves the line out: the parent reads that view
  after every hand-back, and the cost only for its report.

### Verification by risk

- Every node gets structural validation and the worker's own checks: V2 when at least
  one passed and none failed, V1 when none passed; a failed check sends the node to
  `needs_attention`. V2 is worker-reported: the server reruns no check, so a V2 node
  rests on the worker's own report of what it ran.
- A node whose `risk` is `critical`, or whose package was ever prepared with
  `complexity=high`, is settled for its dependants only at V3 (`needs V3` in its record).
  A `validated` node below the level it needs, V1 or V2 where V3 is needed, appears under
  `needs attention:` until the parent acts. It accepts the node, which settles a `routine`
  or `load_bearing` one only: a `critical` node needs a verifier (V3) first, or is
  accepted with the user's V4, and accepting it below V3 otherwise is refused. Or it
  verifies the node, or sets a `validated` one back to `planned` and prepares a new
  attempt, which starts again at V0.
- The parent adds a verifier node with a `verifies` edge to the target and prepares it as
  a `review` package, the only result type a node that `verifies` others accepts, bound to
  the verifier node with `workmap_inputs=[<target>]`; the prepared event pins the target's
  `result_sha256`. The verifier is ready once each target is `validated`, `verified`,
  `accepted` or `disputed` and holds a result. A verdict comes only from a review result
  the server marks `validated`, and applies only to a target that is still `validated`, `verified` or
  `disputed` and holds the result the verifier was given: without a `critical` or `high`
  finding the target becomes `verified` at V3, with one `disputed`. A partial, failed or
  `input_required` verifier result, or one with a failed check, gives no verdict, and
  neither does a target that was accepted or prepared again since; the verifier's own
  node still records its result.
- A `done` node holds no result, so no verifier checks it: a verifier of one is never
  ready, and a review gives it no verdict. A node that needs V3 therefore settles as done
  only with the user's V4, which the done call carries. A verifier is never done itself: a
  check that never ran is set aside.
- A `disputed` target is the parent's decision: a new attempt (with the escalation's
  complexity, shown in the node record when validation returned one), a second verifier, a re-plan or a question to the user. The
  parent reads the finding's node record, not the whole result, unless it chooses
  `detail="result"`.
- This does not change when the parent may add a verifier: the description of
  `get_subagent_context` still limits a re-checking worker to a check the user asked for
  or a risk that warrants one, and `risk` is where the parent states that risk.

### Loops and stalls

A `prepared` node says nothing about its worker, and a node can go round the same failure
for as long as the parent keeps preparing it: the one limit the store enforces is the
fifth invalid submission of an attempt. Every event carries the time it was written, so
`workmap_view` derives four signals from the history each time it renders a map (#898).
Nothing is stored for them, and a map written before they existed shows them too.

| Signal, as the view words it | Fires when | Threshold |
|---|---|---|
| `<n> attempts in a row without a settled result` | The node's last attempts each ended in `needs_attention` or `disputed`, or were prepared again before they took any outcome, as after a worker that never answered; the node is `planned`, `prepared`, `needs_attention` or `disputed`. An attempt ends in the last of `needs_attention`, `disputed`, `validated`, `verified` and `accepted` the node took before it was prepared again. The same package prepared again, also after the node was set back to `planned`, is the same attempt. One that ended settled ends the run; the attempt still running neither counts nor ends it | 3 attempts, which is six alternations between `prepared` and that end |
| `the same invalid codes <n> times in a row (<codes>)` | The last invalid submissions of the node's current attempt carry the same set of validation codes, in any order, and no result followed them; the node is `prepared` or `needs_attention`. The first three codes are named and the rest counted | 3 submissions |
| `the same result disputed <n> times` | The result the node holds drew that many disputing verdicts and the node is still `disputed`. Every verdict event counts, from one verifier run again on the unchanged result as from several verifiers. A clean verdict counts nothing: verifiers that find nothing are a fan-out, not a loop | 4 disputing verdicts |
| `prepared <age> ago` | The node is `prepared` and its current attempt was first prepared that long ago, by the time of that `prepared` event against the server's clock; neither an invalid submission nor the same package prepared again restarts it. The age shows its two largest units (`1h 5m`, `2d 3h`) | 1 hour |

A node with a signal is named in `needs attention:` after the nodes that list already
holds, and the view ends with the block:

```text
needs attention: fix-701
loops and stalls: 1 node
- fix-701: check its worker before a new attempt; 3 attempts in a row without a settled result; prepared 2h 5m ago
```

The reasons of a node that is still `prepared` open with `check its worker before a new
attempt`: every signal dates a state, the worker of that attempt may still be at work,
and a new attempt would make its result `stale_contract`. It stands first so that the
cut of a long line never takes it, and the description of `workmap_view` says the same,
which with the block's mention costs that description about 80 characters.

The block counts against the budget: it takes at most a third of the room the two lists
have, one line of at most 200 characters per node in the order the nodes were created,
then `- and <n> more`. A budget too small for a single line leaves the heading with its
count, and a larger `budget` shows the lines. Like the two lists, the block covers the
whole map, also under `since`. A closed map shows none, and neither does a node the
parent accepted or set aside. Nothing is stored, so a signal cannot be acknowledged: its
line returns on every read, a `since` read included, until the parent acts on the node,
and a view near its budget gives up its summaries that much sooner.

Three limits hold:

- **Age, not liveness.** The map holds no lease and no heartbeat, so `prepared 2h 5m ago`
  dates the package, and a worker may still be at work on it.
- **A duplicate leaves no trace.** An identical result submitted again under its contract
  is answered `duplicate: true` and writes no event, so the history cannot count it. What
  it does hold of one result coming back is the verdicts given on it, and the third
  signal counts the disputing ones.
- **The thresholds are starting values.** None was measured on Agents-Core maps; they
  are the constants of `src/workmap/stalls.py`.

The node record, the list of maps and the Work map tab do not show the signals: the
reasons stand only in the block. An age alone is no reason for a new attempt: check
with the host first whether the worker still runs.

### The parent's loop

A built-in flow, [`flows/orchestrate.md`](../flows/orchestrate.md), states the procedure.
One protocol sentence in the description of `get_subagent_context` points to it, and the
description of `validate_subagent_result` states the exception for bound packages:

1. Write the map with `expected_revision=0` and a `task_id` no other map of the workspace
   uses (a date or a random suffix): a goal node, stage nodes with their risk,
   `depends_on` edges, a `done` node with a reason and a `ref` for each piece of work
   finished before the map, and with `set_title` the name the user knows the work by.
2. Read `workmap_view(task_id)` for the `ready:` list. For each ready stage, prepare a
   bound package with its `workmap_inputs`, launch the worker in the background with the
   receipt's arguments, and keep working.
3. On each one-line hand-back, read the map with `since`; validate a full hand-back by
   `result_ref`, and record it with `workmap_submit` only while its node is still `prepared`.
4. For a node under `needs attention:`, a `not recorded` hand-back or a node left
   `prepared`, read its node record (result status, question, escalation, and the codes of
   the last invalid submission) and decide: a new attempt with the escalation's
   complexity, a verifier, acceptance where it settles the node (of a `needs_attention`
   result only with a reason, after reading it), a re-plan or the
   worker's question to the user. The store's own refusal codes (`unknown_map`,
   `unknown_node`, `key_collision`, `store_full`, `unsafe_store`) can arrive here too: the
   parent retries `workmap_unavailable` once and reports the others. A node the list names
   for a loop or a stall has its reasons under `loops and stalls:`, not in its record
   ([Loops and stalls](#loops-and-stalls)).
5. For a node that needs V3, add and launch its verifier.
6. Accept the `validated`, `verified` or already `accepted` nodes that meet the task's
   need, and with a reason a `needs_attention` one whose recorded result stands (a
   `critical` node still needs V3 or the user's V4); record a fact
   that outlives the task with `claim_record`, citing the node's `contract_revision` and
   `result_sha256`. As soon as a `load_bearing` or `critical` node is `validated` below
   V3 (a `load_bearing` one settles at V2 without acceptance) and its `detail="evidence"`
   answer names a research, review or null result type, and before launching a stage it
   readies, reporting it or accepting it, open the references of its sample, as data and
   only inside the repository or on a host the task allows, and report `k of n held` with
   the one-sided 95% upper bound on the miss rate, which a sample holding every evidence
   item does not need; any miss, a result without evidence and an unreadable result lead
   to a new attempt or a verifier, a sample less than half checkable to a verifier, and a
   stage that depends on the node waits until a new attempt passes the check, a verifier
   makes the node `verified` or the user accepts it (V4). The map keeps no trace of the
   check, so a parent that resumes the task, or no longer holds a check's report, repeats
   it before launching a stage that depends on the node, an `accepted` one below V3
   included, which takes no verdict and so goes to a new attempt after a miss or an
   unsettled check; a view read with `since`, or one that leaves lines out
   (`… N more nodes`), is read again without `since`, with a larger budget or node by
   node, until each such dependency is found. The same result gives the same sample, and
   a result type other than research, review or null has no check to repeat.
7. Once every stage and verifier is settled or set aside and every spot check of step 6
   is answered, report to the user from the view, with its [cost line](#cost-line) when it
   has one, and close the map; when a blocker needs the user, report it and keep the map
   open.

By default the parent does not read results; `detail="result"` is a decision it states,
and `detail="evidence"` reads only the spot-check sample of step 6.

### Failure classes

A node that is not accepted says in its status that something went wrong, not what. The
parent can tag why with `update_node` and `failure_class`, alone or together with a status,
on any node the operation does not leave `accepted` or `done`:

| Class | The node's work failed because |
|---|---|
| `specification_violation` | the result breaks a requirement the assignment or its package states |
| `step_repetition` | the worker repeated steps it had already done, or looped |
| `context_loss` | the worker lost or ignored context it had been given or had produced earlier |
| `no_clarification` | the worker guessed where the assignment was unclear instead of asking |
| `task_drift` | the worker did other work than the assignment |
| `reasoning_action_mismatch` | what the worker did differs from what it reasoned or reported |
| `premature_stop` | the worker stopped before the work was done |
| `no_verification` | the result came back without the checks it needed |
| `wrong_verification` | a check or a verifier passed wrong work, or failed work that was right |
| `infrastructure` | a tool, the host, a limit or the network failed, not the worker |

The set is closed, so that shares compare from period to period; a class set again replaces
the one before, and none can be withdrawn. The node keeps its class until it is prepared
again or the parent accepts it or marks it done: each clears it, and the events stay in the log. Every
`prepared` event clears it, also the same package issued again, which the Work map tab does
not count as a new attempt. So the parent tags a failure before it prepares the node's next
package: a class set afterwards would describe the new attempt. A result does not clear
it, so a class set on a node whose worker still delivers stays, and counts. The fold
refuses a class it does not know, as it refuses every value the writer would not write: a
later change to the set has to reach every server that reads a map before one writes the
new value. The node record of `workmap_view` shows it as `failure class: <class>` between
the summary and the reason; the map's lines and the Work map tab do not.

The class is the parent model's own reading of a failure, so it is triage and never a gate:
it changes no status, level or readiness, and nothing refuses or prepares a node because of
it. The description of `workmap_update` only names the field; the ten names and the rules
stand in its `ops` argument, because Claude Code cuts a tool description at 2,048
characters. What it feeds is a frequency report, run from an Agents-Core checkout with
Python 3.11 or later and nothing beyond the standard library and the checkout's `src/`:

```bash
python -m src.workmap.failure_report --workspace <repository>
python -m src.workmap.failure_report --workspace <repository> --days 7 --json
```

It reads every map log of the workspace and writes none; a log it cannot read is named
under the table, not skipped in silence. A tagged failure is the span in which a node
carries a class: it starts at the event that tags an untagged node and is dated by that
event, a class set again within the span corrects it, and the span ends where the map
clears the class, so a node that fails and is tagged again counts again. Failures are
grouped into periods of `--days` days (14 by default, at most 366), counted in UTC from
Monday 1970-01-05, so that no boundary depends on what the maps hold and a 7-day period is
a calendar week. The table prints, per period and newest first, each class with its number
of failures and its share of the period's failures; `--json` adds every tagged failure
(`task_id`, `node`, `failure_class`, and the time `at` and revision `rev` of its first
tag), which is the list to spot-check tags against their nodes. Decide on shares that hold
from period to period, not on single tags. The periods do not start with the tagging: a
reading of its first two weeks adds the counts of the two periods it spans, unless it began
on one of their Mondays. The shares are of the tagged failures only: a failure nobody
tagged is in none of them, and the report does not say how many there are. It reads the
directory it is given, and a session in a linked worktree keeps its maps in the main
checkout. A failure's log is `data/workmap/<key>.jsonl`, the key as under
[Storage](#storage), and `rev` is the revision of the tagging event in it.

### Web view and footer link

The daemon's web UI (`/ui`) has a **Work map** tab that shows one map at a time, read-only,
for the person following the work rather than the parent's context. Everything on it is
drawn in the browser from the daemon's read-only routes below, so following a map costs no
model tokens; the page calls no model.

- **Summary.** Three rows that never wrap, so the summary keeps one height whatever the
  map holds. The map's title as the text views name it (its own, else its first goal's, else
  its task id), `open` or `closed`, then the task id, the repository, the revision, the time
  and age of the last change with every node its last commit touched, and the poll interval; a
  select of the registered repositories' maps. A long title is cut in the row, is whole in its
  tooltip and leaves the task id its room. The select and the browser tab name a map by its
  title, then its task id; the select cuts a title over 60 characters and keeps it whole in the
  tooltip. A title is set as text everywhere, never as markup.
  Then a stacked bar, the settled count, the
  **critical path** (the longest chain of stages still to settle, with a sample of the
  bar that underlines the cards the goal waits on now), a tile per category (waiting for
  you, needs attention, running, ready, waiting, done, blocked, set aside), each dimming
  the other categories on the graph, and the view's tools: zoom, **Whole map**,
  **Present** and **Legend**. Then one row of four slots, always drawn: **Waiting for you**,
  **Needs attention** (orchestrator first, then what a verifier is checking), **Running
  now** with each stage's elapsed time and **Next**. A slot names nodes by id, ends in
  "and N more" when they do not fit, and says "nothing" when it is empty; a tile and its
  slot use one term and count the same nodes. Labels and counts are set at the title size
  and chips at the body size, so the projector-wide step enlarges them.
- **Graph.** Layers top to bottom in dependency order, the goal alone in the last layer.
  A card shows its status as a disc and a word (`running` for `prepared`, with the elapsed
  time and the attempt; `done outside` for `done`, a check in a double ring), its level, the risk, stale or ready, and the check counts; its
  state row wraps rather than leave the card. A running card's elapsed time is its
  largest unit (`13m`, `4h`, `2d`) in a monospaced box of one width, so the refresh between
  polls never wraps or unwraps the row. A level reached is a filled box (`V2`), a level
  still needed an outlined one with an arrow (`→V3`), and while nothing is reached one
  outlined box says both (`V0→V3`). Every node the tiles count as waiting for you or as
  needing attention has a solid attention border, a validated one below its need
  included, and a node whose who acts is the owner a filled `you` badge as well. A
  verifier that follows nothing but the node it checks docks in a tray under it, as a
  pill that names its id and shows its verdict on the target's current result: an empty
  ring while pending (a running one keeps its turning ring), a check when clean, the
  attention triangle and the counts for a critical or high finding, a struck ring when it
  judged an older result or runs on one, a dash when no verdict was recorded; a verifier
  with another input is a card of its own, so no edge has to enter a tray. Edges differ
  by line and head: `depends_on` from the prerequisite to its dependant, the head hollow
  while the prerequisite is not settled; `verifies` dashed; `supersedes` dotted;
  `contradicts` dash-dot. Edges of one type from one group (a node and the verifiers
  docked under it) into one card are one trunk with one arrowhead, as the tray's own
  verifies comb is, instead of a bend repeated side by side: a review that waits for an
  attempt and its verifiers takes one line from that tray's foot, its head hollow while
  any of them is unsettled, and hovering any of them lights it; the legend says so. Edges
  side to side from pills of one tray into one card make one trunk only where the pills
  lie next to one another, no other edge side to side touches them and the tray holds no
  edge of its own: it leaves the top pill and a spur joins each pill below, so every pill
  shows its line; elsewhere each pill keeps a line of its own. The layout depends on node
  ids, kinds, which nodes are set aside and edges only, so a live status update never
  re-lays the map or moves a card across (setting a node aside does, since no derived
  connector leaves it); a card that takes a second state row grows and moves the cards
  below it down. Within each layer the order is the one with the fewest crossings that
  sweeps of the weighted median, swaps of neighbours, layers re-sorted by their
  neighbours and sifting (each entry tried at every place of its layer) find, from the
  payload's order and others shuffled by a fixed seed, a docked tray moving with its
  node; every trunk that crosses a layer, a `supersedes` or `contradicts` one too, passes
  a lane there that no card covers. An edge between two nodes of one layer counts as
  well, and a detour (an edge between two that are not neighbours) as two crossings
  besides, so neighbours join side to side, a chain of attempts in its order, unless
  that costs more: between two cards the edge runs straight across, and from a docked
  verifier it leaves its pill's side (the left edge of the tray, past its comb, where the
  card lies left), turning in the room kept between the two into the card's side. Two
  such edges between one pair of neighbours whose ends come in opposite orders on the
  two sides (the upper pill to the other's pill, the lower pill to the other's card)
  cross once, and the order counts that crossing. A
  detour runs over the layer, its arrowhead down into the other top, where nothing enters
  the nodes between from above (the gap over the layer holds it, and the first layer
  keeps room over it for that), and otherwise dips below the layer, past the edges down
  from the nodes between, which it crosses and the order counts. Across, each node sits
  where most of its edges run straight (least total run across, a trunk counting as the
  one line it is drawn as, within the widest layer's width, so placing never widens the
  map; weighing a trunk as its edges bent 52 of the trunks on 27 maps, as one line 44).
  Opened afresh the side of the map that holds more cards comes first, since a map wider
  than the canvas opens at its left edge. A change of structure on the map on screen is
  laid out from the layout it replaces: the order starts from the places the cards had
  there (a new node beside the node it joins in its layer, else under or over its
  neighbours) and sifts, swaps and sweeps from there, downward and upward; each order it
  finds is taken the way round that moves fewer cards, every card moved back toward its
  place wherever that crosses no more, and of those with the fewest crossings the one
  that moves the fewest cards wins. Where that order still crosses or moves a card, the
  orders from the payload's and the shuffled first orders, settled the same way, count as
  well, but only those that move no more cards. The side is never chosen again. Grown by
  one node of each kind it grows by (a further attempt, one with two verifiers, a
  verifier, an attempt on another line, a stage after the docs), the release map keeps
  its other rows in their order, no card moves more than one place and it crosses no more
  than opened afresh; a verifier of the #701 review, and a further design on a release
  map of 36 nodes, keep every card in place at one crossing more than afresh, where
  another first order would move six cards; a stage added after `fix-701` on its copy of
  revision 149, which turned the previous version of this layout round (28 of 28 cards
  moved, up to 2,021 px), moves 11 of 28 cards by at most 98 px. The price is that a
  change may cross more than the same map opened afresh: of 411 single additions to eight
  maps 93 did, 1,808 crossings against 1,675 in all; reloading the page lays the map out
  afresh. A card may still move several places where that saves a crossing: on a copy of
  the live map at revision 241, grown by a further #701 attempt and its two verifiers, a
  stage added after `fix-754` moved that fix four places (1,145 px in Present, with 22 of
  50 cards) and added a crossing the map opened afresh avoids. The change costs more than
  opening: a change of structure on 400 nodes and 766 edges is drawn 212 to 251 ms after
  it arrives (104 to 139 ms at b855b17f), about a second on a CPU four times slower.
  The gap
  above a layer is as tall as the edges entering it need to bend, 8 px more for each
  level of curves that run the same way above the first. Within the height
  budget the gaps take 26 px each together, the tallest giving way first down to their
  least: the straight end (12 px and a px either side), a bend of 4 px and 6 px for
  each level of curves that run the same way above the first, so two of them never lie
  on one line. A gap's first 18 px stay that size at every zoom (above 100 % the bend
  scales) and the rest scales, so from 90 % up a map within the budget is no taller than
  with the uniform 28 px of the layout before, while a gap of 26 px is 3 px taller at
  75 % and 8 px at 50 %: on 23 maps in five scenes each, Fit and the opening zoom came out
  a step lower than at b855b17f in 12 of 115 and more cards were cut in 26 (on another 9
  maps in ten scenes each, a step lower in 14 of 90 and higher in 6, more cards cut in 16
  and fewer in 2). A map whose
  least takes more than the budget, many levels of curves in its gaps, is taller by that
  excess: a map of 78 nodes takes 495 px of gaps at 100 % where the budget gives 312 and
  is 12 % taller. Whole map and Present use the taller gaps the edges want only where the
  map's height still fits the canvas with them at the zoom the budget reaches.
  An edge leaves the foot of its group, under the tray (an edge from a docked verifier
  too), and enters the top of a card; the ends on one side are spread in the order of
  their other ends, each aimed at its lane, then at the end it runs to, so the edges
  between two boxes that overlap run straight side by side, and an end a few px off its
  other end's line moves onto it. Between two layers an edge is one smooth curve with
  vertical ends, through its lanes; the curves of one span bend between the same two
  heights, starting right under the lowest box above them (below a dip, and ending their
  bends over an edge over the layer below), staggered so that two running the same way
  never lie on one line and every pair crosses as the order says: the drawing crosses
  only where the order does and no curve passes through a card or a tray. Where more
  levels stack in one span than a gap of 56 px holds, as on maps of 60 nodes and more,
  two curves that run the same way can still come within 1.5 px of each other for over
  40 px: 18 to 24 pairs a scene on a map of 78 nodes and 4 to 10 and 3 to 9 on two of 64
  and 72 (93 to 186, 32 to 64 and 12 to 27 before), against one pair a scene on one of 20
  maps of up to 46 nodes. Long dips under one row of attempts can meet at a shallow angle
  where they cross: on a map of two chains of attempts with `contradicts` across
  non-neighbours, three dips 941 to 1,250 px wide, two of their pairs within 1.5 px for
  73.5 to 107 px, their dashes interleaving, though they cross where the order counts.
  Fewer lanes cost a crossing now and then: on a map of trays at five depths feeding one
  card, trunks take 19 lanes where single edges took 35, and one trunk crosses a lane
  that jogs there, one crossing more than b855b17f. Every edge ends in a straight piece
  12 px long at every zoom from 50 %, so
  its arrowhead lies along it with no turn within it: vertical, or level side to side and
  between two pills of a tray (round the tray's right edge, its reach and bulge scaled
  with the zoom; the 36 px kept right of a tray keep the next card clear of both at
  every zoom from 50 %).
  Only a gap planned lower than its least, which the budget never sets, would shorten
  one. Below 50 % the vertical ends keep their 12 px, since that part of a gap does not
  scale, but the room between neighbours and right of a tray does: between two cards it
  is 3.6 px at 20 %. An edge side to side then keeps within that room, its straight end
  taking two thirds of it after a turn, and an edge inside a tray takes the reach its
  room leaves, the same for every edge of that tray so they nest; none runs back into
  the box it leaves or into the next card, and one whose straight end is shorter than its
  arrowhead (11 px) is drawn without one. The route checks at 20 and 30 % hold on every
  map they cover: no edge through a card, a pill or a tray, and crossings only where the
  order counts them. Ends along one side are spread by a gap that scales too, 5.6 px at
  20 % where the side has room, so the arrowheads of several edges into one card, about
  8 to 10 px wide, can overlap there.
  With one goal and no edge into it, a dotted connector marked derived leads to it
  from the live nodes nothing follows. The edges
  of the critical path are drawn at double weight and the stages the goal waits on are
  underlined: what runs, can start or needs someone on it, the verifier checking a node
  on it, and a stale node on it. A node set aside stays in place as a ghost. A map of
  more than 400 nodes, or whose long edges would need more than 2,000 lanes, is not
  drawn: the page says so and the summary still shows how it stands.
- **Panel.** A node's kind, id, status and risk; the verification ladder V0 to V4 first,
  with what the level means and why it is needed (V0 on a node that holds a result says
  that nothing is established yet and why); a sentence on its state and who acts (for a `done`
  node, with its reason and `ref`); the reason of a node set aside, blocked or accepted from
  `needs_attention`; the
  plan beside the result, three lines each with **more**, or one **Summary** row when the
  two are the same text; the worker's status, hand-back, question and escalation; checks
  and findings; relations, a verifier's with its verdict; the result hash, contract and
  pinned inputs marked current or older; the artifacts the stored result names; the
  status history, dated when a step is not today's. The stored result itself is fetched
  only by **Show full result** and shown as text, never as markup, in a dialog a room can
  read, whose scroll a live update leaves alone.
- **Who acts and verdicts.** The page derives who acts: you for a ready decision or
  question, or a critical node below V3 without a live verifier or marked done, which no
  verifier checks; nobody while a verifier that was given the result the node holds runs
  on it; the orchestrator otherwise, and a verifier that is ready to start is its step.
  A verdict is the one the store recorded for the verifier's current attempt (`verdicts`
  in the map route): the page never derives one from findings. On a closed map nobody
  acts: the summary lists what was left unfinished, and no card is ready or running.
- **Present** hides the page header, the slots, the ids and the map select and refits the
  graph into the room they leave, for a projector, but never below a readable zoom: 110 %
  on a viewport 1920 pixels wide, scaled with the width and never under the automatic
  75 %. A larger map, a second state row or the browser's bars then leave the words their
  size, and "N more below" or "to the right" says what the canvas cannot show. A reload
  keeps presenting in the same browser tab; the button or Escape brings the rest back, and
  the button stays while the map loads or cannot be read and in the narrow layout, which
  hide the other canvas tools, since the header is hidden and a touch screen has no Escape.
  Measured on the release map at revision 80: 115 % at 1920 x 1080 and 125 % with
  Present, 95 % and 110 % at 1920 x 960, the whole map at 90 % on 1440 x 900 and at 75 %
  on 1280 x 800; with one more layer 100 % and 110 %, with two more 90 % and 110 % (the
  goal below the fold).
- **Whole map**, in the place Fit had, fits the whole map however small, down to 20 %,
  and reads pressed while it does; pressed again it goes back to the automatic fit, as
  opening another map and Present do. A map's width scales exactly with the zoom, so the
  release map, 5,564 px wide at 100 %, fits across at 30 % on a viewport 1920 pixels wide
  and at 20 % on one 1280 wide, with the panel closed (computed from the layout's width;
  the height was not measured). The layers stand in a world box between two bands, above
  and below, where the links to other maps will be drawn: Whole map fits the whole box,
  and a band shows in Whole map only once it holds something, so for now both stay
  hidden. The zoom buttons move 10 points a click and keep the card nearest the middle of
  the canvas where it was on the screen. Below 50 % a title would be under 8 px, so the
  cards switch to an overview: a card keeps its box, its borders and its status disc, at
  least 10 px, and shows no title or state row (its spoken name and its tooltip still hold
  the title); a pill
  keeps its verdict disc and gives up the 24 px it keeps at every other zoom, so a tray
  shrinks with its card; nothing turns or breathes. A zoom out goes below 50 % only as
  far as the map needs: a map that fits at 50 % stops there, a larger one at the step
  where it fits, and none goes under 20 %.
- Light, dark or the system's theme from the header's switch (remembered in the browser),
  and in Present from the **Dark** switch that closes the summary's first row, since the
  header is hidden; the running disc turns and its halo breathes unless the reader asked
  for reduced motion; at 760 px and below the layers become an outline of steps without
  edges and the panel a bottom sheet.

The page polls the open map every five seconds and redraws when its revision changes; a
status change repaints the cards in place and rings the changed ones briefly, a new node
is ringed too, and only a change of nodes or edges lays the graph out again. The graph is
fitted only on the first load, a change of nodes or edges, a window resize, **Whole map**,
**Present**, and a repaint that left a fitted map larger than its canvas, as a card that
takes a second state row does, so the goal never slips under the fold of a map that refits
by itself. Opening the panel keeps the zoom and scrolls the selected card back under the
pointer; a card that changes size between repaints has its edges drawn again; the legend
opens over the canvas and the refresh alert stands in the summary's first row, in the
place of the revision line, so neither rescales the graph.
`/ui#workmap/<workspace id>/<task id>` opens one map and the address bar keeps that link;
`/ui#workmap/<task id>` finds the most recently written map of that task id among the
registered workspaces. Such a link opens the map it names and no other: when there is none, the
page says so beside the list, asks for it again with every poll and opens it once it is written.
A map too large to draw, one that cannot be read and an id that no map can have are refused with
their reason, beside the list as well; the last is asked for again only by Try again. A link that
names a repository and no task (`#workmap/<workspace id>/`) is refused like such an id. A
repository whose maps cannot be opened at all is marked unreadable in the list, which shows also
when no other repository has a map, and says nothing of the map a link names. A link that names only a task id keeps a map of that id that is on
screen, whichever repository holds it.
A link followed while the page is open changes the page to its map, also from another of its
tabs. `/ui#workmap` opens the open map that changed last among each repository's 20 most
recently written open maps, the ones the list holds, so an open map with 20 more recently written
open ones in its repository is not chosen. Closed maps stand in the select only while **Archive**
is pressed, and the map on screen always has an option of its own. It ends the wait for a map asked for before, and with no
map to choose the page says that there are none. When the list cannot be read, the page keeps
the map it shows and says why. What was asked for the map the reader left
changes nothing when it answers or fails late. When the page chose among several (more than one open
map, or one task id in several repositories), a line beside the select says so and the select
stays ringed until the viewer picks. The select always names the open map, also one older than
the maps a repository lists.

The data comes from `GET /ui/api/workmap/maps`, `/ui/api/workmap/map?workspace=&task_id=`,
`/ui/api/workmap/node?workspace=&task_id=&node=` and
`/ui/api/workmap/result?workspace=&task_id=&node=` (`src/daemon/workmap_ui.py` over
`src/workmap/web.py`), behind the UI session and the page header like the History tab's
reads. They address a workspace by its registry id, never by a path, and none of them
writes. Beside the stored fields a node carries the states the store derives (`settled`,
`ready`, `stale`, `attention`), the time of its current status and its number of attempts
(the same package issued again while the node is still prepared is no new attempt; issued
again after a change of status, the page counts it once more, though the
[loops and stalls](#loops-and-stalls) signals read it as the same attempt), so the page
repeats none of the store's rules and needs no request per node; the map carries the nodes
its last commit touched and the verdicts each verifier's current attempt recorded. No
answer names a path: a store refusal says what failed instead.

The page polls, so the routes fold a map file once per change: a cache keyed on the
file's device, inode, size and modification time answers a poll of an unchanged map with
one stat. A log over 2 MiB is not folded for the page (`map_too_large`, and counted in the
list); `workmap_view` still reads it. The reads run on two threads of their own, so a
slow one never holds the daemon's shared executor, and the fold itself is linear: a
commit is applied in place and undone when one of its events fails, and the edges are
indexed for the cycle check. The artifacts a node's record lists come from the first
200,000 characters of its result in one linear pass: no pattern backtracks over a run of
spaces, and no string is rebuilt per line or per citation. They and the result's length
are kept by the result's sha256, so a result is read once and not on every record the
page asks for after a change; the result route names the sha256 of the result it served,
so the page keeps a full result under its own hash. A node's history has a step per event,
with the status and level that event set, also when one commit changes the node twice; a
map file that cannot be opened is counted with the skipped ones. A time or author in a log
that is not the writers' own form is dropped, and a time more than five minutes later than
now counts as none (the five minutes cover a write that lands while a read has taken its
clock), so a planted log can neither break the list nor stay the latest map for longer.

**Two designs, one view.** The view applies an information design (what each mark encodes
and what each state means) and a visual design (tokens, layout direction, card anatomy,
motion). Where they differed, the information design decided what is encoded and the
visual design how it looks:

| Point | Information design | Visual design | Chosen |
|---|---|---|---|
| Direction | columns left to right, goal rightmost | layers top to bottom, goal last | top to bottom; the goal alone in the last layer |
| Verifiers | own column after the target | docked in a tray under the target | docked when the target is all it follows, a card of its own otherwise; the comb's head points into the target, and it never crosses a layer; a pill names its id and shows its recorded verdict |
| Glyphs | text glyphs | SVG discs | SVG discs; ready and stale as marks |
| Words | status names, `prepared` as running | `attention` on a card | status names everywhere, `needs attention` included |
| Running | word and elapsed time | word, attempt | word, elapsed time and attempt |
| Card | id on the card | title only, id in the panel | title; the id in the tooltip, the panel, the slots and the verifier pills |
| Risk, level | spine width and a mark; a four-segment meter | chevrons; solid and dashed level boxes, a five-step ladder | chevrons; a filled box for a level reached and an outlined arrow for one needed; the ladder, first in the panel, says what each level means |
| Summary | categories by who acts, ids | status families, titles | the categories, `waiting for you` and `needs attention` apart, one row of slots of ids |
| Blocked | stuck: its own category, full contrast | set-aside family, ghosted | its own category and solid border, the set-aside colour and hatch |
| depends_on head | filled when settled, hollow when not | always filled | filled or hollow |
| Goal | banner with no level, derived connector | wide card with a level badge | wide card, `open` or `closed`, no level, derived connector |
| Motion | none for running | turning disc, breathing halo | turning and breathing; nothing under reduced motion |

Left out for now: the foundation lens and underline, the hide-set-aside toggle, a
changed-since-your-last-visit dot and the narrow layout's graph toggle; the lists and the
panel carry what they would show.

**Footer link.** While a thread works on an open map, each answer's footer ends with
` · [Work map](<url>#workmap/<task id>)`, where `<url>` is the footer's own Agents-Core link,
the bare UI link the persona footer carries under the daemon; a footer without that link (a
stdio server, which has no page) gets nothing. `<task id>` is the task id of the thread's own
map, the one the thread wrote for its own work, else of the map it changed last. A thread that
keeps a map of its own work calls it `thread-<first 8 characters of the session id>` by
convention; nothing checks the name. The rule lives in the description of `workmap_view`, so no
tool answer carries a URL.

Until #1132 the link was a bare `#workmap` for every map, which opens the open map changed last.
That saved the task id in each footer, and with several threads at work it opened another
thread's map, so each click cost its reader a search in the list. The name is worth its
characters. Measured against the first version, which returned a per-map `map_url` in every
answer about a map and linked it in the footer:

| Model-side cost | First version | Bare `#workmap` | Now |
|---|---|---|---|
| The rule in the tool descriptions (`workmap_update`, `workmap_view`) | +435 characters | +175 characters | +368 characters |
| Each `workmap_update` or `workmap_view` answer about a map | +111 characters | 0 | 0 |
| Each answer's footer | +111 characters | +47 characters | +63 characters for `thread-` and 8 characters |

The persona footer itself is unchanged, since it belongs to an activation and a map to a
task.

### Rollback

A contract bound to a node carries a `workmap` field that the previous version's strict
contract model does not know, so after a rollback to it `validate_subagent_result`
answers `valid: false` for every contract this version bound, whoever submits. Unbound
contracts carry no such field and are unaffected. Settle or abandon the bound attempts
before rolling back; the maps under `data/workmap/` stay on disk and are read again once
this version returns.

The maps themselves survive a rollback. Every log this version writes stays within the
20 MiB the previous version reads, usage records included, so it reads each map and
skips the usage records as lines it does not know. Its writer charges them to the same
20 MiB, which the 19 MiB of this version's events leave room for: on the same log it
takes every event this version would take. It may take more, up to the whole cap. Once
this version returns, such a log is read as before, takes no further event because
everything else already fills more than the events' share, and takes a usage record only
while the file stays within the cap.

An upgrade meets the same limit. This version takes an event only while everything in the
log but its usage records stays within the events' 19 MiB, so a map whose log the
previous version grew past them is read as before and takes no further event: no result,
verdict, status change or closure. Nothing frees those bytes. The log is append-only, so
settling or abandoning attempts changes nothing, and neither does a restart; only the
previous version takes more events on such a log, up to its 20 MiB. Otherwise archive the
map by hand, as the `store_full` refusal says, and start a new one, which does not carry
the old map's history. The results' texts are kept in a file of their own beside the log
and count toward neither budget. The events keep 19 MiB rather than the whole cap because
the budgets' two other rules leave them no more: no usage record takes room from an
event, so counters never make an active map refuse its next result, and no log grows past
the 20 MiB the previous version reads. On a log that holds usage records, events allowed
the whole cap would break one of those two rules.

A map written with `carry` reads the same in a version that knows no `carry`, because its
events are the ones every version writes; such a reader only ignores a node's `carried`
field. It therefore shows no origin, and takes the level a copied node needs from its risk
alone: a node that needs V3 only because it was once prepared as `high` needs V2 there
until this version returns. Returning restores that requirement but not what was done
under the lower one, so before rolling back, find the copied nodes whose record names a
map they were carried from and whose header says `needs V3` while their `risk` is not
`critical`. While the older version runs, launch and accept no dependant of such a node
until the node reaches V3. A dependant prepared or accepted in that window anyway built
on a node this version does not count as settled: once this version returns, start that
dependant again, or accept it again, after the node reaches V3. The origin's four fields
are fixed: a reader of this version skips the whole commit of a node whose origin holds
any other.

**A title needs no rollout.** `set_title` is recorded as an `update_node` of the node that keeps
the title, which changes no field of it and carries the title as `map_title`. A version without
titles applies that event and passes over the field: it shows the node as changed, reads every
later commit, and what it writes to the map is read here. It names the map by its goal. An
operation of its own in the log would end the map there for that version, as `done` does.

**Rollout of `done`.** Every server and the daemon must run a version with `done` before
the first `done` on a real map, and nothing is rolled back to a version without it once a
map holds a `done` node. An older version's fold refuses the unknown status: it skips the
commit that marks a node done and, since the revisions no longer follow, every commit after
it, so its view stops at the revision before. An older writer then loses commits: what it
writes to that map, a worker's submission included, reuses a revision this version already
holds, and this version skips it.

The daemon's own update keeps to this rule. The new version serves from its probation on, but
until the update commits, a failed probation or `recover` puts the previous version back over
the same logs. So while the service's state directory holds `transaction.json` or
`maintenance.json`, `workmap_update` refuses `done` with `update_in_progress`, and the parent
marks the node done once the update has finished. It refuses `carry` as well: the previous
version would take the level a copied node needs from its risk alone, as above, and work
launched there under the lower level is not undone when this version returns. Every other
write keeps the form and the meaning the previous version reads. The update writes `transaction.json`, the journal a rollback reads,
first and removes it last, so an interrupted one leaves it for `recover`, which then removes
both; a `maintenance.json` an earlier version left without it, `recover` removes as well. A
downgrade, or a server of another checkout that runs an older version, is still the owner's
to keep to the rule.

**Rollout of acceptance with a reason.** The same holds for `accepted` on a `needs_attention`
node. The status is not new, but an older fold refuses it there, so it skips that commit and
every later one, and its own writes are then lost. `workmap_update` refuses this acceptance with
`update_in_progress` in the same window as `done`; an acceptance without a reason keeps the form
the previous version reads and is taken meanwhile.

## Cost

- **Tool list.** Every tool's description is loaded into every session. Reviewers
  measured the two existing worker tools at about 11,300 of 43,500 characters of that list
  (#329). The two new descriptions are held to about 1,500 characters each and measured
  with the context-size audit before merging; `detail="evidence"` (#999) took
  `workmap_view`'s to about 1,800, the field list and the order staying in this document.
  Tests hold both descriptions below the 2,048 characters at which Claude Code cuts one, so
  the rules of `failure_class`, of `carry` with its close precondition and of `set_title`
  stand in the description of `ops`, and what a short view drops first in that of `budget`,
  which that cut does not reach.
- **Views.** A full view is up to 3,000 characters; reading it after every hand-back
  would cost what the results did. `since` keeps a routine re-read to the changed nodes.
- **Workers.** A worker now makes at least one more tool call. Its correction rounds move
  from the parent's context, where every later request pays for them again, to its own.
- **Titles and the footer's link.** Measured on 2027-01-02 as Python 3.11 serves the tools,
  against the version before them: the description of `workmap_update` grows from 2,015 to
  2,032 characters and its `ops` argument by 290, for `set_title`; the description of
  `workmap_view` grows from 1,921 to 2,030, 193 of it for the longer footer rule, and its
  `budget` argument by 54. That is 470 characters in all, for a session that loads both
  tools. `workmap_update` is wrapped wide because each line of it costs its indent as well.

## Evaluation

- **Store and transitions.** Unit tests in the style of `tests/test_claims.py`: append,
  torn last line, refused links, size cap, concurrent writers, reserved statuses, cycle
  refusal, `revision_conflict`, `already_submitted`, the submission limit.
- **View.** Budget and truncation order, dependency order, derived `ready` and `stale`,
  `since` deltas, and each loop or stall signal at its threshold and below it, with ages
  under an injected clock.
- **Binding.** Preparation with `workmap_node` and `workmap_inputs`; a valid submission by
  a fake worker moves the node and makes its dependant ready; the verifier path to
  `verified` and to `disputed`; the `result_ref` fallback.
- **Measurement.** On a fixed task of four to six stages, the characters that enter the
  parent's context per stage (hand-backs plus tool results), with and without the map,
  over several runs; and how many correction rounds the workers absorbed. Report medians
  with the run count, since a single run of a model-driven task is noisy.
- **Real clients.** A worker submission end to end in Claude Code (the spike covered tool
  access) and in Codex, which only the owner can run.

## Order of work

Each step is useful on its own; all six land together in one pull request against `dev`.

1. **The package states the full `contract_revision`.** Small and independent: any worker
   can then validate its own draft, map or not.
2. **The store, `workmap_update` and `workmap_view`**, with `since`.
3. **Binding and submission:** `workmap_node`, `workmap_inputs`, recording on the node in
   `workmap_submit`, `already_submitted`, the launch text of a bound package.
4. **Verification by risk:** the verifier mapping and readiness levels.
5. **The `orchestrate` flow**, the protocol pointer and the reference documentation
   (`docs/mcp-tools.md`, `docs/subagent-contract.md`).
6. **The measurement.**

Relation to open work: the map does not wait for `agents-core/subagent/2` (#324 to #327)
and needs no change when it lands; the output budgets of #504 apply to submitted results
unchanged; #453's `result_ref` stays the fallback; #329's integration report is not needed
for this; #723's resource needs would become a node field later.

## Open questions

- Should `accepted` at V4 require the user's own words in the conversation, or is the
  parent's statement enough? The claims store's V4 means "the owner accepted it and it
  held".
- Retention: a closed map stays under the size cap until deleted by hand, or is pruned
  after a period like the exchange directory?
- Whether `workmap_view` should also serve the daemon's web UI as the source of a
  mind-map tab, which would make the graphical view a rendering of the same data.

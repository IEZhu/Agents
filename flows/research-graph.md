---
persona:
  agent: deep_researcher
---
# Run a research investigation with a domain graph and work map

Use this flow for multi-hop research, hypothesis mapping or domain analysis where bots
need a persistent subject-matter graph (entities, mechanisms, hypotheses, evidence,
contradictions and open gaps, with cycles allowed) alongside one or more execution
[work maps](orchestrate.md). Full worker reports stay on the server; the parent steers
from the work map and the domain graph's budgeted views.

## Inputs

- The research question, scope and constraints.
- A long-lived `graph_id` for the subject graph (reused across waves and sessions).
- A unique `task_id` for the current execution wave's work map.
- Optional `project_dir` (e.g. `studies/<topic>` or `.`) when both graphs should be stored
  in a relevant project folder (`<project_dir>/.graphs/{domain,workmap}/`) and synced with
  Git instead of local gitignored `data/`.
- Optional schema preset (`research` default, `causal`, `argument` or `architecture`)
  plus any custom domain node/edge types (at most 12 active of each).

## Procedure

1. **Load or initialize the domain graph.** Call `graph_view(graph_id)` first. If the
   graph does not exist yet, initialize it with `graph_update(graph_id, expected_revision=0,
   project_dir=..., ops=[{"op": "init", "title": ..., "preset": "research", ...}])`,
   declaring any extra domain `node_types` and `edge_types` upfront (or later with
   `define_node_type` / `define_edge_type`). Never invent ad-hoc type names on writes: the
   server enforces the graph's declared schema.
2. **Seed the subject and open a work-map wave.** Add known starting entities, baseline
   hypotheses and open gaps at `V0`/`V1` in one batched `graph_update` call (up to 50 ops).
   Open a work map for the current wave with `workmap_update(task_id, expected_revision=0,
   project_dir=..., ...)` (passing the same `project_dir` so both graphs live together under
   `<project_dir>/.graphs/` and sync via Git, while raw `*.results.jsonl` stay gitignored by
   default) following [orchestrate.md](orchestrate.md).
3. **Plan stages from the epistemic frontier.** Call `graph_view(graph_id, mode="frontier")`
   to inspect contradictions (`contested`), disputed or stale work-map/claim evidence
   (`evidence_disputed`, `evidence_stale`), high-degree unverified nodes (`unverified_hub`),
   unanswered gaps (`open_gap`) and active work (`active_work`). Add work-map stages
   targeting the highest-value frontier items; skip nodes already covered by `active_work`
   to avoid duplicate worker runs.
4. **Prepare workers with pinned graph slices (`graph_inputs`).** For each ready stage,
   call `get_subagent_context` with `task_id`, `workmap_node`, optional `workmap_inputs`,
   and `graph_inputs=["<graph_id>/<node_id>@<1..3>"]`. The server pins an epistemic
   Markdown neighborhood slice (marking `[V0]/[proposed]`, `!CONTESTED` and
   `!EVIDENCE_DISPUTED`) into the worker's artifact manifest and records an `investigates`
   link on the domain graph. Tell the worker to:
   - submit its full report with `workmap_submit(contract_revision=..., result=...)` as in
     [orchestrate.md](orchestrate.md), and
   - stage structured graph additions or challenges with `graph_update(graph_id=...,
     contract_revision="<64 hex>", proposal_summary=..., ops=[...])` instead of mutating
     canonical nodes directly.
5. **Review compact patches, not full prose.** After each worker's one-line hand-back,
   read `workmap_view(task_id, since=<rev>)` and `graph_view(graph_id, mode="proposals")`.
   Read `workmap_view(..., detail="result")` only for a stated reason. Check warnings on
   `V3`/`V4` canonical edits and potential duplicates:
   - promote sound patches with `accept_proposal` (which stamps `workmap:<task>/<node>@<sha>`
     and records a `produces` link);
   - reject faulty patches with `reject_proposal` and a reason;
   - fold duplicate entities with `merge_nodes(source, target)` so old IDs keep redirecting.
6. **Verify load-bearing nodes and attach durable claims.** Add a verifier stage in
   `workmap` (`verifies` edge) for `critical` work or `unverified_hub` hypotheses as
   [orchestrate.md](orchestrate.md) specifies. Record durable factual verdicts with
   `claim_record` and attach `claim_key` on the corresponding domain-graph node or edge so
   `graph_view` overlays live confidence, staleness and contradictions. Whenever a
   work-map stage turns `disputed` or `refuted`, run `graph_view(graph_id, mode="impact",
   focus=<node>)` to identify downstream hypotheses whose support weakened.
7. **Queue owner forks and close the wave.** When a branch in the domain graph requires
   human priority or judgment, queue it with `decision_update` and record `decision:<key>`
   on the relevant graph nodes. Repeat steps 3–6 until all stages in the current work map
   are settled or set aside, then `close` the work map while leaving the domain graph open
   for later waves and sessions.

## Validation and done criteria

- Every delegated worker ran from a prepared contract (`status: prepared`) with pinned
  `graph_inputs` where graph context was needed; worker graph mutations went through
  staged proposals (`contract_revision`), never direct unreviewed overwrites of `V3`/`V4`
  canonical nodes.
- All pending proposals for the wave were explicitly accepted or rejected, duplicate nodes
  were merged via `merge_nodes`, and durable load-bearing facts were recorded in
  `claim_record` and linked via `claim_key`.
- Final report is synthesized from `graph_view(mode="overview")`, `mode="frontier"` and
  `mode="links"`, states how many workers ran and what each verified, lists unresolved
  contradictions or open gaps, and points the owner to `/ui#graphs` and `/ui#workmap`
  (see [domain graphs](../docs/domain-graphs.md)).

# Domain graphs

Per-workspace, append-only subject-matter graphs that bots construct and evolve outside
the [work map](workmap-plan.md) while linking parts of them to work-map stages,
[validated claims](validated-claims.md) and pinned [shared artifacts](shared-artifacts.md).

A work map models a single task's execution DAG (`planned → prepared → validated →
verified → accepted`). A domain graph models the subject being researched or analyzed
(biological pathways, hypotheses, evidence, drugs, failure modes, system invariants): it
outlives individual tasks, allows cycles in `network` and `causal` topologies, and lets
each graph declare its own typed ontology that the server enforces on every write.

## Tools

| Tool | Purpose |
|---|---|
| `graph_update` | Initialize a graph schema, evolve node/edge types, batch up to 50 atomic graph operations, merge duplicate nodes with redirects, link work-map stages, stage worker proposals (`propose=true` or `contract_revision`), and accept or reject proposals |
| `graph_view` | Read budgeted projections (`list`, `overview`, `focus`, `frontier`, `impact`, `links`, `proposals`, `node`) with `query` filtering (`type=`, `state=`, `level=`, `flag=`, attr predicates, text) and live work-map and validated-claim status overlays |
| `get_subagent_context` (`graph_inputs`) | Pin 1–10 epistemic Markdown neighborhood slices (`<graph_id>/<node_id>[@<1..3>]`) as immutable artifacts for a worker; when combined with `workmap_node`, automatically records an `investigates` link on each targeted graph |

## Two-layer schema

Every domain graph combines a fixed epistemic core with a bot-declared ontology:

- **Fixed core (understood by the server and UI):** node `id`, `type`, `title` (≤120 chars),
  `summary` (≤300 chars), `aliases[]`, `attrs` (≤12 scalar fields), `refs[]`, `claim_key`,
  `state` (`proposed`, `open`, `supported`, `contested`, `refuted`, `superseded`, `archived`),
  and verification `level` (`V0`–`V4`).
- **Bot-declared ontology:** declared in `init` (either from a starter preset — `research`,
  `causal`, `argument`, `architecture` — or custom from scratch) and evolved explicitly via
  `define_node_type` and `define_edge_type`. Active types are capped at 12 node types and 12
  edge types so parallel sessions cannot drift into synonym sprawl. Every write is validated
  against the graph's own active schema.

Duplicate protection rejects colliding aliases (`duplicate_alias`) and same-type normalized
titles (`duplicate_node`, overridable with `allow_similar_title=true`). `merge_nodes` folds
a duplicate node into its canonical target, transferring aliases, attributes, references,
edges and work-map links while leaving a redirect so older IDs keep resolving.

## Staged proposals for delegated workers

Workers bound to a stored contract pass `contract_revision` to `graph_update` (or any caller
passes `propose=true`). The server validates the operations against the graph's schema on a
clone without mutating canonical nodes, stamps each added/updated node and edge with the
worker's verified `workmap:<task>/<node>[@<sha>]` provenance, flags edits touching `V3`/`V4`
canonical nodes, and appends a `pending` proposal. The parent inspects compact diffs with
`graph_view(graph_id, mode="proposals")` and promotes or rejects them atomically with
`accept_proposal` / `reject_proposal`.

## Cross-graph bridge and lazy overlay

Domain graphs and work maps remain independent append-only aggregates referenced by immutable
IDs (`workmap:<task>/<node>[@<sha>]`, `claim:<16hex>`, `artifact:...`, `decision:<key>`,
`graph:<id>/<node>`) and `link_workmap` records (`investigates`, `produces`, `verifies`,
`governs`). On every read, `src/graphs/bridge.py` overlays live state without cross-file
write transactions:

- `contested` — node marked contested, linked claim contested, or conflicting positive and
  negative incoming edges.
- `evidence_disputed` — a linked provenance work-map stage became `disputed`, `refuted` or
  `superseded`, or a linked claim is `refuted`.
- `evidence_stale` — a pinned work-map `@sha` no longer matches the stage's latest result,
  or a linked claim drifted to `stale`.
- `unverified_hub` — a live epistemic node with degree ≥2 still at `V0`/`V1`.
- `open_gap` — an unanswered `question`/`gap` or `risk` node.
- `active_work` — at least one open work-map stage currently targets the node.

`graph_view(graph_id, mode="frontier")` opens with a tally of every non-empty bucket and
balances budget across all buckets (so pending proposals and active work are never starved by
a long list of contradictions), while `query` narrows `overview` or `frontier` by free text
or `key=value` predicates (such as `axis=S3 state=contested`). `mode="impact"` traces
downstream nodes undermined if a `focus` node is refuted. For a step-by-step agent procedure
combining both graphs, see [flows/research-graph.md](../flows/research-graph.md).

## Storage, Git sync and web view

By default (no `.agents-graphs.json` and no `project_dir`), logs stay local and gitignored in
`<workspace>/data/graphs/<key>.jsonl` (where `<key>` is the first 16 hex chars of
`SHA-256(graph_id)`), sharing `src/safe_store.py` (0700/0600, symlink refusal, exclusive
locking, torn-line isolation, `.gitignore`, 20 MiB cap).

To store both domain graphs and work maps inside a project directory and sync them through
Git (managed by `src/graph_storage.py`):

- Pass `project_dir` (for example `project_dir="studies/cancer"` or `project_dir="."`) when
  creating a graph with `graph_update` or a work map with `workmap_update`, **or** add
  `<workspace>/.agents-graphs.json` with `{"version": 1, "git_tracked": true, "root_dir":
  ".graphs", "track_results": false, "directories": []}`.
- Both graph types live together under `<project_dir>/.graphs/{domain,workmap}/<slug>--<key>.jsonl`
  (or directly under `<project_dir>/{domain,workmap}/` when `project_dir` already ends with
  `.graphs` or `graphs`), keeping human-readable, collision-free filenames and normal `0755`/`0644`
  permissions.
- Each tracked bundle directory gets a one-time `.gitignore` (`*.results.jsonl` and `*.lock`,
  so raw worker result logs stay out of Git unless `"track_results": true`) and
  `.gitattributes` (`*.jsonl merge=union text eol=lf`).
- Every write stamps `base` (the revision before the commit) and a `batch` ID, so concurrent
  appends merged across branches or machines by Git `merge=union` fold monotonically without
  conflict markers while torn/incomplete writes are still rejected.
- `<workspace>/.agents-graphs.json` records discovered bundle `directories` so fresh clones,
  subsequent reads without `project_dir`, cross-graph bridges and the Web UI find every topic
  folder automatically. In linked worktrees, tracked `project_dir` / `.agents-graphs.json`
  writes target the active worktree checkout instead of dirtying the main checkout.

The daemon's web UI (`/ui#graphs`) serves read-only routes under `/ui/api/graphs/`
(`src/daemon/graphs_ui.py` over `src/graphs/web.py`), discovering both legacy and
Git-tracked graphs and reusing the Work map tab's `FoldCache`.
It groups nodes by type, state, level or shared domain attributes (wrapping tall bands into
sub-columns), supports live text search, frontier chips, 1-hop focus and an `Only matches`
toggle. Clicking a node shows linked work-map stages with links to `/ui#workmap/...`, and the
Work map node panel lists reverse links back to any domain graphs targeting that stage.

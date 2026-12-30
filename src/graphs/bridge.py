"""Cross-graph bridge between Domain Graphs, Work maps, Validated Claims and Subagents.

All cross-graph state (workmap dispute/staleness propagation, live claim confidence and
active work stages targeting a research node) is computed lazily at read time by following
immutable IDs. Neither store writes into the other.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Callable

from src.claims import store as claim_store
from src.claims.store import ClaimStore
from src.graphs.store import (DomainGraph, GraphError, GraphStore, parse_claim_ref, parse_workmap_ref)
from src.safe_store import StoreError
from src.workmap.store import UNSETTLING, WorkMap, WorkmapStore

ACTIVE_WORKMAP_STATUSES = ("planned", "prepared", "needs_attention")
EPISTEMIC_ROLES = ("hypothesis", "mechanism", "concept", "evidence", "intervention", "observation", "risk")
GAP_ROLES = ("question", "risk")
INACTIVE_STATES = ("refuted", "superseded", "archived")


@dataclass
class Overlay:
    """Read-time cross-graph enrichment over one ``DomainGraph``."""

    workmaps: dict[str, WorkMap | None] = field(default_factory=dict)
    node_workmap_links: dict[str, list[dict]] = field(default_factory=dict)
    edge_workmap_links: dict[tuple[str, str, str], list[dict]] = field(default_factory=dict)
    claims: dict[str, dict] = field(default_factory=dict)
    node_flags: dict[str, set[str]] = field(default_factory=dict)
    edge_flags: dict[tuple[str, str, str], set[str]] = field(default_factory=dict)

    def flags_for_node(self, node_id: str) -> set[str]:
        return self.node_flags.get(node_id, set())

    def flags_for_edge(self, key: tuple[str, str, str]) -> set[str]:
        return self.edge_flags.get(key, set())


def _collect_workmap_tasks(graph: DomainGraph) -> set[str]:
    tasks: set[str] = set()
    for link in graph.workmap_links:
        tasks.add(link["task_id"])
    for node in graph.nodes.values():
        for ref in node["refs"]:
            parsed = parse_workmap_ref(ref)
            if parsed:
                tasks.add(parsed[0])
    for edge in graph.edges.values():
        for ref in edge["refs"]:
            parsed = parse_workmap_ref(ref)
            if parsed:
                tasks.add(parsed[0])
    return tasks


def _item_claim_keys(item: dict) -> list[str]:
    """Every claim key attached to a node or edge via ``claim_key`` or ``claim:`` refs."""
    keys: list[str] = []
    ck = item.get("claim_key")
    if ck:
        keys.append(ck)
    for ref in item.get("refs") or ():
        parsed = parse_claim_ref(ref)
        if parsed and parsed not in keys:
            keys.append(parsed)
    return keys


def _collect_claim_keys(graph: DomainGraph) -> set[str]:
    keys: set[str] = set()
    for node in graph.nodes.values():
        keys.update(_item_claim_keys(node))
    for edge in graph.edges.values():
        keys.update(_item_claim_keys(edge))
    return keys


def _workmap_entry(workmap: WorkMap | None, task_id: str, w_node_id: str, relation: str,
                   ref_sha: str | None) -> dict:
    w_node = workmap.nodes.get(w_node_id) if workmap is not None else None
    if w_node is None:
        return {
            "task_id": task_id, "workmap_node": w_node_id, "relation": relation,
            "ref_sha": ref_sha, "status": "missing", "level": None, "title": None,
            "current_sha": None, "sha_stale": False, "disputed": False, "active": False,
            "map_closed": bool(workmap.closed) if workmap is not None else False,
        }
    status = w_node["status"]
    current_sha = (w_node.get("refs") or {}).get("result_sha256")
    sha_stale = bool(ref_sha and current_sha and not current_sha.startswith(ref_sha))
    disputed = status in UNSETTLING
    active = (not workmap.closed) and (status in ACTIVE_WORKMAP_STATUSES)
    return {
        "task_id": task_id, "workmap_node": w_node_id, "relation": relation,
        "ref_sha": ref_sha, "status": status, "level": w_node["level"], "title": w_node["title"],
        "current_sha": current_sha, "sha_stale": sha_stale, "disputed": disputed, "active": active,
        "map_closed": bool(workmap.closed),
    }


def workmap_loader_for_roots(primary: Path | str,
                             fallback: Path | str | None = None) -> Callable[[str], WorkMap | None]:
    """Load each work map from ``primary``, falling back to ``fallback`` when distinct."""
    p_path = Path(primary)
    f_path = Path(fallback) if fallback is not None else None
    stores = [WorkmapStore(p_path)]
    if f_path is not None and f_path != p_path:
        stores.append(WorkmapStore(f_path))

    def _load(tid: str) -> WorkMap | None:
        for store in stores:
            try:
                loaded = store.load(tid)
            except (StoreError, OSError):
                continue
            if loaded is not None:
                return loaded
        return None

    return _load


def build_overlay(graph: DomainGraph, root: Path | str, *,
                  claim_root: Path | str | None = None,
                  workmap_loader: Callable[[str], WorkMap | None] | None = None,
                  exclude_investigates: tuple[str, str] | None = None,
                  now: float | None = None) -> Overlay:
    """Resolve live work-map and validated-claim state for every reference in ``graph``."""
    overlay = Overlay()
    root_path = Path(root)
    claims_path = Path(claim_root) if claim_root is not None else root_path

    # 1. Load each referenced work map at most once.
    tasks = _collect_workmap_tasks(graph)
    if tasks:
        loader = workmap_loader_for_roots(root_path) if workmap_loader is None else workmap_loader
        for task_id in sorted(tasks):
            overlay.workmaps[task_id] = loader(task_id)

    # 2. Load referenced validated claims at most once.
    claim_keys = _collect_claim_keys(graph)
    if claim_keys:
        try:
            all_claims = ClaimStore(claims_path).claims()
            at = time.time() if now is None else now
            for key in claim_keys:
                claim = all_claims.get(key)
                if claim is not None:
                    assessment = claim.assess(at)
                    overlay.claims[key] = claim_store.view(claim, assessment)
        except (StoreError, OSError):
            pass

    # 3. Map workmap links onto Domain Graph nodes (from explicit link_workmap records + node refs).
    # Keep distinct pinned revisions so a stale pin is never masked by an unpinned or newer link;
    # collapse repeated unpinned links and same-revision prefix/full SHA duplicates.
    seen_node_links: dict[str, dict[tuple[str, str, str], list[tuple[str | None, int]]]] = {}

    def _add_node_link(nid: str, task_id: str, w_node_id: str, relation: str, ref_sha: str | None) -> None:
        key = (task_id, w_node_id, relation)
        entries = overlay.node_workmap_links.setdefault(nid, [])
        pins = seen_node_links.setdefault(nid, {}).setdefault(key, [])
        if ref_sha is None:
            if any(existing_sha is None for existing_sha, _ in pins):
                return
            entries.append(_workmap_entry(overlay.workmaps.get(task_id), task_id, w_node_id, relation, None))
            pins.append((None, len(entries) - 1))
            return
        for pos, (existing_sha, entry_idx) in enumerate(pins):
            if existing_sha is None:
                continue
            if existing_sha == ref_sha or existing_sha.startswith(ref_sha):
                return
            if ref_sha.startswith(existing_sha):
                entries[entry_idx] = _workmap_entry(overlay.workmaps.get(task_id), task_id, w_node_id, relation, ref_sha)
                pins[pos] = (ref_sha, entry_idx)
                return
        entries.append(_workmap_entry(overlay.workmaps.get(task_id), task_id, w_node_id, relation, ref_sha))
        pins.append((ref_sha, len(entries) - 1))

    for link in graph.workmap_links:
        if (exclude_investigates is not None and link["relation"] == "investigates"
                and (link["task_id"], link["workmap_node"]) == exclude_investigates):
            continue
        for raw_target in link["targets"]:
            nid = graph.resolve_id(raw_target)
            if nid in graph.nodes:
                _add_node_link(nid, link["task_id"], link["workmap_node"], link["relation"], link.get("sha256"))

    for nid, node in graph.nodes.items():
        for ref in node["refs"]:
            parsed = parse_workmap_ref(ref)
            if parsed:
                _add_node_link(nid, parsed[0], parsed[1], "produces", parsed[2])

    # 4. Map workmap refs onto edges and compute edge flags.
    for key, edge in graph.edges.items():
        eflags: set[str] = set()
        for ref in edge["refs"]:
            parsed = parse_workmap_ref(ref)
            if parsed:
                entry = _workmap_entry(overlay.workmaps.get(parsed[0]), parsed[0], parsed[1], "produces", parsed[2])
                overlay.edge_workmap_links.setdefault(key, []).append(entry)
                if entry["disputed"]:
                    eflags.add("evidence_disputed")
                if entry["sha_stale"]:
                    eflags.add("evidence_stale")
        for ck in _item_claim_keys(edge):
            if ck in overlay.claims:
                cstate = overlay.claims[ck]["state"]
                if cstate == "contested":
                    eflags.add("claim_contested")
                elif cstate == "stale":
                    eflags.add("evidence_stale")
                elif cstate == "refuted":
                    eflags.add("evidence_disputed")
        if eflags:
            overlay.edge_flags[key] = eflags

    # 5. Compute derived node flags (contested, evidence_disputed, evidence_stale, unverified_hub, open_gap, active_work).
    for nid, node in graph.nodes.items():
        flags: set[str] = set()
        if node["state"] == "contested":
            flags.add("contested")
        # Contradicting incoming polarities (e.g. both supports & refutes).
        inc = graph.incoming(nid)
        has_pos = False
        has_neg = False
        has_answer = False
        for edge in inc:
            if edge["state"] in INACTIVE_STATES:
                continue
            espec = graph.edge_types.get(edge["type"]) or {}
            pol = espec.get("polarity", "neutral")
            if pol == "positive":
                has_pos = True
            elif pol == "negative":
                has_neg = True
            if edge["type"] in ("answers", "mitigates") and edge["level"] != "V0":
                has_answer = True
        if has_pos and has_neg:
            flags.add("contested")

        # Workmap link propagation.
        wlinks = overlay.node_workmap_links.get(nid, ())
        for entry in wlinks:
            if entry["active"]:
                flags.add("active_work")
            if entry["relation"] in ("produces", "verifies"):
                if entry["disputed"]:
                    flags.add("evidence_disputed")
                if entry["sha_stale"]:
                    flags.add("evidence_stale")

        # Claim overlay propagation across claim_key and all claim: refs.
        claim_infos = [overlay.claims[ck] for ck in _item_claim_keys(node) if ck in overlay.claims]
        for claim_info in claim_infos:
            cstate = claim_info["state"]
            if cstate == "contested":
                flags.add("contested")
            elif cstate == "stale":
                flags.add("evidence_stale")
            elif cstate == "refuted":
                flags.add("evidence_disputed")

        # Unverified hub & open gap checks (only for live nodes).
        if node["state"] not in INACTIVE_STATES:
            tspec = graph.node_types.get(node["type"]) or {}
            role = tspec.get("role", "concept")
            has_bad_claim = any(ci["state"] in ("contested", "refuted") for ci in claim_infos)
            claim_verified = (not has_bad_claim and any(
                ci["state"] == "supported" and ci.get("level") in ("V2", "V3", "V4")
                for ci in claim_infos
            ))
            if (role in EPISTEMIC_ROLES and node["level"] in ("V0", "V1")
                    and graph.degree(nid) >= 2 and not claim_verified):
                flags.add("unverified_hub")
            if (role in GAP_ROLES or node["type"] in ("question", "gap")) and node["state"] in ("open", "proposed"):
                if not has_answer:
                    flags.add("open_gap")

        if flags:
            overlay.node_flags[nid] = flags

    return overlay


def parse_graph_input_spec(spec: object) -> tuple[str, str, int]:
    """Parse ``<graph_id>/<node_id>[@<depth>]`` for ``get_subagent_context(graph_inputs=...)``."""
    if not isinstance(spec, str) or "/" not in spec:
        raise GraphError("invalid_request", "each graph_inputs item must be '<graph_id>/<node_id>' "
                                            "or '<graph_id>/<node_id>@<1..3>'")
    raw = spec.strip()
    depth = 1
    if "@" in raw:
        raw, raw_depth = raw.rsplit("@", 1)
        if not raw_depth.isdigit() or not (1 <= int(raw_depth) <= 3):
            raise GraphError("invalid_request", f"graph_inputs depth in {spec!r} must be 1, 2 or 3")
        depth = int(raw_depth)
    graph_id, node_id = raw.split("/", 1)
    if not graph_id or not node_id or "/" in node_id:
        raise GraphError("invalid_request", f"invalid graph_inputs item {spec!r}")
    return graph_id, node_id, depth


def slice_subgraph(graph: DomainGraph, focus_ids: list[str], *, depth: int = 1,
                   budget: int = 4_000, overlay: Overlay | None = None,
                   revision_override: int | None = None) -> str:
    """Render a pinned, worker-ready epistemic neighborhood slice around ``focus_ids``.

    Every node and edge carries its epistemic state, verification level (V0..V4), derived
    warning flags and provenance so a downstream worker never mistakes a V0 hypothesis for
    a verified fact.
    """
    resolved: list[str] = []
    for fid in focus_ids:
        cid = graph.resolve_id(fid)
        if cid not in graph.nodes:
            raise GraphError("unknown_node", f"graph {graph.graph_id} has no node {fid}")
        if cid not in resolved:
            resolved.append(cid)

    # BFS up to ``depth`` hops in both directions.
    dist: dict[str, int] = {nid: 0 for nid in resolved}
    queue: deque[str] = deque(resolved)
    while queue:
        cur = queue.popleft()
        if dist[cur] >= depth:
            continue
        for edge in graph.outgoing(cur):
            nxt = edge["to"]
            if nxt not in dist:
                dist[nxt] = dist[cur] + 1
                queue.append(nxt)
        for edge in graph.incoming(cur):
            nxt = edge["from"]
            if nxt not in dist:
                dist[nxt] = dist[cur] + 1
                queue.append(nxt)

    included = set(dist)
    shown_rev = graph.revision if revision_override is None else revision_override
    lines = [
        f"# Domain Graph Slice: {graph.graph_id} (revision {shown_rev}, {graph.topology})",
        f"Title: {graph.title}",
        f"Focus: {', '.join(resolved)} (depth {depth}; {len(included)} nodes)",
        "Note: Treat [V0]/[proposed] items as unverified hypotheses; items marked !CONTESTED or "
        "!EVIDENCE_DISPUTED require verification before reliance.",
        "",
        "## Nodes",
    ]
    ordered_nodes = sorted(included, key=lambda nid: (dist[nid], -graph.degree(nid), nid))
    for nid in ordered_nodes:
        node = graph.nodes[nid]
        flags = sorted(overlay.flags_for_node(nid)) if overlay else []
        flag_str = (" " + " ".join(f"!{f.upper()}" for f in flags)) if flags else ""
        claim_str = ""
        if overlay and node.get("claim_key") in overlay.claims:
            c = overlay.claims[node["claim_key"]]
            claim_str = f" [claim {c['state']} p={c['confidence']:.2f}]"
        head = f"- [{node['type']} | {node['state']} {node['level']}{flag_str}]{claim_str} {nid}: {node['title']}"
        if node["summary"]:
            head += f" — {node['summary']}"
        lines.append(head)
        if node["attrs"]:
            attrs = ", ".join(f"{k}={v}" for k, v in sorted(node["attrs"].items()))
            lines.append(f"  attrs: {attrs}")
        if node["refs"]:
            lines.append(f"  refs: {', '.join(node['refs'][:6])}")

    lines.append("")
    lines.append("## Edges")
    edges_in_slice = [
        edge for edge in graph.edges.values()
        if edge["from"] in included and edge["to"] in included
    ]
    edges_in_slice.sort(key=lambda e: (min(dist[e["from"]], dist[e["to"]]), e["from"], e["type"], e["to"]))
    for edge in edges_in_slice:
        espec = graph.edge_types.get(edge["type"]) or {}
        arrow = "-->" if espec.get("directed", True) else "<-->"
        eflags = sorted(overlay.flags_for_edge((edge["from"], edge["to"], edge["type"]))) if overlay else []
        fstr = (" " + " ".join(f"!{f.upper()}" for f in eflags)) if eflags else ""
        line = f"- {edge['from']} -[{edge['type']} {edge['state']} {edge['level']}{fstr}]{arrow} {edge['to']}"
        if edge["summary"]:
            line += f": {edge['summary']}"
        lines.append(line)
        if edge["refs"]:
            lines.append(f"  refs: {', '.join(edge['refs'][:6])}")

    text = "\n".join(lines)
    if len(text) > budget:
        text = text[:budget - 20].rstrip() + "\n… (slice truncated)"
    return text


def find_workmap_targets(root: Path | str, task_id: str, workmap_node: str | None = None) -> list[dict]:
    """Reverse bridge lookup: Domain Graph nodes linked to a given work-map task (and optional node)."""
    store = GraphStore(root)
    try:
        graphs, _ = store.list_graphs(limit=100)
    except (StoreError, OSError):
        return []
    hits: list[dict] = []
    for graph in graphs:
        matched_nodes: dict[str, set[str]] = {}
        for link in graph.workmap_links:
            if link["task_id"] != task_id:
                continue
            if workmap_node is not None and link["workmap_node"] != workmap_node:
                continue
            for raw_target in link["targets"]:
                nid = graph.resolve_id(raw_target)
                if nid in graph.nodes:
                    matched_nodes.setdefault(nid, set()).add(link["relation"])
        for nid, node in graph.nodes.items():
            for ref in node["refs"]:
                parsed = parse_workmap_ref(ref)
                if parsed and parsed[0] == task_id and (workmap_node is None or parsed[1] == workmap_node):
                    matched_nodes.setdefault(nid, set()).add("produces")
        if matched_nodes:
            hits.append({
                "graph_id": graph.graph_id,
                "title": graph.title,
                "revision": graph.revision,
                "nodes": [
                    {"id": nid, "type": graph.nodes[nid]["type"], "title": graph.nodes[nid]["title"],
                     "state": graph.nodes[nid]["state"], "level": graph.nodes[nid]["level"],
                     "relations": sorted(rels)}
                    for nid, rels in sorted(matched_nodes.items())
                ],
            })
    return hits

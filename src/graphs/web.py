"""JSON views of Domain Graphs for the daemon's web UI: what the Graphs tab draws and lists.

Every route only reads. Graph files are folded once per change through ``GraphFoldCache``
(keyed on device, inode, size and mtime), and cross-graph links to work maps reuse the
daemon's shared ``workmap.web.FoldCache`` so polling costs one stat per unchanged file.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import os
from pathlib import Path
import stat
import threading
import time

from src import safe_store
from src.graphs import bridge
from src.graphs.store import (DIRECTORY, GRAPH_FILE, GRAPH_ID, LIST_LIMIT, DomainGraph, GraphError,
                              GraphStore, _graph_id, _stat_entry, fold_records, graph_key, parse_workmap_ref)
from src.safe_store import StoreError
from src.workmap import web as workmap_web
from src.workmap.store import WorkmapStore

WEB_MAX_BYTES = 2 * 1024 * 1024


class GraphFoldCache:
    """Stat-keyed fold cache for Domain Graph event logs (thread-safe, bounded)."""

    def __init__(self, limit: int = 64):
        self.limit = limit
        self._entries: OrderedDict[tuple[str, str], tuple[tuple, DomainGraph]] = OrderedDict()
        self._lock = threading.Lock()

    def load(self, store: GraphStore, graph_id: str) -> DomainGraph | None:
        graph_id = _graph_id(graph_id)
        name = f"{graph_key(graph_id)}.jsonl"
        cache_key = (str(store.root), graph_id)
        with safe_store.store_directory(store.root, DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return None
            with safe_store.store_file(directory, name, os.O_RDONLY, "rb", private=False) as handle:
                if handle is None:
                    return None
                info = os.fstat(handle.fileno())
                if info.st_size > WEB_MAX_BYTES:
                    raise GraphError("graph_too_large",
                                     f"graph {graph_id} is larger than {WEB_MAX_BYTES} bytes for web view")
                stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                with self._lock:
                    cached = self._entries.get(cache_key)
                    if cached is not None and cached[0] == stamp:
                        self._entries.move_to_end(cache_key)
                        return cached[1]
                raw = handle.read(WEB_MAX_BYTES + 1)
        records = safe_store.read_records(raw, WEB_MAX_BYTES, store.directory / name,
                                          keep=lambda r: isinstance(r, dict))
        folded = fold_records(graph_id, records)
        if folded is None:
            return None
        with self._lock:
            self._entries[cache_key] = (stamp, folded)
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self.limit:
                self._entries.popitem(last=False)
        return folded


def summary(graph: DomainGraph) -> dict:
    pending = sum(1 for p in graph.proposals.values() if p["status"] == "pending")
    wmaps = sorted({link["task_id"] for link in graph.workmap_links})
    by_state: dict[str, int] = {}
    for node in graph.nodes.values():
        by_state[node["state"]] = by_state.get(node["state"], 0) + 1
    return {
        "graph_id": graph.graph_id,
        "title": graph.title,
        "summary": graph.summary,
        "topology": graph.topology,
        "preset": graph.preset,
        "revision": graph.revision,
        "archived": graph.archived,
        "updated": graph.updated or None,
        "nodes": len(graph.nodes),
        "edges": len(graph.edges),
        "pending_proposals": pending,
        "linked_workmaps": wmaps,
        "states": dict(sorted(by_state.items())),
    }


def _read_graph_id(handle) -> str | None:
    """Scan lines of an open graph log (bounded by ``WEB_MAX_BYTES``) for its canonical ``graph_id``."""
    remaining = WEB_MAX_BYTES
    while remaining > 0:
        line = handle.readline(min(65_536, remaining))
        if not line:
            return None
        remaining -= len(line)
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(rec, dict):
            gid = rec.get("graph_id")
            if isinstance(gid, str) and GRAPH_ID.fullmatch(gid):
                return gid
    return None


def _iter_cached_graphs(store: GraphStore, cache: GraphFoldCache, *,
                        limit: int = LIST_LIMIT) -> tuple[list[DomainGraph], int, int]:
    """Load up to ``limit`` newest graphs through ``cache`` using anchored stats and key checks."""
    with safe_store.store_directory(store.root, DIRECTORY, create=False, private=False) as directory:
        if directory is None:
            return [], 0, 0
        try:
            names = os.listdir(directory)
        except OSError:
            return [], 0, 0
        entries: list[tuple[float, str]] = []
        for name in names:
            if not GRAPH_FILE.fullmatch(name):
                continue
            try:
                info = _stat_entry(directory, name)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            entries.append((info.st_mtime, name))
        entries.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        total = len(entries)
        skipped = 0
        graphs: list[DomainGraph] = []
        for _, name in entries[:limit]:
            try:
                with safe_store.store_file(directory, name, os.O_RDONLY, "rb", private=False) as handle:
                    if handle is None:
                        continue
                    info = os.fstat(handle.fileno())
                    if info.st_size > WEB_MAX_BYTES:
                        skipped += 1
                        continue
                    gid = _read_graph_id(handle)
                if gid is None or f"{graph_key(gid)}.jsonl" != name:
                    skipped += 1
                    continue
                folded = cache.load(store, gid)
                if folded is not None and folded.initialized:
                    graphs.append(folded)
                else:
                    skipped += 1
            except (StoreError, OSError, ValueError):
                skipped += 1
        return graphs, total, skipped


def list_graphs(store: GraphStore, cache: GraphFoldCache) -> dict:
    """List up to ``LIST_LIMIT`` most recently changed graphs in one workspace."""
    graphs, total, skipped = _iter_cached_graphs(store, cache, limit=LIST_LIMIT)
    return {"total": total, "skipped": skipped, "graphs": [summary(g) for g in graphs]}


def find_workmap_targets(store: GraphStore, cache: GraphFoldCache, task_id: str,
                         workmap_node: str | None = None) -> list[dict]:
    """Stat-cached reverse lookup of Domain Graph nodes linked to a work-map stage."""
    try:
        graphs, _, _ = _iter_cached_graphs(store, cache, limit=100)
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


def _workmap_loader(store: GraphStore, workmap_cache: workmap_web.FoldCache | None):
    wm_store = WorkmapStore(store.root)

    def _load(task_id: str):
        try:
            if workmap_cache is not None:
                return workmap_cache.history(wm_store, task_id).workmap
            return wm_store.load(task_id)
        except (StoreError, OSError):
            return None

    return _load


def load_graph(store: GraphStore, graph_id: str, cache: GraphFoldCache, *,
               workmap_cache: workmap_web.FoldCache | None = None, now: float | None = None) -> dict:
    graph = cache.load(store, graph_id)
    if graph is None or not graph.initialized:
        raise GraphError("unknown_graph", f"no domain graph {graph_id}")
    overlay = bridge.build_overlay(graph, store.root, workmap_loader=_workmap_loader(store, workmap_cache),
                                   now=time.time() if now is None else now)
    nodes_out = []
    for nid, node in graph.nodes.items():
        flags = sorted(overlay.flags_for_node(nid))
        claim_info = overlay.claims.get(node["claim_key"]) if node.get("claim_key") else None
        wlinks = overlay.node_workmap_links.get(nid, [])
        nodes_out.append({
            **node,
            "degree": graph.degree(nid),
            "role": (graph.node_types.get(node["type"]) or {}).get("role", "concept"),
            "flags": flags,
            "claim": claim_info,
            "workmaps": wlinks,
        })
    edges_out = []
    for key, edge in graph.edges.items():
        espec = graph.edge_types.get(edge["type"]) or {}
        edges_out.append({
            **edge,
            "polarity": espec.get("polarity", "neutral"),
            "directed": espec.get("directed", True),
            "style": espec.get("style", "solid"),
            "flags": sorted(overlay.flags_for_edge(key)),
            "claim": overlay.claims.get(edge["claim_key"]) if edge.get("claim_key") else None,
            "workmaps": overlay.edge_workmap_links.get(key, []),
        })
    frontier_counts = {
        flag: sum(1 for flags in overlay.node_flags.values() if flag in flags)
        for flag in ("contested", "evidence_disputed", "evidence_stale",
                     "unverified_hub", "open_gap", "active_work")
    }
    workmaps_summary = []
    for tid, wm in sorted(overlay.workmaps.items()):
        workmaps_summary.append({
            "task_id": tid,
            "exists": wm is not None,
            "closed": bool(wm.closed) if wm is not None else False,
            "revision": wm.revision if wm is not None else None,
        })
    proposals_out = sorted(graph.proposals.values(), key=lambda p: p["revision"], reverse=True)
    return {
        **summary(graph),
        "archive_reason": graph.archive_reason,
        "node_types": graph.node_types,
        "edge_types": graph.edge_types,
        "nodes": nodes_out,
        "edges": edges_out,
        "redirects": dict(graph.redirects),
        "proposals": proposals_out,
        "frontier": frontier_counts,
        "workmaps": workmaps_summary,
        "last_change": list(graph.last_touched),
    }


def node_record(store: GraphStore, graph_id: str, node_id: str, cache: GraphFoldCache, *,
                workmap_cache: workmap_web.FoldCache | None = None) -> dict:
    graph = cache.load(store, graph_id)
    if graph is None or not graph.initialized:
        raise GraphError("unknown_graph", f"no domain graph {graph_id}")
    cid = graph.resolve_id(node_id)
    node = graph.nodes.get(cid)
    if node is None:
        raise GraphError("unknown_node", f"graph {graph_id} has no node {node_id}")
    overlay = bridge.build_overlay(graph, store.root, workmap_loader=_workmap_loader(store, workmap_cache))
    return {
        "graph_id": graph.graph_id,
        "revision": graph.revision,
        "node": {
            **node,
            "degree": graph.degree(cid),
            "role": (graph.node_types.get(node["type"]) or {}).get("role", "concept"),
            "flags": sorted(overlay.flags_for_node(cid)),
            "claim": overlay.claims.get(node["claim_key"]) if node.get("claim_key") else None,
            "workmaps": overlay.node_workmap_links.get(cid, []),
        },
        "outgoing": graph.outgoing(cid),
        "incoming": graph.incoming(cid),
    }

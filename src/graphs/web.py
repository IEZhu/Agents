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
import threading
import time

from src import safe_store
from src.graphs import bridge
from src.graphs.store import (DIRECTORY, GRAPH_FILE, GRAPH_ID, LIST_LIMIT, DomainGraph, GraphError,
                              GraphStore, _graph_id, fold_records, graph_key)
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
        records = safe_store.read_records(raw, WEB_MAX_BYTES, store.directory / name)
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


def list_graphs(store: GraphStore, cache: GraphFoldCache) -> dict:
    """List up to ``LIST_LIMIT`` most recently changed graphs in one workspace."""
    with safe_store.store_directory(store.root, DIRECTORY, create=False, private=False) as directory:
        if directory is None:
            return {"total": 0, "skipped": 0, "graphs": []}
        dir_path = directory if isinstance(directory, Path) else store.directory
        try:
            names = os.listdir(directory if isinstance(directory, int) else dir_path)
        except OSError:
            return {"total": 0, "skipped": 0, "graphs": []}
        entries: list[tuple[float, str]] = []
        for name in names:
            if not GRAPH_FILE.fullmatch(name):
                continue
            try:
                info = os.lstat(store.directory / name)
            except OSError:
                continue
            entries.append((info.st_mtime, name))
        entries.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        total = len(entries)
        skipped = 0
        items: list[dict] = []
        for _, name in entries[:LIST_LIMIT]:
            try:
                with safe_store.store_file(directory, name, os.O_RDONLY, "rb", private=False) as handle:
                    if handle is None:
                        continue
                    info = os.fstat(handle.fileno())
                    if info.st_size > WEB_MAX_BYTES:
                        skipped += 1
                        continue
                    first_line = handle.readline(4096)
                header = first_line.decode("utf-8")
                first_rec = json.loads(header)
                gid = first_rec.get("graph_id") if isinstance(first_rec, dict) else None
                if not isinstance(gid, str) or not GRAPH_ID.fullmatch(gid):
                    skipped += 1
                    continue
                folded = cache.load(store, gid)
                if folded is not None and folded.initialized:
                    items.append(summary(folded))
                else:
                    skipped += 1
            except (StoreError, OSError, ValueError):
                skipped += 1
        return {"total": total, "skipped": skipped, "graphs": items}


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

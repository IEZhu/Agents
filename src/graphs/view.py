"""Budgeted text views of Domain Graphs for model context (CQRS read side).

A research graph can grow to hundreds of nodes with cycles, so the model never reads the
raw event log or dumps the whole graph on every turn. Every view stays strictly within
``budget`` characters (default 3,000, range 500..8,000).
"""
from __future__ import annotations

from collections import deque
import shlex

from src.graphs.bridge import INACTIVE_STATES, Overlay
from src.graphs.store import DomainGraph, GraphError

DEFAULT_BUDGET = 3_000
MIN_BUDGET = 500
MAX_BUDGET = 8_000
NODE_BUDGET = 2_400
MODES = ("list", "overview", "focus", "frontier", "impact", "links", "proposals", "node")
OUTGOING_IMPACT_EDGES = ("supports", "causes", "activates", "amplifies", "enforces", "answers")
INCOMING_IMPACT_EDGES = ("depends_on", "assumes", "part_of")


def _clamp_budget(budget: int | None) -> int:
    if budget is None:
        return DEFAULT_BUDGET
    return max(MIN_BUDGET, min(budget, MAX_BUDGET))


def _fit_lines(header: list[str], body: list[str], footer: list[str], budget: int, more_label: str) -> str:
    """Keep header and footer intact; trim body lines with a count note to fit ``budget``."""
    full = "\n".join(header + body + footer)
    if len(full) <= budget:
        return full
    kept: list[str] = []
    for idx, line in enumerate(body):
        rest = len(body) - idx - 1
        note = [f"… {rest} {more_label}"] if rest else []
        candidate = "\n".join(header + kept + [line] + note + footer)
        if len(candidate) > budget:
            break
        kept.append(line)
    omitted = len(body) - len(kept)
    middle = kept + ([f"… {omitted} {more_label}"] if omitted else [])
    text = "\n".join(header + middle + footer)
    return text if len(text) <= budget else text[:budget - 1] + "…"


def _echo_query(query: str, limit: int = 120) -> str:
    """Format and cap a filter query for view headers AFTER repr() escaping."""
    rendered = repr(" ".join(query.split()))
    return rendered if len(rendered) <= limit else rendered[:limit - 2] + "…" + rendered[0]


def _fmt_val(value: object, limit: int = 40) -> str:
    if isinstance(value, list):
        preview = ", ".join(str(v) for v in value[:3])
        if len(value) > 3:
            preview += f" +{len(value) - 3}"
        text = f"[{preview}]"
    elif isinstance(value, dict):
        preview = ", ".join(f"{k}={v}" for k, v in list(sorted(value.items()))[:3])
        if len(value) > 3:
            preview += f" +{len(value) - 3}"
        text = f"{{{preview}}}"
    else:
        text = str(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _fmt_patch(current: dict | None, op: dict, skip: set[str]) -> str:
    parts: list[str] = []
    for k, v in op.items():
        if k in skip:
            continue
        if current is not None and k in current and k not in ("attrs",):
            parts.append(f"{k}={_fmt_val(current[k], 24)}->{_fmt_val(v, 36)}")
        else:
            parts.append(f"{k}={_fmt_val(v, 40)}")
    joined = ", ".join(parts)
    return joined if len(joined) <= 220 else joined[:219] + "…"


def _flag_suffix(flags: set[str]) -> str:
    if not flags:
        return ""
    ordered = [f for f in ("contested", "evidence_disputed", "evidence_stale",
                           "unverified_hub", "open_gap", "active_work") if f in flags]
    return " [" + ", ".join(ordered) + "]" if ordered else ""


def _parse_query(query: str | None) -> tuple[list[tuple[str, str]], list[str]]:
    """Split a lightweight filter query into ``(predicates, free_terms)``.

    Supports ``key=value`` tokens (``type=hypothesis``, ``state=contested``, ``level=V1``,
    ``flag=unverified_hub``, ``attr.axis=S3`` or bare ``axis=S3``) mixed with free text terms.
    """
    if not query or not query.strip():
        return [], []
    try:
        tokens = shlex.split(query)
    except ValueError:
        tokens = query.split()
    preds: list[tuple[str, str]] = []
    terms: list[str] = []
    for tok in tokens:
        if "=" in tok and not tok.startswith("=") and not tok.endswith("="):
            k, v = tok.split("=", 1)
            preds.append((k.strip().lower(), v.strip().lower()))
        else:
            terms.append(tok.lower())
    return preds, terms


def _matches_node(node: dict, overlay: Overlay | None,
                  preds: list[tuple[str, str]], terms: list[str]) -> bool:
    flags = overlay.flags_for_node(node["id"]) if overlay else set()
    for key, val in preds:
        if key == "type":
            if node["type"].lower() != val:
                return False
        elif key == "state":
            if node["state"].lower() != val:
                return False
        elif key == "level":
            if node["level"].lower() != val:
                return False
        elif key == "flag":
            if val not in flags:
                return False
        else:
            attr_key = key[5:] if key.startswith("attr.") else key
            attrs = node.get("attrs") or {}
            matched_attr = None
            for ak, av in attrs.items():
                if ak.lower() == attr_key:
                    matched_attr = str(av).lower()
                    break
            if matched_attr is None or matched_attr != val:
                return False
    if terms:
        haystack = " ".join([
            node["id"], node["title"], node.get("summary", ""),
            " ".join(node.get("aliases") or ()),
            " ".join(f"{k}={v}" for k, v in (node.get("attrs") or {}).items()),
        ]).lower()
        for term in terms:
            if term not in haystack:
                return False
    return True


def _node_line(graph: DomainGraph, overlay: Overlay | None, node: dict, *, summary: bool = True) -> str:
    flags = overlay.flags_for_node(node["id"]) if overlay else set()
    deg = graph.degree(node["id"])
    claim_part = ""
    if overlay and node.get("claim_key") in overlay.claims:
        c = overlay.claims[node["claim_key"]]
        claim_part = f" claim:{c['state']}({c['confidence']:.2f})"
    line = (f"[{node['type']} {node['state']} {node['level']} d={deg}{claim_part}] "
            f"{node['id']}: {node['title']}{_flag_suffix(flags)}")
    if summary and node["summary"]:
        line += f" — {node['summary']}"
    return line


def render_list(graphs: list[DomainGraph], *, budget: int = DEFAULT_BUDGET, total: int | None = None) -> str:
    budget = _clamp_budget(budget)
    if not graphs:
        return "no domain graphs in this workspace"
    lines: list[str] = []
    for g in sorted(graphs, key=lambda item: (item.updated, item.graph_id), reverse=True):
        pending = sum(1 for p in g.proposals.values() if p["status"] == "pending")
        wmaps = len({link["task_id"] for link in g.workmap_links})
        parts = [f"{g.graph_id} · rev {g.revision} · {g.topology}"]
        if g.archived:
            parts.append("archived")
        if g.git_tracked and g.location:
            parts.append(f"[{g.location.rsplit('/', 1)[0]}]")
        parts.append(g.title or "untitled")
        parts.append(f"{len(g.nodes)}n/{len(g.edges)}e")
        if pending:
            parts.append(f"{pending} proposals")
        if wmaps:
            parts.append(f"{wmaps} workmaps")
        lines.append(" · ".join(parts))
    total = len(lines) if total is None else max(total, len(lines))
    if total == len(lines) and len("\n".join(lines)) <= budget:
        return "\n".join(lines)
    kept: list[str] = []
    for line in lines:
        note = f"… {total - len(kept) - 1} more graphs: name a graph_id to read one"
        if len("\n".join(kept + [line, note])) > budget:
            break
        kept.append(line)
    return "\n".join(kept + [f"… {total - len(kept)} more graphs: name a graph_id to read one"])


def render_overview(graph: DomainGraph, overlay: Overlay | None = None, *,
                    budget: int = DEFAULT_BUDGET, since: int | None = None,
                    query: str | None = None) -> str:
    budget = _clamp_budget(budget)
    if since is not None:
        since = min(max(since, 0), graph.revision)
    preds, terms = _parse_query(query)
    loc_tag = f" · [{graph.location.rsplit('/', 1)[0]}]" if graph.git_tracked and graph.location else ""
    header = [
        f"graph {graph.graph_id} · rev {graph.revision} · {graph.topology}"
        + (" · archived" if graph.archived else "")
        + loc_tag
        + f" · {graph.title}",
        f"schema nodes: {', '.join(graph.active_node_types()) or 'none'} | "
        f"edges: {', '.join(graph.active_edge_types()) or 'none'}",
    ]
    if graph.summary:
        header.append(f"summary: {graph.summary}")
    by_type: dict[str, int] = {}
    by_state: dict[str, int] = {}
    for node in graph.nodes.values():
        by_type[node["type"]] = by_type.get(node["type"], 0) + 1
        by_state[node["state"]] = by_state.get(node["state"], 0) + 1
    type_tally = ", ".join(f"{k} {v}" for k, v in sorted(by_type.items())) or "empty"
    state_tally = ", ".join(f"{k} {v}" for k, v in sorted(by_state.items())) or "empty"
    header.append(f"totals: {len(graph.nodes)} nodes ({type_tally}); {len(graph.edges)} edges; states: {state_tally}")

    nodes = list(graph.nodes.values())
    if since is not None:
        nodes = [n for n in nodes if n["changed"] > since]
        header.append(f"changed after rev {since}: {len(nodes)} of {len(graph.nodes)} nodes")
    if preds or terms:
        nodes = [n for n in nodes if _matches_node(n, overlay, preds, terms)]
        header.append(f"filter {_echo_query(query)}: {len(nodes)} matching nodes")

    nodes.sort(key=lambda n: (
        0 if (overlay and overlay.flags_for_node(n["id"])) else 1,
        -graph.degree(n["id"]),
        -n["changed"],
        n["id"],
    ))

    footer: list[str] = []
    if overlay:
        counts = {name: sum(1 for f in overlay.node_flags.values() if name in f)
                  for name in ("contested", "evidence_disputed", "evidence_stale",
                               "unverified_hub", "open_gap", "active_work")}
        non_zero = [f"{k} {v}" for k, v in counts.items() if v]
        footer.append("frontier: " + (", ".join(non_zero) if non_zero else "clean"))
    pending = [p for p in graph.proposals.values() if p["status"] == "pending"]
    if pending:
        preview = ", ".join(f"{p['id']}({p.get('workmap_node') or p['author']}:{len(p['ops'])}ops)"
                            for p in pending[:5])
        more = f" +{len(pending) - 5} more" if len(pending) > 5 else ""
        footer.append(f"pending proposals ({len(pending)}): {preview}{more}")
    wtasks = sorted({link["task_id"] for link in graph.workmap_links} | set((overlay.workmaps if overlay else {}).keys()))
    if wtasks:
        footer.append(f"linked workmaps ({len(wtasks)}): {', '.join(wtasks[:6])}"
                      + (f" +{len(wtasks) - 6} more" if len(wtasks) > 6 else ""))

    body = [_node_line(graph, overlay, n, summary=True) for n in nodes]
    if len("\n".join(header + body + footer)) > budget:
        body = [_node_line(graph, overlay, n, summary=False) for n in nodes]
    return _fit_lines(header, body, footer, budget, "more nodes: narrow with query, mode='focus' or mode='frontier'")


def render_node(graph: DomainGraph, overlay: Overlay | None, node_id: str, *, budget: int = NODE_BUDGET) -> str:
    budget = _clamp_budget(budget)
    cid = graph.resolve_id(node_id)
    node = graph.nodes.get(cid)
    if node is None:
        raise GraphError("unknown_node", f"graph {graph.graph_id} has no node {node_id}")
    flags = overlay.flags_for_node(cid) if overlay else set()
    lines = [
        f"node {cid} ({node['type']}) [{node['state']} {node['level']}]{_flag_suffix(flags)} · rev {node['changed']}",
        f"title: {node['title']}",
    ]
    if cid != node_id:
        lines.append(f"redirected from: {node_id}")
    if node["summary"]:
        lines.append(f"summary: {node['summary']}")
    if node.get("reason"):
        lines.append(f"reason: {node['reason']}")
    if node["aliases"]:
        lines.append(f"aliases: {', '.join(node['aliases'])}")
    if node["attrs"]:
        lines.append("attrs: " + ", ".join(f"{k}={v}" for k, v in sorted(node["attrs"].items())))
    if overlay and node.get("claim_key") in overlay.claims:
        c = overlay.claims[node["claim_key"]]
        lines.append(f"claim {c['key']}: {c['state']} p={c['confidence']:.3f} level={c['level']} "
                     f"freshness={c['freshness']:.2f} usable={','.join(c['usable_for']) or 'none'}")
    elif node.get("claim_key"):
        lines.append(f"claim {node['claim_key']}: not found in workspace claims store")
    if overlay and cid in overlay.node_workmap_links:
        wparts = []
        for w in overlay.node_workmap_links[cid]:
            tag = f"{w['task_id']}/{w['workmap_node']}({w['relation']}:{w['status']}"
            if w["level"]:
                tag += f" {w['level']}"
            if w["disputed"]:
                tag += " !disputed"
            if w["sha_stale"]:
                tag += " !sha_stale"
            tag += ")"
            wparts.append(tag)
        lines.append("workmaps: " + "; ".join(wparts))
    if node["refs"]:
        lines.append("refs: " + ", ".join(node["refs"]))
    out_edges = graph.outgoing(cid)
    in_edges = graph.incoming(cid)
    if out_edges:
        lines.append(f"outgoing ({len(out_edges)}):")
        for e in out_edges:
            target = graph.nodes.get(e["to"], {})
            eflags = overlay.flags_for_edge((e["from"], e["to"], e["type"])) if overlay else set()
            fstr = f" [!{','.join(sorted(eflags))}]" if eflags else ""
            item = f"  -[{e['type']} {e['state']} {e['level']}{fstr}]-> {e['to']} ({target.get('title', '')})"
            if e["summary"]:
                item += f" — {e['summary']}"
            lines.append(item)
    if in_edges:
        lines.append(f"incoming ({len(in_edges)}):")
        for e in in_edges:
            src = graph.nodes.get(e["from"], {})
            eflags = overlay.flags_for_edge((e["from"], e["to"], e["type"])) if overlay else set()
            fstr = f" [!{','.join(sorted(eflags))}]" if eflags else ""
            item = f"  <- [{e['type']} {e['state']} {e['level']}{fstr}]- {e['from']} ({src.get('title', '')})"
            if e["summary"]:
                item += f" — {e['summary']}"
            lines.append(item)
    text = "\n".join(lines)
    return text if len(text) <= budget else text[:budget - 1] + "…"


def render_focus(graph: DomainGraph, overlay: Overlay | None, focus_id: str, *,
                 depth: int = 1, budget: int = DEFAULT_BUDGET, since: int | None = None) -> str:
    """Ego-graph around ``focus_id`` prioritizing direct incident edges and all neighbors.

    Tries with neighbor summaries first; if over budget drops neighbor summaries and
    neighbor-to-neighbor cross-edges so high-degree hubs still list their full neighborhood.
    """
    budget = _clamp_budget(budget)
    depth = max(0, min(depth, 3))
    if depth == 0:
        return render_node(graph, overlay, focus_id, budget=budget)
    cid = graph.resolve_id(focus_id)
    if cid not in graph.nodes:
        raise GraphError("unknown_node", f"graph {graph.graph_id} has no node {focus_id}")
    dist: dict[str, int] = {cid: 0}
    queue: deque[str] = deque([cid])
    while queue:
        cur = queue.popleft()
        if dist[cur] >= depth:
            continue
        for e in graph.outgoing(cur):
            if e["to"] not in dist:
                dist[e["to"]] = dist[cur] + 1
                queue.append(e["to"])
        for e in graph.incoming(cur):
            if e["from"] not in dist:
                dist[e["from"]] = dist[cur] + 1
                queue.append(e["from"])
    included = set(dist)
    header = [f"focus {graph.graph_id}/{cid} · depth {depth} · {len(included)} nodes · rev {graph.revision}"]
    center = graph.nodes[cid]
    center_lines = ["* " + _node_line(graph, overlay, center, summary=True)]
    if overlay and cid in overlay.node_workmap_links:
        wstr = ", ".join(f"{w['task_id']}/{w['workmap_node']}({w['relation']}:{w['status']})"
                         for w in overlay.node_workmap_links[cid][:6])
        center_lines.append(f"  workmaps: {wstr}")

    all_edges = [e for e in graph.edges.values() if e["from"] in included and e["to"] in included]
    if since is not None:
        all_edges = [e for e in all_edges if e["changed"] > since]
    direct_edges = [e for e in all_edges if e["from"] == cid or e["to"] == cid]
    cross_edges = [e for e in all_edges if e["from"] != cid and e["to"] != cid]
    direct_edges.sort(key=lambda e: (e["type"], e["from"], e["to"]))
    cross_edges.sort(key=lambda e: (min(dist[e["from"]], dist[e["to"]]), e["from"], e["type"], e["to"]))

    def _edge_line(e: dict, *, include_summary: bool) -> str:
        espec = graph.edge_types.get(e["type"]) or {}
        arrow = "->" if espec.get("directed", True) else "<->"
        eflags = overlay.flags_for_edge((e["from"], e["to"], e["type"])) if overlay else set()
        fstr = f" [!{','.join(sorted(eflags))}]" if eflags else ""
        line = f"  edge {e['from']} -[{e['type']} {e['level']}{fstr}]{arrow} {e['to']}"
        if include_summary and e["summary"]:
            line += f": {e['summary']}"
        return line

    neighbors = [nid for nid in included if nid != cid]
    if since is not None:
        neighbors = [nid for nid in neighbors if graph.nodes[nid]["changed"] > since]
    neighbors.sort(key=lambda nid: (dist[nid], -graph.degree(nid), nid))

    # Progressive compaction so direct neighbors are never crowded out by summaries or cross-edges.
    for neighbor_summaries, include_cross in ((True, True), (False, True), (False, False)):
        body = list(center_lines)
        for e in direct_edges:
            body.append(_edge_line(e, include_summary=neighbor_summaries))
        for nid in neighbors:
            body.append(f"hop {dist[nid]}: " + _node_line(graph, overlay, graph.nodes[nid],
                                                          summary=neighbor_summaries))
        if include_cross and cross_edges:
            for e in cross_edges:
                body.append(_edge_line(e, include_summary=False))
        elif cross_edges:
            body.append(f"  ({len(cross_edges)} neighbor-to-neighbor edges omitted to keep neighbors in budget)")
        if len("\n".join(header + body)) <= budget:
            return "\n".join(header + body)

    return _fit_lines(header, body, [], budget, "more items in focus: narrow depth or inspect node")


def render_frontier(graph: DomainGraph, overlay: Overlay, *, budget: int = DEFAULT_BUDGET,
                    query: str | None = None) -> str:
    """What needs investigation or verification next: balanced across every frontier bucket.

    Always opens with a 1-line tally of every non-empty bucket so lower buckets (pending
    proposals, active work, open gaps) are never silently hidden behind a large contested list.
    """
    budget = _clamp_budget(budget)
    preds, terms = _parse_query(query)
    header = [f"frontier {graph.graph_id} · rev {graph.revision} · {graph.title}"]
    if preds or terms:
        header.append(f"filter {_echo_query(query)}")

    def _bucket_nodes(flag: str) -> list[dict]:
        nids = [nid for nid, flags in overlay.node_flags.items() if flag in flags and nid in graph.nodes]
        nodes = [graph.nodes[nid] for nid in nids]
        if preds or terms:
            nodes = [n for n in nodes if _matches_node(n, overlay, preds, terms)]
        nodes.sort(key=lambda n: (-graph.degree(n["id"]), -n["changed"], n["id"]))
        return nodes

    flag_specs = (
        ("contested", "contested (contradictions)"),
        ("evidence_disputed", "evidence disputed (workmap/claim disputed)"),
        ("evidence_stale", "evidence stale (sha changed or claim decayed)"),
        ("unverified_hub", "unverified hubs (degree>=2, V0/V1)"),
        ("open_gap", "open gaps / questions"),
    )
    buckets: list[tuple[str, str, list[str], list[str]]] = []  # (key, title, long_lines, short_lines)
    summary_parts: list[str] = []

    for key, label in flag_specs:
        nodes = _bucket_nodes(key)
        if nodes:
            summary_parts.append(f"{key} {len(nodes)}")
            buckets.append((
                key, f"## {label} ({len(nodes)})",
                [_node_line(graph, overlay, n, summary=True) for n in nodes],
                [_node_line(graph, overlay, n, summary=False) for n in nodes],
            ))

    pending = [p for p in graph.proposals.values() if p["status"] == "pending"]
    if pending:
        summary_parts.append(f"pending_proposals {len(pending)}")
        p_lines = [
            f"- {p['id']} [{p.get('workmap_task') or 'direct'}/{p.get('workmap_node') or p['author']}] "
            f"{len(p['ops'])} ops: {p['summary']}"
            + (f" (!{len(p['warnings'])} warnings)" if p.get("warnings") else "")
            for p in pending
        ]
        buckets.append(("pending_proposals", f"## pending worker proposals ({len(pending)})", p_lines, p_lines))

    active_nodes = _bucket_nodes("active_work")
    if active_nodes:
        summary_parts.append(f"active_work {len(active_nodes)}")
        buckets.append((
            "active_work", f"## active linked workmap stages ({len(active_nodes)} nodes)",
            [_node_line(graph, overlay, n, summary=True) for n in active_nodes],
            [_node_line(graph, overlay, n, summary=False) for n in active_nodes],
        ))

    if not buckets:
        clean_msg = "frontier is clean: no contradictions, disputed evidence, unverified hubs or open gaps"
        if len("\n".join(header + [clean_msg])) <= budget:
            return "\n".join(header + [clean_msg])
        # Always reserve room for the clean-state line even with long graph_id/title/filter.
        head_room = max(20, budget - len(clean_msg) - 1)
        head_text = "\n".join(header)
        if len(head_text) > head_room:
            head_text = head_text[:head_room - 1] + "…"
        out = f"{head_text}\n{clean_msg}"
        return out if len(out) <= budget else clean_msg[:budget]

    header.append("buckets: " + " · ".join(summary_parts))

    # 1. Try full lines with summaries.
    full_body: list[str] = []
    for _, heading, long_lines, _ in buckets:
        full_body.append(heading)
        full_body.extend(long_lines)
    if len("\n".join(header + full_body)) <= budget:
        return "\n".join(header + full_body)

    # 2. Try compact lines (no summaries) across all buckets.
    compact_body: list[str] = []
    for _, heading, _, short_lines in buckets:
        compact_body.append(heading)
        compact_body.extend(short_lines)
    if len("\n".join(header + compact_body)) <= budget:
        return "\n".join(header + compact_body)

    # 3. Fair round-robin per-bucket cap so EVERY non-empty bucket appears in the budget.
    shown = [0] * len(buckets)
    for round_limit in range(1, max(len(b[3]) for b in buckets) + 1):
        trial = list(shown)
        progressed = False
        for i, (_, _, _, short_lines) in enumerate(buckets):
            if trial[i] < len(short_lines) and trial[i] < round_limit:
                trial[i] += 1
                candidate = _render_frontier_buckets(header, buckets, trial)
                if len(candidate) <= budget:
                    shown = trial
                    progressed = True
                else:
                    trial[i] -= 1
        if not progressed:
            break
    text = _render_frontier_buckets(header, buckets, shown)
    if len(text) <= budget:
        return text
    return _fit_lines(header, compact_body, [], budget, "more frontier items: narrow with query or inspect proposals")


def _render_frontier_buckets(header: list[str], buckets: list[tuple[str, str, list[str], list[str]]],
                             counts: list[int]) -> str:
    lines = list(header)
    for (_, heading, _, short_lines), take in zip(buckets, counts):
        lines.append(heading)
        lines.extend(short_lines[:take])
        rest = len(short_lines) - take
        if rest > 0:
            lines.append(f"  … +{rest} more in bucket (filter with query)")
    return "\n".join(lines)


def render_impact(graph: DomainGraph, overlay: Overlay | None, focus_id: str, *,
                  depth: int = 4, budget: int = DEFAULT_BUDGET) -> str:
    """Downstream nodes whose support or mechanism depends on ``focus_id``."""
    budget = _clamp_budget(budget)
    depth = max(1, min(depth, 6))
    cid = graph.resolve_id(focus_id)
    if cid not in graph.nodes:
        raise GraphError("unknown_node", f"graph {graph.graph_id} has no node {focus_id}")
    dist: dict[str, int] = {cid: 0}
    via: dict[str, str] = {}
    queue: deque[str] = deque([cid])
    while queue:
        cur = queue.popleft()
        if dist[cur] >= depth:
            continue
        for e in graph.outgoing(cur):
            if e["state"] in INACTIVE_STATES:
                continue
            espec = graph.edge_types.get(e["type"]) or {}
            if espec.get("polarity") == "positive" or e["type"] in OUTGOING_IMPACT_EDGES:
                nxt = e["to"]
                if nxt not in dist:
                    dist[nxt] = dist[cur] + 1
                    via[nxt] = f"{cur} -[{e['type']}]-> {nxt}"
                    queue.append(nxt)
        for e in graph.incoming(cur):
            if e["state"] in INACTIVE_STATES:
                continue
            if e["type"] in INCOMING_IMPACT_EDGES:
                nxt = e["from"]
                if nxt not in dist:
                    dist[nxt] = dist[cur] + 1
                    via[nxt] = f"{nxt} -[{e['type']}]-> {cur}"
                    queue.append(nxt)
    affected = [nid for nid in dist if nid != cid]
    affected.sort(key=lambda nid: (dist[nid], -graph.degree(nid), nid))
    header = [f"impact of refuting {graph.graph_id}/{cid} ({graph.nodes[cid]['title']}) · "
              f"{len(affected)} downstream nodes (depth<={depth})"]
    if not affected:
        return "\n".join(header + ["no downstream nodes depend on this node"])
    body = [f"hop {dist[nid]} ({via[nid]}): " + _node_line(graph, overlay, graph.nodes[nid], summary=False)
            for nid in affected]
    return _fit_lines(header, body, [], budget, "more impacted nodes")


def render_links(graph: DomainGraph, overlay: Overlay, *, budget: int = DEFAULT_BUDGET) -> str:
    """Bidirectional bridge between this Domain Graph and work maps / claims."""
    budget = _clamp_budget(budget)
    header = [f"links {graph.graph_id} · rev {graph.revision}"]
    body: list[str] = []

    by_task: dict[str, dict[str, list[tuple[str, dict]]]] = {}
    for nid, entries in overlay.node_workmap_links.items():
        for entry in entries:
            by_task.setdefault(entry["task_id"], {}).setdefault(entry["workmap_node"], []).append((nid, entry))

    if by_task:
        body.append(f"## linked work maps ({len(by_task)})")
        for task_id in sorted(by_task):
            wm = overlay.workmaps.get(task_id)
            wstate = "missing" if wm is None else ("closed" if wm.closed else f"open rev {wm.revision}")
            body.append(f"- workmap {task_id} ({wstate}):")
            for w_node, pairs in sorted(by_task[task_id].items()):
                sample = pairs[0][1]
                unique_targets = list(dict.fromkeys(f"{nid}({e['relation']})" for nid, e in pairs))
                targets = ", ".join(unique_targets[:8])
                more = f" +{len(unique_targets) - 8}" if len(unique_targets) > 8 else ""
                flags = []
                if any(e["disputed"] for _, e in pairs):
                    flags.append("!disputed")
                if any(e["sha_stale"] for _, e in pairs):
                    flags.append("!sha_stale")
                fstr = (" " + " ".join(flags)) if flags else ""
                lvl = f" {sample['level']}" if sample["level"] else ""
                body.append(f"  {w_node} [{sample['status']}{lvl}{fstr}] <-> {targets}{more}")
    else:
        body.append("no linked work maps")

    if overlay.claims:
        body.append(f"## linked validated claims ({len(overlay.claims)})")
        for key, c in sorted(overlay.claims.items()):
            body.append(f"- claim:{key} [{c['state']} p={c['confidence']:.2f} {c['level']} fresh={c['freshness']:.2f}] "
                        f"{c['subject']}: {c['claim'][:80]}")

    return _fit_lines(header, body, [], budget, "more links")


def render_proposals(graph: DomainGraph, *, budget: int = DEFAULT_BUDGET, include_resolved: bool = False) -> str:
    """Compact diff of staged worker proposals so the parent can promote without reading full prose."""
    budget = _clamp_budget(budget)
    items = [p for p in graph.proposals.values() if include_resolved or p["status"] == "pending"]
    items.sort(key=lambda p: p["revision"], reverse=True)
    header = [f"proposals {graph.graph_id} · {len(items)} shown (rev {graph.revision})"]
    if not items:
        return "\n".join(header + ["no pending proposals"])
    body: list[str] = []
    for p in items:
        origin = f"{p['workmap_task']}/{p['workmap_node']}" if p.get("workmap_task") else p["author"]
        body.append(f"## {p['id']} [{p['status']}] from {origin} (rev {p['revision']}) — {p['summary']}")
        for warn in p.get("warnings", ()):
            body.append(f"  ! warning: {warn}")
        for op in p["ops"]:
            kind = op["op"]
            if kind == "add_node":
                body.append(f"  + node {op['id']} ({op['type']} {op.get('level', 'V0')}): {op['title']}")
            elif kind == "update_node":
                cur_node = graph.nodes.get(graph.resolve_id(op["id"]))
                detail = _fmt_patch(cur_node, op, {"op", "id"})
                body.append(f"  ~ node {op['id']} ({detail})")
            elif kind == "add_edge":
                body.append(f"  + edge {op['from']} -[{op['type']} {op.get('level', 'V0')}]-> {op['to']}")
            elif kind == "update_edge":
                src = graph.resolve_id(op["from"])
                dst = graph.resolve_id(op["to"])
                espec = graph.edge_types.get(op["type"]) or {}
                if not espec.get("directed", True) and src > dst:
                    src, dst = dst, src
                cur_edge = graph.edges.get((src, dst, op["type"]))
                detail = _fmt_patch(cur_edge, op, {"op", "from", "to", "type"})
                body.append(f"  ~ edge {op['from']} -[{op['type']}]-> {op['to']} ({detail})")
            elif kind == "remove_edge":
                body.append(f"  - edge {op['from']} -[{op['type']}]-> {op['to']}")
    return _fit_lines(header, body, [], budget, "more proposal details")

"""Tests for cross-graph bridge overlay (workmap + claims), subgraph slicing and budgeted views."""
from __future__ import annotations

import hashlib

from src.claims.store import ClaimStore
from src.graphs import bridge, view
from src.graphs.store import GraphStore
from src.workmap.store import WorkmapStore


def _settle_workmap_node(wm: WorkmapStore, task_id: str, node_id: str, text: str, *,
                         status: str = "validated", level: str = "V2", revision_hex: str = "1" * 64,
                         attempt_id: str = "1") -> str:
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    wm.record_prepared(task_id, node_id, contract_revision=revision_hex, attempt_id=attempt_id, complexity=None)
    wm.record_result(
        task_id, node_id, contract_revision=revision_hex, attempt_id=attempt_id, text=text, sha256=sha,
        outcome={"status": status, "level": level, "summary": "Done",
                 "checks": {"passed": 1, "failed": 0, "not_run": 0},
                 "findings": None, "limitations": 0},
        handback="line",
    )
    return sha


def test_lazy_overlay_propagates_workmap_disputes_sha_staleness_and_claims(tmp_path):
    wm = WorkmapStore(tmp_path)
    wm.apply("cancer-run-1", [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Cancer research"},
        {"op": "add_node", "id": "lit-kras", "title": "KRAS combo literature", "risk": "critical"},
        {"op": "add_node", "id": "check-tox", "title": "Check toxicity"},
        {"op": "add_node", "id": "ver-kras", "title": "Verify KRAS lit"},
        {"op": "add_edge", "from": "ver-kras", "to": "lit-kras", "type": "verifies"},
    ])
    sha1 = _settle_workmap_node(wm, "cancer-run-1", "lit-kras", "Initial KRAS findings")
    wm.record_prepared("cancer-run-1", "check-tox", contract_revision="2" * 64, attempt_id="1", complexity=None)

    claims = ClaimStore(tmp_path)
    c_rec = claims.record(subject="KRAS combo", claim="SHP2+KRASi reduces p-ERK rebound",
                          verdict="confirmed", level="V2")
    ckey = c_rec["claim"]["key"]
    # Contradict the claim so it becomes contested.
    claims.record(subject="KRAS combo", claim="SHP2+KRASi reduces p-ERK rebound",
                  verdict="refuted", level="V3")

    gs = GraphStore(tmp_path)
    gs.apply("cancer", [
        {"op": "init", "title": "KRAS Pathways", "preset": "research"},
        {"op": "add_node", "id": "hyp-combo", "type": "hypothesis", "title": "KRASi + SHP2i blocks rebound",
         "level": "V1", "claim_key": ckey, "refs": [f"workmap:cancer-run-1/lit-kras@{sha1[:16]}"]},
        {"op": "add_node", "id": "ev-pos", "type": "evidence", "title": "Cell line synergy", "level": "V2"},
        {"op": "add_node", "id": "ev-neg", "type": "evidence", "title": "Mouse tox", "level": "V1"},
        {"op": "add_node", "id": "gap-dose", "type": "gap", "title": "Max tolerated dose unknown", "state": "open"},
        {"op": "add_edge", "from": "ev-pos", "to": "hyp-combo", "type": "supports", "level": "V2"},
        {"op": "add_edge", "from": "ev-neg", "to": "hyp-combo", "type": "refutes", "level": "V1"},
        {"op": "link_workmap", "task_id": "cancer-run-1", "workmap_node": "check-tox",
         "targets": ["gap-dose"], "relation": "investigates"},
    ])

    # Verifier disputes lit-kras in workmap (high finding).
    wm.record_prepared("cancer-run-1", "ver-kras", contract_revision="3" * 64, attempt_id="1",
                       complexity=None, inputs={"lit-kras": sha1})
    ver_text = "High finding: wrong cohort"
    wm.record_result(
        "cancer-run-1", "ver-kras", contract_revision="3" * 64, attempt_id="1",
        text=ver_text, sha256=hashlib.sha256(ver_text.encode("utf-8")).hexdigest(),
        outcome={"status": "validated", "level": "V2", "summary": "Disputed cohort",
                 "checks": {"passed": 1, "failed": 0, "not_run": 0},
                 "findings": {"high": 1}, "limitations": 0},
        handback="line",
    )
    assert wm.load("cancer-run-1").nodes["lit-kras"]["status"] == "disputed"

    graph = gs.load("cancer")
    ov = bridge.build_overlay(graph, tmp_path)
    assert "contested" in ov.flags_for_node("hyp-combo")
    assert "evidence_disputed" in ov.flags_for_node("hyp-combo")
    assert "unverified_hub" in ov.flags_for_node("hyp-combo")
    assert "open_gap" in ov.flags_for_node("gap-dose")
    assert "active_work" in ov.flags_for_node("gap-dose")
    assert ov.claims[ckey]["state"] == "contested"

    # Reverse lookup from workmap finds cancer/gap-dose.
    rev_hits = bridge.find_workmap_targets(tmp_path, "cancer-run-1", "check-tox")
    assert len(rev_hits) == 1 and rev_hits[0]["graph_id"] == "cancer"
    assert rev_hits[0]["nodes"][0]["id"] == "gap-dose"

    # Frontier, links, overview, focus, node views render cleanly within budget.
    frontier_text = view.render_frontier(graph, ov, budget=2_000)
    assert len(frontier_text) <= 2_000
    assert "contested" in frontier_text and "evidence disputed" in frontier_text and "gap-dose" in frontier_text

    links_text = view.render_links(graph, ov, budget=2_000)
    assert "cancer-run-1" in links_text and "!disputed" in links_text and "check-tox" in links_text

    slice_text = bridge.slice_subgraph(graph, ["hyp-combo"], depth=1, budget=2_000, overlay=ov)
    assert "!CONTESTED" in slice_text and "!EVIDENCE_DISPUTED" in slice_text and "Treat [V0]/[proposed]" in slice_text


def test_impact_respects_edge_direction_and_survives_cycles(tmp_path):
    gs = GraphStore(tmp_path)
    gs.apply("bio", [
        {"op": "init", "title": "Feedback Loop", "preset": "research"},
        {"op": "add_node", "id": "a", "type": "mechanism", "title": "Node A"},
        {"op": "add_node", "id": "b", "type": "hypothesis", "title": "Node B"},
        {"op": "add_node", "id": "c", "type": "intervention", "title": "Node C"},
        {"op": "add_node", "id": "base", "type": "entity", "title": "Base Fact"},
        # Cycle a <-> b via activates, plus c depends_on b, plus b depends_on base.
        {"op": "add_edge", "from": "a", "to": "b", "type": "activates"},
        {"op": "add_edge", "from": "b", "to": "a", "type": "activates"},
        {"op": "add_edge", "from": "c", "to": "b", "type": "depends_on"},
        {"op": "add_edge", "from": "b", "to": "base", "type": "depends_on"},
    ])
    g = gs.load("bio")
    # Refuting base undermines b (which depends_on base), which undermines c (depends_on b) and a (b activates a).
    imp_base = view.render_impact(g, None, "base", depth=4)
    assert "b:" in imp_base and "c:" in imp_base and "a:" in imp_base

    # Refuting c (which depends_on b) must NOT claim base or b is undermined.
    imp_c = view.render_impact(g, None, "c", depth=4)
    assert "no downstream nodes depend on this node" in imp_c


def test_views_enforce_strict_budget_and_since_delta(tmp_path):
    gs = GraphStore(tmp_path)
    ops = [{"op": "init", "title": "Large Graph", "preset": "research"}]
    for i in range(40):
        ops.append({"op": "add_node", "id": f"n-{i}", "type": "entity",
                    "title": f"Entity number {i}", "summary": "x" * 120})
    gs.apply("large", ops)
    gs.apply("large", [{"op": "add_node", "id": "fresh", "type": "hypothesis", "title": "Just added"}])
    g = gs.load("large")

    overview = view.render_overview(g, None, budget=900)
    assert len(overview) <= 900
    assert "more nodes" in overview

    delta = view.render_overview(g, None, budget=1500, since=41)
    assert "changed after rev 41: 1 of 41 nodes" in delta
    assert "fresh:" in delta and "n-0:" not in delta


def test_balanced_frontier_query_filtering_and_high_degree_focus(tmp_path):
    gs = GraphStore(tmp_path)
    ops = [{"op": "init", "title": "Large Research", "preset": "research"}]
    ops.append({"op": "add_node", "id": "hub", "type": "hypothesis", "title": "Central hub",
                "summary": "Core hypothesis", "level": "V1", "attrs": {"axis": "S1"}})
    for i in range(20):
        ops.append({"op": "add_node", "id": f"c-{i:02d}", "type": "hypothesis",
                    "title": f"Contested card {i} with long title",
                    "summary": "Detailed summary " * 14,
                    "state": "contested", "level": "V2",
                    "attrs": {"axis": "S3" if i % 2 == 0 else "S4"},
                    "refs": [f"nct:NCT0000{i:04d}"]})
        ops.append({"op": "add_edge", "from": f"c-{i:02d}", "to": "hub", "type": "correlates"})
    ops.append({"op": "add_node", "id": "gap-1", "type": "gap", "title": "Missing cohort data",
                "state": "open", "attrs": {"axis": "S3"}})
    gs.apply("big-research", ops)
    gs.apply("big-research", [
        {"op": "add_node", "id": "prop-1", "type": "evidence", "title": "Fresh trial"},
    ], propose=True, proposal_meta={"author": "deep_researcher", "summary": "Trial patch"})

    g = gs.load("big-research")
    ov = bridge.build_overlay(g, tmp_path)

    # Even at a tight budget, frontier balances buckets so pending proposals and open gaps are visible.
    fr = view.render_frontier(g, ov, budget=1_600)
    assert len(fr) <= 1_600
    assert "buckets:" in fr
    assert "## contested" in fr and "## open gaps" in fr and "## pending worker proposals" in fr
    assert "Trial patch" in fr

    # Query filtering slices by domain attr, state and free text.
    s3 = view.render_overview(g, ov, budget=2_500, query="axis=S3 state=contested")
    assert "filter 'axis=S3 state=contested': 10 matching nodes" in s3
    text_hit = view.render_overview(g, ov, budget=2_000, query="cohort")
    assert "gap-1:" in text_hit and "1 matching nodes" in text_hit

    # Focus on 20-neighbor hub compacts neighbor summaries so direct neighbors remain visible.
    foc = view.render_focus(g, ov, "hub", depth=1, budget=2_500)
    assert len(foc) <= 2_500
    assert "hop 1:" in foc and foc.count("hop 1:") >= 10


def test_coderabbit_r1_bridge_and_view_fixes(tmp_path):
    wm = WorkmapStore(tmp_path)
    wm.apply("t-pin", [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Goal"},
        {"op": "add_node", "id": "s1", "title": "Stage 1"},
    ])
    sha1 = _settle_workmap_node(wm, "t-pin", "s1", "First result")
    # Re-prepare and settle s1 with a newer result sha2.
    wm.apply("t-pin", [{"op": "update_node", "id": "s1", "status": "planned"}])
    sha2 = _settle_workmap_node(wm, "t-pin", "s1", "Updated result", revision_hex="9" * 64, attempt_id="2")
    assert sha1 != sha2

    gs = GraphStore(tmp_path)
    gs.apply("g-pin", [
        {"op": "init", "title": "Pin", "preset": "research"},
        {"op": "add_node", "id": "n1", "type": "hypothesis", "title": "Pinned hyp",
         "refs": [f"workmap:t-pin/s1@{sha1[:16]}"]},
        {"op": "add_node", "id": "n2", "type": "evidence", "title": "Ev"},
        {"op": "add_edge", "from": "n2", "to": "n1", "type": "supports", "refs": ["pmid:99887766"]},
        # Unpinned explicit produces link must NOT mask the stale pinned ref on n1.
        {"op": "link_workmap", "task_id": "t-pin", "workmap_node": "s1",
         "targets": ["n1"], "relation": "produces"},
    ])
    g = gs.load("g-pin")
    ov = bridge.build_overlay(g, tmp_path)
    assert "evidence_stale" in ov.flags_for_node("n1")

    # Worker slice includes edge provenance refs.
    sl = bridge.slice_subgraph(g, ["n1"], depth=1, overlay=ov)
    assert "pmid:99887766" in sl

    # Clean frontier with a very long query strictly stays within budget=500.
    long_q = "axis=" + ("x" * 600)
    clean_fr = view.render_frontier(g, ov, budget=500, query=long_q)
    assert len(clean_fr) <= 500
    assert "frontier is clean" in clean_fr

    # Proposal diff shows proposed and previous values for both update_node and update_edge.
    gs.apply("g-pin", [
        {"op": "update_node", "id": "n1", "state": "refuted", "level": "V2"},
        {"op": "update_edge", "from": "n2", "to": "n1", "type": "supports", "state": "contested", "weight": 0.25},
    ], propose=True, proposal_meta={"author": "verifier", "summary": "Challenge n1"})
    pview = view.render_proposals(gs.load("g-pin"))
    assert "state=open->refuted" in pview and "level=V0->V2" in pview
    assert "state=open->contested" in pview and "weight=None->0.25" in pview

    # Escaped characters in long query still keep clean-state message within budget=500.
    esc_fr = view.render_frontier(g, ov, budget=500, query="\x00" * 600)
    assert len(esc_fr) <= 500
    assert "frontier is clean" in esc_fr

    # render_links aggregates !sha_stale across unpinned+pinned entries and deduplicates target labels.
    links_txt = view.render_links(g, ov, budget=2_000)
    assert "!sha_stale" in links_txt
    assert links_txt.count("n1(produces)") == 1

    # build_overlay propagates claim flags attached solely via refs[] (not just primary claim_key).
    claims = ClaimStore(tmp_path)
    c1 = claims.record(subject="S1", claim="Primary claim", verdict="confirmed", level="V2")["claim"]["key"]
    c2 = claims.record(subject="S2", claim="Secondary refuted claim", verdict="refuted", level="V2")["claim"]["key"]
    gs.apply("g-pin", [
        {"op": "update_node", "id": "n2", "claim_key": c1, "add_refs": [f"claim:{c2}"]},
    ])
    ov2 = bridge.build_overlay(gs.load("g-pin"), tmp_path)
    assert "evidence_disputed" in ov2.flags_for_node("n2")

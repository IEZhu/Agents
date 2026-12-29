"""Unit tests for the append-only Domain Graph store, two-layer schema, merges and staged proposals."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.graphs.store import (GraphError, GraphStore, MAX_EDGE_TYPES, MAX_NODE_TYPES, SCHEMA_PRESETS)


def test_init_with_preset_and_custom_schema_enforcement(tmp_path):
    store = GraphStore(tmp_path)
    res = store.apply("cancer-kras", [
        {"op": "init", "title": "KRAS Resistance Map", "preset": "research",
         "node_types": {"biomarker": {"role": "observation", "required_attrs": ["assay"]}}},
        {"op": "add_node", "id": "kras-g12c", "type": "entity", "title": "KRAS G12C",
         "aliases": ["KRAS(G12C)"], "level": "V2"},
        {"op": "add_node", "id": "p-erk", "type": "biomarker", "title": "p-ERK rebound",
         "attrs": {"assay": "western-blot"}, "level": "V1"},
        {"op": "add_edge", "from": "kras-g12c", "to": "p-erk", "type": "activates", "level": "V2"},
    ], expected_revision=0)
    assert res["status"] == "applied"
    assert res["revision"] == 4
    assert res["node_count"] == 2 and res["edge_count"] == 1

    # Undeclared node type is refused with declared types listed.
    with pytest.raises(GraphError) as err:
        store.apply("cancer-kras", [{"op": "add_node", "id": "x", "type": "unicorn", "title": "X"}])
    assert err.value.code == "unknown_node_type"
    assert "biomarker" in str(err.value)

    # Undeclared edge type is refused.
    with pytest.raises(GraphError) as err:
        store.apply("cancer-kras", [{"op": "add_edge", "from": "kras-g12c", "to": "p-erk", "type": "blocks"}])
    assert err.value.code == "unknown_edge_type"
    assert "inhibits" in str(err.value)

    # Required attribute enforcement.
    with pytest.raises(GraphError) as err:
        store.apply("cancer-kras", [{"op": "add_node", "id": "b2", "type": "biomarker", "title": "Missing assay"}])
    assert err.value.code == "missing_attr"

    # Network topology allows biological feedback cycles (p-erk -> kras-g12c -> p-erk).
    cyc = store.apply("cancer-kras", [
        {"op": "add_edge", "from": "p-erk", "to": "kras-g12c", "type": "inhibits", "summary": "negative feedback"},
    ])
    assert cyc["edge_count"] == 2


def test_dag_topology_rejects_cycles_and_custom_schema_caps(tmp_path):
    store = GraphStore(tmp_path)
    store.apply("arg-1", [
        {"op": "init", "title": "Treatment Decision Argument", "preset": "argument"},
        {"op": "add_node", "id": "t1", "type": "thesis", "title": "Combo beats mono"},
        {"op": "add_node", "id": "c1", "type": "claim", "title": "Lower relapse"},
        {"op": "add_edge", "from": "c1", "to": "t1", "type": "supports"},
    ])
    with pytest.raises(GraphError) as err:
        store.apply("arg-1", [{"op": "add_edge", "from": "t1", "to": "c1", "type": "supports"}])
    assert err.value.code == "cycle"

    # Custom schema enforces MAX_NODE_TYPES / MAX_EDGE_TYPES.
    too_many_nodes = [f"nt{i}" for i in range(MAX_NODE_TYPES + 1)]
    with pytest.raises(GraphError) as err:
        store.apply("big", [{"op": "init", "title": "Too many", "node_types": too_many_nodes, "edge_types": ["rel"]}])
    assert err.value.code == "invalid_request"
    too_many_edges = [f"et{i}" for i in range(MAX_EDGE_TYPES + 1)]
    with pytest.raises(GraphError) as err:
        store.apply("big", [{"op": "init", "title": "Too many", "node_types": ["n"], "edge_types": too_many_edges}])
    assert err.value.code == "invalid_request"
    assert set(SCHEMA_PRESETS) == {"research", "causal", "argument", "architecture"}


def test_duplicate_protection_and_merge_nodes_rewires_and_redirects(tmp_path):
    store = GraphStore(tmp_path)
    store.apply("g1", [
        {"op": "init", "title": "Oncology", "preset": "research"},
        {"op": "add_node", "id": "kras-g12c", "type": "entity", "title": "KRAS G12C", "level": "V1"},
        {"op": "add_node", "id": "sotorasib", "type": "intervention", "title": "Sotorasib", "level": "V2"},
        {"op": "add_edge", "from": "sotorasib", "to": "kras-g12c", "type": "inhibits", "level": "V2"},
    ])
    # Normalized duplicate title of same type is rejected by default.
    with pytest.raises(GraphError) as err:
        store.apply("g1", [{"op": "add_node", "id": "kras_dup", "type": "entity", "title": "kras-g12c"}])
    assert err.value.code == "duplicate_node"
    assert "kras-g12c" in str(err.value)

    # Opt-in duplicate created, linked to workmap, then merged cleanly.
    store.apply("g1", [
        {"op": "add_node", "id": "kras-dup", "type": "entity", "title": "KRAS G12C mutation",
         "level": "V3", "attrs": {"exon": 2}, "refs": ["pmid:12345"]},
        {"op": "add_node", "id": "hyp-1", "type": "hypothesis", "title": "RTK bypass"},
        {"op": "add_edge", "from": "kras-dup", "to": "hyp-1", "type": "causes"},
        {"op": "link_workmap", "task_id": "t1", "workmap_node": "stage-a", "targets": ["kras-dup"],
         "relation": "investigates"},
        {"op": "merge_nodes", "source": "kras-dup", "target": "kras-g12c", "reason": "same mutation"},
    ])
    g = store.load("g1")
    assert "kras-dup" not in g.nodes
    assert g.resolve_id("kras-dup") == "kras-g12c"
    target = g.nodes["kras-g12c"]
    assert target["level"] == "V3"  # kept strongest level
    assert target["attrs"]["exon"] == 2
    assert "pmid:12345" in target["refs"]
    assert ("kras-g12c", "hyp-1", "causes") in g.edges
    assert g.workmap_links[0]["targets"] == ["kras-g12c"]

    # Updating the old merged ID follows redirect cleanly; re-creating it fails with node_merged.
    store.apply("g1", [{"op": "update_node", "id": "kras-dup", "summary": "Updated through redirect"}])
    assert store.load("g1").nodes["kras-g12c"]["summary"] == "Updated through redirect"
    with pytest.raises(GraphError) as err:
        store.apply("g1", [{"op": "add_node", "id": "kras-dup", "type": "entity", "title": "Fresh"}])
    assert err.value.code == "node_merged"


def test_staged_proposals_do_not_mutate_canonical_until_accepted(tmp_path):
    store = GraphStore(tmp_path)
    store.apply("g1", [
        {"op": "init", "title": "Oncology", "preset": "research"},
        {"op": "add_node", "id": "hyp-1", "type": "hypothesis", "title": "SHP2 synergy", "level": "V3",
         "state": "supported"},
    ])
    staged = store.apply("g1", [
        {"op": "add_node", "id": "ev-trial", "type": "evidence", "title": "Phase 1b trial"},
        {"op": "add_edge", "from": "ev-trial", "to": "hyp-1", "type": "refutes", "summary": "toxicity limit"},
        {"op": "update_node", "id": "hyp-1", "state": "contested"},
    ], propose=True, proposal_meta={
        "author": "deep_researcher", "workmap_task": "t-cancer", "workmap_node": "lit-shp2",
        "result_sha256": "a" * 64, "default_level": "V2", "summary": "SHP2 trial safety findings",
    })
    assert staged["status"] == "proposed"
    pid = staged["proposal_id"]
    assert staged["warnings"] == ["modifies V3 canonical node hyp-1"]

    # Canonical state is untouched while proposal is pending.
    mid = store.load("g1")
    assert "ev-trial" not in mid.nodes
    assert mid.nodes["hyp-1"]["state"] == "supported"
    assert mid.proposals[pid]["status"] == "pending"

    # Non-proposal ops (e.g. archive) are rejected in proposal mode.
    with pytest.raises(GraphError) as err:
        store.apply("g1", [{"op": "archive"}], propose=True)
    assert err.value.code == "proposal_op_forbidden"

    # Accept proposal promotes nodes/edges atomically with workmap provenance and link.
    accepted = store.apply("g1", [{"op": "accept_proposal", "proposal_id": pid, "note": "Reviewed"}])
    assert accepted["status"] == "applied"
    after = store.load("g1")
    assert after.proposals[pid]["status"] == "accepted"
    assert "ev-trial" in after.nodes
    assert after.nodes["ev-trial"]["level"] == "V2"
    assert any(r.startswith("workmap:t-cancer/lit-shp2@") for r in after.nodes["ev-trial"]["refs"])
    assert after.nodes["hyp-1"]["state"] == "contested"
    assert any(link["task_id"] == "t-cancer" and link["workmap_node"] == "lit-shp2"
               and link["relation"] == "produces" for link in after.workmap_links)


def test_atomic_rollback_revision_conflict_torn_line_and_symlink_refusal(tmp_path):
    store = GraphStore(tmp_path)
    store.apply("g1", [{"op": "init", "title": "G1", "preset": "research"}])

    # Mid-batch error applies nothing.
    with pytest.raises(GraphError):
        store.apply("g1", [
            {"op": "add_node", "id": "ok-node", "type": "entity", "title": "OK"},
            {"op": "add_node", "id": "bad", "type": "nope", "title": "Bad"},
        ])
    assert "ok-node" not in store.load("g1").nodes

    # Stale expected_revision refused.
    with pytest.raises(GraphError) as err:
        store.apply("g1", [{"op": "add_node", "id": "n1", "type": "entity", "title": "N1"}], expected_revision=0)
    assert err.value.code == "revision_conflict"

    # Torn trailing line is ignored and next write lands on a fresh line.
    log = tmp_path / "data" / "graphs" / store._file_name("g1")
    with open(log, "ab") as fh:
        fh.write(b'{"v": 1, "graph_id": "g1", "rev": 2, "commit": 3')  # torn, no newline
    assert store.load("g1").revision == 1
    store.apply("g1", [{"op": "add_node", "id": "n1", "type": "entity", "title": "N1"}])
    assert "n1" in store.load("g1").nodes

    # Symlinked data/graphs directory is refused.
    other = tmp_path / "other"
    other.mkdir()
    target = tmp_path / "real_dir"
    target.mkdir()
    (other / "data").mkdir()
    os.symlink(target, other / "data" / "graphs", target_is_directory=True)
    with pytest.raises(GraphError) as err:
        GraphStore(other).apply("x", [{"op": "init", "title": "X", "preset": "research"}])
    assert err.value.code == "unsafe_store"


def test_self_review_regressions_merge_undirected_booleans_and_foreign_files(tmp_path):
    store = GraphStore(tmp_path)
    store.apply("g-reg", [
        {"op": "init", "title": "Regressions", "preset": "research"},
        {"op": "add_node", "id": "a-node", "type": "entity", "title": "Node A"},
        {"op": "add_node", "id": "m-node", "type": "entity", "title": "Node M"},
        {"op": "add_node", "id": "z-node", "type": "entity", "title": "Node Z"},
        {"op": "add_edge", "from": "a-node", "to": "z-node", "type": "correlates", "summary": "undirected"},
    ])
    # Merging z-node into m-node or a-node into z-node must keep undirected edge canonicalized (from < to).
    store.apply("g-reg", [
        {"op": "add_node", "id": "b-node", "type": "entity", "title": "Node B"},
        {"op": "add_edge", "from": "b-node", "to": "z-node", "type": "correlates"},
        {"op": "merge_nodes", "source": "b-node", "target": "m-node"},
    ])
    loaded = store.load("g-reg")
    assert ("m-node", "z-node", "correlates") in loaded.edges
    # Now merge a-node into z-node? No, merge z-node into c-node (so m-node > c-node -> must flip to (c-node, m-node)).
    store.apply("g-reg", [
        {"op": "add_node", "id": "c-node", "type": "entity", "title": "Node C"},
        {"op": "merge_nodes", "source": "z-node", "target": "c-node"},
    ])
    loaded = store.load("g-reg")
    assert ("c-node", "m-node", "correlates") in loaded.edges
    assert ("m-node", "c-node", "correlates") not in loaded.edges
    # update_edge and remove_edge find the canonicalized undirected edge regardless of arg order.
    store.apply("g-reg", [
        {"op": "update_edge", "from": "m-node", "to": "c-node", "type": "correlates", "summary": "updated"},
        {"op": "remove_edge", "from": "m-node", "to": "c-node", "type": "correlates"},
    ])
    assert ("c-node", "m-node", "correlates") not in store.load("g-reg").edges

    # Cannot flip directed on an edge type while edges of that type exist.
    store.apply("g-reg", [{"op": "add_edge", "from": "a-node", "to": "m-node", "type": "supports"}])
    with pytest.raises(GraphError) as err:
        store.apply("g-reg", [{"op": "define_edge_type", "name": "supports", "directed": False}])
    assert err.value.code == "invalid_transition"

    # Cannot pass both refs and add_refs on update_edge.
    with pytest.raises(GraphError) as err:
        store.apply("g-reg", [{"op": "update_edge", "from": "a-node", "to": "m-node", "type": "supports",
                               "refs": ["doi:10.1/a"], "add_refs": ["doi:10.1/b"]}])
    assert err.value.code == "invalid_request"

    # Non-boolean schema/op flags are refused instead of coerced.
    with pytest.raises(GraphError) as err:
        store.apply("g-reg", [{"op": "define_node_type", "name": "custom", "deprecated": "false"}])
    assert err.value.code == "invalid_request"
    with pytest.raises(GraphError) as err:
        store.apply("g-reg", [{"op": "add_node", "id": "dup", "type": "entity", "title": "Node A",
                               "allow_similar_title": "false"}])
    assert err.value.code == "invalid_request"

    # Proposal with full refs refuses rather than silently dropping server provenance.
    full_refs = [f"doi:10.1/{i}" for i in range(12)]
    with pytest.raises(GraphError) as err:
        store.apply("g-reg", [{"op": "add_node", "id": "packed", "type": "entity", "title": "Packed",
                               "refs": full_refs}],
                    propose=True, proposal_meta={"workmap_task": "t1", "workmap_node": "s1"})
    assert err.value.code == "invalid_request"

    # Non-dict JSON lines in the log are skipped cleanly, and foreign-named files are skipped by list_graphs.
    log_path = store._file_path("g-reg")
    with open(log_path, "ab") as fh:
        fh.write(b"[1, 2, 3]\n")
    assert store.load("g-reg").graph_id == "g-reg"
    foreign = store.directory / "0000000000000000.jsonl"
    foreign.write_bytes(log_path.read_bytes())
    listed, total = store.list_graphs()
    assert total == 2
    assert [g.graph_id for g in listed] == ["g-reg"]

    # link_workmap replay preserves node["changed"].
    res = store.apply("g-reg", [
        {"op": "link_workmap", "task_id": "t1", "workmap_node": "s1",
         "targets": ["a-node"], "relation": "produces", "sha256": "a" * 16},
    ])
    assert store.load("g-reg").nodes["a-node"]["changed"] == res["revision"]

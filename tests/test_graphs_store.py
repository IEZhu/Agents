"""Unit tests for the append-only Domain Graph store, two-layer schema, merges and staged proposals."""
from __future__ import annotations

import json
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


def test_coderabbit_r1_store_invariants(tmp_path):
    store = GraphStore(tmp_path)

    # 1. Event payload snapshot: init + define_node_type + link_workmap + merge_nodes in one batch.
    store.apply("g-snap", [
        {"op": "init", "title": "Snap", "preset": "research"},
        {"op": "define_node_type", "name": "biomarker", "label": "Biomarker", "role": "entity"},
        {"op": "add_node", "id": "src-n", "type": "entity", "title": "Source"},
        {"op": "add_node", "id": "dst-n", "type": "entity", "title": "Target"},
        {"op": "link_workmap", "task_id": "t1", "workmap_node": "s1", "targets": ["src-n"], "relation": "investigates"},
        {"op": "merge_nodes", "source": "src-n", "target": "dst-n"},
    ])
    raw_lines = [json.loads(line) for line in store._file_path("g-snap").read_text(encoding="utf-8").splitlines() if line]
    assert "biomarker" not in raw_lines[0]["node_types"]
    assert raw_lines[4]["link"]["targets"] == ["src-n"]
    replayed = store.load("g-snap")
    assert "biomarker" in replayed.node_types and replayed.workmap_links[0]["targets"] == ["dst-n"]

    # 2. Torn complete JSON line from an incomplete batch sharing commit revision is never merged into retry.
    store.apply("g-torn", [{"op": "init", "title": "Torn", "preset": "research"}])
    log = store._file_path("g-torn")
    abandoned = {
        "v": 1, "graph_id": "g-torn", "rev": 2, "commit": 3, "batch": "abandoned001",
        "at": "2026-12-29T07:00:00Z", "op": "add_node",
        "node": {"id": "ghost", "type": "entity", "title": "Ghost", "summary": "", "state": "open",
                 "level": "V0", "reason": None, "aliases": [], "attrs": {}, "refs": [],
                 "claim_key": None, "changed": 2, "created": "2026-12-29T07:00:00Z",
                 "updated": "2026-12-29T07:00:00Z"},
    }
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(abandoned) + "\n")
    # Also simulate a legacy record with no batch id.
    abandoned_legacy = dict(abandoned)
    abandoned_legacy.pop("batch")
    abandoned_legacy["node"] = {**abandoned["node"], "id": "ghost2", "title": "Ghost 2"}
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(abandoned_legacy) + "\n")
    assert store.load("g-torn").revision == 1
    store.apply("g-torn", [
        {"op": "add_node", "id": "real-a", "type": "entity", "title": "Real A"},
        {"op": "add_node", "id": "real-b", "type": "entity", "title": "Real B"},
    ])
    loaded_torn = store.load("g-torn")
    assert loaded_torn.revision == 3
    assert "real-a" in loaded_torn.nodes and "real-b" in loaded_torn.nodes
    assert "ghost" not in loaded_torn.nodes and "ghost2" not in loaded_torn.nodes

    # 3. add_node rejects ID colliding with an existing node's alias.
    store.apply("g-dup", [
        {"op": "init", "title": "Dup", "preset": "research"},
        {"op": "add_node", "id": "alpha", "type": "entity", "title": "Alpha", "aliases": ["beta"]},
        {"op": "add_node", "id": "gamma", "type": "hypothesis", "title": "Alpha"},
    ])
    with pytest.raises(GraphError) as err:
        store.apply("g-dup", [{"op": "add_node", "id": "beta", "type": "entity", "title": "Beta"}])
    assert err.value.code == "duplicate_alias"

    # 4. update_node enforces duplicate-title protection on title and type changes unless allowed.
    store.apply("g-dup", [{"op": "add_node", "id": "delta", "type": "entity", "title": "Delta"}])
    with pytest.raises(GraphError) as err:
        store.apply("g-dup", [{"op": "update_node", "id": "delta", "title": "alpha"}])
    assert err.value.code == "duplicate_node"
    with pytest.raises(GraphError) as err:
        store.apply("g-dup", [{"op": "update_node", "id": "gamma", "type": "entity"}])
    assert err.value.code == "duplicate_node"
    store.apply("g-dup", [{"op": "update_node", "id": "delta", "title": "alpha", "allow_similar_title": True}])
    assert store.load("g-dup").nodes["delta"]["title"] == "alpha"

    # 5. link_workmap refuses silently dropping targets beyond TARGETS_MAX (25).
    ops = [{"op": "init", "title": "Many", "preset": "research"}] + [
        {"op": "add_node", "id": f"n-{i:02d}", "type": "entity", "title": f"Node {i}"}
        for i in range(26)
    ]
    store.apply("g-lim", ops)
    store.apply("g-lim", [{"op": "link_workmap", "task_id": "t1", "workmap_node": "s1",
                           "targets": [f"n-{i:02d}" for i in range(25)], "relation": "investigates"}])
    with pytest.raises(GraphError) as err:
        store.apply("g-lim", [{"op": "link_workmap", "task_id": "t1", "workmap_node": "s1",
                               "targets": ["n-25"], "relation": "investigates"}])
    assert err.value.code == "invalid_request"

    # 6. Proposal update_edge with replacement refs injects provenance into refs (not add_refs).
    store.apply("g-dup", [{"op": "add_edge", "from": "alpha", "to": "delta", "type": "supports"}])
    prop = store.apply("g-dup", [
        {"op": "update_edge", "from": "alpha", "to": "delta", "type": "supports",
         "refs": ["doi:10.1/new"], "state": "supported"},
    ], propose=True, proposal_meta={"workmap_task": "t1", "workmap_node": "s1", "default_level": "V2"})
    assert prop["status"] == "proposed"
    # Works even with empty provenance_refs and non-empty default_level.
    prop2 = store.apply("g-dup", [
        {"op": "update_edge", "from": "alpha", "to": "delta", "type": "supports",
         "refs": ["doi:10.1/other"]},
    ], propose=True, proposal_meta={"default_level": "V2"})
    assert prop2["status"] == "proposed"
    # Explicit refs + add_refs is still rejected.
    with pytest.raises(GraphError) as err:
        store.apply("g-dup", [
            {"op": "update_edge", "from": "alpha", "to": "delta", "type": "supports",
             "refs": ["doi:10.1/a"], "add_refs": ["doi:10.1/b"]},
        ], propose=True, proposal_meta={"workmap_task": "t1", "workmap_node": "s1"})
    assert err.value.code == "invalid_request"
    accepted = store.apply("g-dup", [{"op": "accept_proposal", "proposal_id": prop["proposal_id"]}])
    assert accepted["status"] == "applied"
    edge = store.load("g-dup").edges[("alpha", "delta", "supports")]
    assert "doi:10.1/new" in edge["refs"] and "workmap:t1/s1" in edge["refs"]


def test_r2_schema_merge_refs_and_merge_nodes_preservation(tmp_path):
    store = GraphStore(tmp_path)
    store.apply("g-r2", [
        {"op": "init", "title": "R2", "preset": "research",
         "node_types": {"assay": {"label": "Assay", "role": "observation", "required_attrs": ["method"]}}},
        {"op": "add_node", "id": "a", "type": "entity", "title": "A"},
        {"op": "add_node", "id": "b", "type": "entity", "title": "B"},
        {"op": "add_node", "id": "c", "type": "entity", "title": "C"},
        {"op": "add_node", "id": "d", "type": "entity", "title": "D"},
        {"op": "add_edge", "from": "a", "to": "b", "type": "correlates"},
        {"op": "add_edge", "from": "a", "to": "c", "type": "refutes", "summary": "Untouched refutes"},
    ])
    # 1. Deprecating correlates preserves directed=False (no invalid_transition); relabeling refutes keeps polarity=negative.
    store.apply("g-r2", [
        {"op": "define_edge_type", "name": "correlates", "deprecated": True},
        {"op": "define_edge_type", "name": "refutes", "label": "Contradicts"},
        {"op": "define_node_type", "name": "assay", "label": "Lab Assay"},
    ])
    loaded = store.load("g-r2")
    assert loaded.edge_types["correlates"]["directed"] is False and loaded.edge_types["correlates"]["deprecated"] is True
    assert loaded.edge_types["refutes"]["polarity"] == "negative" and loaded.edge_types["refutes"]["label"] == "Contradicts"
    assert loaded.node_types["assay"]["role"] == "observation" and loaded.node_types["assay"]["required_attrs"] == ["method"]

    # 2. accept_proposal does NOT append duplicate @16hex and @64hex workmap refs onto touched nodes.
    full_sha = "abcdef0123456789" * 4
    prop = store.apply("g-r2", [
        {"op": "add_node", "id": "p-node", "type": "evidence", "title": "From worker"},
    ], propose=True, proposal_meta={"workmap_task": "t-w", "workmap_node": "s-w", "result_sha256": full_sha})
    store.apply("g-r2", [{"op": "accept_proposal", "proposal_id": prop["proposal_id"]}])
    p_refs = [r for r in store.load("g-r2").nodes["p-node"]["refs"] if r.startswith("workmap:t-w/s-w")]
    assert len(p_refs) == 1 and p_refs[0] == f"workmap:t-w/s-w@{full_sha[:16]}"

    # 3. merge_nodes leaves untouched edge changed/updated alone and preserves colliding edge metadata.
    untouched_before = store.load("g-r2").edges[("a", "c", "refutes")]["changed"]
    store.apply("g-r2", [
        {"op": "add_edge", "from": "b", "to": "d", "type": "supports", "summary": "Src summary",
         "claim_key": "1111222233334444", "weight": 0.75, "state": "contested"},
        {"op": "add_edge", "from": "c", "to": "d", "type": "supports", "state": "open", "level": "V1"},
    ])
    store.apply("g-r2", [{"op": "merge_nodes", "source": "b", "target": "c"}])
    after = store.load("g-r2")
    assert after.edges[("a", "c", "refutes")]["changed"] == untouched_before
    merged_edge = after.edges[("c", "d", "supports")]
    assert merged_edge["claim_key"] == "1111222233334444"
    assert merged_edge["summary"] == "Src summary"
    assert merged_edge["weight"] == 0.75
    assert merged_edge["state"] == "contested"

    # 4. update_node/update_edge backfill claim_key when claim: ref is added via add_refs.
    store.apply("g-r2", [
        {"op": "update_node", "id": "d", "add_refs": ["claim:aaaa1111bbbb2222"]},
        {"op": "update_edge", "from": "a", "to": "c", "type": "refutes", "add_refs": ["claim:cccc3333dddd4444"]},
    ])
    after2 = store.load("g-r2")
    assert after2.nodes["d"]["claim_key"] == "aaaa1111bbbb2222"
    assert after2.edges[("a", "c", "refutes")]["claim_key"] == "cccc3333dddd4444"

    # 5. merge_nodes colliding supported vs refuted edges promotes the merged edge to contested.
    store.apply("g-r2", [
        {"op": "add_node", "id": "e1", "type": "entity", "title": "E1"},
        {"op": "add_node", "id": "e2", "type": "entity", "title": "E2"},
        {"op": "add_edge", "from": "e1", "to": "d", "type": "causes", "state": "supported"},
        {"op": "add_edge", "from": "e2", "to": "d", "type": "causes", "state": "refuted"},
        {"op": "merge_nodes", "source": "e1", "target": "e2"},
    ])
    assert store.load("g-r2").edges[("e2", "d", "causes")]["state"] == "contested"

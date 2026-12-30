"""Project-relative, Git-tracked storage and merge-safe JSONL folding for Work maps and Domain Graphs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from src import graph_storage, safe_store
import src.server as server
from src.artifacts.service import ArtifactService
from src.claims.store import ClaimStore
from src.daemon.app import create_app
from src.daemon.workspaces import ClientContext, WorkspaceRegistry
from src.engine import config as engine_config
from src.engine import subagent_exchange
from src.graphs import bridge as graph_bridge
from src.graphs import web as graphs_web
from src.graphs.store import GraphError, GraphStore, fold_records, graph_key
from src.safe_store import StoreError, UnsafeStore
from src.workmap import failure_report
from src.workmap import view as workmap_view
from src.workmap import web as workmap_web
from src.workmap.store import WorkMap, WorkmapError, WorkmapStore, map_key

TOKEN = "t" * 48
UI = {"X-Agents-UI": "1", "Origin": "http://127.0.0.1:8765"}


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "bot@example.test",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "bot@example.test",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", check=check
    )


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    exchange = tmp_path / "_exchange"
    exchange.mkdir()
    monkeypatch.setattr(subagent_exchange, "exchange_dir", lambda: exchange)
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


def test_default_storage_stays_local_and_gitignored(tmp_path):
    wm = WorkmapStore(tmp_path)
    dg = GraphStore(tmp_path)
    w_res = wm.apply("local-task", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Local"}])
    g_res = dg.apply("local-graph", [
        {"op": "init", "title": "Local", "preset": "research"},
        {"op": "add_node", "id": "n1", "type": "entity", "title": "Entity"},
    ])
    assert w_res == {"status": "applied", "task_id": "local-task", "revision": 2, "changed": ["goal"]}
    assert g_res["git_tracked"] is False and g_res["location"] == f"data/graphs/{graph_key('local-graph')}.jsonl"
    assert not (tmp_path / graph_storage.CONFIG_FILE).exists()
    assert (tmp_path / "data" / "workmap" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert (tmp_path / "data" / "graphs" / ".gitignore").read_text(encoding="utf-8") == "*\n"


@pytest.mark.asyncio
async def test_project_dir_tracks_both_graphs_and_ignores_results_in_real_git(served):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    _git(served, "init", "-b", "main")

    w_res = json.loads(await server.workmap_update(
        task_id="cancer-wave-1",
        project_dir="studies/cancer",
        expected_revision=0,
        ops=[
            {"op": "add_node", "id": "goal", "kind": "goal", "title": "KRAS combo screen"},
            {"op": "add_node", "id": "lit-shp2", "title": "Check SHP2 trials"},
            {"op": "update_node", "id": "lit-shp2", "failure_class": "context_loss"},
        ],
    ))
    assert w_res["status"] == "applied" and w_res["git_tracked"] is True
    assert w_res["location"] == f"studies/cancer/.graphs/workmap/cancer-wave-1--{map_key('cancer-wave-1')}.jsonl"

    g_res = json.loads(await server.graph_update(
        graph_id="cancer-kras",
        project_dir="studies/cancer",
        expected_revision=0,
        ops=[
            {"op": "init", "title": "KRAS G12C", "preset": "research"},
            {"op": "add_node", "id": "kras", "type": "entity", "title": "KRAS G12C", "level": "V2"},
            {"op": "link_workmap", "task_id": "cancer-wave-1", "workmap_node": "lit-shp2",
             "targets": ["kras"], "relation": "investigates"},
        ],
    ))
    assert g_res["status"] == "applied" and g_res["git_tracked"] is True
    assert g_res["location"] == f"studies/cancer/.graphs/domain/cancer-kras--{graph_key('cancer-kras')}.jsonl"

    bundle = served / "studies" / "cancer" / ".graphs"
    assert (bundle / ".gitignore").read_text(encoding="utf-8") == "*.results.jsonl\n*.lock\n"
    assert (bundle / ".gitattributes").read_text(encoding="utf-8") == "*.jsonl merge=union text eol=lf\n"
    cfg = json.loads((served / graph_storage.CONFIG_FILE).read_text(encoding="utf-8"))
    assert cfg == {
        "version": 1, "git_tracked": False, "root_dir": ".graphs", "track_results": False,
        "directories": ["studies/cancer/.graphs"],
    }

    # Record a worker result beside the tracked map -> companion *.results.jsonl must stay gitignored!
    wm = WorkmapStore(served)
    result_text = "Full raw worker report with evidence"
    sha = hashlib.sha256(result_text.encode("utf-8")).hexdigest()
    wm.record_prepared("cancer-wave-1", "lit-shp2", contract_revision="a" * 64, attempt_id="1", complexity="standard")
    wm.record_result(
        "cancer-wave-1", "lit-shp2", contract_revision="a" * 64, attempt_id="1",
        text=result_text, sha256=sha, handback="line",
        outcome={"status": "validated", "level": "V2", "summary": "SHP2 done",
                 "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0},
    )
    results_file = bundle / "workmap" / f"cancer-wave-1--{map_key('cancer-wave-1')}.results.jsonl"
    assert results_file.exists()

    # Real git check: both graph logs + config + attributes are tracked; *.results.jsonl is ignored.
    status_out = _git(served, "status", "--porcelain", "-uall").stdout
    assert f"studies/cancer/.graphs/workmap/cancer-wave-1--{map_key('cancer-wave-1')}.jsonl" in status_out
    assert f"studies/cancer/.graphs/domain/cancer-kras--{graph_key('cancer-kras')}.jsonl" in status_out
    assert ".agents-graphs.json" in status_out
    assert ".results.jsonl" not in status_out
    ignored = _git(served, "check-ignore", str(results_file.relative_to(served)), check=False)
    assert ignored.returncode == 0

    # Discovery WITHOUT passing project_dir works across views, overlays, web modules, and failure_report!
    w_list = json.loads(await server.workmap_view())
    assert w_list["total"] == 1 and "[studies/cancer/.graphs/workmap]" in w_list["view"]
    w_view = json.loads(await server.workmap_view(task_id="cancer-wave-1"))
    assert w_view["git_tracked"] is True and "[studies/cancer/.graphs/workmap]" in w_view["view"]
    w_result = json.loads(await server.workmap_view(task_id="cancer-wave-1", node="lit-shp2", detail="result"))
    assert w_result["result"] == result_text

    g_list = json.loads(await server.graph_view())
    assert g_list["total"] == 1 and "[studies/cancer/.graphs/domain]" in g_list["view"]
    g_view = json.loads(await server.graph_view(graph_id="cancer-kras"))
    assert g_view["git_tracked"] is True and "[studies/cancer/.graphs/domain]" in g_view["view"]
    g_links = json.loads(await server.graph_view(graph_id="cancer-kras", mode="links"))
    assert "cancer-wave-1" in g_links["view"] and "validated V2" in g_links["view"]

    loaded_graph = GraphStore(served).load("cancer-kras")
    overlay = graph_bridge.build_overlay(loaded_graph, served)
    assert "cancer-wave-1" in overlay.workmaps and overlay.workmaps["cancer-wave-1"] is not None

    wm_listed = workmap_web.list_maps(wm, workmap_web.FoldCache())
    assert wm_listed["total"] == 1 and wm_listed["maps"][0]["git_tracked"] is True
    dg_listed = graphs_web.list_graphs(GraphStore(served), graphs_web.GraphFoldCache())
    assert dg_listed["total"] == 1 and dg_listed["graphs"][0]["git_tracked"] is True

    failures, maps_read, unreadable = failure_report.read_failures(served)
    assert maps_read == 1 and unreadable == [] and len(failures) == 1 and failures[0].failure_class == "context_loss"


def test_repo_wide_git_tracked_config_and_custom_root_dir_and_track_results(tmp_path):
    (tmp_path / graph_storage.CONFIG_FILE).write_text(json.dumps({
        "version": 1,
        "git_tracked": True,
        "root_dir": "research/graphs",
        "track_results": True,
        "directories": [],
    }), encoding="utf-8")
    wm = WorkmapStore(tmp_path)
    dg = GraphStore(tmp_path)
    w_res = wm.apply("auto-task", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Auto"}])
    g_res = dg.apply("auto-graph", [
        {"op": "init", "title": "Auto", "preset": "research"},
        {"op": "add_node", "id": "n1", "type": "entity", "title": "Node"},
    ])
    assert w_res["git_tracked"] is True
    assert w_res["location"].startswith("research/graphs/workmap/auto-task--")
    assert g_res["git_tracked"] is True
    assert g_res["location"].startswith("research/graphs/domain/auto-graph--")
    assert (tmp_path / "research" / "graphs" / ".gitignore").read_text(encoding="utf-8") == "*.lock\n"


def test_project_dir_validation_location_conflict_and_clean_failure(tmp_path):
    for bad in ("", "  ", "../escape", "/abs/path", "C:/win", ".git/sub", "a/.git/b",
                "data/workmap", "data/graphs", "studies/con", "studies/nul", "studies/bad.", "studies/bad "):
        with pytest.raises(StoreError) as exc:
            graph_storage.normalize_project_dir(bad)
        assert exc.value.code == "invalid_request", bad

    assert graph_storage.normalize_project_dir(".") == (".graphs",)
    assert graph_storage.normalize_project_dir("studies/cancer") == ("studies", "cancer", ".graphs")
    assert graph_storage.normalize_project_dir("studies/cancer/.graphs") == ("studies", "cancer", ".graphs")
    assert graph_storage.normalize_project_dir("studies/cancer/graphs") == ("studies", "cancer", "graphs")

    # A failed first write on a new project_dir must NOT create empty folders or .agents-graphs.json!
    wm = WorkmapStore(tmp_path)
    dg = GraphStore(tmp_path)
    with pytest.raises(WorkmapError) as w_err:
        wm.apply("bad-task", [{"op": "add_node", "id": "x", "title": "X"}], expected_revision=5,
                 project_dir="studies/never-created")
    assert w_err.value.code == "revision_conflict"
    assert not (tmp_path / "studies").exists() and not (tmp_path / graph_storage.CONFIG_FILE).exists()

    with pytest.raises(GraphError) as g_err:
        dg.apply("bad-graph", [{"op": "add_node", "id": "x", "type": "entity", "title": "X"}],
                 project_dir="studies/never-created")
    assert g_err.value.code == "not_initialized"
    assert not (tmp_path / "studies").exists() and not (tmp_path / graph_storage.CONFIG_FILE).exists()

    # Create in studies/cancer -> updating with same or omitted project_dir works; different dir raises location_conflict!
    wm.apply("t1", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "G"}], project_dir="studies/cancer")
    wm.apply("t1", [{"op": "add_node", "id": "s1", "title": "S1"}], project_dir="studies/cancer")
    wm.apply("t1", [{"op": "add_node", "id": "s2", "title": "S2"}])
    assert set(wm.load("t1").nodes) == {"goal", "s1", "s2"}
    with pytest.raises(StoreError) as conf_w:
        wm.apply("t1", [{"op": "add_node", "id": "s3", "title": "S3"}], project_dir="studies/other")
    assert conf_w.value.code == "location_conflict"

    dg.apply("g1", [{"op": "init", "title": "G1", "preset": "research"}], project_dir="studies/cancer")
    dg.apply("g1", [{"op": "add_node", "id": "n1", "type": "entity", "title": "N1"}])
    with pytest.raises(StoreError) as conf_g:
        dg.apply("g1", [{"op": "add_node", "id": "n2", "type": "entity", "title": "N2"}], project_dir="studies/other")
    assert conf_g.value.code == "location_conflict"

    # Symlink refusal on .agents-graphs.json.
    if os.name != "nt":
        target = tmp_path / "outside.json"
        target.write_text('{"version": 1, "git_tracked": true}', encoding="utf-8")
        (tmp_path / graph_storage.CONFIG_FILE).unlink()
        os.symlink(target, tmp_path / graph_storage.CONFIG_FILE)
        with pytest.raises(UnsafeStore):
            graph_storage.load_config(tmp_path)


def test_real_git_merge_concurrent_edits_to_both_domain_graph_and_workmap(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not available")

    bare = tmp_path / "origin.git"
    clone_a = tmp_path / "machine-a"
    clone_b = tmp_path / "machine-b"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    _git(tmp_path, "clone", str(bare), str(clone_a))
    _git(clone_a, "checkout", "-b", "main")

    # Machine A initializes both a tracked Domain Graph and a tracked Work map in studies/cancer.
    dg_a = GraphStore(clone_a)
    wm_a = WorkmapStore(clone_a)
    dg_a.apply("cancer-kras", [
        {"op": "init", "title": "KRAS Resistance", "preset": "research"},
        {"op": "add_node", "id": "kras", "type": "entity", "title": "KRAS G12C", "level": "V2"},
        {"op": "add_node", "id": "hyp1", "type": "hypothesis", "title": "SHP2 synergy", "level": "V1"},
    ], project_dir="studies/cancer")
    wm_a.apply("cancer-wave-1", [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Evaluate KRAS combos"},
        {"op": "add_node", "id": "seed", "title": "Seed literature"},
    ], project_dir="studies/cancer")

    _git(clone_a, "add", ".")
    _git(clone_a, "commit", "-m", "Initialize cancer graphs")
    _git(clone_a, "push", "-u", "origin", "main")

    # Machine B clones the shared repository.
    _git(tmp_path, "clone", str(bare), str(clone_b))
    dg_b = GraphStore(clone_b)
    wm_b = WorkmapStore(clone_b)
    assert set(dg_b.load("cancer-kras").nodes) == {"kras", "hyp1"}
    assert set(wm_b.load("cancer-wave-1").nodes) == {"goal", "seed"}

    # CONCURRENT EDITS: Machine A adds 2 commits to both graphs and pushes.
    dg_a.apply("cancer-kras", [
        {"op": "add_node", "id": "path-a", "type": "evidence", "title": "Trial A"},
        {"op": "add_edge", "from": "path-a", "to": "hyp1", "type": "supports"},
    ])
    dg_a.apply("cancer-kras", [
        {"op": "add_node", "id": "path-a2", "type": "evidence", "title": "Follow-up A2"},
    ])
    wm_a.apply("cancer-wave-1", [{"op": "add_node", "id": "stage-a", "title": "Run arm A"}])
    _git(clone_a, "add", ".")
    _git(clone_a, "commit", "-m", "Machine A updates")
    _git(clone_a, "push", "origin", "main")

    # Meanwhile Machine B (still on old HEAD!) adds 2 commits to BOTH the same domain graph and work map.
    dg_b.apply("cancer-kras", [
        {"op": "add_node", "id": "path-b", "type": "evidence", "title": "Trial B"},
        {"op": "add_edge", "from": "path-b", "to": "hyp1", "type": "refutes"},
    ])
    dg_b.apply("cancer-kras", [
        {"op": "update_node", "id": "path-b", "level": "V2", "summary": "Confirmed GI tox"},
    ])
    wm_b.apply("cancer-wave-1", [{"op": "add_node", "id": "stage-b", "title": "Run arm B"}])
    wm_b.apply("cancer-wave-1", [{"op": "update_node", "id": "stage-b", "summary": "Updated arm B plan"}])
    _git(clone_b, "add", ".")
    _git(clone_b, "commit", "-m", "Machine B concurrent updates")

    # Real Git merge via .gitattributes merge=union!
    pull = _git(clone_b, "pull", "--no-rebase", "origin", "main", check=False)
    assert pull.returncode == 0, f"git merge failed:\nstdout={pull.stdout}\nstderr={pull.stderr}"

    merged_dg = dg_b.load("cancer-kras")
    assert set(merged_dg.nodes) == {"kras", "hyp1", "path-a", "path-a2", "path-b"}
    assert merged_dg.nodes["path-b"]["level"] == "V2"
    assert ("path-a", "hyp1", "supports") in merged_dg.edges
    assert ("path-b", "hyp1", "refutes") in merged_dg.edges
    assert merged_dg.revision == 9  # 3 base + 2 + 1 (A) + 2 + 1 (B)

    merged_wm = wm_b.load("cancer-wave-1")
    assert set(merged_wm.nodes) == {"goal", "seed", "stage-a", "stage-b"}
    assert merged_wm.nodes["stage-b"]["summary"] == "Updated arm B plan"
    assert merged_wm.revision == 6  # 3 base (open+goal+seed) + 1 (A) + 1 + 1 (B)

    # Subsequent appends on Machine B continue monotonically from merged revisions and sync back to Machine A!
    dg_next = dg_b.apply("cancer-kras", [{"op": "add_node", "id": "synth", "type": "observation", "title": "Synthesis"}],
                         expected_revision=merged_dg.revision)
    assert dg_next["revision"] == merged_dg.revision + 1
    wm_next = wm_b.apply("cancer-wave-1", [{"op": "add_node", "id": "synth-stage", "title": "Synthesize"}],
                         expected_revision=merged_wm.revision)
    assert wm_next["revision"] == merged_wm.revision + 1

    _git(clone_b, "add", ".")
    _git(clone_b, "commit", "-m", "Post-merge synthesis")
    _git(clone_b, "push", "origin", "main")
    _git(clone_a, "pull", "--no-rebase", "origin", "main")

    assert set(dg_a.load("cancer-kras").nodes) == {"kras", "hyp1", "path-a", "path-a2", "path-b", "synth"}
    assert set(wm_a.load("cancer-wave-1").nodes) == {"goal", "seed", "stage-a", "stage-b", "synth-stage"}

    # Verify torn-first-line and torn-last-line writes are STILL rejected even with base/batch fields!
    dg_path = clone_a / merged_dg.location
    with dg_path.open("a", encoding="utf-8") as fh:
        # Torn first line: base=10, commit=12, only rev=12 present (missing rev=11).
        fh.write(json.dumps({
            "v": 1, "graph_id": "cancer-kras", "rev": 12, "base": 10, "commit": 12, "batch": "torn1",
            "at": "2026-12-29T10:00:00Z", "op": "add_node",
            "node": {"id": "ghost-dg", "type": "observation", "title": "Ghost", "summary": "", "state": "open",
                     "level": "V0", "aliases": [], "attrs": {}, "refs": [], "claim_key": None,
                     "created": "2026-12-29T10:00:00Z", "updated": "2026-12-29T10:00:00Z", "changed": 12},
        }) + "\n")
    assert "ghost-dg" not in dg_a.load("cancer-kras").nodes

    wm_path = clone_a / merged_wm.location
    with wm_path.open("a", encoding="utf-8") as fh:
        # Torn first line on workmap: base=7, commit=9, only rev=9 present.
        fh.write(json.dumps({
            "v": 1, "op": "add_node", "by": "parent", "id": "ghost-wm", "kind": "stage",
            "title": "Ghost", "summary": "", "risk": "routine", "rev": 9, "base": 7, "commit": 9,
            "batch": "tornw", "at": "2026-12-29T10:00:00Z",
        }) + "\n")
    assert "ghost-wm" not in wm_a.load("cancer-wave-1").nodes


@pytest.mark.asyncio
async def test_linked_worktree_writes_tracked_graphs_in_worktree_and_keeps_main_clean(tmp_path, monkeypatch):
    main_repo = tmp_path / "main-checkout"
    worktree = tmp_path / "linked-worktree"
    other_wt = tmp_path / "legacy-worktree"
    exchange = tmp_path / "exchange"
    for p in (main_repo, worktree, other_wt, exchange):
        p.mkdir()
    monkeypatch.setattr(subagent_exchange, "exchange_dir", lambda: exchange)

    artifacts = ArtifactService(tmp_path / "artifacts")

    def _http_ctx(root: Path, grants: tuple[Path, ...]):
        return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(
            state=SimpleNamespace(
                client_context=ClientContext(
                    "req", "http", workspace_id="ws-1", root=root.resolve(),
                    cooperation_roots=tuple(g.resolve() for g in grants),
                ),
                artifact_service=artifacts,
            ))))

    try:
        ctx_tracked = _http_ctx(main_repo, (worktree,))

        # 1. Tracked project_dir writes land in linked worktree; main_checkout stays completely clean!
        w_res = json.loads(await server.workmap_update(
            task_id="wt-task", project_dir="studies/cancer", ctx=ctx_tracked, workspace=str(worktree),
            ops=[
                {"op": "add_node", "id": "goal", "kind": "goal", "title": "Worktree goal"},
                {"op": "add_node", "id": "s1", "title": "Stage 1"},
            ],
        ))
        assert w_res["status"] == "applied" and w_res["git_tracked"] is True
        assert (worktree / w_res["location"]).exists()
        assert not (main_repo / "studies").exists() and not (main_repo / graph_storage.CONFIG_FILE).exists()

        g_res = json.loads(await server.graph_update(
            graph_id="wt-graph", project_dir="studies/cancer", ctx=ctx_tracked, workspace=str(worktree),
            ops=[
                {"op": "init", "title": "WT Graph", "preset": "research"},
                {"op": "add_node", "id": "h1", "type": "hypothesis", "title": "H1"},
            ],
        ))
        assert g_res["status"] == "applied" and g_res["git_tracked"] is True
        assert (worktree / g_res["location"]).exists()
        assert not (main_repo / "studies").exists()

        # 2. Prepare a worker bound to the tracked workmap + domain graph in the worktree, then stage a proposal!
        prep = (await server.get_subagent_context(
            agent_name="deep_researcher", task="Check H1", acceptance_criteria=["Cite evidence"],
            task_id="wt-task", workmap_node="s1", graph_inputs=["wt-graph/h1@1"],
            result_type="research", ctx=ctx_tracked, workspace=str(worktree),
        )).model_dump(mode="json")
        assert prep["status"] == "prepared", prep
        assert WorkmapStore(worktree).load("wt-task").nodes["s1"]["status"] == "prepared"
        assert len(GraphStore(worktree).load("wt-graph").workmap_links) == 1

        prop = json.loads(await server.graph_update(
            graph_id="wt-graph", contract_revision=prep["contract_revision"],
            ctx=ctx_tracked, workspace=str(worktree),
            ops=[{"op": "add_node", "id": "ev1", "type": "evidence", "title": "Evidence from worktree"}],
        ))
        assert prop["status"] == "proposed", prop

        # 3. Legacy untracked workmap (no project_dir, no .agents-graphs.json) still goes to main_repo!
        ctx_legacy = _http_ctx(main_repo, (other_wt,))
        leg = json.loads(await server.workmap_update(
            task_id="legacy-wt-task", ctx=ctx_legacy, workspace=str(other_wt),
            ops=[{"op": "add_node", "id": "goal", "kind": "goal", "title": "Legacy"}],
        ))
        assert leg["status"] == "applied" and "git_tracked" not in leg
        assert (main_repo / "data" / "workmap" / f"{map_key('legacy-wt-task')}.jsonl").exists()
        assert not (other_wt / "data").exists()
    finally:
        await artifacts.close()


@pytest_asyncio.fixture
async def tracked_daemon(tmp_path):
    project = tmp_path / "cancer-repo"
    project.mkdir()
    wm = WorkmapStore(project, clock=lambda: 1_764_000_000.0)
    dg = GraphStore(project, clock=lambda: 1_764_000_000.0)
    wm.apply("cancer-wave-1", [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Screen KRAS"},
        {"op": "add_node", "id": "s1", "title": "Lit review"},
    ], project_dir="studies/cancer")
    text = "task: cancer-wave-1\nstatus: completed\n\n## summary\nFound trial\n"
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    wm.record_prepared("cancer-wave-1", "s1", contract_revision="b" * 64, attempt_id="1", complexity=None)
    wm.record_result(
        "cancer-wave-1", "s1", contract_revision="b" * 64, attempt_id="1",
        text=text, sha256=sha, handback="line",
        outcome={"status": "validated", "level": "V2", "summary": "Found trial",
                 "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0},
    )
    dg.apply("cancer-kras", [
        {"op": "init", "title": "KRAS", "preset": "research"},
        {"op": "add_node", "id": "kras", "type": "entity", "title": "KRAS G12C", "level": "V2"},
        {"op": "link_workmap", "task_id": "cancer-wave-1", "workmap_node": "s1",
         "targets": ["kras"], "relation": "produces", "sha256": sha[:16]},
    ], project_dir="studies/cancer")

    registry = WorkspaceRegistry(tmp_path / "service")
    ws_id = registry.register(project)

    def runtime(port):
        from mcp.server.fastmcp import FastMCP
        return FastMCP("test", stateless_http=True, json_response=True), None

    app = create_app(registry.directory, TOKEN, runtime_loader=runtime)
    async with app.router.lifespan_context(app):
        for _ in range(100):
            if app.state.service.state != "starting":
                break
            await asyncio.sleep(0.01)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://127.0.0.1:8765") as http:
            code = (await http.post("/admin/ui/code", headers={"Authorization": "Bearer " + TOKEN})).json()["code"]
            assert (await http.post("/ui/api/session", json={"code": code}, headers=UI)).status_code == 200
            yield http, ws_id


@pytest.mark.asyncio
async def test_web_ui_http_serves_tracked_graphs_and_workmaps_with_git_metadata(tracked_daemon):
    http, ws_id = tracked_daemon

    wm_list = (await http.get("/ui/api/workmap/maps", headers=UI)).json()
    assert len(wm_list["workspaces"]) == 1
    wm_item = wm_list["workspaces"][0]["maps"][0]
    assert wm_item["task_id"] == "cancer-wave-1" and wm_item["git_tracked"] is True
    assert wm_item["location"].startswith("studies/cancer/.graphs/workmap/cancer-wave-1--")

    wm_map = (await http.get(f"/ui/api/workmap/map?workspace={ws_id}&task_id=cancer-wave-1", headers=UI)).json()
    assert wm_map["git_tracked"] is True and wm_map["location"].startswith("studies/cancer/.graphs/workmap/")

    wm_node = (await http.get(f"/ui/api/workmap/node?workspace={ws_id}&task_id=cancer-wave-1&node=s1",
                              headers=UI)).json()
    assert len(wm_node["domain_graphs"]) == 1 and wm_node["domain_graphs"][0]["graph_id"] == "cancer-kras"

    wm_res = (await http.get(f"/ui/api/workmap/result?workspace={ws_id}&task_id=cancer-wave-1&node=s1",
                             headers=UI)).json()
    assert "Found trial" in wm_res["text"]

    dg_list = (await http.get("/ui/api/graphs/list", headers=UI)).json()
    assert len(dg_list["workspaces"]) == 1
    dg_item = dg_list["workspaces"][0]["graphs"][0]
    assert dg_item["graph_id"] == "cancer-kras" and dg_item["git_tracked"] is True
    assert dg_item["location"].startswith("studies/cancer/.graphs/domain/cancer-kras--")

    dg_graph = (await http.get(f"/ui/api/graphs/graph?workspace={ws_id}&graph_id=cancer-kras", headers=UI)).json()
    assert dg_graph["git_tracked"] is True and dg_graph["location"].startswith("studies/cancer/.graphs/domain/")
    assert dg_graph["workmaps"][0]["task_id"] == "cancer-wave-1" and dg_graph["workmaps"][0]["exists"] is True


def _raw_records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_graph_replay_invariants_under_concurrent_merge(tmp_path):
    # 1. Concurrent archive + merge_nodes, self-loop drop, redirect-aware update_edge / remove_edge
    #    (both directed and undirected), unique alias ownership, and rebased link/proposal revisions.
    (tmp_path / "base").mkdir()
    dg_base = GraphStore(tmp_path / "base")
    dg_base.apply("g-inv", [
        {"op": "init", "title": "Invariants", "preset": "research"},
        {"op": "add_node", "id": "a", "type": "entity", "title": "Node A"},
        {"op": "add_node", "id": "b", "type": "entity", "title": "Node B"},
        {"op": "add_node", "id": "c", "type": "entity", "title": "Node C"},
        {"op": "add_node", "id": "z", "type": "entity", "title": "Node Z"},
        {"op": "add_edge", "from": "a", "to": "c", "type": "supports"},
        {"op": "add_edge", "from": "z", "to": "b", "type": "correlates"},  # undirected: stored as (b, z)
    ], project_dir="studies/inv")
    base_file = tmp_path / "base" / "studies" / "inv" / ".graphs" / "domain" / f"g-inv--{graph_key('g-inv')}.jsonl"

    # Branch A: archives after merging a -> b and z -> y, and claims alias "shared" on x1.
    branch_a = tmp_path / "branch-a"
    shutil.copytree(tmp_path / "base", branch_a)
    dg_a = GraphStore(branch_a)
    dg_a.apply("g-inv", [
        {"op": "add_node", "id": "x1", "type": "entity", "title": "X1", "aliases": ["shared"]},
        {"op": "merge_nodes", "source": "a", "target": "b", "reason": "dup"},
        {"op": "archive", "reason": "frozen on A"},
    ])

    # Branch B (from same base): merges z -> c (must still replay even after A archived!), adds edge a -> b
    # (becomes self-loop b -> b and must drop), updates directed edge a -> c, removes undirected edge z <-> b,
    # adds x2 trying to claim alias "shared", links a, and stages a proposal.
    branch_b = tmp_path / "branch-b"
    shutil.copytree(tmp_path / "base", branch_b)
    dg_b = GraphStore(branch_b)
    dg_b.apply("g-inv", [
        {"op": "add_node", "id": "x2", "type": "entity", "title": "X2", "aliases": ["shared", "unique-2"]},
        {"op": "merge_nodes", "source": "z", "target": "c", "reason": "merge z"},
        {"op": "add_edge", "from": "a", "to": "b", "type": "supports"},
        {"op": "update_edge", "from": "a", "to": "c", "type": "supports", "summary": "rebased-edge"},
        {"op": "remove_edge", "from": "z", "to": "b", "type": "correlates"},
        {"op": "link_workmap", "task_id": "t-inv", "workmap_node": "s1",
         "targets": ["a"], "relation": "investigates"},
    ])
    dg_b.apply("g-inv", [
        {"op": "add_node", "id": "prop-target", "type": "observation", "title": "Proposed"},
    ], propose=True)

    # Branch C (from same base): adds node ID "shared" colliding with Branch A's alias "shared" on x1.
    branch_c = tmp_path / "branch-c"
    shutil.copytree(tmp_path / "base", branch_c)
    GraphStore(branch_c).apply("g-inv", [
        {"op": "add_node", "id": "shared", "type": "entity", "title": "Colliding ID"},
    ])

    # Simulate Git merge=union: base lines + A's new lines + B's new lines + C's new lines.
    base_lines = _raw_records(base_file)
    a_file = branch_a / "studies" / "inv" / ".graphs" / "domain" / f"g-inv--{graph_key('g-inv')}.jsonl"
    b_file = branch_b / "studies" / "inv" / ".graphs" / "domain" / f"g-inv--{graph_key('g-inv')}.jsonl"
    c_file = branch_c / "studies" / "inv" / ".graphs" / "domain" / f"g-inv--{graph_key('g-inv')}.jsonl"
    merged_records = (base_lines
                      + _raw_records(a_file)[len(base_lines):]
                      + _raw_records(b_file)[len(base_lines):]
                      + _raw_records(c_file)[len(base_lines):])

    folded = fold_records("g-inv", merged_records)
    assert folded is not None
    assert folded.archived is True
    assert folded.resolve_id("a") == "b"
    assert folded.resolve_id("z") == "c"
    assert ("b", "b", "supports") not in folded.edges  # self-loop dropped
    assert ("b", "c", "supports") in folded.edges
    assert folded.edges[("b", "c", "supports")]["summary"] == "rebased-edge"
    assert ("b", "c", "correlates") not in folded.edges  # undirected edge removed through redirect
    assert ("b", "z", "correlates") not in folded.edges
    assert "shared" in folded.nodes["x1"]["aliases"]
    assert "shared" not in folded.nodes["x2"]["aliases"]
    assert "unique-2" in folded.nodes["x2"]["aliases"]
    assert "shared" not in folded.nodes  # node ID colliding with existing alias rejected
    assert folded.workmap_links[0]["targets"] == ["b"]
    assert folded.workmap_links[0]["revision"] > len(base_lines) + 3
    prop = next(iter(folded.proposals.values()))
    assert prop["revision"] > len(base_lines) + 3

    # 2. Concurrent DAG cycle rejection on topology="dag".
    dag_base = tmp_path / "dag-base"
    dag_base.mkdir()
    GraphStore(dag_base).apply("g-dag", [
        {"op": "init", "title": "DAG", "preset": "causal", "topology": "dag"},
        {"op": "add_node", "id": "n1", "type": "factor", "title": "N1"},
        {"op": "add_node", "id": "n2", "type": "factor", "title": "N2"},
    ], project_dir="studies/dag")
    dag_a = tmp_path / "dag-a"
    dag_b = tmp_path / "dag-b"
    shutil.copytree(dag_base, dag_a)
    shutil.copytree(dag_base, dag_b)
    GraphStore(dag_a).apply("g-dag", [{"op": "add_edge", "from": "n1", "to": "n2", "type": "causes"}])
    GraphStore(dag_b).apply("g-dag", [{"op": "add_edge", "from": "n2", "to": "n1", "type": "causes"}])
    rel = Path("studies/dag/.graphs/domain") / f"g-dag--{graph_key('g-dag')}.jsonl"
    dag_base_recs = _raw_records(dag_base / rel)
    dag_merged = (dag_base_recs
                  + _raw_records(dag_a / rel)[len(dag_base_recs):]
                  + _raw_records(dag_b / rel)[len(dag_base_recs):])
    dag_folded = fold_records("g-dag", dag_merged)
    assert dag_folded is not None
    assert ("n1", "n2", "causes") in dag_folded.edges
    assert ("n2", "n1", "causes") not in dag_folded.edges
    assert not dag_folded.has_path("n2", "n1")

    # 3. Failed concurrent DAG merge_nodes rolls back cleanly (preserves all nodes, edges, and no redirect/cycle).
    m_base = tmp_path / "dag-merge-base"
    m_base.mkdir()
    GraphStore(m_base).apply("g-dag-merge", [
        {"op": "init", "title": "DAG Merge", "preset": "causal", "topology": "dag"},
        {"op": "add_node", "id": "a", "type": "factor", "title": "A"},
        {"op": "add_node", "id": "x", "type": "factor", "title": "X"},
        {"op": "add_node", "id": "b", "type": "factor", "title": "B"},
        {"op": "add_edge", "from": "a", "to": "x", "type": "causes"},
    ], project_dir="studies/dag")
    m_a = tmp_path / "dag-merge-a"
    m_b = tmp_path / "dag-merge-b"
    shutil.copytree(m_base, m_a)
    shutil.copytree(m_base, m_b)
    GraphStore(m_a).apply("g-dag-merge", [{"op": "add_edge", "from": "x", "to": "b", "type": "causes"}])
    GraphStore(m_b).apply("g-dag-merge", [{"op": "merge_nodes", "source": "a", "target": "b", "reason": "dup"}])
    m_rel = Path("studies/dag/.graphs/domain") / f"g-dag-merge--{graph_key('g-dag-merge')}.jsonl"
    m_base_recs = _raw_records(m_base / m_rel)
    m_merged = (m_base_recs
                + _raw_records(m_a / m_rel)[len(m_base_recs):]
                + _raw_records(m_b / m_rel)[len(m_base_recs):])
    m_folded = fold_records("g-dag-merge", m_merged)
    assert m_folded is not None
    assert set(m_folded.nodes) == {"a", "x", "b"}
    assert "a" not in m_folded.redirects
    assert ("a", "x", "causes") in m_folded.edges
    assert ("x", "b", "causes") in m_folded.edges
    assert ("b", "x", "causes") not in m_folded.edges
    assert not m_folded.has_path("b", "x")
    assert not m_folded.has_path("x", "a")


def test_storage_limits_gitignore_sync_readonly_project_dir_and_result_perms(tmp_path):
    # 1. project_dir <= 240 raw chars that exceeds 240 after appending /.graphs must fail cleanly.
    long_dir = f"{'a' * 118}/{'b' * 117}"  # 236 chars; + "/.graphs" = 244 > 240
    assert len(long_dir) <= graph_storage.MAX_PROJECT_DIR_CHARS
    with pytest.raises(StoreError) as long_err:
        graph_storage.normalize_project_dir(long_dir)
    assert long_err.value.code == "invalid_request"
    with pytest.raises(StoreError) as wm_long:
        WorkmapStore(tmp_path).apply(
            "too-long", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Long"}], project_dir=long_dir)
    assert wm_long.value.code == "invalid_request"
    assert not (tmp_path / ("a" * 118)).exists()

    # 2. Oversized UTF-8 .agents-graphs.json (> MAX_CONFIG_BYTES) is rejected BEFORE creating directories
    #    and preserves the existing config untouched.
    cfg_root = tmp_path / "cfg-limit"
    cfg_root.mkdir()
    # Multi-byte UTF-8 entries (5 segments of <=44 emoji = <=176 UTF-8 bytes/segment, valid on Linux ext4,
    # macOS APFS, and Windows NTFS) trimmed just below MAX_CONFIG_BYTES (64 KiB) while staying < MAX_DIRECTORIES (100).
    seg = "🧪" * 44
    dirs = [f"{seg}/{seg}/{seg}/{i:03d}/{seg}/.graphs" for i in range(99)]
    while len((json.dumps({
        "version": 1, "git_tracked": False, "root_dir": ".graphs",
        "track_results": False, "directories": dirs,
    }, indent=2, ensure_ascii=False) + "\n").encode("utf-8")) > graph_storage.MAX_CONFIG_BYTES - 500:
        dirs.pop()
    assert len(dirs) < graph_storage.MAX_DIRECTORIES
    cfg_path = cfg_root / graph_storage.CONFIG_FILE
    initial_cfg = json.dumps({
        "version": 1, "git_tracked": False, "root_dir": ".graphs",
        "track_results": False, "directories": dirs,
    }, indent=2, ensure_ascii=False) + "\n"
    cfg_path.write_text(initial_cfg, encoding="utf-8")
    extra_first = "🧪" * 40 + "z"
    extra_dir = f"{extra_first}/{seg}/{seg}/{seg}/{seg}"  # 221 chars, ~880 UTF-8 bytes, <=176 bytes/segment
    with pytest.raises(StoreError) as sz_err:
        graph_storage.prepare_tracked_bundle(cfg_root, graph_storage.normalize_project_dir(extra_dir))
    assert sz_err.value.code == "invalid_config"
    assert cfg_path.read_text(encoding="utf-8") == initial_cfg
    assert not (cfg_root / extra_first).exists()

    # 3. Direct read of an oversized .agents-graphs.json fails with invalid_config on all platforms.
    big_root = tmp_path / "oversized-read"
    big_root.mkdir()
    (big_root / graph_storage.CONFIG_FILE).write_bytes(b" " * (graph_storage.MAX_CONFIG_BYTES + 10))
    with pytest.raises(StoreError) as read_err:
        graph_storage.load_config(big_root)
    assert read_err.value.code == "invalid_config"

    # 4. Toggling track_results updates managed .gitignore, while custom user edits are preserved.
    gi_root = tmp_path / "gitignore-sync"
    gi_root.mkdir()
    wm = WorkmapStore(gi_root)
    wm.apply("t1", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "G1"}], project_dir="studies/sync")
    gi_path = gi_root / "studies" / "sync" / ".graphs" / ".gitignore"
    assert gi_path.read_text(encoding="utf-8") == "*.results.jsonl\n*.lock\n"

    cfg_file = gi_root / graph_storage.CONFIG_FILE
    cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
    cfg_data["track_results"] = True
    cfg_file.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
    wm.apply("t2", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "G2"}], project_dir="studies/sync")
    assert gi_path.read_text(encoding="utf-8") == "*.lock\n"

    cfg_data["track_results"] = False
    cfg_file.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
    wm.apply("t3", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "G3"}], project_dir="studies/sync")
    assert gi_path.read_text(encoding="utf-8") == "*.results.jsonl\n*.lock\n"

    custom_gi = "*.results.jsonl\n*.lock\n# user custom rule\n*.tmp\n"
    gi_path.write_text(custom_gi, encoding="utf-8")
    cfg_data["track_results"] = True
    cfg_file.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
    wm.apply("t4", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "G4"}], project_dir="studies/sync")
    assert gi_path.read_text(encoding="utf-8") == custom_gi

    # 4b. sync_managed_file on a Path directory (Windows path) leaves symlinks untouched even if target matches.
    if os.name != "nt":
        sym_dir = tmp_path / "sym-managed"
        sym_dir.mkdir()
        target_gi = tmp_path / "outside-gitignore"
        target_gi.write_bytes(graph_storage.TRACKED_GITIGNORE_NO_RESULTS)
        link_gi = sym_dir / ".gitignore"
        os.symlink(target_gi, link_gi)
        changed = safe_store.sync_managed_file(
            sym_dir, ".gitignore", graph_storage.TRACKED_GITIGNORE_WITH_RESULTS,
            known_variants=(graph_storage.TRACKED_GITIGNORE_NO_RESULTS, graph_storage.TRACKED_GITIGNORE_WITH_RESULTS),
        )
        assert changed is False
        assert link_gi.is_symlink()
        assert target_gi.read_bytes() == graph_storage.TRACKED_GITIGNORE_NO_RESULTS

    # 5. Read-only project_dir scopes strictly and returns None (never location_conflict).
    dg = GraphStore(gi_root)
    dg.apply("g1", [{"op": "init", "title": "G1", "preset": "research"}], project_dir="studies/sync")
    assert wm.load("t1", project_dir="studies/other") is None
    assert dg.load("g1", project_dir="studies/other") is None

    # 6. Companion *.results.jsonl stays 0600 on POSIX when gitignored, 0644 when track_results=True.
    if os.name != "nt":
        for track_res, expected_mode in ((False, 0o600), (True, 0o644)):
            p_root = tmp_path / f"perms-{track_res}"
            p_root.mkdir()
            if track_res:
                (p_root / graph_storage.CONFIG_FILE).write_text(json.dumps({
                    "version": 1, "git_tracked": False, "root_dir": ".graphs",
                    "track_results": True, "directories": [],
                }), encoding="utf-8")
            p_wm = WorkmapStore(p_root)
            p_wm.apply("perm-task", [
                {"op": "add_node", "id": "goal", "kind": "goal", "title": "G"},
                {"op": "add_node", "id": "s1", "title": "S1"},
            ], project_dir="studies/perms")
            txt = "Raw worker result text"
            sha = hashlib.sha256(txt.encode("utf-8")).hexdigest()
            p_wm.record_prepared("perm-task", "s1", contract_revision="c" * 64, attempt_id="1", complexity=None)
            p_wm.record_result(
                "perm-task", "s1", contract_revision="c" * 64, attempt_id="1",
                text=txt, sha256=sha, handback="line",
                outcome={"status": "validated", "level": "V2", "summary": "OK",
                         "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0},
            )
            res_file = (p_root / "studies" / "perms" / ".graphs" / "workmap"
                        / f"perm-task--{map_key('perm-task')}.results.jsonl")
            assert stat.S_IMODE(res_file.stat().st_mode) == expected_mode


def test_concurrent_create_across_different_project_dirs_serializes(tmp_path):
    # Two concurrent creators racing with expected_revision=0 and distinct project_dirs must produce
    # exactly one "applied", one "revision_conflict", and one file on disk (both WorkmapStore and GraphStore).
    for i in range(4):
        task_id = f"race-task-{i}"
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        errors: list[Exception] = []

        def _create_wm(pdir: str) -> None:
            barrier.wait()
            try:
                res = WorkmapStore(tmp_path).apply(
                    task_id, [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Race"}],
                    expected_revision=0, project_dir=pdir,
                )
                outcomes.append(res["status"])
            except WorkmapError as exc:
                outcomes.append(exc.code)
            except Exception as exc:  # pragma: no cover - surfaces unexpected errors
                errors.append(exc)

        t1 = threading.Thread(target=_create_wm, args=("studies/dir-a",))
        t2 = threading.Thread(target=_create_wm, args=("studies/dir-b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert errors == []
        assert sorted(outcomes) == ["applied", "revision_conflict"]
        created_files = list(tmp_path.rglob(f"*{map_key(task_id)}.jsonl"))
        assert len(created_files) == 1

    for i in range(4):
        gid = f"race-graph-{i}"
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []

        def _create_dg(pdir: str) -> None:
            barrier.wait()
            try:
                res = GraphStore(tmp_path).apply(
                    gid, [{"op": "init", "title": "Race", "preset": "research"}],
                    expected_revision=0, project_dir=pdir,
                )
                outcomes.append(res["status"])
            except GraphError as exc:
                outcomes.append(exc.code)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=_create_dg, args=("studies/dir-a",))
        t2 = threading.Thread(target=_create_dg, args=("studies/dir-b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert errors == []
        assert sorted(outcomes) == ["applied", "revision_conflict"]
        created_files = list(tmp_path.rglob(f"*{graph_key(gid)}.jsonl"))
        assert len(created_files) == 1


def test_concurrent_create_across_processes_and_fallback_fail_closed(tmp_path, monkeypatch):
    # 1. Fail closed when file_lock cannot acquire an OS cross-process lock (yields None).
    @contextmanager
    def _no_os_lock(*_args, **_kwargs):
        yield None

    monkeypatch.setattr(graph_storage, "file_lock", _no_os_lock)
    with pytest.raises(UnsafeStore):
        WorkmapStore(tmp_path).apply(
            "no-lock-task", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Fail closed"}],
            expected_revision=0, project_dir="studies/fail-closed",
        )
    with pytest.raises(UnsafeStore):
        GraphStore(tmp_path).apply(
            "no-lock-graph", [{"op": "init", "title": "Fail closed", "preset": "research"}],
            expected_revision=0, project_dir="studies/fail-closed",
        )
    assert not (tmp_path / "studies" / "fail-closed").exists()
    monkeypatch.undo()

    # 2. Separate OS processes racing on expected_revision=0 with distinct project_dirs must produce
    #    exactly one "applied", one "revision_conflict", and one persisted file (workmap + domain graph).
    repo_root = str(Path(__file__).resolve().parents[1])
    worker_code = (
        "import json, pathlib, sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "kind, root, item_id, pdir, ready_path, go_path = sys.argv[2:8]\n"
        "pathlib.Path(ready_path).write_text('1', encoding='utf-8')\n"
        "go = pathlib.Path(go_path)\n"
        "while not go.exists():\n"
        "    time.sleep(0.005)\n"
        "if kind == 'workmap':\n"
        "    from src.workmap.store import WorkmapError, WorkmapStore\n"
        "    try:\n"
        "        res = WorkmapStore(root).apply(\n"
        "            item_id, [{'op': 'add_node', 'id': 'goal', 'kind': 'goal', 'title': 'Race'}],\n"
        "            expected_revision=0, project_dir=pdir,\n"
        "        )\n"
        "        print(res['status'])\n"
        "    except WorkmapError as exc:\n"
        "        print(exc.code)\n"
        "else:\n"
        "    from src.graphs.store import GraphError, GraphStore\n"
        "    try:\n"
        "        res = GraphStore(root).apply(\n"
        "            item_id, [{'op': 'init', 'title': 'Race', 'preset': 'research'}],\n"
        "            expected_revision=0, project_dir=pdir,\n"
        "        )\n"
        "        print(res['status'])\n"
        "    except GraphError as exc:\n"
        "        print(exc.code)\n"
    )

    for kind, item_id, key_fn in (("workmap", "proc-race-task", map_key),
                                  ("domain", "proc-race-graph", graph_key)):
        ws = tmp_path / f"proc-{kind}"
        ws.mkdir()
        sync_dir = tmp_path / f"sync-{kind}"
        sync_dir.mkdir()
        ready_a = sync_dir / "ready-a"
        ready_b = sync_dir / "ready-b"
        go = sync_dir / "go"
        pa = subprocess.Popen(
            [sys.executable, "-c", worker_code, repo_root, kind, str(ws), item_id,
             "studies/proc-a", str(ready_a), str(go)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        pb = subprocess.Popen(
            [sys.executable, "-c", worker_code, repo_root, kind, str(ws), item_id,
             "studies/proc-b", str(ready_b), str(go)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            deadline = time.monotonic() + 15.0
            while not (ready_a.exists() and ready_b.exists()):
                assert time.monotonic() < deadline, "child workers failed to become ready"
                time.sleep(0.01)
            go.write_text("go", encoding="utf-8")
            out_a, err_a = pa.communicate(timeout=30)
            out_b, err_b = pb.communicate(timeout=30)
        finally:
            for proc in (pa, pb):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        assert pa.returncode == 0, err_a
        assert pb.returncode == 0, err_b
        assert sorted([out_a.strip(), out_b.strip()]) == ["applied", "revision_conflict"]
        created_files = list(ws.rglob(f"*{key_fn(item_id)}.jsonl"))
        assert len(created_files) == 1


@pytest.mark.asyncio
async def test_linked_worktree_cross_store_claims_mixed_inputs_conflicts_and_list_merge(tmp_path, monkeypatch):
    main_repo = tmp_path / "main-checkout"
    worktree = tmp_path / "linked-worktree"
    exchange = tmp_path / "exchange"
    for p in (main_repo, worktree, exchange):
        p.mkdir()
    monkeypatch.setattr(subagent_exchange, "exchange_dir", lambda: exchange)

    artifacts = ArtifactService(tmp_path / "artifacts")
    ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(
        state=SimpleNamespace(
            client_context=ClientContext(
                "req", "http", workspace_id="ws-cross", root=main_repo.resolve(),
                cooperation_roots=(worktree.resolve(),),
            ),
            artifact_service=artifacts,
        ))))

    try:
        # 1. Record a validated claim in main_repo and a legacy workmap + legacy domain graph in main_repo.
        rec = ClaimStore(main_repo).record(
            subject="KRAS G12C", claim="SHP2 co-inhibition delays adaptive reactivation",
            verdict="confirmed", level="V2", evidence=["PMID:999999"],
        )
        ckey = rec["claim"]["key"]
        WorkmapStore(main_repo).apply("legacy-map", [
            {"op": "add_node", "id": "goal", "kind": "goal", "title": "Legacy goal"},
        ])
        GraphStore(main_repo).apply("legacy-graph", [
            {"op": "init", "title": "Legacy Graph", "preset": "research"},
            {"op": "add_node", "id": "e1", "type": "evidence", "title": "Legacy evidence"},
        ])

        # 2. Create a tracked workmap + tracked domain graph (referencing main_repo's claim_key) in worktree.
        w_res = json.loads(await server.workmap_update(
            task_id="tracked-map", project_dir="studies/cancer", ctx=ctx, workspace=str(worktree),
            ops=[
                {"op": "add_node", "id": "goal", "kind": "goal", "title": "Tracked goal"},
                {"op": "add_node", "id": "s1", "title": "Stage 1"},
                {"op": "add_node", "id": "s2", "title": "Stage 2"},
            ],
        ))
        assert w_res["status"] == "applied" and w_res["git_tracked"] is True

        g_res = json.loads(await server.graph_update(
            graph_id="tracked-graph", project_dir="studies/cancer", ctx=ctx, workspace=str(worktree),
            ops=[
                {"op": "init", "title": "Tracked Graph", "preset": "research"},
                {"op": "add_node", "id": "h1", "type": "hypothesis", "title": "SHP2 synergy", "claim_key": ckey},
            ],
        ))
        assert g_res["status"] == "applied" and g_res["git_tracked"] is True

        # 3. graph_view on tracked-graph overlays the live validated claim from main_repo!
        node_view = json.loads(await server.graph_view(
            graph_id="tracked-graph", mode="node", focus="h1", ctx=ctx, workspace=str(worktree)))
        assert node_view["status"] == "ok"
        assert "supported" in node_view["view"] and ckey in node_view["view"]

        # 4. Mixed graph_inputs (tracked + legacy) work in BOTH orders and link investigates in each graph's root!
        for stage, inputs in (("s1", ["tracked-graph/h1@1", "legacy-graph/e1@1"]),
                              ("s2", ["legacy-graph/e1@1", "tracked-graph/h1@1"])):
            prep = (await server.get_subagent_context(
                agent_name="deep_researcher", task=f"Cross-store check {stage}",
                acceptance_criteria=["Cite evidence"],
                task_id="tracked-map", workmap_node=stage, graph_inputs=inputs,
                result_type="research", ctx=ctx, workspace=str(worktree),
            )).model_dump(mode="json")
            assert prep["status"] == "prepared", prep
        assert len(GraphStore(worktree).load("tracked-graph").workmap_links) == 2
        assert len(GraphStore(main_repo).load("legacy-graph").workmap_links) == 2

        # 5. Writing to an existing legacy item with project_dir refuses with location_conflict (no duplicate split).
        w_conf = json.loads(await server.workmap_update(
            task_id="legacy-map", project_dir="studies/cancer", ctx=ctx, workspace=str(worktree),
            ops=[{"op": "add_node", "id": "dup", "title": "Should fail"}],
        ))
        assert w_conf["status"] == "error" and w_conf["code"] == "location_conflict"
        assert list((worktree / "studies").rglob(f"*{map_key('legacy-map')}.jsonl")) == []

        g_conf = json.loads(await server.graph_update(
            graph_id="legacy-graph", project_dir="studies/cancer", ctx=ctx, workspace=str(worktree),
            ops=[{"op": "add_node", "id": "dup", "type": "entity", "title": "Should fail"}],
        ))
        assert g_conf["status"] == "error" and g_conf["code"] == "location_conflict"
        assert list((worktree / "studies").rglob(f"*{graph_key('legacy-graph')}.jsonl")) == []

        # 5b. Tracked graph existing only in main_repo must also refuse updates from linked worktree
        #     with location_conflict (never dirty main_repo and never create a duplicate in worktree).
        GraphStore(main_repo).apply("main-tracked-graph", [
            {"op": "init", "title": "Main Tracked", "preset": "research"},
            {"op": "add_node", "id": "m1", "type": "entity", "title": "Main node"},
        ], project_dir="studies/cancer")
        before_rev = GraphStore(main_repo).load("main-tracked-graph").revision
        for pdir in ("studies/cancer", None):
            mt_conf = json.loads(await server.graph_update(
                graph_id="main-tracked-graph", project_dir=pdir, ctx=ctx, workspace=str(worktree),
                ops=[{"op": "add_node", "id": "m2", "type": "entity", "title": "Must fail"}],
            ))
            assert mt_conf["status"] == "error" and mt_conf["code"] == "location_conflict"
        assert GraphStore(main_repo).load("main-tracked-graph").revision == before_rev
        assert list((worktree / "studies").rglob(f"*{graph_key('main-tracked-graph')}.jsonl")) == []

        # 5c. Preparing a worker in a linked worktree with graph_inputs referencing a main-only tracked graph
        #     pins its slice read-only without appending an investigates link to main_repo.
        await server.workmap_update(
            task_id="tracked-map", ctx=ctx, workspace=str(worktree),
            ops=[{"op": "add_node", "id": "s3", "title": "Stage 3 main-only input"}],
        )
        main_tracked_file = next((main_repo / "studies").rglob(f"*{graph_key('main-tracked-graph')}.jsonl"))
        main_bytes_before = main_tracked_file.read_bytes()
        wt_links_before = len(GraphStore(worktree).load("tracked-graph").workmap_links)
        prep_ro = (await server.get_subagent_context(
            agent_name="deep_researcher", task="Read main-only tracked graph safely",
            acceptance_criteria=["Cite evidence"],
            task_id="tracked-map", workmap_node="s3",
            graph_inputs=["main-tracked-graph/m1@1", "tracked-graph/h1@1"],
            result_type="research", ctx=ctx, workspace=str(worktree),
        )).model_dump(mode="json")
        assert prep_ro["status"] == "prepared", prep_ro
        assert main_tracked_file.read_bytes() == main_bytes_before
        assert GraphStore(main_repo).load("main-tracked-graph").revision == before_rev
        assert GraphStore(main_repo).load("main-tracked-graph").workmap_links == []
        assert len(GraphStore(worktree).load("tracked-graph").workmap_links) == wt_links_before + 1

        # 6. Unscoped list views merge both tracked worktree items and legacy main_repo items.
        w_list = json.loads(await server.workmap_view(ctx=ctx, workspace=str(worktree)))
        assert w_list["status"] == "ok" and w_list["total"] == 2
        assert "tracked-map" in w_list["view"] and "legacy-map" in w_list["view"]

        g_list = json.loads(await server.graph_view(ctx=ctx, workspace=str(worktree)))
        assert g_list["status"] == "ok" and g_list["total"] == 3
        assert "tracked-graph" in g_list["view"] and "legacy-graph" in g_list["view"]

        # 6b. Worktree list deduplicates against ALL worktree map keys, even beyond WORKMAP_LIST_LIMIT (20).
        dedup_main = tmp_path / "dedup-main"
        dedup_wt = tmp_path / "dedup-wt"
        dedup_main.mkdir()
        dedup_wt.mkdir()
        dedup_ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(
            state=SimpleNamespace(
                client_context=ClientContext(
                    "req", "http", workspace_id="ws-dedup", root=dedup_main.resolve(),
                    cooperation_roots=(dedup_wt.resolve(),),
                ),
                artifact_service=artifacts,
            ))))
        t = [1_765_000_000.0]

        def _tick() -> float:
            t[0] += 10.0
            return t[0]

        wt_store = WorkmapStore(dedup_wt, clock=_tick)
        wt_store.apply("wt-oldest", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Worktree copy"}],
                       project_dir="studies/dedup")
        old_file = next(dedup_wt.rglob(f"*{map_key('wt-oldest')}.jsonl"))
        os.utime(old_file, (1_700_000_000, 1_700_000_000))
        for idx in range(20):
            tid = f"wt-newer-{idx:02d}"
            wt_store.apply(tid, [{"op": "add_node", "id": "goal", "kind": "goal", "title": f"Newer {idx}"}],
                           project_dir="studies/dedup")
            f = next(dedup_wt.rglob(f"*{map_key(tid)}.jsonl"))
            os.utime(f, (1_765_000_000 + idx * 10, 1_765_000_000 + idx * 10))
        # Main checkout has a newer legacy copy of wt-oldest: must NOT displace a newer worktree map!
        WorkmapStore(dedup_main, clock=lambda: 1_790_000_000.0).apply(
            "wt-oldest", [{"op": "add_node", "id": "goal", "kind": "goal", "title": "Main stale shadow"}])
        dedup_list = json.loads(await server.workmap_view(ctx=dedup_ctx, workspace=str(dedup_wt)))
        assert dedup_list["status"] == "ok" and dedup_list["total"] == 21
        assert "Main stale shadow" not in dedup_list["view"]
        assert "wt-oldest" not in dedup_list["view"]

        # 6c. Linked worktree without .agents-graphs.json must NOT silently create new tracked items in
        #     main_repo when main_repo sets git_tracked: true (while existing legacy items still update).
        gt_main = tmp_path / "gt-main"
        gt_wt = tmp_path / "gt-wt"
        gt_main.mkdir()
        gt_wt.mkdir()
        WorkmapStore(gt_main).apply("preexisting-legacy", [
            {"op": "add_node", "id": "goal", "kind": "goal", "title": "Legacy before git_tracked"},
        ])
        (gt_main / graph_storage.CONFIG_FILE).write_text(json.dumps({
            "version": 1, "git_tracked": True, "root_dir": ".graphs",
            "track_results": False, "directories": [],
        }), encoding="utf-8")
        gt_ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(
            state=SimpleNamespace(
                client_context=ClientContext(
                    "req", "http", workspace_id="ws-gt", root=gt_main.resolve(),
                    cooperation_roots=(gt_wt.resolve(),),
                ),
                artifact_service=artifacts,
            ))))
        gt_w_new = json.loads(await server.workmap_update(
            task_id="brand-new-wt-map", ctx=gt_ctx, workspace=str(gt_wt),
            ops=[{"op": "add_node", "id": "goal", "kind": "goal", "title": "Must refuse"}],
        ))
        assert gt_w_new["status"] == "error" and gt_w_new["code"] == "location_conflict"
        gt_g_new = json.loads(await server.graph_update(
            graph_id="brand-new-wt-graph", ctx=gt_ctx, workspace=str(gt_wt),
            ops=[{"op": "init", "title": "Must refuse", "preset": "research"}],
        ))
        assert gt_g_new["status"] == "error" and gt_g_new["code"] == "location_conflict"
        assert not (gt_main / ".graphs").exists() and not (gt_wt / ".graphs").exists()
        assert not (gt_wt / "data").exists()
        # Existing legacy item in gt_main still updates cleanly.
        gt_w_leg = json.loads(await server.workmap_update(
            task_id="preexisting-legacy", ctx=gt_ctx, workspace=str(gt_wt),
            ops=[{"op": "add_node", "id": "s1", "title": "Updated legacy"}],
        ))
        assert gt_w_leg["status"] == "applied" and "git_tracked" not in gt_w_leg

        # 7. Read-only project_dir returns unknown_map / unknown_graph rather than location_conflict.
        w_miss = json.loads(await server.workmap_view(
            task_id="tracked-map", project_dir="studies/other", ctx=ctx, workspace=str(worktree)))
        assert w_miss["status"] == "error" and w_miss["code"] == "unknown_map"

        g_miss = json.loads(await server.graph_view(
            graph_id="tracked-graph", project_dir="studies/other", ctx=ctx, workspace=str(worktree)))
        assert g_miss["status"] == "error" and g_miss["code"] == "unknown_graph"
    finally:
        await artifacts.close()


@pytest.mark.asyncio
async def test_lone_surrogates_and_render_map_budget_with_long_tracked_path(served):
    bad_id = "bad-\ud800-id"
    w_upd = json.loads(await server.workmap_update(
        task_id=bad_id, ops=[{"op": "add_node", "id": "goal", "kind": "goal", "title": "G"}]))
    assert w_upd["status"] == "error" and w_upd["code"] == "invalid_request"

    w_view = json.loads(await server.workmap_view(task_id=bad_id))
    assert w_view["status"] == "error" and w_view["code"] == "invalid_request"

    g_upd = json.loads(await server.graph_update(
        graph_id=bad_id, ops=[{"op": "init", "title": "Bad", "preset": "research"}]))
    assert g_upd["status"] == "error" and g_upd["code"] == "invalid_request"

    g_view = json.loads(await server.graph_view(graph_id=bad_id))
    assert g_view["status"] == "error" and g_view["code"] == "invalid_request"

    # render_map must strictly respect budget even with max-length task_id and max-length tracked project_dir.
    long_task = "t" * 128
    long_loc = f"{'a' * 110}/{'b' * 105}/.graphs/workmap/t--{'0' * 16}.jsonl"
    wm = WorkMap(
        task_id=long_task,
        revision=3,
        nodes={
            "goal": {"id": "goal", "kind": "goal", "title": "Main goal", "summary": "",
                     "risk": "routine", "status": "planned", "level": "V0", "changed": 2, "refs": {}},
            "s1": {"id": "s1", "kind": "stage", "title": "Stage 1", "summary": "",
                   "risk": "routine", "status": "planned", "level": "V0", "changed": 3, "refs": {}},
        },
        location=long_loc,
        git_tracked=True,
    )
    rendered_since = workmap_view.render_map(wm, budget=500, since=0)
    assert len(rendered_since) <= 500
    rendered_full = workmap_view.render_map(wm, budget=500)
    assert len(rendered_full) <= 500

"""Tests for Draft PR 3: hardened unread 40-hex commit SHA warnings on get_subagent_context."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import jsonschema
import pytest

import src.server as server
from src.engine import config as engine_config, subagent_sha
from tests.test_subagent import request, worker_tree  # noqa: F401
from tests.test_subagent_mcp import call, inline


def _init_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


@pytest.fixture
def git_workspace(tmp_path, monkeypatch):
    root = (tmp_path / "demo-repo").resolve()
    head = _init_git_repo(root)
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(root))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield root, head
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_get_subagent_context_warns_only_for_missing_40_hex_commit_shas(worker_tree, git_workspace):
    _root, head = git_workspace
    missing_sha = "deadbeef" * 5
    hash64 = "a" * 64
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}

    # Real HEAD commit and 64-hex hash produce no warnings.
    ok_receipt = await call(
        "get_subagent_context",
        request(task=f"Review commit {head} against digest {hash64}."),
    )
    assert ok_receipt["status"] == "prepared"
    assert "warnings" not in ok_receipt

    # Missing 40-hex commit SHA produces a bounded warning (<= 600 chars) matching schema.
    warn_receipt = await call(
        "get_subagent_context",
        request(task=f"Review fabricated commit {missing_sha}."),
    )
    jsonschema.validate(warn_receipt, tools["get_subagent_context"].outputSchema)
    assert len(warn_receipt["warnings"]) == 1
    assert missing_sha in warn_receipt["warnings"][0]
    assert len(warn_receipt["warnings"][0]) <= subagent_sha.MAX_WARNING_CHARS

    # Inline package receives the same warning.
    warn_inline = await call(
        "get_subagent_context",
        inline(context=[f"Base commit: {missing_sha}"]),
    )
    assert len(warn_inline["warnings"]) == 1 and missing_sha in warn_inline["warnings"][0]


def test_unread_sha_hardening_skips_external_alternates_and_unc_and_does_not_climb(tmp_path):
    parent_repo = (tmp_path / "outer").resolve()
    parent_head = _init_git_repo(parent_repo)
    plain_child = parent_repo / "nested-non-repo"
    plain_child.mkdir()
    # Child without its own .git does not climb up to outer git repo.
    assert subagent_sha.missing_commit_shas(plain_child, [parent_head]) is None

    # Extended UNC prefix is refused safely.
    assert subagent_sha.missing_commit_shas(Path(r"\\?\C:\repo"), ["a" * 40]) is None

    # External objects/info/alternates skips git lookup cleanly.
    alt_repo = (tmp_path / "alt-repo").resolve()
    _init_git_repo(alt_repo)
    alt_file = alt_repo / ".git" / "objects" / "info" / "alternates"
    alt_file.parent.mkdir(parents=True, exist_ok=True)
    alt_file.write_text(str(parent_repo / ".git" / "objects") + "\n", encoding="utf-8")
    assert subagent_sha.missing_commit_shas(alt_repo, ["deadbeef" * 5]) is None

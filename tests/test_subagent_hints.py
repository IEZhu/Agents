"""Tests for PR 5: workspace-scoped, non-leaking flow and claim hints on subagent tools."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jsonschema
import pytest

import src.server as server
from src.claims.store import ClaimStore
from src.engine import config as engine_config, subagent_hints
from src.schemas.subagent import PreparedPackage
from tests.test_subagent import report, request, worker_tree  # noqa: F401
from tests.test_subagent_mcp import call, inline


@pytest.fixture
def repo_workspace(tmp_path, monkeypatch):
    root = (tmp_path / "repo-a").resolve()
    root.mkdir()
    (root / ".git").mkdir()
    (root / "CLAUDE.md").write_text("# Repo A\n", encoding="utf-8")
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(root))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    monkeypatch.setenv("AGENTS_USER_FLOWS_DIR", str(tmp_path / "user-flows"))
    monkeypatch.delenv("AGENTS_FLOW_LIBRARIES", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield root
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_get_subagent_context_flow_hints_exclude_user_and_attached_and_avoid_git(
    worker_tree, repo_workspace, tmp_path, monkeypatch
):
    # Create a user: flow, an attached-library flow, and a repo: flow for repo_workspace.
    user_dir = tmp_path / "user-flows"
    (user_dir / "common").mkdir(parents=True)
    (user_dir / "common" / "secret-personal-deploy.md").write_text(
        "# Secret Personal Deploy Checklist\n\nPrivate personal flow.\n", encoding="utf-8"
    )
    attached_dir = tmp_path / "attached-lib"
    (attached_dir / "common").mkdir(parents=True)
    (attached_dir / "common" / "corp-secret-audit.md").write_text(
        "# Corp Secret Audit Procedure\n\nPrivate attached flow.\n", encoding="utf-8"
    )
    monkeypatch.setenv("AGENTS_FLOW_LIBRARIES", f"corp={attached_dir}")

    repo_flow_dir = user_dir / "repos" / "repo-a-local"
    repo_flow_dir.mkdir(parents=True)
    (repo_flow_dir / ".repo.local.json").write_text(
        json.dumps({"path": str(repo_workspace)}), encoding="utf-8"
    )
    (repo_flow_dir / "release-checklist.md").write_text(
        "# Release Checklist Verification\n\nVerify release artifacts.\n", encoding="utf-8"
    )

    # Guarantee zero git subprocesses are spawned during hint collection.
    def no_subprocess(*args, **kwargs):
        raise AssertionError(f"subprocess.run must not be called for hints: {args}")

    monkeypatch.setattr(subprocess, "run", no_subprocess)

    # 1. Task matching repo: flow and builtin pr-review surfaces only repo:/builtin: hints.
    receipt = await call(
        "get_subagent_context",
        request(task="Run release-checklist verification and pr-review checks on the branch."),
    )
    assert receipt["status"] == "prepared"
    assert len(json.dumps(receipt)) < 2000
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    jsonschema.validate(receipt, tools["get_subagent_context"].outputSchema)
    hints_text = "\n".join(receipt.get("hints") or [])
    assert "repo:release-checklist" in hints_text
    assert "builtin:pr-review" in hints_text

    # 2. Task naming user: and attached-library flows must NOT leak them into hints.
    private_receipt = await call(
        "get_subagent_context",
        request(task="Follow secret-personal-deploy and corp-secret-audit procedures."),
    )
    private_text = "\n".join(private_receipt.get("hints") or [])
    assert "secret-personal-deploy" not in private_text
    assert "corp-secret-audit" not in private_text


@pytest.mark.asyncio
async def test_workspace_mismatch_never_leaks_repo_a_claims_or_flows_into_repo_b(
    worker_tree, tmp_path, monkeypatch
):
    repo_a = (tmp_path / "repo-a").resolve()
    repo_b = (tmp_path / "repo-b").resolve()
    for root in (repo_a, repo_b):
        root.mkdir()
        (root / ".git").mkdir()
        (root / "CLAUDE.md").write_text(f"# {root.name}\n", encoding="utf-8")

    # Seed Repo A with a claim and a repo flow.
    ClaimStore(repo_a).record(
        subject="src/billing.py",
        claim="billing_rate_cap stays at 4200 cents per invoice",
        verdict="confirmed",
        level="V2",
    )
    user_dir = tmp_path / "user-flows"
    repo_a_flows = user_dir / "repos" / "repo-a-key"
    repo_a_flows.mkdir(parents=True)
    (repo_a_flows / ".repo.local.json").write_text(json.dumps({"path": str(repo_a)}), encoding="utf-8")
    (repo_a_flows / "billing-audit.md").write_text("# Billing Audit Flow\n", encoding="utf-8")

    monkeypatch.setenv("AGENTS_USER_FLOWS_DIR", str(user_dir))
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(repo_a))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()

    # Matching workspace sees Repo A's hints.
    matched = await call(
        "get_subagent_context",
        request(
            task="Inspect src/billing.py billing_rate_cap and run billing-audit.",
            workspace=str(repo_a),
        ),
    )
    matched_text = "\n".join(matched.get("hints") or [])
    assert "repo:billing-audit" in matched_text
    assert "claim_lookup" in matched_text

    # Mismatched workspace (caller passes Repo B while session root is Repo A) must leak NOTHING from Repo A.
    mismatched = await call(
        "get_subagent_context",
        request(
            task="Inspect src/billing.py billing_rate_cap and run billing-audit.",
            workspace=str(repo_b),
        ),
    )
    mismatched_text = "\n".join(mismatched.get("hints") or [])
    assert "billing-audit" not in mismatched_text
    assert "claim_lookup" not in mismatched_text
    assert "hints" not in mismatched


@pytest.mark.asyncio
async def test_claim_hints_respect_size_cap_and_validate_subagent_result_hints(
    worker_tree, repo_workspace, monkeypatch
):
    store = ClaimStore(repo_workspace)
    rec1 = store.record(
        subject="src/parser.py",
        claim="Parser rejects malformed utf8 sequences with ValueError",
        verdict="confirmed",
        level="V2",
    )
    store.record(
        subject="src/parser.py",
        claim="Parser rejects malformed utf8 sequences with ValueError",
        verdict="refuted",
        level="V2",
    )
    key = rec1["claim"]["key"]

    # Inline package gets stale/contested claim hint.
    pkg = await call(
        "get_subagent_context",
        inline(
            result_type="research",
            task="Investigate src/parser.py malformed utf8 ValueError handling.",
        ),
    )
    assert any(key in h and "contested" in h for h in pkg.get("hints", []))

    # Valid research result touching that contested claim gets validation hint.
    value = report(PreparedPackage.model_validate(pkg), "completed")
    value["result"]["summary"] = "Verified src/parser.py malformed utf8 handling raises ValueError."
    validated = await call(
        "validate_subagent_result",
        {"contract": pkg["contract"], "result": value},
    )
    assert validated["valid"] is True
    assert any(key in h and "claim_record" in h for h in validated.get("hints", []))

    # Oversized claim store skips claim hints silently without breaking tools.
    monkeypatch.setattr(subagent_hints, "HINT_MAX_STORE_BYTES", 10)
    capped_pkg = await call(
        "get_subagent_context",
        request(task="Investigate src/parser.py malformed utf8 ValueError handling."),
    )
    assert capped_pkg["status"] == "prepared"
    assert not any(key in h for h in capped_pkg.get("hints", []))

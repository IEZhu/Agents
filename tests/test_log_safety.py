"""Tests for log_interaction pre-write redaction, non-destructive revises, and write_warnings."""
from __future__ import annotations

import json
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

import src.server as server
from src.engine import config
from src.memory.history import HistoryReader


FULL_PERSONA = {
    "agent": "lawyer", "activation_id": "act-1", "bundle_revision": "a" * 64,
    "scope": "Law", "skills_loaded": ["s"], "implants_loaded": [], "rules_loaded": ["r"],
}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    (tmp_path / "CLAUDE.md").write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(server, "_drain_abandoned", False)
    monkeypatch.setattr(server, "is_langfuse_configured", lambda: False)
    config._reset_client_repo_root_cache()
    yield tmp_path
    server.drain_pending_logs(5)
    config._reset_client_repo_root_cache()


async def _log(**kwargs):
    args = {"agent_name": "lawyer", "query": "Summarize the contract.", "response_content": "Summary ready.", **kwargs}
    result = await server.mcp.call_tool("log_interaction", args)
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


def test_glued_parameter_detection_is_narrow():
    from src.memory.log_safety import detect_glued_parameters

    assert detect_glued_parameters({
        "query": "normal",
        "response_content": 'Done.<parameter name="response_content">oops</parameter>',
    }) == ["response_content"]
    assert detect_glued_parameters({
        "query": '<antml:parameter name="query">x</antml:parameter>',
        "response_content": "ok",
    }) == ["query"]
    assert detect_glued_parameters({
        "query": "Explain </action> and </query> XML tags in markdown.",
        "response_content": "Sure: </action> and </query> are plain tags.",
    }) == []


@pytest.mark.asyncio
async def test_prewrite_redaction_protects_history_and_langfuse_and_uses_write_warnings(workspace, monkeypatch):
    """Secrets are redacted before both HistoryWriter and Langfuse, using write_warnings (not warnings)."""
    # Build synthetic test tokens at runtime so tracked test files never contain high-entropy literals.
    jwt = ".".join(["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiJ0ZXN0In0", "sig_" + "AbCdEf0123456789XyZ"])
    cap = "cap_" + "".join(chr(65 + (i * 7) % 26) + chr(97 + (i * 11) % 26) for i in range(20))
    captured_langfuse = {}

    class FakeGen:
        def update(self, **kwargs):
            captured_langfuse["output"] = kwargs.get("output")

    @contextmanager
    def fake_obs(**kwargs):
        if kwargs.get("as_type") == "generation":
            captured_langfuse["input"] = kwargs.get("input")
            captured_langfuse["reasoning"] = (kwargs.get("metadata") or {}).get("reasoning")
            yield FakeGen()
        else:
            yield None

    fake_lf = Mock()
    fake_lf.create_trace_id.return_value = "trace-1"
    fake_lf.start_as_current_observation.side_effect = fake_obs
    monkeypatch.setattr(server, "is_langfuse_configured", lambda: True)
    monkeypatch.setattr(server, "langfuse", fake_lf)
    monkeypatch.setattr(server.readiness, "is_warming", lambda: False)

    response = await _log(
        query=f"Check Bearer {jwt}",
        response_content=f"Saved with capability: {cap}",
        reasoning=f"Using Bearer {jwt}",
        persona=FULL_PERSONA,
        persona_action="keep",
    )
    assert server.drain_pending_logs(5)
    assert response["history"]["status"] == "recorded"
    assert response["attribution"] == "client-reported"
    assert "warnings" not in response  # attribution warnings stay separate
    assert any("redaction_applied" in item for item in response["write_warnings"])

    journal_text = (workspace / "history.md").read_text(encoding="utf-8")
    assert jwt not in journal_text and cap not in journal_text
    # Read by key: without the observation there would be nothing to find a secret in.
    assert jwt not in captured_langfuse["input"] and captured_langfuse["input"].startswith("Check")
    assert cap not in captured_langfuse["output"] and captured_langfuse["output"].startswith("Saved")
    assert jwt not in captured_langfuse["reasoning"] and captured_langfuse["reasoning"].startswith("Using")


@pytest.mark.asyncio
async def test_a_secret_in_a_file_name_is_redacted_and_the_other_names_and_tags_stay(workspace):
    cap = "cap_" + "".join(chr(65 + (i * 7) % 26) + chr(97 + (i * 11) % 26) for i in range(20))
    files = ["src/server.py", f"notes/{cap}.md", "docs/память.md"]
    response = await _log(files=files, tags=["#token-economy", "#release"])
    assert response["history"]["status"] == "recorded"
    assert any("redaction_applied" in item and "files[1]" in item for item in response["write_warnings"])
    entry, = HistoryReader(str(workspace / "history.md")).read_all()
    assert (entry.files[0], entry.files[2]) == (files[0], files[2]) and len(entry.files) == 3
    assert cap not in (workspace / "history.md").read_text(encoding="utf-8")
    assert entry.tags == ["#token-economy", "#release"]  # a tag filter matches the whole tag


@pytest.mark.asyncio
async def test_unclean_redaction_withholds_field_in_both_sinks(workspace, monkeypatch):
    from src.memory import log_safety

    monkeypatch.setattr(log_safety, "_redact_text", lambda text, known, deadline: (text, False))
    response = await _log(query="sensitive input", response_content="sensitive answer")
    assert server.drain_pending_logs(5)
    assert response["history"]["status"] == "recorded"
    assert any("redaction_withheld" in item for item in response["write_warnings"])
    journal_text = (workspace / "history.md").read_text(encoding="utf-8")
    assert "sensitive input" not in journal_text and "sensitive answer" not in journal_text
    entry, = HistoryReader(str(workspace / "history.md")).read_all()
    assert set(entry.metadata["redaction"]["withheld"]) == {"query", "response_content"}


@pytest.mark.asyncio
async def test_revises_preserves_substantive_entry_against_short_note_overwrite(workspace):
    long_answer = "Detailed technical analysis of the protocol and migration constraints. " * 8
    first = await _log(response_content=long_answer, idempotency_key="turn-keep-1")
    assert first["history"]["status"] == "recorded"
    assert server.drain_pending_logs(5)

    short_revise = await _log(response_content="Done.", idempotency_key="turn-keep-1", revises=True)
    assert short_revise["history"]["status"] == "kept"
    assert any("revises_kept" in item for item in short_revise["write_warnings"])
    assert server.drain_pending_logs(5)
    entry, = HistoryReader(str(workspace / "history.md")).read_all()
    assert "Detailed technical analysis" in entry.outcome

    full_revise = await _log(
        response_content="Updated detailed technical analysis with all pre-mortem fixes applied. " * 6,
        idempotency_key="turn-keep-1",
        revises=True,
    )
    assert full_revise["history"]["status"] == "recorded"
    assert "replaced" in full_revise["history"]
    assert server.drain_pending_logs(5)
    entry, = HistoryReader(str(workspace / "history.md")).read_all()
    assert "Updated detailed technical analysis" in entry.outcome


FOOTER = "**Agent**: software_engineer · **Skills**: skill-dev-testing · **Rules**: no-fabrication · [Agents-Core](http://127.0.0.1/ui)"
SENTENCE = "The label ends every answer, so this one explains at length where it comes from and who reads it. " * 4


@pytest.mark.parametrize(("earlier", "body"), [
    ("**Agent**: is the first word of a footer. " + SENTENCE, "**Agent**: is the first word of a footer. " + SENTENCE),
    (f"{FOOTER}\n\nis what an answer ends with. " + SENTENCE, f"{FOOTER} is what an answer ends with. " + SENTENCE),
    (SENTENCE + "\n\n" + FOOTER, SENTENCE),
    (" ".join((SENTENCE + FOOTER).split()), SENTENCE),  # as an entry's one-line outcome holds it
], ids=["a label", "a quoted footer", "the footer", "the footer on one line"])
def test_only_the_footer_that_ends_an_answer_is_left_out_of_its_length(earlier, body):
    """CodeRabbit on #1191: an answer that began with the label had no length, so any note replaced it."""
    from src.memory.log_safety import answer_body, is_destructive_revision

    assert answer_body(earlier) == " ".join(body.split())
    assert is_destructive_revision("Done.\n\n" + FOOTER, earlier)
    assert not is_destructive_revision(earlier, earlier)


@pytest.mark.asyncio
async def test_glued_parameters_warn_without_dropping_turn_and_clean_turns_omit_write_warnings(workspace):
    glued = await _log(response_content='Answer.<parameter name="tags">["x"]</parameter>')
    assert glued["history"]["status"] == "recorded"
    assert any("glued_parameters" in item for item in glued["write_warnings"])

    clean = await _log(query="Explain </action> tags", response_content="They are plain XML tags.")
    assert clean["history"]["status"] == "recorded"
    assert "write_warnings" not in clean

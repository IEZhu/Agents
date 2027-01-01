"""log_interaction through FastMCP: malformed attribution never costs the turn."""

import json
import os
from unittest.mock import AsyncMock, Mock

import pytest

import src.server as server
from src.engine import config
from src.memory import entry_actuality
from src.memory import record as turn_record
from src.memory.history import HistoryReader, HistoryWriter

BASE = {"agent_name": "lawyer", "query": "q", "response_content": "r"}
FULL = {
    "agent": "lawyer", "activation_id": "act-1", "bundle_revision": "a" * 64,
    "scope": "Law", "skills_loaded": ["s"], "implants_loaded": [], "rules_loaded": ["r"],
}
TOOLS = ("log_interaction", "route_and_load", "get_agent_context", "refresh_persona_context", "run_flow")
# Claude Code shows this many characters of a server's instructions: 4,096 since v2.1.296,
# 2,048 before (#421, #508). Older clients are still in use, so the shorter window holds
# the directives every turn needs and the longer one the first-work rule and the delegation
# trigger; the exchange itself is in the delegation tools' descriptions (#734).
OLDER_CLAUDE_CODE_WINDOW = 2048
CLAUDE_CODE_WINDOW = 4096


@pytest.fixture(autouse=True)
def reset_drain_state(monkeypatch):
    monkeypatch.setattr(server, "_drain_abandoned", False)
    monkeypatch.setattr(server, "is_langfuse_configured", lambda: False)


@pytest.fixture
def writer(monkeypatch):
    mock = Mock()
    mock.return_value.append_entry.return_value = {"status": "recorded"}
    monkeypatch.setattr(server, "HistoryWriter", mock)
    return mock


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    (tmp_path / "CLAUDE.md").write_text("")
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    config._reset_client_repo_root_cache()
    yield tmp_path
    server.drain_pending_logs(5)
    config._reset_client_repo_root_cache()


async def call(**extra):
    result = await server.mcp.call_tool("log_interaction", {**BASE, **extra})
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


def entries(writer):
    assert server.drain_pending_logs(5)
    return writer.return_value.append_entry.call_args_list



@pytest.mark.asyncio
async def test_journal_false_keeps_the_turn_out_of_every_sink(writer, workspace):
    """#701: the signal that a turn is not to be journaled, which a Stop hook logging turns honours too."""
    response = await call(journal=False, idempotency_key="k-1", record={"v": 1})
    assert response["history"] == {"status": "withheld", "state": "not_written"}
    assert "timestamp" in response and "request_id" in response
    assert server.drain_pending_logs(5)
    writer.return_value.append_entry.assert_not_called()
    assert not (workspace / "history.md").exists()

@pytest.mark.asyncio
@pytest.mark.parametrize("persona,missing_or_invalid", [
    ({"agent": "lawyer", "activation_id": "a"}, "bundle_revision"),
    ({"agent": "lawyer", "activation_id": "a", "bundle_revision": "a" * 64}, "scope"),
    ({"agent": "lawyer", "activation_id": "a", "scope": "s"}, "bundle_revision"),
    ({**FULL, "bundle_revision": "abc"}, "bundle_revision"),
    ("lawyer", "bundle_revision"),
    (json.dumps({"agent": "lawyer", "activation_id": "a"}), "bundle_revision"),
    ({**FULL, "footer": "**Agent**: lawyer"}, "footer"),
])
async def test_malformed_persona_is_written_unverified(writer, persona, missing_or_invalid):
    response = await call(persona=persona, persona_action="keep")
    assert response["attribution"] == "unverified"
    assert missing_or_invalid in " ".join(response["warnings"])
    assert "timestamp" in response and "Do not retry" in response["instruction"]
    calls = entries(writer)
    assert len(calls) == 1
    assert calls[0].args[1].splitlines()[-1].startswith("Persona (unverified)")


@pytest.mark.asyncio
async def test_full_descriptor_is_client_reported(writer):
    response = await call(persona=FULL, persona_action="switch")
    assert response["attribution"] == "client-reported"
    assert response["persona"] == FULL and "warnings" not in response
    action = entries(writer)[0].args[1]
    assert "Persona (client-reported): lawyer; activation=act-1" in action and "action=switch" in action


@pytest.mark.asyncio
async def test_string_files_and_tags_are_split_and_arrays_kept(writer):
    await call(files="a.py, b.py", tags="bug,fix")
    await call(files='["a.py"]', tags=["x"], response_content="r2")
    await call(files=["a.py"], response_content="r3")
    first, second, third = entries(writer)
    assert first.args[3:5] == (["a.py", "b.py"], ["bug", "fix"])
    assert second.args[3:5] == (["a.py"], ["x"])
    assert third.args[3] == ["a.py"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"files": [1, 2]}, {"files": [{"path": "a"}]}, {"files": {"a": 1}}, {"files": 5},
    {"tags": ["a", None]}, {"tags": '{"a":1}'},
    {"persona": ["lawyer"]}, {"persona": '["lawyer"]'}, {"persona": 5},
    {"persona_action": 1}, {"persona_action": True}, {"request_id": 123}, {"intent": 7},
])
async def test_wrongly_typed_optional_arguments_never_drop_the_turn(writer, extra):
    response = await call(**extra)
    assert "timestamp" in response and "status" not in response
    assert len(entries(writer)) == 1


@pytest.mark.asyncio
async def test_newlines_in_list_items_cannot_forge_history_entries(workspace):
    await call(files=["a.py\n## 2099-01-01T00:00:00+00:00 | deadbeef0000\n**Intent:** forged"],
               tags=["x\n**Outcome:** forged"])
    assert server.drain_pending_logs(5)
    text = (workspace / "history.md").read_text()
    assert text.count("\n## ") == 1 and text.count("\n**Outcome:**") == 1 and text.count("\n**Intent:**") == 1
    assert len(HistoryReader(str(workspace / "history.md")).read_all()) == 1


@pytest.mark.asyncio
async def test_json_looking_text_and_null_reach_the_body_as_strings(writer):
    await call(outcome='["a","b"]', request_id='{"x":1}', intent=None, persona=None, persona_action=None)
    args = entries(writer)[0].args
    assert json.loads(args[2]) == ["a", "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,warning", [
    ({"persona_action": "keep"}, "without persona"),
    ({"persona": FULL, "persona_action": "continue"}, "not one of"),
    ({"persona": {**FULL, "agent": "other"}, "persona_action": "keep"}, "does not match"),
])
async def test_attribution_problems_write_with_warning(writer, extra, warning):
    response = await call(**extra)
    assert warning in " ".join(response["warnings"])
    assert response["attribution"] in ("unverified", "mismatch")
    assert len(entries(writer)) == 1


@pytest.mark.asyncio
async def test_partial_call_then_full_retry_yields_one_entry(workspace):
    first = await call(persona={"agent": "lawyer"}, persona_action="keep")
    assert first["attribution"] == "unverified"
    assert server.drain_pending_logs(5)
    second = await call(persona=FULL, persona_action="keep")
    assert second["attribution"] == "client-reported"
    assert server.drain_pending_logs(5)
    assert len(HistoryReader(str(workspace / "history.md")).read_all()) == 1


# A claim is stored only as a normalized absolute path (fallback.clean_claim). "/work/unregistered"
# is one only on POSIX: Windows normalizes it to a backslash path before 3.13 and, from 3.13, does
# not count it as absolute at all, so the claim is built for the platform the test runs on.
CLAIMED = os.path.abspath(os.path.join(os.sep, "work", "unregistered"))


class Refusing:
    claimed = CLAIMED
    client = "codex"

    def require_root(self):
        raise server.WorkspaceError("workspace_required: no workspace")


@pytest.mark.asyncio
async def test_a_turn_without_a_project_goes_to_the_fallback_journal(writer, monkeypatch, fallback_journal):
    """#292: the turn is kept, with the directory the client named, and nothing is written there."""
    monkeypatch.setattr(server, "resolve_client_context", AsyncMock(return_value=Refusing()))
    response = await call(persona=FULL)
    assert response["timestamp"] and response["history"] == {"status": "recorded"}
    assert response["workspace"] == {"root": None, "source": "fallback", "claimed": CLAIMED,
                                     "reason": "workspace_required", "detail": "workspace_required: no workspace",
                                     "journal": str(fallback_journal / "history.md")}
    assert "fallback journal" in response["instruction"] and "Mention this once" in response["instruction"]
    assert server.drain_pending_logs(5)
    assert writer.call_args.args == (str(fallback_journal / "history.md"), str(fallback_journal / "history"))
    metadata = writer.return_value.append_entry.call_args.args[5]
    assert metadata["claimed_workspace"] == CLAIMED and metadata["unresolved"] == "workspace_required"
    assert metadata["client"] == "codex"


@pytest.mark.asyncio
async def test_without_the_fallback_journal_a_workspace_error_still_writes_nothing(writer, monkeypatch):
    def unavailable(*args, **kwargs):
        raise PermissionError("read-only state")
    monkeypatch.setattr(server, "resolve_client_context", AsyncMock(return_value=Refusing()))
    monkeypatch.setattr(server.fallback, "journal_root", unavailable)
    response = await call(persona=FULL)
    assert response["status"] == "ERROR" and "timestamp" not in response
    assert response["instruction"].startswith("Nothing was logged.")
    writer.assert_not_called()


RECORD = {"v": 1, "kind": "report", "findings": [{"slug": "delegation", "status": "missed",
                                                  "miss_at": "2026-11-19T14:00:00+01:00", "level": "V2"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [RECORD, json.dumps(RECORD)])
async def test_a_record_is_nested_under_its_own_key(writer, given):
    response = await call(record=given)
    assert response["record"] == {"status": "written", "bytes": turn_record.size(turn_record.validate(RECORD)[0])}
    metadata = entries(writer)[0].args[5]
    assert metadata["record"]["findings"][0]["miss_at"] == "2026-11-19T13:00:00+00:00"
    assert not set(turn_record.SCHEMA_V1.fields) & set(metadata)  # never merged at the top level
    assert metadata["answer_timestamp"] == response["timestamp"]


@pytest.mark.asyncio
async def test_a_record_beside_the_fallback_keys_leaves_them_alone(writer, monkeypatch, fallback_journal):
    monkeypatch.setattr(server, "resolve_client_context", AsyncMock(return_value=Refusing()))
    await call(record={**RECORD, "kind": "status"})
    assert server.drain_pending_logs(5)
    metadata = writer.return_value.append_entry.call_args.args[5]
    assert metadata["claimed_workspace"] == CLAIMED and metadata["record"]["kind"] == "status"
    assert "claimed_workspace" not in metadata["record"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad,where", [
    ({"kind": "report"}, "record.v"),
    ({**RECORD, "note": "free text"}, "record: 1 key(s)"),
    ({**RECORD, "session": "/Users/someone/project"}, "record.session"),
    ("not json", "record: a JSON object"),
    ([RECORD], "record: a JSON object"),
])
async def test_an_invalid_record_writes_nothing_and_names_the_place(writer, bad, where):
    response = await call(record=bad)
    assert response["status"] == "ERROR" and response["message"] == "invalid_record"
    assert response["record"] == {"status": "not_written"}
    assert any(problem.startswith(where) for problem in response["record_errors"]), response
    assert response["instruction"].startswith("Nothing was logged.") and "timestamp" not in response
    assert "/Users/someone" not in json.dumps(response) and "free text" not in json.dumps(response)
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_a_record_lands_in_the_journal_and_reads_back_whole(workspace):
    response = await call(record=RECORD, tags=["thread-close"])
    assert response["record"]["status"] == "written"
    assert server.drain_pending_logs(5)
    text = (workspace / "history.md").read_text()
    assert text.count("**Meta:**") == 1 and '"record": {' in text
    listed = json.loads(await server.read_history(tag="thread-close"))
    entry, = listed["entries"]
    assert entry["metadata"]["record"] == turn_record.validate(RECORD)[0]
    again = await call(record={**RECORD, "kind": "status"}, tags=["thread-close"])
    assert again["history"]["status"] == "duplicate" and again["record"]["status"] == "duplicate"
    assert "record was not stored" in again["instruction"]
    assert server.drain_pending_logs(5)
    assert [e.metadata["record"]["kind"] for e in HistoryReader(str(workspace / "history.md")).read_all()] == ["report"]


@pytest.mark.asyncio
@pytest.mark.parametrize("history,status", [
    ({"status": "error", "state": "unknown", "error": "history_unwritable"}, "unknown"),
    ({"status": "error", "state": "rejected", "error": "idempotency_conflict"}, "not_written"),
])
async def test_a_failed_write_says_whether_its_record_may_have_landed(writer, history, status):
    writer.return_value.append_entry.return_value = history
    response = await call(record=RECORD)
    assert response["record"]["status"] == status
    assert "record was not stored" not in response["instruction"]



ACTUALITY = {"observed_at": "2026-12-07", "valid_until": "2026-12-31T10:00:00+03:00",
             "supersedes": ["ABCDEF012345"]}
STORED_ACTUALITY = {"observed_at": "2026-12-07", "valid_until": "2026-12-31T07:00:00+00:00",
                    "supersedes": ["abcdef012345"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [ACTUALITY, json.dumps(ACTUALITY)])
async def test_actuality_is_nested_under_its_own_key(writer, given):
    """#876: what the answer says about how current it is sits beside the server's keys, never among them."""
    response = await call(actuality=given)
    assert response["actuality"] == {"status": "written"}
    metadata = entries(writer)[0].args[5]
    assert metadata["actuality"] == STORED_ACTUALITY
    assert not set(entry_actuality.FIELDS) & set(metadata)
    assert metadata["answer_timestamp"] == response["timestamp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [{}, {"supersedes": []}])
async def test_an_actuality_that_says_nothing_leaves_no_key(writer, empty):
    response = await call(actuality=empty)
    assert "actuality" not in response and response["history"]["status"] == "recorded"
    assert "actuality" not in entries(writer)[0].args[5]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad,where", [
    ({**ACTUALITY, "note": "free text"}, "actuality: 1 key(s)"),
    ({"observed_at": "the day before yesterday"}, "actuality.observed_at"),
    ({"review_by": "2026-02-30"}, "actuality.review_by"),
    ({"supersedes": ["/Users/someone/project"]}, "actuality.supersedes"),
    ("not json", "actuality: a JSON object"),
    ([ACTUALITY], "actuality: a JSON object"),
])
async def test_an_invalid_actuality_writes_nothing_and_names_the_place(writer, bad, where):
    response = await call(actuality=bad)
    assert response["status"] == "ERROR" and response["message"] == "invalid_actuality"
    assert response["actuality"] == {"status": "not_written"}
    assert any(problem.startswith(where) for problem in response["actuality_errors"]), response
    assert response["instruction"].startswith("Nothing was logged.") and "timestamp" not in response
    for echoed in ("/Users/someone", "free text", "yesterday"):
        assert echoed not in json.dumps(response)
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_actuality_changes_neither_the_id_nor_an_earlier_entry(workspace):
    """#876: the id hashes intent, action and outcome, and a replacement is declared by the new
    entry alone, so the entry it replaces stays byte for byte as it was written."""
    first = await call(response_content="the first answer")
    assert server.drain_pending_logs(5)
    replaced = first["history"]["entry_id"]
    before = (workspace / "history.md").read_text()
    second = await call(response_content="the corrected answer", actuality={"supersedes": [replaced]})
    assert second["actuality"] == {"status": "written"}
    assert server.drain_pending_logs(5)
    text = (workspace / "history.md").read_text()
    assert text.startswith(before)  # nothing before the new entry changed
    assert second["history"]["entry_id"] == HistoryWriter._compute_entry_hash("q", "Agent: lawyer", "the corrected answer")
    listed = json.loads(await server.read_history(entry_id=second["history"]["entry_id"]))
    assert listed["entries"][0]["metadata"]["actuality"] == {"supersedes": [replaced]}
    again = await call(response_content="the corrected answer", actuality={"review_by": "2027-01-15"})
    assert again["history"]["status"] == "duplicate" and again["actuality"] == {"status": "duplicate"}
    assert "actuality was not stored" in again["instruction"]
    assert server.drain_pending_logs(5)
    assert (workspace / "history.md").read_text() == text


@pytest.mark.asyncio
async def test_a_keyed_retry_with_another_actuality_is_a_conflict(workspace):
    """The map is part of what a key stands for: the same key with another map is another payload."""
    first = await call(idempotency_key="turn-a", actuality={"review_by": "2027-01-15"})
    assert first["history"]["status"] == "recorded"
    assert server.drain_pending_logs(5)
    same = await call(idempotency_key="turn-a", actuality={"review_by": "2027-01-15"})
    assert same["history"]["status"] == "recorded" and same["history"]["entry_id"] == first["history"]["entry_id"]
    assert server.drain_pending_logs(5)
    other = await call(idempotency_key="turn-a", actuality={"review_by": "2027-02-15"})
    assert other["history"] == {"status": "error", "state": "rejected", "error": "idempotency_conflict"}
    assert other["actuality"] == {"status": "not_written"}
    assert server.drain_pending_logs(5)
    entry, = HistoryReader(str(workspace / "history.md")).read_all()
    assert entry.metadata["actuality"] == {"review_by": "2027-01-15"}


@pytest.mark.asyncio
async def test_a_bounced_turn_revises_its_entry_instead_of_adding_one(workspace):
    """#793: a Stop hook that sends the turn back made the corrected answer a second entry, because a
    changed payload under the same key is a conflict. `revises` replaces it, as the turn-log hook does."""
    first = await call(response_content="the answer the hook sent back", idempotency_key="turn-k")
    assert first["history"]["status"] == "recorded"
    assert server.drain_pending_logs(5)
    second = await call(response_content="the answer the user finally read", idempotency_key="turn-k",
                        revises=True)
    assert second["history"]["status"] == "recorded"
    assert server.drain_pending_logs(5)
    entry, = HistoryReader(str(workspace / "history.md")).read_all()
    assert entry.outcome == "the answer the user finally read"
    assert "the answer the hook sent back" not in (workspace / "history.md").read_text()


@pytest.mark.asyncio
async def test_revises_without_a_key_is_refused_and_nothing_is_written(writer, workspace):
    response = await call(revises=True)
    assert response["status"] == "ERROR" and response["message"] == "revises_needs_idempotency_key"
    assert "timestamp" not in response
    assert "idempotency_key of this turn's earlier call" in response["instruction"]
    writer.return_value.append_entry.assert_not_called()


@pytest.mark.asyncio
async def test_revises_supersedes_whatever_the_key_left(writer, workspace):
    await call(idempotency_key="turn-k", revises=True)
    (_, kwargs), = entries(writer)
    assert kwargs["supersede"] is not None and kwargs["supersede"](object()) is True
    await call(idempotency_key="turn-k")
    assert entries(writer)[1][1]["supersede"] is None

FORBIDDEN = ("anyOf", "oneOf", "allOf", "$ref", "pattern", "enum", "additionalProperties",
             "minLength", "maxLength")


def _walk(schema):
    if isinstance(schema, dict):
        for key, value in schema.items():
            yield key
            yield from _walk(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _walk(item)


@pytest.mark.asyncio
async def test_advertised_schemas_are_renderable():
    schemas = {t.name: t.inputSchema for t in await server.mcp.list_tools() if t.name in TOOLS}
    assert set(schemas) == set(TOOLS)
    for name, schema in schemas.items():
        assert "$defs" not in schema, name
        for prop, spec in schema["properties"].items():
            assert "type" in spec and spec.get("description"), (name, prop)
            assert not {"anyOf", "$ref"} & set(spec), (name, prop)
    keys = {"agent", "activation_id", "bundle_revision", "scope",
            "skills_loaded", "implants_loaded", "rules_loaded"}
    for name, prop in [("log_interaction", "persona"), ("route_and_load", "current_persona"),
                       ("get_agent_context", "current_persona"),
                       ("refresh_persona_context", "current_persona"), ("run_flow", "current_persona")]:
        spec = schemas[name]["properties"][prop]
        assert set(spec["properties"]) == keys
        assert not set(FORBIDDEN) & set(_walk(spec["properties"])), (name, prop)
        assert "required" not in spec
        assert spec["description"]
        lists = {"skills_loaded", "implants_loaded", "rules_loaded"}
        assert {k: v["type"] for k, v in spec["properties"].items()} == {
            k: "array" if k in lists else "string" for k in keys}, (name, prop)
        assert len(json.dumps(spec, separators=(",", ":"))) <= 480, (name, prop)
    log = schemas["log_interaction"]["properties"]
    for prop in ("persona", "persona_action", "files", "tags", "record", "actuality"):
        assert log[prop]["description"]
    assert log["actuality"]["type"] == "object" and "required" not in log["actuality"]
    assert all(name in log["actuality"]["description"] for name in entry_actuality.FIELDS)
    assert not set(FORBIDDEN) & set(_walk(log["actuality"]))
    assert log["files"]["type"] == "array" and log["tags"]["type"] == "array"
    assert log["record"]["type"] == "object" and "required" not in log["record"]
    assert set(log["record"]["properties"]) == set(turn_record.SCHEMA_V1.fields)
    assert not set(FORBIDDEN) & set(_walk(log["record"]["properties"]))
    assert schemas["log_interaction"]["required"] == ["agent_name", "query", "response_content"]
    assert schemas["refresh_persona_context"]["required"] == ["query", "current_persona"]


def test_log_guidance_in_instructions_ends_before_truncation():
    text = server.mcp.instructions
    end = text.index("Then send the final answer") + len("Then send the final answer")
    assert end < OLDER_CLAUDE_CODE_WINDOW
    assert "all 7 keys" in text[:end]


@pytest.mark.parametrize("phrase", [
    "If Agents-Core is listed, make every call there, the first too; retry Desktop denials there.",
    "Return its result only.",
    "Complete ROUTE_REQUIRED with get_agent_context in the same turn before answering",
    "A message that ends the turn is a final answer even when it only reports progress",
    "Then send the final answer.",
    "call get_subagent_context before spawning with a canonical agent_name, task, acceptance_criteria",
    "Require status: prepared.",
])
def test_per_turn_directives_stay_inside_the_older_instruction_window(phrase):
    """#508: the directives every turn depends on stay inside the 2,048 characters older Claude
    Code versions show, so new guidance placed ahead of them fails here instead of silently
    dropping them from the window."""
    text = server.mcp.instructions
    assert phrase in text and text.index(phrase) + len(phrase) < OLDER_CLAUDE_CODE_WINDOW


@pytest.mark.parametrize("phrase", [
    "call describe_repo with workspace and the target repo_path before ad hoc exploration.",
    "Call validate_subagent_result for every returned or revised output",
    "require valid: true before accepting it.",
    "Read both tools' descriptions before delegating: they hold the procedure and the artifact rules.",
    "If either endpoint or native spawning is unavailable, report it and work in the parent when practical",
    "no unprepared/full-persona worker or unvalidated result is an automatic fallback.",
    # #734: a deferring client loads the persona tools by exact name before its first call.
    "load route_and_load, get_agent_context and log_interaction with one exact-name selection",
])
def test_first_work_and_the_delegation_trigger_stay_inside_the_current_window(phrase):
    """#508: current Claude Code shows 4,096 characters, enough after the per-turn directives
    for the first-work rule, which a session may need before its first activation, and the
    delegation trigger: validate every output, require valid: true, read the two tools'
    descriptions first, and the fallback when an endpoint is unavailable.

    Until #734 the window had to hold the exchange itself, through the rules on invalid output,
    truncated.produced and edited identities; the window cut two of them once. Those rules now
    live in validate_subagent_result's description, which a deferring client loads when it
    selects the tool (test_the_validation_rules_reach_the_tool_that_needs_them). The fallback
    stays here because a description is out of reach when its server is.
    """
    text = server.mcp.instructions
    assert phrase in text and text.index(phrase) + len(phrase) < CLAUDE_CODE_WINDOW


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", [
    "edit identity fields to make validation pass.",
    "return the diagnostics for correction and validate the revised output again",
    "truncated.produced counting the diagnostics that stage produced, not distinct problems.",
    "Require valid: true before accepting, integrating, citing as verified or marking the delegated work complete",
])
async def test_the_validation_rules_reach_the_tool_that_needs_them(phrase):
    """The rules the 4,096-character window held before #734 now open validate_subagent_result's
    description, which Claude Code shows in full (16,384 characters) once tool search loads it."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    description = " ".join(tools["validate_subagent_result"].description.split())
    assert phrase in description and phrase not in " ".join(server.mcp.instructions.split())


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [
    ("route_and_load", {"query": "x"}),
    ("get_agent_context", {"agent_name": "lawyer", "query": "x"}),
    ("refresh_persona_context", {"query": "x"}),
])
@pytest.mark.parametrize("bad", [{"agent": "lawyer", "activation_id": "a"}, "lawyer"])
async def test_partial_current_persona_is_an_error_naming_fields(monkeypatch, tool, args, bad):
    build = AsyncMock()
    monkeypatch.setattr("src.engine.persona.build_persona_bundle", build)
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "_readiness_problem", AsyncMock(return_value=None))
    result = await server.mcp.call_tool(tool, {**args, "current_persona": bad})
    content = result[0] if isinstance(result, tuple) else result
    response = json.loads(content[0].text)
    assert response["status"] == "ERROR"
    assert "persona" in response["message"] and "persona_block" not in response
    build.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,bad", [("skills", {"skill-a": True}), ("rules", ["ok", 3]), ("implants", 5)])
async def test_set_flow_persona_rejects_malformed_lists_instead_of_clearing(field, bad):
    from mcp.server.fastmcp.exceptions import ToolError
    with pytest.raises(ToolError):
        await server.mcp.call_tool("set_flow_persona", {"flow": "x", "agent": "lawyer", field: bad})


@pytest.mark.asyncio
async def test_generated_request_id_is_in_the_request_diagnostic(writer, monkeypatch):
    seen = []
    monkeypatch.setattr(server, "debug_log", lambda tool, kind, data: seen.append((kind, data)))
    response = await call()
    req = next(d for k, d in seen if k == "req")
    assert req["request_id"] == response["request_id"]


@pytest.mark.asyncio
async def test_the_request_diagnostic_counts_the_files_and_does_not_name_them(writer, monkeypatch):
    seen = []
    monkeypatch.setattr(server, "debug_log", lambda tool, kind, data: seen.append((kind, data)))
    await call(files=["notes/before-redaction.md", "b.py"])
    req = next(d for k, d in seen if k == "req")
    assert req["files_count"] == 2 and "before-redaction" not in repr(seen)


@pytest.mark.asyncio
async def test_a_symlinked_fallback_directory_is_an_error_not_a_crash(writer, monkeypatch):
    def linked():
        raise ValueError("Service directory must not be a symlink")
    monkeypatch.setattr(server, "resolve_client_context", AsyncMock(return_value=Refusing()))
    monkeypatch.setattr(server.fallback, "journal_root", linked)
    response = await call(persona=FULL)
    assert response["status"] == "ERROR" and response["instruction"].startswith("Nothing was logged.")
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_logging_guidance_keeps_the_request_verbatim_apart_from_one_redaction_set():
    """Every surface that says what to log keeps the request verbatim and names the same
    redactions; one revision of #487 dropped the verbatim rule from three of them."""
    from pathlib import Path
    from src.engine.persona import APPLY_INSTRUCTION
    root = Path(__file__).resolve().parents[1]
    tool = {t.name: t for t in await server.mcp.list_tools()}["log_interaction"]
    properties = tool.inputSchema["properties"]
    surfaces = {"APPLY_INSTRUCTION": APPLY_INSTRUCTION, "tool description": tool.description}
    for name in ("scripts/templates/routing-protocol-core.md", "scripts/templates/memory-routing.md",
                 "CLAUDE.md", "docs/routing_flow.md"):
        surfaces[name] = (root / name).read_text(encoding="utf-8")
    redactions = ("capability values", "safe references", "prohibited personal details")
    for name, text in surfaces.items():
        flat = " ".join(text.split())
        assert "request verbatim" in flat, name
        assert all(term in flat for term in redactions), name
    # The two text arguments defer to the tool description, which every listing carries (#734).
    assert "request verbatim, redacted" in properties["query"]["description"]
    assert "redacted" in properties["response_content"]["description"]
    # The server instructions are kept short and defer the redaction set to the tool description.
    assert "query verbatim, redacted as log_interaction's description says" in server.mcp.instructions


@pytest.mark.asyncio
async def test_the_listing_stays_small_and_points_to_the_rest_of_the_contract():
    """A deferring client loads this tool in every session (#734): description plus compact
    schema stay within budget, and what they leave out is in the page they name."""
    from pathlib import Path
    tool = {t.name: t for t in await server.mcp.list_tools()}["log_interaction"]
    size = len(tool.description) + len(json.dumps(tool.inputSchema, separators=(",", ":")))
    # 4,500 until #876, whose `actuality` argument takes 228 characters, its five field names included:
    # the description is the only place they reach a model.
    assert size <= 4700, size
    pointer = "docs/memory-acceptance.md#the-log_interaction-call"
    assert pointer in tool.description
    page = (Path(__file__).resolve().parents[1] / "docs/memory-acceptance.md").read_text(encoding="utf-8")
    assert "\n## The `log_interaction` call\n" in page
    for detail in ("HistoryWriter", "LANGFUSE_PUBLIC_KEY", "warming_up", "workspace_inputs",
                   'source: "fallback"', "history_last_error", "workspace_note", "not part of the hash"):
        assert detail in page, detail


def test_server_choice_guidance_is_visible_before_truncation():
    """#421: a Code-tab session lists Agents-Core and the denied Agents-Core-Desktop; every
    protocol surface says which to call, and Claude Code's shorter window keeps it."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    text = server.mcp.instructions
    for phrase in ("If Agents-Core is listed, make every call there, the first too; retry Desktop denials there.",
                   # The guidance must not push the delegation directive out of the window.
                   "call get_subagent_context before spawning with a canonical agent_name, task, "
                   "acceptance_criteria"):
        assert phrase in text and text.index(phrase) + len(phrase) < OLDER_CLAUDE_CODE_WINDOW, phrase
    for name in ("scripts/templates/routing-protocol-core.md", "CLAUDE.md"):
        flat = " ".join((root / name).read_text(encoding="utf-8").split())
        assert ("When both `Agents-Core` and `Agents-Core-Desktop` are listed, make every call through "
                "`Agents-Core`, the first one included.") in flat, name
        assert "repeat it through `Agents-Core`; never continue without the persona or the log." in flat, name
    reminder = " ".join((root / "scripts/templates/memory-routing.md").read_text(encoding="utf-8").split())
    assert "call `Agents-Core` from the first call on" in reminder

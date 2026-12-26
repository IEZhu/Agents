"""Persona protocol MCP contract and stateless persona activation regressions."""

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Implementation, ListRootsResult, Root

import src.server as server
from src.engine import config as engine_config
from src.engine import persona
from src.schemas.protocol import PersonaDescriptor, RouterDecision


def descriptor(agent="software_engineer", activation="old", revision="a" * 64):
    return PersonaDescriptor(
        agent=agent, activation_id=activation, bundle_revision=revision,
        scope="Implementation and debugging", skills_loaded=["skill-dev-clean-code"],
        implants_loaded=["IterBudget"], rules_loaded=["language-match"],
    )


@pytest.fixture
def bundle(monkeypatch):
    async def build(agent, query, history, tier=None, selection=None):
        return SimpleNamespace(
            agent=agent, bundle_revision="b" * 64, scope=f"Scope of {agent}",
            persona_block=f"Role {agent}", rules_block="General rules",
            skills_block="Role skills", implants_block="Role implants",
            skills_loaded=["skill-dev-clean-code"], implants_loaded=["IterBudget"],
            rules_loaded=["language-match"], tier="standard",
        )
    builder = AsyncMock(side_effect=build)
    monkeypatch.setattr(persona, "build_persona_bundle", builder)
    monkeypatch.setattr(server.router, "update_cache", AsyncMock())
    return builder


@pytest.mark.asyncio
async def test_same_agent_keep_does_not_load_or_learn(bundle):
    active = descriptor()
    response = json.loads(await server.get_agent_context(
        active.agent, "Completely different words within this role", protocol_version=2,
        current_persona=active,
    ))
    assert response["status"] == "NO_CHANGE"
    assert response["persona"] == active.model_dump()
    assert "persona_block" not in response
    assert response["footer"] == persona.persona_footer(active)
    bundle.assert_not_awaited()
    server.router.update_cache.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_complete_replaces_and_never_samples(bundle, monkeypatch):
    """A complete persona switch replaces the bundle without invoking sampling."""
    sample = AsyncMock()
    monkeypatch.setattr("mcp.server.session.ServerSession.create_message", sample)
    response = json.loads(await server.get_agent_context(
        "lawyer", "Read this fictional contract", protocol_version=2,
        current_persona=descriptor(),
    ))
    assert response["status"] == "SUCCESS"
    assert response["replaces_activation_id"] == "old"
    assert response["persona"]["agent"] == "lawyer"
    assert response["persona"]["activation_id"] != "old"
    assert all(response[f"{block}_block"] for block in ("persona", "rules", "skills", "implants"))
    assert "system_prompt" not in response
    assert "lawyer" in response["footer"]
    sample.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_agent_with_numeric_prefix_can_activate(bundle):
    response = json.loads(await server.get_agent_context(
        "3d_print_finder", "Find a printable replacement part", protocol_version=2,
    ))
    assert response["status"] == "SUCCESS"
    assert response["persona"]["agent"] == "3d_print_finder"


@pytest.mark.asyncio
async def test_restore_forces_complete_bundle_even_same_revision(bundle):
    active = descriptor(revision="b" * 64)
    response = json.loads(await server.get_agent_context(
        active.agent, "Restore instructions", protocol_version=2, current_persona=active,
        force_reload=True,
    ))
    assert response["status"] == "SUCCESS"
    assert response["persona"]["bundle_revision"] == active.bundle_revision
    assert response["persona"]["activation_id"] != active.activation_id
    server.router.update_cache.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("revision,status", [("a" * 64, "SUCCESS"), ("b" * 64, "NO_CHANGE")])
async def test_refresh_compares_actual_revision_without_routing(bundle, monkeypatch, revision, status):
    lookup = AsyncMock(side_effect=AssertionError("refresh must not route"))
    monkeypatch.setattr(server.router, "lookup_cache", lookup)
    response = json.loads(await server.refresh_persona_context("Need API skills", descriptor(revision=revision)))
    assert response["status"] == status
    assert response["persona"]["agent"] == "software_engineer"
    assert ("persona_block" in response) == (status == "SUCCESS")
    bundle.assert_awaited_once()
    lookup.assert_not_awaited()
    server.router.update_cache.assert_not_awaited()


# The suite's fixed server date (the server_clock fixture of conftest.py), as an answer states it.
CLOCK = ("Today is 2026-12-07 (UTC+01:00) by the Agents-Core server clock. For date reasoning, not the "
         "answer's time line.")
BLOCKS = ("persona_block", "rules_block", "skills_block", "implants_block")


@pytest.mark.asyncio
async def test_every_applied_or_kept_activation_states_todays_date(bundle, monkeypatch):
    """#869: nothing told the model the date, so every SUCCESS and NO_CHANGE does, in ``clock``."""
    active = descriptor(revision="b" * 64)
    cached = RouterDecision(target_agent="lawyer", confidence=1, reasoning="cache")
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=cached))
    monkeypatch.setattr(server.router, "keyword_veto", Mock(return_value=None))
    load, refresh, route = server.get_agent_context, server.refresh_persona_context, server.route_and_load
    answers = {
        "first activation": ("SUCCESS", await load("lawyer", "q", protocol_version=2)),
        "switch": ("SUCCESS", await load("lawyer", "q", protocol_version=2, current_persona=active)),
        "restore": ("SUCCESS", await load(active.agent, "q", protocol_version=2, current_persona=active,
                                          force_reload=True)),
        "refresh of a changed bundle": ("SUCCESS", await refresh("q", descriptor())),
        "routed switch": ("SUCCESS", await route("q", protocol_version=2, current_persona=active)),
        "same agent": ("NO_CHANGE", await load(active.agent, "q", protocol_version=2, current_persona=active)),
        "refresh of an unchanged bundle": ("NO_CHANGE", await refresh("q", active)),
        "routed to the active agent": ("NO_CHANGE", await route("q", protocol_version=2,
                                                                current_persona=descriptor("lawyer"))),
    }
    for name, (status, raw) in answers.items():
        response = json.loads(raw)
        assert response["status"] == status, name
        assert response["clock"] == CLOCK, name


@pytest.mark.asyncio
async def test_the_date_sits_beside_the_bundle_and_never_in_it(bundle, server_clock):
    """The four blocks are what bundle_revision hashes, so the date has a field of its own: on
    another day and in another time zone only that field differs."""
    first = json.loads(await server.get_agent_context("lawyer", "q", protocol_version=2))
    server_clock(datetime(2026, 12, 8, 0, 5, tzinfo=timezone(-timedelta(hours=8))))
    second = json.loads(await server.get_agent_context("lawyer", "q", protocol_version=2))
    assert first["clock"] == CLOCK
    assert second["clock"] == CLOCK.replace("2026-12-07 (UTC+01:00)", "2026-12-08 (UTC-08:00)")
    undated = (*BLOCKS, "footer", "instruction", "instruction_revision")
    assert {key: first[key] for key in undated} == {key: second[key] for key in undated}
    assert {**first["persona"], "activation_id": ""} == {**second["persona"], "activation_id": ""}
    for response, day in ((first, "2026-12-07"), (second, "2026-12-08")):
        assert day not in json.dumps([response["persona"], *(response[key] for key in undated)])


@pytest.mark.asyncio
async def test_an_intermediate_or_failed_answer_states_no_date(bundle, monkeypatch):
    """A ROUTE_REQUIRED is followed by a load in the same turn and an ERROR applied nothing."""
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=None))
    routed = json.loads(await server.route_and_load("SQL?", protocol_version=2, current_persona=descriptor()))
    bundle.side_effect = FileNotFoundError("Missing required rule")
    failed = json.loads(await server.get_agent_context("lawyer", "Switch", protocol_version=2,
                                                       current_persona=descriptor()))
    assert (routed["status"], failed["status"]) == ("ROUTE_REQUIRED", "ERROR")
    assert "clock" not in routed and "clock" not in failed


@pytest.mark.asyncio
async def test_failed_bundle_does_not_activate_or_learn(bundle):
    bundle.side_effect = FileNotFoundError("Missing required rule")
    active = descriptor()
    before = active.model_dump()
    response = json.loads(await server.get_agent_context(
        "lawyer", "Switch", protocol_version=2, current_persona=active,
    ))
    assert response["status"] == "ERROR"
    assert "persona" not in response and "persona_block" not in response
    assert active.model_dump() == before
    server.router.update_cache.assert_not_awaited()


@pytest.mark.asyncio
async def test_parallel_dialogues_and_expired_session_cache_are_independent(bundle, monkeypatch):
    from cachetools import TTLCache
    monkeypatch.setattr(server, "SESSION_CACHE", TTLCache(1, 0))
    alice, bob = descriptor(activation="alice"), descriptor("lawyer", "bob")
    responses = await asyncio.gather(
        server.get_agent_context("literary_writer", "Switch", protocol_version=2, current_persona=alice),
        server.get_agent_context("lawyer", "Continue", protocol_version=2, current_persona=bob),
    )
    switched, kept = map(json.loads, responses)
    assert switched["replaces_activation_id"] == "alice"
    assert kept["persona"] == bob.model_dump()
    assert len(server.SESSION_CACHE) == 0
    bundle.assert_awaited_once()


@pytest.mark.asyncio
async def test_route_checks_keyword_veto_and_passes_history(bundle, monkeypatch):
    cached = RouterDecision(target_agent="software_engineer", confidence=1, reasoning="cache")
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=cached))
    monkeypatch.setattr(server.router, "keyword_veto", Mock(return_value="lawyer"))
    response = json.loads(await server.route_and_load(
        "Налоги?", protocol_version=2, current_persona=descriptor(),
        chat_history="Fictional contract",
    ))
    assert response["persona"]["agent"] == "lawyer"
    server.router.lookup_cache.assert_awaited_once_with("Налоги?", {"history_text": "Fictional contract"})


@pytest.mark.asyncio
async def test_meta_route_lets_the_bundle_choose_its_tier(bundle, monkeypatch):
    # A forced lite tier skipped the bundle's lite-to-standard promotion, and
    # NO_CHANGE then kept universal_agent without implants for the conversation.
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=None))
    response = json.loads(await server.route_and_load("hi", protocol_version=2))
    assert response["status"] == "SUCCESS"
    assert response["persona"]["agent"] == "universal_agent"
    assert bundle.call_args.args[0] == "universal_agent"
    assert bundle.call_args.kwargs.get("tier") is None


@pytest.mark.asyncio
async def test_v2_route_uncertain_returns_candidates_preserving_activation(bundle, monkeypatch):
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=None))
    response = json.loads(await server.route_and_load("SQL?", protocol_version=2, current_persona=descriptor()))
    assert response["status"] == "ROUTE_REQUIRED"
    assert response["candidates"]
    assert response["replaces_activation_id"] == "old"
    bundle.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_descriptor_and_unknown_version_fail_without_load(bundle):
    malformed = descriptor().model_dump()
    malformed["bundle_revision"] = "not-a-sha256"
    for kwargs in [{"protocol_version": 2, "current_persona": malformed}, {"protocol_version": 3}]:
        response = json.loads(await server.get_agent_context("lawyer", "Switch", **kwargs))
        assert response["status"] == "ERROR"
    bundle.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 3])
async def test_removed_protocol_versions_return_error_without_routing_or_loading(bundle, monkeypatch, version):
    lookup = AsyncMock(side_effect=AssertionError("unsupported version must not route"))
    enrich = AsyncMock(side_effect=AssertionError("unsupported version must not enrich"))
    route, load = AsyncMock(), AsyncMock()
    monkeypatch.setattr(server.router, "lookup_cache", lookup)
    monkeypatch.setattr(server, "_load_and_enrich", enrich)
    monkeypatch.setattr(server, "route_persona", route)
    monkeypatch.setattr(server, "load_persona", load)
    responses = [
        json.loads(await server.route_and_load("Налоги?", protocol_version=version)),
        json.loads(await server.get_agent_context("lawyer", "Switch", protocol_version=version)),
    ]
    for response in responses:
        assert response["status"] == "ERROR"
        assert response["protocol_version"] == 2
        assert "protocol 1 was removed" in response["message"]
        assert "protocol_version=2" in response["message"]
        assert "persona" not in response and "system_prompt" not in response
    for dependency in (lookup, enrich, route, load, bundle, server.router.update_cache):
        dependency.assert_not_awaited()


@pytest.mark.asyncio
async def test_logging_writes_mismatched_attribution_with_warning(monkeypatch):
    writer = Mock()
    writer.return_value.append_entry.return_value = {"status": "recorded"}
    monkeypatch.setattr(server, "HistoryWriter", writer)
    monkeypatch.setattr(server, "is_langfuse_configured", lambda: False)
    response = json.loads(await server.log_interaction("lawyer", "q", "r", persona=descriptor(), persona_action="keep"))
    assert response["attribution"] == "mismatch"
    assert "does not match" in " ".join(response["warnings"])
    assert "Do not retry" in response["instruction"] and "timestamp" in response
    assert server.drain_pending_logs(5)
    assert "Persona (mismatch)" in writer.return_value.append_entry.call_args.args[1]


@pytest.mark.asyncio
async def test_logging_records_client_reported_activation(monkeypatch):
    writer = Mock()
    writer.return_value.append_entry.return_value = {"status": "written"}
    monkeypatch.setattr(server, "HistoryWriter", writer)
    monkeypatch.setattr(server, "is_langfuse_configured", lambda: False)
    active = descriptor()
    response = json.loads(await server.log_interaction(active.agent, "q", "r", persona=active, persona_action="keep"))
    assert response["persona"] == active.model_dump()
    assert response["persona_action"] == "keep"
    assert response["attribution"] == "client-reported"
    assert server.drain_pending_logs(5)
    written_action = writer.return_value.append_entry.call_args.args[1]
    assert active.activation_id in written_action and active.bundle_revision in written_action


@pytest.fixture
def system32_cwd(tmp_path, monkeypatch):
    """A stdio server started like the Claude desktop app's: in (a stand-in for)
    C:\\Windows\\System32, without CLAUDE_PROJECT_DIR."""
    windows = tmp_path / "Windows"
    (windows / "System32").mkdir(parents=True)
    # The marker keeps the walk-up inside tmp_path; its directory is still refused.
    (windows / "CLAUDE.md").write_text("")
    monkeypatch.setattr(engine_config, "_windows_directory", lambda: windows.resolve())
    monkeypatch.delenv("AGENTS_CLIENT_REPO_ROOT", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(windows / "System32")
    engine_config._reset_client_repo_root_cache()
    yield windows
    engine_config._reset_client_repo_root_cache()


async def _log_over_mcp(*workspaces, roots=None):
    """log_interaction calls, one per workspace (None: omitted), through one in-memory MCP session.

    With roots, the client declares the roots capability and answers roots/list
    with them, as the Claude desktop app does with every open session's folder.
    """
    options = {"client_info": Implementation(name="local-agent-mode-Agents-Core", version="1.0.0")}
    if roots is not None:
        async def list_roots(context):
            return ListRootsResult(roots=[Root(uri=root.as_uri()) for root in roots])
        options["list_roots_callback"] = list_roots
    responses = []
    async with create_connected_server_and_client_session(
        server.mcp, read_timeout_seconds=timedelta(seconds=30), **options,
    ) as client:
        for index, workspace in enumerate(workspaces):
            arguments = {"agent_name": "software_engineer", "query": "q", "response_content": f"answer {index}"}
            if workspace is not None:
                arguments["workspace"] = str(workspace)
            responses.append(json.loads((await client.call_tool("log_interaction", arguments)).content[0].text))
    return responses


@pytest.mark.asyncio
async def test_logging_refuses_history_in_windows_directory(system32_cwd):
    """Regression: a stdio server started in C:\\Windows\\System32 wrote history.md there."""
    response = json.loads(await server.log_interaction("software_engineer", "q", "r"))
    # #292: the turn goes to the fallback journal, never into the refused directory.
    assert response["workspace"]["source"] == "fallback" and response["workspace"]["reason"] == "workspace_unsafe"
    assert "hint" not in response  # no client named it: nothing says the desktop app started it
    assert server.drain_pending_logs(5)
    assert sorted(path.name for path in system32_cwd.rglob("*")) == ["CLAUDE.md", "System32"]


@pytest.mark.asyncio
async def test_sessions_sharing_one_server_log_to_their_own_projects(system32_cwd, tmp_path, monkeypatch):
    """The Claude desktop app serves all its Code sessions from one server started in System32."""
    monkeypatch.setattr(server, "is_langfuse_configured", lambda: False)
    monkeypatch.setattr(server, "_drain_abandoned", False)
    first, second = tmp_path / "first", tmp_path / "second"
    for project in (first, second):
        (project / ".git").mkdir(parents=True)

    responses = await _log_over_mcp(first, second, first, roots=[first, second])
    assert server.drain_pending_logs(5)
    for response, project in zip(responses, (first, second, first)):
        assert re.fullmatch(r"\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2}", response["timestamp"])
        assert response["workspace"] == {"root": str(project.resolve()), "source": "workspace"}
    first_history = (first / "history.md").read_text(encoding="utf-8")
    second_history = (second / "history.md").read_text(encoding="utf-8")
    assert "answer 0" in first_history and "answer 2" in first_history and "answer 1" not in first_history
    assert "answer 1" in second_history and "answer 0" not in second_history
    assert sorted(path.name for path in system32_cwd.rglob("*")) == ["CLAUDE.md", "System32"]


@pytest.mark.asyncio
async def test_logging_without_workspace_asks_for_it(system32_cwd, tmp_path):
    """Multiple shared roots require the caller to choose its workspace."""
    project, other = tmp_path / "project", tmp_path / "other"
    for root in (project, other):
        (root / ".git").mkdir(parents=True)
    [response] = await _log_over_mcp(None, roots=[project, other])
    assert response["status"] == "ERROR" and "timestamp" not in response
    assert response["message"].startswith("workspace_required: the client has no unique workspace;")
    assert "pass workspace" in response["message"]
    assert "retry once with workspace" in response["instruction"]
    assert response["pid"] == os.getpid()
    assert response["workspace_inputs"] == {
        "cwd": os.getcwd(), "claude_project_dir": False, "agents_client_repo_root": False,
        "client": "local-agent-mode-Agents-Core", "roots": True,
    }
    # The desktop app started this server: the refusal says so and names its configuration (#231).
    assert "claude_desktop_config.json" in response["hint"] and "Agents-Core-Desktop" in response["hint"]
    assert not (project / "history.md").exists()
    assert not (other / "history.md").exists()
    assert sorted(path.name for path in system32_cwd.rglob("*")) == ["CLAUDE.md", "System32"]


@pytest.mark.asyncio
async def test_logging_without_workspace_uses_the_only_shared_root(system32_cwd, tmp_path):
    """A single MCP root is an unambiguous project, even when the server cwd is unsafe."""
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    [response] = await _log_over_mcp(None, roots=[project])
    assert response["workspace"] == {"root": str(project.resolve()), "source": "workspace"}
    assert re.fullmatch(r"\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2}", response["timestamp"])
    assert server.drain_pending_logs(5)
    assert "answer 0" in (project / "history.md").read_text(encoding="utf-8")
    assert sorted(path.name for path in system32_cwd.rglob("*")) == ["CLAUDE.md", "System32"]


@pytest.mark.asyncio
async def test_workspace_outside_the_roots_writes_nothing(system32_cwd, tmp_path):
    inside, outside = tmp_path / "inside", tmp_path / "outside"
    for project in (inside, outside):
        (project / ".git").mkdir(parents=True)
    [response] = await _log_over_mcp(outside, roots=[inside])
    # #292: kept in the fallback journal, the directory the call named only recorded.
    assert {key: response["workspace"][key] for key in ("root", "source", "claimed", "reason")} == {
        "root": None, "source": "fallback", "claimed": str(outside), "reason": "workspace_invalid"}
    assert "outside" in response["workspace"]["detail"]  # why, as the roots check said it
    assert "do not retry" in response["instruction"]
    assert server.drain_pending_logs(5)
    assert not (outside / "history.md").exists()


@pytest.mark.asyncio
async def test_without_roots_capability_the_workspace_is_not_trusted(system32_cwd, tmp_path):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    [response] = await _log_over_mcp(project)
    assert response["workspace"]["source"] == "fallback" and response["workspace"]["reason"] == "workspace_unsafe"
    assert response["workspace"]["claimed"] == str(project)
    assert server.drain_pending_logs(5)
    assert not (project / "history.md").exists()


@pytest.mark.asyncio
async def test_slash_alias_uses_v2_direct_load_with_retrieval_hint(bundle, monkeypatch):
    lookup = AsyncMock(side_effect=AssertionError("explicit role must not route"))
    monkeypatch.setattr(server.router, "lookup_cache", lookup)
    result = await server.mcp.get_prompt("co_lawyer", {
        "query": "fictional contract",
        "current_persona": descriptor().model_dump_json(),
    })
    assert '"protocol_version": 2' in result.messages[0].content.text
    assert '"replaces_activation_id": "old"' in result.messages[0].content.text
    assert bundle.call_args.args[0] == "lawyer"
    assert bundle.call_args.args[1] == "/co_lawyer fictional contract"
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_ask_is_explicit_routing_and_passes_descriptor(bundle, monkeypatch):
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=None))
    result = await server.mcp.get_prompt("ask", {
        "query": "SQL?",
        "current_persona": descriptor().model_dump_json(),
    })
    assert '"status": "ROUTE_REQUIRED"' in result.messages[0].content.text
    assert '"replaces_activation_id": "old"' in result.messages[0].content.text


@pytest.mark.asyncio
async def test_tool_schema_exposes_v2_descriptor_and_optional_defaults():
    tool_list = await server.mcp.list_tools()
    schemas = {tool.name: tool.inputSchema for tool in tool_list}
    for name in ("route_and_load", "get_agent_context"):
        properties = schemas[name]["properties"]
        assert properties["protocol_version"]["default"] == 2
        assert "context_hash" not in properties and "ctx" not in properties
    assert "current_persona" in schemas["get_agent_context"]["properties"]
    assert "force_reload" in schemas["get_agent_context"]["properties"]
    assert schemas["refresh_persona_context"]["required"] == ["query", "current_persona"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command,retrieval_query", [
    ("lawyer", "fictional contract"),
    ("co_lawyer", "/co_lawyer fictional contract"),
])
async def test_agent_prompts_return_persona_bundles_by_default(bundle, command, retrieval_query, monkeypatch):
    enrich = AsyncMock(side_effect=AssertionError("prompts must not use per-query enrichment"))
    route = AsyncMock(side_effect=AssertionError("explicit role must not route"))
    monkeypatch.setattr(server, "_load_and_enrich", enrich)
    monkeypatch.setattr(server.router, "lookup_cache", route)

    result = await server.mcp.get_prompt(command, {"query": "fictional contract"})

    text = result.messages[0].content.text
    assert text.startswith("Requested persona:\n")
    assert '"status": "SUCCESS"' in text
    assert '"replaces_activation_id": null' in text
    assert "SYSTEM INSTRUCTIONS" not in text
    assert bundle.call_args.args[:2] == ("lawyer", retrieval_query)
    enrich.assert_not_awaited()
    route.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query,cached_agent,selected_agent", [
    ("Explain a Python dictionary", "software_engineer", "software_engineer"),
    ("hi", None, "universal_agent"),
])
async def test_ask_routes_cached_or_meta_query_to_bundle(bundle, query, cached_agent, selected_agent, monkeypatch):
    cached = RouterDecision(target_agent=cached_agent, confidence=1, reasoning="cache") if cached_agent else None
    lookup = AsyncMock(return_value=cached)
    enrich = AsyncMock(side_effect=AssertionError("prompts must not use per-query enrichment"))
    monkeypatch.setattr(server.router, "lookup_cache", lookup)
    monkeypatch.setattr(server.router, "keyword_veto", Mock(return_value=None))
    monkeypatch.setattr(server, "_load_and_enrich", enrich)

    result = await server.mcp.get_prompt("ask", {"query": query})

    lookup.assert_awaited_once_with(query, {"history_text": ""})
    enrich.assert_not_awaited()
    assert bundle.call_args.args[0] == selected_agent
    text = result.messages[0].content.text
    assert text.startswith("Requested persona selection:\n")
    assert '"status": "SUCCESS"' in text
    assert text.count(f"User query: {query}") == 1


@pytest.mark.asyncio
async def test_ask_cache_miss_returns_route_required_candidates(bundle, monkeypatch):
    monkeypatch.setattr(server.router, "lookup_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(server.router, "get_agent_catalog", Mock(return_value=[
        {"name": "software_engineer", "role": "Software implementation"},
    ]))
    enrich = AsyncMock()
    monkeypatch.setattr(server, "_load_and_enrich", enrich)

    result = await server.mcp.get_prompt("ask", {"query": "Explain a Python dictionary"})

    text = result.messages[0].content.text
    assert '"status": "ROUTE_REQUIRED"' in text
    assert '"software_engineer"' in text
    assert "protocol_version=2" in text
    enrich.assert_not_awaited()
    bundle.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_client_call_with_context_hash_reaches_protocol_2_routing(monkeypatch):
    """Protocol 1 instructions omit protocol_version and send context_hash; the MCP
    boundary must ignore the unknown argument and route with protocol 2."""
    route = AsyncMock(return_value=json.dumps({"protocol_version": 2, "status": "ROUTE_REQUIRED"}))
    monkeypatch.setattr(server, "route_persona", route)

    _, result = await server.mcp.call_tool("route_and_load", {"query": "SQL?", "context_hash": "0123abcd"})

    assert result["protocol_version"] == 2
    route.assert_awaited_once()
    assert route.await_args.args[1] == "SQL?"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ask", "lawyer", "co_lawyer"])
async def test_prompt_protocol_version_is_optional(command):
    prompts = {prompt.name: prompt for prompt in await server.mcp.list_prompts()}
    prompt = prompts[command]
    arguments = {argument.name: argument for argument in prompt.arguments}
    assert set(arguments) == {"query", "current_persona", "protocol_version"}
    assert arguments["query"].required
    assert not arguments["current_persona"].required
    assert not arguments["protocol_version"].required
    assert "Protocol 1" not in prompt.description


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ask", "co_lawyer"])
async def test_prompt_accepts_explicit_protocol_2(command, monkeypatch):
    """Installed protocol 2 instructions tell clients to pass protocol_version=2."""
    result = json.dumps({"status": "NO_CHANGE"})
    monkeypatch.setattr(server, "load_persona", AsyncMock(return_value=result))
    monkeypatch.setattr(server, "route_persona", AsyncMock(return_value=result))

    prompt = await server.mcp.get_prompt(command, {"query": "fictional contract", "protocol_version": "2"})

    assert "NO_CHANGE" in prompt.messages[0].content.text


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ask", "co_lawyer"])
@pytest.mark.parametrize("version", ["1", "3"])
async def test_prompt_rejects_other_protocol_versions_before_loading(command, version, monkeypatch):
    legacy, v2_load, v2_route, lookup = (AsyncMock() for _ in range(4))
    monkeypatch.setattr(server, "_load_and_enrich", legacy)
    monkeypatch.setattr(server, "load_persona", v2_load)
    monkeypatch.setattr(server, "route_persona", v2_route)
    monkeypatch.setattr(server.router, "lookup_cache", lookup)

    prompt = await server.mcp.get_prompt(command, {"query": "fictional contract", "protocol_version": version})

    assert "protocol_version=2 only" in prompt.messages[0].content.text
    for dependency in (legacy, v2_load, v2_route, lookup):
        dependency.assert_not_awaited()


@pytest.mark.asyncio
async def test_initialization_guidance_matches_success_payload(bundle):
    current = json.loads(await server.get_agent_context(
        "lawyer", "fictional contract", protocol_version=2,
    ))
    instructions = server.mcp._mcp_server.create_initialization_options().instructions
    section = instructions.split("Response statuses:\n", 1)[1].split("\n\n", 1)[0]

    # Check the field references delivered during MCP initialization against the
    # actual wire payload.
    success = next(line for line in section.splitlines() if line.startswith("- SUCCESS →"))
    fields = set(re.findall(r"`(\w+)`", success))
    # Only a SUCCESS that route_and_load resolved itself carries alternatives (#734);
    # tests/test_cold_routing.py checks them on that payload.
    assert fields - {"alternatives"} <= current.keys()
    assert fields == {
        "persona", "persona_block", "rules_block", "skills_block", "implants_block",
        "replaces_activation_id", "footer", "alternatives",
    }
    for removed in ("Version 1", "SUCCESS_SAMPLED", "system_prompt", "context_hash"):
        assert removed not in instructions


def test_mcp_initialization_requires_activation_and_attribution_on_the_first_answer():
    instructions = server.mcp._mcp_server.create_initialization_options().instructions
    initial, continuation = instructions.split("Silently assess", 1)

    # Check the guidance actually delivered during MCP initialization, rather
    # than a separate template that a client might never load.
    assert "before the first final answer" in initial.lower()
    assert "get_agent_context" in initial and "route_and_load" in initial
    assert "protocol_version=2" in initial and "current_persona=null" in initial
    assert re.search(r"ROUTE_REQUIRED.*get_agent_context.*before answering", initial, re.DOTALL)
    assert "do not ask permission" in initial.lower()
    assert "keep cannot skip initial activation" in continuation
    route_required = next(line for line in instructions.splitlines() if line.startswith("- ROUTE_REQUIRED →"))
    assert "intermediate result" in route_required and "not an activated persona" in route_required
    assert "Append the exact footer returned with the active bundle" in instructions
    assert instructions.index("call log_interaction") < instructions.index("Then send the final answer")


def test_first_work_bootstrap_reaches_mcp_only_clients():
    # A client may receive only initialization or the application instruction,
    # never the installed CLAUDE.md. Exercise both actual delivery values.
    from src.engine.persona import APPLY_INSTRUCTION

    deliveries = {
        "initialization": server.mcp._mcp_server.create_initialization_options().instructions,
        "application": APPLY_INSTRUCTION,
    }
    for surface, instructions in deliveries.items():
        # The worker exemption comes first; the initialization text then puts the per-turn
        # directives ahead of the first-work guidance to keep them in Claude Code's window (#508).
        worker_end = instructions.index("per-turn log_interaction") + len("per-turn log_interaction")
        worker, ordinary = instructions[:worker_end], instructions[worker_end:]
        assert "For ordinary conversations" in ordinary, surface
        assert "prepared agents-core/subagent/1" in worker, surface
        assert "first-work repository description" in worker, surface
        assert "per-turn log_interaction" in worker, surface
        assert "first time you read, search or change files in a repository or project folder" in ordinary, surface
        assert "call describe_repo with workspace and the target repo_path" in ordinary, surface
        assert "On needs_summary, follow its instruction" in ordinary, surface
        assert "call write_repo_summary only where that instruction allows a write" in ordinary, surface
        assert "ends the turn" in ordinary and "only reports progress" in ordinary, surface
        assert "when describe_repo is available" in ordinary, surface
        assert "When describe_repo is unavailable" in ordinary, surface
        assert "documented manual role fallback" in ordinary, surface
        assert "Before changing another session\'s branch, worktree, pull request, host or service" in ordinary, surface
        assert "message the owning session and wait for its answer" in ordinary, surface
        assert "If it does not answer, ask the user" in ordinary, surface
        assert "Explicit user authorization remains authoritative" in ordinary, surface

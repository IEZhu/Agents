"""Tier policy: complexity mapping, floors, latest-model resolution, spawn hints, escalation."""
from datetime import datetime, timedelta, timezone
import json
import logging

import pytest

from src import model_roles
from src.engine import model_catalogs, model_tiers
from src.schemas.subagent import ContractExecution, PreparationRequest

CODEX = ["gpt-5.6-luna", "gpt-6-luna", "gpt-6-sol", "gpt-6.1-sol", "gpt-6-astra"]
CURSOR = ["default", "composer-2.5", "claude-sonnet-5-5"]
NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
SOURCE = "https://learn.chatgpt.com/docs/models"


def catalog(models, **details):
    return model_catalogs.Catalog.listing(models, **details)


def use(monkeypatch, codex=None, cursor=None):
    if codex is not None:
        monkeypatch.setattr(model_catalogs, "codex_catalog", lambda path=None: codex)
    if cursor is not None:
        monkeypatch.setattr(model_catalogs, "cursor_catalog", lambda path=None: cursor)


@pytest.fixture(autouse=True)
def catalogs(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith("AGENTS_SUBAGENT_"):
            monkeypatch.delenv(name)
    use(monkeypatch, catalog(CODEX), catalog(CURSOR))


@pytest.fixture
def state(service_state_dir):
    """The installation's state directory of this test, where model_tiers reads models.json."""
    return service_state_dir


def record(state, role, model, **check):
    check = model_roles.Check(role=role, scope=model_tiers.codex_scope(), model=model, source=SOURCE,
                              available=True, modes=frozenset({"spawn"}), **check)
    outcome = model_roles.update(state, check, base=model_roles.load(state), now=NOW)
    assert outcome.status == "written", outcome.message


def req(complexity="low", **extra):
    return PreparationRequest.model_validate({
        "agent_name": "engineer", "task": "Rename the helper in the named file",
        "acceptance_criteria": ["The tests pass"], "complexity": complexity, **extra})


@pytest.mark.parametrize("name,client", [
    ("claude-code", "claude"), ("Claude-Code", "claude"), ("codex", "codex"), ("codex-mcp-client", "codex"),
    ("cursor", "cursor"), ("cursor-vscode", "cursor"), ("claude-desktop", None), ("claude-ai", None),
    ("antigravity", None), ("", None), (None, None),
])
def test_client_from_app(name, client):
    assert model_tiers.client_from_app(name) == client


@pytest.mark.parametrize("client,tier,model,effort,source", [
    ("claude", "light", "haiku", None, "alias"),
    ("claude", "standard", "sonnet", None, "alias"),
    ("codex", "light", "gpt-6-luna", "medium", "catalog"),
    ("codex", "standard", "gpt-6.1-sol", "medium", "catalog"),
    ("cursor", "light", "default", None, "pinned"),
    ("cursor", "standard", "composer-2.5", None, "catalog"),
    ("codex", "inherit", None, None, "inherit"),
    (None, "light", None, None, "inherit"),
])
def test_resolve_defaults(client, tier, model, effort, source):
    assert model_tiers.resolve(client, tier) == model_tiers.Resolution(model, effort, source)


def test_resolve_follows_newer_catalog_entries(monkeypatch):
    """A new generation the client itself offers is taken at once: the limit on generations binds only
    an update of models.json from the documentation."""
    use(monkeypatch, catalog(CODEX + ["gpt-7-luna", "gpt-7.2-sol"]), catalog(CURSOR + ["composer-3"]))
    assert model_tiers.resolve("codex", "light").model == "gpt-7-luna"
    assert model_tiers.resolve("codex", "standard").model == "gpt-7.2-sol"
    assert model_tiers.resolve("cursor", "standard").model == "composer-3"


@pytest.mark.parametrize("status", ["missing", "unreadable"])
def test_resolve_falls_back_to_pinned_models(monkeypatch, status):
    """No list could be read: the built-in models of the roles, Sol now 6.2 (formerly 6.1)."""
    use(monkeypatch, model_catalogs.Catalog(status), model_catalogs.Catalog(status))
    assert model_tiers.resolve("codex", "light") == model_tiers.Resolution("gpt-6-luna", "medium", "pinned")
    assert model_tiers.resolve("codex", "standard") == model_tiers.Resolution("gpt-6.2-sol", "medium", "pinned")
    assert model_tiers.resolve("cursor", "standard") == model_tiers.Resolution("composer-2.5", None, "pinned")


def test_a_cursor_list_offering_only_auto_is_not_forced_onto_composer(monkeypatch):
    """Re-examined: a list that was read and offers no Composer keeps the worker on the client's Auto
    instead of naming a model Cursor does not offer (it was composer-2.5 before)."""
    use(monkeypatch, cursor=catalog(["default"]))
    assert model_tiers.resolve("cursor", "standard") == model_tiers.Resolution("default", None, "catalog")
    assert model_tiers.resolve("cursor", "light") == model_tiers.Resolution("default", None, "pinned")


@pytest.mark.parametrize("models,standard", [
    (["gpt-6-luna", "gpt-6.1-sol"], "gpt-6.1-sol"), (["gpt-6-luna", "gpt-6-sol"], "gpt-6-sol"),
    (["gpt-6.9-sol", "gpt-6.10-sol"], "gpt-6.10-sol"),
])
def test_older_clients_keep_their_newest_sol_and_versions_compare_as_numbers(monkeypatch, models, standard):
    use(monkeypatch, catalog(models))
    assert model_tiers.resolve("codex", "standard") == model_tiers.Resolution(standard, "medium", "catalog")


def test_hidden_entries_and_unsupported_efforts_are_passed_over(monkeypatch):
    efforts = {"gpt-6.3-sol": frozenset({"low", "high"}), "gpt-6.1-sol": frozenset({"low", "medium"})}
    use(monkeypatch, catalog(["gpt-6.3-sol", "gpt-6.1-sol", "gpt-6-luna"], hidden=frozenset({"gpt-7-luna"}),
                             efforts=efforts))
    assert model_tiers.resolve("codex", "light").model == "gpt-6-luna"
    assert model_tiers.resolve("codex", "standard").model == "gpt-6.1-sol"
    assert model_tiers.resolve("codex", "standard", {"AGENTS_SUBAGENT_EFFORT_CODEX_STANDARD": "high"}) == \
        model_tiers.Resolution("gpt-6.3-sol", "high", "catalog")


def test_a_fresh_list_without_a_fitting_pair_refuses_before_spawn(monkeypatch):
    """Codex uses its list for 300 seconds; freshness is judged when the tier resolves, not when the
    process cached the list, and a list without a date has unknown freshness."""
    fetched = NOW - timedelta(seconds=200)
    use(monkeypatch, catalog(["gpt-6.1-sol"], fetched_at=fetched, ttl=model_catalogs.CODEX_CACHE_TTL))
    with pytest.raises(model_tiers.ModelUnavailable, match="fresh codex model list offers no light model"):
        model_tiers.resolve("codex", "light", now=NOW)
    later = NOW + timedelta(seconds=200)  # the same cached list, now older than the client's 300 seconds
    assert model_tiers.resolve("codex", "light", now=later) == model_tiers.Resolution("gpt-6-luna", "medium", "pinned")
    use(monkeypatch, catalog(["gpt-6.1-sol"]))
    assert model_tiers.resolve("codex", "light", now=NOW).model == "gpt-6-luna"
    future = catalog(["gpt-6.1-sol"], fetched_at=NOW + timedelta(hours=1), ttl=model_catalogs.CODEX_CACHE_TTL)
    use(monkeypatch, future)
    assert model_tiers.resolve("codex", "light", now=NOW).model == "gpt-6-luna"


def test_a_fresh_list_without_the_tier_effort_refuses(monkeypatch):
    efforts = {"gpt-6-luna": frozenset({"low", "high"})}
    use(monkeypatch, catalog(["gpt-6-luna"], efforts=efforts, fetched_at=NOW, ttl=model_catalogs.CODEX_CACHE_TTL))
    with pytest.raises(model_tiers.ModelUnavailable, match="effort medium"):
        model_tiers.resolve("codex", "light", now=NOW)


def test_overrides_are_checked_on_their_own_against_a_fresh_list(monkeypatch):
    fresh = dict(fetched_at=NOW, ttl=model_catalogs.CODEX_CACHE_TTL)
    use(monkeypatch, catalog(["gpt-6.1-sol"], efforts={"gpt-6.1-sol": frozenset({"low"})}, **fresh))
    environ = {"AGENTS_SUBAGENT_MODEL_CODEX_STANDARD": "gpt-6.1-sol"}
    with pytest.raises(model_tiers.ModelUnavailable, match="no effort medium"):
        model_tiers.resolve("codex", "standard", environ, now=NOW)
    environ["AGENTS_SUBAGENT_EFFORT_CODEX_STANDARD"] = "low"
    assert model_tiers.resolve("codex", "standard", environ, now=NOW) == \
        model_tiers.Resolution("gpt-6.1-sol", "low", "override")
    with pytest.raises(model_tiers.ModelUnavailable, match="does not offer"):
        model_tiers.resolve("codex", "standard", {"AGENTS_SUBAGENT_MODEL_CODEX_STANDARD": "gpt-9-sol"}, now=NOW)
    use(monkeypatch, catalog(["gpt-6.1-sol"]))  # unknown freshness: the override stands as before
    assert model_tiers.resolve("codex", "standard", {"AGENTS_SUBAGENT_MODEL_CODEX_STANDARD": "gpt-9-sol"},
                               now=NOW).model == "gpt-9-sol"


def test_an_override_the_fresh_list_hides_is_taken_with_its_effort_checked(monkeypatch):
    """Codex's spawn_agent takes a model its list hides by its exact name and checks the effort against
    that model's levels (find_model and ensure_reasoning_effort_supported in openai/codex), so an
    override may name it; no automatic choice ever takes a hidden entry."""
    fresh = dict(fetched_at=NOW, ttl=model_catalogs.CODEX_CACHE_TTL)
    use(monkeypatch, catalog(["gpt-6-luna", "gpt-6.1-sol"], hidden=frozenset({"gpt-6.2-sol"}),
                             efforts={"gpt-6.2-sol": frozenset({"low", "medium"})}, **fresh))
    environ = {"AGENTS_SUBAGENT_MODEL_CODEX_STANDARD": "gpt-6.2-sol"}
    assert model_tiers.resolve("codex", "standard", environ, now=NOW) == \
        model_tiers.Resolution("gpt-6.2-sol", "medium", "override")
    environ["AGENTS_SUBAGENT_EFFORT_CODEX_STANDARD"] = "high"
    with pytest.raises(model_tiers.ModelUnavailable, match="gives gpt-6.2-sol no effort high"):
        model_tiers.resolve("codex", "standard", environ, now=NOW)
    assert model_tiers.resolve("codex", "standard", now=NOW).model == "gpt-6.1-sol"
    with pytest.raises(model_tiers.ModelUnavailable, match="does not offer"):
        model_tiers.resolve("codex", "standard", {"AGENTS_SUBAGENT_MODEL_CODEX_STANDARD": "gpt-9-sol"}, now=NOW)


def test_the_verified_record_replaces_the_builtin_only_when_the_catalog_has_no_fit(monkeypatch, state, caplog):
    record(state, "openai.codex.delegate.standard", "gpt-6.4-sol")
    use(monkeypatch, model_catalogs.Catalog("missing"))
    caplog.set_level(logging.INFO, logger=model_tiers.__name__)
    resolution = model_tiers.resolve("codex", "standard", now=NOW)
    assert resolution == model_tiers.Resolution("gpt-6.4-sol", "medium", "catalog")
    assert resolution.origin == "models.json" and "gpt-6.4-sol (models.json" in caplog.text
    plan = model_tiers.plan(req("standard"), "codex")
    assert (plan.model, plan.source) == ("gpt-6.4-sol", "catalog")  # ExecutionPlan.source keeps its closed set
    use(monkeypatch, catalog(["gpt-6.1-sol"]))  # an older client: its own catalog comes first
    assert model_tiers.resolve("codex", "standard", now=NOW).model == "gpt-6.1-sol"


def test_the_codex_scope_follows_the_codex_home_and_holds_no_path(monkeypatch, state, tmp_path):
    """A record verified for one Codex sign-in (its CODEX_HOME) never applies to another, and the
    scope in the file is a short hash, not the path."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "first"))
    first = model_tiers.codex_scope()
    assert first.startswith("codex-") and model_roles.valid_scope(first) and "/" not in first
    assert first == model_tiers.codex_scope()
    record(state, "openai.codex.delegate.standard", "gpt-6.4-sol")
    use(monkeypatch, model_catalogs.Catalog("missing"))
    assert model_tiers.resolve("codex", "standard", now=NOW).model == "gpt-6.4-sol"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "second"))
    assert model_tiers.codex_scope() != first
    assert model_tiers.resolve("codex", "standard", now=NOW) == model_tiers.Resolution("gpt-6.2-sol", "medium",
                                                                                        "pinned")


def test_retired_models_are_never_chosen(monkeypatch, state):
    base = model_roles.load(state)
    outcome = model_roles.retire(state, "openai", "codex", "gpt-6.1-sol", retires_at=NOW - timedelta(days=1),
                                 source=SOURCE, base=base, now=NOW)
    assert outcome.status == "written"
    assert model_tiers.resolve("codex", "standard", now=NOW).model == "gpt-6-sol"
    with pytest.raises(model_tiers.ModelUnavailable, match="retired"):
        model_tiers.resolve("codex", "standard", {"AGENTS_SUBAGENT_MODEL_CODEX_STANDARD": "gpt-6.1-sol"}, now=NOW)
    model_roles.retire(state, "openai", "codex", "gpt-6-luna", retires_at=NOW - timedelta(days=1), source=SOURCE,
                       base=model_roles.load(state), now=NOW)
    use(monkeypatch, model_catalogs.Catalog("missing"))
    with pytest.raises(model_tiers.ModelUnavailable, match="built-in gpt-6-luna"):
        model_tiers.resolve("codex", "light", now=NOW)


def test_a_damaged_models_json_stops_only_the_codex_tiers(state):
    """A syntax error stops the automatic choice, and the error names the two routes Codex
    delegation really has; both still work: an override and complexity high."""
    (state / model_roles.FILE_NAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(model_tiers.ModelUnavailable,
                       match="damaged.*set AGENTS_SUBAGENT_MODEL_CODEX_LIGHT or rate complexity high"):
        model_tiers.resolve("codex", "light", now=NOW)
    assert model_tiers.resolve("claude", "light").model == "haiku"
    assert model_tiers.resolve("cursor", "standard").model == "composer-2.5"
    assert model_tiers.plan(req("high"), "codex").tier == "inherit"
    explicit = {"AGENTS_SUBAGENT_MODEL_CODEX_LIGHT": "gpt-6-luna"}
    assert model_tiers.resolve("codex", "light", explicit, now=NOW).model == "gpt-6-luna"
    assert (state / model_roles.FILE_NAME).read_text(encoding="utf-8") == "{not json"


def test_a_damaged_record_stops_only_the_fallback_to_it(monkeypatch, state):
    """The client's own catalog still chooses when the role's record is damaged but its retirements
    read; the record stops only the fallback to it. Unreadable retirements stop the catalog pick."""
    bad = {"model": "gpt-6.4-sol", "profile": "codex_medium", "scope": "codex-sign-in",
           "checked_at": "2026-12-15T12:00:00Z", "source": SOURCE, "candidate": None, "notes": "by hand"}
    (state / model_roles.FILE_NAME).write_text(json.dumps({"schema_version": 1, "retirements": {},
                                                            "entries": {"openai.codex.delegate.standard": bad}}))
    use(monkeypatch, catalog(["gpt-6-luna", "gpt-6.1-sol"]))
    assert model_tiers.resolve("codex", "standard", now=NOW) == model_tiers.Resolution("gpt-6.1-sol", "medium",
                                                                                        "catalog")
    use(monkeypatch, model_catalogs.Catalog("missing"))
    with pytest.raises(model_tiers.ModelUnavailable,
                       match="fields no code reads: notes.*AGENTS_SUBAGENT_MODEL_CODEX_STANDARD"):
        model_tiers.resolve("codex", "standard", now=NOW)
    assert model_tiers.resolve("codex", "light", now=NOW).model == "gpt-6-luna"  # another role
    (state / model_roles.FILE_NAME).write_text(json.dumps({"schema_version": 1, "entries": {},
                                                            "retirements": {"openai": {"codex": {"gpt-6-sol": "x"}}}}))
    use(monkeypatch, catalog(["gpt-6-luna", "gpt-6.1-sol"]))
    with pytest.raises(model_tiers.ModelUnavailable, match="retirements of openai.codex are incomplete, 1 of 1 unusable"):
        model_tiers.resolve("codex", "standard", now=NOW)


def test_overrides_replace_models_and_efforts(monkeypatch, caplog):
    monkeypatch.setenv("AGENTS_SUBAGENT_MODEL_CURSOR_LIGHT", "composer-2.5")
    monkeypatch.setenv("AGENTS_SUBAGENT_MODEL_CODEX_LIGHT", " gpt-6-sol ")
    monkeypatch.setenv("AGENTS_SUBAGENT_EFFORT_CODEX_LIGHT", "")
    monkeypatch.setenv("AGENTS_SUBAGENT_EFFORT_CODEX_STANDARD", "LOW")
    monkeypatch.setenv("AGENTS_SUBAGENT_MODEL_CLAUDE_LIGHT", "bad model; rm -rf")
    monkeypatch.setenv("AGENTS_SUBAGENT_EFFORT_CLAUDE_STANDARD", "high")
    assert model_tiers.resolve("cursor", "light") == model_tiers.Resolution("composer-2.5", None, "override")
    assert model_tiers.resolve("codex", "light") == model_tiers.Resolution("gpt-6-sol", None, "override")
    assert model_tiers.resolve("codex", "standard") == model_tiers.Resolution("gpt-6.1-sol", "low", "catalog")
    assert model_tiers.resolve("claude", "light") == model_tiers.Resolution("haiku", None, "alias")
    assert model_tiers.resolve("claude", "standard") == model_tiers.Resolution("sonnet", "high", "alias")
    assert "AGENTS_SUBAGENT_MODEL_CLAUDE_LIGHT" in caplog.text


def test_cursor_never_gets_an_effort(monkeypatch):
    monkeypatch.setenv("AGENTS_SUBAGENT_EFFORT_CURSOR_STANDARD", "high")
    assert model_tiers.resolve("cursor", "standard").effort is None


@pytest.mark.parametrize("complexity,tier", [("low", "light"), ("standard", "standard"), ("high", "inherit")])
def test_plan_maps_complexity_to_tier(complexity, tier):
    plan = model_tiers.plan(req(complexity), "codex")
    assert (plan.complexity, plan.requested_tier, plan.tier, plan.floor_reasons) == (complexity, tier, tier, [])


@pytest.mark.parametrize("field,text,reason", [
    ("task", "Fix the SQL injection vulnerability in search", "risk:security"),
    ("task", "Update the OAuth authorization callback", "risk:auth"),
    ("context", "Rotate the API key stored in settings", "risk:secrets"),
    ("scope", "Encrypt the exported archive", "risk:crypto"),
    ("task", "Write the schema migration for orders", "risk:data"),
    ("task", "Deploy the hotfix to production", "risk:production"),
    ("task", "Adjust the Terraform module for the queue", "risk:infrastructure"),
    ("task", "Remove the race condition in the cache", "risk:concurrency"),
    ("task", "Choose the architecture for the sync service", "risk:architecture"),
    ("task", "Проверь безопасность эндпоинта", "risk:security"),
    ("task", "Напиши миграцию для таблицы заказов", "risk:data"),
])
def test_risk_floors_raise_to_inherit(field, text, reason):
    value = [text] if field in ("context", "scope") else text
    plan = model_tiers.plan(req("low", **{field: value}), "codex")
    assert plan.tier == "inherit" and plan.requested_tier == "light"
    assert reason in plan.floor_reasons
    assert plan.model is None and plan.spawn.arguments == {"fork_turns": "none"}


@pytest.mark.parametrize("extra,reason", [
    ({"acceptance_criteria": [f"Criterion {i}" for i in range(9)]}, "size:acceptance_criteria"),
    ({"scope": [f"Area {i}" for i in range(9)]}, "size:scope"),
    ({"context": ["word " * 700] * 4}, "size:text"),
])
def test_size_floors_raise_to_standard(extra, reason):
    plan = model_tiers.plan(req("low", **extra), "claude")
    assert (plan.tier, plan.model, plan.floor_reasons) == ("standard", "sonnet", [reason])


def test_floors_never_lower_and_report_only_raises():
    plan = model_tiers.plan(req("standard", acceptance_criteria=[f"C{i}" for i in range(9)]), "claude")
    assert (plan.tier, plan.floor_reasons) == ("standard", [])
    plan = model_tiers.plan(req("high"), "claude")
    assert (plan.tier, plan.floor_reasons) == ("inherit", [])


def test_non_goals_never_raise_the_tier():
    plan = model_tiers.plan(req("low", non_goals=["Printing tokens, Authorization headers or secret values",
                                                 "Deploying to production"]), "claude")
    assert (plan.tier, plan.floor_reasons) == ("light", [])
    assert model_tiers.plan(req("low", task="Rotate the deploy secret"), "claude").tier == "inherit"
    criteria = ["The migration loses no rows"]
    assert model_tiers.plan(req("low", acceptance_criteria=criteria), "claude").tier == "inherit"


def test_ordinary_words_do_not_trigger_floors():
    text = "Rename the function signature, update the token count in the docs and the release notes table"
    assert model_tiers.plan(req("low", task=text), "claude").tier == "light"


def test_artifact_floor_counts_entries_and_bytes():
    assert model_tiers.artifact_floor(entries=6, size_bytes=10) == ["size:artifacts"]
    assert model_tiers.artifact_floor(entries=1, size_bytes=65537) == ["size:artifacts"]
    assert model_tiers.artifact_floor(entries=5, size_bytes=65536) == []


def test_unknown_client_keeps_the_host_model():
    plan = model_tiers.plan(req("low"), None)
    assert (plan.tier, plan.client, plan.model, plan.source, plan.spawn) == ("inherit", None, None, "inherit", None)
    assert plan.requested_tier == "light" and plan.floor_reasons == ["client:unknown"]
    assert model_tiers.plan(req("high"), None).floor_reasons == []


def test_disabled_tiering_inherits(monkeypatch):
    monkeypatch.setenv("AGENTS_SUBAGENT_TIERING", "0")
    plan = model_tiers.plan(req("low", task="Deploy to production"), "claude")
    assert (plan.tier, plan.model, plan.source) == ("inherit", None, "disabled")
    assert plan.requested_tier == "light" and plan.floor_reasons == ["risk:production"]
    assert plan.spawn.model_dump() == {"tool": "Agent", "arguments": {}}


@pytest.mark.parametrize("client,spawn", [
    ("claude", {"tool": "Agent", "arguments": {"model": "haiku"}}),
    ("codex", {"tool": "spawn_agent", "arguments": {"model": "gpt-6-luna", "reasoning_effort": "medium",
                                                    "fork_turns": "none"}}),
    ("cursor", {"tool": "Task", "arguments": {"model": "default"}}),
])
def test_spawn_arguments_per_client(client, spawn):
    assert model_tiers.plan(req("low"), client).spawn.model_dump() == spawn


def test_claude_effort_override_reaches_the_spawn(monkeypatch):
    monkeypatch.setenv("AGENTS_SUBAGENT_EFFORT_CLAUDE_LIGHT", "low")
    assert model_tiers.plan(req("low"), "claude").spawn.arguments == {"model": "haiku", "effort": "low"}


def test_contract_part_holds_only_contract_fields():
    plan = model_tiers.plan(req("low"), "codex")
    assert plan.contract_part() == {"complexity": "low", "tier": "light", "client": "codex",
                                    "model": "gpt-6-luna", "reasoning_effort": "medium"}


def execution(tier, complexity="low"):
    return ContractExecution(complexity=complexity, tier=tier, client="codex", model=None, reasoning_effort=None)


@pytest.mark.parametrize("valid,status,failed,expected", [
    (True, "completed", 0, None),
    (True, "input_required", 0, None),
    (True, "completed", 1, ("standard", "standard", "check_failed")),
    (True, "partial", 0, ("standard", "standard", "status_partial")),
    (True, "failed", 0, ("standard", "standard", "status_failed")),
    (False, None, 0, ("standard", "standard", "invalid_result")),
])
def test_escalation_from_light(valid, status, failed, expected):
    result = model_tiers.escalation(execution("light"), valid=valid, status=status, failed_checks=failed)
    assert (None if result is None else (result.complexity, result.tier, result.reason)) == expected


def test_escalation_climbs_and_stops_at_inherit():
    up = model_tiers.escalation(execution("standard", "standard"), valid=True, status="failed", failed_checks=0)
    assert (up.complexity, up.tier) == ("high", "inherit")
    assert model_tiers.escalation(execution("inherit", "high"), valid=False, status=None, failed_checks=3) is None

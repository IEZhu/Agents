"""Protocol-v2 bundles must describe fresh, complete issued content."""

import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from src.engine import config, enrichment, rules
from src.engine.implants import ImplantRetriever
from src.engine.persona_bundle import ComponentSelection, _declared_ids, build_persona_bundle
from src.engine.skills import SkillRetriever
from src.utils import prompt_loader


def write_mdc(path, metadata, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{yaml.safe_dump(metadata)}---\n{body}", encoding="utf-8")


def write_laws(tree):
    """Small laws, each with the checksum of its text, without which the loader refuses it."""
    for name, priority, body in (("human-decides", 0, "A human decides"), ("laiws", 0, "Five laws")):
        write_mdc(tree / f"rules/rule-{name}.mdc",
                  {"name": name, "priority": priority, "sha256": rules.text_checksum("", body)}, body)


@pytest.fixture
def bundle_tree(tmp_path, monkeypatch):
    # The expectations below are the interactive bundle's, whatever
    # AGENTS_CLIENT_PROFILE the test process inherited.
    monkeypatch.setattr(config, "CLIENT_PROFILE", "interactive")
    monkeypatch.setattr(prompt_loader, "REPO_ROOT", str(tmp_path))
    for variable, folder in (("AGENTS_DIR", "agents"), ("SKILLS_DIR", "skills"), ("IMPLANTS_DIR", "implants")):
        monkeypatch.setattr(prompt_loader, variable, str(tmp_path / folder))
    monkeypatch.setattr(rules, "RULES_DIR", str(tmp_path / "rules"))
    monkeypatch.setattr(rules, "RULES_ENABLED", True)
    monkeypatch.setattr(enrichment, "_skill_retriever", SimpleNamespace(
        retrieve=lambda *args, **kwargs: [{"filename": "skill-core.mdc", "content": "STALE"}],
        format_skills_for_prompt=lambda items, **kwargs: SkillRetriever.format_skills_for_prompt(None, items, **kwargs),
    ))
    monkeypatch.setattr(enrichment, "_implant_retriever", SimpleNamespace(
        retrieve=lambda *args, **kwargs: [{"filename": "implant-focus.mdc", "content": "STALE"}],
        format_implants_for_prompt=lambda items: ImplantRetriever.format_implants_for_prompt(None, items),
    ))
    agent = {
        "identity": {"name": "engineer", "role": "Implement and debug software"},
        "core_skills": ["skill-core"], "preferred_skills": ["skill-extra"],
        "capable_skills": [], "preferred_implants": ["implant-focus"],
    }
    write_mdc(tmp_path / "agents/engineer/system_prompt.mdc", agent, "Engineer persona\n@common.mdc")
    (tmp_path / "common.mdc").write_text("Imported guidance", encoding="utf-8")
    write_mdc(tmp_path / "skills/skill-core.mdc", {"description": "Core", "compiled": "Core summary"}, "Core body")
    write_mdc(tmp_path / "skills/skill-extra.mdc", {"description": "Extra"}, "Extra body")
    write_mdc(tmp_path / "implants/implant-focus.mdc", {"description": "Focus", "short_name": "Focus"}, "Focus body")
    write_mdc(tmp_path / "rules/rule-truth.mdc", {"name": "truth", "priority": 1}, "Use evidence")
    write_laws(tmp_path)  # no bundle is issued without them, so every tree has to hold them
    return tmp_path, agent


OPTIONAL_COMPONENT_KEYS = (
    "core_skills", "preferred_skills", "capable_skills", "preferred_implants",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", OPTIONAL_COMPONENT_KEYS)
async def test_null_component_list_matches_empty_and_omitted(bundle_tree, monkeypatch, key):
    tree, agent = bundle_tree
    monkeypatch.setattr(enrichment.get_skill_retriever(), "retrieve", lambda *args, **kwargs: [])
    monkeypatch.setattr(enrichment.get_implant_retriever(), "retrieve", lambda *args, **kwargs: [])
    path = tree / "agents/engineer/system_prompt.mdc"
    agent[key] = []
    write_mdc(path, agent, "Engineer persona")
    empty = await build_persona_bundle("engineer", "A", tier="deep")

    agent[key] = None
    write_mdc(path, agent, "Engineer persona")
    null = await build_persona_bundle("engineer", "A", tier="deep")

    del agent[key]
    write_mdc(path, agent, "Engineer persona")
    omitted = await build_persona_bundle("engineer", "A", tier="deep")
    assert asdict(null) == asdict(empty) == asdict(omitted)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", OPTIONAL_COMPONENT_KEYS)
@pytest.mark.parametrize("value", [False, 0, "", {}, {"skill-core": True}, "skill-core", [None], ["skill-core", 1]])
async def test_invalid_optional_component_list_still_fails_bundle(bundle_tree, key, value):
    tree, agent = bundle_tree
    agent[key] = value
    write_mdc(tree / "agents/engineer/system_prompt.mdc", agent, "Engineer persona")
    with pytest.raises(ValueError, match=f"Agent {key} must be a list of component IDs"):
        await build_persona_bundle("engineer", "A", tier="deep")


@pytest.mark.parametrize("key", OPTIONAL_COMPONENT_KEYS)
def test_declared_component_ids_preserve_first_occurrence_order(key):
    prefix = "implant" if key == "preferred_implants" else "skill"
    values = [f"{prefix}-second.mdc", f"{prefix}-first", f"{prefix}-second"]
    assert _declared_ids({key: values}, key) == [f"{prefix}-second", f"{prefix}-first"]


@pytest.mark.asyncio
async def test_bundle_is_separate_fresh_and_deterministic(bundle_tree):
    first = await build_persona_bundle("engineer", "A", tier="deep")
    second = await build_persona_bundle("engineer", "B", history=["irrelevant"], tier="deep")
    assert first.bundle_revision == second.bundle_revision
    assert len(first.bundle_revision) == 64
    assert first.scope == "Implement and debug software"
    assert first.skills_loaded == ["skill-core"]
    assert first.implants_loaded == ["Focus"]
    assert first.rules_loaded == ["human-decides", "laiws", "truth"]
    assert "Imported guidance" in first.persona_block
    assert "Core body" in first.skills_block
    assert "Use evidence" in first.rules_block
    assert "Focus body" in first.implants_block
    assert "STALE" not in str(asdict(first))
    assert "Core body" not in first.persona_block


@pytest.mark.asyncio
async def test_a_persona_has_one_revision_on_every_day_and_is_still_kept_unchanged(bundle_tree, monkeypatch,
                                                                                  server_clock):
    """#869: an answer states today's date beside the bundle. In a block it would change
    bundle_revision every day, and a refresh of an unchanged bundle would never answer NO_CHANGE."""
    from src.engine import persona

    async def no_repository(ctx, workspace):
        return None
    monkeypatch.setattr(persona, "_repo_context", no_repository)
    router = SimpleNamespace(update_cache=AsyncMock())
    blocks = ("persona_block", "rules_block", "skills_block", "implants_block")

    async def answer_on(day, current=None, **options):
        server_clock(datetime(2026, 12, day, 9, 30, tzinfo=timezone(timedelta(hours=1))))
        return json.loads(await persona.load_persona(router, "engineer", "Same request", [], current, **options))

    def clock_of(day):
        return (f"Today is 2026-12-{day:02d} (UTC+01:00) by the Agents-Core server clock. For date reasoning, "
                "not the answer's time line.")

    first, second = await answer_on(7), await answer_on(8)
    assert first["status"] == second["status"] == "SUCCESS"
    assert (first["clock"], second["clock"]) == (clock_of(7), clock_of(8))
    assert first["persona"]["bundle_revision"] == second["persona"]["bundle_revision"]
    built = await build_persona_bundle("engineer", "Same request")
    assert built.bundle_revision == first["persona"]["bundle_revision"]
    for answer in (first, second):
        assert [answer[block] for block in blocks] == [getattr(built, block) for block in blocks]
        assert "2026-12-0" not in json.dumps([answer["persona"], *(answer[block] for block in blocks)])

    # A refresh compares revisions and a load of the active agent compares names: on a third day
    # both still keep the activation of the first, and say what day it is now.
    for options in ({"refresh": True}, {}):
        kept = await answer_on(9, first["persona"], **options)
        assert kept["status"] == "NO_CHANGE" and kept["persona"] == first["persona"]
        assert kept["clock"] == clock_of(9)
        assert not set(blocks) & set(kept)


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "agents/engineer/system_prompt.mdc", "common.mdc", "skills/skill-core.mdc",
    "implants/implant-focus.mdc", "rules/rule-truth.mdc",
])
async def test_refresh_reads_actual_component_content(bundle_tree, relative):
    tree, _ = bundle_tree
    first = await build_persona_bundle("engineer", "Same request", tier="deep")
    target = tree / relative
    target.write_text(target.read_text() + "\nNew guidance", encoding="utf-8")
    second = await build_persona_bundle("engineer", "Same request", tier="deep")
    assert second.bundle_revision != first.bundle_revision
    assert "New guidance" in "\n".join([
        second.persona_block, second.rules_block, second.skills_block, second.implants_block,
    ])


@pytest.mark.asyncio
async def test_compiled_skill_reads_fresh_frontmatter(bundle_tree):
    tree, _ = bundle_tree
    first = await build_persona_bundle("engineer", "Same request", tier="standard")
    write_mdc(tree / "skills/skill-core.mdc", {"description": "Core", "compiled": "New summary"}, "Core body")
    second = await build_persona_bundle("engineer", "Same request", tier="standard")
    assert "New summary" in second.skills_block
    assert second.bundle_revision != first.bundle_revision


@pytest.mark.asyncio
async def test_scope_change_refreshes_gate_competency(bundle_tree):
    tree, agent = bundle_tree
    path = tree / "agents/engineer/system_prompt.mdc"
    first = await build_persona_bundle("engineer", "A", tier="deep")
    _, body = prompt_loader.read_mdc(str(path))
    agent["identity"]["role"] = "Implement, debug, and assess software architecture"
    write_mdc(path, agent, body)
    second = await build_persona_bundle("engineer", "A", tier="deep")
    assert first.persona_block == second.persona_block
    assert first.agent == second.agent
    assert first.scope != second.scope
    assert first.bundle_revision != second.bundle_revision


@pytest.mark.asyncio
async def test_rule_description_import_is_resolved_and_revisioned(bundle_tree):
    tree, _ = bundle_tree
    write_mdc(tree / "rules/rule-truth.mdc", {"name": "truth", "description": "@rule-description.mdc"}, "Use evidence")
    description = tree / "rule-description.mdc"
    description.write_text("Original rule description", encoding="utf-8")
    first = await build_persona_bundle("engineer", "A", tier="deep")
    assert "Original rule description" in first.rules_block
    assert "@rule-description.mdc" not in first.rules_block
    description.write_text("Updated rule description", encoding="utf-8")
    second = await build_persona_bundle("engineer", "A", tier="deep")
    assert "Updated rule description" in second.rules_block
    assert second.bundle_revision != first.bundle_revision


@pytest.mark.asyncio
async def test_standard_tier_falls_back_to_description_without_compiled(bundle_tree):
    tree, _ = bundle_tree
    write_mdc(tree / "skills/skill-core.mdc", {"description": "Use defensive parsing"}, "Full body")
    bundle = await build_persona_bundle("engineer", "A", tier="standard")
    assert "Use defensive parsing" in bundle.skills_block
    assert "Full body" not in bundle.skills_block


@pytest.mark.asyncio
async def test_missing_description_cannot_issue_empty_compiled_skill(bundle_tree):
    tree, _ = bundle_tree
    write_mdc(tree / "skills/skill-core.mdc", {}, "Full body")
    with pytest.raises(ValueError, match="description"):
        await build_persona_bundle("engineer", "A", tier="standard")


@pytest.mark.asyncio
async def test_order_changes_revision_but_not_role(bundle_tree):
    tree, agent = bundle_tree
    agent["core_skills"] = ["skill-core", "skill-extra"]
    path = tree / "agents/engineer/system_prompt.mdc"
    write_mdc(path, agent, "Engineer persona")
    first = await build_persona_bundle("engineer", "A", tier="lite")
    agent["core_skills"].reverse()
    write_mdc(path, agent, "Engineer persona")
    second = await build_persona_bundle("engineer", "A", tier="lite")
    assert first.agent == second.agent == "engineer"
    assert first.bundle_revision != second.bundle_revision
    assert second.skills_loaded == ["skill-extra", "skill-core"]


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "agents/engineer/system_prompt.mdc", "common.mdc", "skills/skill-core.mdc",
    "implants/implant-focus.mdc", "rules/rule-human-decides.mdc", "rules/rule-laiws.mdc",
])
async def test_missing_mandatory_source_fails_bundle(bundle_tree, relative):
    tree, _ = bundle_tree
    (tree / relative).unlink()
    with pytest.raises((FileNotFoundError, ValueError)):
        await build_persona_bundle("engineer", "A", tier="deep")


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "agents/engineer/system_prompt.mdc", "skills/skill-core.mdc",
    "implants/implant-focus.mdc", "rules/rule-truth.mdc", "rules/rule-human-decides.mdc",
    "rules/rule-laiws.mdc",
])
async def test_malformed_component_fails_bundle(bundle_tree, relative):
    tree, _ = bundle_tree
    (tree / relative).write_text("---\n[not, a, mapping]\n---\nBody", encoding="utf-8")
    with pytest.raises(ValueError):
        await build_persona_bundle("engineer", "A", tier="deep")


@pytest.mark.asyncio
async def test_malformed_rule_field_is_not_coerced_into_issued_text(bundle_tree):
    tree, _ = bundle_tree
    write_mdc(tree / "rules/rule-truth.mdc", {"name": "truth", "description": ["invalid"]}, "Evidence")
    with pytest.raises(ValueError, match="description must be text"):
        await build_persona_bundle("engineer", "A", tier="deep")


@pytest.mark.asyncio
async def test_selected_skill_import_is_resolved_and_revisioned(bundle_tree):
    tree, _ = bundle_tree
    path = tree / "skills/skill-core.mdc"
    write_mdc(path, {"description": "Core"}, "@common.mdc")
    first = await build_persona_bundle("engineer", "A", tier="deep")
    assert "Imported guidance" in first.skills_block
    (tree / "common.mdc").write_text("Changed import", encoding="utf-8")
    second = await build_persona_bundle("engineer", "A", tier="deep")
    assert second.bundle_revision != first.bundle_revision
    assert "Changed import" in second.skills_block


@pytest.mark.asyncio
async def test_policy_violation_is_not_issued(bundle_tree, monkeypatch):
    monkeypatch.setattr(enrichment.get_skill_retriever(), "retrieve", lambda *args, **kwargs: [{"filename": "skill-unrelated.mdc"}])
    with pytest.raises(ValueError, match="outside.*policy"):
        await build_persona_bundle("engineer", "A")


@pytest.mark.asyncio
async def test_core_sources_do_not_depend_on_index_presence(bundle_tree, monkeypatch):
    monkeypatch.setattr(enrichment.get_skill_retriever(), "retrieve", lambda *args, **kwargs: [])
    monkeypatch.setattr(enrichment.get_implant_retriever(), "retrieve", lambda *args, **kwargs: [])
    bundle = await build_persona_bundle("engineer", "A", tier="deep")
    assert bundle.skills_loaded == ["skill-core"]
    assert bundle.implants_loaded == ["Focus"]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["@common.mdc", "@../outside.mdc", "@missing.mdc"])
async def test_broken_import_cannot_be_activated(bundle_tree, content):
    tree, _ = bundle_tree
    (tree / "common.mdc").write_text(content, encoding="utf-8")
    with pytest.raises((FileNotFoundError, ValueError)):
        await build_persona_bundle("engineer", "A")


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", ["skills/skill-core.mdc", "rules/rule-truth.mdc"])
async def test_symlinked_source_cannot_escape_repository(bundle_tree, relative, tmp_path_factory):
    tree, _ = bundle_tree
    outside = tmp_path_factory.mktemp("outside") / "source.mdc"
    outside.write_text((tree / relative).read_text(), encoding="utf-8")
    (tree / relative).unlink()
    (tree / relative).symlink_to(outside)
    with pytest.raises(ValueError, match="Security Error"):
        await build_persona_bundle("engineer", "A", tier="deep")


def test_legacy_prompt_loader_still_returns_missing_marker(bundle_tree):
    tree, _ = bundle_tree
    assert prompt_loader.load_file_content(str(tree / "missing.mdc")).startswith("[MISSING FILE:")
    assert prompt_loader.process_imports("@missing.mdc").startswith("[MISSING FILE:")


@pytest.mark.parametrize("directory", ["skills-extra", "implants-extra"])
def test_import_directory_prefix_is_not_separately_loaded_layer(bundle_tree, directory):
    tree, _ = bundle_tree
    target = tree / directory / "guidance.mdc"
    target.parent.mkdir()
    target.write_text("Inline this guidance", encoding="utf-8")
    assert prompt_loader.process_imports(f"@{directory}/guidance.mdc", strict=True) == "Inline this guidance"


@pytest.mark.asyncio
async def test_independent_results_do_not_mutate_previous_bundle(bundle_tree):
    tree, _ = bundle_tree
    first = await build_persona_bundle("engineer", "A", tier="deep")
    before = asdict(first)
    write_mdc(tree / "skills/skill-core.mdc", {"description": "Changed"}, "New body")
    second = await build_persona_bundle("engineer", "B", tier="deep")
    assert asdict(first) == before
    assert first.bundle_revision != second.bundle_revision


@pytest.mark.asyncio
async def test_greeting_does_not_strip_output_format_from_a_session_bundle(
    bundle_tree, monkeypatch,
):
    """A per-query suppression must never be baked into a session-scoped bundle.

    `persona.load_persona` returns NO_CHANGE while the same agent stays active,
    so a v2 bundle is built once and reused for every later turn. If the
    activating turn happened to be a greeting, applying
    `profile.suppress_persona_format` here would leave the persona's
    `## Output Format` removed for the rest of the conversation — for
    code_reviewer or medical_expert that is the whole response contract. The v1
    path re-derives per query because SESSION_CACHE is keyed on the query hash.
    """
    from src.engine.intent import classify_intent

    tree, agent = bundle_tree
    write_mdc(
        tree / "agents/engineer/system_prompt.mdc", agent,
        "Engineer persona\n\n## Output Format\n\nAnswer with Analysis, then Code.\n",
    )
    monkeypatch.setattr(enrichment, "INTENT_CLASSIFIER_ENABLED", True)

    # The mode really does request suppression — this is not a vacuous test.
    assert classify_intent("hi").suppress_persona_format is True

    bundle = await build_persona_bundle("engineer", "hi")
    assert "## Output Format" in bundle.persona_block
    assert "Answer with Analysis, then Code." in bundle.persona_block


@pytest.mark.asyncio
async def test_need_gate_does_not_strip_implants_from_session_bundle(bundle_tree, monkeypatch):
    """IMPLANT_NEED_GATE is per query, so it must not shape a session bundle.

    Like the output-format case above: the v2 bundle is reused for every later
    turn, so gating it on the activating message would drop the agent's
    declared implants for the whole conversation after a greeting.
    """
    from src.engine import config
    from src.engine.intent import classify_intent

    monkeypatch.setattr(config, "IMPLANT_NEED_GATE", "intent")
    # The gate really would say "no implant" for this query.
    assert classify_intent("hi").implant_budget == 0
    assert enrichment.implants_needed("hi", "standard") is False

    bundle = await build_persona_bundle("engineer", "hi")
    assert bundle.tier == "standard"
    assert bundle.implants_loaded == ["Focus"]
    assert "Focus body" in bundle.implants_block


@pytest.mark.asyncio
async def test_unbalanced_fence_in_output_format_leaves_the_persona_intact(bundle_tree):
    """An unclosed fence used to make the strip delete the persona to EOF.

    Once `in_fence` is set and never cleared the scan swallows every later line,
    so the terminating-heading branch never runs and the tail — Rules,
    Constraints, Safety — is dropped silently. Refusing to edit a malformed
    persona is the safe failure.
    """
    from src.engine.enrichment import strip_output_format

    prompt = (
        "# Persona\n\nRole text.\n\n## Output Format\n\n```\n### A\n\n"
        "## Rules & Constraints\n\nNever do X.\n\n## Safety\n\nRed flags.\n"
    )
    out = strip_output_format(prompt)
    assert out == prompt
    assert "## Rules & Constraints" in out and "## Safety" in out


@pytest.mark.asyncio
async def test_selection_loads_exact_components_and_skips_retrieval(bundle_tree, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("an exact selection must not retrieve")
    monkeypatch.setattr(enrichment._skill_retriever, "retrieve", unexpected)
    monkeypatch.setattr(enrichment._implant_retriever, "retrieve", unexpected)
    # Outside the agent's policy and switched off: the flow's choice still applies.
    monkeypatch.setattr("src.component_toggles.disabled",
                        lambda kind: frozenset({"skill-extra", "truth"}))
    tree, agent = bundle_tree
    agent["core_skills"] = []
    write_mdc(tree / "agents/engineer/system_prompt.mdc", agent, "Engineer persona")
    selected = await build_persona_bundle("engineer", "Review", tier="deep", selection=ComponentSelection(
        skills=("skill-extra",), implants=(), rules=("truth",)))
    assert selected.skills_loaded == ["skill-extra"]
    assert selected.implants_loaded == [] and selected.implants_block == ""
    assert selected.rules_loaded == ["human-decides", "laiws", "truth"]


@pytest.mark.asyncio
async def test_selection_keeps_default_for_omitted_kinds(bundle_tree):
    selected = await build_persona_bundle("engineer", "Review", tier="deep",
                                          selection=ComponentSelection(rules=()))
    assert selected.skills_loaded == ["skill-core"]
    assert selected.implants_loaded == ["Focus"]
    assert selected.rules_loaded == ["human-decides", "laiws"]


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [
    ComponentSelection(skills=("skill-missing",)),
    ComponentSelection(implants=("implant-missing",)),
    ComponentSelection(rules=("missing",)),
])
async def test_selection_with_unknown_component_fails_bundle(bundle_tree, selection):
    with pytest.raises((ValueError, OSError)):
        await build_persona_bundle("engineer", "Review", tier="deep", selection=selection)


@pytest.mark.asyncio
async def test_selected_rules_keep_priority_order(bundle_tree):
    tree, _ = bundle_tree
    write_mdc(tree / "rules/rule-early.mdc", {"name": "early", "priority": 0}, "Early")  # after the mandatory one
    first = await build_persona_bundle("engineer", "R", tier="deep",
                                       selection=ComponentSelection(rules=("truth", "early")))
    second = await build_persona_bundle("engineer", "R", tier="deep",
                                        selection=ComponentSelection(rules=("early", "truth")))
    assert first.rules_loaded == second.rules_loaded == ["human-decides", "laiws", "early", "truth"]
    assert first.bundle_revision == second.bundle_revision


@pytest.mark.asyncio
async def test_empty_rule_selection_ignores_a_broken_rule(bundle_tree):
    tree, _ = bundle_tree
    (tree / "rules/rule-broken.mdc").write_text("no frontmatter", encoding="utf-8")
    bundle = await build_persona_bundle("engineer", "R", tier="deep",
                                        selection=ComponentSelection(rules=()))
    assert bundle.rules_loaded == ["human-decides", "laiws"]


@pytest.mark.asyncio
async def test_selected_rules_ignore_a_broken_unselected_rule(bundle_tree):
    tree, _ = bundle_tree
    (tree / "rules/rule-broken.mdc").write_text("no frontmatter", encoding="utf-8")
    write_mdc(tree / "rules/rule-copy.mdc", {"name": "dup", "priority": 2}, "A")
    write_mdc(tree / "rules/rule-copy2.mdc", {"name": "dup", "priority": 2}, "B")
    bundle = await build_persona_bundle("engineer", "R", tier="deep",
                                        selection=ComponentSelection(rules=("truth",)))
    assert bundle.rules_loaded == ["human-decides", "laiws", "truth"]
    with pytest.raises(ValueError, match="Duplicate"):
        await build_persona_bundle("engineer", "R", tier="deep",
                                   selection=ComponentSelection(rules=("dup",)))


@pytest.mark.asyncio
async def test_exact_selection_ignores_the_agents_unused_declared_lists(bundle_tree):
    tree, agent = bundle_tree
    write_mdc(tree / "agents/engineer/system_prompt.mdc",
              {**agent, "core_skills": True, "preferred_implants": True}, "Engineer persona")
    bundle = await build_persona_bundle("engineer", "R", tier="lite", selection=ComponentSelection(
        skills=(), implants=("implant-focus",)))
    assert bundle.skills_loaded == [] and bundle.implants_loaded == ["Focus"]


def test_disabled_rules_still_validate_a_selection(bundle_tree, monkeypatch):
    monkeypatch.setattr(rules, "RULES_ENABLED", False)
    assert [rule.name for rule in rules.load_selected_rules(["truth"])] == ["human-decides", "laiws"]
    with pytest.raises(ValueError, match="missing"):
        rules.load_selected_rules(["missing"])


# --- Headless client profile (#734) ------------------------------------------

SESSION_RULES = (("agent-cooperation", 40), ("thread-status", 45))


def _write_session_rules(tree):
    for name, priority in SESSION_RULES:
        write_mdc(tree / f"rules/rule-{name}.mdc", {"name": name, "priority": priority},
                  f"{name} body")


@pytest.mark.asyncio
async def test_headless_bundle_omits_rules_a_one_shot_run_cannot_follow(bundle_tree, monkeypatch):
    from src.engine.persona import persona_footer
    from src.schemas.protocol import PersonaDescriptor

    tree, _ = bundle_tree
    _write_session_rules(tree)
    interactive = await build_persona_bundle("engineer", "A", tier="standard")
    monkeypatch.setattr(config, "CLIENT_PROFILE", "headless")
    headless = await build_persona_bundle("engineer", "A", tier="standard")

    assert interactive.rules_loaded == ["human-decides", "laiws", "truth", "agent-cooperation", "thread-status"]
    assert headless.rules_loaded == ["human-decides", "laiws", "truth"]
    for name, _ in SESSION_RULES:
        assert f"### Rule: {name}" in interactive.rules_block
        assert f"### Rule: {name}" not in headless.rules_block
        assert f"{name} body" not in headless.rules_block
    descriptor = PersonaDescriptor(activation_id="a", **{key: getattr(headless, key) for key in (
        "agent", "bundle_revision", "scope", "skills_loaded", "implants_loaded", "rules_loaded")})
    footer = persona_footer(descriptor)
    assert "**Rules**: truth · Agents-Core " in footer  # the laws always work, so the footer does not repeat them
    assert "thread-status" not in footer and "agent-cooperation" not in footer
    # The revision covers what was sent; at the standard tier only the rules differ.
    assert headless.bundle_revision != interactive.bundle_revision
    assert (headless.skills_block, headless.implants_block) == (
        interactive.skills_block, interactive.implants_block)


@pytest.mark.asyncio
async def test_headless_keeps_a_flows_exact_rule_selection(bundle_tree, monkeypatch):
    """Like a rule switched off in the web UI, an omitted rule a flow names still loads."""
    tree, _ = bundle_tree
    _write_session_rules(tree)
    monkeypatch.setattr(config, "CLIENT_PROFILE", "headless")
    bundle = await build_persona_bundle("engineer", "A", tier="standard",
                                        selection=ComponentSelection(rules=("thread-status",)))
    assert bundle.rules_loaded == ["human-decides", "laiws", "thread-status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["deep", None])
async def test_headless_bundle_never_exceeds_the_standard_tier(bundle_tree, monkeypatch, tier):
    tree, agent = bundle_tree
    # More core skills than the standard semantic pool, more declared implants than its count.
    core = ["skill-core", "skill-a", "skill-b"]
    pool = ["skill-extra", "skill-c", "skill-d", "skill-e"]
    agent.update(core_skills=core, preferred_skills=pool,
                 preferred_implants=["implant-focus", "implant-second", "implant-third"])
    write_mdc(tree / "agents/engineer/system_prompt.mdc", agent, "Engineer persona")
    for name in core[1:] + pool[1:]:
        write_mdc(tree / f"skills/{name}.mdc", {"description": name}, f"{name} body")
    for name in ("second", "third", "semantic"):
        write_mdc(tree / f"implants/implant-{name}.mdc",
                  {"description": name, "short_name": name.title()}, f"{name} body")
    requested = []

    def skills(query, **kwargs):
        requested.append(("skills", kwargs["n_results"]))
        return [{"filename": f"{name}.mdc"} for name in pool[:kwargs["n_results"]]]

    def implants(query, **kwargs):
        requested.append(("implants", kwargs["n_results"]))
        return [{"filename": "implant-semantic.mdc"}]

    monkeypatch.setattr(enrichment._skill_retriever, "retrieve", skills)
    monkeypatch.setattr(enrichment._implant_retriever, "retrieve", implants)
    monkeypatch.setattr(enrichment, "INTENT_CLASSIFIER_ENABLED", False)
    query = "Review the parser design"  # the legacy rule infers deep for it

    interactive = await build_persona_bundle("engineer", query, tier=tier)
    assert interactive.tier == "deep"
    assert len(interactive.skills_loaded) == len(core) + enrichment._n_results_for_tier("deep")
    assert interactive.implants_loaded == ["Focus", "Second", "Third"]
    assert "Core body" in interactive.skills_block

    requested.clear()
    monkeypatch.setattr(config, "CLIENT_PROFILE", "headless")
    headless = await build_persona_bundle("engineer", query, tier=tier)
    standard_pool = enrichment._n_results_for_tier("standard")
    assert headless.tier == "standard"
    assert requested == [("skills", standard_pool), ("implants", 2)]
    # Every declared core skill stays, although there are more of them than the pool.
    assert headless.skills_loaded == core + pool[:standard_pool]
    assert "Core summary" in headless.skills_block and "Core body" not in headless.skills_block
    # The standard tier's two implants, filled from the declared ones in order.
    assert headless.implants_loaded == ["Focus", "Second"]
    assert "third body" not in headless.implants_block

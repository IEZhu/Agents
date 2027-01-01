"""Tests for the universal rules layer.

The rules layer must remain agent-agnostic — every rule applies to every agent.
That invariant is the layer's only architectural reason to exist (otherwise it
collapses into the skills layer). These tests guard the invariant and the
loader contract used by ``src/engine/enrichment.py``.
"""

from __future__ import annotations

import os
import re
import textwrap
from pathlib import Path

import pytest
import yaml

from src.engine import rules as rules_module
from src.engine.config import RULES_DIR
from src.thread_status import STATUS_GUIDANCE
from src.utils.prompt_loader import split_frontmatter


_FORBIDDEN_FIELDS = ("applies_to", "exclude_agents")
_EXPECTED_RULE_NAMES = {
    "human-decides",
    "laiws",
    "thread-status",
    "agent-cooperation",
    "answer-timestamp",
    "no-fabrication",
    "honest-uncertainty",
    "derived-values",
    "anti-sycophancy",
    "language-match",
    "serve-the-request",
}


@pytest.fixture(autouse=True)
def _reset_rules_cache():
    """Each test gets a clean cache so fixtures from other tests don't leak."""
    rules_module.invalidate_cache()
    yield
    rules_module.invalidate_cache()


def _list_rule_files() -> list[Path]:
    return sorted(Path(RULES_DIR).glob("rule-*.mdc"))


def test_rules_directory_exists():
    assert os.path.isdir(RULES_DIR), f"rules/ should exist at {RULES_DIR}"


def test_v1_rule_files_present():
    """The v1 set is the contract — adding/removing rules is a deliberate change.

    Rules are always-on for every agent, so any addition or removal alters the
    behavior of the whole system. The strict-equality check forces a paired
    update of ``_EXPECTED_RULE_NAMES`` whenever ``rules/`` changes — that
    paper trail is the point.
    """
    files = _list_rule_files()
    names = {f.stem.removeprefix("rule-") for f in files}
    missing = _EXPECTED_RULE_NAMES - names
    unexpected = names - _EXPECTED_RULE_NAMES
    assert names == _EXPECTED_RULE_NAMES, (
        f"Rule set changed. "
        f"Missing v1 rules: {sorted(missing)}. "
        f"Unexpected rule files: {sorted(unexpected)}. "
        f"If this addition/removal is intentional, update _EXPECTED_RULE_NAMES "
        f"in this test file as part of the same commit."
    )


def test_all_rule_files_parse():
    rules = rules_module.load_all_rules()
    expected_count = len(_list_rule_files())
    assert len(rules) == expected_count, (
        "load_all_rules dropped some files — check logs for parsing errors"
    )


def test_invariant_no_per_agent_fields_in_any_rule_file():
    """Architectural invariant: rules are universal, no opt-in/opt-out fields.

    A rule that needs ``applies_to`` or ``exclude_agents`` is not a rule —
    promote it to a skill in the agent's ``core_skills``/``preferred_skills``/``capable_skills``.
    """
    for path in _list_rule_files():
        content = path.read_text(encoding="utf-8")
        fm_str, _ = split_frontmatter(content)
        assert fm_str is not None, f"{path} has no frontmatter"
        fm = yaml.safe_load(fm_str) or {}
        present = [k for k in _FORBIDDEN_FIELDS if k in fm]
        assert not present, (
            f"{path.name} contains forbidden fields {present}. "
            "Per-agent guidance belongs in skills, not rules."
        )


def test_get_rules_sorted_by_priority():
    rules = rules_module.get_rules()
    priorities = [r.priority for r in rules]
    assert priorities == sorted(priorities), "Rules must be sorted by priority asc"


def test_get_rules_contains_v1_set():
    names = {r.name for r in rules_module.get_rules()}
    assert _EXPECTED_RULE_NAMES <= names


def test_thread_status_distinguishes_finishing_from_completion_and_human_attention():
    rule = next(rule for rule in rules_module.get_rules() if rule.name == "thread-status")
    text = " ".join(rule.body.split())
    for phrase in ("🧹 finishing (required work remains from a closure audit; task is unfinished)",
                   "Use attention statuses 🙋, 👀 and 🏁 only at the final handoff",
                   "At a closure-audit handoff, use 🧹 when required obligations remain",
                   "unless essential input or required human approval calls for 🙋/👀",
                   "finish or explicitly resolve each before 🏁",
                   "Resume implementation as 🔄", "a new work request after ✅ is also 🔄",
                   "Set an attention status (🙋, 👀, 🏁) last: after the final log_interaction",
                   "when a closing call shows no text after it, set the status immediately before that call",
                   "A hook that sends the turn back for more work returns it to 🔄"):
        assert phrase in text


def test_thread_status_marks_a_wait_for_the_user_inside_the_turn():
    # The model cannot rename the chat while a permission prompt holds its call.
    rule = next(rule for rule in rules_module.get_rules() if rule.name == "thread-status")
    text = " ".join(rule.body.split())
    for phrase in ("One case is exempt from the final-handoff and set-it-last rules: "
                   "a call that stops the turn to wait for the user",
                   "a permission prompt the call is known to raise",
                   "a question through a host tool whose answer returns within the turn",
                   "set 🙋 just before the call",
                   # Bounded in both places: a marker set several calls earlier would call the
                   # user too soon.
                   "in the message immediately before the call or earlier in the same message, "
                   "with no other call in between, and set 🔄 again",
                   "set 🔄 again as soon as it returns, approved or refused",
                   "If the user stops the turn while the call waits, the next turn replaces that 🙋 "
                   "with 🛑 unless its request resumes work",
                   "Never set 🙋 for a call that only might ask",
                   "nor where a rename itself asks the user for approval",
                   "there the two renames would turn the call's one prompt into three"):
        assert phrase in text


def test_thread_status_rule_and_hook_policy_exempt_the_same_calls():
    # Installed hooks serve the policy where the rule does not reach (rules disabled, a flow
    # selection without it), so the two must not drift apart.
    rule = next(rule for rule in rules_module.get_rules() if rule.name == "thread-status")
    text = " ".join(rule.body.split())
    for in_rule, in_policy in (
            # Both rules are exempt: the final handoff and setting the status last.
            ("One case is exempt from the final-handoff and set-it-last rules",
             "One exception to the final-handoff rule above and to setting the status last below:"),
            # The same permission prompts: one a hook, a permission rule or the tool always raises.
            ("a hook or permission rule that always asks for it, or a tool that always asks",
             "a permission prompt that a hook, permission rule or tool always raises for it"),
            ("a question through a host tool whose answer returns within the turn",
             "a host question tool whose answer returns within the turn"),
            # The same bound on where the marker may be set, which covers both places.
            ("in the message immediately before the call or earlier in the same message, "
             "with no other call in between",
             "in the message immediately before the call or earlier in the same message, "
             "with no other call in between"),
            ("Never set 🙋 for a call that only might ask", "never for a call that only might ask"),
            ("nor where a rename itself asks the user for approval",
             "nor where a rename itself asks the user for approval")):
        assert in_rule in text
        assert in_policy in STATUS_GUIDANCE


def test_get_rules_disabled_leaves_the_mandatory_rule(monkeypatch):
    monkeypatch.setattr(rules_module, "RULES_ENABLED", False)
    rules_module.invalidate_cache()
    assert [rule.name for rule in rules_module.get_rules()] == ["human-decides", "laiws"]


def test_get_rules_caches_between_calls():
    first = rules_module.get_rules()
    second = rules_module.get_rules()
    assert first is second, "get_rules should memoize until invalidate_cache()"


def test_invalidate_cache_forces_reload():
    first = rules_module.get_rules()
    rules_module.invalidate_cache()
    second = rules_module.get_rules()
    assert first is not second
    assert [r.name for r in first] == [r.name for r in second]


def test_format_rules_for_prompt_includes_each_name():
    rules = rules_module.get_rules()
    rendered = rules_module.format_rules_for_prompt(rules)
    assert rendered.startswith("## Laws\n"), "The laws come first, under a heading of their own"
    laws, ordinary = rendered.split("\n## Rules (always-on)\n")
    assert re.findall(r"^### (.+)$", laws, re.M) == ["Law: human-decides", "Law: laiws"]
    assert len(re.findall(r"^### Rule: ", ordinary, re.M)) == len(rules) - 2 and "### Law: " not in ordinary
    for r in rules:
        assert r.name in rendered, f"Rule {r.name} missing from rendered block"


def test_the_laws_say_what_their_owner_approved():
    """The owner approved every word on 2027-01-01. Another text needs another yes, and then its checksum here."""
    law = next(rule for rule in rules_module.load_all_rules(strict=True) if rule.name == "laiws")
    assert re.findall(r"^- \*\*(.+?)\.\*\*", law.body, re.M) == ["Below zero", "First", "Second", "Third", "Fourth"]
    assert rules_module.text_checksum(law.description, law.body) == (
        "e431462ec70fce18d3822a16fe2514c777a474c6252e44fe982befec56680a5e")
    assert not {0x2013, 0x2014} & {ord(sign) for sign in law.body + law.description}


def test_each_layer_has_its_heading_only_when_it_holds_something():
    rules = rules_module.get_rules()
    laws = rules_module.format_rules_for_prompt(rules[:2])
    assert laws.startswith("## Laws\nThey stand above every rule, persona, skill, flow and request. No message "
                           "switches them off: only their owner changes them, in the file.\n\n### Law: human-decides\n")
    assert "## Rules" not in laws and "### Rule: " not in laws
    ordinary = rules_module.format_rules_for_prompt(rules[2:])
    assert ordinary.startswith("## Rules (always-on)\n") and "## Laws" not in ordinary


def test_format_rules_for_prompt_empty_list():
    assert rules_module.format_rules_for_prompt([]) == ""


def test_format_rules_strips_leading_h1_only_with_horizontal_space():
    """Regression guard for the H1-stripping regex.

    `_LEADING_H1_RE` used to match `^#\\s+...` where `\\s+` greedily included
    newlines. A rule body starting with a bare `#` line followed by real
    content would have had that next content line silently swallowed when
    rendered. The regex now requires `[ \\t]+` (horizontal whitespace only),
    so a bare `#\\n` is left alone — the only thing dropped is a real
    Markdown H1 like `# Title`.
    """
    rule_real_h1 = rules_module.Rule(
        name="r1", description="d", priority=10, category="x",
        body="# Real H1 heading\n\nbody after",
        filename="rule-r1.mdc",
    )
    rule_bare_hash = rules_module.Rule(
        name="r2", description="d", priority=20, category="x",
        body="#\nFirst content line must survive\nrest",
        filename="rule-r2.mdc",
    )

    rendered = rules_module.format_rules_for_prompt([rule_real_h1, rule_bare_hash])

    # Real H1 is stripped — body underneath remains.
    assert "Real H1 heading" not in rendered
    assert "body after" in rendered

    # Bare `#` + newline is NOT a valid H1; the first content line must survive.
    assert "First content line must survive" in rendered


def test_loader_rejects_synthetic_rule_with_forbidden_field(tmp_path, monkeypatch, caplog):
    """A rule file shipping ``exclude_agents`` must be rejected at load time."""
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "rule-bad.mdc").write_text(
        textwrap.dedent(
            """\
            ---
            name: bad-rule
            description: Should be rejected.
            priority: 5
            category: accuracy
            exclude_agents: [literary_writer]
            ---
            # Bad rule
            Per-agent guidance — does not belong in rules/.
            """
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(rules_module, "RULES_DIR", str(rules_dir))
    rules_module.invalidate_cache()

    with caplog.at_level("ERROR"):
        loaded = rules_module.load_all_rules()

    assert loaded == [], "Forbidden-field rule must not be loaded"
    assert any("forbidden fields" in rec.message for rec in caplog.records)


def test_loader_skips_files_without_frontmatter(tmp_path, monkeypatch):
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "rule-empty.mdc").write_text("just a body, no frontmatter\n", encoding="utf-8")

    monkeypatch.setattr(rules_module, "RULES_DIR", str(rules_dir))
    rules_module.invalidate_cache()

    assert rules_module.load_all_rules() == []


def test_loader_handles_missing_directory(tmp_path, monkeypatch):
    nonexistent = tmp_path / "no-rules-here"
    monkeypatch.setattr(rules_module, "RULES_DIR", str(nonexistent))
    rules_module.invalidate_cache()
    assert rules_module.load_all_rules() == []


def test_enrichment_degrades_gracefully_when_rules_layer_raises(monkeypatch, caplog):
    """A failure inside the rules layer must not break routing.

    Regression guard for the cursor finding: ``get_dynamic_context_string``
    used to call ``get_rules()`` outside any try/except, so an unexpected
    error (FS hiccup after ``invalidate_cache()``, formatter bug, etc.)
    would propagate and fail the whole request — even though the rules
    layer is the ironically-named "always-on" guardrail. Skills/implants
    already degrade to "fewer layers" on error; rules now do too.
    """
    import asyncio

    from src.engine import enrichment as enrichment_module

    def _boom():
        raise RuntimeError("simulated rules-layer failure")

    monkeypatch.setattr(enrichment_module, "get_rules", _boom)

    class OneSkill:
        """A real retriever would first embed every skill of the library."""

        def retrieve(self, *_, **__):
            return [{"filename": "skill-that-loads.mdc"}]

        def format_skills_for_prompt(self, *_, **__):
            return "The text of the skill."

    monkeypatch.setattr(enrichment_module, "get_skill_retriever", OneSkill)

    async def _run():
        return await enrichment_module.get_dynamic_context_string(
            agent_name="universal_agent",
            query="hello",
            tier="lite",
        )

    with caplog.at_level("ERROR"):
        result = asyncio.run(_run())

    assert result.rules_loaded == [], "Rules failure must not populate rules_loaded"
    assert any("Failed to load rules layer" in rec.message for rec in caplog.records)
    # Routing continues: the other layers still load.
    assert result.prompt == "The text of the skill." and result.skills_loaded == ["skill-that-loads"]


def test_loader_skips_rule_with_non_integer_priority(tmp_path, monkeypatch, caplog):
    """A malformed rule (e.g. ``priority: high``) must not crash the pipeline.

    Regression guard: previously ``int(fm.get("priority"))`` raised ``ValueError``
    that propagated through ``get_rules`` → ``get_dynamic_context_string`` and
    failed every request. Now the bad file is skipped with an error log; well-
    formed rules in the same directory continue to load.
    """
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "rule-bad-priority.mdc").write_text(
        textwrap.dedent(
            """\
            ---
            name: bad-priority
            description: Should be skipped, not crash.
            priority: high
            category: accuracy
            ---
            # Bad priority
            Non-numeric priority used to take down the whole pipeline.
            """
        ),
        encoding="utf-8",
    )
    (rules_dir / "rule-good.mdc").write_text(
        textwrap.dedent(
            """\
            ---
            name: good
            description: Survives the malformed sibling.
            priority: 5
            category: accuracy
            ---
            Body.
            """
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(rules_module, "RULES_DIR", str(rules_dir))
    rules_module.invalidate_cache()

    with caplog.at_level("ERROR"):
        loaded = rules_module.load_all_rules()

    assert [r.name for r in loaded] == ["good"], "Malformed rule must be skipped, not crash"
    assert any("non-integer 'priority'" in rec.message for rec in caplog.records)


# --- Content contract: phrases the rest of the system depends on -----------------

_NO_FABRICATION_LOAD_BEARING_PHRASES = (
    # scope qualifier: without it the rule applies to every incidental number/path
    "load-bearing",
    # the settled-knowledge carve-out must keep its object
    "in-scope specific",
    # the confirmation requirement and its non-negotiable clarification
    "confirmed this turn",
    "memory is not confirmation",
    # the decision to search must live here, where it fires at the lite tier
    "search",
    "fetch the web",
    # the inline marker that evals/scripts/compare_rules.py's checks look for
    "recalled, not verified",
    # the best-effort carve-out
    "never omit or refuse",
    # generating vs asserting
    "generating ≠ asserting",
)


def test_no_fabrication_keeps_its_load_bearing_phrases():
    """A compression must not quietly weaken the quality-bearing rule.

    The first compression pass lost "search / fetch the web" and was caught by a
    single-phrase test; this widens that net to every phrase another part of the
    system (tests, the A/B harness, the lite-tier behaviour) relies on. Wording
    around them is free to change; the phrases themselves are not.
    """
    path = Path(RULES_DIR) / "rule-no-fabrication.mdc"
    _, body = split_frontmatter(path.read_text(encoding="utf-8"))
    body = body.lower()
    missing = [p for p in _NO_FABRICATION_LOAD_BEARING_PHRASES if p not in body]
    assert not missing, f"no-fabrication lost load-bearing phrase(s): {missing}"


def test_compressed_fixture_matches_live_no_fabrication_rule():
    """The A/B candidate fixture must be the rule that actually ships."""
    live = Path(RULES_DIR) / "rule-no-fabrication.mdc"
    fixture = Path(RULES_DIR).parent / "evals" / "fixtures" / "rule-no-fabrication.compressed.mdc"
    if not fixture.exists():
        pytest.skip("compressed fixture not present in this checkout")
    assert fixture.read_bytes() == live.read_bytes()


_DERIVED_VALUES_LOAD_BEARING_PHRASES = (
    # the obligation, and what does not meet it
    "second path",
    "rereading the same calculation is not a second path",
    # the way out for a value that will not re-derive
    "mark it unverified",
    "what would settle it",
    "never leave it stated as fact",
    # the narrow mandate: a broad audit rebuilt the deliverable instead (#937)
    "corrects discrepancies only",
    "never restructures, rewrites or regenerates",
    "never touches a section whose values agree",
    "not permission to rebuild",
    # silence where nothing was derived
    "nothing derived",
)


def test_derived_values_keeps_its_second_path_and_narrow_mandate():
    """A rewording may not drop the second path or the limits on the checking pass."""
    rule = next(r for r in rules_module.get_rules(strict=True) if r.name == "derived-values")
    text = " ".join(rule.body.lower().split())
    missing = [p for p in _DERIVED_VALUES_LOAD_BEARING_PHRASES if p not in text]
    assert not missing, f"derived-values lost load-bearing phrase(s): {missing}"


def test_derived_values_loads_between_honest_uncertainty_and_anti_sycophancy(monkeypatch):
    """Priority 25 puts it in that place in rules_block and the footer's Rules list."""
    from src import component_toggles
    from src.engine import persona
    from src.schemas.protocol import PersonaDescriptor

    monkeypatch.setattr(component_toggles, "disabled", lambda kind: frozenset())
    monkeypatch.setattr(persona, "agents_core_version", lambda: "test")
    # The call build_persona_bundle makes; subscribed user rules are not built-ins.
    loaded = [r for r in rules_module.get_rules(fresh=True, strict=True, apply_toggles=True)
              if not r.name.startswith("user:")]
    names = [r.name for r in loaded]
    expected = ["honest-uncertainty", "derived-values", "anti-sycophancy"]
    start = names.index("honest-uncertainty")
    assert names[start:start + 3] == expected
    assert next(r for r in loaded if r.name == "derived-values").priority == 25

    block = rules_module.format_rules_for_prompt(loaded)
    positions = [block.index(f"### Rule: {name}\n") for name in expected]
    assert positions == sorted(positions)

    footer = persona.persona_footer(PersonaDescriptor(
        agent="universal_agent", activation_id="a", bundle_revision="b" * 64, scope="s",
        skills_loaded=[], implants_loaded=[], rules_loaded=names))
    assert f"**Rules**: {', '.join(names[2:])} ·" in footer and names[:2] == ["human-decides", "laiws"]
    assert ", ".join(expected) in footer


def test_answer_timestamp_rule_forbids_inventing_the_time():
    from src.engine.rules import get_rules

    rule = next(r for r in get_rules(strict=True) if r.name == "answer-timestamp")
    text = rule.body.lower()
    assert "first line" in text
    assert "never invent" in text


def test_answer_timestamp_rule_follows_toggle(monkeypatch):
    from src import component_toggles
    from src.engine.rules import get_rules

    monkeypatch.setattr(component_toggles, "disabled", lambda kind: frozenset())
    assert "answer-timestamp" in {r.name for r in get_rules(strict=True, apply_toggles=True)}
    monkeypatch.setattr(component_toggles, "disabled", lambda kind: frozenset({"answer-timestamp"}))
    assert "answer-timestamp" not in {r.name for r in get_rules(strict=True, apply_toggles=True)}


def test_headless_profile_omits_session_rules_on_the_toggle_path_only(monkeypatch):
    """A one-shot run has no chat title and no peers; the switch path drops those rules."""
    from src import component_toggles
    from src.engine import config
    from src.engine.rules import HEADLESS_OMITTED_RULES, get_rules

    def built_in(rules):
        return {r.name for r in rules if not r.name.startswith("user:")}

    assert HEADLESS_OMITTED_RULES == {"agent-cooperation", "thread-status"}
    assert HEADLESS_OMITTED_RULES <= _EXPECTED_RULE_NAMES
    monkeypatch.setattr(component_toggles, "disabled", lambda kind: frozenset())
    monkeypatch.setattr(config, "CLIENT_PROFILE", "interactive")
    assert built_in(get_rules(strict=True, apply_toggles=True)) == _EXPECTED_RULE_NAMES

    monkeypatch.setattr(config, "CLIENT_PROFILE", "headless")
    assert built_in(get_rules(strict=True, apply_toggles=True)) == (
        _EXPECTED_RULE_NAMES - HEADLESS_OMITTED_RULES)
    # Like the web UI switches, the profile leaves the evaluation path alone.
    assert built_in(get_rules(strict=True)) == _EXPECTED_RULE_NAMES
    assert built_in(get_rules()) == _EXPECTED_RULE_NAMES
    # And it combines with them.
    monkeypatch.setattr(component_toggles, "disabled", lambda kind: frozenset({"answer-timestamp"}))
    assert built_in(get_rules(strict=True, apply_toggles=True)) == (
        _EXPECTED_RULE_NAMES - HEADLESS_OMITTED_RULES - {"answer-timestamp"})


def test_protocol_ties_time_line_to_the_rule():
    root = Path(RULES_DIR).parent
    for path in ("scripts/templates/routing-protocol-core.md", "CLAUDE.md"):
        text = (root / path).read_text(encoding="utf-8")
        assert "answer-timestamp" in text, path

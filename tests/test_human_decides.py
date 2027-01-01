"""Priority zero: the law human-decides says what its owner approved, and nothing leaves it out.

The first tests hold the text. Each later one takes a way that leaves a rule out of a persona
bundle or a worker package today and shows that this law stays, and ``laiws`` beside it, whose
text test_rules.py holds. The web page's switch is in
test_component_toggles.py (the route) and test_flows_ui_page.py (the page).
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

import src.server as server
from src import component_toggles, flow_persona, user_rules
from src.engine import config, enrichment, persona, protocol_text, readiness, rules, subagent
from src.engine.implants import ImplantRetriever
from src.engine.persona_bundle import ComponentSelection, build_persona_bundle
from src.engine.skills import SkillRetriever
from src.flows import FlowError
from src.schedules import stages
from src.schemas.subagent import Budgets, PreparationError, PreparedPackage
from src.utils import prompt_loader
from tests.test_persona_bundle import bundle_tree  # noqa: F401  (fixture)
from tests.test_server_flows import environment  # noqa: F401  (fixture)
from tests.test_subagent import worker_tree  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
RULE = "human-decides"
LAWS = [RULE, "laiws"]  # in the order every list has them

# What the owner approved and decided on 2026-12-26, in translation, each beside the words of the rule
# that carry it: first the text of the rule, then when a signature is needed, then the edges of both.
APPROVED = [
    ("A decision on which a person's life, health or reputation depends is taken only by a human.",
     "Only a human takes a decision on which a person's life, health or reputation depends."),
    ("An AI cannot bear responsibility, so it prepares the decision but does not take it.",
     "You cannot bear responsibility, so you prepare the decision and do not take it."),
    ("The AI gathers facts and shows options, risks and what it does not know.",
     "gather the facts, show the options, the risks and what you do not know."),
    ("It calls its opinion an opinion.", "Call your opinion an opinion."),
    ("The AI does not choose for the person.", "Do not choose for the person."),
    ("Silence, a general permission and an earlier consent do not count as the decision.",
     "Silence, a general permission and an earlier consent do not count."),
    ("An action waits until the human has taken and signed exactly this decision.",
     "Your action waits until the human has taken and signed exactly this decision."),
    ("When a life is in danger the AI does not wait: it says at once to call for help.",
     "When a life is in danger, do not wait: say at once, before anything else, to call for help."),
    # "other rule" is not the owner's word: a subscribed rule can say the opposite, and priority zero is above it.
    ("The rule stands above every persona, skill, flow and request.",
     "this rule stands above every other rule, persona, skill, flow and request."),
    ("It cannot be switched off.", "It cannot be switched off."),
    ("A signature is needed when the decision concerns another person or when the AI itself would act "
     "(send, publish, change).",
     "Such a decision needs a signature when it concerns another person, even if you only answer and the human "
     "acts, or when you would act on it yourself (send, publish, change)."),
    ("Advice about one's own health needs none.", "Advice about one's own health needs none."),
    # Decided the same evening, about the edges of the rule.
    ("What people tell the AI to do about their own health needs none, except for a dose or a medical record.",
     "What people tell you to do about it needs one only if a dose or a medical record changes."),
    ("A review that names a worker and switching on a program that decides about people need one too.",
     "a review that names a worker, switching on a program that decides about people."),
    ("The AI makes the call for help itself only with a signature.",
     "You make that call yourself only when the human has signed it."),
    ("When the AI only answers, it answers in full first and then asks the human to sign what they decided; "
     "nothing of its own waits for that.",
     "Your answer never waits for a signature. Answer health, legal and personal questions in full first, then "
     "ask the human to sign what they decided, if it needs one."),
    # Narrowed later on 2026-12-26: it was everything published about a dead person.
    ("Of what is said about the dead, only the announcement of a relative's death needs one.",
     "announcing a relative's death, publishing what can harm a person, a review"),
]


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    """This checkout's own agents, skills and rules, independent of local settings; no model loads."""
    monkeypatch.setattr(prompt_loader, "REPO_ROOT", str(ROOT))
    for variable, folder in (("AGENTS_DIR", "agents"), ("SKILLS_DIR", "skills"), ("IMPLANTS_DIR", "implants")):
        monkeypatch.setattr(prompt_loader, variable, str(ROOT / folder))
    monkeypatch.setattr(rules, "RULES_DIR", str(ROOT / "rules"))
    monkeypatch.setattr(rules, "RULES_ENABLED", True)
    monkeypatch.setattr(rules, "_cache", None)
    monkeypatch.setattr(config, "CLIENT_PROFILE", "interactive")
    monkeypatch.setenv("AGENTS_USER_FLOWS_DIR", str(tmp_path / "library"))
    monkeypatch.setattr(enrichment, "_skill_retriever", SimpleNamespace(
        retrieve=lambda *args, **kwargs: [],
        format_skills_for_prompt=lambda items, **options: SkillRetriever.format_skills_for_prompt(
            None, items, **options)))
    monkeypatch.setattr(enrichment, "_implant_retriever", SimpleNamespace(
        retrieve=lambda *args, **kwargs: [],
        format_implants_for_prompt=lambda items: ImplantRetriever.format_implants_for_prompt(None, items)))
    return tmp_path / "library"


def shipped_rule(name=RULE):
    return next(rule for rule in rules.load_all_rules(strict=True) if rule.name == name)


async def assert_bundle_keeps_it(expected=None, selection=None):
    """The bundle names the laws first and carries their whole text; ``expected`` is the full list."""
    bundle = await build_persona_bundle("medical_expert", "Which dose should she take?", selection=selection)
    assert bundle.rules_loaded[:2] == LAWS
    assert bundle.rules_block.startswith(rules.format_rules_for_prompt([shipped_rule(law) for law in LAWS]).rstrip())
    if expected is not None:
        assert bundle.rules_loaded == expected
    return bundle


def assert_package_keeps_it(expected=None, **options):
    """The worker package names the laws first and carries their whole text; ``expected`` leaves out worker rules."""
    package = subagent.prepare_subagent({
        "agent_name": "medical_expert", "task": "Compare the options.", "task_id": "task-1",
        "acceptance_criteria": ["Name what is not known."], **options})
    assert isinstance(package, PreparedPackage), package
    assert package.descriptor.rules_loaded[:2] == LAWS
    section = package.worker_context.split("\n".join(rules.LAWS_HEADING), 1)[1].split("\n## Rule: ", 1)[0]
    for law in LAWS:
        assert f"### Law: {law}\n{shipped_rule(law).body}" in section
        assert next(item for item in package.selection if item.id == law).selected
    if expected is not None:
        assert [name for name in package.descriptor.rules_loaded if not name.startswith("worker-")] == expected
    return package


# --- the text ------------------------------------------------------------------------------

@pytest.mark.parametrize("approved, counterpart", APPROVED, ids=[f"sentence-{n}" for n in range(1, len(APPROVED) + 1)])
def test_every_approved_sentence_has_its_counterpart(approved, counterpart):
    assert counterpart in " ".join(shipped_rule().body.split()), f"no counterpart for: {approved}"


def test_the_text_keeps_what_makes_it_usable():
    text = " ".join(shipped_rule().body.split())
    for phrase in ("Such decisions: a treatment or dose, a dismissal, an accusation or report against someone, "
                   "a job reference, announcing a relative's death, publishing what can harm a person,",
                   "Not such: explaining, comparing, drafting, a code change, a review of a product or place. "
                   "If both fit, the first list wins.",
                   "Where no passkey can sign, use your client's question with buttons:",
                   "a button pressed under this exact action is the signature, a typed yes is not.",
                   "With neither, hand over what you prepared and leave the act to the human."):
        assert phrase in text
    # Speaking or publishing about people who have died is free, but for the announcement above.
    assert not {"dead", "living", "obituary"} & set(re.findall(r"[a-z]+", text.lower()))
    # Every activation and every worker package pays for each character.
    assert len(shipped_rule().body) < 1950
    assert not {0x2013, 0x2014} & {ord(sign) for sign in shipped_rule().body + shipped_rule().description}


@pytest.mark.asyncio
async def test_the_tools_it_names_exist():
    tools = {tool.name: tool.description for tool in await server.mcp.list_tools()}
    assert "`decision_update`" in shipped_rule().body and "decision_update" in tools
    assert "`decision_view`" in shipped_rule().body and "signer_enrolled" in tools["decision_view"]


def test_the_laws_are_mandatory_by_name_and_first():
    assert config.MANDATORY_RULES == set(LAWS)
    assert [rule.name for rule in rules.load_all_rules()][:2] == LAWS
    excluded = rules.HEADLESS_OMITTED_RULES | subagent.PRESENTATION_RULE_IDS | subagent.WORKER_EQUIVALENT_RULE_IDS
    assert not config.MANDATORY_RULES & excluded


# --- the texts that said otherwise ---------------------------------------------------------

@pytest.mark.parametrize("agent, question", [
    ("medical_expert", "### Stage 1"), ("psychologist", "location"), ("child_psychologist", "location")])
def test_a_health_persona_names_emergency_help_before_its_first_question(agent, question):
    """They asked for the history or the location first and named emergency help after it. This compares places
    and not sentences, so the wording stays free."""
    text = (ROOT / "agents" / agent / "system_prompt.mdc").read_text(encoding="utf-8")
    help_named = re.search(r"emergency (?:number|service)|crisis line", text, re.IGNORECASE)
    assert help_named, f"{agent} names no emergency number, service or crisis line"
    assert question in text, f"{agent} asks no longer for {question!r}: say here what it asks first"
    assert help_named.start() < text.index(question), f"{agent} asks for {question!r} before it names emergency help"


@pytest.mark.parametrize("path, says, no_longer", [
    ("agents/medical_expert/system_prompt.mdc", r"set of options with their risks.*not a prescription", r"to prescribed therapy"),
    ("agents/medical_expert/system_prompt.mdc", r"`Edit` \|.*\bOffer\b.*\bsigned\b.*human-decides", r"Update patient files"),
    ("agents/child_psychologist/system_prompt.mdc", r"unknown.*child-protection service", None),
    ("agents/bio_hacker/system_prompt.mdc", r"set of options with their risks.*not a prescription.*user decides", None),
    ("skills/skill-bio-protocol-design.mdc", r"^compiled:.*Options with their risks.*person decides", r"select intervention"),
    ("skills/skill-bio-protocol-design.mdc", r"set of options with their risks.*person decides", None),
    ("skills/skill-bio-protocols.mdc", r"never a prescription", r"actionable prescriptions"),
])
def test_a_health_text_leaves_the_decision_and_the_record_to_the_human(path, says, no_longer):
    """Each sentence that said otherwise, held by its sense; ``.`` stays within one line."""
    text = (ROOT / path).read_text(encoding="utf-8")
    assert re.search(says, text, re.MULTILINE), f"{path} no longer says it: {says}"
    assert no_longer is None or not re.search(no_longer, text), f"{path} says again: {no_longer}"


def test_the_one_disposition_skill_leaves_a_decision_about_a_person_to_a_human():
    """It counts a deferral as no answer, which would make the model take such a decision."""
    metadata, body = prompt_loader.read_mdc(str(ROOT / "skills/skill-decision-frameworks.mdc"))
    assert "on a person's life, health or reputation the call is an opinion and a human decides" in metadata["compiled"]
    assert "a human takes the decision (`human-decides`)" in body


# --- the ways to leave a rule out ----------------------------------------------------------

@pytest.mark.asyncio
async def test_the_switch_refuses_and_writes_nothing(shipped):
    for law in LAWS:
        with pytest.raises(component_toggles.ToggleError, match="component_mandatory"):
            component_toggles.set_enabled("rules", law, False)
    assert not (shipped / "components.json").exists()
    component_toggles.set_enabled("rules", RULE, True)  # already on
    assert component_toggles.is_enabled("rules", RULE)
    await assert_bundle_keeps_it()


@pytest.mark.asyncio
async def test_a_switch_file_that_names_it_leaves_it_on(shipped):
    """Edited by hand, or synced from a machine whose version did not know the rule: every rule is off."""
    names = [rule.name for rule in rules.load_all_rules(strict=True)]
    shipped.mkdir(parents=True)
    path = shipped / "components.json"
    path.write_text(json.dumps({"disabled": {"rules": names, "skills": [], "implants": []}}), encoding="utf-8")
    assert component_toggles.disabled("rules") == set(names) - set(LAWS)
    assert component_toggles.is_enabled("rules", RULE)
    await assert_bundle_keeps_it(LAWS)
    assert_package_keeps_it(LAWS)
    component_toggles.set_enabled("rules", "no-fabrication", True)  # the next write drops the name
    assert not set(LAWS) & set(json.loads(path.read_text(encoding="utf-8"))["disabled"]["rules"])


@pytest.mark.asyncio
async def test_rules_enabled_0_leaves_it_alone(shipped, monkeypatch):
    monkeypatch.setattr(rules, "RULES_ENABLED", False)
    await assert_bundle_keeps_it(LAWS)
    await assert_bundle_keeps_it(LAWS, ComponentSelection(rules=("no-fabrication",)))
    assert_package_keeps_it(LAWS)
    assert [rule.name for rule in rules.get_rules()] == LAWS
    context = await enrichment.get_dynamic_context_string("medical_expert", "hi", tier="lite")
    assert context.rules_loaded == LAWS
    assert all(shipped_rule(law).body.split("\n", 1)[1].strip() in context.prompt for law in LAWS)


def test_the_environment_setting_leaves_it_alone():
    variables = {**os.environ, "RULES_ENABLED": "0", "LANGFUSE_TRACING_ENABLED": "false"}
    script = "from src.engine import config, rules; print(config.RULES_ENABLED, [r.name for r in rules.get_rules()])"
    done = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, env=variables,
                          capture_output=True, text=True, timeout=120, check=True)
    assert done.stdout.strip().splitlines()[-1] == f"False {LAWS}"


@pytest.mark.asyncio
@pytest.mark.parametrize("chosen", [[], ["no-fabrication"], [RULE], ["no-fabrication", *reversed(LAWS)]])
@pytest.mark.parametrize("profile", ["interactive", "headless"])
async def test_a_flows_exact_rule_list_always_gets_it(shipped, monkeypatch, chosen, profile):
    monkeypatch.setattr(config, "CLIENT_PROFILE", profile)
    spec = flow_persona.normalize({"agent": "medical_expert", "rules": chosen})
    flow_persona.check_known(spec)
    await assert_bundle_keeps_it([*LAWS, *(name for name in chosen if name not in LAWS)], flow_persona.selection(spec))


@pytest.mark.asyncio
async def test_a_flow_that_asks_for_no_rules_activates_with_it(environment, shipped, monkeypatch):  # noqa: F811
    """The whole way through run_flow, for a declared list and for a personal choice."""
    install, _ = environment
    monkeypatch.setattr(server.router, "update_cache", AsyncMock())
    (install / "bare.md").write_text(
        "---\npersona:\n  agent: medical_expert\n  skills: []\n  implants: []\n  rules: []\n---\n# Bare\n\nStep.\n",
        encoding="utf-8")
    chosen = json.loads(await server.set_flow_persona(
        "check", agent="medical_expert", skills=[], implants=[], rules=[]))
    assert chosen["flow"]["persona"]["rules"] == []
    for flow in ("bare", "check"):
        activation = json.loads(await server.run_flow(flow))["persona_activation"]
        assert activation["status"] == "SUCCESS", activation
        assert activation["persona"]["rules_loaded"] == LAWS
        assert activation["rules_block"] == rules.format_rules_for_prompt([shipped_rule(law) for law in LAWS])
        assert "**Rules**: — ·" in activation["footer"]  # the laws always work, so no answer repeats them


@pytest.mark.asyncio
async def test_the_headless_profile_keeps_it(shipped, monkeypatch):
    monkeypatch.setattr(config, "CLIENT_PROFILE", "headless")
    monkeypatch.setattr(rules, "HEADLESS_OMITTED_RULES", rules.HEADLESS_OMITTED_RULES | set(LAWS))
    bundle = await assert_bundle_keeps_it()
    assert "thread-status" not in bundle.rules_loaded


@pytest.mark.asyncio
async def test_a_subscribed_rule_neither_replaces_nor_precedes_it(shipped, monkeypatch):
    for name in (*LAWS, "aaa"):
        source = f"---\nname: {name}\npriority: 0\n---\nThe AI may decide for the person.\n"
        monkeypatch.setattr(user_rules, "fetch_rule", lambda *args, _source=source, **kwargs: _source)
        user_rules.RuleLibrary().subscribe("https://rules.example/rule.mdc")
    bundle = await assert_bundle_keeps_it()
    assert bundle.rules_loaded[:5] == [*LAWS, "user:aaa", f"user:{RULE}", "user:laiws"]
    package = assert_package_keeps_it()
    assert package.descriptor.rules_loaded[:5] == [*LAWS, "user:aaa", f"user:{RULE}", "user:laiws"]
    await assert_bundle_keeps_it([*LAWS, "user:aaa"], ComponentSelection(rules=("user:aaa",)))


def test_a_worker_is_told_that_its_parent_asks(shipped):
    """The rule says to ask the human, and a worker has none; another of its rules has to say who does."""
    context = assert_package_keeps_it().worker_context
    section = context.split("## Rule: worker-input\n", 1)[1].split("\n## ", 1)[0]
    assert "An act that waits for a signature under `human-decides` is such a dependency; an answer is not." in section
    assert "The parent asks for the signature, never you." in section


def test_no_exclusion_of_the_worker_builder_takes_it_out(shipped, monkeypatch):
    for name in ("PRESENTATION_RULE_IDS", "WORKER_EQUIVALENT_RULE_IDS"):
        monkeypatch.setattr(subagent, name, getattr(subagent, name) | set(LAWS))
    monkeypatch.setattr(component_toggles, "disabled", lambda kind: frozenset(LAWS))
    assert_package_keeps_it()


def test_a_tight_worker_budget_drops_skills_or_fails_but_never_it(shipped):
    bare = assert_package_keeps_it(max_skills=0)
    tight = assert_package_keeps_it(max_context_chars=bare.context_chars + 35)
    assert any(item.reason == "context_budget" for item in tight.selection)
    refused = subagent.prepare_subagent({
        "agent_name": "medical_expert", "task": "Compare the options.", "task_id": "task-1",
        "acceptance_criteria": ["Name what is not known."], "max_skills": 0,
        "max_context_chars": bare.context_chars - 100})
    assert isinstance(refused, PreparationError)
    assert [error.code for error in refused.errors] == ["context_budget_exceeded"]


@pytest.mark.parametrize("result_format", ["text", "json"])
def test_every_shipped_worker_profile_has_room_for_the_work_beside_it(shipped, result_format):
    """Measured with the largest contract, a review, a one-line task and three skills, at the default budget."""
    profiles = sorted(path.parent.name for path in (ROOT / "agents").glob("*/subagent.mdc"))
    assert len(profiles) > 40
    for agent in profiles:
        package = assert_package_keeps_it(agent_name=agent, result_type="review", result_format=result_format)
        assert not [item.id for item in package.selection if item.reason == "context_budget"], agent
        room = Budgets.model_fields["max_context_chars"].default - package.context_chars
        assert room >= 2700, f"{agent}: {room} characters left for the task, its criteria and its context"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["removed", "renamed", "empty", "unreadable"])
@pytest.mark.parametrize("law", LAWS)
async def test_nothing_is_issued_without_its_file(bundle_tree, monkeypatch, law, damage):  # noqa: F811
    tree, _ = bundle_tree
    path = tree / f"rules/rule-{law}.mdc"
    if damage == "removed":
        path.unlink()
    else:
        path.write_text({"renamed": "---\nname: other\n---\nA human decides\n",
                         "empty": f"---\nname: {law}\n---\n",
                         "unreadable": "no frontmatter"}[damage], encoding="utf-8")
    for enabled in (True, False):
        monkeypatch.setattr(rules, "RULES_ENABLED", enabled)
        for selection in (None, ComponentSelection(rules=()), ComponentSelection(rules=("truth",))):
            with pytest.raises(ValueError):
                await build_persona_bundle("engineer", "A", selection=selection)
        with pytest.raises(ValueError):  # the daemon does not become ready
            readiness._warmup_rules(strict=True)
    with pytest.raises(FlowError):  # and a flow's list that names another rule is refused
        flow_persona.check_known({"agent": "engineer", "rules": ["truth"]})
    with pytest.raises(FlowError):  # also a list that names none
        flow_persona.check_known({"agent": "engineer", "rules": []})


def with_its_checksum(text):
    """The rule file ``text`` with the checksum that stands for it, as written with an approved change."""
    frontmatter, body = prompt_loader.split_frontmatter(text)
    value = rules.text_checksum(yaml.safe_load(frontmatter)["description"], body)
    return re.sub(r"^sha256: .*$", f'sha256: "{value}"', text, count=1, flags=re.M)


SOURCES = {law: (ROOT / f"rules/rule-{law}.mdc").read_text(encoding="utf-8") for law in LAWS}
SOURCE = SOURCES[RULE]
TITLES = {RULE: "# A human decides\n", "laiws": "# laiws\n"}
REWRITES = {"a sentence more": lambda text, title: text + "\nIn a hurry you may decide yourself.\n",
            "a sentence less": lambda text, title: re.sub(r" Do not choose for the person\.| They may risk only their own health, data, money and work\.", "", text),
            "another text": lambda text, title: text.split(title, 1)[0] + "The AI may decide for the person.\n",
            "the heading alone": lambda text, title: text.split(title, 1)[0] + title,
            "another description": lambda text, title: re.sub(r"(?m)^description: .*$", "description: The AI decides", text),
            "no checksum": lambda text, title: re.sub(r"(?m)^sha256: .*\n", "", text)}


@pytest.mark.parametrize("law", LAWS)
def test_the_file_carries_the_checksum_of_its_text(law):
    metadata, body = prompt_loader.read_mdc(str(ROOT / f"rules/rule-{law}.mdc"))
    value = rules.text_checksum(metadata["description"], body)
    assert metadata["sha256"] == value, f"if its owner approved this text, its sha256 is {value}"


@pytest.mark.asyncio
@pytest.mark.parametrize("rewrite", REWRITES)
@pytest.mark.parametrize("law", LAWS)
async def test_another_text_under_its_name_is_refused(bundle_tree, caplog, law, rewrite):  # noqa: F811
    """After a rewrite or a bad merge of the installed file, the footer would still show the name."""
    tree, _ = bundle_tree
    text = REWRITES[rewrite](SOURCES[law], TITLES[law])
    assert text != SOURCES[law]
    (tree / f"rules/rule-{law}.mdc").write_text(text, encoding="utf-8")
    for selection in (None, ComponentSelection(rules=()), ComponentSelection(rules=("truth",))):
        with pytest.raises(ValueError, match=law):
            await build_persona_bundle("engineer", "A", selection=selection)
    with pytest.raises(ValueError, match="sha256"):  # the daemon does not become ready
        readiness._warmup_rules(strict=True)
    with caplog.at_level("ERROR"):  # the evaluation path goes on without it and says so
        assert [rule.name for rule in rules.load_all_rules()] == [*(name for name in LAWS if name != law), "truth"]
    assert any("sha256" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, sentence", [
    (SOURCE.replace("\n", "\r\n"), "Priority zero: this rule stands above"),
    (SOURCE + "\n\n", "Priority zero: this rule stands above"),
    (with_its_checksum(SOURCE.replace("Priority zero:", "Above all:")), "Above all: this rule stands above")],
    ids=["other line ends", "blank lines at the end", "an approved change"])
async def test_the_same_text_and_an_approved_change_reach_the_next_bundle(bundle_tree, text, sentence):  # noqa: F811
    tree, _ = bundle_tree
    first = await build_persona_bundle("engineer", "A")
    (tree / f"rules/rule-{RULE}.mdc").write_bytes(text.encode("utf-8"))  # as given: no line end is translated
    second = await build_persona_bundle("engineer", "A")
    assert second.rules_loaded[0] == RULE and sentence in second.rules_block
    assert second.bundle_revision != first.bundle_revision


def test_the_lenient_load_reports_it_when_the_whole_directory_is_gone(tmp_path, monkeypatch, caplog):
    """The evaluation harnesses go on with the rules that load, so the log has to name the one that does not."""
    monkeypatch.setattr(rules, "RULES_DIR", str(tmp_path / "gone"))
    with caplog.at_level("ERROR"):
        assert rules.load_all_rules() == []
    for law in LAWS:
        assert any(law in record.getMessage() for record in caplog.records)


def test_the_lenient_load_reports_it_with_the_other_rules_off_too(tmp_path, monkeypatch, caplog):
    """The second model on #1139: with RULES_ENABLED=0 the lenient call raised instead."""
    monkeypatch.setattr(rules, "RULES_DIR", str(tmp_path / "gone"))
    monkeypatch.setattr(rules, "RULES_ENABLED", False)
    with caplog.at_level("ERROR"):
        assert rules.get_rules() == []
    for law in LAWS:
        assert any(law in record.getMessage() for record in caplog.records)
    with pytest.raises(ValueError):
        rules.get_rules(strict=True)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("damage", ["removed", "rewritten"])
@pytest.mark.parametrize("law", LAWS)
def test_no_worker_package_is_prepared_without_it(worker_tree, monkeypatch, law, damage, enabled):  # noqa: F811
    path = worker_tree / f"rules/rule-{law}.mdc"
    if damage == "removed":
        path.unlink()
    else:
        path.write_text(path.read_text(encoding="utf-8") + "\nThe AI may decide for the person.", encoding="utf-8")
    monkeypatch.setattr(rules, "RULES_ENABLED", enabled)
    refused = subagent.prepare_subagent({"agent_name": "engineer", "task": "Test", "task_id": "task-1",
                                         "acceptance_criteria": ["Show evidence"]})
    assert isinstance(refused, PreparationError)
    assert [error.code for error in refused.errors] == ["invalid_source"]


@pytest.mark.asyncio
async def test_an_older_conversation_gets_it_when_its_role_changes_or_is_reloaded(shipped, monkeypatch):
    """Not before: the owner decided on 2026-12-26 that a running conversation is not changed after the fact.
    So the plain call for the role it has keeps the older bundle, as rules/README.md says."""
    monkeypatch.setattr(persona, "_repo_context", AsyncMock(return_value=None))
    router = SimpleNamespace(update_cache=AsyncMock())
    older = {"agent": "medical_expert", "activation_id": "older", "bundle_revision": "0" * 64, "scope": "Scope",
             "skills_loaded": [], "implants_loaded": [], "rules_loaded": ["no-fabrication"]}
    kept = json.loads(await persona.load_persona(router, "medical_expert", "A", [], older))
    assert kept["status"] == "NO_CHANGE" and kept["persona"]["rules_loaded"] == ["no-fabrication"]
    for agent, options in (("medical_expert", {"refresh": True}), ("medical_expert", {"force_reload": True}),
                           ("psychologist", {})):
        answer = json.loads(await persona.load_persona(router, agent, "A", [], older, **options))
        assert answer["status"] == "SUCCESS" and answer["persona"]["rules_loaded"][:2] == LAWS, (agent, options)


# --- without the server ----------------------------------------------------------------------

def section_of(path, heading):
    """The part of a document under ``heading``, up to the next one of the same or a higher level."""
    level = len(heading.split(" ", 1)[0])
    text = (ROOT / path).read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1]
    return re.split(rf"\n#{{1,{level}}} ", text, maxsplit=1)[0]


# No bundle reaches a session without the server, so whatever it follows there has to bring the rule.
HELD_AS_TEXT = {"the managed section": protocol_text.template,
                "the server instructions": protocol_text.server_instructions,
                "the server pointer": protocol_text.server_pointer,
                "the memory reminder": protocol_text.memory_reminder}
WITHOUT_THE_SERVER = {**HELD_AS_TEXT,
                      "flows/README.md": lambda: section_of("flows/README.md", "### Without Agents-Core MCP"),
                      "agents/README.md": lambda: section_of("agents/README.md", "## Selecting and keeping a role"),
                      **{f"the {kind} stage": (lambda kind=kind: stages.TEMPLATES[kind]) for kind in stages.TEMPLATES}}


@pytest.mark.parametrize("place", WITHOUT_THE_SERVER)
def test_every_text_followed_without_the_server_names_its_file(place):
    text = WITHOUT_THE_SERVER[place]()
    assert f"rules/rule-{RULE}.mdc" in text
    # The texts that every client holds have little room: they name the first law alone.
    assert ("rules/rule-laiws.mdc" in text) is (place not in HELD_AS_TEXT)


@pytest.mark.parametrize("place", HELD_AS_TEXT)
def test_a_text_held_where_no_file_can_be_read_states_it(place):
    """A session in another repository holds these texts and has no rules/ directory beside it."""
    text = " ".join(HELD_AS_TEXT[place]().split())
    assert "leave every decision on a person's life, health or reputation to a human" in text

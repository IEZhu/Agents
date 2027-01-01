"""Worker contracts: source policy, budget accounting, strict exchange validation."""
import copy
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from src.engine import rules, subagent
from src.engine.subagent import prepare_subagent
from src.engine.subagent_validation import contract_fingerprint, validate_result
from src.schemas.subagent import (CONTEXT_BUDGET_REASON, MAX_RESULT_CHARS, Budgets, PreparedPackage,
                                  RESULT_MODELS, TaskContract)
from src.utils import prompt_loader


def write_mdc(path, metadata, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{yaml.safe_dump(metadata)}---\n{body}", encoding="utf-8")


@pytest.fixture
def worker_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt_loader, "REPO_ROOT", str(tmp_path))
    for key, folder in (("AGENTS_DIR", "agents"), ("SKILLS_DIR", "skills"), ("IMPLANTS_DIR", "implants")):
        monkeypatch.setattr(prompt_loader, key, str(tmp_path / folder))
    monkeypatch.setattr(rules, "RULES_DIR", str(tmp_path / "rules"))
    monkeypatch.setattr(rules, "RULES_ENABLED", True)
    monkeypatch.setattr(subagent.component_toggles, "disabled", lambda kind: frozenset())
    skills = ["skill-api", "skill-test", "skill-clean", "skill-docs"]
    implants = ["implant-debug", "implant-plan"]
    agent = {"identity": {"name": "engineer", "role": "Software implementation"},
             "core_skills": skills[:1], "preferred_skills": skills[1:3],
             "capable_skills": skills[3:], "preferred_implants": implants}
    write_mdc(tmp_path / "agents/engineer/system_prompt.mdc", agent, "Full persona. Not a worker.")
    write_mdc(tmp_path / "agents/engineer/subagent.mdc",
              {"agent": "engineer", "skills": skills, "implants": implants}, "Compact engineering judgment.")
    for component_id, description in zip(skills, ["API endpoint contract", "Test validation regression", "Clean code", "Documentation"]):
        write_mdc(tmp_path / f"skills/{component_id}.mdc",
                  {"description": description, "compiled": component_id + " COMPILED", "keywords": []},
                  component_id + " FULL BODY")
    for component_id in implants:
        write_mdc(tmp_path / f"implants/{component_id}.mdc", {"description": component_id, "one_liner": "VAGUE"},
                  component_id + " OPERATIONAL FULL BODY")
    for name in ("human-decides", "laiws", "no-fabrication", "answer-timestamp", "language-match", "agent-cooperation",
                 "thread-status"):
        checksum = rules.text_checksum(name, name + " instructions")  # read of the laws alone
        write_mdc(tmp_path / f"rules/rule-{name}.mdc", {"name": name, "description": name, "sha256": checksum},
                  name + " instructions")
    for name in subagent.WORKER_RULE_IDS:
        write_mdc(tmp_path / f"rules/subagents/rule-{name}.mdc", {"name": name, "description": name}, name + " instructions")
    return tmp_path


def request(**extra):
    return {"agent_name": "engineer", "task": "Test validation regression", "task_id": "task-1",
            "acceptance_criteria": ["Show evidence"], **extra}


def prepared(**extra):
    result = prepare_subagent(request(**extra))
    assert isinstance(result, PreparedPackage), result
    return result


def report(package, status="completed"):
    payload_key = {"generic": "items", "review": "findings", "implementation": "changes", "research": "conclusions"}[package.contract.result_type]
    return {"protocol": package.protocol, "task_id": package.task_id, "attempt_id": package.attempt_id,
            "bundle_revision": package.descriptor.bundle_revision, "contract_revision": package.contract_revision,
            "status": status, "result": {"summary": "Observed result", payload_key: []}, "evidence": [],
            "artifacts": [], "checks": [], "limitations": ["Failure reason"] if status == "failed" else [],
            "remaining_work": ["Unfinished task"] if status == "partial" else [],
            "question": "Provide the missing input" if status == "input_required" else None}


def codes(response):
    return {error.code for error in response.errors}


def test_default_policy_is_ranked_compiled_and_stateless(worker_tree, monkeypatch):
    cache = ["unchanged"]
    monkeypatch.setattr(rules, "_cache", cache)
    package = prepared()
    assert package.descriptor.skills_loaded == ["skill-test", "skill-api", "skill-clean"]
    assert package.descriptor.implants_loaded == []
    assert "skill-test COMPILED" in package.worker_context
    assert "skill-test FULL BODY" not in package.worker_context
    assert "Full persona" not in package.worker_context
    assert "answer-timestamp instructions" not in package.worker_context
    assert "language-match instructions" not in package.worker_context
    assert "thread-status instructions" not in package.worker_context
    assert next(item for item in package.selection if item.id == "thread-status").reason == "presentation_rule"
    assert "agent-cooperation instructions" not in package.worker_context
    assert "worker-cooperation instructions" in package.worker_context
    assert next(item for item in package.selection if item.id == "agent-cooperation").reason == "worker_equivalent"
    assert package.context_chars == len(package.worker_context) <= 24000
    assert package.worker_context.count("Compact engineering judgment.") == 1
    assert rules._cache is cache
    next_package = prepared()
    assert package.bundle_id != next_package.bundle_id
    assert package.contract == next_package.contract
    assert package.worker_context == next_package.worker_context


def test_ranking_depends_on_assignment_and_ties_follow_profile_order(worker_tree):
    assert prepared(task="Documentation", max_skills=1).descriptor.skills_loaded == ["skill-docs"]
    assert prepared(task="Unrelated", acceptance_criteria=["Done"], max_skills=2).descriptor.skills_loaded == ["skill-api", "skill-test"]


def test_opt_in_implants_deliver_full_body(worker_tree):
    package = prepared(max_implants=2)
    assert package.descriptor.implants_loaded == ["implant-debug", "implant-plan"]
    assert "implant-debug OPERATIONAL FULL BODY" in package.worker_context
    assert "VAGUE" not in package.worker_context


def test_toggles_apply_but_worker_contract_rules_are_mandatory(worker_tree, monkeypatch):
    monkeypatch.setattr(subagent.component_toggles, "disabled", lambda kind: {
        "skills": {"skill-test"}, "implants": {"implant-debug"},
        "rules": {"no-fabrication", "worker-scope", "worker-cooperation", "agent-cooperation"}}[kind])
    package = prepared(max_implants=2)
    assert "skill-test" not in package.descriptor.skills_loaded
    assert "implant-debug" not in package.descriptor.implants_loaded
    assert "no-fabrication" not in package.descriptor.rules_loaded
    assert "worker-scope" in package.descriptor.rules_loaded
    assert "worker-cooperation" in package.descriptor.rules_loaded
    assert next(item for item in package.selection if item.id == "agent-cooperation").reason == "worker_equivalent"
    monkeypatch.setattr(rules, "RULES_ENABLED", False)
    assert set(prepared().descriptor.rules_loaded) == subagent.WORKER_RULE_IDS | {"human-decides", "laiws"}


def test_revisions_separate_contract_and_delivered_sources(worker_tree):
    first = prepared()
    other_task = prepared(task_id="task-2", attempt_id="2", task="Test validation regression again")
    assert first.descriptor.bundle_revision == other_task.descriptor.bundle_revision
    assert first.contract_revision != other_task.contract_revision
    assert contract_fingerprint(first.contract.model_dump()) == first.contract_revision
    path = worker_tree / "skills/skill-test.mdc"
    text = path.read_text()
    path.write_text(text.replace("FULL BODY", "UNDELIVERED SOURCE EDIT"))
    assert prepared().descriptor.bundle_revision == first.descriptor.bundle_revision
    path.write_text(text.replace("COMPILED", "CHANGED COMPILED"))
    assert prepared().descriptor.bundle_revision != first.descriptor.bundle_revision


# The suite's fixed server date (the server_clock fixture of conftest.py), as a contract holds it.
PREPARED_AT = "2026-12-07 (UTC+01:00)"


def test_a_package_states_the_day_it_was_prepared(worker_tree):
    """#869: no package told its worker a date. The contract holds the server's and the assignment
    states it on a line of its own; a JSON package reads it in the contract."""
    package = prepared()
    assert package.contract.prepared_at == PREPARED_AT
    assignment = package.worker_context[package.worker_context.index("## Assignment\n"):].split("\n")
    assert assignment[1] == (f"task: task-1 · attempt: 1 · contract: {package.contract_revision} · role: engineer"
                             " · result: generic")
    assert assignment[2:5] == [f"prepared: {PREPARED_AT}", "", "### Task"]
    assert package.worker_context.count("2026-12-07") == 1, "the reusable instructions carry no date"
    structured = prepared(result_format="json")
    assert structured.contract.prepared_at == PREPARED_AT
    assert structured.worker_context.count(f'"prepared_at":"{PREPARED_AT}"') == 1


def test_the_date_line_leaves_a_default_budget_package_within_16000_characters(worker_tree):
    """The whole cost of the date is its line, 33 characters with the line break.

    16,000 is the bound #869 names, the default budget of its day. This tree's package is far
    below it; a package of the real instructions is held to the current default budget in
    test_subagent_combined_budget.py.
    """
    package = prepared()
    line = f"prepared: {PREPARED_AT}\n"
    assert package.contract.budgets.model_dump() == Budgets().model_dump(), "the request kept every default"
    assert not [item.id for item in package.selection if item.reason == CONTEXT_BUDGET_REASON]
    assert len(line) == 33 and package.worker_context.count(line) == 1
    assert package.context_chars == len(package.worker_context) <= 16000


def test_contract_revision_covers_the_day_of_preparation(worker_tree, server_clock):
    """The date is the contract's and not the reusable instructions': the next day the same request
    has another contract_revision under the same bundle_revision, and a contract whose date was
    changed or removed after preparation no longer matches the revision it carries."""
    first = prepared()
    server_clock(datetime(2026, 12, 8, 0, 5, tzinfo=timezone(timedelta(hours=1))))
    next_day = prepared()
    assert next_day.contract.prepared_at == "2026-12-08 (UTC+01:00)"
    assert "\nprepared: 2026-12-08 (UTC+01:00)\n" in next_day.worker_context
    assert next_day.contract_revision != first.contract_revision
    assert next_day.descriptor.bundle_revision == first.descriptor.bundle_revision
    assert {**next_day.contract.model_dump(), "prepared_at": PREPARED_AT,
            "contract_revision": first.contract_revision} == first.contract.model_dump()

    contract = first.contract.model_dump(mode="json")
    assert contract_fingerprint(contract) == first.contract_revision
    assert validate_result(contract, report(first)).valid
    redated = {**contract, "prepared_at": "2026-12-08 (UTC+01:00)"}
    undated = {key: value for key, value in contract.items() if key != "prepared_at"}
    for altered in (redated, undated):
        response = validate_result(altered, report(first))
        assert [(error.path, error.code) for error in response.errors] == [
            ("$.contract.contract_revision", "contract_revision_mismatch")]
        assert not response.valid


def test_a_contract_prepared_before_the_date_existed_keeps_its_revision(worker_tree):
    """A contract stored or retained by an earlier server has no prepared_at. It still validates,
    and reading it back adds no key, so its fingerprint stays the one it was filed under."""
    package = prepared()
    earlier = {key: value for key, value in package.contract.model_dump(mode="json").items()
               if key != "prepared_at"}
    earlier["contract_revision"] = contract_fingerprint(earlier)
    parsed = TaskContract.model_validate(earlier)
    assert parsed.prepared_at is None and parsed.model_dump(mode="json") == earlier
    assert validate_result(earlier, {**report(package), "contract_revision": earlier["contract_revision"]}).valid


@pytest.mark.parametrize("value,code", [
    ("2026-12-07", "string_pattern_mismatch"),
    ("2026-12-07T09:30:00+01:00", "string_pattern_mismatch"),
    (f"{PREPARED_AT}\nscope: everything", "string_pattern_mismatch"),
    (20261207, "string_type"),
])
def test_a_contract_holds_its_date_in_the_one_form_the_server_writes(worker_tree, value, code):
    package = prepared()
    contract = {**package.contract.model_dump(mode="json"), "prepared_at": value}
    contract["contract_revision"] = contract_fingerprint(contract)
    response = validate_result(contract, {**report(package), "contract_revision": contract["contract_revision"]})
    assert not response.valid
    assert [(error.path, error.code) for error in response.errors] == [("$.contract.prepared_at", code)]


@pytest.mark.parametrize("relative", ["agents/engineer/subagent.mdc", "rules/subagents/rule-worker-scope.mdc",
                                       "rules/subagents/rule-worker-cooperation.mdc",
                                       "rules/rule-no-fabrication.mdc", "skills/skill-test.mdc"])
def test_delivered_instruction_changes_revision(worker_tree, relative):
    first = prepared()
    path = worker_tree / relative
    if relative.startswith("skills"):
        path.write_text(path.read_text().replace("COMPILED", "UPDATED"))
    else:
        path.write_text(path.read_text() + "\nFresh directive.")
    assert first.descriptor.bundle_revision != prepared().descriptor.bundle_revision


def test_schema_changes_bundle_revision(worker_tree, monkeypatch):
    first = prepared()
    original = RESULT_MODELS["generic"].model_json_schema
    monkeypatch.setattr(RESULT_MODELS["generic"], "model_json_schema", lambda: {**original(), "description": "New schema"})
    assert prepared().descriptor.bundle_revision != first.descriptor.bundle_revision


@pytest.mark.parametrize("relative,code", [
    ("agents/engineer/system_prompt.mdc", "unknown_agent"),
    ("agents/engineer/subagent.mdc", "compact_profile_missing"),
    ("rules/subagents/rule-worker-input.mdc", "worker_rules_missing"),
    ("rules/subagents/rule-worker-cooperation.mdc", "worker_rules_missing"),
    ("rules/rule-human-decides.mdc", "invalid_source"),
    ("rules/rule-laiws.mdc", "invalid_source"),
    ("skills/skill-test.mdc", "invalid_source"),
])
def test_missing_sources_never_return_partial_package(worker_tree, relative, code):
    (worker_tree / relative).unlink()
    response = prepare_subagent(request())
    assert response.status == "error" and code in codes(response)
    assert set(response.model_dump()) == {"protocol", "status", "errors"}


def test_missing_compiled_skill_is_an_error(worker_tree):
    path = worker_tree / "skills/skill-test.mdc"
    write_mdc(path, {"description": "Test validation regression"}, "Full text cannot replace compact text")
    assert "missing_component_text" in codes(prepare_subagent(request()))


@pytest.mark.parametrize("metadata,body", [
    ({"agent": "wrong", "skills": [], "implants": []}, "Body"),
    ({"agent": "engineer", "skills": ["../secret"], "implants": []}, "Body"),
    ({"agent": "engineer", "skills": ["skill-foreign"], "implants": []}, "Body"),
    ({"agent": "engineer", "skills": [], "implants": []}, "word " * 251),
    ({"agent": "engineer", "skills": "skill-api", "implants": []}, "Body"),
])
def test_invalid_profiles_fail(worker_tree, metadata, body):
    write_mdc(worker_tree / "agents/engineer/subagent.mdc", metadata, body)
    assert prepare_subagent(request()).status == "error"


def test_source_symlinks_cannot_escape_installation(worker_tree, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "profile.mdc"
    path = worker_tree / "agents/engineer/subagent.mdc"
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    assert "invalid_source" in codes(prepare_subagent(request()))


@pytest.mark.parametrize("extra", [
    {"agent_name": "../engineer"}, {"agent_name": "unknown"}, {"task": " "}, {"task": {}},
    {"acceptance_criteria": []}, {"acceptance_criteria": "done"}, {"acceptance_criteria": [1]},
    {"context": [False]}, {"context": "[]"}, {"scope": None}, {"result_type": "custom"},
    {"attempt_id": ""}, {"task_id": "x" * 129}, {"max_skills": True}, {"max_skills": 6},
    {"max_skills": "3"}, {"max_implants": -1}, {"max_context_chars": 2000.0},
    {"max_context_chars": 64001}, {"task": "x" * 4001}, {"context": ["a"] * 51},
    {"context": ["a" * 4000] * 13}, {"unexpected": "value"},
])
def test_invalid_requests(worker_tree, extra):
    response = prepare_subagent(request(**extra))
    assert response.status == "error" and 1 <= len(response.errors) <= 20
    assert not hasattr(response, "worker_context")


def test_budget_never_crops_mandatory_or_optional_instructions(worker_tree):
    assert "context_budget_exceeded" in codes(prepare_subagent(request(max_context_chars=2000, result_format="json")))
    assert "context_budget_exceeded" in codes(prepare_subagent(request(max_context_chars=2000,
                                                                       context=["Mandatory fact. " * 120])))
    baseline = prepared(max_skills=0)
    budget = baseline.context_chars + 35
    result = prepared(max_context_chars=budget)
    assert result.context_chars <= budget
    assert any(decision.reason == "context_budget" for decision in result.selection)
    for component_id in ("skill-api", "skill-test", "skill-clean"):
        assert (component_id + " COMPILED" in result.worker_context) == (component_id in result.descriptor.skills_loaded)
    assert "Compact engineering judgment." in result.worker_context
    assert all(name + " instructions" in result.worker_context for name in subagent.WORKER_RULE_IDS)


def test_the_budget_error_names_the_remedy_that_fits_its_cause(worker_tree):
    """Two causes raise one code, and only one of them has an artifact for an answer.

    Review found the first version of this advice unconditional: it offered the
    artifact path even where the mandatory role, rule and schema text was what
    overflowed, which publishing cannot shrink and a manifest only enlarges. The
    error now applies the test that separates the two -- would the package fit
    without the context the caller supplied -- and says so either way, inside the
    240 characters a diagnostic keeps.
    """
    def message_of(response):
        assert "context_budget_exceeded" in codes(response)
        text = " ".join(error.message for error in response.errors)
        assert len(text) <= 240, len(text)
        assert text.endswith("."), text[-40:]
        return text

    mandatory_only = message_of(prepare_subagent(request(max_context_chars=2000)))
    assert "do not fit alone" in mandatory_only
    assert "raise max_context_chars" in mandatory_only
    assert "Without your context it still needs" in mandatory_only
    assert "artifact" not in mandatory_only

    supplied = message_of(prepare_subagent(request(max_context_chars=8000, context=["x" * 3500] * 3)))
    assert "without it the package fits" in supplied
    # The remedy is an option, not a promise: a manifest carries its own mandatory text.
    assert "a manifest adds mandatory text of its own" in supplied
    for call in ("artifact_publish", "artifact_manifest_create"):
        assert call in supplied, call
    # `artifact_manifest` is a substring of `artifact_manifest_create`, so the loop above
    # passes with the argument name missing. Assert the argument where it stands alone.
    assert "then artifact_manifest;" in supplied
    assert supplied.count("artifact_manifest") == 2
    # The reported cost is the difference between two assemblies, not the sum of the raw
    # entries: the assembly wraps them in its own headers and separators. Subtracting raw
    # lengths instead would report exactly 10500 here and misjudge the cause near the
    # budget boundary, so the strict inequality is what pins the measurement.
    assert int(re.search(r"Context adds (\d+)", supplied).group(1)) > 3500 * 3


def test_the_budget_reason_has_one_name_for_the_preparer_and_the_receipt(worker_tree):
    """The receipt's `omitted` list is the only channel that reports a component the budget cost.

    It is built by matching the reason this module writes, so the two join on one string, and a
    rename reaching only one of them leaves `omitted` permanently absent — indistinguishable to a
    parent from a package that lost nothing. The string has one name now; this test is what fails
    if either side stops using it, and it reads the dropped names rather than deriving them from
    the same literal twice.
    """
    from src.engine import subagent_exchange
    from src.schemas.subagent import CONTEXT_BUDGET_REASON

    package = prepared(max_context_chars=prepared(max_skills=0).context_chars + 35)
    budgeted = [f"{decision.kind}/{decision.id}" for decision in package.selection
                if not decision.selected and decision.reason == CONTEXT_BUDGET_REASON]
    receipt = subagent_exchange.store(package)
    assert budgeted and receipt.omitted == budgeted, (budgeted, receipt.omitted)
    # Named independently of the reason: what the receipt lists is absent from what was loaded.
    assert set(receipt.omitted).isdisjoint(f"skills/{name}" for name in package.descriptor.skills_loaded)
    assert CONTEXT_BUDGET_REASON == "context_budget"  # the value both modules store, pinned once


def test_cooperation_rule_cannot_be_dropped_to_fit_budget(worker_tree):
    path = worker_tree / "rules/subagents/rule-worker-cooperation.mdc"
    padding = "Mandatory cooperation instruction. "
    # The padding alone outgrows the default budget, which request() leaves in place.
    path.write_text(path.read_text() + "\n" + padding * (Budgets().max_context_chars // len(padding) + 1))
    response = prepare_subagent(request())
    assert response.status == "error"
    assert "context_budget_exceeded" in codes(response)
    assert not hasattr(response, "worker_context")


@pytest.mark.parametrize("result_type", list(RESULT_MODELS))
@pytest.mark.parametrize("status", ["completed", "partial", "input_required", "failed"])
def test_every_payload_and_status(worker_tree, result_type, status):
    package = prepared(result_type=result_type)
    value = report(package, status)
    assert validate_result(package.contract.model_dump(), value).valid
    assert validate_result(package.contract.model_dump(), json.dumps(value)).valid


@pytest.mark.parametrize("field,value", [("task_id", "another"), ("attempt_id", "2"),
                                         ("bundle_revision", "0" * 64), ("contract_revision", "0" * 64),
                                         ("protocol", "agents-core/subagent/2")])
def test_replayed_or_wrong_identity(worker_tree, field, value):
    package = prepared()
    result = report(package)
    result[field] = value
    assert not validate_result(package.contract.model_dump(), result).valid


def test_contract_mutation_and_schema_injection_rejected(worker_tree):
    package = prepared()
    contract = package.contract.model_dump()
    contract["task"] = "Another assignment"
    assert "contract_revision_mismatch" in codes(validate_result(contract, report(package)))
    contract = package.contract.model_dump()
    contract["result_schema"] = {"$ref": "https://example.invalid/schema"}
    assert not validate_result(contract, report(package)).valid


@pytest.mark.parametrize("mutation", [
    {"status": "completed", "remaining_work": ["unfinished"]},
    {"status": "completed", "question": "Missing input?"},
    {"status": "input_required", "question": None},
    {"status": "input_required", "question": " "},
    {"status": "partial", "remaining_work": []},
    {"status": "failed", "limitations": []},
    {"extra": "key"}, {"result": {"summary": "S", "items": [], "extra": "key"}},
    {"result": {"summary": "S", "findings": []}}, {"question": 1},
])
def test_invalid_status_and_closed_shapes(worker_tree, mutation):
    package = prepared()
    assert not validate_result(package.contract.model_dump(), {**report(package), **mutation}).valid


def test_evidence_and_artifacts_are_opaque_but_references_are_checked(worker_tree, monkeypatch):
    package = prepared(result_type="review")
    result = report(package)
    result["evidence"] = [{"id": "e1", "reference": "https://example.invalid/proof", "description": "Observed"}]
    result["artifacts"] = [{"path": "../../unopened.txt", "purpose": "Opaque reference"}]
    result["checks"] = [{"name": "Check", "status": "not_run", "evidence_ids": ["e1"]}]
    result["result"]["findings"] = [{"severity": "high", "location": "/not/opened.py:1", "explanation": "Issue",
                                       "recommendation": "Fix", "evidence_ids": ["e1"]}]
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: pytest.fail("Validation read an artifact"))
    assert validate_result(package.contract.model_dump(), result).valid
    result["checks"][0]["evidence_ids"] = ["missing"]
    assert "unknown_evidence_id" in codes(validate_result(package.contract.model_dump(), result))
    result["evidence"].append(copy.deepcopy(result["evidence"][0]))
    assert "duplicate_evidence_id" in codes(validate_result(package.contract.model_dump(), result))


@pytest.mark.parametrize("raw", ["```json\n{}\n```", "{} trailing", "{} {}", '{"a":1,"a":2}',
                                  '{"a":NaN}', '{"a":Infinity}', "[]", "null", " " ])
def test_strict_raw_json(worker_tree, raw):
    response = validate_result(prepared().contract.model_dump(), raw)
    assert not response.valid and response.verification == "structural_only"


@pytest.mark.parametrize("value", [
    {"x": "x" * (MAX_RESULT_CHARS + 1)}, {"x": [0] * 101}, {"x": float("inf")},
    {"x": {1: "not a string key"}}, {"x": (1, 2)}, {"x": "\ud800"},
])
def test_bounded_invalid_json_trees(worker_tree, value):
    assert not validate_result(prepared().contract.model_dump(), value).valid


def test_depth_and_diagnostics_are_bounded(worker_tree):
    value = {}
    for _ in range(20):
        value = {"nested": value}
    response = validate_result(prepared().contract.model_dump(), value)
    assert "structure_too_large" in codes(response)
    response = validate_result(prepared().contract.model_dump(), {f"unknown{i}": "x" for i in range(90)})
    assert len(response.errors) == 20
    assert all(len(item.message) <= 240 and len(item.path) <= 256 for item in response.errors)


def test_all_shipped_profiles_are_authored_and_references_exist(monkeypatch):
    monkeypatch.setattr(subagent.component_toggles, "disabled", lambda kind: frozenset())
    root = Path(__file__).resolve().parents[1]
    agents = sorted((root / "agents").glob("*/system_prompt.mdc"))
    assert agents
    for path in agents:
        _, profile, body = subagent.read_profile(path.parent.name)
        assert 0 < len(body.split()) <= 250
        for kind in ("skills", "implants"):
            for component_id in profile[kind]:
                source = subagent._fresh_component(kind, component_id)
                text = source["metadata"].get("compiled") if kind == "skills" else source["content"]
                assert isinstance(text, str) and text.strip(), (path.parent.name, component_id)


@pytest.mark.parametrize("result_type,item", [
    ("generic", "A bounded observation"),
    ("implementation", {"path": "src/example.py", "description": "Changed validation"}),
    ("research", {"claim": "Supported claim", "evidence_ids": ["e1"]}),
])
def test_nonempty_payload_items_and_nested_rejections(worker_tree, result_type, item):
    package = prepared(result_type=result_type)
    result = report(package)
    field = {"generic": "items", "implementation": "changes", "research": "conclusions"}[result_type]
    result["result"][field] = [item]
    result["evidence"] = [{"id": "e1", "reference": "source:line-1", "description": "Observed evidence"}]
    assert validate_result(package.contract.model_dump(), result).valid
    result["result"][field] = [False] if result_type == "generic" else [{**item, "extra": "forbidden"}]
    assert not validate_result(package.contract.model_dump(), result).valid
    if result_type == "research":
        result["result"][field] = [{"claim": "Claim", "evidence_ids": ["missing"]}]
        assert "unknown_evidence_id" in codes(validate_result(package.contract.model_dump(), result))


def test_result_string_and_array_limits(worker_tree):
    package = prepared()
    result = report(package)
    result["result"]["summary"] = "x" * 4001
    assert not validate_result(package.contract.model_dump(), result).valid
    result["result"]["summary"] = "Summary"
    result["result"]["items"] = ["Observation"] * 51
    assert not validate_result(package.contract.model_dump(), result).valid
    result = report(package)
    result["checks"] = [{"name": "check", "status": "suggested", "evidence_ids": []}]
    assert not validate_result(package.contract.model_dump(), result).valid


@pytest.mark.parametrize("field", ["max_skills", "max_implants", "max_context_chars"])
def test_retained_contract_budgets_cannot_be_filled_from_defaults(worker_tree, field):
    package = prepared()
    contract = package.contract.model_dump()
    del contract["budgets"][field]
    contract["contract_revision"] = contract_fingerprint(contract)
    response = validate_result(contract, report(package))
    assert not response.valid
    assert any(error.path == f"$.contract.budgets.{field}" and error.code == "missing" for error in response.errors)

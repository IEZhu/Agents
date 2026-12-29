"""The compact worker exchange: text format, file delivery and validation by reference."""
import json
import os
import stat
import time
from pathlib import Path

import pytest

import src.server as server
from src.engine import subagent_exchange, subagent_ledger
from src.engine.subagent import prepare_subagent
from src.engine.subagent_text import CONTRACT_PREFIX_CHARS, LIST_SECTIONS, PAYLOAD_KEYS
from src.engine.subagent_validation import contract_fingerprint, validate_result
from src.schemas.subagent import MAX_ERRORS, PreparedPackage, ValidationResponse
from tests.test_subagent import codes, prepared, request, worker_tree  # noqa: F401

PAYLOADS = {
    "generic": "## items\n- First item\n- Second item\n  continued",
    "research": "## conclusions\n- The cache is cold.[^e1]\n- Restart helps.[^e1][^e2]",
    "review": "## findings\n- high src/app.py:12 — The token is logged.[^e1]\n  fix: Drop it from the message.",
    "implementation": "## changes\n- src/app.py — Removed the token from the log line",
}


def text_result(package, kind=None, status="completed", payload=None, extra=""):
    kind = kind or package.contract.result_type
    sections = [f"task: {package.task_id}", f"attempt: {package.attempt_id}",
                f"contract: {package.contract_revision[:CONTRACT_PREFIX_CHARS]}", f"status: {status}"]
    if status == "input_required":
        sections.append("question: Which branch?")
    sections += ["", "## summary", "Checked the log path.", "", payload or PAYLOADS[kind], "",
                 "## checks", "- passed: Read the code.[^e1]", "- not_run: Live run.", "",
                 "## evidence", "[^e1]: src/app.py:12 — logger.info prints the header",
                 "[^e2]: pytest tests/test_app.py -q — 12 passed"]
    if status == "partial":
        sections += ["", "## remaining_work", "- Fix the second logger"]
    if status == "failed":
        sections += ["", "## limitations", "- The file could not be read"]
    return "\n".join(sections) + extra


async def call(name, arguments):
    content, structured = await server.mcp.call_tool(name, arguments)
    assert json.loads(content[0].text) == structured
    return structured


@pytest.mark.parametrize("kind", list(PAYLOAD_KEYS))
@pytest.mark.parametrize("status", ["completed", "partial", "input_required", "failed"])
def test_text_results_validate_for_every_payload_and_status(worker_tree, kind, status):
    package = prepared(result_type=kind)
    response = validate_result(package.contract.model_dump(mode="json"), text_result(package, status=status))
    assert response.valid, response.errors
    assert len(response.result_sha256) == 64


def test_text_result_maps_to_the_closed_model(worker_tree):
    from src.engine.subagent_text import parse_result

    package = prepared(result_type="review")
    value, errors, sources = parse_result(text_result(package), package.contract)
    assert errors == []
    assert sources["$.result.result.findings"] == [
        "high src/app.py:12 — The token is logged.[^e1]\nfix: Drop it from the message."]
    assert sources["$.result.evidence"][1] == "[^e2]: pytest tests/test_app.py -q — 12 passed"
    assert value["contract_revision"] == package.contract_revision
    assert value["bundle_revision"] == package.descriptor.bundle_revision
    assert value["result"]["findings"] == [{
        "severity": "high", "location": "src/app.py:12", "explanation": "The token is logged.",
        "recommendation": "Drop it from the message.", "evidence_ids": ["e1"]}]
    assert value["checks"][1] == {"name": "Live run.", "status": "not_run", "evidence_ids": []}
    assert value["evidence"][1]["reference"] == "pytest tests/test_app.py -q"
    assert value["question"] is None


def test_text_package_carries_no_json_contract_or_schema(worker_tree):
    package = prepared()
    assert package.contract.result_format == "text"
    assert "## Assignment\n" in package.worker_context and "## Result format" in package.worker_context
    assert "## Assignment contract" not in package.worker_context
    assert "JSON Schema" not in package.worker_context
    assert package.contract_revision[:CONTRACT_PREFIX_CHARS] in package.worker_context
    assert package.contract_revision in package.worker_context
    legacy = prepared(result_format="json")
    assert "result_format" not in legacy.contract.model_dump(mode="json")
    assert contract_fingerprint(legacy.contract.model_dump(mode="json")) == legacy.contract_revision
    assert package.context_chars < legacy.context_chars


def test_text_package_states_the_full_contract_revision_and_the_self_check(worker_tree):
    package = prepared()
    revision = package.contract_revision
    assert f"contract: {revision} ·" in package.worker_context
    assert f'validate_subagent_result(contract_revision="{revision}"' in package.worker_context


@pytest.mark.parametrize("mutate,code", [
    (lambda text: text.replace("## checks", "## notes"), "unknown_section"),
    (lambda text: text.replace("task: task-1\n", ""), "header_required"),
    (lambda text: text.replace("status: completed", "status: completed\nstatus: failed"), "duplicate_header"),
    (lambda text: "Preamble\n" + text, "invalid_header"),
    (lambda text: text.replace("[^e1]: src/app.py:12 — logger", "[^e1]: src/app.py:12 logger"), "separator_required"),
    (lambda text: text.replace("- high src", "- severe src"), "invalid_severity"),
    (lambda text: text.replace("- passed: Read", "- done: Read"), "invalid_check"),
    (lambda text: text.replace("logged.[^e1]", "logged.[^e9]"), "unknown_evidence_id"),
    (lambda text: text.replace("  fix: Drop it from the message.", ""), "recommendation_required"),
    (lambda text: text.replace("## checks\n", "## checks\nstray line\n"), "invalid_item"),
    (lambda text: text + "\nstray line", "invalid_evidence"),
])
def test_text_format_errors_name_the_problem(worker_tree, mutate, code):
    package = prepared(result_type="review")
    response = validate_result(package.contract.model_dump(mode="json"), mutate(text_result(package)))
    assert not response.valid and code in codes(response), response.errors


def test_one_validation_reports_every_malformed_line_and_the_schema(worker_tree):
    """Three evidence lines without the separator and a too-long summary, in one round."""
    package = prepared(result_type="implementation")
    text = text_result(package).replace(
        "[^e1]: src/app.py:12 — logger.info prints the header\n"
        "[^e2]: pytest tests/test_app.py -q — 12 passed",
        "[^e1]: src/app.py:12 logger.info prints the header\n"
        "[^e2]: pytest tests/test_app.py -q 12 passed\n"
        "[^e3]: src/schemas.py:7 the third line").replace("Checked the log path.", "x" * 4001)
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.evidence[0]", "separator_required"),
        ("$.result.evidence[1]", "separator_required"),
        ("$.result.evidence[2]", "separator_required"),
        ("$.result.result.summary", "string_too_long")], response.errors
    assert len(response.result_sha256) == 64


def test_a_malformed_item_and_a_malformed_evidence_line_arrive_together(worker_tree):
    """The round that fixed changes[2] only to fail again on evidence[1] (#526)."""
    package = prepared(result_type="implementation")
    payload = ("## changes\n- src/a.py — First change\n- src/b.py — Second change\n"
               "- the directory that holds the environments")
    text = text_result(package, payload=payload).replace(
        "[^e2]: pytest tests/test_app.py -q — 12 passed",
        "[^e2]: src/environments.py:136-146 (managed), 301-311 (complete)")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid
    assert {(error.path, error.code) for error in response.errors} == {
        ("$.result.result.changes[2]", "separator_required"),
        ("$.result.evidence[1]", "separator_required")}, response.errors


def test_a_continuation_of_a_reported_line_is_not_a_second_problem(worker_tree):
    """The indented rest of a line already reported belongs to that one diagnostic."""
    package = prepared(result_type="review")
    evidence = text_result(package).replace(
        "[^e1]: src/app.py:12 — logger.info prints the header",
        "[^e1]: src/app.py:12 logger.info prints the header\n  and again in the body")
    response = validate_result(package.contract.model_dump(mode="json"), evidence)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.evidence[0]", "separator_required")], response.errors

    item = text_result(package).replace("## checks\n", "## checks\nstray line\n  its continuation\n")
    response = validate_result(package.contract.model_dump(mode="json"), item)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.checks[0]", "invalid_item")], response.errors


def test_the_combined_diagnostics_stay_within_the_error_cap(worker_tree):
    package = prepared(result_type="implementation")
    broken = "\n".join(f"[^e{index}]: src/app.py:{index} line {index}" for index in range(30))
    text = text_result(package).replace("[^e1]: src/app.py:12 — logger.info prints the header", broken)
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid and len(response.errors) == MAX_ERRORS, response.errors
    assert response.truncated is not None and response.truncated.produced == 30
    assert len(response.result_sha256) == 64


def over_cap_result(package, lines=25, status="bogus"):
    """The shape measured in #589: more malformed evidence lines than the cap, a status the
    envelope does not allow and a summary over its 4,000 characters."""
    broken = "\n".join(f"[^e{index}]: src/app.py:{index} line {index}" for index in range(lines))
    text = text_result(package, status=status).replace(
        "[^e1]: src/app.py:12 — logger.info prints the header\n"
        "[^e2]: pytest tests/test_app.py -q — 12 passed", broken)
    return text.replace("Checked the log path.", "x" * 4100)


def test_the_response_says_how_many_diagnostics_the_cap_dropped(worker_tree):
    """Nothing distinguished 'these are all the problems' from 'these are the first twenty' (#589)."""
    package = prepared(result_type="implementation")
    contract = package.contract.model_dump(mode="json")
    response = validate_result(contract, over_cap_result(package))
    assert len(response.errors) == MAX_ERRORS, response.errors
    assert response.truncated is not None and response.truncated.produced == 27

    just_under = validate_result(contract, over_cap_result(package, lines=1))
    assert len(just_under.errors) == 3 and just_under.truncated is None, just_under.errors
    one = text_result(package).replace("[^e1]: src/app.py:12 — logger", "[^e1]: src/app.py:12 logger")
    reported = validate_result(contract, one).model_dump(mode="json")
    assert len(reported["errors"]) == 1 and "truncated" not in reported, reported
    assert "truncated" not in validate_result(contract, text_result(package)).model_dump(mode="json")


def test_an_identity_and_a_status_diagnostic_survive_the_cap(worker_tree):
    """The two diagnostics that decide the parent's next action used to be the ones dropped (#589)."""
    package = prepared(result_type="implementation")
    text = over_cap_result(package).replace(f"attempt: {package.attempt_id}", "attempt: attempt-9")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors[:2]] == [
        ("$.result.attempt_id", "identity_mismatch"),
        ("$.result.status", "literal_error")], response.errors
    assert {error.code for error in response.errors[2:]} == {"separator_required"}
    assert len(response.errors) == MAX_ERRORS and response.truncated.produced == 28


def test_schema_errors_alone_over_the_cap_are_counted(worker_tree):
    """The schema collector is the one the #589 case ran through: 25 schema errors, no text error.

    With the cap back on that collector the response holds 20 of them and no marker, which is
    the symptom the issue reports.
    """
    package = prepared()
    ids = "\n".join(f"[^e{index} bad]: src/app.py:{index} — Identifier with a space"
                     for index in range(25))
    text = text_result(package).replace(
        "[^e1]: src/app.py:12 — logger.info prints the header", ids)
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid
    assert {error.code for error in response.errors} == {"string_pattern_mismatch"}, response.errors
    assert len(response.errors) == MAX_ERRORS and response.truncated.produced == 25


def test_json_evidence_rejects_over_the_cap_are_counted(worker_tree):
    """The reject collector of the JSON route counts too; nothing else reaches it."""
    from tests.test_subagent import report

    package = prepared(result_type="research")
    value = report(package)
    value["result"]["conclusions"] = [{"claim": f"Claim {index}", "evidence_ids": [f"missing{index}"]}
                                      for index in range(25)]
    response = validate_result(package.contract.model_dump(mode="json"), value)
    assert not response.valid
    assert {error.code for error in response.errors} == {"unknown_evidence_id"}, response.errors
    assert len(response.errors) == MAX_ERRORS and response.truncated.produced == 25


def test_the_marker_claims_no_more_than_the_stage_that_produced_the_errors(worker_tree):
    """Validation returns at the first failing stage, so no marker cannot mean 'nothing else'.

    One result, two problems in different stages: a broken separator in the first finding and an
    unknown evidence reference in the second. Round one answers `separator_required` alone and
    carries no marker, because the evidence stage never ran; round two, with only the separator
    repaired, answers `unknown_evidence_id`. A parent that read the absent marker as "errors
    holds every problem the validation found" spends a worker round learning otherwise, which is
    what the shipped description used to promise (#589).
    """
    package = prepared(result_type="review")
    contract = package.contract.model_dump(mode="json")
    both = text_result(package, payload=("## findings\n"
                                         "- high src/app.py:12 The token is logged.[^e1]\n"
                                         "  fix: Drop it from the message.\n"
                                         "- low src/app.py:40 — The guard is fine.[^e9]\n"
                                         "  fix: Keep the guard."))
    first = validate_result(contract, both)
    assert [(error.path, error.code) for error in first.errors] == [
        ("$.result.result.findings[0]", "separator_required")], first.errors
    assert first.truncated is None, "nothing was capped: the stage produced one diagnostic"

    second = validate_result(contract, both.replace("src/app.py:12 The token", "src/app.py:12 — The token"))
    assert [(error.path, error.code) for error in second.errors] == [
        ("$.result.result.findings[1].evidence_ids", "unknown_evidence_id")], second.errors

    shipped = ValidationResponse.model_json_schema()["$defs"]["Truncation"]["description"]
    assert "every problem that stage found" in shipped, shipped
    assert "is everything the validation found" not in shipped, shipped
    assert "a later stage may still report its own" in shipped, shipped


@pytest.mark.asyncio
async def test_produced_counts_diagnostics_and_not_distinct_problems(worker_tree):
    """One habit repeated down a list is one problem and many diagnostics.

    A hundred findings that each omit the same five fields produce 500 diagnostics, not 100 and
    not 5. A parent reading `produced` as the problems the response does not list reads a result
    that needs one correction as unsalvageable, so both shipped texts say what the number counts.
    """
    from tests.test_subagent import report

    package = prepared(result_type="review")
    value = report(package)
    value["result"]["findings"] = [{} for _ in range(100)]
    response = validate_result(package.contract.model_dump(mode="json"), value)
    assert codes(response) == {"missing"}, response.errors
    assert len(response.errors) == MAX_ERRORS and response.truncated.produced == 500

    assert "not distinct problems" in ValidationResponse.model_json_schema()["$defs"]["Truncation"]["description"]
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    described = " ".join(tools["validate_subagent_result"].description.split())
    assert "diagnostics that stage produced, not distinct problems" in described, described
    assert "counting what the cap dropped" not in described, described
    assert "Reports the first stage that failed" in described, described


def test_a_finding_may_cite_the_same_evidence_twice(worker_tree):
    """A repeated [^id] in one item is one reference; JSON results keep their own check."""
    from src.engine.subagent_text import parse_result

    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high src/app.py:12 — The token is logged.[^e1]\n"
                                        "  fix: Drop it from the message.[^e1]")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert response.valid, response.errors
    value, errors, _ = parse_result(text, package.contract)
    assert errors == [] and value["result"]["findings"][0]["evidence_ids"] == ["e1"]


def test_the_separator_diagnostic_names_the_offending_line(worker_tree):
    """A path into the parsed model does not say which line to correct; the line does (#526)."""
    package = prepared(result_type="review")
    text = text_result(package).replace("[^e1]: src/app.py:12 — logger", "[^e1]: src/app.py:12 logger")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    error = next(error for error in response.errors if error.code == "separator_required")
    assert error.path == "$.result.evidence[0]"
    assert "'[^id]: reference — description'" in error.message
    assert error.message.endswith("Line: [^e1]: src/app.py:12 logger.info prints the header")
    assert len(error.message) <= 240, error.message


def test_a_finding_without_the_separator_names_its_own_line(worker_tree):
    """One of the two line shapes that discarded six of eight worker runs of #526."""
    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high src/app.py:12 The token is logged.[^e1]\n"
                                        "  fix: Drop it from the message.")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.findings[0]", "separator_required")], response.errors
    message = response.errors[0].message
    assert "'<severity> <location> — <explanation>'" in message
    assert "Line: high src/app.py:12 The token is logged.[^e1] fix: Drop it from the message." in message


@pytest.mark.parametrize("fix", ["\n  fix:", "\n  fix: [^e1]", ""])
def test_an_empty_or_missing_fix_line_is_rejected_by_its_own_name(worker_tree, fix):
    """The other one: pydantic called it `string_too_short` on `.recommendation` (#526)."""
    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high src/app.py:12 — The token is logged.[^e1]" + fix)
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.findings[0]", "recommendation_required")], response.errors
    message = response.errors[0].message
    assert "'fix:' line with a recommendation" in message
    assert "Line: high src/app.py:12 — The token is logged.[^e1]" in message


def test_a_schema_error_names_and_shortens_the_line_that_holds_it(worker_tree):
    """A size error on one item also says which line it is, bounded for the 240-char field."""
    package = prepared(result_type="implementation")
    text = text_result(package, payload="## changes\n- src/c.py — " + "verbose " * 600)
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.changes[0].description", "string_too_long")], response.errors
    message = response.errors[0].message
    assert " Line: src/c.py — verbose verbose" in message
    assert message.endswith("\u2026") and len(message) <= 240, message


def _labelled_examples(rendered):
    """The ``right``/``wrong`` examples of a rendered result format, with their continuations."""
    from src.engine.subagent_text import EXAMPLE_LABEL

    lines, examples = rendered.splitlines(), []
    for index, line in enumerate(lines):
        label = EXAMPLE_LABEL.fullmatch(line)
        if not label:
            continue
        outcome, why, item = label.groups()
        for continuation in lines[index + 1:]:
            if EXAMPLE_LABEL.fullmatch(continuation) or not continuation.startswith("     "):
                break
            item += "\n" + continuation.strip()
        examples.append((outcome, why, item))
    return examples


def test_every_labelled_example_in_the_result_format_behaves_as_labelled(worker_tree):
    """The rendered rule's claims are executed, so its prose cannot drift from the parser.

    Three rounds of #595 each corrected one hand-written statement of the separator rule and
    left another contradicting `_split`, while the only test touching that statement asserted
    it as a string and so passed either way (#596).
    """
    from src.engine.subagent_text import (SEPARATORS, TextFormatError, _finding, _split,
                                           render_result_format)

    rendered = render_result_format(prepared(result_type="review").contract.model_dump(mode="json"))
    examples = _labelled_examples(rendered)
    parts = [item for item in examples if not item[2].startswith("- ")]
    findings = [item for item in examples if item[2].startswith("- ")]
    assert len(parts) >= 6 and len(findings) == 2, examples
    for group in (parts, findings):
        assert {outcome for outcome, _, _ in group} == {"right", "wrong"}, group

    for outcome, why, item in parts:
        if outcome == "right":
            location, explanation = _split(item, "$.x", "shape")
            assert location and explanation, why
        else:
            with pytest.raises(TextFormatError):
                _split(item, "$.x", "shape")
    for outcome, why, item in findings:
        if outcome == "right":
            assert _finding(item[2:], "$.x")["recommendation"], why
        else:
            with pytest.raises(TextFormatError):
                _finding(item[2:], "$.x")

    # Generation puts an example beside every spelling, so a new one arrives already executed.
    assert len(parts) == 3 + 3 * len([s for s in SEPARATORS if not s.write_it]), parts


def test_the_spelling_to_write_wins_over_the_tolerated_one(worker_tree):
    """``SEPARATORS`` is a precedence, so reordering it has to fail a test, not just a review.

    Generation cannot establish this: it would put an example beside either order (#596).
    """
    from src.engine.subagent_text import SEPARATORS, WRITE_SEPARATOR, _split

    for separator in (s for s in SEPARATORS if not s.write_it):
        line = f"a{WRITE_SEPARATOR.spelling}b{separator.spelling}c"
        assert _split(line, "$.x", "shape") == ("a", f"b{separator.spelling}c".strip()), line


def test_moving_the_written_spelling_moves_every_line_that_writes_it(worker_tree):
    """A literal in a template reads exactly like a derived one until the source moves (#596).

    Asserting that a template holds WRITE_SEPARATOR.spelling is the assertion this pull
    request's own history warns about: it passes while the template states the spelling
    itself. So move the source and require the rendered text to follow. Every line whose
    separator stands in its own text has to; the examples that carry an em dash inside a
    code span are about that em dash and keep it, which is why the test asks where the
    separator sits rather than listing exceptions.
    """
    import re

    from src.engine import subagent_text
    from src.engine.subagent_text import (SEPARATORS, WRITE_SEPARATOR, Separator,
                                           _outside_code_spans, render_result_format)

    contracts = {result_type: prepared(result_type=result_type).contract.model_dump(mode="json")
                 for result_type in PAYLOAD_KEYS}
    before = {result_type: render_result_format(contract)
              for result_type, contract in contracts.items()}

    # A template can fail in two ways that no single check catches. Dropping the separator
    # is the #526 trap itself, and only naming the shapes finds that; stating the spelling
    # as a literal reads exactly like a derived one, and only moving the source finds that.
    spelling = WRITE_SEPARATOR.spelling
    payload_shapes = {"review": [f"<location>{spelling}<explanation>"],
                      "implementation": [f"- <path>{spelling}<what changed>"]}
    for result_type, text in before.items():
        for shape in payload_shapes.get(result_type, []) + [
                f"[^e1]: <command, path:line or URL>{spelling}<what it showed>",
                f"- <path or artifact:// reference>{spelling}<purpose>"]:
            assert shape in text, (result_type, shape)

    moved = Separator(" => ", re.compile(r"\s+=>\s+"), write_it=True, note="a fat arrow")
    kept = tuple(separator for separator in SEPARATORS if not separator.write_it)
    subagent_text.SEPARATORS, subagent_text.WRITE_SEPARATOR = (moved, *kept), moved
    try:
        for result_type, contract in contracts.items():
            after = render_result_format(contract)
            # Nothing in the package still tells a worker to write the spelling that moved.
            assert [line for line in after.splitlines()
                    if spelling in _outside_code_spans(line)] == [], result_type
            assert moved.spelling in _outside_code_spans(after), result_type
    finally:
        subagent_text.SEPARATORS, subagent_text.WRITE_SEPARATOR = SEPARATORS, WRITE_SEPARATOR


def test_the_result_format_names_the_separator_source_and_omits_the_fix_rule(worker_tree):
    from src.engine.subagent_text import SEPARATORS, WRITE_SEPARATOR, render_result_format

    rendered = render_result_format(prepared(result_type="review").contract.model_dump(mode="json"))
    assert f"write exactly that: {WRITE_SEPARATOR.note}" in rendered
    assert all(f"'{separator.spelling}'" in rendered for separator in SEPARATORS)

    other = render_result_format(prepared(result_type="research").contract.model_dump(mode="json"))
    assert "### The separator" in other and "### The fix: line" not in other


def test_the_result_format_shows_several_locations_and_a_pre_reply_check(worker_tree):
    from src.engine.subagent_text import render_result_format

    package = prepared(result_type="implementation")
    rendered = render_result_format(package.contract.model_dump(mode="json"))
    assert "[^e2]: src/a.py:10-20, src/b.py:30 — <what both showed>" in rendered
    from src.engine.subagent_text import WRITE_SEPARATOR

    assert (f"Before replying, check every '{WRITE_SEPARATOR.spelling}' the form shows "
            "and the 4000-character limit.") in rendered
    assert rendered in package.worker_context


@pytest.mark.parametrize("section,prefix", [("evidence", "$.result.evidence"),
                                            ("changes", "$.result.result.changes"),
                                            ("checks", "$.result.checks")])
def test_a_schema_error_after_a_skipped_entry_keeps_the_source_position(worker_tree, section, prefix):
    """The over-long entry is the third line, not the second one the shortened list holds."""
    package = prepared(result_type="implementation")
    long_text = "x" * 4001
    if section == "evidence":
        text = text_result(package).replace(
            "[^e1]: src/app.py:12 — logger.info prints the header\n"
            "[^e2]: pytest tests/test_app.py -q — 12 passed",
            "[^e1]: src/app.py:12 logger.info prints the header\n"
            "[^e2]: pytest tests/test_app.py -q — 12 passed\n"
            f"[^e3]: src/schemas.py:7 — {long_text}")
    elif section == "changes":
        text = text_result(package, payload="## changes\n- the directory that holds the environments\n"
                                            "- src/b.py — Second change\n"
                                            f"- src/c.py — {long_text}")
    else:
        text = text_result(package).replace(
            "- passed: Read the code.[^e1]\n- not_run: Live run.",
            "- done: Read the code.[^e1]\n- not_run: Live run.\n"
            f"- passed: {long_text}")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    first = "invalid_check" if section == "checks" else "separator_required"
    field = "name" if section == "checks" else "description"
    assert [(error.path, error.code) for error in response.errors] == [
        (f"{prefix}[0]", first),
        (f"{prefix}[2].{field}", "string_too_long")], response.errors
    assert all(" Line: " in error.message for error in response.errors), response.errors


def test_a_finding_rejected_for_its_fix_line_keeps_the_later_positions(worker_tree):
    """The over-long finding is the third line, not the second the shortened list holds."""
    package = prepared(result_type="review")
    text = text_result(package, payload=(
        "## findings\n- high src/app.py:12 — First finding.[^e1]\n  fix:\n"
        "- low src/app.py:14 — Second finding.[^e1]\n  fix: Keep it.\n"
        "- info src/app.py:16 — " + "x" * 4001 + "\n  fix: Keep it."))
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.findings[0]", "recommendation_required"),
        ("$.result.result.findings[2].explanation", "string_too_long")], response.errors
    assert all(" Line: " in error.message for error in response.errors), response.errors


def test_a_repeated_citation_in_a_check_or_a_conclusion_counts_once(worker_tree):
    from src.engine.subagent_text import parse_result

    package = prepared(result_type="research")
    text = text_result(package, payload="## conclusions\n- The cache is cold.[^e1][^e1]").replace(
        "- passed: Read the code.[^e1]", "- passed: Read the code.[^e1][^e1]")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert response.valid, response.errors
    value, errors, _ = parse_result(text, package.contract)
    assert errors == []
    assert value["result"]["conclusions"][0]["evidence_ids"] == ["e1"]
    assert value["checks"][0]["evidence_ids"] == ["e1"]


def test_a_json_result_still_rejects_a_repeated_citation(worker_tree):
    from src.engine.subagent_text import parse_result

    package = prepared()
    value, errors, _ = parse_result(text_result(package), package.contract)
    assert errors == []
    value["checks"][0]["evidence_ids"] = ["e1", "e1"]
    response = validate_result(package.contract.model_dump(mode="json"), value)
    assert not response.valid and "duplicate_evidence_reference" in codes(response), response.errors


def test_an_identity_problem_arrives_with_the_format_errors(worker_tree):
    """A wrong header reads only the header, so it does not wait for the next round."""
    package = prepared()
    text = text_result(package).replace(f"task: {package.task_id}", "task: another-task").replace(
        "[^e1]: src/app.py:12 — logger", "[^e1]: src/app.py:12 logger")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid
    assert codes(response) >= {"identity_mismatch", "separator_required"}, response.errors


def test_a_structural_limit_arrives_with_the_format_errors(worker_tree):
    package = prepared(result_type="implementation")
    bullets = "\n".join(f"- src/app{index}.py — Change {index}" for index in range(101))
    text = text_result(package, payload=f"## changes\n{bullets}\n- the directory of environments")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid
    assert codes(response) >= {"array_too_large", "separator_required"}, response.errors


def test_the_array_diagnostic_names_the_list_path_and_its_length(worker_tree):
    """The list is named in the message, and the diagnostic's own path stays the envelope.

    Where the list path goes decides whether the prefix is applied twice. `bounded_object`
    reports the offending list in the message and leaves `ContractError.path` at `$`, so
    `diagnostics(error, "$.result")` names `$.result` once. A review read this change as having
    rooted `path` at the list itself and asked for the prefixing to be undone; rooting it there
    is what would produce `$.result.result.changes`, which is why the path is asserted here too.
    """
    package = prepared(result_type="implementation")
    bullets = "\n".join(f"- src/app{index}.py — Change {index}" for index in range(101))
    response = validate_result(package.contract.model_dump(mode="json"),
                               text_result(package, payload=f"## changes\n{bullets}"))
    oversized = [error for error in response.errors if error.code == "array_too_large"]
    assert len(oversized) == 1, response.errors
    assert "$.result.changes has 101" in oversized[0].message, response.errors
    assert oversized[0].path == "$.result", "the diagnostic's path is the envelope, named once"


def test_a_length_diagnostic_names_the_allowed_and_the_actual_length(worker_tree):
    """A text over its limit says by how much, in the text and in the JSON form (#640).

    Pydantic's own message names only the allowed length, so a worker whose summary was too
    long had to guess how much to cut, and each guess cost a correction round. The text is
    never quoted back: only its length reaches the diagnostic.
    """
    from tests.test_subagent import report

    package = prepared()
    contract = package.contract.model_dump(mode="json")
    as_text = text_result(package).replace("Checked the log path.", "x" * 4500)
    as_json = report(package)
    as_json["result"]["summary"] = "x" * 4500
    for result in (as_text, as_json):
        response = validate_result(contract, result)
        [error] = [error for error in response.errors if error.code == "string_too_long"]
        assert error.path == "$.result.result.summary", response.errors
        assert "at most 4000 characters, not 4500" in error.message, response.errors
        assert "x" * 20 not in error.message, "the text itself stays out of the diagnostic"


def test_an_empty_json_recommendation_names_its_length(worker_tree):
    """The other case of the #640 comment: a JSON finding with nothing to recommend."""
    from tests.test_subagent import report

    package = prepared(result_type="review")
    result = report(package)
    result["result"]["findings"] = [{"severity": "info", "location": "src/app.py:40",
                                     "explanation": "The guard is correct.",
                                     "recommendation": "", "evidence_ids": []}]
    response = validate_result(package.contract.model_dump(mode="json"), result)
    assert [(error.path, error.code, error.message) for error in response.errors] == [
        ("$.result.result.findings[0].recommendation", "string_too_short",
         "String should have at least 1 character, not 0")], response.errors


def test_a_preparation_length_diagnostic_names_the_actual_length(worker_tree):
    """The same wording reaches the parent when its own request is over a limit."""
    from tests.test_subagent import request

    failure = prepare_subagent(request(task="t" * 4001))
    assert not isinstance(failure, PreparedPackage)
    [error] = failure.errors
    assert (error.path, error.code) == ("$.task", "string_too_long"), failure.errors
    assert error.message == "String should have at most 4000 characters, not 4001", failure.errors


def test_a_rendered_package_states_the_first_lines_and_the_list_limit_once(worker_tree):
    """The #526 wording folded into the sentences and template lines that were already there.

    The threat holds only where the reply text is read as the result: a hand-back drops its own
    narration (#581), so the sentence says which path it is about and no longer tells a worker
    that may write nothing to write a record first. The list cap is stated once, next to the
    50-item one, instead of being contradicted by a later absolute sentence.
    """
    from src.engine.subagent_text import render_result_format

    contract = prepared(result_type="research").contract.model_dump(mode="json")
    rendered = render_result_format(contract)
    assert f"task: {contract['task_id']}" in rendered and f"attempt: {contract['attempt_id']}" in rendered
    assert "lines 1 and 2 exactly as shown" in rendered and "nothing above line 1" in rendered
    assert "a character above it discards a result read from the reply text" in rendered
    assert "write any record" not in rendered
    assert rendered.count("100 of any other list") == 1 and "No list may hold" not in rendered
    assert "excluded work" in rendered
    # A check reports the outcome now: a run that was red before the change belongs in
    # evidence, because `failed` here is counted and escalates an otherwise completed result.
    assert "evidence, not a failed check" in rendered
    assert "failed before your change is evidence" not in rendered
    # The mandatory floor every package pays: 3007 as rendered here, 2627 before the whole
    # contract revision (+52) and the self-check rule (+328) were added; 2390 before the
    # wording was added and 2976 when it was appended as four sentences instead of folded.
    assert len(rendered) <= 3080, len(rendered)


def test_a_rendered_package_says_an_empty_section_is_left_out(worker_tree):
    from src.engine.subagent_text import render_result_format

    rendered = render_result_format(prepared(result_type="research").contract.model_dump(mode="json"))
    assert "never filling it with 'none', 'n/a' or 'omitted'" in rendered


def test_consecutive_stray_lines_report_one_problem(worker_tree):
    package = prepared(result_type="review")
    text = text_result(package).replace("## checks\n", "## checks\nfirst stray\nsecond stray\nthird stray\n")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.checks[0]", "invalid_item")], response.errors


def test_consecutive_lines_that_are_no_evidence_report_one_problem(worker_tree):
    """A prose block under ## evidence is one problem, a second bad [^id]: line is another."""
    package = prepared(result_type="review")
    text = text_result(package).replace(
        "[^e2]: pytest tests/test_app.py -q — 12 passed",
        "first stray\nsecond stray\nthird stray\n[^e2]: pytest tests/test_app.py -q — 12 passed")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.evidence[1]", "invalid_evidence")], response.errors

    text = text_result(package).replace(
        "[^e2]: pytest tests/test_app.py -q — 12 passed",
        "a stray line\n[^e2]: pytest tests/test_app.py -q 12 passed")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.evidence[1]", "invalid_evidence"),
        ("$.result.evidence[1]", "separator_required")], response.errors


def test_a_line_that_is_no_evidence_line_takes_no_position(worker_tree):
    """The schema error still names the second evidence line, which a stray line precedes."""
    package = prepared(result_type="review")
    text = text_result(package).replace(
        "[^e2]: pytest tests/test_app.py -q — 12 passed",
        f"a stray line\n[^e2]: pytest tests/test_app.py -q — {'y' * 4001}")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.evidence[1]", "invalid_evidence"),
        ("$.result.evidence[1].description", "string_too_long")], response.errors


def test_a_continuation_after_a_stray_line_stays_with_its_item(worker_tree):
    """The fix: line belongs to the finding above the unindented line, not to a second problem."""
    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high src/app.py:12 — The token is logged and\n"
                                        "the header too.\n  fix: Drop both.")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.findings[1]", "invalid_item")], response.errors


def test_a_continuation_still_reaches_the_entry_after_a_skipped_line(worker_tree):
    from src.engine.subagent_text import parse_result

    package = prepared()
    text = text_result(package).replace(
        "[^e1]: src/app.py:12 — logger.info prints the header",
        "[^e1]: src/app.py:12 logger.info prints the header").replace(
        "[^e2]: pytest tests/test_app.py -q — 12 passed",
        "[^e2]: pytest tests/test_app.py -q — 12 passed\n  and 3 skipped")
    value, errors, _ = parse_result(text, package.contract)
    assert [(error.path, error.code) for error in errors] == [
        ("$.result.evidence[0]", "separator_required")]
    assert value["evidence"][0]["description"] == "12 passed\nand 3 skipped"


def test_the_documented_separator_decides_over_a_double_hyphen_in_the_reference(worker_tree):
    """A reference carries its own ' -- ', as `git log --oneline -- path` does."""
    from src.engine.subagent_text import parse_result

    package = prepared(result_type="review")
    from src.engine.subagent_text import SEPARATORS

    assert all(f"'{s.spelling}'" in package.worker_context for s in SEPARATORS)
    text = text_result(package).replace(
        "[^e1]: src/app.py:12 — logger.info prints the header",
        "[^e1]: git log --oneline -- src/app.py — logger.info prints the header")
    assert validate_result(package.contract.model_dump(mode="json"), text).valid
    evidence = parse_result(text, package.contract)[0]["evidence"][0]
    assert evidence["reference"] == "git log --oneline -- src/app.py"
    assert evidence["description"] == "logger.info prints the header"


def test_a_separator_only_inside_a_code_span_is_no_separator(worker_tree):
    """Splitting there corrupted the location and the explanation instead of rejecting."""
    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high `src/app.py:12 — the header` is logged.[^e1]\n"
                                        "  fix: Drop it from the message.")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.findings[0]", "separator_required")], response.errors
    assert "Line: high `src/app.py:12 — the header` is logged.[^e1]" in response.errors[0].message


def test_a_code_span_does_not_move_the_separator_that_is_outside_it(worker_tree):
    """The parts keep their own backticks; only the separator is read outside a span."""
    from src.engine.subagent_text import parse_result

    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high `src/app.py:12` — `a — b` is logged.[^e1]\n"
                                        "  fix: Drop it from the message.")
    assert validate_result(package.contract.model_dump(mode="json"), text).valid
    finding = parse_result(text, package.contract)[0]["result"]["findings"][0]
    assert finding["location"] == "`src/app.py:12`"
    assert finding["explanation"] == "`a — b` is logged."


@pytest.mark.parametrize("location", ["``src/app.py:12 ` — the header``",
                                      "```src/app.py:12 — the header```"])
def test_a_code_span_is_closed_by_a_run_of_its_own_length(worker_tree, location):
    """A ``-delimited span may hold a single backtick, so masking cannot stop at one."""
    package = prepared(result_type="review")
    text = text_result(package, payload=f"## findings\n- high {location} is logged.[^e1]\n"
                                        "  fix: Drop it from the message.")
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert [(error.path, error.code) for error in response.errors] == [
        ("$.result.result.findings[0]", "separator_required")], response.errors


def test_a_run_longer_than_its_closer_opens_no_span(worker_tree):
    """Three backticks are not closed by one, so that text is literal and splits normally."""
    from src.engine.subagent_text import parse_result

    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high ```src/app.py — a` is logged.[^e1]\n"
                                        "  fix: Drop it from the message.")
    assert validate_result(package.contract.model_dump(mode="json"), text).valid
    finding = parse_result(text, package.contract)[0]["result"]["findings"][0]
    assert finding["location"] == "```src/app.py"


def test_an_unclosed_backtick_masks_nothing(worker_tree):
    """An unclosed span must not swallow the rest of the line and hide the separator."""
    package = prepared(result_type="review")
    text = text_result(package, payload="## findings\n- high src/app.py:12 — the `header is logged.[^e1]\n"
                                        "  fix: Drop it from the message.")
    assert validate_result(package.contract.model_dump(mode="json"), text).valid


def test_a_double_hyphen_still_separates_when_no_em_dash_is_present(worker_tree):
    """Accepted before this contract named one spelling; workers using it keep working."""
    package = prepared(result_type="review")
    text = text_result(package).replace("[^e1]: src/app.py:12 — logger", "[^e1]: src/app.py:12 -- logger")
    assert validate_result(package.contract.model_dump(mode="json"), text).valid


@pytest.mark.parametrize("prefix", ["", "short", "0" * CONTRACT_PREFIX_CHARS])
def test_text_contract_prefix_must_match(worker_tree, prefix):
    package = prepared()
    text = text_result(package).replace(package.contract_revision[:CONTRACT_PREFIX_CHARS], prefix or "", 1)
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert not response.valid and codes(response) & {"identity_mismatch", "header_required"}


def test_text_result_tolerates_a_fence_but_json_does_not(worker_tree):
    package = prepared()
    contract = package.contract.model_dump(mode="json")
    assert validate_result(contract, "```text\n" + text_result(package) + "\n```").valid
    assert "invalid_json" in codes(validate_result(contract, "```json\n{}\n```"))


def test_text_status_rules_still_apply(worker_tree):
    package = prepared()
    text = text_result(package).replace("status: completed", "status: partial")
    assert "remaining_work_required" in codes(validate_result(package.contract.model_dump(mode="json"), text))


@pytest.mark.parametrize("placeholder", ["none", "None", "None."])
@pytest.mark.parametrize("section", LIST_SECTIONS)
def test_a_shared_list_whose_only_item_is_none_is_empty(worker_tree, section, placeholder):
    """The package tells a worker to omit an empty section, and workers still write '- none' there."""
    from src.engine.subagent_text import parse_result

    package = prepared()
    text = "\n".join([f"task: {package.task_id}", f"attempt: {package.attempt_id}",
                      f"contract: {package.contract_revision[:CONTRACT_PREFIX_CHARS]}", "status: completed",
                      "", "## summary", "Checked the log path.", "", PAYLOADS["generic"],
                      "", f"## {section}", f"- {placeholder}"])
    response = validate_result(package.contract.model_dump(mode="json"), text)
    assert response.valid, response.errors
    assert parse_result(text, package.contract)[0][section] == []


@pytest.mark.parametrize("items", [
    "- Fix the second logger",
    "- none\n- Fix the second logger",
    "- none\n  of the callers was updated",
    "- None of the callers was updated",
])
def test_completed_with_real_remaining_work_is_still_rejected(worker_tree, items):
    package = prepared()
    text = text_result(package, extra=f"\n\n## remaining_work\n{items}")
    assert codes(validate_result(package.contract.model_dump(mode="json"), text)) == {"completed_incomplete"}


@pytest.mark.parametrize("status, section, code", [
    ("partial", "remaining_work", "remaining_work_required"),
    ("failed", "limitations", "failure_reason_required"),
])
def test_none_does_not_stand_for_what_a_status_requires(worker_tree, status, section, code):
    package = prepared()
    text = text_result(package).replace("status: completed", f"status: {status}") + f"\n\n## {section}\n- none"
    assert codes(validate_result(package.contract.model_dump(mode="json"), text)) == {code}


def test_none_stays_an_answer_in_the_payload(worker_tree):
    from src.engine.subagent_text import parse_result

    package = prepared()
    value, errors, _ = parse_result(text_result(package, payload="## items\n- none"), package.contract)
    assert errors == [] and value["result"]["items"] == ["none"]


@pytest.mark.asyncio
async def test_default_delivery_is_a_file_receipt(worker_tree):
    receipt = await call("get_subagent_context", request())
    assert receipt["delivery"] == "file"
    assert not {"worker_context", "contract", "result_schema", "selection"} & receipt.keys()
    path = Path(receipt["context_path"])
    inline = await call("get_subagent_context", request(delivery="inline"))
    assert path.read_text(encoding="utf-8") == inline["worker_context"]
    assert receipt["context_chars"] == len(inline["worker_context"])
    assert str(path) in receipt["launch"] and str(receipt["context_chars"]) in receipt["launch"]
    if os.name != "nt":  # Windows reports no POSIX permission bits (0o666 for any writable file)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    stored = subagent_exchange.load_contract(receipt["contract_revision"])
    assert contract_fingerprint(stored) == receipt["contract_revision"] == inline["contract_revision"]
    assert len(json.dumps(receipt)) < 2000


@pytest.mark.asyncio
async def test_a_receipt_names_what_the_context_budget_dropped(worker_tree):
    """The receipt carries no selection list, so a dropped component was invisible to the parent."""
    receipt = await call("get_subagent_context", request())
    assert "omitted" not in receipt
    tight = request(max_context_chars=prepared(max_skills=0).context_chars + 35)
    trimmed = await call("get_subagent_context", tight)
    inline = await call("get_subagent_context", {**tight, "delivery": "inline"})
    dropped = [f"{decision['kind']}/{decision['id']}" for decision in inline["selection"]
               if not decision["selected"] and decision["reason"] == "context_budget"]
    assert dropped and trimmed["omitted"] == dropped
    assert len(json.dumps(trimmed)) < 2000


@pytest.mark.asyncio
async def test_validation_by_revision_and_reference(worker_tree, tmp_path):
    receipt = await call("get_subagent_context", request(result_type="research"))
    package = PreparedPackage.model_validate(await call("get_subagent_context",
                                                         request(result_type="research", delivery="inline")))
    text = text_result(package)
    by_text = await call("validate_subagent_result", {"contract_revision": receipt["contract_revision"],
                                                      "result": text})
    assert by_text["valid"], by_text
    result_file = tmp_path / "result.md"
    # Bytes, not write_text: on Windows text mode turns "\n" into "\r\n" and changes the hash.
    result_file.write_bytes(text.encode("utf-8"))
    by_file = await call("validate_subagent_result", {"contract_revision": receipt["contract_revision"],
                                                      "result_ref": str(result_file)})
    assert by_file["valid"] and by_file["result_sha256"] == by_text["result_sha256"]


def claude_transcript(path, text):
    lines = [
        {"type": "user", "message": {"role": "user", "content": "Read the package"}},
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "Reading it."}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [{"type": "thinking", "thinking": "..."}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": text}]}},
        {"type": "assistant", "message": {"id": "m3", "content": [{"type": "tool_use", "name": "Read", "input": {}}]}},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


def test_reference_reads_claude_codex_and_handback_transcripts(worker_tree, tmp_path):
    package = prepared()
    text = text_result(package)
    claude = tmp_path / "agent-a1.jsonl"
    claude_transcript(claude, text)
    assert subagent_exchange.read_result(str(claude)) == text
    handback = tmp_path / "task.output"
    handback.write_text(json.dumps({"type": "assistant", "message": {"id": "h", "content": [
        {"type": "tool_use", "name": "SubagentHandback", "input": {"message": text}}]}}) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(handback)) == text
    codex = tmp_path / "rollout-2026-10-24T10-00-00-x.jsonl"
    codex.write_text("\n".join(json.dumps(line) for line in [
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": []}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": "Working."}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": text}]}},
    ]) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(codex)) == text
    assert validate_result(package.contract.model_dump(mode="json"), subagent_exchange.read_result(str(codex))).valid


def test_a_handback_is_the_result_without_the_narration_of_its_own_message(worker_tree, tmp_path):
    """#581: a preamble next to the hand-back is narration, and a result read with it is malformed."""
    package = prepared()
    text = text_result(package)
    contract = package.contract.model_dump(mode="json")
    one_record = tmp_path / "agent-one.jsonl"
    one_record.write_text(json.dumps({"type": "assistant", "message": {"id": "m1", "content": [
        {"type": "text", "text": "Composing the envelope"},
        {"type": "tool_use", "name": "SubagentHandback", "input": {"message": text}}]}}) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(one_record)) == text
    per_block = tmp_path / "agent-blocks.jsonl"  # Claude Code writes one line per content block
    per_block.write_text("\n".join(json.dumps(record) for record in [
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "Reading the package."}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [
            {"type": "text", "text": "All acceptance checks pass. Here is my result."}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [
            {"type": "tool_use", "name": "SubagentHandback", "input": {"message": text}}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Handed it back."}]}},
    ]) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(per_block)) == text
    assert validate_result(contract, subagent_exchange.read_result(str(per_block))).valid


def test_a_blank_handback_leaves_the_result_in_the_text_blocks(worker_tree, tmp_path):
    """#581 regression: an empty or blank hand-back carries no result, so the text stays the result."""
    package = prepared()
    text = text_result(package)
    contract = package.contract.model_dump(mode="json")
    for name, blank in (("empty", ""), ("blank", "   \n ")):
        one_record = tmp_path / f"agent-{name}.jsonl"
        one_record.write_text(json.dumps({"type": "assistant", "message": {"id": "m1", "content": [
            {"type": "text", "text": text},
            {"type": "tool_use", "name": "SubagentHandback", "input": {"message": blank}}]}}) + "\n",
            encoding="utf-8")
        assert subagent_exchange.read_result(str(one_record)) == text
        per_block = tmp_path / f"agent-{name}-blocks.jsonl"  # one line per content block
        per_block.write_text("\n".join(json.dumps(record) for record in [
            {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": text}]}},
            {"type": "assistant", "message": {"id": "m1", "content": [
                {"type": "tool_use", "name": "SubagentHandback", "input": {"message": blank}}]}},
        ]) + "\n", encoding="utf-8")
        assert subagent_exchange.read_result(str(per_block)) == text
        assert validate_result(contract, subagent_exchange.read_result(str(per_block))).valid


def test_a_message_without_a_handback_still_joins_its_text_blocks(worker_tree, tmp_path):
    transcript = tmp_path / "agent-text.jsonl"
    transcript.write_text("\n".join(json.dumps(record) for record in [
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "task: x"}]}},
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "## summary"},
                                                                  {"type": "text", "text": "Checked it."}]}},
    ]) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(transcript)) == "task: x\n## summary\nChecked it."


def test_several_handbacks_of_one_message_keep_their_order_and_drop_the_narration(worker_tree, tmp_path):
    transcript = tmp_path / "agent-twice.jsonl"
    transcript.write_text("\n".join(json.dumps(record) for record in [
        {"type": "assistant", "message": {"id": "m1", "content": [
            {"type": "text", "text": "Composing the envelope"},
            {"type": "tool_use", "name": "SubagentHandback", "input": {"message": "task: first"}},
            {"type": "tool_use", "name": "SubagentHandback", "input": {"message": "task: second"}}]}},
        {"type": "assistant", "message": {"id": "m1", "content": [
            {"type": "tool_use", "name": "SubagentHandback", "input": {"message": "task: third"}}]}},
    ]) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(transcript)) == "task: first\ntask: second\ntask: third"


@pytest.mark.parametrize("name,code", [
    ("relative/result.md", "invalid_result_ref"),
    ("missing.md", "result_ref_missing"),
    ("outside.md", "result_ref_outside"),
    ("nul\x00.md", "result_ref_missing"),
])
def test_reference_policy(worker_tree, tmp_path, monkeypatch, name, code):
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir(); outside.mkdir()
    (outside / "outside.md").write_text("task: x", encoding="utf-8")
    monkeypatch.setattr(subagent_exchange, "_result_roots", lambda: [allowed.resolve()])
    monkeypatch.setattr(subagent_exchange, "_transcript_roots", lambda: [allowed.resolve()])
    reference = name if name.startswith("relative") else str((allowed if name != "outside.md" else outside) / name)
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(reference)
    assert error.value.code == code


def test_unencodable_text_is_a_diagnostic_not_a_crash(worker_tree):
    package = prepared()
    response = validate_result(package.contract.model_dump(mode="json"), text_result(package) + "\ud800")
    assert not response.valid and "invalid_text" in codes(response)


def test_client_homes_allow_only_transcripts(worker_tree, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    settings = home / ".claude.json"
    settings.write_text('{"token": "secret"}', encoding="utf-8")
    transcript = home / ".claude" / "projects" / "agent-a1.jsonl"
    claude_transcript(transcript, "task: x")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(subagent_exchange, "_result_roots", lambda: [])
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(str(settings))
    assert error.value.code == "result_ref_outside"
    assert subagent_exchange.read_result(str(transcript)) == "task: x"


def test_a_stored_contract_must_carry_its_file_revision(worker_tree):
    first = subagent_exchange.store(prepare_subagent(request()))
    second = subagent_exchange.store(prepare_subagent(request(task="Another task")))
    directory = subagent_exchange.exchange_dir()
    (directory / f"{first.contract_revision}.contract.json").write_text(
        (directory / f"{second.contract_revision}.contract.json").read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.load_contract(first.contract_revision)
    assert error.value.code == "contract_revision_mismatch"


def test_reference_reads_are_bounded_and_decoded_strictly(worker_tree, tmp_path, monkeypatch):
    undecodable = tmp_path / "result.md"
    undecodable.write_bytes(b"task: x\n\xff\xfe")
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(str(undecodable))
    assert error.value.code == "invalid_text"
    growing = tmp_path / "growing.md"
    growing.write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(subagent_exchange, "MAX_RESULT_FILE_BYTES", 128)
    real_stat = Path.stat

    class Earlier:  # the size seen before the worker appended more
        def __init__(self, result):
            self._result = result
        st_size = 64

        def __getattr__(self, name):
            return getattr(self._result, name)
    monkeypatch.setattr(Path, "stat", lambda self, **kwargs: (
        Earlier(real_stat(self, **kwargs)) if self.name == "growing.md" else real_stat(self, **kwargs)))
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(str(growing))
    assert error.value.code == "result_ref_too_large"


def test_malformed_transcript_records_are_skipped(worker_tree, tmp_path):
    transcript = tmp_path / "agent-odd.jsonl"
    records = [
        {"type": "assistant", "message": {"id": "a", "content": [
            {"type": "tool_use", "name": "SubagentHandback", "input": "unexpected"}]}},
        {"type": "assistant", "message": "not an object"},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "text"}},
        {"type": "assistant", "message": {"id": "c", "content": 5}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": 7}},
        {"type": "assistant", "message": {"id": "b", "content": [{"type": "text", "text": "task: final"}]}},
        {"type": "assistant", "message": {"id": ["late"], "content": [{"type": "text", "text": "late odd id"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "late without id"}]}},
    ]
    transcript.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    assert subagent_exchange.read_result(str(transcript)) == "task: final"


def test_reference_to_an_unfinished_transcript_is_empty(worker_tree, tmp_path):
    transcript = tmp_path / "agent-running.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "start"}}) + "\n", encoding="utf-8")
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(str(transcript))
    assert error.value.code == "result_ref_empty"


NARRATION = "Running the focused tests now."
THINKING = {"type": "thinking", "thinking": "..."}
TOOL_ANSWER = {"type": "user", "message": {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "t1", "content": "12 passed"}]}}


def assistant_record(message_id, *blocks, stop_reason=None):
    """A Claude Code assistant record; the client writes one for each content block."""
    return {"type": "assistant", "message": {"id": message_id, "content": list(blocks), "stop_reason": stop_reason}}


def tool_call(name="Bash", **arguments):
    return {"type": "tool_use", "id": "t1", "name": name, "input": arguments}


def handback_call(message):
    return tool_call("SubagentHandback", message=message)


def running_transcript():
    """#955: a Claude Code worker in the middle of its run. It narrates a step, then calls a tool
    other than the hand-back, and that record closes the message with stop_reason tool_use."""
    return [{"type": "user", "message": {"role": "user", "content": "Read the package"}},
            assistant_record("m1", {"type": "text", "text": NARRATION}),
            assistant_record("m1", tool_call(command="pytest -q"), stop_reason="tool_use")]


def text_then_call(text):
    """A message that gives a text and calls a tool, then the tool's answer: the worker still waits."""
    return [assistant_record("m2", {"type": "text", "text": text}),
            assistant_record("m2", tool_call("Read"), stop_reason="tool_use"), TOOL_ANSWER]


def stamped(message_id, *blocks, stop_reason):
    """The records of one message as this installation's Claude Code writes them: one per content
    block, each stamped with the stop reason of the whole message, so the thinking and text records
    of a message that calls a tool say tool_use as well."""
    return [assistant_record(message_id, block, stop_reason=stop_reason) for block in blocks]


def stamped_step():
    """A step of a worker's run in that form: thinking, narration and a call, then the tool's answer."""
    return [{"type": "user", "message": {"role": "user", "content": "Read the package"}},
            *stamped("m1", THINKING, {"type": "text", "text": NARRATION}, tool_call(command="pytest -q"),
                     stop_reason="tool_use"), TOOL_ANSWER]


def stamped_running_transcript():
    """The next message of that run has only its thinking on disk: the record of its call is not
    written yet, and the thinking record already says tool_use."""
    return stamped_step() + stamped("m2", THINKING, stop_reason="tool_use")


def write_records(path, records):
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    return path


def read_or_code(path):
    """What read_result answers for a file: the result, or the code of the error it raised."""
    try:
        return subagent_exchange.read_result(str(path))
    except subagent_exchange.ContractError as error:
        return error.code


def answers_line_by_line(path, records, torn):
    """What read_result answers after each line of the records reaches the disk, with the next
    line half written when torn: a reader may open a live transcript at any of these moments."""
    lines = [json.dumps(record) for record in records]
    answers = []
    for end in range(1, len(lines) + 1):
        tail = lines[end][:len(lines[end]) // 2] if torn and end < len(lines) else ""
        path.write_text("".join(line + "\n" for line in lines[:end]) + tail, encoding="utf-8")
        answers.append(read_or_code(path))
    return answers


@pytest.mark.parametrize("records", [
    running_transcript(),
    running_transcript() + [TOOL_ANSWER],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", {"type": "thinking", "thinking": "..."})],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", tool_call("Read"), stop_reason="tool_use")],
    [assistant_record("m1", {"type": "text", "text": NARRATION}, tool_call(), stop_reason="tool_use")],
    [assistant_record("m0", handback_call("task: the result before a correction"), stop_reason="tool_use"),
     *running_transcript()],
    [assistant_record("m0", handback_call("task: the result before a correction"), stop_reason="tool_use"),
     assistant_record("m1", tool_call(command="pytest -q"), stop_reason="tool_use")],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", THINKING, stop_reason="tool_use")],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", {"type": "text", "text": "Reading the module."},
                                                          stop_reason="tool_use")],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", stop_reason="tool_use")],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", tool_call("Read"), {"type": "text", "text": "Read."},
                                                          stop_reason="tool_use")],
    running_transcript() + [TOOL_ANSWER, assistant_record("m2", tool_call("Read"), handback_call("  \n"),
                                                          stop_reason="tool_use")],
    stamped_running_transcript(),
], ids=["the tool runs", "the tool answered", "the next message has no text yet", "a second call",
        "one record for the message", "a correction round after a hand-back", "a correction round without text",
        "a thinking record stamped tool_use", "a text record stamped tool_use before its call",
        "an empty record stamped tool_use", "a call before text in one record",
        "a call beside a blank hand-back in one record", "a stamped run at the next thinking record"])
def test_a_transcript_that_waits_on_a_tool_call_holds_no_result_yet(worker_tree, tmp_path, records):
    """#955: the text before a tool call the worker waits on narrates a step. Read as the result it
    answered invalid_header and an escalation for work that was not finished."""
    transcript = write_records(tmp_path / "agent-running.jsonl", records)
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(str(transcript))
    assert (error.value.code, str(error.value), error.value.path) == (
        "result_ref_empty", subagent_exchange.EMPTY_REFERENCE, "$.result_ref")


@pytest.mark.parametrize("torn", [False, True], ids=["whole lines", "the next line half written"])
@pytest.mark.parametrize("last_message", [
    lambda text: [THINKING, {"type": "text", "text": "Handing the result back."}, handback_call(text)],
    lambda text: [THINKING, {"type": "text", "text": text}, handback_call("  \n")],
    lambda text: [THINKING, handback_call(text), {"type": "text", "text": "Handed back."}, tool_call("Read")],
], ids=["a hand-back after its narration", "a blank hand-back after the text", "records after the hand-back"])
def test_a_stamped_run_holds_no_result_at_any_line_before_its_hand_back(worker_tree, tmp_path, last_message, torn):
    """Every record of a message carries the message's stop reason, so its thinking and text records
    say tool_use before the record of its call is on disk, or while that record is half written.
    Read after any line before the hand-back call, the run holds no result; from that call on, it
    holds the result: the hand-back's message, or the text beside a blank one. The narration
    before the call is never judged, and the records after it do not restart the wait."""
    text = text_result(prepared())
    blocks = last_message(text)
    records = stamped_step() + stamped("m2", *blocks, stop_reason="tool_use") + [TOOL_ANSWER]
    handback = len(stamped_step()) + next(
        index for index, block in enumerate(blocks) if block.get("name") == "SubagentHandback")
    answers = answers_line_by_line(tmp_path / "agent-live.jsonl", records, torn)
    assert answers == ["result_ref_empty"] * handback + [text] * (len(records) - handback)


@pytest.mark.parametrize("torn", [False, True], ids=["whole lines", "the next line half written"])
def test_the_text_after_a_blank_hand_back_in_its_message_is_the_result(worker_tree, tmp_path, torn):
    """A blank hand-back carries no result and ends the run, so the text of its message is the
    result whichever record carries it. That text record is stamped tool_use like every record
    of the message, and after the hand-back it reopened the wait: the finished worker's
    transcript answered result_ref_empty on every read. Read after any line before the text,
    including while the text line is half written, the run holds no result; from the text on,
    it holds the text. The step before narrates nothing: between a blank hand-back and its
    text, an earlier narration would stay final, as it does for a blank hand-back alone."""
    text = text_result(prepared())
    step = [{"type": "user", "message": {"role": "user", "content": "Read the package"}},
            *stamped("m1", THINKING, tool_call(command="pytest -q"), stop_reason="tool_use"), TOOL_ANSWER]
    last = stamped("m2", THINKING, handback_call("  \n"), {"type": "text", "text": text}, stop_reason="tool_use")
    answers = answers_line_by_line(tmp_path / "agent-blank.jsonl", step + last + [TOOL_ANSWER], torn)
    before_text = len(step) + 2
    assert answers == ["result_ref_empty"] * before_text + [text] * (len(answers) - before_text)


@pytest.mark.parametrize("later", [
    lambda text: [assistant_record("m2", handback_call(text), stop_reason="tool_use")],
    lambda text: [TOOL_ANSWER, assistant_record("m2", {"type": "text", "text": "Handing the result back."}),
                  assistant_record("m2", handback_call(text), stop_reason="tool_use")],
    lambda text: [TOOL_ANSWER, assistant_record("m2", {"type": "text", "text": text}, stop_reason="end_turn")],
    lambda text: [TOOL_ANSWER, assistant_record("m2", handback_call(text)),
                  assistant_record("m2", tool_call("Read"), stop_reason="tool_use")],
    lambda text: [TOOL_ANSWER, assistant_record("m2", handback_call(text), tool_call("Read"), stop_reason="tool_use")],
    lambda text: [TOOL_ANSWER, assistant_record("m2", {"type": "text", "text": text}),
                  assistant_record("m2", handback_call("  \n"), stop_reason="tool_use")],
    lambda text: [TOOL_ANSWER, *text_then_call(text),
                  assistant_record("m3", {"type": "thinking", "thinking": "..."}, stop_reason="end_turn")],
    lambda text: [TOOL_ANSWER, *text_then_call(text), assistant_record("m3", stop_reason="end_turn")],
    lambda text: [TOOL_ANSWER, *text_then_call(text),
                  assistant_record("m3", handback_call(""), stop_reason="tool_use")],
    lambda text: [TOOL_ANSWER, assistant_record("m2", handback_call(text))],
    lambda text: [TOOL_ANSWER, assistant_record("m2", {"type": "text", "text": text})],
], ids=["a hand-back appended", "a hand-back with its narration", "a text result", "a call beside the hand-back",
        "a call beside the hand-back in one record", "a blank hand-back beside the text",
        "a last message that ended without text", "an empty last message", "a blank hand-back alone",
        "a hand-back without a stop reason", "a text result without a stop reason"])
def test_a_result_after_the_tool_call_is_read_as_before(worker_tree, tmp_path, later):
    """#955: the same transcript, once the worker handed its result back or ended with it as plain
    text, is the transcript of a finished worker and validates as it did, whether or not that
    record states a stop reason. So does one whose last message closed without text: the run
    ended, and the text before its last call stays final."""
    package = prepared()
    text = text_result(package)
    transcript = write_records(tmp_path / "agent-finished.jsonl", running_transcript() + later(text))
    result = subagent_exchange.read_result(str(transcript))
    assert result == text and validate_result(package.contract.model_dump(mode="json"), result).valid


@pytest.mark.parametrize("stop_reason", [None, "end_turn"])
def test_a_tool_call_that_did_not_stop_for_the_tool_leaves_the_text_final(worker_tree, tmp_path, stop_reason):
    """Only stop_reason tool_use says the run goes on with that call, so a transcript that records
    no stop reason keeps the reading it had: a later message without text leaves the text final."""
    records = running_transcript()
    records[-1]["message"]["stop_reason"] = stop_reason
    transcript = write_records(tmp_path / "agent-other.jsonl", records)
    assert subagent_exchange.read_result(str(transcript)) == NARRATION


def test_a_codex_rollout_and_a_result_file_are_read_as_before(worker_tree, tmp_path):
    """#955 reads the Claude Code record alone: no Codex item and no result file is taken for a
    worker that still runs, whatever it holds."""
    codex = write_records(tmp_path / "rollout-2026-12-15T10-00-00-x.jsonl", [
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": NARRATION}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{}",
                                              "stop_reason": "tool_use"}},
    ])
    assert subagent_exchange.read_result(str(codex)) == NARRATION
    plain = write_records(tmp_path / "result.md", running_transcript())
    assert subagent_exchange.read_result(str(plain)) == plain.read_bytes().decode("utf-8")


def test_the_final_message_of_a_waiting_transcript_is_still_its_last_text():
    """The turn log reads the answer a turn gave before a closing call such as wrap_up through
    final_message (src/memory/turn_log_hook.py), so the rule of #955 is read_result's alone."""
    lines = [json.dumps(record) for record in running_transcript()]
    assert subagent_exchange.final_message(lines) == NARRATION


@pytest.mark.asyncio
async def test_validation_of_a_running_transcript_answers_no_result_yet_without_escalation(
        worker_tree, tmp_path, monkeypatch):
    """#955: validated 20 seconds before its hand-back, a worker was judged on its narration and the
    parent was told to escalate; ten seconds after it, the same call answered valid: true."""
    monkeypatch.delenv("AGENTS_SUBAGENT_TIERING", raising=False)
    monkeypatch.delenv("AGENTS_SUBAGENT_LEDGER", raising=False)
    receipt = await call("get_subagent_context", request(complexity="low", client="claude"))
    package = PreparedPackage.model_validate(await call("get_subagent_context", request(
        complexity="low", client="claude", delivery="inline")))
    revision = {"contract_revision": receipt["contract_revision"]}
    narration = await call("validate_subagent_result", {**revision, "result": NARRATION})
    assert [item["code"] for item in narration["errors"]] == ["invalid_header"] and "escalation" in narration
    transcript = write_records(tmp_path / "agent-a1.jsonl", running_transcript())
    by_reference = {**revision, "result_ref": str(transcript)}
    assert await call("validate_subagent_result", by_reference) == {
        "valid": False, "verification": "structural_only", "errors": [
            {"path": "$.result_ref", "code": "result_ref_empty", "message": subagent_exchange.EMPTY_REFERENCE}]}
    text = text_result(package)
    with transcript.open("a", encoding="utf-8") as handle:  # the tool answers and the worker hands back
        for record in (TOOL_ANSWER, assistant_record("m2", handback_call(text), stop_reason="tool_use")):
            handle.write(json.dumps(record) + "\n")
    handed_back = await call("validate_subagent_result", by_reference)
    assert handed_back["valid"] and "escalation" not in handed_back
    assert handed_back == await call("validate_subagent_result", {**revision, "result": text})
    ended = write_records(tmp_path / "agent-a2.jsonl", running_transcript() + [
        TOOL_ANSWER, assistant_record("m2", {"type": "text", "text": text}, stop_reason="end_turn")])
    assert await call("validate_subagent_result", {**revision, "result_ref": str(ended)}) == handed_back


def append_records(path, *records):
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


@pytest.mark.asyncio
async def test_validating_a_running_transcript_records_no_outcome_in_the_tier_ledger(
        worker_tree, tmp_path, monkeypatch):
    """#955: the ledger records an outcome for each validation of a tiered contract, so a worker
    validated while it still runs leaves none there; its hand-back then records one."""
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(subagent_ledger, "ledger_path", lambda: ledger)
    monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", "1")
    monkeypatch.delenv("AGENTS_SUBAGENT_TIERING", raising=False)
    receipt = await call("get_subagent_context", request(complexity="low", client="claude"))
    package = PreparedPackage.model_validate(await call("get_subagent_context", request(
        complexity="low", client="claude", delivery="inline")))
    transcript = write_records(tmp_path / "agent-a1.jsonl", stamped_running_transcript())
    by_reference = {"contract_revision": receipt["contract_revision"], "result_ref": str(transcript)}

    def validated():
        return [entry for entry in subagent_ledger.read_entries(ledger) if entry["event"] == "validated"]

    waiting = await call("validate_subagent_result", by_reference)
    assert [error["code"] for error in waiting["errors"]] == ["result_ref_empty"] and validated() == []
    append_records(transcript, assistant_record("m2", handback_call(text_result(package)), stop_reason="tool_use"))
    handed_back = await call("validate_subagent_result", by_reference)
    assert handed_back["valid"] and [entry["valid"] for entry in validated()] == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments,code", [
    ({"result": "x"}, "contract_required"),
    ({"contract": {}, "contract_revision": "0" * 64, "result": "x"}, "contract_required"),
    ({"contract_revision": "0" * 64}, "result_required"),
    ({"contract_revision": "0" * 64, "result": "x", "result_ref": "/tmp/x"}, "result_required"),
    ({"contract_revision": "0" * 64, "result": "x"}, "contract_unknown"),
    ({"contract_revision": "not-hex", "result": "x"}, "invalid_revision"),
])
async def test_validation_argument_errors(worker_tree, arguments, code):
    response = await call("validate_subagent_result", arguments)
    assert not response["valid"] and response["errors"][0]["code"] == code


@pytest.mark.asyncio
async def test_invalid_delivery_is_refused(worker_tree):
    response = await call("get_subagent_context", request(delivery="email"))
    assert response["status"] == "error" and response["errors"][0]["code"] == "invalid_delivery"


@pytest.mark.asyncio
async def test_unwritable_exchange_fails_file_delivery_only(worker_tree, monkeypatch):
    def refuse(package):
        raise OSError("read-only")
    monkeypatch.setattr(subagent_exchange, "store", refuse)
    response = await call("get_subagent_context", request())
    assert response["status"] == "error" and response["errors"][0]["code"] == "exchange_unwritable"
    assert (await call("get_subagent_context", request(delivery="inline")))["status"] == "prepared"


def test_old_exchange_files_are_pruned(worker_tree):
    package = prepare_subagent(request())
    directory = subagent_exchange.exchange_dir()
    directory.mkdir(parents=True, exist_ok=True)
    old = directory / ("0" * 64 + ".md")
    old.write_text("old", encoding="utf-8")
    past = time.time() - subagent_exchange.RETENTION_SECONDS - 60
    os.utime(old, (past, past))
    receipt = subagent_exchange.store(package)
    assert not old.exists() and Path(receipt.context_path).exists()


def test_empty_reference_diagnostic_names_the_subagents_transcript_directory(worker_tree, tmp_path):
    transcript = tmp_path / "agent-running.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "start"}}) + "\n", encoding="utf-8")
    with pytest.raises(subagent_exchange.ContractError) as error:
        subagent_exchange.read_result(str(transcript))
    assert "projects/<project>/<session>/subagents/" in str(error.value)
    assert "agent-<id>.jsonl" in str(error.value)
    # The path a parent copies must be one read_result accepts: it expands no ~ (P-B3).
    assert "~" not in str(error.value) and "CLAUDE_CONFIG_DIR" in str(error.value)


SECRET = "classified-plan"  # stands in every part of a transcript that must never be kept
MODEL = "claude-opus-5-5"
# What counted_transcript's entries add up to, one response per message id: the largest count of
# each field per response, two tool calls and the 754.65 seconds between its first and last entry.
COUNTED = {"responses": 3, "input_tokens": 115, "output_tokens": 360, "cache_read_input_tokens": 6000,
           "cache_creation_input_tokens": 50, "tool_calls": 2, "model": MODEL, "duration_s": 754}


def counted_transcript(path, text):
    """A worker transcript as Claude Code writes one: an entry per content block, each repeating
    its response's id and usage. Response m2 makes two parallel tool calls in three entries, and
    its first two carry the output count as it stood before the response ended; m3 is the reply."""
    def entry(message_id, block, clock, **usage):
        return {"type": "assistant", "timestamp": f"2026-12-08T10:{clock}Z", "requestId": "req_" + message_id,
                "cwd": f"/work/{SECRET}", "message": {"id": message_id, "role": "assistant", "model": MODEL,
                                                      "content": [block], "usage": usage}}

    def result(tool_id, clock):
        return {"type": "user", "timestamp": f"2026-12-08T10:{clock}Z", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": f"body of {SECRET}"}]}}

    lines = [
        {"type": "user", "timestamp": "2026-12-08T10:00:00.250Z",
         "message": {"role": "user", "content": f"Read the package about {SECRET}"}},
        entry("m1", {"type": "text", "text": f"Reading {SECRET}."}, "00:05.000", input_tokens=100,
              output_tokens=20, cache_read_input_tokens=1000, cache_creation_input_tokens=50),
        entry("m2", {"type": "thinking", "thinking": f"about {SECRET}"}, "00:09.000", input_tokens=10,
              output_tokens=1, cache_read_input_tokens=2000, cache_creation_input_tokens=0),
        entry("m2", {"type": "tool_use", "id": "toolu_a", "name": "Read",
                     "input": {"file_path": f"/work/{SECRET}/plan.md"}}, "00:10.000", input_tokens=10,
              output_tokens=1, cache_read_input_tokens=2000, cache_creation_input_tokens=0),
        entry("m2", {"type": "tool_use", "id": "toolu_b", "name": "Bash", "input": {"command": f"cat {SECRET}"}},
              "00:11.000", input_tokens=10, output_tokens=300, cache_read_input_tokens=2000,
              cache_creation_input_tokens=0),
        result("toolu_a", "00:12.000"),
        result("toolu_b", "00:13.000"),
        entry("m3", {"type": "text", "text": text}, "12:34.900", input_tokens=5, output_tokens=40,
              cache_read_input_tokens=3000, cache_creation_input_tokens=0),
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


def test_a_transcript_is_counted_once_per_message_id(worker_tree, tmp_path):
    """#893: parallel tool calls share their response's message id and repeat its usage, so the
    counters count responses, not entries, and take each response's largest count per field."""
    package = prepared()
    text = text_result(package)
    transcript = tmp_path / "agent-counted.jsonl"
    counted_transcript(transcript, text)
    output = subagent_exchange.read_output(str(transcript))
    assert output.text == text == subagent_exchange.read_result(str(transcript))
    assert output.usage() == COUNTED
    # Counted per entry instead, the same file holds five responses and 1 + 1 + 300 output tokens for m2.
    entries = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert sum(entry["type"] == "assistant" for entry in entries) == 5
    assert sum(entry["message"]["usage"]["output_tokens"] for entry in entries if entry["type"] == "assistant") == 362


def test_a_result_file_and_a_codex_rollout_yield_no_counters(worker_tree, tmp_path):
    """#893: only a Claude Code transcript names responses to count; anything else records none."""
    package = prepared()
    text = text_result(package)
    plain = tmp_path / "result.md"
    plain.write_bytes(text.encode("utf-8"))
    assert subagent_exchange.read_output(str(plain)).usage() is None
    codex = tmp_path / "rollout-2026-12-08T10-00-00-x.jsonl"
    codex.write_text("\n".join(json.dumps(line) for line in [
        {"timestamp": "2026-12-08T10:00:00Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": []}},
        {"timestamp": "2026-12-08T10:00:09Z", "type": "event_msg",
         "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 7, "output_tokens": 9}}}},
        {"timestamp": "2026-12-08T10:00:10Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}},
    ]) + "\n", encoding="utf-8")
    output = subagent_exchange.read_output(str(codex))
    assert output.text == text and output.usage() is None
    assert validate_result(package.contract.model_dump(mode="json"), output.text).valid


def test_odd_transcript_entries_count_nothing_and_break_nothing(worker_tree, tmp_path):
    """A transcript is a file anyone can write: an entry of another shape is skipped, a count that
    is no count adds nothing, a huge one is capped, and a model that is no model id is not kept."""
    from src import transcript_usage

    def assistant(message_id, usage, model=MODEL, content=(), **extra):
        return {"type": "assistant", "message": {"id": message_id, "model": model, "usage": usage,
                                                 "content": list(content)}, **extra}

    transcript = tmp_path / "agent-odd.jsonl"
    records = [
        7, ["a list"], {"type": "assistant", "message": "not an object"},
        {"type": "assistant", "message": {"id": ["odd"], "usage": {"output_tokens": 99}}},  # no usable id
        {"type": "assistant", "message": {"usage": {"output_tokens": 99}}},  # no id at all
        assistant("a", ["not", "an", "object"], timestamp="2026-12-08T10:00:00"),  # no zone: no time
        assistant("b", {"input_tokens": -5, "output_tokens": 2.5, "cache_read_input_tokens": True,
                        "cache_creation_input_tokens": "9"}, model={"name": MODEL}, timestamp="yesterday"),
        assistant("c", {"input_tokens": 10 ** 30, "output_tokens": 3}, model=f"src/{SECRET}/model.py",
                  content=[{"type": "tool_use", "name": "Read"}, {"type": "tool_use", "name": "Read"}, "text", 5],
                  timestamp=1765188000),
        assistant("d", {"output_tokens": 4}, model=f"about {SECRET}", content="not a list"),
        {"type": "assistant", "message": {"id": "e", "content": [{"type": "text", "text": "task: final"}]}},
    ]
    transcript.write_text("\n".join(json.dumps(record) for record in records) + "\nnot json\n", encoding="utf-8")
    output = subagent_exchange.read_output(str(transcript))
    assert output.text == "task: final"
    counted = {"responses": 5, "input_tokens": transcript_usage.MAX_COUNT, "output_tokens": 7,
               "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "tool_calls": 2,
               "model": MODEL, "duration_s": None}
    assert output.usage() == counted
    assert transcript_usage.is_usage(output.usage()) and SECRET not in json.dumps(output.usage())
    # A line nested too deeply to parse is skipped like one that is no JSON.
    lines = transcript.read_text(encoding="utf-8").splitlines()
    assert transcript_usage.usage_of(lines + ["[" * 100_000]) == counted
    # Without one usable model id the counters name none, and a transcript without a response has none.
    for record in records:
        if isinstance(record, dict) and isinstance(record.get("message"), dict) and record["message"].get("id") == "a":
            record["message"]["model"] = None
    transcript.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    assert subagent_exchange.read_output(str(transcript)).usage()["model"] is None
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "start"}}) + "\n"
                          + json.dumps({"type": "result", "text": "task: x"}) + "\n", encoding="utf-8")
    assert transcript_usage.usage_of(transcript.read_text(encoding="utf-8").splitlines()) is None


@pytest.mark.parametrize("change", [{"responses": -1}, {"responses": True}, {"output_tokens": 1.5},
                                    {"tool_calls": 10 ** 12 + 1}, {"model": "two words"}, {"model": "a/b"},
                                    {"model": 5}, {"duration_s": "60"}, {"extra": 1}])
def test_only_counters_of_the_counted_form_are_usage(change):
    """The form a store holds a record to: exactly the counted fields, counts within the cap."""
    from src import transcript_usage

    assert transcript_usage.is_usage(COUNTED) and transcript_usage.is_usage({**COUNTED, "model": None,
                                                                         "duration_s": None})
    assert not transcript_usage.is_usage({**COUNTED, **change})
    assert not transcript_usage.is_usage({key: value for key, value in COUNTED.items() if key != "model"})
    assert not transcript_usage.is_usage(None) and not transcript_usage.is_usage(list(COUNTED))

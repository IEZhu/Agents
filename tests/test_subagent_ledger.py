"""Tier ledger: routing facts and counters without task text, its default, rotation, failure isolation, the report."""
import datetime as dt
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from src.engine import model_catalogs, subagent_ledger
from src.engine.subagent_validation import assess_result
from tests.test_subagent import prepared, report, worker_tree  # noqa: F401

SECRET_TASK = "Rename helper in classified-project-x"


@pytest.fixture(autouse=True)
def catalogs(monkeypatch):
    monkeypatch.delenv("AGENTS_SUBAGENT_TIERING", raising=False)
    monkeypatch.setattr(model_catalogs, "codex_models", lambda path=None: ["gpt-6-luna", "gpt-6.1-sol"])


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "data/subagent-tiers/ledger.jsonl"
    monkeypatch.setattr(subagent_ledger, "ledger_path", lambda: path)
    monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", "1")
    return path


def test_on_by_default_and_off_when_set_to_zero(worker_tree, ledger, monkeypatch):
    """The owner's decision of 2026-12-23 (#893): the ledger records unless it is turned off."""
    monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", "0")
    subagent_ledger.record_prepared(prepared(complexity="low", client="codex"))
    assert not ledger.exists()
    monkeypatch.delenv("AGENTS_SUBAGENT_LEDGER")
    subagent_ledger.record_prepared(prepared(complexity="low", client="codex"))
    assert [line["event"] for line in lines(ledger)] == ["prepared"]


def lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_records_routing_facts_without_task_text(worker_tree, ledger):
    package = prepared(complexity="low", client="codex", task=SECRET_TASK, task_id="classified-project-x")
    subagent_ledger.record_prepared(package)
    value = report(package, "failed")
    subagent_ledger.record_validation(assess_result(package.contract.model_dump(), value)[1])
    text = ledger.read_text(encoding="utf-8")
    assert "classified" not in text and "Rename" not in text
    prepared_line, validated_line = lines(ledger)
    assert prepared_line["event"] == "prepared" and prepared_line["task"] == validated_line["task"]
    assert {key: prepared_line[key] for key in ("client", "complexity", "tier", "requested_tier", "model",
                                                "reasoning_effort", "source", "floor_reasons", "attempt_id")} == {
        "client": "codex", "complexity": "low", "tier": "light", "requested_tier": "light",
        "model": "gpt-6-luna", "reasoning_effort": "medium", "source": "catalog", "floor_reasons": [],
        "attempt_id": "1"}
    assert {key: validated_line[key] for key in ("event", "valid", "status", "failed_checks", "escalation",
                                                 "escalation_reason")} == {
        "event": "validated", "valid": True, "status": "failed", "failed_checks": 0,
        "escalation": "standard", "escalation_reason": "status_failed"}
    if sys.platform != "win32":
        assert stat.S_IMODE(ledger.stat().st_mode) == 0o600
        assert stat.S_IMODE(ledger.parent.stat().st_mode) == 0o700


def test_untiered_work_is_not_recorded(worker_tree, ledger):
    package = prepared()
    subagent_ledger.record_prepared(package)
    subagent_ledger.record_validation(assess_result(package.contract.model_dump(), report(package))[1])
    assert not ledger.exists()


def test_rotation_keeps_one_previous_file(ledger, monkeypatch):
    monkeypatch.setattr(subagent_ledger, "LEDGER_MAX_BYTES", 200)
    for index in range(6):
        subagent_ledger.append({"event": "prepared", "attempt_id": str(index)})
    rotated = ledger.with_name("ledger.jsonl.1")
    assert rotated.exists() and ledger.stat().st_size <= 200
    ids = [entry["attempt_id"] for entry in subagent_ledger.read_entries()]
    assert ids == sorted(ids, key=int) and ids[-1] == "5"


def test_write_failures_never_raise(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", "1")
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    monkeypatch.setattr(subagent_ledger, "ledger_path", lambda: blocker / "ledger.jsonl")
    subagent_ledger.append({"event": "prepared"})
    assert "ledger" in caplog.text


def test_read_skips_malformed_lines(ledger):
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"event": "prepared"}\nnot json\n[1]\n', encoding="utf-8")
    assert subagent_ledger.read_entries() == [{"event": "prepared"}]


def entry(event, client="codex", tier="light", model="gpt-6-luna", **extra):
    return {"event": event, "client": client, "tier": tier, "model": model, **extra}


def test_summary_per_client_tier_and_model():
    rows = subagent_ledger.summarize([
        entry("prepared"), entry("prepared"), entry("prepared", tier="standard", model="gpt-6.1-sol"),
        entry("validated", valid=True, status="completed", escalation=None),
        entry("validated", valid=True, status="failed", escalation="standard"),
        entry("validated", valid=False, status=None, escalation="standard"),
        entry("validated", tier="standard", model="gpt-6.1-sol", valid=True, status="completed", escalation=None),
        entry("prepared", client=None, tier="inherit", model=None),
    ])
    assert rows == [
        {"client": "codex", "tier": "light", "model": "gpt-6-luna", "prepared": 2, "validated": 3,
         "accepted": 1, "invalid": 1, "escalations": {"standard": 2}, "recent_acceptance": None},
        {"client": "codex", "tier": "standard", "model": "gpt-6.1-sol", "prepared": 1, "validated": 1,
         "accepted": 1, "invalid": 0, "escalations": {}, "recent_acceptance": None},
        {"client": "unknown", "tier": "inherit", "model": "inherit", "prepared": 1, "validated": 0,
         "accepted": 0, "invalid": 0, "escalations": {}, "recent_acceptance": None},
    ]
    table = subagent_ledger.format_table(rows)
    assert "gpt-6-luna" in table and "standard=2" in table and table.count("\n") == 3


def timed(day, accepted, **extra):
    at = (dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(days=day)).isoformat()
    outcome = {"valid": True, "status": "completed", "escalation": None} if accepted else \
        {"valid": True, "status": "failed", "escalation": "standard"}
    return entry("validated", at=at, **outcome, **extra)


def day_seconds(day):
    return (dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(days=day)).timestamp()


def test_recent_acceptance_follows_a_change_that_the_all_time_share_hides():
    # Forty days of nearly all accepted, then two weeks of mostly escalated after a model change.
    entries = [timed(day, accepted=day % 10 != 0) for day in range(40)]
    entries += [timed(40 + day / 2, accepted=day % 4 == 0) for day in range(28)]
    [row] = subagent_ledger.summarize(entries, now=day_seconds(54))
    all_time = row["accepted"] / row["validated"]
    recent = row["recent_acceptance"]
    assert all_time > 0.6
    assert recent["rate"] < 0.45 < all_time
    assert recent["low"] <= recent["rate"] <= recent["high"]
    assert "%" in subagent_ledger.format_table([row])


def test_recent_acceptance_widens_while_no_outcome_arrives():
    entries = [timed(day, accepted=True) for day in range(30)]
    [fresh] = subagent_ledger.summarize(entries, now=day_seconds(30))
    [quiet] = subagent_ledger.summarize(entries, now=day_seconds(120))
    assert quiet["recent_acceptance"]["rate"] == fresh["recent_acceptance"]["rate"]
    width = lambda row: row["recent_acceptance"]["high"] - row["recent_acceptance"]["low"]
    assert width(quiet) > width(fresh)


def test_an_untimed_validation_counts_but_does_not_move_the_rate():
    entries = [timed(0, accepted=True), entry("validated", valid=True, status="failed", escalation="standard")]
    [row] = subagent_ledger.summarize(entries, now=day_seconds(0))
    assert row["validated"] == 2
    [alone] = subagent_ledger.summarize(entries[:1], now=day_seconds(0))
    assert row["recent_acceptance"] == alone["recent_acceptance"]


def test_report_script_prints_json(ledger):
    subagent_ledger.append(entry("prepared"))
    script = Path(__file__).resolve().parents[1] / "scripts/subagent_tiers_report.py"
    output = subprocess.run([sys.executable, str(script), "--path", str(ledger), "--json"],
                            capture_output=True, text=True, check=True).stdout
    assert json.loads(output)[0]["prepared"] == 1


def test_two_validations_of_one_contract_count_once(worker_tree, ledger):
    """A worker's self-check and the parent's validation are one outcome: the last one counts."""
    package = prepared(complexity="low", client="codex")
    subagent_ledger.record_prepared(package)
    contract = package.contract.model_dump()
    subagent_ledger.record_validation(assess_result(contract, report(package, "failed"))[1])
    subagent_ledger.record_validation(assess_result(contract, report(package))[1])
    entries = subagent_ledger.read_entries()
    assert [entry.get("contract") for entry in entries[1:]] == [package.contract_revision[:16]] * 2
    [row] = subagent_ledger.summarize(entries)
    assert (row["prepared"], row["validated"], row["accepted"], row["escalations"]) == (1, 1, 1, {})


def test_validations_of_different_or_unnamed_contracts_each_count():
    rows = subagent_ledger.summarize([
        entry("validated", contract="a" * 16, valid=True, status="completed", escalation=None),
        entry("validated", contract="b" * 16, valid=False, status=None, escalation="standard"),
        entry("validated", valid=True, status="completed", escalation=None),
        entry("validated", valid=True, status="completed", escalation=None),
        entry("validated", contract=["damaged"], valid=True, status="completed", escalation=None),
    ])
    assert (rows[0]["validated"], rows[0]["accepted"], rows[0]["invalid"]) == (5, 4, 1)


USAGE = {"responses": 3, "input_tokens": 115, "output_tokens": 360, "cache_read_input_tokens": 6000,
         "cache_creation_input_tokens": 50, "tool_calls": 2, "model": "claude-opus-5-5", "duration_s": 754}


def test_a_validation_line_carries_the_counters_and_the_rejection_codes(worker_tree, ledger):
    """#893: what a worker used and why its result was refused, and still nothing of the task."""
    package = prepared(complexity="low", client="codex", task=SECRET_TASK, task_id="classified-project-x")
    contract = package.contract.model_dump()
    invalid = {**report(package), "status": "completed", "remaining_work": ["Rename classified-project-x"],
               "attempt_id": "another"}
    response, outcome = assess_result(contract, invalid)
    assert not response.valid and outcome.rejection_codes == ("identity_mismatch", "completed_incomplete")
    subagent_ledger.record_validation(outcome, usage=USAGE)
    subagent_ledger.record_validation(assess_result(contract, report(package))[1])
    text = ledger.read_text(encoding="utf-8")
    assert "classified" not in text and "Rename" not in text
    rejected, accepted = lines(ledger)
    assert (rejected["valid"], rejected["rejection_codes"]) == (False, ["identity_mismatch", "completed_incomplete"])
    assert rejected["usage"] == USAGE
    # The tier's planned model stays beside the one the transcript names.
    assert (rejected["model"], rejected["usage"]["model"]) == ("gpt-6-luna", "claude-opus-5-5")
    # A valid result read from no transcript: no codes, and no counters instead of zeros.
    assert (accepted["valid"], accepted["rejection_codes"], accepted["usage"]) == (True, [], None)
    # The new fields change no count of the report.
    [row] = subagent_ledger.summarize(lines(ledger))
    assert (row["validated"], row["accepted"], row["invalid"]) == (1, 1, 0)


def test_the_rejection_codes_are_distinct_and_in_the_order_reported(worker_tree):
    package = prepared(complexity="low", client="codex", result_type="review")
    value = report(package)
    value["result"]["findings"] = [{} for _ in range(3)]
    response, outcome = assess_result(package.contract.model_dump(), value)
    assert len(response.errors) > 1 and outcome.rejection_codes == ("missing",)


def test_the_default_is_one_constant_and_it_is_on(worker_tree, ledger, monkeypatch):
    """One constant holds the default the owner decided (#893); a value that is set still decides."""
    assert subagent_ledger.ENABLED_BY_DEFAULT is True
    package = prepared(complexity="low", client="codex")
    outcome = assess_result(package.contract.model_dump(), report(package))[1]
    for written, unset in enumerate((None, "", "  "), start=1):
        monkeypatch.delenv("AGENTS_SUBAGENT_LEDGER", raising=False)
        if unset is not None:
            monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", unset)
        assert subagent_ledger.enabled() is True
        subagent_ledger.record_validation(outcome, usage=USAGE)
        assert len(lines(ledger)) == written and lines(ledger)[-1]["usage"] == USAGE
        monkeypatch.setattr(subagent_ledger, "ENABLED_BY_DEFAULT", False)  # the constant is what decides
        assert subagent_ledger.enabled() is False
        subagent_ledger.record_validation(outcome, usage=USAGE)
        assert len(lines(ledger)) == written
        monkeypatch.setattr(subagent_ledger, "ENABLED_BY_DEFAULT", True)
    for value, expected in (("1", True), ("true", True), ("ON", True), ("yes", True), ("0", False),
                            ("false", False), ("off", False), ("no", False), ("2", False)):
        monkeypatch.setenv("AGENTS_SUBAGENT_LEDGER", value)
        for default in (False, True):  # a set value wins over either default
            monkeypatch.setattr(subagent_ledger, "ENABLED_BY_DEFAULT", default)
            assert subagent_ledger.enabled() is expected, (value, default)


def test_the_reliability_plan_names_the_switch_that_turns_the_ledger_off():
    """#1048: the ledger is on by default (#893), so the privacy shape the plan keeps names the
    switch that turns it off and no longer calls the ledger opt-in."""
    assert subagent_ledger.ENABLED_BY_DEFAULT is True
    plan = (Path(__file__).resolve().parents[1] / "docs" / "delegation-reliability-plan.md").read_text(
        encoding="utf-8")
    [shape] = [" ".join(paragraph.split()) for paragraph in plan.split("\n\n")
               if paragraph.lstrip().startswith("Keep the current privacy shape")]
    assert "opt-in" not in shape
    assert "on by default" in shape and "`AGENTS_SUBAGENT_LEDGER=0`" in shape
    # What the default did not change stays as it was.
    for kept in ("hashed task IDs", "never task text", "a write failure that never fails a tool call"):
        assert kept in shape, kept

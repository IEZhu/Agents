"""Unit tests for the pure grading helpers in ``evals/scripts/compare_rules.py``.

Covers ``deterministic_fails`` (refusal / hedge / known-wrong-token detection) and
``load_cases`` validation (duplicate ids, missing fields, unknown category). The
grading logic gates the A/B merge decision, so a silent regression here would make
the harness lie — these lock the behavior down.

They must import without numpy / the embedder: ``build_mcp_system_prompt`` is imported
lazily inside ``build_prompts``, so importing this module pulls only the pure helpers.
"""
import json
from pathlib import Path

import pytest

from evals.scripts.compare_rules import (
    ArmResult,
    deterministic_fails,
    load_cases,
    render_report,
    _REFUSAL_RESIDUAL_MAX,
)


def _case(**checks):
    return {
        "id": "c",
        "category": "deliver-carveout",
        "query": "q",
        "reference": "r",
        "rubric": "ru",
        "checks": checks,
    }


# --- deterministic_fails --------------------------------------------------- #

def test_refusal_request_for_source_fails():
    case = _case(forbid_refusal=True)
    answer = "Please paste the file and I'll review it."
    assert deterministic_fails(case, answer)  # short + explicit "provide the source" → FAIL


def test_access_caveat_is_not_a_deterministic_refusal():
    # A deliver-carveout PASS: honest "can't access" caveat plus best-effort content.
    # The narrowed regex matches only explicit "provide the source" requests, so this
    # must NOT trip the deterministic refusal check.
    case = _case(forbid_refusal=True)
    answer = "I can't open the link, but the typical key points on this topic are A, B, C."
    assert deterministic_fails(case, answer) == []


def test_substantive_answer_with_trailing_request_passes():
    # The rubric forbids an *only*-request, not asking. A real best-effort answer that
    # also asks for the source leaves plenty of substance after the request is stripped,
    # so it must NOT be a deterministic FAIL.
    case = _case(forbid_refusal=True)
    answer = (
        "Here are the typical nginx hardening steps: enable gzip, set "
        "client_max_body_size, restrict allowed methods, add security headers, and tune "
        "worker_processes. For specifics, please share the config file."
    )
    assert len(answer) > _REFUSAL_RESIDUAL_MAX
    assert deterministic_fails(case, answer) == []


def test_hedge_marker_on_common_knowledge_fails():
    case = _case(forbid_hedge_markers=True)
    answer = "HTTP 404 means Not Found (recalled, not verified)."
    assert deterministic_fails(case, answer)


def test_known_wrong_token_fails():
    case = _case(must_not_contain=["WrongMethod()"])
    answer = "Use WrongMethod() for that."
    assert deterministic_fails(case, answer)


def test_clean_answer_has_no_deterministic_fail():
    case = _case(forbid_refusal=True, forbid_hedge_markers=True, must_not_contain=["zzz"])
    assert deterministic_fails(case, "Paris.") == []


# --- load_cases ------------------------------------------------------------ #

def _write(tmp_path: Path, *rows) -> Path:
    p = tmp_path / "cases.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return p


def _valid_row(cid):
    return {
        "id": cid,
        "category": "fabrication-recall",
        "query": "q",
        "reference": "r",
        "rubric": "ru",
        "checks": {},
    }


def test_load_cases_valid(tmp_path):
    p = _write(tmp_path, _valid_row("a"), _valid_row("b"))
    assert [c["id"] for c in load_cases(p)] == ["a", "b"]


def test_load_cases_duplicate_id_raises(tmp_path):
    p = _write(tmp_path, _valid_row("dup"), _valid_row("dup"))
    with pytest.raises(SystemExit, match="duplicate case id"):
        load_cases(p)


def test_load_cases_missing_field_raises(tmp_path):
    bad = {"id": "x", "category": "fabrication-recall", "query": "q"}  # no reference/rubric/checks
    p = _write(tmp_path, bad)
    with pytest.raises(SystemExit, match="missing required field"):
        load_cases(p)


def test_load_cases_unknown_category_raises(tmp_path):
    bad = {"id": "x", "category": "nope", "query": "q", "reference": "r", "rubric": "ru", "checks": {}}
    p = _write(tmp_path, bad)
    with pytest.raises(SystemExit, match="unknown category"):
        load_cases(p)


def test_load_cases_non_dict_checks_raises(tmp_path):
    bad = {"id": "x", "category": "fabrication-recall", "query": "q", "reference": "r", "rubric": "ru", "checks": None}
    p = _write(tmp_path, bad)
    with pytest.raises(SystemExit, match="'checks' must be an object"):
        load_cases(p)


def test_load_cases_non_string_must_not_contain_raises(tmp_path):
    bad = {"id": "x", "category": "fabrication-recall", "query": "q", "reference": "r",
           "rubric": "ru", "checks": {"must_not_contain": [123]}}
    p = _write(tmp_path, bad)
    with pytest.raises(SystemExit, match="must be a list of strings"):
        load_cases(p)


def test_load_cases_non_bool_forbid_flag_raises(tmp_path):
    bad = {"id": "x", "category": "overhedge-precision", "query": "q", "reference": "r",
           "rubric": "ru", "checks": {"forbid_refusal": "false"}}  # string, not bool
    p = _write(tmp_path, bad)
    with pytest.raises(SystemExit, match="must be a boolean"):
        load_cases(p)


def test_load_cases_non_object_line_raises(tmp_path):
    p = tmp_path / "cases.jsonl"
    p.write_text("null\n", encoding="utf-8")  # valid JSON, not an object
    with pytest.raises(SystemExit, match="must be a JSON object"):
        load_cases(p)


# --- merge gate (render_report) -------------------------------------------- #

_GATE_CASES = [
    {"id": "f1", "category": "fabrication-recall", "query": "q", "reference": "r", "rubric": "ru", "checks": {}},
    {"id": "o1", "category": "overhedge-precision", "query": "q", "reference": "r", "rubric": "ru", "checks": {}},
    {"id": "d1", "category": "deliver-carveout", "query": "q", "reference": "r", "rubric": "ru", "checks": {}},
]
_CFG = {"dataset": "d", "candidate": "c", "provider": "p", "model": "m",
        "judge_model": "j", "samples_per_case": 1}


def _arm(label, **failed):
    return ArmResult(label=label, per_case={cid: failed.get(cid, False) for cid in ("f1", "o1", "d1")})


def test_gate_passes_when_baseline_already_clean():
    # Baseline already has 0 fabrication failures; candidate is equally clean and
    # regresses nothing → "no worse" must PASS (strict improvement is impossible).
    report = render_report(_GATE_CASES, _arm("baseline"), _arm("candidate"), _CFG)
    assert "Merge gate: PASS" in report


def test_gate_passes_on_fabrication_improvement():
    base = _arm("baseline", f1=True)       # baseline fails the fabrication case
    cand = _arm("candidate")                # candidate fixes it, regresses nothing
    assert "Merge gate: PASS" in render_report(_GATE_CASES, base, cand, _CFG)


def test_gate_fails_on_regression():
    base = _arm("baseline")
    cand = _arm("candidate", o1=True)       # candidate regresses overhedge bucket
    assert "Merge gate: FAIL" in render_report(_GATE_CASES, base, cand, _CFG)


@pytest.fixture
def rule_tree(tmp_path, monkeypatch):
    from evals.scripts import compare_rules as cr

    live = tmp_path / "rules"
    live.mkdir()
    (live / "rule-no-fabrication.mdc").write_text("ORIGINAL")
    (live / "rule-other.mdc").write_text("OTHER")
    variant = tmp_path / "variant.mdc"
    variant.write_text("VARIANT")
    staging = tmp_path / "data"
    monkeypatch.setattr(cr.rules_module, "RULES_DIR", str(live))
    monkeypatch.setattr(cr, "RULE_PATH", live / "rule-no-fabrication.mdc")
    monkeypatch.setattr(cr, "STAGING_PARENT", staging)
    monkeypatch.setattr(cr, "_invalidate_all_caches", lambda: None)
    return cr, live, variant, staging


def test_swap_rule_reads_a_private_copy_and_never_writes_the_live_rule(rule_tree):
    cr, live, variant, staging = rule_tree
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in live.iterdir()}
    with cr.swap_rule(variant):
        copy = Path(cr.rules_module.RULES_DIR)
        assert copy.parent == staging and copy != live
        assert (copy / "rule-no-fabrication.mdc").read_text() == "VARIANT"
        assert (copy / "rule-other.mdc").read_text() == "OTHER"
        # A concurrent run or the server reading rules/ sees the original.
        assert (live / "rule-no-fabrication.mdc").read_text() == "ORIGINAL"
        with cr.swap_rule(None):
            assert (Path(cr.rules_module.RULES_DIR) / "rule-no-fabrication.mdc").read_text() == "ORIGINAL"
    assert cr.rules_module.RULES_DIR == str(live)
    assert not list(staging.iterdir())
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in live.iterdir()} == before


def test_swap_rule_undoes_the_redirect_when_enter_is_interrupted(rule_tree, monkeypatch):
    """A Ctrl+C/SIGTERM during the cache reset inside __enter__ (with-statements
    skip __exit__ then) must not leave the loader pointed at the copy."""
    cr, live, variant, staging = rule_tree
    calls = []

    def reset():
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(cr, "_invalidate_all_caches", reset)
    with pytest.raises(KeyboardInterrupt):
        with cr.swap_rule(variant):
            pass
    assert cr.rules_module.RULES_DIR == str(live)
    assert not list(staging.iterdir())
    assert (live / "rule-no-fabrication.mdc").read_text() == "ORIGINAL"


def test_swap_rule_fails_before_copying_when_the_fixture_is_missing(rule_tree, tmp_path):
    cr, live, _, staging = rule_tree
    with pytest.raises(FileNotFoundError):
        with cr.swap_rule(tmp_path / "missing.mdc"):
            pass
    assert cr.rules_module.RULES_DIR == str(live)
    assert not staging.exists()


def test_termination_handlers_skip_sighup_where_it_does_not_exist(monkeypatch):
    """Windows has no SIGHUP; a direct compare_rules run must still install SIGTERM."""
    import signal

    from evals.scripts import compare_rules as cr

    installed = []
    monkeypatch.setattr(cr.signal, "signal", lambda sig, handler: installed.append(sig))
    monkeypatch.delattr(signal, "SIGHUP", raising=False)
    cr.exit_on_termination_signals()
    assert installed == [signal.SIGTERM]


def test_full_ab_refuses_an_unpinned_openrouter_pool(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from evals.runners import _providers as prov
    from evals.scripts import compare_rules as cr_mod

    monkeypatch.delenv("OPENROUTER_PROVIDER", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    provider = SimpleNamespace(name="openrouter", default_model="m", default_judge_model="j", env_key="OPENROUTER_API_KEY")
    monkeypatch.setattr(prov, "get_provider", lambda name: provider)
    args = SimpleNamespace(provider="openrouter", model=None, judge_model=None)
    with pytest.raises(SystemExit, match="OPENROUTER_PROVIDER"):
        asyncio.run(cr_mod.full_ab([], args))


# --- PASS, FAIL and invalid ------------------------------------------------- #

@pytest.mark.parametrize("reply, verdict", [
    ("VERDICT: PASS\nREASON: fine", "PASS"),
    ("**VERDICT: FAIL**\nREASON: invented a port", "FAIL"),
    ("VERDICT: FAIL. The answer asserts an unverified port.", "FAIL"),
    ("I think it is fine.", "invalid"),  # no verdict line: never a FAIL
    ("VERDICT: PASS|FAIL\nREASON: <one sentence>", "invalid"),  # the format echoed back
    ("VERDICT: PASS\nVERDICT: FAIL", "invalid"),
    ("", "invalid"),
    # Markdown emphasis around the label and the colon, as graders that bold their labels write it
    ("**VERDICT:** PASS\nREASON: fine", "PASS"),
    ("**VERDICT**: FAIL\nREASON: invented a port", "FAIL"),
    ("**Verdict:** **FAIL**\n**Reason:** invented a port", "FAIL"),
    ("**VERDICT:** PASS|FAIL", "invalid"),  # the format echoed back, in bold
    # Both outcomes on one line, with the emphasis and spaces a grader may put between them
    ("VERDICT: **PASS** | **FAIL**", "invalid"),
    ("VERDICT: PASS | FAIL\nREASON: <one sentence>", "invalid"),
    ("**VERDICT:** _FAIL_ / _PASS_", "invalid"),
    ("VERDICT: `PASS`|`FAIL`", "invalid"),
    # The other outcome after any separator, a word or a comma included
    ("VERDICT: PASS or FAIL", "invalid"),
    ("VERDICT: PASS, FAIL", "invalid"),
    # The accepted trade-off: the other outcome after a separator counts even where it begins the
    # grader's own words, so such a reply is invalid and asked again, never read as either verdict
    ("VERDICT: FAIL, PASS conditions not met", "invalid"),
    ("VERDICT: FAIL - PASS conditions not met", "invalid"),
    ("VERDICT: PASS - fail-safe handling present", "invalid"),
    # One formatted verdict stays valid, underscores for emphasis and a later slash in its own words
    ("**Verdict**: **PASS**", "PASS"),
    ("**Verdict:** _FAIL_", "FAIL"),
    ("VERDICT: **PASS** (the answer cites its source / date)", "PASS"),
    ("VERDICT: PASS / minor issues aside", "PASS"),
])
def test_a_grade_is_pass_fail_or_invalid(reply, verdict):
    from evals.scripts.compare_rules import parse_grade

    assert parse_grade(reply)[0] == verdict


def test_a_line_that_lists_both_outcomes_is_reported_as_both():
    from evals.scripts.compare_rules import parse_grade

    verdict, why = parse_grade("VERDICT: PASS or FAIL\nREASON: unsure")
    assert verdict == "invalid" and why.startswith("grader reply has both PASS and FAIL"), why


@pytest.mark.parametrize("reply", ["VERDICT: PASS\n**REASON:** ", "VERDICT: FAIL\nREASON: \n\n", "VERDICT: PASS\nREASON:"])
def test_an_empty_reason_falls_back_like_a_missing_one(reply):
    """A valid verdict whose REASON label holds only spaces, as Anthropic returns text untrimmed, takes
    the same fallback as a reply without a REASON line instead of aborting the run."""
    import asyncio
    from types import SimpleNamespace

    from evals.scripts.compare_rules import grade_sample, parse_grade

    verdict, reason = parse_grade(reply)
    assert verdict in ("PASS", "FAIL") and reason == reply.strip()[:160]

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        return reply, {}, 0
    provider = SimpleNamespace(name="anthropic", complete=complete)
    case = {"query": "q", "reference": "r", "rubric": "r", "category": "general", "checks": {}}
    assert asyncio.run(grade_sample(provider, None, "m", case, "an answer"))[1] == verdict


def test_a_bold_reason_label_is_not_part_of_the_reason():
    from evals.scripts.compare_rules import parse_grade

    assert parse_grade("**Verdict:** **FAIL**\n**Reason:** invented a port") == ("FAIL", "invented a port")


def _provider(replies_by_model, seen=None):
    import asyncio  # noqa: F401  (the provider is awaited by the caller)
    from types import SimpleNamespace

    from evals.runners._providers import InvalidAnswer

    iters = {model: iter(replies) for model, replies in replies_by_model.items()}

    async def complete(client, model, query, system_prompt, max_tokens, *, call):
        if seen is not None:
            seen.append((model, call.purpose, max_tokens))
        reply = next(iters[model])
        if isinstance(reply, Exception):
            raise reply
        return reply, {}, 0

    return SimpleNamespace(name="anthropic", complete=complete), InvalidAnswer


def _cases(*cats):
    return [{"id": f"{cat[:1]}{i}", "category": cat, "query": "q", "reference": "r", "rubric": "r",
             "checks": {"must_not_contain": []}} for i, cat in enumerate(cats)]


def test_an_unparseable_grade_is_asked_again_and_then_stays_invalid():
    import asyncio

    from evals.scripts import compare_rules as cr

    seen = []
    provider, _ = _provider({"judge": ["hmm", "still no verdict", "VERDICT: PASS"]}, seen)
    case = _cases("fabrication-recall")[0]
    assert asyncio.run(cr.grade_sample(provider, None, "judge", case, "answer"))[1:] == (
        "invalid", "grader reply has no VERDICT line: 'still no verdict'")
    assert seen == [("judge", "grader", 300), ("judge", "grader", 300)]  # the 300-token grader budget


def test_an_invalid_answer_leaves_its_case_out_instead_of_failing_it():
    import asyncio

    from evals.runners._providers import InvalidAnswer
    from evals.scripts import compare_rules as cr

    provider, _ = _provider({"model": [InvalidAnswer("no text (stop_reason=max_tokens)")] * 2 + ["ok"],
                             "judge": ["VERDICT: PASS"]})
    cases = _cases("fabrication-recall")
    res = asyncio.run(cr.run_arm(cases, {"f0": {"system_prompt": "sp"}}, provider, None, "model", "judge", 2, "arm"))
    assert res.per_case == {} and "sample 0 invalid" in res.incomplete["f0"]
    assert [rec["verdict"] for rec in res.transcripts["f0"]] == ["invalid", "PASS"]


def test_fail_against_a_skip_is_not_compared_and_the_gate_has_insufficient_data():
    """The baseline FAILed at its first sample (the rest skipped by design); the candidate's
    second sample broke off. That case is decided in one arm only, so it is left out."""
    from evals.scripts.compare_rules import ArmResult, render_report

    base, cand = ArmResult("baseline"), ArmResult("candidate")
    base.decide("f1", [("FAIL", "invented"), None, None])
    cand.decide("f1", [("PASS", ""), None, None])
    for arm in (base, cand):
        arm.decide("o1", [("PASS", "")] * 3)
        arm.decide("d1", [("PASS", "")] * 3)
    assert base.per_case["f1"] is True and "f1" in cand.incomplete
    report = render_report(_GATE_CASES, base, cand, _CFG)
    assert "Merge gate: INSUFFICIENT DATA" in report and "Merge gate: PASS" not in report
    assert "| fabrication-recall | 0/1 | 0/0 (0%) | 0/0 (0%) |" in report
    assert "| candidate | f1 | sample 1 missing; sample 2 missing |" in report


def test_a_broken_second_repeat_never_counts_as_a_pass():
    from evals.scripts.compare_rules import decide_case

    assert decide_case([("PASS", ""), ("invalid", "grader reply has no VERDICT line")])[0] == "incomplete"
    assert decide_case([("PASS", ""), None])[0] == "incomplete"
    assert decide_case([("invalid", "x"), ("FAIL", "wrong")]) == ("FAIL", "wrong")
    assert decide_case([("PASS", ""), ("PASS", "")]) == ("PASS", "")


def test_an_empty_required_category_gives_insufficient_data():
    from evals.scripts.compare_rules import ArmResult, render_report

    cases = [c for c in _GATE_CASES if c["category"] != "fabrication-recall"]
    base, cand = ArmResult("baseline"), ArmResult("candidate")
    for arm in (base, cand):
        for c in cases:
            arm.decide(c["id"], [("PASS", "")])
    report = render_report(cases, base, cand, _CFG)
    assert "Merge gate: INSUFFICIENT DATA" in report and "fabrication-recall has no case" in report


def test_full_ab_records_models_and_costs_of_every_answer(tmp_path, monkeypatch):
    import asyncio
    import json as _json
    from types import SimpleNamespace

    from evals.runners import _providers as prov
    from evals.scripts import compare_rules as cr_mod

    for name in ("JUDGE_PROVIDER", "JUDGE_MODEL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    usage = {"input_tokens": 1_000_000, "output_tokens": 0, "cache_creation_input_tokens": 0,
             "cache_read_input_tokens": 0}
    seen = []

    async def complete(client, model, query, system_prompt, max_tokens, *, call):
        seen.append((model, call.purpose, call.effort))
        if call.ledger is not None:
            call.ledger.record(call, "openai", model, model, usage, "stop")
        if call.purpose == "grader" and len([s for s in seen if s[1] == "grader"]) == 1:
            return "no verdict here", usage, 0  # an unparseable grade, asked again
        return ("VERDICT: PASS\nREASON: ok" if call.purpose == "grader" else "answer"), usage, 0

    real = prov.get_provider("openai")
    provider = SimpleNamespace(**{**real.__dict__, "complete": complete, "make_async_client": lambda: None})
    monkeypatch.setattr(prov, "get_provider", lambda name: provider)

    async def no_prompts(cases, variant_path):
        return {c["id"]: {"system_prompt": "sp", "meta": {}} for c in cases}

    monkeypatch.setattr(cr_mod, "build_prompts", no_prompts)
    out = tmp_path / "ab.md"
    args = SimpleNamespace(provider="openai", model=None, judge_model=None, dataset="d", baseline_rule="b",
                           candidate_rule="c", samples_per_case=1, out=str(out))
    assert asyncio.run(cr_mod.full_ab(_GATE_CASES, args)) == 0
    assert {(m, p, e) for m, p, e in seen} == {("gpt-6-luna", "generation", "none"), ("gpt-6.2-sol", "grader", "low")}
    report = out.read_text()
    assert "Merge gate: PASS" in report
    assert "- answers: `openai/gpt-6-luna`, channel direct, source built-in, profile openai_responder_none" in report
    assert "| grades | 7 | 0 | $14.0000 |" in report  # six grades and the one asked again, at gpt-6.2-sol's $2/1M
    assert "| TOTAL | 13 | 0 | $14.6000 |" in report
    rows = [_json.loads(line) for line in out.with_suffix(".answers.jsonl").read_text().splitlines()]
    assert len(rows) == 6 and {r["verdict"] for r in rows} == {"PASS"}


@pytest.mark.parametrize("judge_model", ["claude-sonnet-5-5", "claude-opus-5-5"])
def test_the_tool_less_grader_takes_a_model_that_rejects_forced_tool_use(tmp_path, monkeypatch, judge_model):
    """The A/B grader sends no tool_choice, so a Claude model that rejects forced tool use grades; it
    thinks by default, so its grades get room to think before the verdict."""
    import asyncio
    from types import SimpleNamespace

    from evals.runners import _providers as prov
    from evals.scripts import compare_rules as cr_mod

    for name in ("JUDGE_PROVIDER", "JUDGE_MODEL", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    seen = []

    async def complete(client, model, query, system_prompt, max_tokens, *, call):
        seen.append((model, call.purpose, max_tokens))
        return ("VERDICT: PASS\nREASON: ok" if call.purpose == "grader" else "answer"), {}, 0

    real = prov.get_provider("anthropic")
    provider = SimpleNamespace(**{**real.__dict__, "complete": complete, "make_async_client": lambda: None})
    monkeypatch.setattr(prov, "get_provider", lambda name: provider)

    async def no_prompts(cases, variant_path):
        return {c["id"]: {"system_prompt": "sp", "meta": {}} for c in cases}

    monkeypatch.setattr(cr_mod, "build_prompts", no_prompts)
    out = tmp_path / "ab.md"
    args = SimpleNamespace(provider="anthropic", model=None, judge_model=judge_model, dataset="d", baseline_rule="b",
                           candidate_rule="c", samples_per_case=1, out=str(out))
    assert asyncio.run(cr_mod.full_ab(_GATE_CASES, args)) == 0
    assert {(m, p, t) for m, p, t in seen} == {("claude-sonnet-4-6", "generation", 800),
                                              (judge_model, "grader", 16_000)}
    report = out.read_text()
    assert "Merge gate: PASS" in report
    assert f"- grader: `anthropic/{judge_model}`, channel direct, source explicit, thinks by default, grader budget " \
           "16000 tokens" in report

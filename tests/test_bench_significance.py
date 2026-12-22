"""Unit tests for the bench significance analyzer math.

The decision gate (binomial p, Wilson CI, paired McNemar) is only trustworthy
if the statistics are correct, so these pin known closed-form values.
"""
from __future__ import annotations

import pytest

from evals.scripts.bench_significance import (
    analyze,
    analyze_margins,
    binom_two_sided_p,
    paired_compare,
    paired_margins,
    wilcoxon_signed_rank,
    wilson_ci,
    _query_margin,
    _rules_state,
)


def _cs(left, right):
    """Build a criterion_scores dict from two 5-tuples (helpfulness…intent_fit)."""
    keys = ["helpfulness", "correctness", "depth", "structure", "intent_fit"]
    d = {}
    for i, k in enumerate(keys):
        d["left_" + k] = left[i]
        d["right_" + k] = right[i]
    return d


def _mrun(query, l1, r1, l2, r2, final="tie"):
    """A run with pos1 (left=vanilla,right=mcp) and pos2 (left=mcp,right=vanilla)."""
    return {"query": query, "verdict": {
        "final": final,
        "pos1": {"criterion_scores": _cs(l1, r1)},
        "pos2": {"criterion_scores": _cs(l2, r2)},
    }}


def _run(query: str, final: str, *, rules_loaded=None) -> dict:
    meta = {}
    if rules_loaded is not None:
        meta["rules_loaded"] = rules_loaded
    return {"query": query, "verdict": {"final": final}, "mcp": {"mcp_meta": meta}}


class TestBinomTwoSided:
    def test_all_one_side_is_symmetric_tail(self):
        # Only X=0 and X=10 are as-unlikely-as the observed X=0 → 2 * 0.5^10.
        assert binom_two_sided_p(0, 10) == 2 * (0.5 ** 10)

    def test_dead_center_is_one(self):
        # X=5 of 10 is the single most likely outcome ⇒ every outcome qualifies.
        assert binom_two_sided_p(5, 10) == 1.0

    def test_matches_known_eval_value(self):
        # 4 mcp vs 11 vanilla, n=15 decisive → the 0.1185 the report showed.
        assert round(binom_two_sided_p(4, 15), 4) == 0.1185

    def test_zero_trials_is_one(self):
        assert binom_two_sided_p(0, 0) == 1.0


class TestWilson:
    def test_symmetric_center(self):
        lo, hi = wilson_ci(5, 10)
        assert abs((lo + hi) / 2 - 0.5) < 1e-9   # 50% point estimate ⇒ symmetric
        assert round(lo, 3) == 0.237
        assert round(hi, 3) == 0.763

    def test_lower_bound_clears_half_when_dominant(self):
        lo, hi = wilson_ci(18, 20)
        assert lo > 0.5            # decision-gate PASS shape
        assert hi <= 1.0

    def test_zero_trials_guarded(self):
        assert wilson_ci(0, 0) == (0.0, 0.0)


class TestRulesState:
    def test_on_when_any_loaded(self):
        runs = [_run("q1", "mcp", rules_loaded=["honest-uncertainty"]), _run("q2", "tie", rules_loaded=[])]
        assert _rules_state(runs) == "ON"

    def test_off_when_all_empty(self):
        runs = [_run("q1", "mcp", rules_loaded=[]), _run("q2", "tie", rules_loaded=[])]
        assert _rules_state(runs) == "OFF"

    def test_unknown_when_field_absent(self):
        runs = [_run("q1", "mcp"), _run("q2", "tie")]
        assert _rules_state(runs) == "unknown"


class TestAnalyze:
    def test_counts_share_and_rules(self):
        report = {
            "config": {"model": "m"},
            "runs": [
                _run("q1", "mcp", rules_loaded=["r"]),
                _run("q2", "mcp", rules_loaded=["r"]),
                _run("q3", "vanilla", rules_loaded=["r"]),
                _run("q4", "tie", rules_loaded=["r"]),
            ],
        }
        s = analyze(report)
        assert (s["mcp"], s["vanilla"], s["ties"]) == (2, 1, 1)
        assert s["decisive"] == 3
        assert abs(s["mcp_decisive_share"] - 2 / 3) < 1e-9
        assert s["rules"] == "ON"


class TestPairedCompare:
    def test_gains_losses_and_mcnemar(self):
        base = {"runs": [_run("q1", "vanilla"), _run("q2", "mcp"), _run("q3", "vanilla"), _run("q4", "tie")]}
        other = {"runs": [_run("q1", "mcp"), _run("q2", "mcp"), _run("q3", "vanilla"), _run("q4", "mcp")]}
        c = paired_compare(base, other)
        assert c["paired_n"] == 4
        assert c["base_mcp_wins"] == 1
        assert c["other_mcp_wins"] == 3
        assert c["gains"] == 2          # q1 van→mcp, q4 tie→mcp
        assert c["losses"] == 0
        assert c["net"] == 2
        assert c["discordant"] == 2
        assert c["mcnemar_p"] == binom_two_sided_p(0, 2)   # == 0.5

    def test_join_excludes_non_overlapping_queries(self):
        base = {"runs": [_run("q1", "mcp"), _run("q2", "vanilla")]}
        other = {"runs": [_run("q1", "mcp"), _run("q3", "mcp")]}  # q3 only here, q2 only there
        c = paired_compare(base, other)
        assert c["paired_n"] == 1       # only q1 is in both
        assert c["gains"] == 0 and c["losses"] == 0

    def test_regression_direction(self):
        base = {"runs": [_run("q1", "mcp"), _run("q2", "mcp")]}
        other = {"runs": [_run("q1", "vanilla"), _run("q2", "mcp")]}
        c = paired_compare(base, other)
        assert c["gains"] == 0
        assert c["losses"] == 1         # q1 mcp→vanilla
        assert c["net"] == -1

    def test_duplicate_query_text_does_not_collapse(self):
        # sample_queries does not de-dup, so one report can carry the same query
        # text twice. Joining by text alone drops all but the last occurrence and
        # undercounts paired_n; (query, occurrence) keys keep every row.
        base = {"runs": [_run("dup", "mcp"), _run("dup", "vanilla"), _run("uniq", "mcp")]}
        other = {"runs": [_run("dup", "mcp"), _run("dup", "mcp"), _run("uniq", "mcp")]}
        c = paired_compare(base, other)
        assert c["paired_n"] == 3       # both 'dup' occurrences + 'uniq', not 2
        assert c["gains"] == 1          # 2nd 'dup': vanilla→mcp
        assert c["losses"] == 0

    def test_missing_value_keeps_occurrence_alignment(self):
        # A duplicate missing `final` in only one report must not shift later
        # occurrence numbers: the counter advances per row, before the filter.
        base = {"runs": [
            {"query": "dup"},            # occurrence 1, no verdict → not stored
            _run("dup", "mcp"),          # occurrence 2
        ]}
        other = {"runs": [
            _run("dup", "vanilla"),      # occurrence 1
            _run("dup", "mcp"),          # occurrence 2
        ]}
        c = paired_compare(base, other)
        assert c["paired_n"] == 1        # only occurrence 2 is in both reports
        assert c["gains"] == 0 and c["losses"] == 0   # both occ-2 are mcp


class TestBinomTwoSidedP:
    def test_extreme_tail_uses_relative_tolerance(self):
        # k=0, n=40: only k=0 and k=40 are as-unlikely-as the observed outcome,
        # so the exact two-sided p is 2/2**40. An absolute 1e-9 floor would wrongly
        # add far-more-likely outcomes and inflate it above 1e-9.
        assert abs(binom_two_sided_p(0, 40) - 2 / 2 ** 40) < 1e-18
        assert binom_two_sided_p(0, 40) < 1e-9

    def test_symmetric_small_n_unchanged(self):
        assert binom_two_sided_p(0, 2) == 0.5   # tails {0, 2} = 0.25 + 0.25


class TestWilcoxon:
    def test_all_positive_is_smallest_exact_p(self):
        # n=5 distinct positive diffs → only all-same-sign assignments are as extreme
        # ⇒ two-sided p = 2 / 2^5.
        W, p = wilcoxon_signed_rank([1, 2, 3, 4, 5])
        assert W == 0.0
        assert abs(p - 2 / 32) < 1e-9

    def test_symmetric_is_one(self):
        _W, p = wilcoxon_signed_rank([1, -1, 2, -2])
        assert abs(p - 1.0) < 1e-9

    def test_epsilon_dead_zone_drops_values(self):
        _W, p = wilcoxon_signed_rank([0.3, -0.4], epsilon=0.5)   # all inside dead-zone
        assert p == 1.0
        _W2, p2 = wilcoxon_signed_rank([0.0, 0.0])
        assert p2 == 1.0

    def test_large_n_uses_normal_approx_and_stays_valid(self):
        W, p = wilcoxon_signed_rank([1.0] * 21)   # n>20 → normal approx branch
        assert 0.0 <= p <= 1.0
        assert p < 0.05                            # 21 consistent positives ⇒ significant


class TestQueryMargin:
    def test_margin_recovers_true_difference(self):
        # pos1 left=vanilla=15 right=mcp=11 ; pos2 left=mcp=16 right=vanilla=10
        run = _mrun("q1", (3, 3, 3, 3, 3), (2, 2, 2, 2, 3), (3, 3, 3, 3, 4), (2, 2, 2, 2, 2))
        assert _query_margin(run) == 1.0          # (11+16)/2 - (15+10)/2

    def test_none_when_scores_missing(self):
        assert _query_margin({"verdict": {"pos1": {"criterion_scores": {}}, "pos2": {"criterion_scores": {}}}}) is None


class TestMarginReports:
    def test_analyze_margins_counts(self):
        rep = {"runs": [
            _mrun("q1", (2, 2, 2, 2, 2), (3, 3, 3, 3, 3), (3, 3, 3, 3, 3), (2, 2, 2, 2, 2)),  # mcp +5
            _mrun("q2", (3, 3, 3, 3, 3), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (3, 3, 3, 3, 3)),  # mcp -5
        ]}
        s = analyze_margins(rep, epsilon=0.0)
        assert s["n_scored"] == 2 and s["wins"] == 1 and s["losses"] == 1 and s["ties"] == 0

    def test_paired_margins_delta(self):
        base = {"runs": [_mrun("q1", (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2))]}   # margin 0
        other = {"runs": [_mrun("q1", (2, 2, 2, 2, 2), (3, 3, 3, 3, 3), (3, 3, 3, 3, 3), (2, 2, 2, 2, 2))]}  # margin +5
        pm = paired_margins(base, other)
        assert pm["paired_n"] == 1
        assert pm["mean_delta"] == 5.0

    def test_paired_margins_keeps_duplicate_queries(self):
        # duplicate query text must not collapse in the margin join either
        base = {"runs": [
            _mrun("dup", (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2)),
            _mrun("dup", (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2), (2, 2, 2, 2, 2)),
        ]}
        other = {"runs": [
            _mrun("dup", (2, 2, 2, 2, 2), (3, 3, 3, 3, 3), (3, 3, 3, 3, 3), (2, 2, 2, 2, 2)),
            _mrun("dup", (2, 2, 2, 2, 2), (3, 3, 3, 3, 3), (3, 3, 3, 3, 3), (2, 2, 2, 2, 2)),
        ]}
        pm = paired_margins(base, other)
        assert pm["paired_n"] == 2      # both occurrences kept, not collapsed to 1
        assert pm["mean_delta"] == 5.0


class TestErrorPairs:
    """An invalid query, or an older report's synthetic TIE for an empty arm, is an error pair:
    numbered with the others, then left out of every count, the score-based ones included."""

    @staticmethod
    def _synthetic_tie(query):
        stub = {"winner": "tie", "reasoning": "Skipped judge: vanilla arm returned empty text.", "criterion_scores": {}}
        return {"query": query, "verdict": {"final": "tie", "pos1": stub, "pos2": stub}}

    def test_errors_are_dropped_after_numbering(self):
        from evals.scripts.bench_significance import is_error_run

        base = {"runs": [_run("dup", "vanilla"), {"query": "dup", "verdict": {"final": "invalid", "reason": "x"}},
                         _run("dup", "vanilla")]}
        other = {"runs": [_run("dup", "mcp"), _run("dup", "mcp"), _run("dup", "mcp")]}
        assert is_error_run(base["runs"][1]) and not is_error_run(base["runs"][0])
        c = paired_compare(base, other)
        assert c["paired_n"] == 2 and c["gains"] == 2  # occurrences 1 and 3; the error pair (2) is out

    def test_an_older_synthetic_tie_is_an_error_not_a_tie(self):
        report = {"runs": [_run("q1", "mcp"), self._synthetic_tie("q2"), _run("q3", "tie")]}
        s = analyze(report)
        assert (s["n"], s["errors"], s["ties"], s["mcp"]) == (2, 1, 1, 1)

    def test_scores_of_an_error_pair_are_left_out_too(self):
        bad = _mrun("q2", (2, 2, 2, 2, 2), (3, 3, 3, 3, 3), (3, 3, 3, 3, 3), (2, 2, 2, 2, 2), final="invalid")
        report = {"runs": [_mrun("q1", (2, 2, 2, 2, 2), (3, 3, 3, 3, 3), (3, 3, 3, 3, 3), (2, 2, 2, 2, 2)), bad]}
        assert analyze_margins(report)["n_scored"] == 1
        assert paired_margins(report, report)["paired_n"] == 1


def _report(judge=None, rubric="r1", scale=10, answered=("gpt-6.2-sol-2026-12-01",), runs=None, **config):
    judge = {"provider": "openai", "channel": "direct", "model": "gpt-6.2-sol", "profile": "openai_judge_low",
             "effort": "low", "temperature": None, "strict": True, **(judge or {})}
    return {"config": {"models": {"judge": judge}, "rubric_version": rubric, "judge_score_max": scale, **config},
            "answers": [{"purpose": "pairwise", "model": m} for m in answered],
            "runs": runs if runs is not None else [_run("q1", "vanilla"), _run("q2", "mcp")]}


class TestComparability:
    def test_reports_with_the_same_judge_are_comparable(self):
        from evals.scripts.bench_significance import comparability

        assert comparability(_report(), _report()) == []

    @pytest.mark.parametrize("change, reason", [
        ({"judge": {"model": "gpt-6.3-sol"}}, "judge model"),
        ({"judge": {"effort": "medium"}}, "judge effort"),
        ({"judge": {"profile": None}}, "judge profile"),
        ({"judge": {"channel": "gateway"}}, "judge channel"),
        # anthropic below 2 sends temperature 0, 2.x sends none: the judge's decoding changed
        ({"judge": {"temperature": 0.0}}, "judge temperature"),
        ({"judge": {"strict": False}}, "judge strict"),
        ({"rubric": "r2"}, "judge rubric version"),
        ({"scale": 5}, "judge scale"),
        ({"answered": ("gpt-6.2-sol-2027-01-01",)}, "judge answered as"),
        # A report with no recorded answer model is not known to have run the same deployed model.
        ({"answered": ()}, "judge answered as"),
        # A judge cut at a smaller budget gives fewer verdicts, on the shorter pairs; a report from
        # before a cut verdict was retried with a larger budget records no retry budget.
        ({"judge_max_tokens": 4096}, "judge budget"),
        ({"judge_retry_max_tokens": 32_000}, "judge retry budget"),
    ])
    def test_a_changed_judge_is_not_comparable(self, change, reason):
        from evals.scripts.bench_significance import comparability

        assert any(r.startswith(reason) for r in comparability(_report(), _report(**change)))

    def test_two_reports_without_answer_models_are_comparable(self):
        from evals.scripts.bench_significance import comparability

        assert comparability(_report(answered=()), _report(answered=())) == []

    def test_an_older_report_without_the_facts_is_not_comparable(self):
        from evals.scripts.bench_significance import comparability

        old = {"config": {"model": "gpt-4o", "judge_model": "gpt-4o"}, "runs": []}
        assert comparability(old, _report(), "old.json", "new.json") == [
            "old.json does not record its judge's channel, model, profile, effort, temperature, schema mode, "
            "rubric version and scale"]

    def test_main_gives_no_gains_or_p_value_for_reports_that_are_not_comparable(self, tmp_path, capsys):
        import json as _json

        from evals.scripts.bench_significance import main

        base, other = tmp_path / "base.json", tmp_path / "other.json"
        base.write_text(_json.dumps(_report()))
        other.write_text(_json.dumps(_report(judge={"model": "gpt-6.3-sol"})))
        assert main([str(base), str(other)]) == 0
        out = capsys.readouterr().out
        assert f"NOT COMPARABLE  {other}  vs  {base}" in out and "judge model" in out
        assert "McNemar" not in out and "PAIRED MARGIN" not in out
        other.write_text(_json.dumps(_report()))
        assert main([str(base), str(other)]) == 0
        assert "McNemar exact p" in capsys.readouterr().out


    def test_reports_with_the_same_file_name_are_compared_by_position(self, tmp_path, capsys):
        """old/report.json against new/report.json: the names only label the text, so the variant's
        judge never stands in for the baseline's, and neither does a missing one. The labels are the
        paths given, so the two reports stay apart in the text as well."""
        import json as _json

        from evals.scripts.bench_significance import comparability, main

        assert any(r.startswith("judge model") for r in comparability(
            _report(), _report(judge={"model": "gpt-6.3-sol"}), "report.json", "report.json"))
        old = {"config": {"model": "gpt-4o", "judge_model": "gpt-4o"}, "runs": []}
        assert comparability(old, _report(), "report.json", "report.json") == [
            "report.json does not record its judge's channel, model, profile, effort, temperature, schema mode, "
            "rubric version and scale"]
        assert comparability(_report(), old, "report.json", "report.json") != []
        for folder, report in (("old", _report()), ("new", _report(judge={"model": "gpt-6.3-sol"}))):
            (tmp_path / folder).mkdir()
            (tmp_path / folder / "report.json").write_text(_json.dumps(report))
        older, newer = tmp_path / "old" / "report.json", tmp_path / "new" / "report.json"
        assert main([str(older), str(newer)]) == 0
        out = capsys.readouterr().out
        assert f"NOT COMPARABLE  {newer}  vs  {older}" in out and "McNemar" not in out
        assert f"Report: {older}" in out and f"Report: {newer}" in out


class TestCoverage:
    """More than MAX_INVALID_SHARE of invalid queries decides nothing: the decision gate and every
    paired result with such a report read insufficient data, as the bench headline does."""

    INVALID = {"verdict": {"final": "invalid", "reason": "judge: JudgeTruncated: finish_reason=length"}}

    def _runs(self, valid, invalid):
        return ([_run(f"q{i}", "mcp") for i in range(valid)]
                + [{"query": f"bad{i}", **self.INVALID} for i in range(invalid)])

    def test_the_decision_gate_needs_nine_valid_queries_in_ten(self, tmp_path, capsys):
        import json as _json

        from evals.scripts.bench_significance import MAX_INVALID_SHARE, analyze, main

        assert MAX_INVALID_SHARE == 0.10
        thin = _report(runs=self._runs(9, 2))  # 2 of 11 invalid
        assert analyze(thin)["coverage"] == "2 of 11 queries invalid, above the 10% a result allows: insufficient data"
        path = tmp_path / "thin.json"
        path.write_text(_json.dumps(thin))
        assert main([str(path)]) == 0
        out = capsys.readouterr().out
        assert "DECISION GATE (lower bound > 50%): 2 of 11 queries invalid" in out and "PASS" not in out
        covered = _report(runs=self._runs(9, 1))  # exactly one in ten
        assert analyze(covered)["coverage"] is None
        path.write_text(_json.dumps(covered))
        assert main([str(path)]) == 0
        assert "DECISION GATE (lower bound > 50%): PASS" in capsys.readouterr().out

    def test_paired_results_need_both_reports_covered(self, tmp_path, capsys):
        import json as _json

        from evals.scripts.bench_significance import main

        base, other = tmp_path / "base.json", tmp_path / "other.json"
        base.write_text(_json.dumps(_report(runs=self._runs(10, 0))))
        other.write_text(_json.dumps(_report(runs=self._runs(8, 2))))
        assert main([str(base), str(other)]) == 0
        out = capsys.readouterr().out
        assert f"INSUFFICIENT DATA  {other}  vs  {base}" in out
        assert f"{other}: 2 of 10 queries invalid" in out and "McNemar" not in out and "PAIRED MARGIN" not in out
        other.write_text(_json.dumps(_report(runs=self._runs(9, 1))))
        assert main([str(base), str(other)]) == 0
        assert "McNemar exact p" in capsys.readouterr().out

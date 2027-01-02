"""Each metric of the search evaluation on examples worked out by hand (evals/metrics/search.py)."""
from __future__ import annotations

import pytest

from evals.metrics import search
from evals.metrics.search import Answer, judged


def case(rows, expected=("a",), superseded=(), groups=None, nothing=False, language="en", kind="paraphrase"):
    question = {"language": language, "class": kind, "expected": list(expected), "superseded": list(superseded)}
    return judged(question, Answer(tuple(rows), nothing), groups or {})


def test_recall_is_the_share_of_expected_entries_among_the_first_rows():
    rows = ["x1", "x2", "x3", "x4", "a", "b"]
    assert search.recall_at(5)(case(rows)) == 1.0
    assert search.recall_at(5)(case(rows, expected=("a", "b"))) == 0.5  # b is the sixth
    assert search.recall_at(10)(case(rows, expected=("a", "b"))) == 1.0
    assert search.recall_at(5)(case(["x1"])) == 0.0


def test_the_reciprocal_rank_counts_the_first_answer_within_ten_rows():
    assert search.reciprocal_rank(case(["x1", "x2", "x3", "a"])) == 1 / 4
    assert search.reciprocal_rank(case(["x1", "b", "a"], expected=("a", "b"))) == 1 / 2
    assert search.reciprocal_rank(case([f"x{number}" for number in range(10)] + ["a"])) == 0.0


def test_first_place_is_the_first_row_alone():
    assert search.first_place(case(["a", "x1"])) == 1.0
    assert search.first_place(case(["x1", "a"])) == 0.0
    assert search.first_place(case([])) == 0.0


def test_a_question_without_an_answer_counts_only_whether_the_search_says_so():
    silent, talking = case([], expected=(), nothing=True), case(["x1"], expected=())
    assert (search.says_nothing(silent), search.says_nothing(talking)) == (1.0, 0.0)
    assert search.recall_at(5)(silent) is search.reciprocal_rank(silent) is search.first_place(silent) is None
    # Silence is right only there: with an answer to find it is an empty answer.
    assert search.says_nothing(case([], nothing=True)) is None
    assert (search.empty(case([], nothing=True)), search.empty(case(["x1"]))) == (1.0, 0.0)
    assert search.empty(silent) is None


@pytest.mark.parametrize(("rows", "above"), [
    (["old", "new"], 1.0), (["new", "old"], 0.0), (["x1", "old"], 1.0), (["x1", "new"], 0.0), (["x1"], 0.0)])
def test_an_old_answer_misleads_when_it_stands_above_the_new_one_or_alone(rows, above):
    assert search.old_above_new(case(rows, expected=("new",), superseded=("old",))) == above
    assert search.old_above_new(case(rows, expected=("new",))) is None


def test_repeats_are_counted_in_the_first_five_rows():
    groups = {"a2": "a", "a3": "a", "b2": "b"}
    assert search.repeated(case(["a", "a2", "b", "a3", "x1", "b2"], groups=groups)) == 2 / 5  # b2 is the sixth
    assert search.repeated(case(["a", "b", "x1"], groups=groups)) == 0.0


def test_an_entry_that_repeats_the_answer_is_the_answer():
    found = case(["x1", "a2"], expected=("a",), groups={"a2": "a"})
    assert search.recall_at(5)(found) == 1.0 and search.reciprocal_rank(found) == 1 / 2


def test_the_interval_is_wilsons_over_questions():
    """8 of 10: centre (0.8 + 3.8416/20) / 1.38416 = 0.71674, half width
    1.96 * sqrt(0.016 + 0.009604) / 1.38416 = 0.22658."""
    found = search.estimate([1.0] * 8 + [0.0] * 2)
    assert (found.value, found.questions) == (0.8, 10)
    assert (found.low, found.high) == (pytest.approx(0.4902, abs=1e-4), pytest.approx(0.9433, abs=1e-4))
    # No question failed, and ten questions still cannot promise that none would: 3.8416 / 13.8416.
    assert search.estimate([0.0] * 10).high == pytest.approx(0.2775, abs=1e-4)
    assert search.estimate([]) is None


def test_a_summary_has_a_slice_for_all_questions_for_each_language_and_for_each_class():
    summary = search.summarize([
        case(["a"], language="ru", kind="identifier"), case(["x1", "a"], language="en", kind="identifier"),
        case([], expected=(), nothing=True, language="en", kind="no-answer")])
    assert set(summary) == {"all", "ru", "en", "identifier", "no-answer"}
    assert summary["all"]["mrr_at_10"].value == (1 + 1 / 2) / 2 and summary["all"]["mrr_at_10"].questions == 2
    assert summary["ru"]["first_place"].value == 1.0 and summary["en"]["first_place"].value == 0.0
    assert summary["en"]["says_nothing"].value == 1.0 and "says_nothing" not in summary["ru"]
    assert "recall_at_5" not in summary["no-answer"]


def test_a_number_may_not_get_worse_over_all_questions_and_by_one_question_in_a_slice():
    def measured(hits: int, old: int) -> search.Summary:
        return search.summarize([case(["a"] if index < hits else ["x1"]) for index in range(10)]
                                + [case(["old", "a"] if index < old else ["a", "old"], superseded=("old",),
                                        kind="temporal") for index in range(4)])

    bounds = search.floors(measured(hits=8, old=1))
    assert bounds["all"]["recall_at_5"] == round(12 / 14, 4) and bounds["paraphrase"]["recall_at_5"] == 0.7
    assert bounds["all"]["old_above_new"] == 0.25 and bounds["temporal"]["old_above_new"] == 0.5
    assert search.worse(measured(hits=8, old=1), bounds) == []
    assert search.worse(measured(hits=10, old=0), bounds) == []  # better is never worse
    one_less = search.worse(measured(hits=7, old=1), bounds)
    assert any(line.startswith("all: recall_at_5 is 0.7857, at least 0.8571") for line in one_less)
    assert not any(line.startswith("paraphrase") for line in one_less)
    assert any(line.startswith("paraphrase: recall_at_5") for line in search.worse(measured(hits=6, old=1), bounds))
    assert any(line.startswith("all: old_above_new is 0.5000, at most 0.2500")
               for line in search.worse(measured(hits=8, old=2), bounds))


def test_a_slice_or_a_metric_that_is_gone_is_worse():
    bounds = search.floors(search.summarize([case(["a"], language="ru")]))
    lines = search.worse(search.summarize([case(["a"], language="en")]), bounds)
    assert "ru: recall_at_5 was not measured" in lines


def test_a_question_shares_words_by_their_first_letters_and_not_by_their_grammar():
    entries = {"a": {"id": "a", "name": "The printers hang", "body": "Каждая этикетка печаталась со сдвигом"}}
    # printer and printers are one word; "why", "does" and "the" are no subject; "stop" is not in the text.
    assert search.shared_words({"query": "Why does the printer stop?", "expected": ["a"]}, entries) == 1 / 2
    assert search.shared_words({"query": "Почему сдвинулись этикетки?", "expected": ["a"]}, entries) == 1.0

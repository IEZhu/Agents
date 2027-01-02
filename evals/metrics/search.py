"""Pure metrics of a search over stored notes: recall, ranks, and what a reader is misled by.

Every metric judges one question and gives a share between 0 and 1, or None when it does not
apply to that question, so each has a mean and an interval over questions. A turn logged twice
is one answer: ids are compared by the group they belong to (``groups``, id -> the first of them).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from math import sqrt
from typing import Callable, Mapping, Sequence

DEPTH = 10  # rows of an answer that are judged
FIRST = 5  # rows in which a repeated entry is counted


@dataclass(frozen=True)
class Answer:
    """What a search returned: corpus ids, best first, and whether it said that it found nothing."""

    rows: tuple[str, ...]
    nothing: bool


@dataclass(frozen=True)
class Judged:
    """One question beside the answer a search gave; the ids of both are groups already."""

    language: str
    kind: str  # the question's class
    expected: frozenset[str]
    superseded: frozenset[str]
    rows: tuple[str, ...]
    nothing: bool


def judged(question: Mapping, answer: Answer, groups: Mapping[str, str]) -> Judged:
    def group(ids) -> tuple[str, ...]:
        return tuple(groups.get(one, one) for one in ids)

    return Judged(question["language"], question["class"], frozenset(group(question["expected"])),
                  frozenset(group(question["superseded"])), group(answer.rows[:DEPTH]), answer.nothing)


def recall_at(depth: int) -> Callable[[Judged], float | None]:
    def recall(case: Judged) -> float | None:
        return len(case.expected & set(case.rows[:depth])) / len(case.expected) if case.expected else None
    return recall


def _rank(rows: Sequence[str], wanted: frozenset[str]) -> int | None:
    return next((rank for rank, one in enumerate(rows, 1) if one in wanted), None)


def reciprocal_rank(case: Judged) -> float | None:
    if not case.expected:
        return None
    rank = _rank(case.rows, case.expected)
    return 1 / rank if rank else 0.0


def first_place(case: Judged) -> float | None:
    return float(case.rows[:1] != () and case.rows[0] in case.expected) if case.expected else None


def says_nothing(case: Judged) -> float | None:
    """For a question without an answer: whether the search said so."""
    return None if case.expected else float(case.nothing)


def empty(case: Judged) -> float | None:
    """For a question with an answer: whether the search said there is none, the other side of ``says_nothing``."""
    return float(case.nothing) if case.expected else None


def old_above_new(case: Judged) -> float | None:
    """For a question whose answer was replaced: whether the old one stands above the new one.

    A new answer outside the judged rows stands below an old one inside them; a question for
    which neither is there misleads nobody and counts as 0.
    """
    if not case.superseded:
        return None
    old, new = _rank(case.rows, case.superseded), _rank(case.rows, case.expected)
    return float(old is not None and (new is None or old < new))


def repeated(case: Judged) -> float | None:
    """The share of the first rows that repeat a row above them."""
    rows = case.rows[:FIRST]
    return (len(rows) - len(set(rows))) / FIRST


METRICS: dict[str, Callable[[Judged], float | None]] = {
    "recall_at_5": recall_at(5),
    "recall_at_10": recall_at(10),
    "mrr_at_10": reciprocal_rank,
    "first_place": first_place,
    "says_nothing": says_nothing,
    "empty": empty,
    "old_above_new": old_above_new,
    "repeated_in_5": repeated,
}
LOWER_IS_BETTER = frozenset({"empty", "old_above_new", "repeated_in_5"})


def verdicts(case: Judged) -> tuple[float | None, ...]:
    """Everything the metrics see in one answer: two answers with the same verdicts give the same report."""
    return tuple(judge(case) for judge in METRICS.values())


@dataclass(frozen=True)
class Estimate:
    value: float
    low: float
    high: float
    questions: int


def estimate(values: Sequence[float], z: float = 1.96) -> Estimate | None:
    """The mean over questions with its 95 % Wilson interval; None without a question.

    Wilson's formula is made for yes-or-no answers, which most metrics give. For values in between it is
    rather too wide than too narrow: of all values between 0 and 1 with one mean, yes and no vary most.
    Unlike a bootstrap it does not shrink to a point when every question agrees.
    """
    count = len(values)
    if not count:
        return None
    mean = sum(values) / count
    scale = 1 + z * z / count
    centre = (mean + z * z / (2 * count)) / scale
    half = z * sqrt(mean * (1 - mean) / count + z * z / (4 * count * count)) / scale
    return Estimate(mean, max(0.0, centre - half), min(1.0, centre + half), count)


Summary = dict[str, dict[str, Estimate]]


def summarize(cases: Sequence[Judged]) -> Summary:
    """``{slice: {metric: estimate}}``: all questions, each language, each class; a metric that
    applies to no question of a slice is left out of it."""
    slices = {"all": list(cases)}
    for case in cases:
        slices.setdefault(case.language, []).append(case)
    for case in cases:
        slices.setdefault(case.kind, []).append(case)
    out: Summary = {}
    for name, members in slices.items():
        found = {metric: estimate([value for case in members if (value := judge(case)) is not None])
                 for metric, judge in METRICS.items()}
        out[name] = {metric: value for metric, value in found.items() if value is not None}
    return out


def floors(summary: Summary) -> dict[str, dict[str, float]]:
    """The thresholds a later run is held to: the value itself over all questions, and one question's
    worth of room in a language or a class, where a better search may trade one question for another."""
    out: dict[str, dict[str, float]] = {}
    for name, metrics in summary.items():
        out[name] = {}
        for metric, found in metrics.items():
            room = 0.0 if name == "all" else 1 / found.questions
            bound = found.value + room if metric in LOWER_IS_BETTER else found.value - room
            out[name][metric] = round(min(1.0, max(0.0, bound)), 4)
    return out


def worse(summary: Summary, thresholds: Mapping[str, Mapping[str, float]]) -> list[str]:
    """One line per metric of ``summary`` on the wrong side of its threshold, or missing."""
    problems = []
    for name, metrics in thresholds.items():
        for metric, bound in metrics.items():
            found = summary.get(name, {}).get(metric)
            if found is None:
                problems.append(f"{name}: {metric} was not measured")
                continue
            value = round(found.value, 4)  # thresholds are stored to four decimals
            if value > bound if metric in LOWER_IS_BETTER else value < bound:
                limit = "at most" if metric in LOWER_IS_BETTER else "at least"
                problems.append(f"{name}: {metric} is {value:.4f}, {limit} {bound:.4f} was expected")
    return problems


# --- how far a question copies its answer ---------------------------------------------------------------

# The classes whose questions ask for a meaning, so they must not repeat the words of the text.
NOT_A_COPY = ("paraphrase", "cross-lingual")
# Words that carry no subject: a question and its answer share them whatever they are about.
STOP = frozenset(
    "about after again all and any are before between but can could did does doing for from had has have how "
    "into its may must not now off one only our out over own should some than that the their them then there "
    "these they this those too under until was were what when where which who whom whose why will with would "
    "you your "
    "без бы был была были было быть вам вас ведь весь вот все всех где для его если есть еще ещё зачем или как "
    "какая какие какой какую когда кого кому кто куда либо мне мог может можно мой мы нам нас наш наша наши него "
    "нее неё них но ну она они оно от почему при про раз сам сколько так там тем теперь то того тоже только тому "
    "тот тут уже чего чем через что чтобы эта эти это этого этой этом этот".split())


def content_words(text: str) -> set[str]:
    """The first four letters of each word with a subject, which count inflected forms as one word.

    Four letters also join some words that only look alike, so a share is rather too high than too low.
    """
    return {word[:4] for word in re.findall(r"\w+", text.casefold()) if len(word) > 2 and word not in STOP}


def shared_words(question: dict, entries: dict[str, dict]) -> float:
    """The share of a question's content words that also stand in the text it looks for."""
    asked = content_words(question["query"])
    parts = ("intent", "outcome", "name", "description", "body", "subject", "claim")
    found = content_words(" ".join(entries[one].get(part, "") for one in question["expected"] for part in parts))
    return len(asked & found) / len(asked)


__all__ = ["Answer", "DEPTH", "Estimate", "FIRST", "Judged", "LOWER_IS_BETTER", "METRICS", "NOT_A_COPY", "Summary",
           "content_words", "empty", "estimate", "first_place", "floors", "judged", "old_above_new", "recall_at",
           "reciprocal_rank", "repeated", "says_nothing", "shared_words", "summarize", "verdicts", "worse"]

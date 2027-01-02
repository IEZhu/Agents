"""The corpus and the labelled questions of the search evaluation (evals/datasets/search)."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from evals.metrics.search import NOT_A_COPY, shared_words
from src.user_sync import scope

DATA = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "search"
STORES = {"read_history": "history", "read_shared_memory": "memory", "claim_lookup": "claims"}
CLASSES = {"paraphrase", "cross-lingual", "identifier", "temporal", "no-answer"}


def rows(name: str) -> list[dict]:
    return [json.loads(line) for line in (DATA / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()]


CORPUS = {search: rows(name) for search, name in STORES.items()}
ENTRIES = {row["id"]: row for kind in CORPUS.values() for row in kind}
QUESTIONS = rows("queries")


def day(row: dict) -> str:
    return (row.get("at") or row["modified"])[:10]


def test_every_id_is_used_once_and_every_question_names_entries_of_its_own_store():
    assert len(ENTRIES) == sum(map(len, CORPUS.values()))
    assert len({question["id"] for question in QUESTIONS}) == len(QUESTIONS)
    for question in QUESTIONS:
        ids = {row["id"] for row in CORPUS[question["search"]]}
        assert ids.issuperset(question["expected"]) and ids.issuperset(question["superseded"]), question["id"]


def test_each_search_has_enough_questions_half_russian_and_half_english():
    """0.10 needs about 110 questions to show, 0.20 about 45 (#866)."""
    counts = Counter(question["search"] for question in QUESTIONS)
    assert set(counts) == set(STORES)
    assert counts["read_history"] >= 110 and min(counts.values()) >= 45
    for search, count in counts.items():
        languages = Counter(question["language"] for question in QUESTIONS if question["search"] == search)
        assert set(languages) == {"ru", "en"} and abs(languages["ru"] - languages["en"]) <= count * 0.1


def test_each_class_is_known_and_has_questions_in_both_languages():
    assert {question["class"] for question in QUESTIONS} == CLASSES
    counts = Counter((question["search"], question["class"], question["language"]) for question in QUESTIONS)
    assert len(counts) == len(STORES) * len(CLASSES) * 2
    for (search, kind, language), count in counts.items():
        other = counts[search, kind, "ru" if language == "en" else "en"]
        assert count >= 3 and abs(count - other) <= 1, (search, kind)


def test_a_question_is_labelled_as_its_class_says():
    for question in QUESTIONS:
        kind, expected = question["class"], [ENTRIES[one] for one in question["expected"]]
        assert bool(expected) == (kind != "no-answer"), question["id"]
        if kind in NOT_A_COPY:
            same = {row["language"] == question["language"] for row in expected}
            assert same == {kind == "paraphrase"}, question["id"]
        # The answer was known on the day the question asks about, and what it replaced is older.
        assert all(day(row) <= question["as_of"] for row in expected), question["id"]
        for old in question["superseded"]:
            [new] = expected
            assert old in (new.get("supersedes"), new.get("replaces")), question["id"]
            assert day(ENTRIES[old]) < day(new), question["id"]


def test_a_question_about_the_past_expects_what_was_replaced_later():
    past = [question for question in QUESTIONS if question["as_of"] < "2026-12-31"]
    replaced = {row.get("supersedes") or row.get("replaces"): row for row in ENTRIES.values()}
    assert len(past) >= 5
    for question in past:
        [expected] = question["expected"]
        assert day(replaced[expected]) > question["as_of"], question["id"]


def test_the_corpus_holds_replaced_answers_and_repeated_turns():
    for search, corpus in CORPUS.items():
        ids = {row["id"]: row for row in corpus}
        links = Counter()
        for row in corpus:
            for link in ("supersedes", "replaces", "repeats"):
                if link in row:
                    links[link] += 1
                    assert day(ids[row[link]]) <= day(row), row["id"]
        assert min(links[link] for link in ("supersedes", "replaces", "repeats")) >= 2, search
    places = {place for row in CORPUS["read_shared_memory"] for place in row["places"]}
    assert places == {"claude-user", "claude-project", "claude-other", "codex"}
    for corpus in CORPUS.values():
        languages = Counter(row["language"] for row in corpus)
        assert set(languages) == {"ru", "en"} and min(languages.values()) >= len(corpus) * 0.4


@pytest.mark.parametrize("question", [question for question in QUESTIONS if question["class"] in NOT_A_COPY],
                         ids=lambda question: question["id"])
def test_a_question_is_no_copy_of_the_text_it_looks_for(question):
    assert shared_words(question, ENTRIES) < 0.5


# What a real text leaves behind: an address, a home directory, a network address, a phone number.
REAL = re.compile(r"[\w.+-]+@[\w-]+\.\w|https?://|\bwww\.|/Users/|/home/|[A-Z]:\\|~/|\b\d{1,3}(?:\.\d{1,3}){3}\b|"
                  r"\+\d{6,}|\b(?:github|gitlab)\b", re.IGNORECASE)


@pytest.mark.parametrize("name", [*STORES.values(), "queries"])
def test_the_data_holds_no_address_path_or_credential(name):
    data = (DATA / f"{name}.jsonl").read_bytes()
    assert not REAL.search(data.decode("utf-8"))
    assert not scope.scan(data)


def test_the_directory_stays_small():
    assert sum(path.stat().st_size for path in DATA.iterdir()) < 2_000_000

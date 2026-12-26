"""Actuality of journal entries and memory notes (#876): the closed map an entry may carry, the
relation readers derive from it, what a semantic search does with it (copies of one turn folded
into one row, a replaced entry ranked below its replacement), and the same keys in a memory
note's frontmatter."""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from src.engine import config as engine_config
from src.memory import entry_actuality, native, shared
from src.memory.entry_actuality import arrange, evidence, exchange, replacements, stored, turn_keys, validate
from src.memory.history import HistoryReader, HistoryWriter, MachineHistory, set_sync


# --- the map ------------------------------------------------------------------------------------

def test_a_map_keeps_dates_as_written_and_rewrites_times_in_utc():
    given = {"observed_at": "2026-12-07", "source_date": "2026-11-30T09:15:00-05:00",
             "valid_until": "2026-12-31T10:00:00+03:00", "review_by": "2027-01-15",
             "supersedes": ["ABCDEF012345", "0123456789ab", "abcdef012345"]}
    kept, problems = validate(given)
    assert problems == []
    assert kept == {"observed_at": "2026-12-07", "source_date": "2026-11-30T14:15:00+00:00",
                    "valid_until": "2026-12-31T07:00:00+00:00", "review_by": "2027-01-15",
                    "supersedes": ["abcdef012345", "0123456789ab"]}  # one id per entry, in lower case


def test_one_id_may_come_as_text():
    assert validate({"supersedes": "abcdef012345"}) == ({"supersedes": ["abcdef012345"]}, [])


def test_as_many_ids_as_the_limit_are_kept():
    most = [f"{index:012x}" for index in range(entry_actuality.MAX_SUPERSEDES)]
    assert validate({"supersedes": most}) == ({"supersedes": most}, [])
    assert stored({"actuality": {"supersedes": most}}) == {"supersedes": most}


@pytest.mark.parametrize("nothing", [{}, {"supersedes": []}])
def test_a_map_that_says_nothing_stores_nothing(nothing):
    assert validate(nothing) == ({}, [])


@pytest.mark.parametrize("value,where", [
    ("2026-12-07", "actuality: a JSON object"),
    ([{"observed_at": "2026-12-07"}], "actuality: a JSON object"),
    ({"observed_at": "2026-12-07", "note": "free text"}, "actuality: 1 key(s)"),
    ({"observed_at": "yesterday"}, "actuality.observed_at"),
    ({"source_date": "2026-02-30"}, "actuality.source_date"),  # no such day
    ({"valid_until": "2026-12-31T10:00:00"}, "actuality.valid_until"),  # a time without its offset
    ({"review_by": 20270115}, "actuality.review_by"),
    ({"supersedes": ["abcdef01234"]}, "actuality.supersedes"),  # eleven characters
    ({"supersedes": ["abcdef01234g"]}, "actuality.supersedes"),
    ({"supersedes": [{"id": "abcdef012345"}]}, "actuality.supersedes"),
    ({"supersedes": {"abcdef012345": True}}, "actuality.supersedes"),
    ({"supersedes": [f"{index:012x}" for index in range(entry_actuality.MAX_SUPERSEDES + 1)]},
     "actuality.supersedes"),
])
def test_a_value_outside_its_rule_is_refused_by_place(value, where):
    kept, problems = validate(value)
    assert kept is None and len(problems) == 1 and problems[0].startswith(where), problems


def test_a_refusal_never_echoes_a_value_or_an_unknown_key():
    _, problems = validate({"observed_at": "the day the owner left", "password_hint": "x",
                            "supersedes": ["/Users/someone/project"]})
    text = json.dumps(problems)
    assert len(problems) == 3
    for echoed in ("the day", "password_hint", "/Users/someone"):
        assert echoed not in text


def test_the_description_names_every_field_and_its_page():
    text = entry_actuality.describe()
    assert all(name in text for name in entry_actuality.FIELDS) and "docs/memory.md#actuality" in text
    assert "nothing is logged" in text and len(text) < 200  # every tool listing carries it


def test_a_stored_map_is_read_back_leniently():
    """A journal can be edited by hand and a segment comes from another machine: the well-formed
    fields count, the rest is dropped, and nothing raises."""
    assert stored({"actuality": {"observed_at": "2026-12-07", "review_by": "soon", "extra": 1,
                                 "supersedes": ["abcdef012345"]}}) == {
        "observed_at": "2026-12-07", "supersedes": ["abcdef012345"]}
    assert stored({"actuality": {"supersedes": ["not-an-id"]}}) == {}
    for metadata in (None, {}, {"actuality": "2026-12-07"}, {"actuality": ["x"]}, {"_raw": "{broken"}, "text"):
        assert stored(metadata) == {}


# --- the relation -------------------------------------------------------------------------------

def entry(entry_id, timestamp, supersedes=None, **metadata):
    if supersedes is not None:
        metadata["actuality"] = {"supersedes": supersedes}
    return SimpleNamespace(id=entry_id, timestamp=timestamp, metadata=metadata or None)


A, B, C, D, LATER = (letter * 12 for letter in "abcde")


def test_the_replacing_entry_declares_the_relation_newest_first():
    found = replacements([
        entry(A, "2026-12-07T10:00:00+00:00"),
        entry(B, "2026-12-07T11:00:00+00:00", [A]),
        entry(C, "2026-12-07T12:00:00+00:00", [A, B]),
        entry(D, "2026-12-07T13:00:00+00:00", record={"v": 1, "kind": "status"}),
    ])
    assert found == {A: (C, B), B: (C,)}


def test_a_declaration_that_cannot_hold_is_left_out():
    found = replacements([
        entry(A, "2026-12-07T10:00:00+00:00", [A, B]),  # itself, and an entry written after it
        entry(B, "2026-12-07T11:00:00+00:00", [A]),
        entry(C, "2026-12-07T10:00:00+00:00", ["f" * 12]),  # an id this journal does not hold
        entry(D, "not a time", [B]),  # undated: it cannot be shown to be earlier
    ])
    assert found == {A: (B,), "f" * 12: (C,), B: (D,)}


def test_two_entries_of_one_second_never_replace_each_other():
    """With the time rule the relation among dated entries has no cycle, also on a tie."""
    found = replacements([entry(A, "2026-12-07T10:00:00+00:00", [B]), entry(B, "2026-12-07T10:00:00+00:00", [A])])
    assert found == {A: (B,)}


def test_a_declaration_is_dated_by_its_own_copy():
    """Two copies of one id, the earlier declaring a replacement of an entry written between them:
    the time rule reads the declaring copy's time, not the later copy's."""
    found = replacements([
        entry(A, "2026-12-07T10:00:00+00:00", [B]),
        entry(B, "2026-12-07T11:00:00+00:00"),
        entry(A, "2026-12-09T10:00:00+00:00"),
    ])
    assert found == {}


def test_evidence_reads_an_id_no_row_shows_in_its_latest_copy():
    copies = [entry(A, "2026-12-07T10:00:00+00:00", [B]), entry(B, "2026-12-07T11:00:00+00:00"),
              entry(A, "2026-12-09T10:00:00+00:00")]
    kept, unmatched = evidence([{"id": B, "timestamp": "2026-12-07T11:00:00+00:00"}], copies)
    assert [(found.id, found.timestamp) for found in kept] == [
        (B, "2026-12-07T11:00:00+00:00"), (A, "2026-12-09T10:00:00+00:00")] and unmatched == set()


# --- a replaced row below its replacement -------------------------------------------------------

def rows_of(order, stands_for):
    return [stands_for[index][0] for index in order]


def test_a_replaced_row_and_its_replacement_change_places():
    ranked = [[A], ["1" * 12], ["2" * 12], [B], ["3" * 12]]
    assert rows_of(exchange(ranked, {A: (B,)}), ranked) == [B, "1" * 12, "2" * 12, A, "3" * 12]


def test_rows_in_the_right_order_stay_where_they_are():
    ranked = [[B], ["1" * 12], [A]]
    assert exchange(ranked, {A: (B,)}) == [0, 1, 2]
    assert exchange(ranked, {}) == [0, 1, 2] and exchange([], {A: (B,)}) == []
    assert exchange(ranked, {A: ("f" * 12,)}) == [0, 1, 2]  # its replacement is not among the rows


def test_a_chain_shares_out_its_ranks_newest_first():
    ranked = [[A], ["1" * 12], [B], ["2" * 12], [C]]
    assert rows_of(exchange(ranked, {A: (B,), B: (C,)}), ranked) == [C, "1" * 12, B, "2" * 12, A]


def test_a_chain_holds_through_an_entry_the_rows_lack():
    """C replaced B and B replaced A: A stays below C also where B is filtered out."""
    ranked = [[A], [C]]
    assert rows_of(exchange(ranked, {A: (B,), B: (C,)}), ranked) == [C, A]


def test_two_replacements_keep_their_own_order():
    ranked = [[A], [C], [B]]
    assert rows_of(exchange(ranked, {A: (C, B)}), ranked) == [C, B, A]


def test_a_row_answers_for_the_copies_folded_into_it():
    """B declared the replacement and was folded into its newer copy C: A goes below C's row."""
    ranked = [[A], [C, B]]
    assert rows_of(exchange(ranked, {A: (B,)}), ranked) == [C, A]


def test_a_copy_folded_into_a_row_does_not_hold_that_row_back():
    """A was replaced by its own folded copy B and by D: the row waits for D alone and goes below it."""
    ranked = [[A, B], ["1" * 12], [D]]
    assert rows_of(exchange(ranked, {A: (B, D)}), ranked) == [D, "1" * 12, A]


def test_a_circle_of_replacements_changes_no_rank():
    """No order satisfies entries that replace one another, so they and what hangs on them stay."""
    ranked = [[A], [B], [C], [D]]
    assert exchange(ranked, {A: (B,), B: (A,)}) == [0, 1, 2, 3]
    assert exchange(ranked, {A: (B,), B: (C,), C: (A,), D: (A,)}) == [0, 1, 2, 3]
    assert exchange(ranked, {A: (A,)}) == [0, 1, 2, 3]  # an entry that names itself
    # C replaces A and is free to be placed, A and B are not: the group stays whole, no row is lost.
    assert exchange(ranked, {A: (B, C), B: (A,)}) == [0, 1, 2, 3]


def test_related_rows_that_are_in_order_stay_where_they_are():
    """X was replaced by R1, Y by R1 and R2, and every replacement already ranks above: nothing moves."""
    ranked = [["1" * 12], [A], ["2" * 12], [B]]
    relation = {A: ("1" * 12,), B: ("1" * 12, "2" * 12)}
    assert exchange(ranked, relation) == [0, 1, 2, 3]
    shuffled = [[B], [A], ["2" * 12], ["1" * 12]]  # both replaced rows above both replacements
    # The replacements come first, and the rows on either side keep the order they had.
    assert rows_of(exchange(shuffled, relation), shuffled) == ["2" * 12, "1" * 12, B, A]


def test_a_replacement_moves_up_to_the_rank_of_the_row_it_replaces():
    """R replaced X1 and X2 and ranks first; W replaced X1 and ranks last. W takes X1's rank, X1 and
    X2 follow in their old order, and the unrelated row between them stays third."""
    ranked = [[A], ["1" * 12], ["0" * 12], ["2" * 12], [B]]  # R, X1, U, X2, W
    relation = {"1" * 12: (A, B), "2" * 12: (A,)}
    assert rows_of(exchange(ranked, relation), ranked) == [A, B, "0" * 12, "1" * 12, "2" * 12]


def test_an_entry_that_is_not_among_the_rows_ties_no_rows_together():
    """W replaced X1; Z, which a filter kept out, replaced X1 and X2. X2 has no row above it, so
    it keeps its rank: only X1 and W change places."""
    ranked = [["1" * 12], ["0" * 12], ["2" * 12], [B]]  # X1, U, X2, W
    relation = {"1" * 12: (B, "f" * 12), "2" * 12: ("f" * 12,)}
    assert rows_of(exchange(ranked, relation), ranked) == [B, "0" * 12, "2" * 12, "1" * 12]
    rows = [row(entry_id, f"2026-12-07T1{number}:00:00+00:00", f"request {number}")
            for number, [entry_id] in enumerate(ranked)]
    arranged = arrange(rows, relation)
    assert ids(arranged) == [B, "0" * 12, "2" * 12, "1" * 12]
    assert arranged[2]["superseded_by"] == ["f" * 12]  # named, though it is not among the rows
    assert arranged[3]["superseded_by"] == [B, "f" * 12]


def test_of_rows_with_one_best_rank_the_shorter_chain_comes_first():
    """W1 and W2 replaced X and V replaced W2 (#876, review 3): the four count as ranking where X
    ranked. V and W1, which no row replaces, keep their old order; W2, one replacement below V,
    follows them; X, two below, comes last. U and U2 are tied to none of them and stay."""
    X, V, U, W2, U2, W1 = (digit * 12 for digit in "012345")
    ranked = [[X], [V], [U], [W2], [U2], [W1]]
    assert rows_of(exchange(ranked, {X: (W1, W2), W2: (V,)}), ranked) == [V, W1, U, W2, U2, X]


def test_an_entry_that_no_row_replaces_lengthens_no_chain():
    """W1 and W2 replaced X; Z, which no row answers for, replaced W2 (#876, review 3). No row
    replaces Z, so it ends no chain up to a row and W2 keeps its place before W1. A row that
    replaces Z in turn carries the chain on, and W2 is then two replacements below it."""
    X, W2, W1, Z, R = (digit * 12 for digit in "01279")
    ranked = [[X], [W2], [W1]]
    assert rows_of(exchange(ranked, {X: (W1, W2)}), ranked) == [W2, W1, X]
    assert rows_of(exchange(ranked, {X: (W1, W2), W2: (Z,)}), ranked) == [W2, W1, X]
    ranked = [[X], [W2], [W1], [R]]
    assert rows_of(exchange(ranked, {X: (W1, W2), W2: (Z,), Z: (R,)}), ranked) == [W1, R, W2, X]


def test_unrelated_replacements_are_settled_apart():
    ranked = [[A], [C], [B], [D]]
    assert rows_of(exchange(ranked, {A: (B,), C: (D,)}), ranked) == [B, D, A, C]


class Counted(dict):
    """A relation that counts how often it is asked."""
    asked = 0

    def get(self, key, default=None):
        self.asked += 1
        return super().get(key, default)

    def __contains__(self, key):
        self.asked += 1
        return super().__contains__(key)


def test_a_long_chain_costs_its_length_once():
    """Each answer replacing the one before it is a chain as long as the journal: the walk asks
    the relation a few times per row, not once per row and link."""
    length = 3_000
    chain = [f"{index:012x}" for index in range(length)]
    relation = Counted({chain[index]: (chain[index + 1],) for index in range(length - 1)})
    ranked = [[entry_id] for entry_id in chain]  # the oldest first: every row above its replacement
    order = exchange(ranked, relation)
    assert order == list(range(length - 1, -1, -1))
    assert relation.asked <= 4 * length, relation.asked
    filtered = [[entry_id] for entry_id in chain[::3]]  # a tag kept every third entry
    relation.asked = 0
    assert exchange(filtered, relation) == list(range(len(filtered) - 1, -1, -1))
    assert relation.asked <= 4 * length, relation.asked


def test_an_exchange_is_a_reordering_that_moves_only_tied_rows():
    """Over random rankings and relations, with entries that are not among the rows: every row is
    kept once, no row ranks above a row that replaces it through any chain, a row that no chain
    ties to another row keeps its rank, and an order that already holds is left alone."""
    randomness = random.Random(876)
    moved = 0
    for _ in range(600):
        entries = [f"{index:012x}" for index in range(randomness.randint(1, 12))]  # a later id is a later entry
        replaced_by = {}
        for index, entry_id in enumerate(entries):
            later = entries[index + 1:]
            chosen = randomness.sample(later, randomness.randint(0, min(2, len(later))))
            if chosen:
                replaced_by[entry_id] = tuple(chosen)
        ids = randomness.sample(entries, randomness.randint(1, len(entries)))  # the rows, best first
        ranked = [[entry_id] for entry_id in ids]
        order = exchange(ranked, replaced_by)
        assert sorted(order) == list(range(len(ids)))
        result = rows_of(order, ranked)
        rank = {entry_id: index for index, entry_id in enumerate(result)}

        def chain(entry_id):
            found, queue = set(), [entry_id]
            while queue:
                for replacer in replaced_by.get(queue.pop(), ()):
                    if replacer not in found:
                        found.add(replacer)
                        queue.append(replacer)
            return found

        above = {entry_id: chain(entry_id) & set(ids) for entry_id in ids}
        tied = {entry_id for entry_id in ids if above[entry_id]} | set().union(*above.values())
        for entry_id in ids:
            assert all(rank[other] < rank[entry_id] for other in above[entry_id]), (ids, replaced_by, result)
        for index, entry_id in enumerate(ids):
            assert entry_id in tied or result[index] == entry_id, (ids, replaced_by, result)
        if all(ids.index(other) < ids.index(entry_id) for entry_id in ids for other in above[entry_id]):
            assert result == ids, (ids, replaced_by, result)
        assert exchange([[entry_id] for entry_id in result], replaced_by) == list(range(len(ids)))
        moved += result != ids
    assert 100 < moved < 500  # the inputs exercise both a change and none


# How the rows that chains tie together share out their ranks, in the words the docstring of
# ``exchange``, docs/memory.md and docs/shared-memory.md share: three reviews found the prose of
# ``exchange`` apart from its order (#876). The first test below keeps the three texts on these
# words, the second checks the code against them.
SORT_KEY = ("sorted by one key: the best of its own rank and the ranks of the listed ones it replaces, then the "
            "length of the longest chain of replacements leading from it up to a listed one that replaces it, "
            "zero when none does, the shorter first, then its own rank.")


def test_the_three_texts_state_the_key_in_the_same_words():
    root = Path(__file__).resolve().parents[1]
    texts = {"exchange": exchange.__doc__,
             **{name: (root / name).read_text(encoding="utf-8") for name in ("docs/memory.md", "docs/shared-memory.md")}}
    for name, text in texts.items():
        assert SORT_KEY in " ".join(text.split()), name


def test_tied_rows_take_their_ranks_in_the_order_of_the_stated_key():
    """Over random rankings and relations, with entries that are not among the rows: the key of
    SORT_KEY, computed here from the relation alone, orders each group of rows that chains tie
    together within the ranks the group holds; and an entry that no row replaces moves nothing."""
    randomness = random.Random(1876)
    for _ in range(600):
        entries = [f"{index:012x}" for index in range(randomness.randint(1, 12))]  # a later id is a later entry
        replaced_by = {}
        for index, entry_id in enumerate(entries):
            later = entries[index + 1:]
            chosen = randomness.sample(later, randomness.randint(0, min(2, len(later))))
            if chosen:
                replaced_by[entry_id] = tuple(chosen)
        ids = randomness.sample(entries, randomness.randint(1, len(entries)))  # the rows, best first
        rank = {entry_id: index for index, entry_id in enumerate(ids)}

        def above(entry_id):  # every entry that replaces it, directly or through a chain
            found, queue = set(), [entry_id]
            while queue:
                for replacer in replaced_by.get(queue.pop(), ()):
                    if replacer not in found:
                        found.add(replacer)
                        queue.append(replacer)
            return found

        def chain(entry_id):  # the longest chain of replacements from it up to a row; None without one
            lengths = [1 + length for replacer in replaced_by.get(entry_id, ())
                       if (length := chain(replacer)) is not None]
            return max(lengths, default=0 if entry_id in rank else None)

        replacing = {entry_id: above(entry_id) & set(ids) for entry_id in ids}
        best = {entry_id: min([rank[entry_id], *(rank[other] for other in ids if entry_id in replacing[other])])
                for entry_id in ids}
        expected, grouped = list(ids), set()
        for start in ids:
            if start in grouped:
                continue
            group, queue = {start}, [start]
            while queue:
                current = queue.pop()
                for other in ids:
                    if other not in group and (other in replacing[current] or current in replacing[other]):
                        group.add(other)
                        queue.append(other)
            grouped |= group
            in_order = sorted(group, key=lambda entry_id: (best[entry_id], chain(entry_id), rank[entry_id]))
            for position, entry_id in zip(sorted(rank[member] for member in group), in_order):
                expected[position] = entry_id
        ranked = [[entry_id] for entry_id in ids]
        assert rows_of(exchange(ranked, replaced_by), ranked) == expected, (ids, replaced_by)
        outside = dict(replaced_by)
        for entry_id in randomness.sample(entries, randomness.randint(1, min(3, len(entries)))):
            outside[entry_id] = (*outside.get(entry_id, ()), "f" * 12)  # no row answers for it or replaces it
        assert exchange(ranked, outside) == exchange(ranked, replaced_by), (ids, outside)


# --- copies of one turn -------------------------------------------------------------------------

def row(entry_id, timestamp, intent="how do we deploy", machine=None, **more):
    return {"id": entry_id, "distance": 0.1, "timestamp": timestamp, "intent": intent, "action": "a",
            "outcome": "o", "tags": [], "machine": machine, **more}


def ids(rows):
    return [found["id"] for found in rows]


def test_copies_of_one_turn_are_one_row_at_their_best_rank():
    rows = [row("1" * 12, "2026-12-07T09:00:00+00:00", "another question"),
            row(A, "2026-12-07T10:00:00+00:00"),
            row("2" * 12, "2026-12-07T09:30:00+00:00", "a third question"),
            row(B, "2026-12-07T10:04:00+00:00"),
            row(C, "2026-12-07T10:12:00+00:00")]
    arranged = arrange(rows, {})
    assert ids(arranged) == ["1" * 12, A, "2" * 12]
    # The closest copy stays, and the later answers to the same request are one call away.
    assert arranged[1]["copies"] == [{"id": C, "timestamp": "2026-12-07T10:12:00+00:00"},
                                     {"id": B, "timestamp": "2026-12-07T10:04:00+00:00"}]
    assert "copies" not in arranged[0] and "copies_total" not in arranged[1]


def test_a_turn_spans_the_window_from_its_first_copy():
    """A request repeated every few minutes for an hour is several turns, never one long one."""
    window = entry_actuality.COPY_WINDOW_SECONDS
    assert window == 15 * 60
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:08:00+00:00"),
            row(C, "2026-12-07T10:15:00+00:00"),  # the last second of the window that A opened
            row(D, "2026-12-07T10:15:01+00:00"),  # a second later: the next turn, though a second after C
            row(LATER, "2026-12-07T10:30:01+00:00")]  # within the window that D opened
    arranged = arrange(rows, {})
    assert ids(arranged) == [A, D]
    assert [copy["id"] for copy in arranged[0]["copies"]] == [C, B]
    assert [copy["id"] for copy in arranged[1]["copies"]] == [LATER]
    assert ids(arrange(rows, {}, window=0.5)) == [A, B, C, D, LATER]
    assert ids(arrange(rows, {}, window=60)) == [A, B, C, LATER]  # only C and D are a minute apart


def test_entries_a_hook_logged_for_different_prompts_are_different_turns():
    """The Stop hook writes one entry per turn with its prompt's id, so "continue" typed three
    times is three rows; an entry the model logged itself has no id and folds as before."""
    hooked = [entry(A, "2026-12-07T10:00:00+00:00", session_id="s-1", prompt_id="p-1"),
              entry(B, "2026-12-07T10:02:00+00:00", session_id="s-1", prompt_id="p-2"),
              entry(C, "2026-12-07T10:04:00+00:00", session_id="s-1", prompt_id="p-2"),
              entry(D, "2026-12-07T10:06:00+00:00", prompt_id=7),  # no usable id: as if logged by the model
              entry(LATER, "2026-12-07T10:07:00+00:00")]
    keys = turn_keys(hooked)
    assert keys == {A: ("s-1", "prompt", "p-1"), B: ("s-1", "prompt", "p-2"), C: ("s-1", "prompt", "p-2")}
    rows = [row(found.id, found.timestamp, "continue") for found in hooked]
    arranged = arrange(rows, {}, turns=keys)
    assert ids(arranged) == [A, B, D]
    assert [copy["id"] for copy in arranged[1]["copies"]] == [C]  # one prompt, two entries: one turn
    assert [copy["id"] for copy in arranged[2]["copies"]] == [LATER]
    assert ids(arrange(rows, {})) == [A]  # without the keys the intent alone decides
    assert turn_keys([entry(A, "t", prompt_id="p", session_id=5)]) == {A: ("", "prompt", "p")}
    assert turn_keys([entry(A, "t"), SimpleNamespace(id=B, timestamp="t", metadata="text")]) == {}


def test_entries_of_two_sessions_are_different_turns():
    """A Stop input without a prompt id still names its session (#876 review): "continue" typed in
    two sessions four minutes apart is two rows, and so is any entry that carries a session. Two
    entries of one session that name nothing more fold by intent."""
    found = [entry(A, "2026-12-07T10:00:00+00:00", logged_by="stop_hook", session_id="s-1"),
             entry(B, "2026-12-07T10:04:00+00:00", logged_by="stop_hook", session_id="s-2"),
             entry(C, "2026-12-07T10:05:00+00:00", session_id="s-3"),
             entry(D, "2026-12-07T10:06:00+00:00", logged_by="stop_hook", session_id="s-1")]
    keys = turn_keys(found)
    assert keys == {A: ("s-1",), B: ("s-2",), C: ("s-3",), D: ("s-1",)}
    rows = [row(item.id, item.timestamp, "continue") for item in found]
    arranged = arrange(rows, {}, turns=keys)
    assert ids(arranged) == [A, B, C]
    assert [copy["id"] for copy in arranged[0]["copies"]] == [D]
    assert all("copies" not in item for item in arranged[1:])


def test_a_hook_entry_without_a_prompt_id_is_keyed_by_its_write_receipt():
    """Without a prompt id the Stop hook writes each turn under its own key, made of the session's
    id and the id of the row that opened the turn (#876 review): two keys in one session are two
    turns, and entries under one key are one."""
    def hooked(entry_id, timestamp, receipt, **more):
        return entry(entry_id, timestamp, logged_by="stop_hook", session_id="s-1", _agents_write=receipt, **more)

    found = [hooked(A, "2026-12-07T10:00:00+00:00", {"version": 1, "key_digest": "1" * 64}),
             hooked(B, "2026-12-07T10:04:00+00:00", {"version": 1, "key_digest": "2" * 64}),
             hooked(C, "2026-12-07T10:05:00+00:00", {"version": 1, "key_digest": "2" * 64})]
    keys = turn_keys(found)
    assert keys == {A: ("s-1", "key", "1" * 64), B: ("s-1", "key", "2" * 64), C: ("s-1", "key", "2" * 64)}
    rows = [row(item.id, item.timestamp, "continue") for item in found]
    arranged = arrange(rows, {}, turns=keys)
    assert ids(arranged) == [A, B] and [copy["id"] for copy in arranged[1]["copies"]] == [C]
    # A prompt id names the turn when the entry has one; a receipt a hand edit broke adds nothing to the session.
    assert turn_keys([hooked(A, "t", {"key_digest": "1" * 64}, prompt_id="p")]) == {A: ("s-1", "prompt", "p")}
    for broken in ({"key_digest": ""}, {"key_digest": 7}, "1" * 64, None):
        assert turn_keys([hooked(A, "t", broken)]) == {A: ("s-1",)}


def test_the_models_own_keys_leave_its_turns_to_their_intents():
    """Before the one-entry-per-turn rule (#793) a turn a hook sent back was logged again under a
    fresh key, so the model's keyed copies of one turn carry different keys: they fold by intent,
    as unkeyed answers do. Only the Stop hook's key names a turn."""
    logged = [entry(A, "2026-12-07T10:00:00+00:00", _agents_write={"version": 1, "key_digest": "1" * 64}),
              entry(B, "2026-12-07T10:06:00+00:00", _agents_write={"version": 1, "key_digest": "2" * 64})]
    assert turn_keys(logged) == {}
    rows = [row(item.id, item.timestamp, "yes") for item in logged]
    arranged = arrange(rows, {}, turns=turn_keys(logged))
    assert ids(arranged) == [A] and [copy["id"] for copy in arranged[0]["copies"]] == [B]


@pytest.mark.parametrize("other", [
    {"machine": "machine-b"},  # another machine's turn
    {"intent": "how do we deploy to staging"},  # another request
    {"timestamp": "no time"},  # undated: nothing says it is the same turn
    {"intent": ""},
    {"intent": None},
])
def test_only_dated_entries_of_one_machine_and_one_intent_are_copies(other):
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, **{"timestamp": "2026-12-07T10:01:00+00:00", **other})]
    assert ids(arrange(rows, {})) == [A, B]


def test_entries_without_a_time_are_never_copies_of_each_other():
    rows = [row(A, "no time"), row(B, "no time"), row(C, None)]
    assert ids(arrange(rows, {})) == [A, B, C]


def test_a_copy_that_was_replaced_gives_way_to_one_that_was_not():
    """While the turn's newest answer is current, the closest copy that no entry replaces stays."""
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:05:00+00:00")]
    arranged = arrange(rows, {A: (B,)})
    assert ids(arranged) == [B] and arranged[0]["copies"] == [{"id": A, "timestamp": "2026-12-07T10:00:00+00:00"}]
    assert "superseded_by" not in arranged[0]
    older = arrange(rows, {A: (C,)})  # an early status was replaced, the final answer was not
    assert ids(older) == [B] and "superseded_by" not in older[0]


def test_the_newest_answer_of_a_turn_decides_whether_the_turn_was_replaced():
    """A status A and the final answer B of one request, then Z replaces B: the row is B, below
    Z and marked, not the stale status standing above the answer that replaced the final one."""
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row("1" * 12, "2026-12-07T09:00:00+00:00", "another question"),
            row(B, "2026-12-07T10:10:00+00:00"), row(D, "2026-12-08T09:00:00+00:00", "the request, answered again")]
    arranged = arrange(rows, {B: (D,)})
    assert ids(arranged) == [D, "1" * 12, B]
    assert arranged[2]["superseded_by"] == [D]
    assert arranged[2]["copies"] == [{"id": A, "timestamp": "2026-12-07T10:00:00+00:00"}]
    both = arrange(rows[:1] + rows[2:3], {A: (C,), B: (C,)})  # every copy was replaced: the newest stays
    assert ids(both) == [B] and both[0]["superseded_by"] == [C]


def test_a_chain_through_a_turns_own_copies_ends_outside_the_turn():
    """A was corrected by B within the turn and B was later replaced by C: the row is B, below C,
    and names C, never a copy folded into itself."""
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:05:00+00:00"),
            row("1" * 12, "2026-12-07T09:00:00+00:00", "another question"),
            row(C, "2026-12-09T09:00:00+00:00", "the request, answered again")]
    for ranked in (rows, [rows[1], rows[0], *rows[2:]]):  # whichever copy is nearer the query
        arranged = arrange(ranked, {A: (B,), B: (C,)})
        assert ids(arranged) == [C, "1" * 12, B], ids(arranged)
        assert arranged[2]["superseded_by"] == [C]
        assert arranged[2]["copies"] == [{"id": A, "timestamp": "2026-12-07T10:00:00+00:00"}]


def test_copies_of_one_second_stay_current_while_one_of_them_is():
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:00:00+00:00")]
    assert ids(arrange(rows, {A: (C,)})) == [B]
    assert ids(arrange(rows, {B: (C,)})) == [A]


# How docs/memory.md tells a caller to replace a folded turn (#876, review 4). The test below keeps
# the page on these words and checks the rule they state.
REPLACE_A_TURN = ("When other answers share that newest time, name them all: the turn counts as current while any "
                  "of its newest answers is, so one id is enough only when that time is unique.")


def test_the_page_says_to_name_every_newest_answer_of_a_folded_turn():
    """Of two answers logged in a turn's last second, naming one leaves the turn current: its row
    stays above the replacement, unmarked. Naming both puts the row below it, marked."""
    page = (Path(__file__).resolve().parents[1] / "docs" / "memory.md").read_text(encoding="utf-8")
    assert REPLACE_A_TURN in " ".join(page.split())
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:00:00+00:00"),
            row(C, "2026-12-08T09:00:00+00:00", "the request, answered again")]
    one = arrange(rows, {A: (C,)})
    assert ids(one) == [B, C] and "superseded_by" not in one[0]
    both = arrange(rows, {A: (C,), B: (C,)})
    assert ids(both) == [C, B] and both[1]["superseded_by"] == [C]


def test_of_replaced_copies_of_one_second_the_one_no_copy_replaces_stays():
    """A and B were logged in one second, B replaced A and C replaced B: the row is B, below C,
    whichever of the two is nearer the query."""
    copies = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:00:00+00:00")]
    others = [row("1" * 12, "2026-12-07T09:00:00+00:00", "another question"),
              row(C, "2026-12-09T09:00:00+00:00", "the request, answered again")]
    for ranked in (copies + others, copies[::-1] + others):
        arranged = arrange(ranked, {A: (B,), B: (C,)})
        assert ids(arranged) == [C, "1" * 12, B], ids(arranged)
        assert arranged[2]["superseded_by"] == [C]


def test_of_chained_answers_of_one_second_the_latest_speaks_for_the_turn():
    """A, M and B were logged in one second, A and B answering one request: M replaced A, B
    replaced M, and a day later C replaced B (#876, review 3). B is the latest of the three in
    the order one second gives them, so its row stands below C and M below it, whichever copy is
    nearer the query and also when M is filtered out, never A's row above both."""
    second, day_later = "2026-12-07T10:00:00+00:00", "2026-12-08T10:00:00+00:00"
    middle = "a" + "b" * 11  # between A and B: an entry replaces one of its own second only when that id is lower
    relation = replacements([entry(A, second), entry(middle, second, [A]), entry(B, second, [middle]),
                             entry(C, day_later, [B])])
    assert relation == {A: (middle,), middle: (B,), B: (C,)}
    copies = [row(A, second, "the request"), row(B, second, "the request")]
    correction, again = row(middle, second, "a correction"), row(C, day_later, "the request, answered again")
    for ranked in ([copies[0], correction, copies[1], again], [copies[1], correction, copies[0], again]):
        arranged = arrange(ranked, relation)
        assert ids(arranged) == [C, B, middle], ids(arranged)
        assert arranged[1]["copies"] == [{"id": A, "timestamp": second}]
        assert arranged[1]["superseded_by"] == [C] and arranged[2]["superseded_by"] == [B]
    for ranked in (copies + [again], copies[::-1] + [again]):
        arranged = arrange(ranked, relation)
        assert ids(arranged) == [C, B], ids(arranged)
        assert arranged[1]["copies"] == [{"id": A, "timestamp": second}]


def test_no_row_stands_for_an_answer_that_its_own_copies_replace():
    """Over random journals whose answers mostly share one second, with the relation that
    replacements derives from them: no row stands for an answer that one of its copies replaces,
    directly or through a chain, and no row ranks above a row that replaces it as exchange reads
    a chain, from a row's own id on."""
    randomness = random.Random(876)
    times = ("2026-12-07T10:00:00+00:00", "2026-12-07T10:00:00+00:00", "2026-12-08T09:00:00+00:00")
    for _ in range(600):
        names = randomness.sample([f"{index:012x}" for index in range(16)], randomness.randint(3, 6))
        journal = [entry(entry_id, randomness.choice(times),
                         randomness.sample([other for other in names if other != entry_id], randomness.randint(1, 2)))
                   for entry_id in names]
        relation = replacements(journal)
        intents = {entry_id: randomness.choice(("the request", "a correction")) for entry_id in names}
        listed = randomness.sample(journal, randomness.randint(1, len(journal)))
        arranged = arrange([row(found.id, found.timestamp, intents[found.id]) for found in listed], relation)
        position = {found["id"]: index for index, found in enumerate(arranged)}
        holder = {copy["id"]: found["id"] for found in arranged for copy in found.get("copies", ())}
        holder.update((found["id"], found["id"]) for found in arranged)
        for found in arranged:
            own, copies = found["id"], {copy["id"] for copy in found.get("copies", ())}
            chained, queue = set(), [own]
            while queue:
                for replacer in relation.get(queue.pop(), ()):
                    if replacer not in chained:
                        chained.add(replacer)
                        queue.append(replacer)
            assert not chained & copies, (journal, listed, arranged)
            seen, queue = {own}, [own]
            while queue:
                for replacer in relation.get(queue.pop(), ()):
                    step = holder.get(replacer, replacer)  # a copy carries the chain on by its row's own id
                    if step not in seen:
                        seen.add(step)
                        queue.append(step)
                        assert position.get(step, -1) < position[own], (journal, listed, arranged)


def test_a_long_run_of_copies_lists_the_newest_and_counts_the_rest():
    rows = [row(f"{index:012x}", f"2026-12-07T10:{index:02d}:00+00:00") for index in range(14)]
    [only] = arrange(rows, {})
    assert only["id"] == f"{0:012x}" and only["copies_total"] == 13
    assert [copy["id"] for copy in only["copies"]] == [f"{index:012x}" for index in range(13, 3, -1)]
    assert len(only["copies"]) == entry_actuality.MAX_LISTED


def test_copies_are_listed_newest_first_by_the_moment_they_stand_for():
    """A journal time keeps its offset (#876, review 4): 10:05 at +02:00 is 08:05 in UTC, older than
    08:10 in UTC though its text sorts after it. Each copy keeps its time as written."""
    rows = [row(A, "2026-12-07T08:00:00+00:00"), row(B, "2026-12-07T10:05:00+02:00"),
            row(C, "2026-12-07T08:10:00+00:00")]
    [only] = arrange(rows, {})
    assert only["id"] == A
    assert only["copies"] == [{"id": C, "timestamp": "2026-12-07T08:10:00+00:00"},
                              {"id": B, "timestamp": "2026-12-07T10:05:00+02:00"}]


def test_folding_and_exchanging_work_together():
    rows = [row(A, "2026-12-07T10:00:00+00:00", "the old plan"),
            row("1" * 12, "2026-12-07T11:00:00+00:00", "something else"),
            row(B, "2026-12-08T09:00:00+00:00", "the plan, corrected"),
            row(C, "2026-12-08T09:03:00+00:00", "the plan, corrected")]
    arranged = arrange(rows, {A: (B,)})
    assert ids(arranged) == [B, "1" * 12, A]
    assert arranged[0]["copies"] == [{"id": C, "timestamp": "2026-12-08T09:03:00+00:00"}]
    assert arranged[2]["superseded_by"] == [B]


def test_the_rows_given_are_left_as_they_were():
    rows = [row(A, "2026-12-07T10:00:00+00:00"), row(B, "2026-12-07T10:01:00+00:00"),
            row(C, "2026-12-07T12:00:00+00:00", "unrelated")]
    before = json.dumps(rows)
    arranged = arrange(rows, {C: (D,)})
    assert json.dumps(rows) == before
    assert arranged[0] is not rows[0] and arranged[1] is not rows[2]  # a marked row is a copy
    assert arrange(rows[2:], {}) == rows[2:] and arrange(rows[2:], {})[0] is rows[2]
    assert arrange([], {A: (B,)}) == []


def test_a_row_counts_with_the_revision_it_shows_or_with_nothing():
    """A search reads the journal after the index (#876, review 4). A rotation between the two
    reads leaves a row without its entry, a keyed revision leaves it with another revision of its
    id. Either row is unmatched: it folds with no other row, declares nothing and names no turn,
    and a declaration naming it is judged by the time the row shows. An entry no row shows counts."""
    rotated, revised, plan, outside, early = (digit * 12 for digit in "13579")
    rows = [row(rotated, "2026-12-07T10:00:00+00:00", "continue"),
            row(revised, "2026-12-07T10:04:00+00:00", "continue"),
            row(plan, "2026-12-07T10:00:00+00:00", "the plan")]
    journal = [entry(revised, "2026-12-07T10:30:00+00:00", [plan], session_id="s-2"),  # the revision under its key
               entry(plan, "2026-12-07T10:00:00+00:00", session_id="s-1"),
               entry(outside, "2026-12-07T11:00:00+00:00", [rotated]),  # a filter kept it out of the rows
               entry(early, "2026-12-07T10:02:00+00:00", [revised])]  # written before the revision the row shows
    kept, unmatched = evidence(rows, journal)
    assert unmatched == {rotated, revised}
    relation, keys = replacements(kept), turn_keys(kept)
    assert relation == {rotated: (outside,)} and keys == {plan: ("s-1",)}
    arranged = arrange(rows, relation, turns=keys, apart=unmatched)
    assert ids(arranged) == [rotated, revised, plan]
    assert arranged[0]["superseded_by"] == [outside] and "superseded_by" not in arranged[2]
    assert all("copies" not in found for found in arranged)
    matching = [entry(found["id"], found["timestamp"]) for found in rows]
    assert evidence(rows, matching) == (matching, set())  # nothing changed between the reads


# --- the journal --------------------------------------------------------------------------------

def block(entry_id, timestamp, intent, outcome, machine=None, actuality=None, **metadata):
    lines = [f"## {timestamp} | {entry_id}", f"**Intent:** {intent}", "**Action:** Agent: devops_engineer",
             f"**Outcome:** {outcome}"]
    if actuality:
        metadata["actuality"] = actuality
    if metadata:
        lines.append("**Meta:** " + json.dumps(metadata))
    if machine:
        lines.append(f"**Machine:** {machine}")
    return "\n".join(lines) + "\n\n"


def put(path, text):
    """``text`` in ``path`` with the line ends it was given, on every platform."""
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


class Sync:
    def __init__(self, segment):
        self.segment = segment

    def machines(self, history_path):
        return MachineHistory("this-mac", (("machine-b", str(self.segment)),))

    def appended(self, history_path, entry_id):
        pass


def test_an_entry_keeps_its_id_and_leaves_archives_and_segments_alone(tmp_path):
    """#876: the id hashes intent, action and outcome, so the map does not change it, and a
    replacement is one new entry: the archive and the segment that hold what it replaces are not
    rewritten."""
    archived, synced = "a" * 12, "b" * 12
    (tmp_path / "history").mkdir()
    (tmp_path / "other").mkdir()
    archive = put(tmp_path / "history" / "2026-08.md",
                  block(archived, "2026-08-10T10:00:00+00:00", "how do we deploy", "by hand"))
    segment = put(tmp_path / "2026-10.md", block(synced, "2026-10-05T10:00:00+00:00", "how do we deploy",
                                                 "with the old script", machine="machine-b"))
    kept = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (archive, segment)}
    times = {path: path.stat().st_mtime_ns for path in (archive, segment)}
    journal = tmp_path / "history.md"
    previous = set_sync(Sync(segment))
    try:
        writer = HistoryWriter(str(journal), str(tmp_path / "history"))
        text = ("how do we deploy", "Agent: devops_engineer", "with the daemon's update command")
        result = writer.append_entry(*text, metadata={"actuality": {"supersedes": [archived, synced]}})
        assert result["status"] == "recorded"
        assert result["entry_id"] == HistoryWriter._compute_entry_hash(*text)
        plain = HistoryWriter(str(tmp_path / "other" / "history.md"))
        assert plain.append_entry(*text)["entry_id"] == result["entry_id"]  # the same text without the map
        assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (archive, segment)} == kept
        assert {path: path.stat().st_mtime_ns for path in (archive, segment)} == times
        reader = HistoryReader(str(journal), str(tmp_path / "history"))
        merged = reader.search_entries()  # with sync: this checkout's journal, its archives and the segments
        assert {found.id for found in merged} == {archived, synced, result["entry_id"]}
        assert replacements(merged) == {archived: (result["entry_id"],), synced: (result["entry_id"],)}
    finally:
        set_sync(previous)
    alone = HistoryReader(str(journal), str(tmp_path / "history")).search_entries()
    assert [found.id for found in alone] == [result["entry_id"]]  # without sync a search ranks history.md alone
    assert alone[0].metadata["actuality"] == {"supersedes": [archived, synced]}


# --- the tool -----------------------------------------------------------------------------------

E = {number: f"{number:012x}" for number in range(1, 8)}
JOURNAL = "".join([
    # The first answer to a request (the closest match) and a second one three minutes later.
    block(E[1], "2026-12-07T10:00:00+00:00", "how do we deploy", "the first answer angle=5"),
    block(E[2], "2026-12-07T10:03:00+00:00", "how do we deploy", "the answer after the hook sent it back angle=20"),
    block(E[3], "2026-12-07T11:00:00+00:00", "something unrelated", "an unrelated answer angle=30"),
    # A day later an entry replaces the first answer.
    block(E[4], "2026-12-08T12:00:00+00:00", "deploy, corrected", "the corrected answer angle=60",
          actuality={"supersedes": [E[1]]}),
    # The same request on another occasion is another turn.
    block(E[5], "2026-12-07T18:00:00+00:00", "how do we deploy", "the same request that evening angle=40"),
    block(E[6], "2026-12-07T09:00:00+00:00", "the release plan", "the old plan angle=10"),
    block(E[7], "2026-12-08T13:00:00+00:00", "the release plan, revised", "the new plan angle=70",
          actuality={"supersedes": [E[6]], "observed_at": "2026-12-08"}),
])


@pytest.fixture
def searched(tmp_path, monkeypatch):
    """A workspace whose journal is JOURNAL, searched with vectors that rank by each entry's ``angle``."""
    import src.engine.embedder as embedder
    import src.server as server
    from src.daemon.workspaces import HistoryStores

    root = tmp_path / "client_repo"
    root.mkdir()
    put(root / "history.md", JOURNAL)
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(root))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    monkeypatch.delenv("AGENTS_DERIVED_DIR", raising=False)
    engine_config._reset_client_repo_root_cache()

    def vector(text):
        angle = np.deg2rad(float(re.search(r"angle=(\d+)", text).group(1)))
        return np.asarray([np.cos(angle), np.sin(angle)], dtype=np.float32)

    async def ready(name):
        return None

    monkeypatch.setattr(embedder, "embed_texts", lambda texts: np.asarray([vector(text) for text in texts]))
    monkeypatch.setattr(embedder, "embed_query", lambda text: np.asarray([1.0, 0.0], dtype=np.float32))
    monkeypatch.setattr(embedder, "model_fingerprint", lambda: "fake-model")
    monkeypatch.setattr(server, "_readiness_problem", ready)
    monkeypatch.setattr(server, "_history_stores", HistoryStores())
    yield server
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_a_search_folds_a_turns_copies_and_ranks_the_replaced_below_its_replacement(searched):
    result = json.loads(await searched.read_history(query="deploy"))
    assert result["mode"] == "semantic"
    # By distance alone: 1, 6, 2, 3, 5, 4, 7. Entries 1 and 2 are one turn: its first answer was
    # replaced, so the second stays, at the turn's best rank. Entry 6 was replaced by 7: they change places.
    assert ids(result["entries"]) == [E[2], E[7], E[3], E[5], E[4], E[6]]
    first, last = result["entries"][0], result["entries"][-1]
    assert first["copies"] == [{"id": E[1], "timestamp": "2026-12-07T10:00:00+00:00"}]
    assert last["superseded_by"] == [E[7]] and "superseded_by" not in first
    assert all("copies" not in found for found in result["entries"][1:])
    assert all("metadata" not in found for found in result["entries"])


@pytest.mark.asyncio
async def test_pages_are_cut_from_the_arranged_ranking(searched):
    pages = [json.loads(await searched.read_history(query="deploy", limit=2, offset=offset)) for offset in (0, 2, 4, 6)]
    assert [ids(page["entries"]) for page in pages] == [[E[2], E[7]], [E[3], E[5]], [E[4], E[6]], []]
    assert [page["total"] for page in pages] == [2, 2, 2, 0]


@pytest.mark.asyncio
async def test_a_bounded_search_arranges_the_rows_in_range_and_names_a_replacement_outside_it(searched):
    """since and until bound the ranking before it is arranged: rows outside the range are counted in
    range_excluded, the copies of a turn in range still fold, an entry in range still names the
    replacement written after the range, and every row carries its dates."""
    result = json.loads(await searched.read_history(query="deploy", since="2026-12-07T08:00",
                                                    until="2026-12-07T23:59"))
    assert result["range"] == {"since": "2026-12-07T08:00:00Z", "until": "2026-12-07T23:59:59Z"}
    assert result["range_excluded"] == 2  # entries 4 and 7, written on the 8th
    assert ids(result["entries"]) == [E[2], E[6], E[3], E[5]]
    assert result["entries"][0]["copies"] == [{"id": E[1], "timestamp": "2026-12-07T10:00:00+00:00"}]
    assert result["entries"][1]["superseded_by"] == [E[7]]
    assert all(found["as_of_source"] == "entry_time" for found in result["entries"])


@pytest.mark.asyncio
async def test_an_earlier_copy_of_an_entry_the_range_left_out_declares_nothing(searched):
    """A read shows one copy per id, the latest. When the range leaves that copy out, an earlier
    copy of the same id does not speak for it: here only the earlier copy declares a replacement,
    of an entry written after it, and the latest copy declares none."""
    notes = "a" * 12
    put(Path(os.environ["AGENTS_CLIENT_REPO_ROOT"]) / "history.md", "".join([
        block(notes, "2026-12-07T10:00:00+00:00", "deploy notes", "the notes angle=50",
              actuality={"supersedes": [E[2]]}),
        block(E[2], "2026-12-07T11:00:00+00:00", "how do we deploy", "the answer angle=5"),
        block(notes, "2026-12-09T10:00:00+00:00", "deploy notes", "the notes angle=50"),
    ]))
    result = json.loads(await searched.read_history(query="deploy", until="2026-12-08"))
    assert ids(result["entries"]) == [E[2]] and result["range_excluded"] == 1
    assert "superseded_by" not in result["entries"][0]


@pytest.mark.asyncio
async def test_a_search_keeps_the_turns_a_hook_logged_apart(searched):
    """Three turns with one short prompt, as the Stop hook logs them, are three rows; two answers
    the model logged itself for one request are one."""
    hooked = {"logged_by": "stop_hook", "session_id": "s-1"}
    put(Path(os.environ["AGENTS_CLIENT_REPO_ROOT"]) / "history.md", "".join([
        block(E[1], "2026-12-07T10:00:00+00:00", "continue", "step one is done angle=5", prompt_id="p-1", **hooked),
        block(E[2], "2026-12-07T10:04:00+00:00", "continue", "step two is done angle=10", prompt_id="p-2", **hooked),
        block(E[3], "2026-12-07T10:08:00+00:00", "continue", "step three is done angle=20", prompt_id="p-3", **hooked),
        block(E[4], "2026-12-07T11:00:00+00:00", "what is left", "a status angle=30"),
        block(E[5], "2026-12-07T11:05:00+00:00", "what is left", "the full answer angle=40"),
    ]))
    result = json.loads(await searched.read_history(query="steps"))
    assert ids(result["entries"]) == [E[1], E[2], E[3], E[4]]
    assert all("copies" not in found for found in result["entries"][:3])
    assert result["entries"][3]["copies"] == [{"id": E[5], "timestamp": "2026-12-07T11:05:00+00:00"}]


@pytest.mark.asyncio
async def test_a_search_keeps_hook_turns_without_prompt_ids_apart(searched):
    """#876 review: without a prompt id in the Stop input, "continue" in two sessions is two rows,
    and in one session the key each turn's entry was written under keeps its turns apart; the
    model's own keyed answers to one short request still fold."""
    def written(entry_id, **metadata):  # a keyed write's entry id begins its key digest
        return {"_agents_write": {"version": 1, "key_digest": entry_id.ljust(64, "0")}, **metadata}

    put(Path(os.environ["AGENTS_CLIENT_REPO_ROOT"]) / "history.md", "".join([
        block(E[1], "2026-12-07T10:00:00+00:00", "continue", "step one is done angle=5",
              logged_by="stop_hook", session_id="s-1"),
        block(E[2], "2026-12-07T10:04:00+00:00", "continue", "step two is done angle=10",
              logged_by="stop_hook", session_id="s-2"),
        block(E[3], "2026-12-07T11:00:00+00:00", "go on", "part one angle=20",
              **written(E[3], logged_by="stop_hook", session_id="s-3")),
        block(E[4], "2026-12-07T11:04:00+00:00", "go on", "part two angle=30",
              **written(E[4], logged_by="stop_hook", session_id="s-3")),
        block(E[5], "2026-12-07T12:00:00+00:00", "yes", "the first turn's answer angle=40", **written(E[5])),
        block(E[6], "2026-12-07T12:06:00+00:00", "yes", "the second turn's answer angle=50", **written(E[6])),
    ]))
    result = json.loads(await searched.read_history(query="steps"))
    assert ids(result["entries"]) == [E[1], E[2], E[3], E[4], E[5]]
    assert all("copies" not in found for found in result["entries"][:4])
    assert result["entries"][4]["copies"] == [{"id": E[6], "timestamp": "2026-12-07T12:06:00+00:00"}]


@pytest.mark.asyncio
async def test_a_rotation_between_the_two_reads_folds_no_two_sessions(searched, monkeypatch):
    """#876 review 4: a search reads the journal for its rows' metadata after the index. A rotation
    in between moves two sessions' "continue" out of that read: their rows fold with no other row,
    while rows whose entries the read finds fold as before."""
    root = Path(os.environ["AGENTS_CLIENT_REPO_ROOT"])
    rotated = "".join([
        block(E[1], "2026-12-07T10:00:00+00:00", "continue", "step one is done angle=5",
              logged_by="stop_hook", session_id="s-1"),
        block(E[2], "2026-12-07T10:04:00+00:00", "continue", "step two is done angle=10",
              logged_by="stop_hook", session_id="s-2"),
    ])
    left = "".join([block(E[3], "2026-12-07T11:00:00+00:00", "what is left", "a status angle=20"),
                    block(E[4], "2026-12-07T11:05:00+00:00", "what is left", "the full answer angle=30")])
    put(root / "history.md", rotated + left)
    read = HistoryReader.search_entries

    def rotating(reader):
        (root / "history").mkdir(exist_ok=True)
        put(root / "history" / "2026-12.md", rotated)
        put(root / "history.md", left)
        return read(reader)

    monkeypatch.setattr(HistoryReader, "search_entries", rotating)
    result = json.loads(await searched.read_history(query="steps"))
    assert ids(result["entries"]) == [E[1], E[2], E[3]]
    assert all("copies" not in found for found in result["entries"][:2])
    assert result["entries"][2]["copies"] == [{"id": E[4], "timestamp": "2026-12-07T11:05:00+00:00"}]


@pytest.mark.asyncio
async def test_a_revision_between_the_two_reads_replaces_nothing_for_the_answer_shown(searched, monkeypatch):
    """#876 review 4: a keyed revision between the index read and the journal read keeps the
    entry's id at a later time, and here it adds a ``supersedes``. The row shows the revision the
    index ranked, which declared nothing, so nothing moves; the next search ranks the revision and
    reads its declaration."""
    root = Path(os.environ["AGENTS_CLIENT_REPO_ROOT"])
    plan = block(E[1], "2026-12-07T09:00:00+00:00", "the release plan", "the old plan angle=5")
    put(root / "history.md", plan + block(E[2], "2026-12-08T13:00:00+00:00", "the release plan, revised",
                                          "a first draft angle=20"))
    read, revised = HistoryReader.search_entries, []

    def revising(reader):
        if not revised:
            revised.append(True)
            put(root / "history.md", plan + block(E[2], "2026-12-08T13:00:01+00:00", "the release plan, revised",
                                                  "the new plan angle=20", actuality={"supersedes": [E[1]]}))
        return read(reader)

    monkeypatch.setattr(HistoryReader, "search_entries", revising)
    first = json.loads(await searched.read_history(query="plan"))
    assert ids(first["entries"]) == [E[1], E[2]]
    assert all("superseded_by" not in found for found in first["entries"])
    assert first["entries"][1]["outcome"] == "a first draft angle=20"  # the revision the index ranked
    again = json.loads(await searched.read_history(query="plan"))
    assert ids(again["entries"]) == [E[2], E[1]] and again["entries"][1]["superseded_by"] == [E[2]]


@pytest.mark.asyncio
async def test_the_tools_name_the_marks_their_rows_can_carry():
    """A tool's description is the only contract a calling model reads."""
    import src.server as server

    described = {tool.name: tool.description for tool in await server.mcp.list_tools()}
    assert all(mark in described["read_history"] for mark in ("copies?", "copies_total?", "superseded_by?"))
    assert "actuality?" in described["read_shared_memory"] and "superseded_by?" in described["read_shared_memory"]
    schemas = {tool.name: tool.inputSchema for tool in await server.mcp.list_tools()}
    assert "actuality" in schemas["log_interaction"]["properties"]


@pytest.mark.asyncio
async def test_a_listing_and_an_entry_show_what_the_entry_declares(searched):
    listed = json.loads(await searched.read_history(limit=1))  # newest first: the replacement above the replaced
    assert listed["entries"][0]["id"] == E[7]
    assert listed["entries"][0]["metadata"]["actuality"] == {"supersedes": [E[6]], "observed_at": "2026-12-08"}
    replaced = json.loads(await searched.read_history(entry_id=E[6]))["entries"][0]
    assert replaced["metadata"] is None  # the replaced entry itself is as it was written


# --- memory notes -------------------------------------------------------------------------------

def note(name, body, kind="project", **metadata):
    lines = ["---", f"name: {name}", f"description: about {name}", "metadata:", f"  type: {kind}"]
    for key, value in metadata.items():
        lines.append(f"  {key}: {json.dumps(value) if isinstance(value, list) else value}")
    return "\n".join(lines + ["---", "", body, ""])


@pytest.fixture
def memory(tmp_path):
    """A Claude configuration directory with the memory of two projects."""
    root, other = tmp_path / "work" / "alpha", tmp_path / "work" / "beta"
    claude = tmp_path / "home" / ".claude"
    own = claude / "projects" / native.project_name(root) / "memory"
    theirs = claude / "projects" / native.project_name(other) / "memory"
    for directory in (root, other, own, theirs):
        directory.mkdir(parents=True)
    # The replaced note says "deploy" more often, so a lexical search ranks it first.
    put(own / "deploy_old.md", note("deploy-old", "deploy by hand: deploy, then deploy again"))
    put(own / "deploy_new.md",
        note("deploy-new", "deploy with the update command", supersedes=["deploy_old.md", "../escape.md"],
             observed_at="2026-12-07", valid_until="2027-01-31T00:00:00+00:00", review_by="2027-01-15"))
    put(own / "unrelated.md", note("unrelated", "the owner prefers dark themes"))
    # Another project names the same file name: its own directory holds no such note.
    put(theirs / "plan.md", note("plan", "beta's plan to deploy", supersedes="deploy_old.md"))
    index = shared.SharedMemoryIndex(str(tmp_path / "index"), embed_texts=pytest.fail, embed_query=pytest.fail)

    def read(**arguments):
        return shared.read(root=root, stores=[native.Store(claude.resolve(), "claude", "~/.claude")], index=index,
                           semantic=False, **arguments)
    return read


def test_the_memory_reader_accepts_the_keys_under_metadata():
    meta, parsed = native.frontmatter(
        "---\nname: n\nobserved_at: 2026-01-01\nmetadata:\n  type: project\n  observed_at: 2026-12-07\n"
        "  valid_until: 2027-01-31T00:00:00+00:00\n  review_by: next spring\n"
        "  supersedes: [old.md, old.md, 7, ../up.md, 'a/b.md', other.md]\n---\nbody\n")
    assert parsed
    assert native.actuality(meta) == {"observed_at": "2026-12-07", "valid_until": "2027-01-31T00:00:00+00:00",
                                      "supersedes": ["old.md", "other.md"]}
    assert native.actuality({"metadata": {"supersedes": "old.md"}}) == {"supersedes": ["old.md"]}
    for nothing in ({}, {"metadata": "text"}, {"supersedes": ["old.md"]}, {"metadata": {"supersedes": {"a": 1}}}):
        assert native.actuality(nothing) == {}
    many = {"metadata": {"supersedes": [f"note-{index}.md" for index in range(native.MAX_SUPERSEDES + 4)]}}
    assert len(native.actuality(many)["supersedes"]) == native.MAX_SUPERSEDES


def test_a_notes_list_is_read_only_up_to_the_limit():
    """A note can list as many names as a megabyte holds: the scan stops once the limit is kept."""
    class Listed(list):
        read = 0

        def __iter__(self):
            for item in list.__iter__(self):
                self.read += 1
                yield item

    names = Listed(f"note-{index}.md" for index in range(5_000))
    kept = native.actuality({"metadata": {"supersedes": names}})["supersedes"]
    assert kept == [f"note-{index}.md" for index in range(native.MAX_SUPERSEDES)]
    assert names.read <= native.MAX_SUPERSEDES + 1, names.read


def test_a_moment_of_a_note_comes_without_the_space_around_it():
    padded = {"metadata": {"observed_at": "   2026-12-07" + " " * 500, "review_by": "\t2027-01-15T00:00:00+00:00\n"}}
    assert native.actuality(padded) == {"observed_at": "2026-12-07", "review_by": "2027-01-15T00:00:00+00:00"}


def test_a_moment_of_a_note_is_never_longer_than_a_time_can_be():
    """A time parses with any number of fraction digits; a listing shows a moment whole."""
    long = "2026-12-07T10:00:00." + "1" * 60_000 + "+00:00"
    exact = "2026-12-07T10:00:00.123456+00:00"
    assert len(exact) <= native.MOMENT_CHARS < len(long)
    assert native.actuality({"metadata": {"observed_at": long, "valid_until": exact}}) == {"valid_until": exact}


def test_a_moment_of_a_note_is_tested_for_its_type_before_it_becomes_text():
    """An integer of more than 4,300 digits cannot become text (#876, review 3): such a moment is
    left out and the note's other keys are kept."""
    huge = 16 ** 4000  # what YAML makes of an unquoted hexadecimal number of 4,000 digits
    moments = {"observed_at": huge, "valid_until": 20270131, "review_by": "2027-01-15"}
    assert native.actuality({"metadata": moments}) == {"review_by": "2027-01-15"}


def test_a_fact_shows_what_its_note_says_and_what_replaced_it(memory):
    facts = {fact["name"]: fact for fact in memory()["facts"]}
    assert facts["deploy-new"]["actuality"] == {
        "observed_at": "2026-12-07", "valid_until": "2027-01-31T00:00:00+00:00", "review_by": "2027-01-15",
        "supersedes": ["deploy_old.md"]}
    assert facts["deploy-old"]["superseded_by"] == [facts["deploy-new"]["id"]]
    assert "actuality" not in facts["deploy-old"] and "superseded_by" not in facts["deploy-new"]
    assert "actuality" not in facts["unrelated"] and "superseded_by" not in facts["unrelated"]
    whole = memory(fact_id=facts["deploy-old"]["id"])["facts"][0]
    assert whole["superseded_by"] == [facts["deploy-new"]["id"]]


def test_a_replaced_note_ranks_below_its_replacement_in_a_query(memory):
    payload = memory(query="deploy")
    assert payload["mode"] == "lexical"
    names = [fact["name"] for fact in payload["facts"]]
    assert names == ["deploy-new", "deploy-old"]
    # The lexical ranks say what the order was before the two changed places.
    ranks = {fact["name"]: fact["match"]["lexical"]["rank"] for fact in payload["facts"]}
    assert ranks == {"deploy-old": 1, "deploy-new": 2}


def test_a_note_that_names_itself_replaces_nothing(tmp_path):
    root = tmp_path / "work" / "alpha"
    claude = tmp_path / "home" / ".claude"
    own = claude / "projects" / native.project_name(root) / "memory"
    for directory in (root, own):
        directory.mkdir(parents=True)
    put(own / "plan.md", note("plan", "the plan", supersedes=["plan.md"]))
    index = shared.SharedMemoryIndex(str(tmp_path / "index"), embed_texts=pytest.fail, embed_query=pytest.fail)
    [fact] = shared.read(root=root, stores=[native.Store(claude.resolve(), "claude", "~/.claude")], index=index,
                         semantic=False)["facts"]
    assert fact["actuality"] == {"supersedes": ["plan.md"]} and "superseded_by" not in fact


def test_a_note_with_a_huge_number_for_a_moment_is_served_without_it(tmp_path):
    """The note is a fact without that key, not a file counted unreadable (#876, review 3)."""
    root = tmp_path / "work" / "alpha"
    claude = tmp_path / "home" / ".claude"
    own = claude / "projects" / native.project_name(root) / "memory"
    for directory in (root, own):
        directory.mkdir(parents=True)
    put(own / "plan.md", note("plan", "the plan", observed_at="0x" + "f" * 4000, review_by="2027-01-15"))
    index = shared.SharedMemoryIndex(str(tmp_path / "index"), embed_texts=pytest.fail, embed_query=pytest.fail)
    payload = shared.read(root=root, stores=[native.Store(claude.resolve(), "claude", "~/.claude")], index=index,
                          semantic=False)
    assert [(fact["name"], fact["actuality"]) for fact in payload["facts"]] == [("plan", {"review_by": "2027-01-15"})]
    assert not payload.get("skipped"), payload.get("skipped")


def test_a_note_replaces_only_notes_of_its_own_memory_directory(memory):
    facts = {fact["name"]: fact for fact in memory(scope="all")["facts"]}
    assert facts["plan"]["actuality"] == {"supersedes": ["deploy_old.md"]}
    assert facts["deploy-old"]["superseded_by"] == [facts["deploy-new"]["id"]]  # not beta's plan
    # The two notes of this project change places; beta's plan keeps the rank it had.
    assert [fact["name"] for fact in memory(scope="all", query="deploy")["facts"]] == [
        "deploy-new", "deploy-old", "plan"]


def test_a_replacement_of_another_type_still_marks_what_it_replaced(tmp_path):
    """The type narrows what is listed, not what replaces what: no scope hides the replacement."""
    root = tmp_path / "work" / "alpha"
    claude = tmp_path / "home" / ".claude"
    own = claude / "projects" / native.project_name(root) / "memory"
    for directory in (root, own):
        directory.mkdir(parents=True)
    put(own / "old.md", note("old", "deploy by hand", kind="feedback"))
    put(own / "new.md", note("new", "deploy with the update command", supersedes=["old.md"]))
    index = shared.SharedMemoryIndex(str(tmp_path / "index"), embed_texts=pytest.fail, embed_query=pytest.fail)
    stores = [native.Store(claude.resolve(), "claude", "~/.claude")]
    everything = {fact["name"]: fact for fact in shared.read(root=root, stores=stores, index=index,
                                                             semantic=False)["facts"]}
    [only] = shared.read(root=root, stores=stores, index=index, semantic=False, memory_type="feedback")["facts"]
    assert only["name"] == "old" and only["superseded_by"] == [everything["new"]["id"]]
    [searched_fact] = shared.read(root=root, stores=stores, index=index, semantic=False, memory_type="feedback",
                                  query="deploy")["facts"]
    assert searched_fact["superseded_by"] == [everything["new"]["id"]]


def test_a_codex_note_replaces_only_notes_of_the_directory_it_lies_in(tmp_path):
    """Codex keeps two memory directories in one home: a name in one says nothing of the other."""
    codex = tmp_path / "home" / ".codex"
    for directory in (codex / "memories", codex / "memories_v2"):
        directory.mkdir(parents=True)
    put(codex / "memories" / "plan.txt", "The first plan: deploy by hand.\n")
    put(codex / "memories_v2" / "plan.txt", "The second plan: deploy with a script.\n")
    put(codex / "memories_v2" / "plan_now.md", note("plan-now", "deploy with the update command",
                                                    supersedes="plan.txt"))
    index = shared.SharedMemoryIndex(str(tmp_path / "index"), embed_texts=pytest.fail, embed_query=pytest.fail)
    facts = shared.read(root=None, scope="user", stores=[native.Store(codex.resolve(), "codex", "~/.codex")],
                        index=index, semantic=False)["facts"]
    by_text = {fact["text"].split(":")[0]: fact for fact in facts if "plan" in fact["text"][:20]}
    replacement = next(fact for fact in facts if fact["name"] == "plan-now")
    assert by_text["The second plan"]["superseded_by"] == [replacement["id"]]
    assert "superseded_by" not in by_text["The first plan"]

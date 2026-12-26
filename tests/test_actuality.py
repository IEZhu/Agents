"""The dates a reader can reason with (#867): the server clock's spelling and a row's three keys."""
from __future__ import annotations

import math

import pytest

from src import actuality

DAY = actuality.SECONDS_PER_DAY
# 2026-12-07T10:00:00Z
MOMENT = 1_796_637_600.0


def test_a_moment_is_spelled_in_utc_to_the_second_with_a_z():
    assert actuality.utc(MOMENT) == "2026-12-07T10:00:00Z"
    assert actuality.utc(MOMENT + 0.9) == "2026-12-07T10:00:00Z"
    assert actuality.utc(0) == "1970-01-01T00:00:00Z"


@pytest.mark.parametrize("seconds", [None, math.inf, -math.inf, math.nan, 1e30])
def test_a_time_no_calendar_holds_is_no_moment(seconds):
    assert actuality.utc(seconds) is None


def test_an_age_is_days_to_one_decimal_and_never_negative():
    assert actuality.age_days(MOMENT, MOMENT) == 0.0
    assert actuality.age_days(MOMENT, MOMENT + 16.34 * DAY) == 16.3
    assert actuality.age_days(MOMENT, MOMENT + 3 * 3600) == 0.1
    # A moment ahead of the clock (another machine's skew, a hand-set date) has no age yet.
    future = actuality.age_days(MOMENT + DAY, MOMENT)
    assert future == 0.0 and math.copysign(1.0, future) == 1.0


def test_a_row_carries_its_moment_its_source_and_its_age():
    row = actuality.dates(MOMENT, actuality.ENTRY_TIME, MOMENT + 2.5 * DAY)
    assert row == {"as_of": "2026-12-07T10:00:00Z", "as_of_source": "entry_time", "age_days": 2.5}
    assert list(row) == ["as_of", "as_of_source", "age_days"]


@pytest.mark.parametrize("moment", [None, math.nan, 1e30])
def test_a_row_without_a_moment_is_undated_not_guessed(moment):
    assert actuality.dates(moment, actuality.FILE_MTIME, MOMENT) == {
        "as_of": None, "as_of_source": None, "age_days": None}


def test_the_clock_is_the_systems():
    import time

    before = time.time()
    assert before <= actuality.clock() <= time.time()
    assert set(actuality.SOURCES) == {"entry_time", "frontmatter_modified", "file_mtime", "last_verdict"}

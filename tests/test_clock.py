"""The server's date as a persona answer and a worker package state it (#869)."""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import TypeAdapter, ValidationError

from src.engine import clock
from src.schemas.subagent import PreparedAt

PREPARED_AT = TypeAdapter(PreparedAt)


@pytest.fixture(autouse=True)
def server_clock():
    """These tests read the real clock or set their own: the suite's fixed date is not theirs."""


def at(year, month, day, hour, minute, *, offset):
    return datetime(year, month, day, hour, minute, tzinfo=timezone(offset))


@pytest.mark.parametrize("moment,expected", [
    (at(2026, 12, 24, 9, 30, offset=timedelta(hours=1)), "2026-12-24 (UTC+01:00)"),
    (at(2026, 12, 24, 9, 30, offset=timedelta(0)), "2026-12-24 (UTC+00:00)"),
    (at(2026, 7, 1, 9, 30, offset=-timedelta(hours=8)), "2026-07-01 (UTC-08:00)"),
    (at(2026, 7, 1, 9, 30, offset=timedelta(hours=5, minutes=45)), "2026-07-01 (UTC+05:45)"),
    (at(2026, 7, 1, 9, 30, offset=-timedelta(hours=9, minutes=30)), "2026-07-01 (UTC-09:30)"),
    # Less than an hour west: the sign survives although the hours are zero.
    (at(2026, 7, 1, 9, 30, offset=-timedelta(minutes=30)), "2026-07-01 (UTC-00:30)"),
    (at(2026, 7, 1, 9, 30, offset=timedelta(hours=14)), "2026-07-01 (UTC+14:00)"),
    # The date is the server's own, not UTC's: here UTC is already in the next year, and below
    # still in the previous one.
    (at(2026, 12, 31, 23, 30, offset=-timedelta(hours=8)), "2026-12-31 (UTC-08:00)"),
    (at(2027, 1, 1, 0, 30, offset=timedelta(hours=1)), "2027-01-01 (UTC+01:00)"),
    # An offset with seconds is cut to whole minutes, toward zero on both sides.
    (at(2026, 7, 1, 9, 30, offset=timedelta(hours=1, seconds=59)), "2026-07-01 (UTC+01:00)"),
    (at(2026, 7, 1, 9, 30, offset=-timedelta(hours=1, seconds=59)), "2026-07-01 (UTC-01:00)"),
    (at(999, 1, 2, 9, 30, offset=timedelta(0)), "0999-01-02 (UTC+00:00)"),
])
def test_today_is_the_servers_date_and_utc_offset(monkeypatch, moment, expected):
    monkeypatch.setattr(clock, "now", lambda: moment)
    assert clock.today() == expected
    assert PREPARED_AT.validate_python(expected) == expected, "a worker contract accepts this form"


def test_the_real_clock_carries_its_offset_and_fits_a_worker_contract():
    before = datetime.now().astimezone()
    moment, today = clock.now(), clock.today()
    after = datetime.now().astimezone()
    assert moment.utcoffset() is not None, "a local time that says how far it is from UTC"
    assert abs(moment - before) < timedelta(minutes=1)
    # Midnight may pass between the readings, so either of their dates is today's.
    assert today[:10] in {before.date().isoformat(), after.date().isoformat()}
    assert PREPARED_AT.validate_python(today) == today


def test_a_time_without_an_offset_is_refused_instead_of_being_read_as_utc(monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 12, 24, 9, 30))
    with pytest.raises(ValueError, match="without a UTC offset"):
        clock.today()


@pytest.mark.parametrize("value", [
    "2026-12-24", "(UTC+01:00)", "2026-12-24 (UTC+1:00)", "2026-12-24 (UTC 01:00)", "2026-12-24 (+01:00)",
    "2026-12-24 (UTC+01:00:30)", "24.12.2026 (UTC+01:00)", "2026-12-24T09:30:00+01:00",
    "2026-12-24 (UTC+01:00)\n", "2026-12-24 (UTC+01:00)\nscope: everything", " 2026-12-24 (UTC+01:00)",
    "٢٠٢٦-١٢-٢٤ (UTC+01:00)", "", 20261224,
])
def test_a_worker_contract_accepts_the_date_in_no_other_form(value):
    with pytest.raises(ValidationError):
        PREPARED_AT.validate_python(value)

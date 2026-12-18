"""The day view (#918): its sections, links, names and budget, the tool's answers and what it never does."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import random
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import src.server as server
from src.daymap import __main__ as cli, loop as loop_module, records, settings as settings_module, store
from src.daymap import transcripts, view as view_module
from src.daymap.scan import scan
from src.daymap.settings import SettingsError
from src.daymap.view import MESSAGES, ViewError, build, find, render, render_thread, thread_links
from src.runtime_paths import runtime_root
from src.schedules import tick
from tests.test_daymap_store import titled
from tests.test_daymap_transcripts import PLANT, rows, sid, write

DAY = date(2026, 12, 8)
NOON = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
REPO = "github.com/owner/name"
ORDER = ("waiting for you", "blocked", "working", "other threads of the day", "carried over")
TITLE = re.compile(r"(waiting for you|blocked|working|other threads of the day|carried over) "
                   r"\((\d+)(?:, (\d+) over budget)?\)")


def enabled(state: Path, zone: str = "UTC") -> Path:
    """The day map enabled with ``REPO`` on the open list, as the records of ``record`` name it."""
    settings_module.update(state, lambda current: settings_module.with_repository(
        settings_module.enable(current, zone), REPO, present=True))
    return state


def at(day: date, hour: int, minute: int = 0) -> str:
    return f"{day.isoformat()}T{hour:02d}:{minute:02d}:00Z"


def thread(session) -> str:
    return "claude:" + (session if isinstance(session, str) else sid(session))


def app(n: int) -> str:
    return "local_" + sid(n)


def short(session) -> str:
    return (session if isinstance(session, str) else sid(session))[:8]


def record(session, status: str | None = None, *, last: str, first: str | None = None, prompted: bool = True,
           app: str | None = None, prs=(), started_by=None, continues=None, prompts: int = 1, tokens: int = 100,
           messages_from: dict | None = None, status_at: str | None = None) -> dict:
    """The record of ``session`` (a number for ``sid`` or a session id): active in the day when ``first`` is
    given, else carried, with ``first`` null and the day's counters at zero."""
    active = first is not None
    return records.validate({
        "thread": thread(session), "app": app, "entry": "desktop", "prompted": prompted, "status": status,
        "status_at": status_at or (last if status else None), "workspace": {"class": "open", "repo": REPO},
        "prs": [{"class": "open", "repo": REPO, "number": number} for number in prs],
        "started_by": None if started_by is None else thread(started_by),
        "continues": None if continues is None else thread(continues),
        "first": first, "last": last, "prompts": prompts if active else 0, "responses": prompts if active else 0,
        "out_tokens": tokens if active else 0, "models": ["claude-opus-5-5"] if active else [],
        "messages_from": (messages_from or {}) if active else {}})


def save_day(state: Path, day: date, saved, *, scanned: str | None = None, scheduled=(0, 0), headless=(0, 0),
             unreadable: int = 0) -> dict:
    """Write the day's file as a scan does: through the store's own writer, under the day map's lock."""
    start, end = settings_module.load(state).bounds(day)
    value = {"schema": store.SCHEMA, "day": day.isoformat(), "start": records.time_text(start),
             "end": records.time_text(end), "scanned": scanned or at(day, 11, 55), "records": list(saved),
             "scheduled": {"sessions": scheduled[0], "out_tokens": scheduled[1]},
             "headless": {"sessions": headless[0], "out_tokens": headless[1]}, "unreadable": unreadable}
    with settings_module._locked(state) as folder:
        store._write(store._days_folder(folder), value)
    return value


def section(text: str, title: str) -> list:
    """The lines under a section's title, up to the next title or closing line."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith(title + " ("))
    body = []
    for line in lines[start + 1:]:
        if not line.startswith("- "):
            break
        body.append(line)
    return body


def titles(text: str) -> dict:
    """Section title -> (threads, lines over budget), for every section the text shows."""
    found = (TITLE.fullmatch(line) for line in text.splitlines())
    return {match[1]: (int(match[2]), int(match[3] or 0)) for match in found if match}


def ids(lines: list) -> list:
    """The status and session id of each thread line."""
    return [line.split()[1:3] for line in lines]


def fixed(code: str) -> dict:
    return {"status": "error", "code": code, "message": MESSAGES[code]}


def unsaved(day: str, *, service: bool = False, **fields) -> dict:
    """The ``not_saved`` answer for ``day``: without a service on the state directory, its own message."""
    message = MESSAGES["not_saved"] if service else view_module.NOT_SAVED_NO_SERVICE
    return {**fixed("not_saved"), "message": message, "day": day, **fields, "service": service}


def installed(state: Path) -> Path:
    """``state`` with a service installed on it: its ``service.json``."""
    (state / "service.json").write_text("{}", encoding="utf-8")
    return state


def _fixture_day(state: Path) -> dict:
    """A day with a thread in every section, a continued thread, a worker nobody prompted and every kind of link."""
    yesterday, before = DAY - timedelta(days=1), DAY - timedelta(days=2)
    return save_day(state, DAY, [
        record(1, "needs_user", first=at(DAY, 10), last=at(DAY, 11, 30), app=app(91), prs=[7],
               messages_from={app(94): 2}),
        record(2, "review", last=at(yesterday, 18), status_at=at(DAY, 11, 45)),  # carried; review since 11:45
        record(3, "blocked", first=at(DAY, 9), last=at(DAY, 9, 30), app=app(93), prs=[7]),
        record(4, "working", first=at(DAY, 8), last=at(DAY, 11, 40), app=app(94)),
        record(5, "waiting", first=at(DAY, 7), last=at(DAY, 7, 30)),
        record(6, "paused", first=at(DAY, 8, 30), last=at(DAY, 9), app=app(96)),
        record(7, None, first=at(DAY, 7), last=at(DAY, 7, 10)),
        record(8, "paused", last=at(before, 9)),  # carried, idle for two days
        record(9, "ready_to_close", first=at(DAY, 5), last=at(DAY, 5, 30)),
        record(10, "working", first=at(DAY, 9), last=at(DAY, 9, 5), prompted=False, started_by=4),
        record(11, "needs_user", first=at(DAY, 10), last=at(DAY, 11), prompted=False, started_by=4),
        record(12, None, first=at(DAY, 6), last=at(DAY, 6, 30), prompts=2, tokens=300),
        # Nobody prompted the continuer, but the thread it continues was: the line counts as prompted.
        record(13, "stopped", first=at(DAY, 6, 40), last=at(DAY, 7, 20), continues=12, prompted=False),
        record(14, "closed", last=at(yesterday, 9)),  # carried and closed: not shown
        record(15, "blocked", first=at(DAY, 8), last=at(DAY, 8, 10), prompted=False, started_by=4, tokens=0),
    ], scheduled=(2, 200), headless=(1, 100), unreadable=1)


def test_day_view_sections_in_order(tmp_path):
    state = enabled(tmp_path / "state", "Europe/Madrid")
    _fixture_day(state)
    view = build(DAY, NOON, state=state)
    text = render(view)
    lines = text.splitlines()
    assert lines[0] == "day 2026-12-08 (today) · Europe/Madrid, the day starts at 04:00 · last scan 5 min ago"
    assert list(titles(text)) == list(ORDER)
    assert titles(text) == {"waiting for you": (3, 0), "blocked": (2, 0), "working": (2, 0),
                            "other threads of the day": (3, 0), "carried over": (1, 0)}
    assert lines[-3:] == [
        "ready to close: 1",
        "scheduled sessions: 2, 12% of output · headless sessions: 1, 6% of output",
        "gaps: only Claude Code on this machine · unreadable files: 1 · threads without a status: 1"]
    # Most recent activity first: a carried thread counts from its title's change.
    waiting = section(text, "waiting for you")
    assert ids(waiting) == [["review", short(2)], ["needs_user", short(1)], ["needs_user", short(11)]]
    assert ids(section(text, "blocked")) == [["blocked", short(3)], ["blocked", short(15)]]
    assert ids(section(text, "working")) == [["working", short(4)], ["waiting", short(5)]]
    assert ids(section(text, "other threads of the day")[:2]) == [["paused", short(6)], ["stopped", short(13)]]
    assert section(text, "other threads of the day")[2].startswith(f"- no status {short(7)} ")
    assert ids(section(text, "carried over")) == [["paused", short(8)]]
    # The line's fields, times in the saved zone; the first three sections add the app id.
    assert waiting[0] == f"- review {short(2)} {REPO} · 0 prompts · last 12-07 19:00 · 0% of output"
    assert waiting[1] == (f"- needs_user {short(1)} {REPO} PR #7 · 1 prompt · 11:00-12:30 · 6% of output · "
                          f"same PR as {short(3)} · messages from {short(4)} (2) · app {app(91)}")
    assert waiting[2] == (f"- needs_user {short(11)} {REPO} · 1 prompt · 11:00-12:00 · 6% of output · "
                          f"started by {short(4)}")
    assert section(text, "blocked")[1] == (f"- blocked {short(15)} {REPO} · 1 prompt · 09:00-09:10 · 0% of output · "
                                           f"started by {short(4)}")
    assert section(text, "working")[0] == (f"- working {short(4)} {REPO} · 1 prompt · 09:00-12:40 · 6% of output · "
                                           f"last activity 20 min ago · app {app(94)}")
    assert section(text, "carried over") == [f"- paused {short(8)} {REPO} · 0 prompts · last 12-06 10:00 · "
                                             "0% of output · idle 2 days"]
    assert not any(" · app " in line for line in section(text, "other threads of the day"))
    assert "live" not in text.lower()
    # Two threads on one pull request are linked both ways, in the data and on both lines.
    assert view["same_pr"][f"{REPO}#7"] == [thread(1), thread(3)]
    assert {"kind": "same_pr", "thread": thread(3), "pr": f"{REPO}#7"} in thread_links(view, thread(1))
    assert {"kind": "same_pr", "thread": thread(1), "pr": f"{REPO}#7"} in thread_links(view, thread(3))
    assert section(text, "blocked")[0].endswith(f"· same PR as {short(1)} · app {app(93)}")
    # A continued thread is only on its continuer's line, with the day's numbers added up.
    other = section(text, "other threads of the day")
    assert other[1] == (f"- stopped {short(13)} {REPO} · 3 prompts · 07:00-08:20 · 25% of output · "
                        f"continues {short(12)}")
    assert not any(line.split()[2] == short(12) for line in lines if line.startswith("- "))
    # A thread nobody prompted is listed only while it waits for the user or is blocked; a carried closed
    # thread is not shown.
    assert short(10) not in text and short(14) not in text
    assert view["counts"]["never_prompted"] == 1 and view["counts"]["ready_to_close"] == 1


def test_the_latest_continuer_shows_a_continued_thread_and_a_cycle_folds_nothing(tmp_path):
    state = enabled(tmp_path / "state")
    save_day(state, DAY, [
        record(1, "paused", first=at(DAY, 6), last=at(DAY, 7)),
        record(2, "paused", first=at(DAY, 7), last=at(DAY, 8), continues=1),
        record(3, "paused", first=at(DAY, 8), last=at(DAY, 9), continues=1),  # the later of the two
        record(4, "paused", first=at(DAY, 5), last=at(DAY, 5, 10), continues=5),
        record(5, "paused", first=at(DAY, 5), last=at(DAY, 5, 20), continues=4),
        record(6, "paused", first=at(DAY, 5), last=at(DAY, 5, 30), continues=6),
        record(7, "paused", first=at(DAY, 4, 30), last=at(DAY, 4, 40)),
        record(8, "paused", last=at(DAY - timedelta(days=1), 9), continues=7),  # carried, its thread active
        record(9, "needs_user", first=at(DAY, 4, 50), last=at(DAY, 4, 55)),
        record(16, "paused", last=at(DAY - timedelta(days=1), 8), continues=9),  # the same, its thread waiting
    ])
    view = build(DAY, NOON, state=state)
    assert view["shown_on"] == {thread(1): thread(3), thread(7): thread(8), thread(9): thread(16),
                                **{thread(n): thread(n) for n in (2, 3, 4, 5, 6, 8, 16)}}
    # The line takes the status of its most recently active thread, here the continued one.
    assert ids(section(render(view), "waiting for you")) == [["needs_user", short(16)]]
    other = section(render(view), "other threads of the day")
    assert ids(other) == [["paused", short(n)] for n in (3, 2, 6, 5, 4, 8)]
    assert other[-1] == f"- paused {short(8)} {REPO} · 1 prompt · 04:30-04:40 · 12% of output · continues {short(7)}"


def test_a_thread_is_shown_whole_with_its_links_in_both_directions(tmp_path):
    state = enabled(tmp_path / "state")
    _fixture_day(state)
    view = build(DAY, NOON, state=state)
    first = render_thread(view, short(1)).splitlines()
    assert first[0] == render(view).splitlines()[0] and "last scan" in first[0]  # how old the saved status is
    assert first[1] == f"thread {thread(1)} of 2026-12-08 · 2 links"
    assert [line.split(":")[0] for line in first[2:len(records.FIELDS) + 1]] == list(records.FIELDS[1:])
    assert f"prs: open {REPO} #7" in first and "messages_from: " + app(94) + ": 2" in first
    assert first[len(records.FIELDS) + 1:] == ["links:", f"- messages from {thread(4)}: 2",
                                               f"- same pull request {REPO}#7 as {thread(3)}"]
    assert f"- same pull request {REPO}#7 as {thread(1)}" in render_thread(view, thread(3)).splitlines()
    worker = render_thread(view, app(94)).splitlines()
    assert worker[worker.index("links:") + 1:] == [f"- messages to {thread(1)}: 2", f"- started {thread(10)}",
                                                   f"- started {thread(11)}", f"- started {thread(15)}"]
    continued = render_thread(view, sid(12)).splitlines()
    assert continued[1].startswith(f"thread {thread(12)} of 2026-12-08, shown on the line of {thread(13)} · ")
    assert continued[-1] == f"- continued by {thread(13)}"
    started = render_thread(view, sid(11)).splitlines()
    assert started[-1] == f"- started by {thread(4)}"
    outside = render_thread(view, sid(4)[:8], 1000)
    assert len(outside) <= 1000


def test_a_long_record_keeps_its_links_and_their_count_at_the_smallest_budget(tmp_path):
    state = enabled(tmp_path / "state")
    senders = {app(n): n for n in range(60, 72)}
    save_day(state, DAY, [record(1, "needs_user", first=at(DAY, 9), last=at(DAY, 10), prs=range(100, 130),
                                 messages_from=senders)]
             + [record(n, "paused", first=at(DAY, 6), last=at(DAY, 7), prs=[100 + n]) for n in range(2, 30)])
    text = render_thread(build(DAY, NOON, state=state), short(1), view_module.MIN_BUDGET)
    lines = text.splitlines()
    assert len(text) <= view_module.MIN_BUDGET and "last scan" in lines[0]
    assert lines[1] == f"thread {thread(1)} of 2026-12-08 · 40 links"
    assert f"prs: open {REPO} #100, open {REPO} #101, open {REPO} #102 +27 more" in lines
    assert any(line.startswith("messages_from: ") and line.endswith(" +9 more") for line in lines)
    assert "links:" in lines and lines[-1].startswith("- … ") and lines[-1].endswith(" more links")
    whole = render_thread(build(DAY, NOON, state=state), short(1), view_module.MAX_BUDGET).splitlines()
    assert "prs: " + ", ".join(f"open {REPO} #{n}" for n in range(100, 130)) in whole  # the budget holds them all


def test_a_record_too_long_for_three_items_keeps_one_of_each_list_and_its_links(tmp_path):
    """Across record sizes, including those whose shortened fields fit only without the links' header,
    the smallest view keeps the links' header and their count, and is never cut."""
    shortened = set()
    for model, failed, size in [(model, failed, size) for model, failed in (("x" * 38, True), ("m", False))
                                for size in range(1, 140)]:
        state = enabled(tmp_path / f"state-{model[0]}-{size}")
        long_repo = "github.com/" + "o" * 39 + "/" + "n" * size
        settings_module.update(state, lambda current: settings_module.with_repository(current, long_repo, present=True))
        heavy = record(1, "needs_user", first=at(DAY, 9), last=at(DAY, 10), app=app(91), started_by=2,
                       continues=3, messages_from={app(n): n for n in range(60, 67)})
        heavy = records.validate({**heavy, "workspace": {"class": "open", "repo": long_repo},
                                  "prs": [{"class": "open", "repo": long_repo, "number": n} for n in range(1, 9)],
                                  "models": [f"claude-{model}-{n}" for n in range(5)]})
        save_day(state, DAY, [heavy, record(2, "paused", first=at(DAY, 6), last=at(DAY, 7)),
                              record(3, "paused", first=at(DAY, 7), last=at(DAY, 8))])
        if failed:
            loop_module.record_status(state, NOON, 0.5, "PermissionError")  # a longer header
        text = render_thread(build(DAY, NOON, state=state), short(1), view_module.MIN_BUDGET)
        lines = text.splitlines()
        assert len(text) <= view_module.MIN_BUDGET and "links:" in lines, size
        assert lines[-1].endswith(" more links") or lines[-1].startswith("- "), size  # the count is never cut
        cut = lines[lines.index("links:") - 1].endswith("…")
        if cut or f"prs: open {long_repo} #1 +7 more" in lines:  # three items would not leave room for the links
            shortened.add(size)
            assert f"prs: open {long_repo} #1 +7 more" in lines, size  # cut only after one item was tried
    assert shortened  # the sweep reaches the one-item limit and the cut


def test_a_thread_last_prompted_yesterday_that_now_needs_the_user_is_waiting_also_at_the_smallest_budget(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    waiting = rows(sid(1), at=f"{yesterday}T09")
    waiting[5]["customTitle"] = "🔄 text"
    write(config, "-work-a", sid(1), waiting + [titled(sid(1), "🙋 text", f"{DAY}T05:00:00.000Z")])
    for n in range(2, 40):  # enough threads of the day that the smallest budget leaves most of them out
        lines = rows(sid(n), at=f"{DAY}T10")
        lines[5]["customTitle"] = "⏸️ text"
        write(config, f"-work-{n}", sid(n), lines)
    scan(state, 2, NOON, config_dirs=[config], git=lambda folder: None)
    view = build(None, NOON, state=state)
    carried = view["threads"][thread(1)]
    assert carried["first"] is None and carried["status"] == "needs_user"
    assert carried["last"].startswith(yesterday.isoformat())
    for budget in (view_module.MIN_BUDGET, view_module.DEFAULT_BUDGET):
        text = render(view, budget)
        assert len(text) <= budget
        assert ids(section(text, "waiting for you")) == [["needs_user", short(1)]]
    total, lost = titles(render(view, view_module.MIN_BUDGET))["other threads of the day"]
    assert total == 38 and lost > 30


def test_sixty_waiting_threads_list_the_twelve_most_recent_and_count_the_rest_by_age(tmp_path):
    state = enabled(tmp_path / "state")
    today = [record(n, "needs_user", first=at(DAY, 5, n), last=at(DAY, 6, n)) for n in range(1, 21)]
    ages = [1] * 10 + [2] * 5 + [3] * 5 + [4] * 5 + [5] * 5 + [6] * 5 + [7] * 5
    earlier = [record(100 + index, "review", last=at(DAY - timedelta(days=age), 10, index))
               for index, age in enumerate(ages)]
    save_day(state, DAY, today + earlier)
    view = build(DAY, NOON, state=state)
    assert [line["thread"] for line in view["sections"]["waiting"]] == [thread(n) for n in range(20, 8, -1)]
    assert view["counts"]["waiting_by_age"] == {"1 day": 8 + 10, "2 to 3 days": 5 + 5, "4 to 7 days": 20}
    text = render(view)
    assert titles(text)["waiting for you"] == (60, 0)
    listed = section(text, "waiting for you")
    assert [line.split()[2] for line in listed[:12]] == [short(n) for n in range(20, 8, -1)]
    assert listed[12:] == ["- … 48 more by age: 1 day 18, 2 to 3 days 10, 4 to 7 days 20"]


def test_over_budget_carried_other_working_blocked_and_waiting_lines_go_in_that_order(tmp_path):
    state = enabled(tmp_path / "state")
    saved = [record(base + n, status, first=at(DAY, 6 + n), last=at(DAY, 7 + n), prs=[base + n], app=app(base + n + 50))
             for base, status in ((0, "needs_user"), (10, "blocked"), (20, "working"), (30, "paused"))
             for n in range(1, 5)]
    saved += [record(40 + n, "paused", last=at(DAY - timedelta(days=n), 9)) for n in range(1, 5)]
    save_day(state, DAY, saved)
    view = build(DAY, NOON, state=state)
    whole = render(view, view_module.MAX_BUDGET)
    totals = {title: total for title, (total, lost) in titles(whole).items() if not lost}
    assert set(totals) == set(ORDER)
    drop = ("carried over", "other threads of the day", "working", "blocked", "waiting for you")
    for budget in range(len(whole), view_module.MIN_BUDGET - 1, -20):
        text = render(view, budget)
        assert len(text) <= budget
        lost = {title: missing for title, (_, missing) in titles(text).items()}
        for index, title in enumerate(drop):
            if lost[title]:
                assert all(lost[earlier] == totals[earlier] for earlier in drop[:index]), (budget, lost)
            kept = section(text, title)
            assert len(kept) == totals[title] - lost[title] and kept == section(whole, title)[:len(kept)]
    smallest = titles(render(view, view_module.MIN_BUDGET))
    assert smallest["carried over"] == (4, 4) and smallest["waiting for you"][1] < 4


def test_a_thread_is_named_by_its_id_its_app_id_or_a_unique_prefix_of_its_session_id(tmp_path):
    state = enabled(tmp_path / "state")
    one, two = "1a2b3c4d-0000-4000-8000-000000000001", "1a2b3c4d-0000-4000-8000-000000000002"
    save_day(state, DAY, [
        record(one, "needs_user", first=at(DAY, 9), last=at(DAY, 10), app=app(91)),
        record(two, "working", first=at(DAY, 9), last=at(DAY, 11)),
        record(3, "paused", first=at(DAY, 6), last=at(DAY, 7), app=app(93)),
        record(4, "working", first=at(DAY, 8), last=at(DAY, 9), app=app(93), continues=3),  # one desktop session
        record(5, None, first=at(DAY, 6), last=at(DAY, 6, 5), app=app(95)),
        record(6, None, first=at(DAY, 7), last=at(DAY, 7, 5), app=app(95)),  # two lines with one app id
        record(7, "paused", first=at(DAY, 8), last=at(DAY, 8, 5), messages_from={app(95): 2}),
    ])
    view = build(DAY, NOON, state=state)
    assert find(view, thread(one)) == find(view, one.upper()) == find(view, f" {one} ") == thread(one)
    assert find(view, app(91)) == thread(one)
    assert find(view, app(93)) == thread(4)  # the line that shows both threads of that app id
    assert find(view, short(3)) == thread(3)  # a thread a line folds can still be named
    for name, code in (("1a2b3c4d", "ambiguous_thread"), (one[:35], "ambiguous_thread"), (app(95), "ambiguous_thread"),
                       (one[:7], "unknown_thread"), (thread(77), "unknown_thread"), (app(77), "unknown_thread"),
                       ("claude:1a2b3c4d", "unknown_thread"), ("not a thread", "unknown_thread")):
        with pytest.raises(ViewError) as refused:
            find(view, name)
        assert refused.value.code == code, name
    assert view_module.answer(thread="1a2b3c4d", now=NOON, state=state) == {**fixed("ambiguous_thread"),
                                                                             "day": "2026-12-08"}
    assert render_thread(view, short(7)).splitlines()[-1] == (
        f"- messages from {app(95)}: 2 (several threads of this day have this app id)")


def test_the_view_says_how_old_the_last_scan_is_and_starts_no_scan(tmp_path, monkeypatch):
    state = enabled(tmp_path / "state")
    save_day(state, DAY, [record(1, "working", first=at(DAY, 9), last=at(DAY, 11))], scanned=at(DAY, 9, 30))
    loop_module.record_status(state, datetime(2026, 12, 8, 11, 58, tzinfo=timezone.utc), 2.0, "ClockAhead")

    def forbidden(*args, **kwargs):
        raise AssertionError("the view read a transcript or wrote a file")

    monkeypatch.setattr(transcripts.Reader, "read_days", forbidden)
    monkeypatch.setattr(store, "save", forbidden)
    monkeypatch.setattr(settings_module, "digest_key", forbidden)
    assert render(build(DAY, NOON, state=state)).splitlines()[0] == (
        "day 2026-12-08 (today) · UTC, the day starts at 04:00 · last scan 2 h 30 min ago · "
        "the service's last scan failed 2 min ago: ClockAhead")
    later = render(build(DAY, NOON + timedelta(days=2), state=state)).splitlines()[0]
    assert later.startswith("day 2026-12-08 · UTC") and "last scan 2 days ago" in later


def test_a_disabled_day_map_answers_with_the_command_that_enables_it_and_creates_nothing(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    installed(state)
    monkeypatch.setattr(view_module, "machine_zone_name", lambda: "Europe/Madrid")
    payload = view_module.answer(now=NOON, state=state)
    argv = [sys.executable, "-m", "src.daymap", "--state", str(state), "enable"]
    # Literal fields, so a field that command_fields adds by mistake fails here; a null command with its
    # note is expected only on a Windows host whose paths hold % or !, which cmd.exe expands.
    expected = {"status": "disabled", "message": view_module.DISABLED, "service": True,
                "timezone_required": False, "command": payload["command"], "argv": argv,
                "directory": str(runtime_root())}
    if payload["command"] is None:
        expected["command_note"] = view_module.NO_WINDOWS_COMMAND
    assert payload == expected
    if payload["command"] is None:
        assert os.name == "nt" and payload["command_note"] == view_module.NO_WINDOWS_COMMAND
    elif os.name == "nt":
        assert all(part in payload["command"] for part in argv)
    else:
        assert shlex.split(payload["command"]) == argv
    assert list(state.iterdir()) == [state / "service.json"]
    enabled(state)
    save_day(state, DAY, [record(1, "needs_user", first=at(DAY, 9), last=at(DAY, 10))])
    settings_module.update(state, lambda current: settings_module.replace_enabled(current, False))
    assert view_module.answer(now=NOON, state=state)["status"] == "disabled"  # a saved day stays unshown
    assert cli.main(argv[3:] + ["--timezone", "UTC"]) == 0
    assert view_module.answer(now=NOON, state=state)["status"] == "ok"


def test_the_day_and_the_budget_take_only_their_forms(tmp_path):
    state = enabled(tmp_path / "state")
    save_day(state, DAY, [record(n, "paused", first=at(DAY, 5), last=at(DAY, 6 + n // 60, n % 60))
                          for n in range(1, 121)])
    view = build(DAY, NOON, state=state)
    assert render(view, 10) == render(view, view_module.MIN_BUDGET) != render(view)
    assert render(view, 10 ** 6) == render(view, view_module.MAX_BUDGET)

    def answer(**arguments):
        return view_module.answer(now=NOON, state=state, **arguments)

    for day in ("2026-13-01", "20261208", "2026-12-8", "today", "2026-12-08T00:00", PLANT):
        assert answer(day=day) == fixed("invalid_day"), day
    for budget in ("4000", 4000.0, True, PLANT):
        assert answer(budget=budget) == fixed("invalid_budget"), budget
    assert answer(day="2026-12-01") == unsaved("2026-12-01",
                                               **view_module.command_fields(state, "backfill", "--days", "8"))
    assert answer(day="2026-12-01")["argv"][-3:] == ["backfill", "--days", "8"]
    assert "command" not in answer(day="2026-10-01") and "command" not in answer(day="2026-12-09")
    for day, days in (("2026-11-09", "30"), ("2026-12-07", "2")):  # backfill --days N saves N days, today included
        assert answer(day=day)["argv"][-1] == days
    assert "command" not in answer(day="2026-11-08")  # 31 days: more than backfill takes
    unsaved_today = view_module.answer(now=NOON + timedelta(days=1), state=state)
    assert unsaved_today["code"] == "not_saved" and unsaved_today["argv"][-3:] == ["backfill", "--days", "1"]
    assert answer()["day"] == answer(day=" ")["day"] == answer(day=" 2026-12-08 ")["day"] == "2026-12-08"
    assert len(answer(budget=10)["view"]) <= view_module.MIN_BUDGET < len(answer()["view"])
    assert view_module.DEFAULT_BUDGET < len(answer(budget=10 ** 6)["view"]) <= view_module.MAX_BUDGET
    settings_module.update(state, lambda current: replace(current, timezone="Mars/Olympus_Mons"))
    assert answer() == fixed("unknown_zone")


@pytest.mark.asyncio
async def test_the_tool_is_read_only_answers_once_encoded_and_takes_no_workspace():
    tool = {tool.name: tool for tool in await server.mcp.list_tools()}["day_view"]
    assert (tool.annotations.readOnlyHint, tool.annotations.openWorldHint) == (True, False)
    assert "day_view" in server.SINGLE_ENCODED_TOOLS and tool.outputSchema["type"] == "object"
    assert len(tool.description) < 1200 and "user's own activity" in tool.description
    assert set(tool.inputSchema["properties"]) == {"day", "thread", "budget"}
    content, structured = await server.mcp.call_tool("day_view", {})
    assert structured == json.loads(content[0].text) and structured["status"] == "disabled"
    assert set(MESSAGES) <= set(tool.description.replace(",", " ").replace(".", " ").split())


@pytest.mark.asyncio
async def test_errors_answer_a_code_and_its_fixed_message_without_the_exceptions_text(service_state_dir, monkeypatch,
                                                                                       caplog):
    caplog.set_level(logging.DEBUG)
    state = enabled(service_state_dir)
    today = settings_module.load(state).day_of(datetime.now(timezone.utc))
    save_day(state, today, [record(1, "needs_user", first=at(today, 9), last=at(today, 10))])
    logged = []
    monkeypatch.setattr(server, "debug_log", lambda *args, **kwargs: logged.append(args))

    def refused(*args, **kwargs):
        raise OSError(13, f"denied {PLANT}", f"/work/{PLANT}")

    def broken(*args, **kwargs):
        raise SettingsError(f"/work/{PLANT}/settings.json")

    def failing(*args, **kwargs):
        raise RuntimeError(f"/work/{PLANT}")

    assert json.loads(await server.day_view())["status"] == "ok"
    for target, name, function, expected in (
            (store, "load_days", refused, {**fixed("unreadable_day"), "day": today.isoformat()}),
            (settings_module, "load", broken, {**fixed("unreadable_settings"),
                                                **view_module.command_fields(state, "status")}),
            (view_module, "render", failing, fixed("internal"))):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, function)
            assert json.loads(await server.day_view()) == expected
    assert "day_view failed: RuntimeError" in caplog.text
    assert PLANT not in caplog.text + repr(logged)
    assert ("day_view", "error", {"status": "error", "code": "internal"}) in logged


def _files(state: Path) -> dict:
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else None
            for path in sorted(state.rglob("*"))}


@pytest.mark.asyncio
async def test_day_view_changes_no_file_and_its_result_holds_no_planted_text(service_state_dir, tmp_path, monkeypatch,
                                                                              capsys, caplog):
    caplog.set_level(logging.DEBUG)
    state, config = service_state_dir, tmp_path / "config"
    today = settings_module.Settings(timezone="UTC").day_of(datetime.now(timezone.utc))
    s = sid(30)
    lines = rows(s, at=f"{today}T09")
    lines[0].update(cwd=f"/work/{PLANT}", gitBranch=PLANT, slug=PLANT, message={"role": "user", "content": PLANT})
    lines[1]["attachment"]["prompt"] = PLANT
    lines[2]["message"]["content"].append({"type": "text", "text": PLANT})
    lines[4]["origin"].update(name=PLANT, body=PLANT)
    lines[5]["customTitle"] = "🙋 " + PLANT
    lines[6].update(prRepository=f"owner/{PLANT}", prUrl=f"https://github.com/owner/{PLANT}/pull/7")
    write(config, f"-work-{PLANT}", s, lines)
    (config / "projects" / f"-work-{PLANT}" / (sid(31) + ".jsonl")).mkdir()  # unreadable
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [config])
    monkeypatch.setattr("src.daymap.transcripts._git_origin", lambda folder: f"github.com/owner/{PLANT}")
    for argv in (["enable", "--timezone", "UTC"], ["scan"]):
        assert cli.main(["--state", str(state)] + argv) == 0
    loop_module.record_status(state, datetime.now(timezone.utc), 0.5, "PermissionError")
    capsys.readouterr()
    before = _files(state)
    logged = []
    monkeypatch.setattr(server, "debug_log", lambda *args, **kwargs: logged.append(args))
    results = [await server.day_view(**arguments) for arguments in (
        {}, {"budget": 1000}, {"thread": s[:8]}, {"thread": "claude:" + s},
        {"thread": "local_22222222-2222-4222-8222-222222222222"}, {"thread": PLANT}, {"day": PLANT},
        {"budget": PLANT}, {"day": "2000-01-01"})]
    assert _files(state) == before
    day = json.loads(results[0])
    assert day["status"] == "ok" and f"- needs_user {s[:8]} private:" in day["view"]
    assert "unreadable files: 1" in day["view"] and "PermissionError" in day["view"]
    assert json.loads(results[2])["view"].splitlines()[1].startswith(f"thread claude:{s} of {today}")
    assert [json.loads(result)["status"] for result in results] == ["ok"] * 5 + ["error"] * 4
    shown = capsys.readouterr()
    assert PLANT not in "".join(results) + repr(logged) + caplog.text + shown.out + shown.err


def test_a_day_before_the_last_enable_is_offered_no_backfill(tmp_path):
    """The days before the last ``enable`` were left unsaved on purpose: saving one needs the user's word."""
    state = enabled(tmp_path / "state")
    settings_module.update(state, lambda current: replace(current, enabled_on="2026-12-05"))
    save_day(state, DAY, [record(1, "needs_user", first=at(DAY, 9), last=at(DAY, 10))])
    before = view_module.answer(day="2026-12-04", now=NOON, state=state)
    assert before == unsaved("2026-12-04")
    on = view_module.answer(day="2026-12-05", now=NOON, state=state)
    assert on["code"] == "not_saved" and on["argv"][-3:] == ["backfill", "--days", "4"]


def test_the_header_gives_the_saved_start_after_a_change_of_zone_or_start_hour(tmp_path):
    """A saved day keeps the bounds it was saved with (docs/day-map.md, saved days): the header shows where
    its start lies in the zone now saved, not where the start hour would put it today."""
    state = enabled(tmp_path / "state")
    save_day(state, DAY, [record(1, "working", first=at(DAY, 9), last=at(DAY, 11))])
    assert render(build(DAY, NOON, state=state)).startswith(
        "day 2026-12-08 (today) · UTC, the day starts at 04:00 · last scan")
    settings_module.update(state, lambda current: settings_module.enable(current, "Europe/Madrid"))
    view = build(DAY, NOON, state=state)
    header = ("day 2026-12-08 (today) · Europe/Madrid, the day starts at 05:00 as saved, before a change of zone "
              "or start hour · last scan 5 min ago")
    assert render(view).splitlines()[0] == render_thread(view, short(1)).splitlines()[0] == header
    assert store.moment(view["header"]["start"]) == datetime(2026, 12, 8, 4, tzinfo=timezone.utc)
    rebounded = " as saved, before a change of zone or start hour · "
    settings_module.update(state, lambda current: replace(current, timezone="UTC", day_start_hour=6))
    assert render(build(DAY, NOON, state=state)).startswith("day 2026-12-08 (today) · UTC, the day starts at 04:00"
                                                            + rebounded)
    settings_module.update(state, lambda current: replace(current, timezone="America/New_York", day_start_hour=4))
    assert render(build(DAY, NOON, state=state)).startswith(
        "day 2026-12-08 (today) · America/New_York, the day starts at 12-07 23:00" + rebounded)


def test_the_answers_say_when_no_service_scans_the_state_and_when_enable_needs_a_zone(tmp_path, monkeypatch, capsys):
    """Without service.json nothing scans the state directory by itself, so neither answer promises it; on a
    machine with only a fixed offset (Windows) the disabled answer asks for --timezone, as enable does."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(tick, "local_zone", lambda: timezone(timedelta(hours=1)))
    assert view_module.machine_zone_name() is None
    payload = view_module.answer(now=NOON, state=state)
    assert payload["message"] == view_module.DISABLED_NO_SERVICE + view_module.NEEDS_ZONE
    assert (payload["service"], payload["timezone_required"]) == (False, True)
    assert "service saves" not in payload["message"] and "every five minutes" not in payload["message"]
    assert cli.main(payload["argv"][3:]) == 2 and "pass --timezone" in capsys.readouterr().err
    enabled(state)
    backfill = view_module.command_fields(state, "backfill", "--days", "2")
    assert view_module.answer(day="2026-12-07", now=NOON, state=state) == unsaved("2026-12-07", **backfill)
    installed(state)
    assert view_module.answer(day="2026-12-07", now=NOON, state=state) == unsaved("2026-12-07", service=True,
                                                                                  **backfill)
    settings_module.update(state, lambda current: settings_module.replace_enabled(current, False))
    monkeypatch.setattr(tick, "local_zone", lambda: ZoneInfo("Europe/Madrid"))
    payload = view_module.answer(now=NOON, state=state)
    assert (payload["message"], payload["service"], payload["timezone_required"]) == (view_module.DISABLED, True, False)


def test_threads_on_one_pull_request_are_kept_as_a_group_not_linked_pair_by_pair(tmp_path):
    """n threads on one pull request cost one group of n in the view, not n² links; a line still names three
    and counts the rest, and a thread's own view lists as many links as its budget holds."""
    state = enabled(tmp_path / "state")
    many = 400
    save_day(state, DAY, [record(n, "paused", first=at(DAY, 5), last=at(DAY, 5 + n // 60, n % 60), prs=[7])
                          for n in range(1, many + 1)] + [
        record(401, "paused", first=at(DAY, 5), last=at(DAY, 11, 50), prs=[7, 8]),
        record(402, "paused", first=at(DAY, 5), last=at(DAY, 11, 51), prs=[8, 8]),  # a pull request listed twice
        record(403, "paused", first=at(DAY, 5), last=at(DAY, 11, 52), prs=[8])])
    view = build(DAY, NOON, state=state)
    assert not any(link["kind"] == "same_pr" for links in view["links"].values() for link in links)
    assert view["same_pr"][f"{REPO}#7"] == sorted(thread(n) for n in range(1, many + 2))
    assert view["same_pr"][f"{REPO}#8"] == sorted([thread(401), thread(402), thread(403)])
    first = thread_links(view, thread(1))
    assert len(first) == many and {link["thread"] for link in first} == {thread(n) for n in range(2, many + 2)}
    assert [link["thread"] for link in thread_links(view, thread(403))] == sorted([thread(401), thread(402)])
    assert [link["thread"] for link in thread_links(view, thread(402))] == sorted([thread(401), thread(403)])
    # The line of a thread on two pull requests names the first three others and counts every other one once.
    line = next(line for line in view["sections"]["other"] if line["thread"] == thread(401))
    others = [head for head in view["pr_heads"][f"{REPO}#7"] if head != thread(401)][:3]
    names = ", ".join(head[len("claude:"):][:8] for head in others)
    assert f"· same PR as {names} +{many + 2 - 3} ·" in view_module._line_text(view, line, "other") + " ·"
    alone = next(line for line in view["sections"]["other"] if line["thread"] == thread(1))
    others = [head for head in view["pr_heads"][f"{REPO}#7"] if head != thread(1)][:3]
    names = ", ".join(head[len("claude:"):][:8] for head in others)
    assert f"· same PR as {names} +{many - 3} ·" in view_module._line_text(view, alone, "other") + " ·"
    for budget in range(view_module.MIN_BUDGET, view_module.MAX_BUDGET + 1, 7):
        text = render_thread(view, thread(1), budget)
        lines = text.splitlines()
        shown = lines[lines.index("links:") + 1:]
        more = int(shown[-1].split()[2])  # "- … N more links"
        assert len(text) <= budget and len(shown) - 1 + more == many
        # The links were counted right: the fields fit whole, never cut to make room for them.
        fields = lines[2:lines.index("links:")]
        assert [line.split(":")[0] for line in fields] == list(records.FIELDS[1:]) and "…" not in "".join(fields)
        # One more link would not fit: the view keeps as many as the budget holds.
        bigger = lines[:-1] + [view_module._link_text(view, first[len(shown) - 1]), f"- … {more - 1} more links"]
        assert len("\n".join(bigger)) > budget
    # At the exact length of a view the same view comes back, and one character less drops a link.
    for budget in (2000, 4000, 8000):
        text = render_thread(view, thread(1), budget)
        assert len(text) - 1 > view_module.MIN_BUDGET  # a smaller budget is taken as the minimum
        assert render_thread(view, thread(1), len(text)) == text
        shorter = render_thread(view, thread(1), len(text) - 1)
        links = text.count("\n- same pull request")
        assert len(shorter) < len(text) and shorter.count("\n- same pull request") == links - 1


def test_a_line_names_the_lines_that_share_its_pull_requests_once_with_a_continued_thread_folded(tmp_path):
    """A pull request of a continued thread belongs to its continuer's line, and a line on two pull
    requests names each other line once and counts it once."""
    state = enabled(tmp_path / "state")
    save_day(state, DAY, [
        record(1, "paused", first=at(DAY, 9), last=at(DAY, 9, 30), prs=[7]),
        record(2, "paused", first=at(DAY, 10), last=at(DAY, 11), prs=[9], continues=1),
        record(4, "paused", first=at(DAY, 8), last=at(DAY, 8, 30), prs=[5, 7]),
        record(5, "paused", first=at(DAY, 7), last=at(DAY, 7, 30), prs=[5, 7])])
    view = build(DAY, NOON, state=state)
    lines = {line["thread"]: line for line in view["sections"]["other"]}
    assert set(lines) == {thread(2), thread(4), thread(5)}  # thread 1 is on the line of thread 2

    def same(n):
        text = view_module._line_text(view, lines[thread(n)], "other")
        return next(part for part in text.split(" · ") if part.startswith("same PR as "))

    assert same(2) == f"same PR as {short(4)}, {short(5)}"
    assert same(4) == f"same PR as {short(5)}, {short(2)}"
    assert same(5) == f"same PR as {short(4)}, {short(2)}"
    assert [line["same_pr"]["count"] for line in (lines[thread(2)], lines[thread(4)], lines[thread(5)])] == [2, 2, 2]
    # A thread's own view names the threads, not the lines: the folded thread 1 shares #7 with 4 and 5.
    assert [(link["thread"], link["pr"]) for link in thread_links(view, thread(1))
            if link["kind"] == "same_pr"] == [(thread(4), f"{REPO}#7"), (thread(5), f"{REPO}#7")]


def test_a_repository_taken_off_the_open_list_is_shown_by_its_digest_before_the_days_are_rewritten(tmp_path,
                                                                                                    monkeypatch):
    """An ``open-repo remove`` interrupted after the open list changed leaves days that still name the
    repository: the view shows it as the next save writes it, reads the key without creating it, and
    without a key shows nothing of the day."""
    other = "github.com/owner/other"

    def elsewhere(n: int, last: str) -> dict:
        """A thread in ``other``, which stays on the open list, on its pull request #4 and on #9 of ``REPO``."""
        return records.validate({**record(n, "paused", first=at(DAY, 7), last=last),
                                 "workspace": {"class": "open", "repo": other},
                                 "prs": [{"class": "open", "repo": other, "number": 4},
                                         {"class": "open", "repo": REPO, "number": 9}]})

    def unlisted(state: Path) -> None:
        settings_module.update(state, lambda current: settings_module.with_repository(current, REPO, present=False))

    state = enabled(tmp_path / "state")
    settings_module.update(state, lambda current: settings_module.with_repository(current, other, present=True))
    key = settings_module.digest_key(state)
    saved = [record(1, "needs_user", first=at(DAY, 9), last=at(DAY, 10), prs=[7]),
             record(2, "paused", first=at(DAY, 8), last=at(DAY, 9), prs=[7]), elsewhere(3, at(DAY, 7, 30))]
    save_day(state, DAY, saved)
    unlisted(state)
    folder = settings_module.directory(state)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    view = build(DAY, NOON, state=state)
    text, one = render(view), render_thread(view, short(1))
    digest = records.digest(key, REPO)
    assert REPO not in text + one + json.dumps(view, default=str)
    assert f"- needs_user {short(1)} private:{digest[:4]} PR #7 ·" in text
    assert f"workspace: private {digest}" in one and f"prs: private {digest} #7" in one
    assert view["same_pr"] == {f"private:{digest}#7": [thread(1), thread(2)], f"{other}#4": [thread(3)],
                               f"private:{digest}#9": [thread(3)]}
    assert f"- paused {short(3)} {other} PR #4, private:{digest[:4]}#9 ·" in text  # the listed one keeps its name
    assert f"prs: open {other} #4, private {digest} #9" in render_thread(view, short(3))
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
    # Removing it again rewrites the days, and the view of the rewritten day is the same.
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert REPO not in (folder / "days" / f"{DAY.isoformat()}.json").read_text()
    assert render(build(DAY, NOON, state=state)) == text
    # Without the key such a day is not shown, and no key is created.
    save_day(state, DAY, saved)
    (folder / settings_module.KEY_FILE).unlink()
    payload = view_module.answer(now=NOON, state=state)
    assert payload == {**fixed("unreadable_day"), "message": view_module.UNLISTED_WITHOUT_KEY, "day": DAY.isoformat()}
    assert not (folder / settings_module.KEY_FILE).exists() and REPO not in json.dumps(payload)
    # A key file that is there but cannot be used is read as none, and left as it is.
    target = tmp_path / "a-key-elsewhere"
    target.write_text(key.hex() + "\n")
    for damage in ("bytes", "link"):
        path = folder / settings_module.KEY_FILE
        if damage == "bytes":
            path.write_text("not a key\n")
        else:
            try:
                path.symlink_to(target)
            except (OSError, NotImplementedError):  # no symbolic links for this user on Windows
                continue
        kept = os.readlink(path) if path.is_symlink() else path.read_bytes()
        assert view_module.answer(now=NOON, state=state) == payload, damage
        # The message's command refuses such a key, as the message says, and leaves the day as it was.
        assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 2, damage
        assert REPO in (folder / "days" / f"{DAY.isoformat()}.json").read_text()
        assert (os.readlink(path) if path.is_symlink() else path.read_bytes()) == kept, damage
        assert target.read_text() == key.hex() + "\n"
        path.unlink()
    # An empty key file counts as none: the day is not shown, and the message's command then creates a
    # new key instead of refusing, as the message says, so the digests saved before no longer match.
    path = folder / settings_module.KEY_FILE
    path.write_bytes(b"")
    assert view_module.answer(now=NOON, state=state) == payload and path.read_bytes() == b""
    assert "An empty file (zero bytes) counts as none" in view_module.UNLISTED_WITHOUT_KEY
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert REPO not in (folder / "days" / f"{DAY.isoformat()}.json").read_text()
    assert settings_module.digest_key(state) != key
    path.unlink()
    save_day(state, DAY, saved)
    # A key that cannot be read for another reason is read as none as well.
    reader = settings_module._read_bytes

    def denied(path: Path):
        if path.name == settings_module.KEY_FILE:
            raise PermissionError(13, "denied")
        return reader(path)

    (folder / settings_module.KEY_FILE).write_text(key.hex() + "\n")
    with monkeypatch.context() as patch:
        patch.setattr(settings_module, "_read_bytes", denied)
        assert view_module.answer(now=NOON, state=state) == payload
    # A day whose places are all on the open list needs no key.
    settings_module.update(state, lambda current: settings_module.with_repository(current, REPO, present=True))
    assert view_module.answer(now=NOON, state=state)["status"] == "ok"
    # A day that names the repository only in a pull request is shown by its digest as well.
    alone = enabled(tmp_path / "pull-request-only")
    settings_module.update(alone, lambda current: settings_module.with_repository(current, other, present=True))
    hidden = records.digest(settings_module.digest_key(alone), REPO)
    save_day(alone, DAY, [elsewhere(3, at(DAY, 7, 30))])
    unlisted(alone)
    text = render(build(DAY, NOON, state=alone))
    assert REPO not in text and f"- paused {short(3)} {other} PR #4, private:{hidden[:4]}#9 ·" in text
    # And one that names it only as a thread's workspace, with no pull request.
    worked = enabled(tmp_path / "workspace-only")
    hidden = records.digest(settings_module.digest_key(worked), REPO)
    save_day(worked, DAY, [record(4, "paused", first=at(DAY, 7), last=at(DAY, 8))])
    unlisted(worked)
    view = build(DAY, NOON, state=worked)
    text = render(view)
    assert REPO not in text + render_thread(view, short(4)) + json.dumps(view, default=str)
    assert f"- paused {short(4)} private:{hidden[:4]} · 1 prompt ·" in text


def test_continued_threads_are_placed_as_a_walk_from_each_thread_places_them_in_any_order():
    """``_shown_on`` places every thread as a full walk from each thread does, on chains, forks, cycles and
    a thread that continues itself, whatever the order the day lists its threads in; the test pins the
    placement, not the time its early stop saves."""

    def walked(threads: dict) -> dict:
        continuer = {}
        for name in sorted(threads, key=lambda t: (view_module._activity(threads[t]), t)):
            if threads[name]["continues"] in threads:
                continuer[threads[name]["continues"]] = name
        shown = {}
        for name in threads:
            current = name
            while current in continuer and continuer[current] != name:
                current = continuer[current]
            shown[name] = name if current in continuer else current
        return shown

    rng = random.Random(918)
    for size in (1, 2, 3, 5, 8, 30, 200):
        for _ in range(40):
            names = [f"claude:{n:08d}" for n in range(size)]
            threads = {name: {"continues": rng.choice(names + [None, "claude:elsewhere"]),
                              "last": at(DAY, rng.randrange(24)), "status_at": None} for name in names}
            for order in range(3):
                listed = dict(rng.sample(list(threads.items()), size) if order else threads.items())
                assert view_module._shown_on(listed) == walked(threads), (size, order)
    chain = {f"claude:{n:08d}": {"continues": f"claude:{n - 1:08d}" if n else None, "last": at(DAY, 9),
                                 "status_at": None} for n in range(5000)}
    assert set(view_module._shown_on(chain).values()) == {"claude:00004999"}


def test_the_windows_command_quotes_cmd_operators_as_list2cmdline_quotes_a_space(tmp_path, monkeypatch):
    """``cmd.exe`` reads ``& | < > ^ ( )`` and, in a command's name, ``, ; =`` outside double quotes, which
    ``list2cmdline`` adds only for a space or a tab: an argument holding one is quoted the same way, and
    ``argv`` stays as it is."""
    assert view_module.windows_command(["C:\\py\\python.exe", "-m", "src.daymap", "--state", "C:\\day&map", "enable"]) \
        == 'C:\\py\\python.exe -m src.daymap --state "C:\\day&map" enable'
    for operator in "&|<>^(),;=":
        assert view_module.windows_command([f"C:\\a{operator}b"]) == f'"C:\\a{operator}b"'
    tricky = ["a b", "a b\\", "a b\\\\", 'a "b"', 'a \\"b', "a\\ b", "a b\\c\\", "\\\\host\\share dir\\"]
    for arg in tricky:  # with a space list2cmdline quotes it, and the operators are quoted the same way
        assert view_module._quoted(arg) == subprocess.list2cmdline([arg])
        assert view_module._quoted(arg.replace(" ", "&")) == subprocess.list2cmdline([arg]).replace(" ", "&")
    assert view_module.windows_command(["plain", "C:\\no operators\\"]) == subprocess.list2cmdline(
        ["plain", "C:\\no operators\\"])
    state = Path("C:\\day&map")  # no space, for which list2cmdline would quote it anyway; never created
    # Fixed paths, so a host whose interpreter or source tree holds % or ! still gets a line here.
    monkeypatch.setattr(view_module.sys, "executable", "C:\\py\\python.exe")
    monkeypatch.setattr("src.runtime_paths.runtime_root", lambda: Path("C:\\agents"))
    monkeypatch.setattr(view_module, "os", SimpleNamespace(name="nt"))
    fields = view_module.command_fields(state, "enable")
    assert fields["argv"] == ["C:\\py\\python.exe", "-m", "src.daymap", "--state", str(state), "enable"]
    assert fields["command"] == view_module.windows_command(fields["argv"])
    assert f'--state "{state}" enable' in fields["command"] and "command_note" not in fields


def test_no_windows_command_is_given_for_an_argument_cmd_would_expand(tmp_path, monkeypatch):
    """``cmd.exe`` expands ``%NAME%``, and ``!NAME!`` with delayed expansion on, even between double quotes,
    so a line holding either could name another directory than ``argv``: on Windows ``command`` is then
    null, ``command_note`` says to run ``argv``, and ``argv`` stays exact. ``sh`` keeps both characters."""
    for arg in ("C:\\day%TEMP%&map", "C:\\%DAYMAP_TEST%\\state", "C:\\a!b!c", "C:\\50%", "C:\\wow!"):
        assert view_module.windows_command(["C:\\py\\python.exe", "--state", arg, "enable"]) is None, arg
    assert view_module.windows_command(["C:\\py%x%\\python.exe", "enable"]) is None  # the interpreter too
    monkeypatch.setattr(view_module, "os", SimpleNamespace(name="nt"))
    for name in ("day%TEMP%map", "day!x!map"):
        state = tmp_path / name
        fields = view_module.command_fields(state, "enable")
        assert fields["command"] is None and fields["command_note"] == view_module.NO_WINDOWS_COMMAND
        assert fields["argv"] == [sys.executable, "-m", "src.daymap", "--state", str(state), "enable"]
        answer = view_module.disabled(state)
        assert answer["command"] is None and answer["command_note"] == view_module.NO_WINDOWS_COMMAND
        assert answer["argv"] == fields["argv"]
    # The directory too: a client changes into it with cmd.exe, which would expand it as well.
    monkeypatch.setattr(view_module.sys, "executable", "C:\\py\\python.exe")
    plain = Path("C:\\day")
    for directory, given in (("C:\\agents", True), ("C:\\100%TEMP%\\agents", False), ("C:\\dev!\\agents", False)):
        monkeypatch.setattr("src.runtime_paths.runtime_root", lambda: Path(directory))
        fields = view_module.command_fields(plain, "enable")
        assert fields["directory"] == str(Path(directory)), directory
        assert (fields["command"] is not None) is given and ("command_note" not in fields) is given, directory
        assert fields["argv"] == ["C:\\py\\python.exe", "-m", "src.daymap", "--state", str(plain), "enable"]
    monkeypatch.setattr(view_module, "os", SimpleNamespace(name="posix"))
    state = tmp_path / "day%TEMP%!x!map"
    fields = view_module.command_fields(state, "enable")
    assert fields["command"] == shlex.join(fields["argv"]) and "command_note" not in fields
    assert shlex.split(fields["command"]) == fields["argv"]

"""The day map's saved days: scan, merge, carry, retention, coverage and the commands (#916)."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path

import pytest

from src.daymap import __main__ as cli, records, settings as settings_module, store
from src.daymap.scan import coverage, scan
from src.daymap.settings import SettingsError
from src.daymap.transcripts import Reader, Result
from tests.test_daymap_transcripts import PLANT, rows, sid, write

DAY = date(2026, 12, 8)
REPO = "github.com/owner/name"


def noon(day: date, hour: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)


def enabled(state: Path, *repos: str, zone: str = "UTC") -> Path:
    settings_module.update(state, lambda s: settings_module.enable(s, zone))
    for repo in repos:
        settings_module.update(state, lambda s, r=repo: settings_module.with_repository(s, r, present=True))
    return state


def run(state: Path, config: Path, day: date = DAY, days: int = 1, git=lambda folder: None, hour: int = 12):
    """The saved files of a scan, oldest first; the last one is ``day``'s."""
    return scan(state, days, noon(day, hour), config_dirs=[config], git=git)


def saved(state: Path) -> dict:
    folder = state / "daymap" / "days"
    return {path.name: json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.iterdir())}


def titled(session_id: str, title: str, at: str) -> dict:
    return {"type": "custom-title", "sessionId": session_id, "customTitle": title, "timestamp": at}


def active(day: date, n: int = 1) -> dict:
    """The record of thread ``n`` active on ``day``, as a reader's ``Result`` holds it."""
    return {"thread": "claude:" + sid(n), "app": None, "entry": "cli", "prompted": True, "status": "working",
            "status_at": None, "workspace": None, "prs": [], "started_by": None, "continues": None,
            "first": f"{day}T09:00:00Z", "last": f"{day}T10:00:00Z", "prompts": 1, "responses": 1,
            "out_tokens": 5, "models": [], "messages_from": {}}


def test_saved_day_round_trips(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    path = write(config, "-work-demo", sid(1), rows(sid(1)))
    modified = noon(DAY).timestamp()
    os.utime(path, (modified, modified))  # #950: inside the day scanned, whatever the clock says
    first = run(state, config)
    assert [r["thread"] for r in first[0]["records"]] == ["claude:" + sid(1)]
    path.unlink()
    second = run(state, config, hour=13)
    assert second[0]["records"] == first[0]["records"]
    assert store.load_days(state, [DAY])[DAY] == second[0]
    assert set(second[0]) == set(store.DAY_FIELDS) and second[0]["schema"] == store.SCHEMA


def _three_days(config: Path) -> None:
    """Threads on the two days before ``DAY`` and on it, one whose title changes after the day changed."""
    before, yesterday = DAY - timedelta(days=2), DAY - timedelta(days=1)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{before}T09"))
    write(config, "-work-b", sid(2), rows(sid(2), at=f"{before}T10") + rows(sid(2), at=f"{DAY}T10", uuid_prefix="b2b2b2b2"))
    waiting = rows(sid(3), at=f"{yesterday}T09")
    waiting[5]["customTitle"] = "🔄 text"
    write(config, "-work-c", sid(3), waiting + [titled(sid(3), "🙋 text", f"{DAY}T05:00:00.000Z")])
    headless = [{"type": "assistant", "sessionId": sid(4), "uuid": "d4d4d4d4-0000-4000-8000-000000000001",
                 "timestamp": f"{yesterday}T11:00:00.000Z", "entrypoint": "sdk-py",
                 "message": {"id": "m4", "model": "claude-haiku-5-5", "usage": {"output_tokens": 9}}}]
    write(config, "-work-d", sid(4), headless)


def test_one_scan_from_three_days_ago_equals_three_daily_scans(tmp_path):
    config = tmp_path / "config"
    _three_days(config)
    git = lambda folder: REPO  # noqa: E731 - every place open, so no key-dependent digest
    daily, once = enabled(tmp_path / "daily", REPO), enabled(tmp_path / "once", REPO)
    for offset in (2, 1, 0):
        run(daily, config, DAY - timedelta(days=offset), git=git)
    run(once, config, DAY, days=3, git=git)
    strip = lambda files: {name: {k: v for k, v in value.items() if k != "scanned"} for name, value in files.items()}  # noqa: E731
    assert strip(saved(daily)) == strip(saved(once))
    assert len(saved(once)) == 3
    assert saved(once)[f"{DAY - timedelta(days=1)}.json"]["headless"] == {"sessions": 1, "out_tokens": 9}


def test_a_thread_waiting_since_last_night_is_carried_with_its_current_status(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    _three_days(config)
    run(state, config, DAY - timedelta(days=1))
    yesterday = {r["thread"]: r for r in saved(state)[f"{DAY - timedelta(days=1)}.json"]["records"]}
    assert yesterday["claude:" + sid(3)]["status"] == "working"
    today = {r["thread"]: r for r in run(state, config)[-1]["records"]}
    carried = today["claude:" + sid(3)]
    assert carried["status"] == "needs_user" and carried["status_at"] == f"{DAY}T05:00:00Z"
    assert carried["first"] is None and carried["prompts"] == carried["out_tokens"] == 0
    assert carried["last"] == yesterday["claude:" + sid(3)]["last"]


def test_carry_skips_closed_and_week_old_threads(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    old_day, last_day = DAY - timedelta(days=9), DAY - timedelta(days=1)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{old_day}T09"))
    closed = rows(sid(2), at=f"{last_day}T09")
    closed[5]["customTitle"] = "✅ text"
    write(config, "-work-b", sid(2), closed)
    write(config, "-work-c", sid(3), rows(sid(3), at=f"{last_day}T09"))
    run(state, config, old_day)
    run(state, config, last_day)
    assert [r["thread"] for r in saved(state)[f"{last_day}.json"]["records"]] == [
        "claude:" + sid(2), "claude:" + sid(3)]  # the week-old thread is not carried into a day 8 days on
    assert [r["thread"] for r in run(state, config)[-1]["records"]] == ["claude:" + sid(3)]


def test_open_repo_remove_leaves_the_name_in_no_file_and_the_next_scan_saves(tmp_path, capsys):
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    assert run(state, config, git=lambda folder: REPO)[0]["records"][0]["workspace"] == {"class": "open", "repo": REPO}
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert "rewritten: 1" in capsys.readouterr().out
    after = run(state, config, git=lambda folder: REPO, hour=13)[0]
    assert after["records"][0]["workspace"]["class"] == "private"
    for path in (state / "daymap").rglob("*"):
        if path.is_file():
            assert "owner/name" not in path.read_text(encoding="utf-8", errors="replace").lower()


def test_an_open_workspace_stays_open_when_its_folder_cannot_be_read(tmp_path):
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    assert run(state, config, hour=13)[0]["records"][0]["workspace"] == {"class": "open", "repo": REPO}


def test_a_saved_day_keeps_its_bounds_and_old_days_are_pruned(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    old = DAY - timedelta(days=store.RETENTION_DAYS + 1)
    run(state, config, old)
    first = run(state, config)[-1]
    assert f"{old}.json" not in saved(state)
    settings_module.update(state, lambda s: settings_module.enable(s, "Europe/Madrid"))
    again = scan(state, 1, noon(DAY, 13), config_dirs=[config])[-1]
    assert (again["start"], again["end"]) == (first["start"], first["end"]) == (f"{DAY}T04:00:00Z", f"{DAY + timedelta(days=1)}T04:00:00Z")


def test_scan_refuses_while_disabled_and_an_invalid_day_file(tmp_path):
    state, config = tmp_path / "state", tmp_path / "config"
    config.mkdir()
    with pytest.raises(SettingsError):
        run(state, config)
    enabled(state)
    run(state, config)
    path = state / "daymap" / "days" / f"{DAY}.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**value, "note": PLANT}), encoding="utf-8")
    with pytest.raises(SettingsError) as refused:
        run(state, config)
    assert PLANT not in str(refused.value) and str(DAY) in str(refused.value)


def test_coverage_reports_a_thread_the_store_lacks(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config)
    write(config, "-work-b", sid(2), rows(sid(2)))
    report = coverage(state, 1, noon(DAY), config_dirs=[config])
    assert report["days"] == [{"day": str(DAY), "saved": True, "prompted": 2, "stored": 1,
                               "missing": ["claude:" + sid(2)]}]
    assert report["waiting"]["transcripts"] == 2 and report["waiting"]["missing"] == ["claude:" + sid(2)]


def test_coverage_takes_a_days_bounds_and_records_from_one_read(tmp_path, monkeypatch):
    """#950: a scan with Madrid's bounds that saves the day just after coverage read the saved days is not
    compared with a prompt counted by the UTC bounds of that read: the day counts as not saved."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    morning = DAY + timedelta(days=1)
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{morning}T03"))  # in the UTC day, after Madrid's
    modified = noon(morning, 3).timestamp() + 600
    os.utime(path, (modified, modified))
    now = noon(morning, 3) + timedelta(minutes=30)  # still DAY, which starts at 04:00 in UTC
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    real_load = store.load_days
    pending = [True]

    def load_days(state_dir, days):
        loaded = real_load(state_dir, days)
        if pending:
            pending.clear()
            madrid = settings_module.Settings(timezone="Europe/Madrid").bounds(DAY)
            store.save(state_dir, [Result(DAY, [], counted)], [(DAY, *madrid)], now, b"k" * 32)
        return loaded

    monkeypatch.setattr(store, "load_days", load_days)
    report = coverage(state, 1, now, config_dirs=[config])
    assert report["days"] == [{"day": str(DAY), "saved": False, "prompted": 1, "stored": 0,
                               "missing": ["claude:" + sid(1)]}]
    monkeypatch.setattr(store, "load_days", real_load)
    report = coverage(state, 1, now, config_dirs=[config])  # the saved bounds end before the prompt
    assert report["days"] == [{"day": str(DAY), "saved": True, "prompted": 0, "stored": 0, "missing": []}]


def test_privacy_no_planted_text_is_saved_under_the_state_directory(tmp_path, monkeypatch, capsys):
    today = settings_module.Settings(timezone="UTC").day_of(datetime.now(timezone.utc))
    s = sid(30)
    lines = rows(s, at=f"{today}T09")
    lines[0].update(cwd=f"/work/{PLANT}", gitBranch=PLANT, slug=PLANT, message={"role": "user", "content": PLANT})
    lines[1]["attachment"]["prompt"] = PLANT
    lines[2]["message"]["content"].append({"type": "text", "text": PLANT})
    lines[4]["origin"].update(name=PLANT, body=PLANT)
    lines[5]["customTitle"] = "🙋 " + PLANT
    lines[6].update(prRepository=f"owner/{PLANT}", prUrl=f"https://github.com/owner/{PLANT}/pull/7")
    config, state = tmp_path / "config", tmp_path / "state"
    os.utime(write(config, f"-work-{PLANT}", s, lines))  # modified now: the commands scan the current day
    (config / "projects" / f"-work-{PLANT}" / (sid(31) + ".jsonl")).mkdir()  # unreadable
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [config])
    monkeypatch.setattr("src.daymap.transcripts._git_origin", lambda folder: f"github.com/owner/{PLANT}")
    shown = ""
    for argv in (["enable", "--timezone", "UTC"], ["scan"], ["backfill", "--days", "2"], ["coverage", "--json"],
                 ["coverage", "--days", "2"], ["open-repo", "add", f"github.com/owner/{PLANT}"], ["scan"],
                 ["open-repo", "remove", f"github.com/owner/{PLANT}"], ["scan"]):
        assert cli.main(["--state", str(state)] + argv) == 0
        output = capsys.readouterr()
        if argv[0] != "open-repo":  # it repeats the name the user typed
            shown += output.out + output.err
    assert PLANT not in shown
    files = [path for path in state.rglob("*") if path.is_file()]
    assert any(path.parent.name == "days" for path in files)
    for path in files:
        assert PLANT not in path.read_text(encoding="utf-8", errors="replace")
    day = saved(state)[f"{today}.json"]
    assert day["unreadable"] == 1 and day["records"][0]["status"] == "needs_user"


def test_the_previous_day_is_read_again_when_its_last_scan_ended_before_it(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    lines = rows(sid(1), at=f"{yesterday}T09")
    lines[5]["customTitle"] = "🔄 text"
    path = write(config, "-work-a", sid(1), lines)
    assert run(state, config, yesterday, hour=10)[-1]["records"][0]["status"] == "working"
    write(config, "-work-a", sid(1), [titled(sid(1), "🙋 text", f"{yesterday}T23:30:00.000Z")])
    late = noon(yesterday, 23).timestamp() + 1800
    os.utime(path, (late, late))  # modified before today's start: only the re-read lists it
    files = run(state, config)
    assert [f["day"] for f in files] == [str(yesterday), str(DAY)]
    assert files[0]["records"][0]["status"] == files[1]["records"][0]["status"] == "needs_user"
    assert files[0]["scanned"] == f"{DAY}T12:00:00Z"


def test_a_cleared_title_clears_a_carried_status(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    path = write(config, "-work-a", sid(1),
                 rows(sid(1), at=f"{yesterday}T09") + [titled(sid(1), "text", f"{DAY}T05:00:00.000Z")])
    run(state, config, yesterday)
    carried = run(state, config)[-1]["records"][0]
    assert carried["first"] is None and carried["status"] is None and carried["status_at"] is None
    path.unlink()  # #950: the cleared status stays once no scan reads the title again
    assert run(state, config, hour=13)[-1]["records"][0]["status"] is None


def test_an_overlapping_older_scan_never_replaces_a_newer_one(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    newer = run(state, config, hour=13)[-1]
    record = newer["records"][0]
    other = {**record, "thread": "claude:" + sid(2)}
    older = Result(DAY, [{**record, "prompts": 99}, other], {"headless": {"threads": 5, "out_tokens": 5},
                                                             "scheduled": {"threads": 0, "out_tokens": 0}})
    spans = [(DAY, *store.bounds(newer))]
    after = store.save(state, [older], spans, noon(DAY), b"k" * 32)[-1]
    assert after["records"] == [record, other] or after["records"] == [other, record]
    assert {r["thread"]: r for r in after["records"]}["claude:" + sid(1)] == record
    assert (after["scanned"], after["headless"]) == (newer["scanned"], newer["headless"])
    carried = {**record, "thread": "claude:" + sid(3), "first": None, "prompts": 0, "responses": 0,
               "out_tokens": 0, "models": [], "messages_from": {}, "status": "needs_user"}
    store.save(state, [Result(DAY, [carried], older.counted)], spans, noon(DAY, 14), b"k" * 32)
    stale = Result(DAY, [], older.counted, statuses={carried["thread"]: ("working", f"{DAY}T10:00:00Z")})
    kept = store.save(state, [stale], spans, noon(DAY), b"k" * 32)[-1]
    assert {r["thread"]: r for r in kept["records"]}[carried["thread"]]["status"] == "needs_user"


def test_unreadable_counts_only_for_days_a_daily_scan_would_list_it(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    broken = config / "projects" / "-work-a" / (sid(1) + ".jsonl")
    broken.mkdir(parents=True)
    old = noon(DAY - timedelta(days=2), 10).timestamp()
    os.utime(broken, (old, old))
    assert [f["unreadable"] for f in run(state, config, days=3)] == [1, 0, 0]


def test_linked_or_oversized_saved_days_are_refused(tmp_path, monkeypatch):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    run(state, config)
    days = state / "daymap" / "days"
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / f"{DAY}.json"
    target.write_bytes((days / f"{DAY}.json").read_bytes())
    (days / f"{DAY}.json").unlink()
    try:
        (days / f"{DAY}.json").symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available")
    before = target.read_bytes()
    with pytest.raises(SettingsError):
        run(state, config)
    assert target.read_bytes() == before
    (days / f"{DAY}.json").unlink()
    days.rmdir()
    days.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SettingsError):
        run(state, config)
    assert target.read_bytes() == before and sorted(p.name for p in outside.iterdir()) == [f"{DAY}.json"]
    days.unlink()
    run(state, config)
    monkeypatch.setattr(store, "MAX_DAY_BYTES", 100)
    with pytest.raises(SettingsError) as refused:
        run(state, config)
    assert str(DAY) in str(refused.value) and "too large" in str(refused.value)
    fresh = enabled(tmp_path / "fresh")
    write(config, "-work-a", sid(1), rows(sid(1)))
    left = run(fresh, config)  # one too large to read back is not written, and later days are still saved
    assert left == [] and left.refused == [DAY] and not list((fresh / "daymap" / "days").iterdir())


def test_open_repo_remove_rewrites_every_readable_day_and_names_the_others(tmp_path, capsys):
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    earlier = DAY - timedelta(days=1)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{earlier}T09") + rows(sid(1), at=f"{DAY}T09", uuid_prefix="c1c1c1c1"))
    run(state, config, earlier, git=lambda folder: REPO)
    run(state, config, git=lambda folder: REPO)
    broken = state / "daymap" / "days" / f"{earlier}.json"
    broken.write_text(json.dumps({**json.loads(broken.read_text(encoding="utf-8")), "schema": 2}), encoding="utf-8")
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 1
    output = capsys.readouterr()
    assert "rewritten: 1" in output.out and str(earlier) in output.err
    assert "owner/name" not in (state / "daymap" / "days" / f"{DAY}.json").read_text(encoding="utf-8")


def test_open_repo_remove_again_finishes_an_interrupted_removal(tmp_path, capsys):
    """A removal killed after the list changed leaves days that name the repository: the same command again
    rewrites them although the name is no longer listed, and once no day names it the command is an error."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    settings_module.update(state, lambda s: settings_module.with_repository(s, REPO, present=False))
    path = state / "daymap" / "days" / f"{DAY}.json"
    assert "owner/name" in path.read_text(encoding="utf-8")
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert capsys.readouterr().out == f"not on the open list: {REPO}; saved days rewritten: 1\n"
    written = path.read_bytes()
    assert b"owner/name" not in written
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 2
    output = capsys.readouterr()
    assert output.out == "" and "nothing was removed" in output.err and "state directory" not in output.err
    assert path.read_bytes() == written


def test_open_repo_remove_names_a_linked_or_other_entry_with_a_days_name(tmp_path, capsys):
    """A link or a directory under a saved day's name may still name the repository: remove names it."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    earlier, before = DAY - timedelta(days=1), DAY - timedelta(days=2)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{earlier}T09") + rows(sid(1), at=f"{DAY}T09", uuid_prefix="c1c1c1c1"))
    run(state, config, earlier, git=lambda folder: REPO)
    run(state, config, git=lambda folder: REPO)
    days = state / "daymap" / "days"
    named = [before, DAY + timedelta(days=1)]
    for day in named:
        (days / f"{day}.json").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / f"{earlier}.json"
    target.write_bytes((days / f"{earlier}.json").read_bytes())
    (days / f"{earlier}.json").unlink()
    try:
        (days / f"{earlier}.json").symlink_to(target)
        named.append(earlier)
    except OSError:
        pass  # without symlinks the directories are still checked
    linked = target.read_bytes()
    assert b"owner/name" in linked
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 1
    output = capsys.readouterr()
    assert "rewritten: 1" in output.out and all(str(day) in output.err for day in named)
    assert target.read_bytes() == linked and (days / f"{before}.json").is_dir()
    assert "owner/name" not in (days / f"{DAY}.json").read_text(encoding="utf-8")
    assert store.newest(state)["day"] == str(DAY)  # the other readers still skip such an entry


@pytest.mark.parametrize("suffix", [".JSON", ".jſon"])
def test_a_day_named_with_other_case_is_listed_where_the_days_own_name_opens_it(tmp_path, capsys, suffix):
    """#950: a case-insensitive volume opens ``2026-12-08.JSON`` by the day's own name, and ``.jſon``
    too, whose long s folds to s: the listing agrees with that read, so ``open-repo remove`` rewrites
    such a file and refuses a directory under such a name. A volume that tells them apart reads neither."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    earlier = DAY - timedelta(days=1)
    path = write(config, "-work-a", sid(1), rows(sid(1)))
    modified = noon(DAY).timestamp()
    os.utime(path, (modified, modified))
    run(state, config, git=lambda folder: REPO)
    days = state / "daymap" / "days"
    variant = days / f"{DAY}{suffix}"
    (days / f"{DAY}.json").rename(variant)
    (days / f"{earlier}{suffix}").mkdir()
    opened = store.load_days(state, [DAY]).get(DAY)  # the read by the day's own name
    assert store.newest(state) == opened
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == (1 if opened else 0)
    output = capsys.readouterr()
    assert f"rewritten: {1 if opened else 0}" in output.out and (str(earlier) in output.err) == bool(opened)
    assert ("owner/name" in variant.read_text(encoding="utf-8")) == (opened is None)


def test_open_repo_remove_passes_over_a_day_deleted_after_the_listing(tmp_path, monkeypatch, capsys):
    """#950: a day file another program deletes after the listing names nothing any more; the later
    days are still rewritten and the temporary files still swept."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    earlier = DAY - timedelta(days=1)
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{earlier}T09") + rows(sid(1), at=f"{DAY}T09", uuid_prefix="c1c1c1c1"))
    modified = noon(DAY).timestamp()
    os.utime(path, (modified, modified))
    run(state, config, earlier, git=lambda folder: REPO)
    run(state, config, git=lambda folder: REPO)
    days = state / "daymap" / "days"
    leftover = days / f".{DAY}.jsonab12cd"
    leftover.write_text(REPO, encoding="utf-8")
    real_named = store._named

    def named(folder):
        listed = real_named(folder)
        (folder / f"{earlier}.json").unlink(missing_ok=True)
        return listed

    monkeypatch.setattr(store, "_named", named)
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert "rewritten: 1" in capsys.readouterr().out
    assert "owner/name" not in (days / f"{DAY}.json").read_text(encoding="utf-8")
    assert sorted(p.name for p in days.iterdir()) == [f"{DAY}.json"]


def test_a_scan_still_reading_when_the_day_map_is_disabled_saves_nothing(tmp_path, monkeypatch):
    """``disable`` returns just before the save takes the lock: the setting is read under it."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config)
    before = saved(state)
    write(config, "-work-b", sid(2), rows(sid(2)))
    real = store._locked

    @contextmanager
    def disable_then_lock(state_dir):
        assert cli.main(["--state", str(state), "disable"]) == 0
        with real(state_dir) as folder:
            yield folder

    monkeypatch.setattr(store, "_locked", disable_then_lock)
    with pytest.raises(SettingsError) as refused:
        run(state, config, hour=13)
    assert "disabled" in str(refused.value) and saved(state) == before


def test_coverage_counts_neither_carried_records_nor_waiting_threads_older_than_the_window(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{yesterday}T09"))
    run(state, config, yesterday)
    run(state, config)
    later = rows(sid(1), at=f"{DAY}T09", uuid_prefix="e1e1e1e1")
    for row in later:
        row["isCompactSummary"] = True  # rows the reader leaves out, so the store misses the day's prompt
    write(config, "-work-a", sid(1), later)
    stale = write(config, "-work-b", sid(2), rows(sid(2), at=f"{DAY - timedelta(days=20)}T09"))
    old = noon(DAY - timedelta(days=20)).timestamp()
    os.utime(stale, (old, old))
    report = coverage(state, 21, noon(DAY), config_dirs=[config])
    assert report["days"][-1]["missing"] == ["claude:" + sid(1)]
    assert report["waiting"]["missing"] == [] and report["waiting"]["transcripts"] == 1


def test_a_day_older_than_the_carry_window_is_not_read_again(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    old = DAY - timedelta(days=store.CARRY_DAYS + 2)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{old}T09"))
    kept = run(state, config, old)[-1]
    for path in (config / "projects").rglob("*.jsonl"):
        path.unlink()  # Claude Code deleted the old transcripts
    assert [f["day"] for f in run(state, config)] == [str(DAY)]
    assert saved(state)[f"{old}.json"] == kept


def test_an_unreadable_earlier_day_never_stops_today_from_being_saved(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{yesterday}T09"))
    write(config, "-work-b", sid(2), rows(sid(2)))
    run(state, config, yesterday)
    broken = state / "daymap" / "days" / f"{yesterday}.json"
    broken.write_text("{}", encoding="utf-8")
    files = run(state, config)
    assert [f["day"] for f in files] == [str(DAY)]
    assert [r["thread"] for r in files[0]["records"]] == ["claude:" + sid(2)]
    assert broken.read_text(encoding="utf-8") == "{}"


def test_a_killed_write_leaves_no_temporary_file_behind(tmp_path, capsys):
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    days = state / "daymap" / "days"
    leftover = days / f".{DAY}.jsonab12cd"
    leftover.write_text(REPO, encoding="utf-8")
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert not leftover.exists()
    leftover.write_text(REPO, encoding="utf-8")
    run(state, config)
    assert sorted(p.name for p in days.iterdir()) == [f"{DAY}.json"]


def test_an_earlier_day_that_cannot_be_opened_never_stops_today_from_being_saved(tmp_path, monkeypatch):
    """#950: an earlier day file that raises an ``OSError`` only stops the carry, like an invalid one."""
    from src.memory import native
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{yesterday}T09"))
    write(config, "-work-b", sid(2), rows(sid(2)))
    run(state, config, yesterday)
    real_open = native.open_regular

    def open_regular(path, *args, **kwargs):
        if Path(path).name == f"{yesterday}.json":
            raise PermissionError(13, "held open", os.fspath(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(native, "open_regular", open_regular)
    assert store.newest_before(state, DAY) is None
    files = run(state, config)
    assert [f["day"] for f in files] == [str(DAY)]
    assert [r["thread"] for r in files[0]["records"]] == ["claude:" + sid(2)]


def test_a_scan_from_the_same_second_as_the_saved_one_only_adds(tmp_path):
    """#950: the file keeps whole seconds, so a scan of the same second cannot replace the saved one."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    later = noon(DAY).replace(microsecond=900000)
    saved_first = scan(state, 1, later, config_dirs=[config])[-1]
    record = saved_first["records"][0]
    older = Result(DAY, [{**record, "prompts": 99}], {"headless": {"threads": 5, "out_tokens": 5},
                                                      "scheduled": {"threads": 0, "out_tokens": 0}})
    after = store.save(state, [older], [(DAY, *store.bounds(saved_first))], noon(DAY).replace(microsecond=100000),
                       b"k" * 32)[-1]
    assert after["records"] == [record] and after["headless"] == saved_first["headless"]


def test_a_day_saved_meanwhile_with_other_bounds_is_left_for_the_next_scan(tmp_path):
    """#950: a result read for other bounds than the ones a concurrent scan saved is not merged."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    madrid = settings_module.Settings(timezone="Europe/Madrid").bounds(DAY)
    first = store.save(state, [Result(DAY, [], {"headless": {"threads": 0, "out_tokens": 0},
                                                 "scheduled": {"threads": 0, "out_tokens": 0}})],
                       [(DAY, *madrid)], noon(DAY), b"k" * 32)[-1]
    utc_spans = [(DAY, *settings_module.Settings(timezone="UTC").bounds(DAY))]
    results = Reader(settings_module.load(state), [config], b"k" * 32).read_days(utc_spans)
    left = store.save(state, results, utc_spans, noon(DAY, 13), b"k" * 32)
    assert left == [] and left.left == [DAY]
    assert saved(state)[f"{DAY}.json"] == first
    again = run(state, config, hour=14)[-1]
    assert (again["start"], again["end"]) == (first["start"], first["end"]) and len(again["records"]) == 1


def test_open_repo_remove_rewrites_the_days_when_a_leftover_cannot_be_deleted(tmp_path, monkeypatch, capsys):
    """#950: the sweep of temporary files runs after the rewrite and never stops it."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    held = state / "daymap" / "days" / f".{DAY}.jsonab12cd"
    held.write_text(REPO, encoding="utf-8")
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == held:
            raise PermissionError(13, "held open", os.fspath(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 1  # the held copy may still name it
    output = capsys.readouterr()
    assert "rewritten: 1" in output.out and str(DAY) in output.err and str(held) not in output.err
    assert "owner/name" not in (state / "daymap" / "days" / f"{DAY}.json").read_text(encoding="utf-8")
    assert held.exists()
    assert run(state, config, hour=13)[-1]["day"] == str(DAY)


def test_a_killed_settings_write_leaves_no_temporary_file_behind(tmp_path, capsys):
    """#950: ``open-repo remove`` and a scan also sweep the temporary copies of ``settings.json``."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    leftover = state / "daymap" / ".settings.jsonab12cd"
    leftover.write_text(REPO, encoding="utf-8")
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
    assert not leftover.exists()
    leftover.write_text(REPO, encoding="utf-8")
    run(state, config, hour=13)
    assert not leftover.exists()


def test_open_repo_remove_reports_a_repository_added_again_before_the_rewrite(tmp_path, monkeypatch, capsys):
    """#950: a removal whose repository is back on the open list when the days are rewritten fails."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    real_forget = store.forget_repository

    def forget(state_dir, key, repo):  # another command adds it back between the two locks
        settings_module.update(state_dir, lambda s: settings_module.with_repository(s, repo, present=True))
        return real_forget(state_dir, key, repo)

    monkeypatch.setattr(store, "forget_repository", forget)
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 1
    output = capsys.readouterr()
    assert "added to the open list again" in output.err and "rewritten" not in output.out


def test_coverage_takes_the_latest_title_across_a_threads_transcripts(tmp_path):
    """#950: an older copy that ends waiting does not make a thread closed in a newer copy waiting."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    lines = rows(sid(1))
    lines[5]["customTitle"] = "🙋 text"
    write(config, "-work-a", sid(1), [titled(sid(1), "✅ text", f"{DAY}T11:00:00.000Z")])
    write(config, "-work-b", sid(1), lines)  # read after the newer title, so its own last title is older
    closed = rows(sid(2))
    closed[5]["customTitle"] = "✅ text"
    write(config, "-work-c", sid(2), closed)
    write(config, "-work-d", sid(2), [titled(sid(2), "🙋 text", f"{DAY}T11:00:00.000Z")])
    shown = {r["thread"]: r["status"] for r in run(state, config)[-1]["records"]}
    assert shown == {"claude:" + sid(1): "closed", "claude:" + sid(2): "needs_user"}
    report = coverage(state, 1, noon(DAY), config_dirs=[config])
    assert report["waiting"]["transcripts"] == 1
    assert report["waiting"]["missing"] == [] and report["waiting"]["extra"] == []


@pytest.mark.parametrize("newer, older", [("-work-a", "-work-b"), ("-work-b", "-work-a")])
def test_coverage_counts_a_thread_waiting_by_its_newest_transcript(tmp_path, newer, older):
    """#950: with ``--days`` reaching before the carry window, a thread's newest transcript decides the window,
    whichever of its transcripts is read first."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    old_day = DAY - timedelta(days=9)
    write(config, newer, sid(1), [titled(sid(1), "🙋 text", f"{DAY}T11:00:00.000Z")])
    stale = write(config, older, sid(1), rows(sid(1), at=f"{old_day}T09"))
    old = noon(old_day).timestamp()
    os.utime(stale, (old, old))
    run(state, config)
    report = coverage(state, 10, noon(DAY), config_dirs=[config])
    assert report["waiting"]["transcripts"] == 1


def test_open_repo_remove_names_a_settings_copy_it_cannot_delete_without_its_path(tmp_path, monkeypatch, capsys):
    """#950: a held temporary copy of ``settings.json`` is named as such, never by its path, and fails the removal."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    held = state / "daymap" / ".settings.jsonab12cd"
    held.write_text(REPO, encoding="utf-8")
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == held:
            raise PermissionError(13, "held open", os.fspath(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 1
    line = [text for text in capsys.readouterr().err.splitlines() if text.startswith("error:")][-1]
    assert line.endswith("may still name it: settings.json")
    assert str(tmp_path) not in line and "daymap" not in line and ".settings" not in line


@pytest.mark.parametrize("schema", [True, 1.0])
def test_a_saved_day_whose_schema_is_not_the_integer_version_is_refused(tmp_path, schema):
    """#950: JSON ``true`` and ``1.0`` equal 1 in Python, so the version is checked by type as well."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    run(state, config)
    path = state / "daymap" / "days" / f"{DAY}.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "schema": schema}), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(SettingsError) as refused:
        run(state, config, hour=13)
    assert str(DAY) in str(refused.value) and path.read_bytes() == before


def test_an_expired_day_that_cannot_be_deleted_stops_nothing(tmp_path, monkeypatch):
    """#950: retention leaves a held file for the next scan, after the day is saved and before the sweep."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    old = DAY - timedelta(days=store.RETENTION_DAYS + 1)
    run(state, config, old)
    days = state / "daymap" / "days"
    held, leftover = days / f"{old}.json", days / f".{DAY}.jsonab12cd"
    leftover.write_text("{}", encoding="utf-8")
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == held:
            raise PermissionError(13, "held open", os.fspath(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert [f["day"] for f in run(state, config)] == [str(DAY)]
    assert sorted(p.name for p in days.iterdir()) == [f"{old}.json", f"{DAY}.json"]
    monkeypatch.setattr(Path, "unlink", real_unlink)
    run(state, config, hour=13)
    assert sorted(p.name for p in days.iterdir()) == [f"{DAY}.json"]


def test_scan_names_a_day_another_scan_saved_meanwhile_with_other_bounds(tmp_path, monkeypatch, capsys):
    """#950: the day left as it was is reported, not dropped in silence."""
    state = enabled(tmp_path / "state")
    monkeypatch.setattr("src.daymap.scan.scan", lambda state_dir, days: store.Saved([], [DAY]))
    assert cli.main(["--state", str(state), "scan"]) == 0
    assert f"day {DAY}: not changed, another scan saved it meanwhile with other bounds" in capsys.readouterr().out


#: ``(title saved yesterday morning, title set late yesterday, its row has a time, status expected)``: a
#: later time, no earlier status, and a row without a time, which takes the earlier row's (#950).
OVERNIGHT = [("🔄 text", "🙋 text", True, "needs_user"), ("🔄 text", "✅ text", True, "closed"),
             ("text", "🙋 text", True, "needs_user"), ("🙋 text", "✅ text", False, "closed")]


def _waiting_overnight(state: Path, config: Path, monkeypatch, first: str = "🔄 text", title: str = "🙋 text",
                       timed: bool = True) -> tuple:
    """Yesterday saved with the title ``first``; late yesterday it turns to ``title``, and today's first
    scan cannot read the transcript. Returns yesterday and the function that makes it readable again."""
    from src.daymap import transcripts
    yesterday = DAY - timedelta(days=1)
    lines = rows(sid(1), at=f"{yesterday}T09")
    lines[5]["customTitle"] = first
    path = write(config, "-work-a", sid(1), lines)
    morning = run(state, config, yesterday, hour=10)[-1]["records"][0]["status"]
    late = titled(sid(1), title, f"{yesterday}T23:30:00.000Z")
    write(config, "-work-a", sid(1), [late if timed else {k: v for k, v in late.items() if k != "timestamp"}])
    late = noon(yesterday, 23).timestamp() + 1800
    os.utime(path, (late, late))  # modified before today's start: only a read of yesterday lists it
    real_rows = transcripts._rows

    def held(source, *args, **kwargs):
        if Path(source) == path:
            raise PermissionError(13, "held open", os.fspath(source))
        return real_rows(source, *args, **kwargs)

    monkeypatch.setattr(transcripts, "_rows", held)
    first = run(state, config, hour=6)
    assert [f["day"] for f in first] == [str(yesterday), str(DAY)] and first[0]["unreadable"] == 1
    assert first[0]["records"][0]["status"] == first[1]["records"][0]["status"] == morning
    return yesterday, lambda: monkeypatch.setattr(transcripts, "_rows", real_rows)


@pytest.mark.parametrize("first, title, timed, status", OVERNIGHT)
def test_the_previous_day_is_read_again_while_its_last_read_missed_a_file(tmp_path, monkeypatch, first, title,
                                                                           timed, status):
    """#950: a re-read that could not read a transcript leaves the day eligible for the next scan, which
    gives that day the status it ended with."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday, readable = _waiting_overnight(state, config, monkeypatch, first, title, timed)
    readable()
    files = run(state, config, hour=7)
    assert [f["day"] for f in files] == [str(yesterday), str(DAY)] and files[0]["unreadable"] == 0
    assert files[0]["records"][0]["status"] == status
    assert [f["day"] for f in run(state, config, hour=8)] == [str(DAY)]


def test_a_status_the_day_set_with_the_earlier_days_time_stays_after_its_transcript_is_gone(tmp_path):
    """#950: a title row without a time takes the row before it, so the day's ``closed`` can carry the
    same time as the earlier day's ``needs_user``; it is kept, and the next day carries nothing."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{yesterday}T09")
                 + [titled(sid(1), "🙋 text", f"{yesterday}T10:00:00.000Z")])
    run(state, config, days=2)  # yesterday's last scan is after its end, so it is not read again
    write(config, "-work-a", sid(1), [{"type": "custom-title", "sessionId": sid(1), "customTitle": "✅ text"}])
    assert [(r["status"], r["status_at"]) for r in run(state, config, hour=13)[-1]["records"]] == [
        ("closed", f"{yesterday}T10:00:00Z")]
    path.unlink()
    assert [r["status"] for r in run(state, config, hour=14)[-1]["records"]] == ["closed"]
    assert run(state, config, DAY + timedelta(days=1))[-1]["records"] == []


def test_a_day_older_than_the_carry_window_is_not_read_again_for_its_unreadable_files(tmp_path):
    """#950: the re-read of a day whose last read missed a file stays within the carry window."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    old = DAY - timedelta(days=store.CARRY_DAYS + 2)
    broken = config / "projects" / "-work-a" / (sid(1) + ".jsonl")
    broken.mkdir(parents=True)
    kept, after = run(state, config, old + timedelta(days=1), days=2)  # its last scan is after its end
    assert kept["day"] == str(old) and kept["unreadable"] == 1
    (state / "daymap" / "days" / f"{after['day']}.json").unlink()  # so the old day is the newest earlier one
    assert [f["day"] for f in run(state, config)] == [str(DAY)]
    assert saved(state)[f"{old}.json"] == kept


@pytest.mark.parametrize("late, status", [(titled(sid(1), "text", f"{DAY}T05:00:00.000Z"), None),
                                          ({"type": "custom-title", "sessionId": sid(1), "customTitle": "✅ text"},
                                           "closed")])
def test_a_backfill_that_creates_the_earlier_day_keeps_a_status_the_day_set(tmp_path, late, status):
    """#950: a backfill that creates the earlier day after the transcript is gone keeps the later day's
    own status (a cleared title, or a title row with the earlier row's time)."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    before, yesterday = DAY - timedelta(days=2), DAY - timedelta(days=1)
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{before}T09")
                 + [titled(sid(1), "🙋 text", f"{before}T10:00:00.000Z")])
    run(state, config, days=3, hour=5)  # both earlier days are saved after their end, so neither is read again
    write(config, "-work-a", sid(1), [late])
    assert [r["status"] for r in run(state, config, hour=6)[-1]["records"]] == [status]
    # Removed only now: a scan saves an earlier day that has no file while the day before it can feed the carry.
    (state / "daymap" / "days" / f"{yesterday}.json").unlink()
    path.unlink()
    files = run(state, config, days=2, hour=7)
    assert [f["day"] for f in files] == [str(yesterday), str(DAY)]
    assert files[0]["records"][0]["status"] == "needs_user" and [r["status"] for r in files[1]["records"]] == [status]


#: ``(title set on a day no scan saved, its row has a time, status carried into the day)``: a timed title
#: row alone, or an untimed one after the skipped day's own rows, which takes their time (#950).
SKIPPED = [("🙋 text", True, "needs_user"), ("✅ text", True, None), ("🙋 text", False, "needs_user"),
           ("✅ text", False, None)]


@pytest.mark.parametrize("title, timed, status", SKIPPED)
def test_a_status_set_on_a_day_no_scan_saved_reaches_the_carry(tmp_path, title, timed, status):
    """#950: while the newest earlier saved day can feed the carry, a scan also saves the days after it
    that no scan saved, so a thread that ended waiting or closed on such a day is not carried as working."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    saved_day, skipped = DAY - timedelta(days=3), DAY - timedelta(days=2)
    lines = rows(sid(1), at=f"{saved_day}T09")
    lines[5]["customTitle"] = "🔄 text"
    path = write(config, "-work-a", sid(1), lines)
    stamp = noon(saved_day, 10).timestamp()
    os.utime(path, (stamp, stamp))
    assert run(state, config, saved_day)[-1]["records"][0]["status"] == "working"
    if timed:
        write(config, "-work-a", sid(1), [titled(sid(1), title, f"{skipped}T10:00:00.000Z")])
    else:
        worked = rows(sid(1), at=f"{skipped}T09", uuid_prefix="b1b1b1b1")
        worked[5]["customTitle"] = title  # its row has no time and takes the time of the row before it
        write(config, "-work-a", sid(1), worked)
    stamp = noon(skipped, 10).timestamp() + 1800
    os.utime(path, (stamp, stamp))  # modified before the next day starts: only a read of the skipped day lists it
    files = run(state, config)
    expected = [(status, f"{skipped}T10:00:00Z" if timed else f"{skipped}T09:03:00Z", None,
                 f"{saved_day if timed else skipped}T09:04:00Z")] if status else []
    assert [(r["status"], r["status_at"], r["first"], r["last"]) for r in files[-1]["records"]] == expected
    assert [f["day"] for f in files] == [str(DAY - timedelta(days=n)) for n in (3, 2, 1, 0)]


def test_the_earlier_days_window_starts_where_the_first_days_file_does(tmp_path):
    """#950: whether the earlier day is read again, and the days after it saved, is decided from the start
    the first day's file keeps, which its span uses, not from the start the settings give that day now."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    earlier = DAY - timedelta(days=store.CARRY_DAYS + 1)

    def start_hour(hour: int) -> None:
        settings_module.update(state, lambda s: replace(s, day_start_hour=hour))

    run(state, config)  # the day keeps its start at 04:00
    start_hour(5)
    run(state, config, earlier)  # it ends at 05:00 on the day the window starts, and its scan ended before it did
    start_hour(6)
    files = run(state, config, hour=13)
    assert files[0]["day"] == str(earlier) and files[0]["scanned"] == f"{DAY}T13:00:00Z"
    assert [f["day"] for f in files] == [str(earlier + timedelta(days=n)) for n in range(store.CARRY_DAYS + 2)]
    assert files[-1]["start"] == f"{DAY}T04:00:00Z"


def test_an_older_scan_keeps_a_threads_activity_over_a_carry_made_in_the_same_save(tmp_path):
    """#950: a scan older than the day's last one leaves alone only the threads the day's file holds; a
    thread the file lacks, which the earlier day saved meanwhile now carries, takes the older scan's record."""
    state = enabled(tmp_path / "state")
    yesterday = DAY - timedelta(days=1)
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    bounds = settings_module.load(state).bounds
    held = active(DAY, 2)
    store.save(state, [Result(DAY, [held], counted)], [(DAY, *bounds(DAY))], noon(DAY, 13), b"k" * 32)
    store.save(state, [Result(yesterday, [active(yesterday)], counted)], [(yesterday, *bounds(yesterday))],
               noon(DAY, 13), b"k" * 32)  # the earlier day, saved after the day as a backfill saves it
    older = store.save(state, [Result(DAY, [active(DAY), {**held, "prompts": 99}], counted)], [(DAY, *bounds(DAY))],
                       noon(DAY), b"k" * 32)[-1]
    assert older["records"] == [active(DAY), held]
    assert older["scanned"] == f"{DAY}T13:00:00Z"


def _day_after_two_saves(state: Path, older_first: bool) -> dict:
    """Yesterday holds thread 1. A scan at 12:00 found it active today; one at 13:00 could not read its
    transcript, so its result lacks the thread and its merge carries it from yesterday."""
    yesterday = DAY - timedelta(days=1)
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    enabled(state)
    bounds = settings_module.load(state).bounds
    store.save(state, [Result(yesterday, [active(yesterday)], counted)], [(yesterday, *bounds(yesterday))],
               noon(yesterday, 23), b"k" * 32)
    older = ([Result(DAY, [active(DAY)], counted)], [(DAY, *bounds(DAY))], noon(DAY, 12), b"k" * 32)
    newer = ([Result(DAY, [], counted)], [(DAY, *bounds(DAY))], noon(DAY, 13), b"k" * 32)
    for save in ((older, newer) if older_first else (newer, older)):
        store.save(state, *save)
    return store.load_days(state, [DAY])[DAY]


def test_an_older_scans_activity_replaces_a_carry_the_newer_scan_saved(tmp_path):
    """#950: a scan older than the day's last one leaves alone only the records of the day's activity the
    file holds. A thread the newer scan could only carry (first null) takes the older scan's record, so the
    day is the same whichever of the two saves first."""
    serial = _day_after_two_saves(tmp_path / "serial", older_first=True)
    interleaved = _day_after_two_saves(tmp_path / "interleaved", older_first=False)
    assert [(r["first"], r["prompts"]) for r in serial["records"]] == [(f"{DAY}T09:00:00Z", 1)]
    assert [(r["first"], r["prompts"]) for r in interleaved["records"]] == [(f"{DAY}T09:00:00Z", 1)]


def _status_after_two_saves(state: Path, *, older_first: bool, seen: tuple, title: tuple,
                            carried: tuple = ("working", None)) -> tuple:
    """The status of thread 1 on ``DAY``. The scan of 12:00 read its activity with the status ``seen``; the one
    of 13:00 could not read that transcript, only ``title`` in the thread's file of another project."""
    yesterday = DAY - timedelta(days=1)
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    enabled(state)
    bounds = settings_module.load(state).bounds
    before = {**active(yesterday), "status": carried[0], "status_at": carried[1]}
    store.save(state, [Result(yesterday, [before], counted)], [(yesterday, *bounds(yesterday))],
               noon(yesterday, 23), b"k" * 32)
    record = {**active(DAY), "status": seen[0], "status_at": seen[1]}
    older = ([Result(DAY, [record], counted)], [(DAY, *bounds(DAY))], noon(DAY, 12), b"k" * 32)
    newer = ([Result(DAY, [], counted, statuses={record["thread"]: title} if title else {})],
             [(DAY, *bounds(DAY))], noon(DAY, 13), b"k" * 32)
    for save in ((older, newer) if older_first else (newer, older)):
        store.save(state, *save)
    [after] = store.load_days(state, [DAY])[DAY]["records"]
    assert (after["first"], after["prompts"]) == (f"{DAY}T09:00:00Z", 1)  # the activity is kept in either order
    return after["status"], after["status_at"]


@pytest.mark.parametrize("older_first", [True, False])
@pytest.mark.parametrize(("seen", "title", "expected"), [
    # CodeRabbit on #1143: the thread was closed after the older scan read it, in a file of another project
    (("working", f"{DAY}T10:00:00Z"), ("closed", f"{DAY}T12:30:00Z"), ("closed", f"{DAY}T12:30:00Z")),
    (("working", None), ("closed", f"{DAY}T12:30:00Z"), ("closed", f"{DAY}T12:30:00Z")),
    # the title the newer scan could read was set before the one it could not
    (("working", f"{DAY}T10:00:00Z"), ("review", f"{DAY}T08:00:00Z"), ("working", f"{DAY}T10:00:00Z")),
    # a title without a status or without a time cannot be placed after the activity's own
    (("working", f"{DAY}T10:00:00Z"), (None, None), ("working", f"{DAY}T10:00:00Z")),
], ids=["closed-later", "closed-later-than-an-untimed-title", "set-earlier", "no-time"])
def test_a_threads_activity_keeps_the_status_set_later_in_the_day(tmp_path, older_first, seen, title, expected):
    assert _status_after_two_saves(tmp_path / "state", older_first=older_first, seen=seen, title=title) == expected


@pytest.mark.parametrize("carried_at", [f"{DAY - timedelta(days=1)}T10:00:00Z", None])
def test_a_status_carried_from_the_day_before_never_replaces_one_read_with_the_days_activity(tmp_path, carried_at):
    after = _status_after_two_saves(tmp_path / "state", older_first=False, seen=(None, None), title=None,
                                    carried=("needs_user", carried_at))
    assert after == (None, None)


def _bounds_at(hour: int, day: date) -> tuple:
    return tuple(datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc) for d in (day, day + timedelta(days=1)))


@pytest.mark.parametrize("hour", [2, 4, 6])
def test_a_filled_day_never_overlaps_one_that_got_other_bounds_meanwhile(tmp_path, monkeypatch, capsys, hour):
    """CodeRabbit on #1143: a scan fills in two skipped days, each from 04:00 to 04:00. While it reads the
    transcripts, another scan, started after the day's start hour became ``hour``, saves the first of them up to
    that hour and stops. The second one waits for the next scan, and today with it, unless it starts where the first
    one now ends."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    earlier, other, waits = (DAY - timedelta(days=n) for n in (3, 2, 1))
    for day in (earlier, DAY):
        store.save(state, [Result(day, [], counted)], [(day, *_bounds_at(4, day))], noon(day, 5), b"k" * 32)
    real_save, start_hour = store.save, [4]

    def save(*args):
        monkeypatch.setattr(store, "save", real_save)
        real_save(state, [Result(other, [], counted)], [(other, _bounds_at(4, other)[0], _bounds_at(hour, waits)[0])],
                  noon(DAY, 5), b"k" * 32)
        start_hour[0] = hour
        return real_save(*args)

    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(settings_module.Settings, "bounds", lambda self, day: _bounds_at(start_hour[0], day))
    first = run(state, config, hour=13)
    assert (first.left, first.beside) == (([], []) if hour == 4 else ([other], [waits, DAY]))
    assert (f"{waits}.json" in saved(state)) is (hour == 4)
    second = run(state, config, hour=14)
    files = [saved(state)[f"{day}.json"] for day in (earlier, other, waits, DAY)]
    assert second.beside == [] and [f["end"] for f in files[:-1]] == [f["start"] for f in files[1:]]


def test_a_day_is_saved_when_it_starts_where_the_one_with_other_bounds_ends(tmp_path):
    state, other = enabled(tmp_path / "state"), DAY - timedelta(days=1)
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    start, end = _bounds_at(4, other)
    store.save(state, [Result(other, [], counted)], [(other, start + timedelta(hours=1), end)], noon(DAY), b"k" * 32)
    after = store.save(state, [Result(day, [], counted) for day in (other, DAY)],
                       [(other, start, end), (DAY, *_bounds_at(4, DAY))], noon(DAY, 13), b"k" * 32)
    assert after.left == [other] and after.beside == [] and [f["day"] for f in after] == [str(DAY)]


@pytest.mark.parametrize("last_day_has_a_file", [False, True])
def test_the_days_after_one_that_waits_wait_with_it(tmp_path, last_day_has_a_file):
    """CodeRabbit on #1191: the middle day waits and closes a thread. The last day, saved at once, carried the thread
    as working from the first day, and no later scan took that back, since a day's own records are kept."""
    state, (first, middle) = enabled(tmp_path / "state"), (DAY - timedelta(days=n) for n in (2, 1))
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    working = {**active(first), "status": "working", "status_at": f"{first}T09:00:00Z"}
    closed = {**active(middle), "status": "closed", "status_at": f"{middle}T09:00:00Z"}
    late = (_bounds_at(4, first)[0], _bounds_at(6, middle)[0])  # another scan saved the first day until 06:00
    if last_day_has_a_file:
        store.save(state, [Result(DAY, [], counted)], [(DAY, *_bounds_at(4, DAY))], noon(DAY, 5), b"k" * 32)
    store.save(state, [Result(first, [working], counted)], [(first, *late)], noon(DAY, 6), b"k" * 32)
    results = [Result(first, [working], counted), Result(middle, [closed], counted), Result(DAY, [], counted)]
    waits = store.save(state, results, [(day, *_bounds_at(4, day)) for day in (first, middle, DAY)], noon(DAY), b"k" * 32)
    assert (list(waits), waits.left, waits.beside) == ([], [first], [middle, DAY])
    after = store.save(state, results, [(first, *late), (middle, late[1], _bounds_at(4, DAY)[0]),
                                        (DAY, *_bounds_at(4, DAY))], noon(DAY, 13), b"k" * 32)
    assert [day["day"] for day in after] == [str(day) for day in (first, middle, DAY)] and after.beside == []
    assert [record["status"] for record in after[1]["records"]] == ["closed"] and after[2]["records"] == []


def test_scan_names_the_day_it_did_not_save_beside_one_with_other_bounds(tmp_path, monkeypatch, capsys):
    state, other = enabled(tmp_path / "state"), DAY - timedelta(days=1)
    monkeypatch.setattr("src.daymap.scan.scan", lambda state_dir, days: store.Saved([], [other], beside=[DAY]))
    assert cli.main(["--state", str(state), "scan"]) == 0
    assert f"day {DAY}: not saved, another scan saved a day before it meanwhile" in capsys.readouterr().out


def test_an_interrupted_removal_says_so_when_the_repository_is_back_on_the_list(tmp_path, monkeypatch, capsys):
    """CodeRabbit on #1143: the retry rewrote the days of another repository and reported success, although a
    command had put the repository back on the list meanwhile, so the saved days still name it."""
    from src.daymap import store as store_module
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    run(state, config, git=lambda folder: REPO)
    settings_module.update(state, lambda s: settings_module.with_repository(s, REPO, present=False))
    real = store_module.forget_repository

    def added_meanwhile(*args):
        settings_module.update(state, lambda s: settings_module.with_repository(s, REPO, present=True))
        return real(*args)

    monkeypatch.setattr(store_module, "forget_repository", added_meanwhile)
    assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 1
    told = capsys.readouterr()
    assert f"{REPO} was added to the open list again" in told.err and "saved days rewritten" not in told.out


@pytest.mark.parametrize("windows", [False, True])
def test_an_entry_under_a_skipped_days_name_stops_only_the_fill(tmp_path, monkeypatch, capsys, windows):
    """#950: an entry that is not a regular file under the name of a day a scan would fill in no longer
    refuses every scan while the earlier day can feed the carry: the scan fills in no day, still reads
    the earlier day again when its last scan ended before it, and names that one. Under the name of a day
    the scan was asked for it still refuses, naming the day, also where the open fails before the check,
    as on Windows, which cannot open a directory."""
    from src.memory import native
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    earlier, entry = DAY - timedelta(days=3), DAY - timedelta(days=2)
    run(state, config, earlier)
    (state / "daymap" / "days" / f"{entry}.json").mkdir()
    if windows:
        real_open = native.open_regular

        def open_regular(path, *args, **kwargs):
            if Path(path).is_dir():
                raise PermissionError(13, "denied", os.fspath(path))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(native, "open_regular", open_regular)
    with pytest.raises(SettingsError) as refused:
        run(state, config, days=3)  # asked for the entry's day
    assert str(entry) in str(refused.value)
    files = run(state, config)  # the earlier day was saved at noon, before its end
    assert [f["day"] for f in files] == [str(earlier), str(DAY)] and files.blocked == [entry]
    later = run(state, config, DAY + timedelta(days=1))  # the saved day is newer than the entry's
    assert [f["day"] for f in later] == [str(DAY), str(DAY + timedelta(days=1))] and later.blocked == []
    monkeypatch.setattr("src.daymap.scan.scan", lambda state_dir, days: files)
    assert cli.main(["--state", str(state), "scan"]) == 0
    assert (f"day {entry}: not filled in, its name in the days directory holds an entry that is not a regular file; "
            "no day before the first one scanned was filled in") in capsys.readouterr().out


def test_a_directory_under_a_skipped_days_name_still_lets_the_earlier_day_be_read_again(tmp_path):
    """#950: the skipped days are read before the transcripts. A directory under one's name makes the scan
    fill in no day, but the earlier day, whose last scan ended before it did, is still read again first:
    its file takes the rows written after that scan, no day past the directory's gets a file, and the day
    asked for carries from the earlier day as read again."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    earlier, skipped = DAY - timedelta(days=3), DAY - timedelta(days=2)
    morning = write(config, "-work-a", sid(1), rows(sid(1), at=f"{earlier}T09"))
    stamp = noon(earlier, 10).timestamp()
    os.utime(morning, (stamp, stamp))
    run(state, config, earlier)  # saved at noon, before its end: the next scan reads it again first
    days = state / "daymap" / "days"
    before = (days / f"{earlier}.json").read_bytes()
    tail = write(config, "-work-b", sid(2), rows(sid(2), at=f"{earlier}T15"))  # the afternoon, after that scan
    stamp = noon(earlier, 16).timestamp()
    os.utime(tail, (stamp, stamp))
    (days / f"{skipped}.json").mkdir()
    files = run(state, config)
    assert [f["day"] for f in files] == [str(earlier), str(DAY)] and files.blocked == [skipped]
    assert (days / f"{earlier}.json").read_bytes() != before and files[0]["scanned"] == f"{DAY}T12:00:00Z"
    assert [(r["thread"], r["first"]) for r in files[0]["records"]] == [
        ("claude:" + sid(1), f"{earlier}T09:00:00Z"), ("claude:" + sid(2), f"{earlier}T15:00:00Z")]
    assert sorted(p.name for p in days.iterdir()) == [f"{earlier}.json", f"{skipped}.json", f"{DAY}.json"]
    assert [(r["thread"], r["first"]) for r in files[1]["records"]] == [("claude:" + sid(1), None),
                                                                         ("claude:" + sid(2), None)]


def test_a_filled_day_ends_where_the_first_days_file_starts(tmp_path):
    """#950: after the start hour moved from 4 to 6, the days a scan fills in take the new bounds only
    between the saved days around them: the first starts where the earlier day's file ends and the last
    ends where the first day's file starts, so a row of the first day counts in no filled day."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    earlier, before, yesterday = (DAY - timedelta(days=n) for n in (3, 2, 1))
    run(state, config, earlier, hour=23)
    run(state, config, hour=5)  # every day keeps its start at 04:00
    for day in (before, yesterday):
        (state / "daymap" / "days" / f"{day}.json").unlink()
    settings_module.update(state, lambda s: replace(s, day_start_hour=6))
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T05"))
    stamp = noon(DAY, 5).timestamp() + 1200
    os.utime(path, (stamp, stamp))
    files = run(state, config, hour=13)
    assert [(f["day"], f["start"], f["end"]) for f in files] == [
        (str(before), f"{before}T04:00:00Z", f"{yesterday}T06:00:00Z"),
        (str(yesterday), f"{yesterday}T06:00:00Z", f"{DAY}T04:00:00Z"),
        (str(DAY), f"{DAY}T04:00:00Z", f"{DAY + timedelta(days=1)}T04:00:00Z")]
    assert [[r["thread"] for r in f["records"] if r["first"]] for f in files] == [[], [], ["claude:" + sid(1)]]


def test_a_skipped_day_with_no_time_between_its_saved_neighbours_is_not_filled_in(tmp_path):
    """#950: after a move from UTC-11 to UTC+14 the earlier day's file ends an hour after the first day
    starts, so the day between them would have no time of its own: it is not filled in."""
    state, config = enabled(tmp_path / "state", zone="Pacific/Pago_Pago"), tmp_path / "config"
    config.mkdir()
    earlier, skipped = DAY - timedelta(days=2), DAY - timedelta(days=1)
    assert [f["day"] for f in run(state, config, earlier, hour=17)] == [str(earlier)]  # 06:00 in Pago Pago
    settings_module.update(state, lambda s: settings_module.enable(s, "Pacific/Kiritimati"))
    files = run(state, config)  # 02:00 the next morning in Kiritimati, still that day
    assert [f["day"] for f in files] == [str(earlier), str(DAY)]
    assert (files[0]["end"], files[1]["start"]) == (f"{skipped}T15:00:00Z", f"{skipped}T14:00:00Z")
    assert not (state / "daymap" / "days" / f"{skipped}.json").exists()


def test_the_guide_and_the_help_say_a_scan_fills_in_the_days_the_map_was_disabled(tmp_path, capsys):
    """#950: nothing records when the day map was off, so the first scan after ``enable`` fills in the
    days it was disabled while the newest saved day can feed the carry; the guide and the help of scan
    and backfill say so."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    run(state, config, DAY - timedelta(days=4), hour=23)
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, False))
    with pytest.raises(SettingsError):
        run(state, config, DAY - timedelta(days=2))
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC"))
    assert [f["day"] for f in run(state, config)] == [str(DAY - timedelta(days=n)) for n in (4, 3, 2, 1, 0)]
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    shown = " ".join(capsys.readouterr().out.split())
    assert shown.count("fill in the days since the newest saved one") == 2
    assert shown.count("days the day map was disabled included") == 2
    guide = " ".join((Path(__file__).parents[1] / "docs" / "day-map.md").read_text(encoding="utf-8").split())
    assert "and so also the days the day map was disabled: nothing records when it was off" in guide


def test_a_saved_day_that_cannot_be_opened_is_named_without_its_path(tmp_path, monkeypatch, capsys):
    """A day the scan was asked for whose regular file cannot be opened stops the scan with an error that
    names the day and the kind of error, as one that does not validate does, never the file's path."""
    from src.daymap import scan as scan_module
    from src.memory import native
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    run(state, config)
    real_open, real_scan = native.open_regular, scan_module.scan

    def open_regular(path, *args, **kwargs):
        if Path(path).name == f"{DAY}.json":
            raise PermissionError(13, "held open", os.fspath(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(native, "open_regular", open_regular)
    with pytest.raises(SettingsError) as refused:
        run(state, config, hour=13)
    assert str(DAY) in str(refused.value) and "PermissionError" in str(refused.value)
    assert str(tmp_path) not in str(refused.value)
    monkeypatch.setattr(scan_module, "scan", lambda state_dir, days: real_scan(state_dir, days, noon(DAY, 13),
                                                                                config_dirs=[config]))
    assert cli.main(["--state", str(state), "scan"]) == 2
    line = [text for text in capsys.readouterr().err.splitlines() if text.startswith("error:")][-1]
    assert str(DAY) in line and str(tmp_path) not in line and "daymap" not in line


def test_a_filled_day_starts_where_a_skipped_day_saved_meanwhile_ends(tmp_path, monkeypatch):
    """Another scan, whose start hour was 6, saves the first skipped day while this one, at 4, reads the
    days it would fill in: that day keeps its stored bounds and holds the next one filled in, which starts
    where it ends, so a row of the hour between the two start hours counts in that day only."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    config.mkdir()
    earlier, between, yesterday = (DAY - timedelta(days=n) for n in (3, 2, 1))
    run(state, config, earlier, hour=23)
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{yesterday}T05"))
    stamp = noon(yesterday, 5).timestamp() + 1800
    os.utime(path, (stamp, stamp))
    counted = {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}
    other = settings_module.Settings(timezone="UTC", day_start_hour=6).bounds(between)
    real_load = store.load_skipped

    def load_skipped(state_dir, days):
        store.save(state_dir, [Result(between, [], counted)], [(between, *other)], noon(DAY, 12), b"k" * 32)
        return real_load(state_dir, days)

    monkeypatch.setattr(store, "load_skipped", load_skipped)
    files = run(state, config, hour=13)
    assert files[0]["day"] == str(earlier)  # saved before its end, so it is read again first
    assert [(f["day"], f["start"], f["end"]) for f in files[1:]] == [
        (str(between), f"{between}T06:00:00Z", f"{yesterday}T06:00:00Z"),
        (str(yesterday), f"{yesterday}T06:00:00Z", f"{DAY}T04:00:00Z"),
        (str(DAY), f"{DAY}T04:00:00Z", f"{DAY + timedelta(days=1)}T04:00:00Z")]
    assert [[r["thread"] for r in f["records"] if r["first"]] for f in files[1:]] == [["claude:" + sid(1)], [], []]


@pytest.mark.parametrize("ours, theirs, skipped, kept, expected", [
    # Days from 12:00 UTC here, from 00:00 in Tongatapu (UTC+13) for the other scan: the skipped day it
    # saved ends at 11:00 on 12-02, an hour before the earlier day does.
    (("UTC", 12), ("Pacific/Tongatapu", 0), 3, date(2026, 12, 2), [
        ("2026-12-02", "2026-12-01T11:00:00Z", "2026-12-02T11:00:00Z"),
        ("2026-12-03", "2026-12-02T12:00:00Z", "2026-12-04T12:00:00Z"),
        ("2026-12-04", "2026-12-04T12:00:00Z", "2026-12-05T12:00:00Z")]),
    # Days from 00:00 UTC here, from 23:00 in Pago Pago (UTC-11) for the other scan: the skipped day it
    # saved starts at 10:00 on 12-04, ten hours after the first day does.
    (("UTC", 0), ("Pacific/Pago_Pago", 23), 2, date(2026, 12, 3), [
        ("2026-12-02", "2026-12-02T00:00:00Z", "2026-12-04T00:00:00Z"),
        ("2026-12-03", "2026-12-04T10:00:00Z", "2026-12-05T10:00:00Z")]),
])
def test_a_skipped_day_saved_meanwhile_past_the_window_moves_no_filled_day_out_of_it(ours, theirs, skipped, kept,
                                                                                    expected):
    """#950: another scan, whose start hour and time zone put a day more than 24 hours from where this
    scan's do, saved a skipped day meanwhile, so the bounds stored in its file reach before the end of
    the earlier day or past the start of the scan's first day. That day keeps them, and the days filled
    in beside it still cover only the time between those two: none overlaps the earlier day or runs
    into the first one, and no time between them is left in no day."""
    from src.daymap.scan import _filled
    ours, theirs = (settings_module.Settings(timezone=zone, day_start_hour=hour) for zone, hour in (ours, theirs))
    earlier = date(2026, 12, 1)
    days = [earlier + timedelta(days=n) for n in range(1, skipped + 1)]
    start, end = theirs.bounds(kept)
    saved = {kept: {"start": records.time_text(start), "end": records.time_text(end)}}
    low, high = ours.bounds(earlier)[1], ours.bounds(days[-1] + timedelta(days=1))[0]
    assert [(str(day), records.time_text(start), records.time_text(end))
            for day, start, end in _filled(ours, days, saved, low, high)] == expected


def test_a_day_too_large_to_write_never_stops_the_later_days_from_being_saved(tmp_path, monkeypatch, capsys):
    """The previous day, read again, would outgrow the size the day map reads back: its file stays as it
    was, the scan still saves the day asked for, and the command line names the day not saved and exits
    with 1."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    yesterday = DAY - timedelta(days=1)
    for n, hour in ((1, "T09"), (2, "T15")):
        lines = rows(sid(n), at=f"{yesterday}{hour}")
        lines[5]["customTitle"] = "✅ text"  # closed, so nothing is carried into the day asked for
        write(config, f"-work-{n}", sid(n), lines)
        if n == 1:
            run(state, config, yesterday, hour=10)  # before the second thread's rows and the day's end
    path = state / "daymap" / "days" / f"{yesterday}.json"
    before = path.read_bytes()
    monkeypatch.setattr(store, "MAX_DAY_BYTES", len(before))  # it reads back, but not with a second thread
    files = run(state, config)
    assert [f["day"] for f in files] == [str(DAY)] and files.refused == [yesterday]
    assert path.read_bytes() == before and store.load_days(state, [DAY])[DAY] == files[0]
    monkeypatch.setattr("src.daymap.scan.scan", lambda state_dir, days: files)
    assert cli.main(["--state", str(state), "scan"]) == 1
    output = capsys.readouterr()
    assert f"day {DAY}: " in output.out and f"error: day {yesterday}: not saved" in output.err


#: An 8-character name, whose digest takes 13 bytes more, and a 28-character one, whose digest takes 7 fewer.
SHORT, LONGER = "h.io/o/n", "github.com/owner/longer-name"


@pytest.mark.parametrize("workspace, pr", [(SHORT, None), (None, SHORT), (SHORT, LONGER)],
                         ids=["workspace", "pull-request", "beside-a-longer-name"])
def test_a_day_is_saved_only_while_open_repo_remove_can_still_rewrite_it(tmp_path, monkeypatch, capsys,
                                                                           workspace, pr):
    """A short open name takes less room than its digest, so a day that only just fits the size the day
    map reads back could not be rewritten without the name: the scan does not write it. With that room
    left it writes the day, and open-repo remove rewrites it to exactly that size. The room counts the
    open place of a pull request as it counts the workspace's, and a longer name beside the short one,
    which its digest would shorten, takes nothing off the room the short one needs when it is removed
    alone."""
    state, config = enabled(tmp_path / "state", *(name for name in (workspace, pr) if name)), tmp_path / "config"
    lines = rows(sid(1))
    if pr:
        host, name = pr.split("/", 1)
        link = next(row for row in lines if row["type"] == "pr-link")
        link.update(prRepository=name, prUrl=f"https://{host}/{name}/pull/7")
    write(config, "-work-a", sid(1), lines)
    git = lambda folder: workspace  # noqa: E731 - None leaves the workspace private
    path = state / "daymap" / "days" / f"{DAY}.json"
    record = run(state, config, git=git)[0]["records"][0]
    opened = [place["class"] == "open" for place in (record["workspace"], *record["prs"])]
    assert opened == [bool(workspace), bool(pr)]
    size = len(path.read_bytes())
    path.unlink()
    grown = len(json.dumps(records.private_place(b"k", SHORT))) - len(json.dumps({"class": "open", "repo": SHORT}))
    assert grown > 0
    monkeypatch.setattr(store, "MAX_DAY_BYTES", size + grown - 1)
    left = run(state, config, git=git)
    assert left == [] and left.refused == [DAY] and not path.exists()
    monkeypatch.setattr(store, "MAX_DAY_BYTES", size + grown)
    assert [f["day"] for f in run(state, config, git=git)] == [str(DAY)] and len(path.read_bytes()) == size
    assert cli.main(["--state", str(state), "open-repo", "remove", SHORT]) == 0
    assert "rewritten: 1" in capsys.readouterr().out and len(path.read_bytes()) == size + grown
    assert "h.io" not in path.read_text(encoding="utf-8")


def test_a_scan_disabled_and_enabled_again_while_it_reads_saves_what_it_read(tmp_path, monkeypatch):
    """The save reads under its lock only whether the day map is enabled: after a ``disable`` and an
    ``enable`` that both return while it reads the transcripts, the scan saves. The guide promises that
    such a scan saves nothing only while the day map is still disabled when it saves."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    real = store._locked

    @contextmanager
    def toggled_then_lock(state_dir):
        assert cli.main(["--state", str(state), "disable"]) == 0
        assert cli.main(["--state", str(state), "enable", "--timezone", "UTC"]) == 0
        with real(state_dir) as folder:
            yield folder

    monkeypatch.setattr(store, "_locked", toggled_then_lock)
    assert [[r["thread"] for r in f["records"]] for f in run(state, config)] == [["claude:" + sid(1)]]
    guide = " ".join((Path(__file__).parents[1] / "docs" / "day-map.md").read_text(encoding="utf-8").split())
    assert "saves nothing if the day map is still disabled when it saves" in guide
    assert "no day file is written once `disable` has returned" not in guide


def test_a_repository_removed_and_added_back_while_a_scan_reads_is_named_in_its_save(tmp_path, monkeypatch,
                                                                                    capsys):
    """The save follows the open list it reads under its lock: a repository removed, which rewrites the
    saved day, and added back while a scan reads the transcripts is named in the records that scan saves,
    as the guide says."""
    state, config = enabled(tmp_path / "state", REPO), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    git = lambda folder: REPO  # noqa: E731
    run(state, config, git=git)
    real, pending = store._locked, [True]

    @contextmanager
    def removed_and_added_then_lock(state_dir):
        if pending:
            pending.clear()
            assert cli.main(["--state", str(state), "open-repo", "remove", REPO]) == 0
            assert cli.main(["--state", str(state), "open-repo", "add", REPO]) == 0
        with real(state_dir) as folder:
            yield folder

    monkeypatch.setattr(store, "_locked", removed_and_added_then_lock)
    record = run(state, config, git=git, hour=13)[-1]["records"][0]
    assert "rewritten: 1" in capsys.readouterr().out and record["workspace"] == {"class": "open", "repo": REPO}
    guide = " ".join((Path(__file__).parents[1] / "docs" / "day-map.md").read_text(encoding="utf-8").split())
    assert ("a scan that was already reading the transcripts when the repository was removed and added back "
            "names it in the records it saves") in guide
    assert "`open-repo add` affects later scans only" not in guide


def test_a_repository_added_while_a_scan_reads_is_saved_by_that_scan_as_a_digest(tmp_path, monkeypatch):
    """The reader names a repository only when it is on the open list the scan started with, and a save
    never turns a digest back into a name: a repository added while a scan reads the transcripts is
    saved by that scan as a digest and named by the next scan, which starts reading after the add, as
    the guide says."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1)))
    git = lambda folder: REPO  # noqa: E731
    real, pending = store._locked, [True]

    @contextmanager
    def added_then_lock(state_dir):
        if pending:
            pending.clear()
            assert cli.main(["--state", str(state), "open-repo", "add", REPO]) == 0
        with real(state_dir) as folder:
            yield folder

    monkeypatch.setattr(store, "_locked", added_then_lock)
    assert run(state, config, git=git)[-1]["records"][0]["workspace"]["class"] == "private"
    assert run(state, config, git=git, hour=13)[-1]["records"][0]["workspace"] == {"class": "open", "repo": REPO}
    guide = " ".join((Path(__file__).parents[1] / "docs" / "day-map.md").read_text(encoding="utf-8").split())
    assert "`open-repo add` affects the scans that start reading the transcripts after it" in guide
    assert "`open-repo add` affects only what saves write after it" not in guide

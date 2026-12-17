"""The service's own day-map scan (#917): ticks, catching up, unchanged transcripts, stop, drain and status."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import threading
import time

import httpx
import pytest

from src.daymap import __main__ as cli, loop as loop_module, settings as settings_module
from src.daymap.loop import CATCH_UP_DAYS, ScanLoop, catch_up_days, read_status
from src.daymap.scan import scan
from src.memory import native
from tests.test_daymap_store import enabled, noon, saved
from tests.test_daymap_transcripts import PLANT, _assistant, _user, rows, sid, write

DAY = date(2026, 12, 8)
TOKEN = "x" * 48
_real_open = native.open_regular


class Clock:
    def __init__(self, moment: datetime):
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def make_loop(state: Path, config: Path, clock: Clock, **extra) -> ScanLoop:
    return ScanLoop(state, clock=clock, config_dirs=[config], git=lambda folder: None, **extra)


@pytest.fixture
def opened(monkeypatch):
    """The transcript paths opened (files below a ``projects`` directory), in order."""
    seen: list[Path] = []

    def counting(path, link_check=native.is_link):
        if "projects" in Path(path).parts:
            seen.append(Path(path))
        return _real_open(path, link_check)

    monkeypatch.setattr(native, "open_regular", counting)
    return seen


def _touch(path: Path, moment: datetime) -> None:
    """Give the file the modification time the fake clock says it was last written at."""
    os.utime(path, (moment.timestamp(), moment.timestamp()))


def days_saved(state: Path) -> list[str]:
    return [name[:-5] for name in saved(state)]


def test_missed_day_is_filled_in(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    for back in range(4):
        day = DAY - timedelta(days=back)
        write(config, "-work-a", sid(10 + back), rows(sid(10 + back), at=f"{day}T09"))
    scan(state, 1, noon(DAY - timedelta(days=3)), config_dirs=[config], git=lambda folder: None)
    assert days_saved(state) == [str(DAY - timedelta(days=3))]
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"
    files = saved(state)
    assert days_saved(state) == [str(DAY - timedelta(days=back)) for back in range(3, -1, -1)]
    for back in range(3):  # the days without a running service, each with its own thread
        day = DAY - timedelta(days=back)
        assert "claude:" + sid(10 + back) in {r["thread"] for r in files[f"{day}.json"]["records"]
                                              if r["first"] is not None}
    earliest = files[f"{DAY - timedelta(days=3)}.json"]
    assert earliest["scanned"] == f"{DAY}T12:00:00Z"  # completed after its day ended


def test_catching_up_goes_back_at_most_fourteen_days(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    current = settings_module.load(state)
    assert catch_up_days(state, current, noon(DAY)) == 1  # nothing saved yet
    scan(state, 1, noon(DAY - timedelta(days=20)), config_dirs=[config], git=lambda folder: None)
    old = state / "daymap" / "days" / f"{DAY - timedelta(days=20)}.json"
    kept = old.read_bytes()  # scanned at noon, so unfinished: a scan whose first day is close reads it again
    assert catch_up_days(state, current, noon(DAY)) == CATCH_UP_DAYS + 1 == 15
    make_loop(state, config, Clock(noon(DAY))).tick()
    assert old.read_bytes() == kept  # before the 14 days: never read again, never rewritten
    names = days_saved(state)
    assert str(DAY - timedelta(days=CATCH_UP_DAYS)) in names and str(DAY) in names
    assert str(DAY - timedelta(days=CATCH_UP_DAYS + 1)) not in names
    assert catch_up_days(state, current, noon(DAY - timedelta(days=30))) == 1  # the newest day is ahead


def test_with_the_day_map_disabled_no_transcript_is_opened(tmp_path, opened):
    state, config = tmp_path / "state", tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    state.mkdir()
    listed = []

    class Watched(list):
        def __iter__(self):
            listed.append(True)
            return super().__iter__()

    probe = ScanLoop(state, clock=Clock(noon(DAY)), config_dirs=Watched([config]), git=lambda folder: None)
    assert probe.tick() == "disabled"
    assert not (state / "daymap").exists()  # nothing created either
    enabled(state)
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, False))
    assert probe.tick() == "disabled"
    assert opened == [] and listed == [] and not (state / "daymap" / "days").exists() and read_status(state) is None
    # The same loop follows enable and disable, read at every tick: no restart.
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, True))
    assert probe.tick() == "saved" and opened and listed and days_saved(state) == [str(DAY)]
    opened.clear()
    listed.clear()
    write(config, "-work-a", sid(1), [_user(sid(1), sid(301), f"{DAY}T12:06:00Z", turnOrigin="human")])
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, False))
    assert probe.tick() == "disabled" and opened == [] and listed == []


def _week(config: Path, day: date) -> dict:
    """A prompted thread, a headless one, one waiting for the user and one with subagents."""
    prompted, headless, waiting, helper = sid(1), sid(2), sid(3), sid(4)
    paths = {"prompted": write(config, "-work-a", prompted, rows(prompted, at=f"{day}T09"))}
    t = f"{day}T10:00:00Z"
    paths["headless"] = write(config, "-work-b", headless, [
        _user(headless, sid(201), t, entry="sdk-py", turnOrigin="sdk"),
        _assistant(headless, sid(202), t, "m-h", 9, entry="sdk-cli")])
    lines = rows(waiting, at=f"{day}T08")
    lines[5]["customTitle"] = "🙋 text"
    paths["waiting"] = write(config, "-work-c", waiting, lines)
    paths["helper"] = write(config, "-work-d", helper, rows(helper, at=f"{day}T11"))
    paths["subagent"] = write(config, f"-work-d/{helper}/subagents", helper,
                              [_assistant("agent", sid(401), f"{day}T11:30:00Z", "m-sub", 40)], name="agent-1.jsonl")
    return paths


def test_a_second_tick_over_unchanged_transcripts_opens_none(tmp_path, opened):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    paths = _week(config, DAY)
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    assert service.tick() == "saved"
    first = saved(state)[f"{DAY}.json"]
    assert len(opened) == 5 and first["headless"] == {"sessions": 1, "out_tokens": 9}
    opened.clear()
    clock.moment += timedelta(minutes=5)
    assert service.tick() == "saved"
    assert opened == []
    second = saved(state)[f"{DAY}.json"]
    assert {**second, "scanned": None} == {**first, "scanned": None}
    assert second["scanned"] == f"{DAY}T12:05:00Z"
    write(config, "-work-a", sid(1), [_user(sid(1), sid(301), f"{DAY}T12:06:00Z", turnOrigin="human")])
    clock.moment += timedelta(minutes=5)
    service.tick()
    assert opened == [paths["prompted"]]  # only the changed session is read again
    before = {r["thread"]: r for r in first["records"]}
    after = {r["thread"]: r for r in saved(state)[f"{DAY}.json"]["records"]}
    assert after["claude:" + sid(1)]["prompts"] == before["claude:" + sid(1)]["prompts"] + 1
    assert {t: r for t, r in after.items() if t != "claude:" + sid(1)} == {
        t: r for t, r in before.items() if t != "claude:" + sid(1)}


def test_reused_sessions_give_the_files_of_a_full_read_across_the_day_change(tmp_path, opened):
    """A loop that keeps its memory saves byte for byte what scans without one save."""
    kept, fresh, config = tmp_path / "kept", tmp_path / "fresh", tmp_path / "config"
    enabled(kept)
    settings_module.digest_key(kept)  # created on first use: make it before the copy
    shutil.copytree(kept / "daymap", fresh / "daymap")  # the same settings and digest key
    paths = _week(config, DAY)
    clock = Clock(noon(DAY))
    service = make_loop(kept, config, clock)

    def both():
        service.tick()
        current = settings_module.load(fresh)
        scan(fresh, catch_up_days(fresh, current, clock()), clock(), config_dirs=[config], git=lambda folder: None)

    both()
    late = noon(DAY, 23).timestamp()
    for path in paths.values():
        os.utime(path, (late, late))  # all last written in the day: unchanged from here on
    clock.moment = noon(DAY, 23) + timedelta(minutes=30)
    both()
    added = write(config, "-work-e", sid(5), rows(sid(5), at=f"{DAY + timedelta(days=1)}T05"))  # after the day changed
    clock.moment = noon(DAY + timedelta(days=1), 5) + timedelta(minutes=30)
    _touch(added, clock.moment - timedelta(minutes=1))
    opened.clear()
    both()
    kept_reads = opened[:len(opened) - 6]  # the fresh scan opens all six transcripts after the kept loop
    assert kept_reads == [config / "projects" / "-work-e" / f"{sid(5)}.jsonl"]
    assert saved(kept) == saved(fresh)
    today = saved(kept)[f"{DAY + timedelta(days=1)}.json"]
    carried = {r["thread"]: r for r in today["records"]}
    assert carried["claude:" + sid(3)]["status"] == "needs_user" and carried["claude:" + sid(3)]["first"] is None


class _Lines:
    """A transcript of ``count`` rows that sets ``stop`` once ``after`` of them were read."""

    def __init__(self, stop: threading.Event, after: int, count: int = 5000):
        self.stop, self.after, self.count, self.read = stop, after, count, 0
        self.after_stop = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def readline(self, limit=-1):
        if self.read >= self.count:
            return b""
        self.read += 1
        if self.stop.is_set():
            self.after_stop += 1
        if self.read == self.after:
            self.stop.set()
        return b"{}\n"


def test_a_stopped_scan_ends_within_1000_lines_and_saves_nothing(tmp_path, monkeypatch):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    stop = threading.Event()
    stream = _Lines(stop, after=10)
    monkeypatch.setattr(native, "open_regular", lambda path, link_check=native.is_link: (
        stream if "projects" in Path(path).parts else _real_open(path, link_check)))
    assert make_loop(state, config, Clock(noon(DAY))).tick(stop) == "stopped"
    assert 0 < stream.after_stop <= 1000 and stream.read < stream.count
    assert not (state / "daymap" / "days").exists() and read_status(state) is None


def _endless(reading: threading.Event, endless: dict):
    """``open_regular`` whose transcripts never end while ``endless["on"]``, one row per half millisecond."""
    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def readline(self, limit=-1):
            reading.set()
            time.sleep(0.0005)
            return b"{}\n"

    def open_regular(path, link_check=native.is_link):
        if endless["on"] and "projects" in Path(path).parts:
            return Stream()
        return _real_open(path, link_check)
    return open_regular


def fake_runtime(port):
    from mcp.server.fastmcp import FastMCP
    return FastMCP("test", host="127.0.0.1", port=port, stateless_http=True, json_response=True), None


async def _until(condition, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.02)
    return condition()


def _today_rows(config: Path, now: datetime) -> str:
    today = settings_module.Settings(timezone="UTC").day_of(now)
    start = settings_module.Settings(timezone="UTC").bounds(today)[0] + timedelta(minutes=1)
    lines = rows(sid(1), at=start.strftime("%Y-%m-%dT%H"))
    for row in lines:
        if "timestamp" in row:
            row["timestamp"] = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    write(config, "-work-a", sid(1), lines)
    return str(today)


@pytest.mark.asyncio
async def test_the_service_drains_while_a_scan_runs_and_scans_again_after_resume(tmp_path, monkeypatch):
    from src.daemon.app import create_app
    state, config, now = enabled(tmp_path / "service"), tmp_path / "config", datetime.now(timezone.utc)
    today = _today_rows(config, now)
    reading, endless = threading.Event(), {"on": True}
    monkeypatch.setattr(native, "open_regular", _endless(reading, endless))
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [config])
    app = create_app(state, TOKEN, runtime_loader=fake_runtime)
    service = app.state.service
    service.daymap.clock = lambda: now  # the day the rows were written for, even across 04:00 UTC
    headers = {"Authorization": "Bearer " + TOKEN}
    async with app.router.lifespan_context(app):
        assert await _until(lambda: service.state == "ready")
        assert await _until(reading.is_set)  # the first tick runs once the service is ready
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            assert (await http.post("/admin/drain", headers=headers)).json()["state"] == "draining"
            assert await _until(lambda: not service.daymap.alive, 5.0)
            assert not (state / "daymap" / "days").exists() and read_status(state) is None
            endless["on"] = False
            await http.post("/admin/resume", headers=headers)
            assert await _until(lambda: (state / "daymap" / "days" / f"{today}.json").is_file())
        assert await _until(lambda: read_status(state) is not None)
        assert read_status(state)["error"] is None and service.daymap.alive
    assert not service.daymap.alive


@pytest.mark.asyncio
async def test_the_service_shuts_down_within_its_deadline_while_a_scan_runs(tmp_path, monkeypatch):
    from src.daemon.app import create_app
    state, config = enabled(tmp_path / "service"), tmp_path / "config"
    _today_rows(config, datetime.now(timezone.utc))
    reading = threading.Event()
    monkeypatch.setattr(native, "open_regular", _endless(reading, {"on": True}))
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [config])
    app = create_app(state, TOKEN, runtime_loader=fake_runtime)
    started = None
    async with app.router.lifespan_context(app):
        assert await _until(reading.is_set)
        started = time.monotonic()
    assert time.monotonic() - started < 10 and not app.state.service.daymap.alive
    assert not (state / "daymap" / "days").exists()


def test_errors_leave_only_their_class_in_the_state_directory_and_the_log(tmp_path, monkeypatch, capsys):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, f"-work-{PLANT}", sid(1), rows(sid(1), at=f"{DAY}T09"))
    hidden = write(config, f"-work-{PLANT}", sid(2), rows(sid(2), at=f"{DAY}T10"))

    def refusing(path, link_check=native.is_link):
        if Path(path) == hidden:
            raise PermissionError(13, f"Permission denied {PLANT}", str(path))
        return _real_open(path, link_check)

    monkeypatch.setattr(native, "open_regular", refusing)
    escaped = []
    monkeypatch.setattr(threading, "excepthook", lambda args: escaped.append(args))
    handler = logging.FileHandler(state / "service.log", encoding="utf-8")
    root = logging.getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(logging.DEBUG)
    try:
        clock = Clock(noon(DAY))
        assert make_loop(state, config, clock).tick() == "saved"
        assert saved(state)[f"{DAY}.json"]["unreadable"] == 1

        def failing(*args, **kwargs):
            raise OSError(13, f"denied {PLANT}", f"/work/{PLANT}")
        monkeypatch.setattr(loop_module, "scan", failing)
        threaded = make_loop(state, config, clock, interval=3600)
        threaded.start()
        assert _wait(lambda: (read_status(state) or {}).get("error") == "PermissionError")
        threaded.stop()
        assert _wait(lambda: not threaded.alive)
        broken = make_loop(state, config, clock)
        monkeypatch.setattr(broken, "tick", lambda stop=None: (_ for _ in ()).throw(RuntimeError(PLANT)))
        broken.start()
        assert _wait(lambda: not broken.alive)
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
        handler.close()
    log = (state / "service.log").read_text(encoding="utf-8")
    assert "Day map scan failed: PermissionError" in log and "Day map loop ended: RuntimeError" in log
    assert escaped == []
    output = capsys.readouterr()
    assert PLANT not in output.out + output.err
    for path in state.rglob("*"):
        if path.is_file():
            assert PLANT not in path.read_text(encoding="utf-8", errors="replace"), path.name


def _wait(condition, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def test_status_shows_the_last_scan(tmp_path, capsys):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    assert cli.main(["--state", str(state), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["last_scan"] is None
    make_loop(state, config, Clock(noon(DAY))).tick()
    assert cli.main(["--state", str(state), "status"]) == 0
    shown = json.loads(capsys.readouterr().out)["last_scan"]
    assert set(shown) == {"at", "seconds", "error"} and shown["at"] == f"{DAY}T12:00:00Z" and shown["error"] is None
    (state / "daymap" / loop_module.STATUS_FILE).write_text(json.dumps({**shown, "note": PLANT}), encoding="utf-8")
    assert read_status(state) is None  # not in its closed form: shown as no scan, never repeated
    (state / "daymap" / loop_module.STATUS_FILE).write_text(json.dumps({**shown, "error": "a b"}), encoding="utf-8")
    assert read_status(state) is None
    (state / "daymap" / loop_module.STATUS_FILE).unlink()
    (state / "daymap" / loop_module.STATUS_FILE).mkdir()  # a directory holds its name: no scan shown
    assert read_status(state) is None
    assert cli.main(["--state", str(state), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["last_scan"] is None


def test_a_started_loop_starts_once_and_ticks_at_once(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    ticks = []
    service = ScanLoop(state, interval=3600)  # stubbed on the instance: no other loop of the process reaches it
    monkeypatch.setattr(service, "tick", lambda stop=None: ticks.append(stop) or "disabled")
    service.start()
    service.start()
    assert _wait(lambda: len(ticks) == 1)
    first = service._thread
    service.start()  # running and not stopped: nothing changes
    assert service._thread is first
    service.stop()
    service.start()  # a readiness after a drain starts nothing: only a resume ends the drain
    assert service._thread is first
    service.resume()  # a new thread, which ticks at once
    assert _wait(lambda: len(ticks) == 2) and service._thread is not first
    service.stop()
    assert _wait(lambda: not service.alive)
    assert ticks[0] is not ticks[1] and all(stop.is_set() for stop in ticks)


def test_a_closed_loop_never_starts_again(tmp_path, monkeypatch):
    """The service shuts down before its runtime is ready: the readiness that follows starts nothing."""
    ticks = []
    service = ScanLoop(tmp_path, interval=3600)
    monkeypatch.setattr(service, "tick", lambda stop=None: ticks.append(stop) or "disabled")
    service.close()
    service.start()
    assert not service.alive and ticks == []


@pytest.mark.asyncio
async def test_a_service_stopped_before_it_was_ready_does_not_wait_for_the_loop(tmp_path):
    from src.daemon.app import create_app

    def slow_runtime(port):
        time.sleep(0.3)  # ready only after the shutdown began
        return fake_runtime(port)

    app = create_app(tmp_path / "service", TOKEN, runtime_loader=slow_runtime)
    async with app.router.lifespan_context(app):
        started = time.monotonic()
    assert time.monotonic() - started < 10 and not app.state.service.daymap.alive


REPO = "github.com/owner/name"


def test_a_session_is_read_again_once_the_open_repositories_change(tmp_path, opened):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    service = ScanLoop(state, clock=Clock(noon(DAY)), config_dirs=[config], git=lambda folder: REPO)
    service.tick()
    assert saved(state)[f"{DAY}.json"]["records"][0]["workspace"]["class"] == "private"
    opened.clear()
    settings_module.update(state, lambda s: settings_module.with_repository(s, REPO, present=True))
    service.clock.moment += timedelta(minutes=5)
    service.tick()
    assert opened == [path]  # the memory is dropped with the old open list
    assert saved(state)[f"{DAY}.json"]["records"][0]["workspace"] == {"class": "open", "repo": REPO}


def test_a_session_whose_file_could_not_be_opened_is_read_and_counted_at_every_tick(tmp_path, monkeypatch):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    hidden = write(config, "-work-a", sid(2), rows(sid(2), at=f"{DAY}T10"))
    tried = []

    def refusing(path, link_check=native.is_link):
        if Path(path) == hidden:
            tried.append(path)
            raise PermissionError(13, "Permission denied")
        return _real_open(path, link_check)

    monkeypatch.setattr(native, "open_regular", refusing)
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    for tick in range(2):
        service.tick()
        clock.moment += timedelta(minutes=5)
        assert len(tried) == tick + 1 and saved(state)[f"{DAY}.json"]["unreadable"] == 1


def _long_line_transcript(config: Path) -> Path:
    lines = rows(sid(1), at=f"{DAY}T09")
    return write(config, "-work-a", sid(1), [b"x" * 20000 + b"\n"] + lines[:3] + [b"y" * 19999 + b"\n"] + lines[3:])


def test_rows_after_an_over_long_line_are_read(tmp_path, monkeypatch):
    from src.daymap import transcripts
    from src.daymap.transcripts import Reader
    config, plain = tmp_path / "config", tmp_path / "plain"
    _long_line_transcript(config)
    write(plain, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    longest = max(len(line) for line in plain.joinpath("projects", "-work-a", f"{sid(1)}.jsonl").read_bytes().splitlines())
    monkeypatch.setattr(transcripts, "MAX_LINE_BYTES", longest + 1)  # each filler line is read in several parts
    utc = settings_module.Settings(timezone="UTC")
    long_read = Reader(utc, [config], b"k" * 32, git=lambda folder: None).read(DAY)
    plain_read = Reader(utc, [plain], b"k" * 32, git=lambda folder: None).read(DAY)
    assert plain_read.threads and long_read.threads == plain_read.threads


def test_a_stop_inside_an_over_long_line_ends_the_read(tmp_path, monkeypatch):
    from src.daymap import transcripts
    path = write(tmp_path, "-work-a", sid(1), [b"x" * 20000 + b"\n", b"{}\n"])
    monkeypatch.setattr(transcripts, "MAX_LINE_BYTES", 4)  # 4,000 parts of 5 bytes
    stop, parts = threading.Event(), []

    class Counted:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()
            return False

        def readline(self, limit=-1):
            parts.append(limit)
            if len(parts) == 3:
                stop.set()
            return self.stream.readline(limit)

    monkeypatch.setattr(native, "open_regular", lambda p, link_check=native.is_link: Counted(_real_open(p, link_check)))
    with pytest.raises(transcripts.Stopped):
        list(transcripts._rows(path, stop=stop))
    assert len(parts) == transcripts.STOP_EVERY  # stopped at the next check, inside the long line


def test_a_session_read_again_looks_its_folder_up_again(tmp_path, monkeypatch):
    """The service runs for days: a changed transcript gets the folder's current origin, as a fresh scan would."""
    import subprocess
    from src.daymap import records
    from tests.test_daymap_transcripts import _git_repository
    state, config, folder = enabled(tmp_path / "state"), tmp_path / "config", tmp_path / "repo"
    folder.mkdir()
    _git_repository(monkeypatch, folder, "https://github.com/owner/first.git")  # no inherited GIT_DIR
    lines = rows(sid(1), at=f"{DAY}T09")
    lines[0]["cwd"] = str(folder)
    write(config, "-work-a", sid(1), lines)
    clock = Clock(noon(DAY))
    service = ScanLoop(state, clock=clock, config_dirs=[config])  # the real, cached git lookup
    service.tick()
    key = settings_module.digest_key(state)
    first = saved(state)[f"{DAY}.json"]["records"][0]["workspace"]
    assert first == records.private_place(key, "github.com/owner/first")
    subprocess.run(["git", "-C", str(folder), "remote", "set-url", "origin", "https://github.com/owner/second.git"],
                   check=True, capture_output=True)
    write(config, "-work-a", sid(1), [_user(sid(1), sid(301), f"{DAY}T12:06:00Z", turnOrigin="human")])
    clock.moment += timedelta(minutes=5)
    service.tick()
    assert saved(state)[f"{DAY}.json"]["records"][0]["workspace"] == records.private_place(key, "github.com/owner/second")


def test_a_stop_after_the_read_saves_nothing(tmp_path, monkeypatch):
    from src.daymap.transcripts import Reader
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    stop, read_days = threading.Event(), Reader.read_days

    def read_then_stop(self, spans):
        try:
            return read_days(self, spans)
        finally:
            stop.set()  # the drain arrives once every transcript was read

    monkeypatch.setattr(Reader, "read_days", read_then_stop)
    assert make_loop(state, config, Clock(noon(DAY))).tick(stop) == "stopped"
    assert not (state / "daymap" / "days").exists()


def test_a_scan_that_saved_nothing_leaves_the_memory_as_it_was(tmp_path, monkeypatch, opened):
    from src.daymap import store
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    save = store.save

    def failing(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "save", failing)
    assert service.tick() == "failed" and read_status(state)["error"] == "OSError"
    monkeypatch.setattr(store, "save", save)
    opened.clear()
    clock.moment += timedelta(minutes=5)
    assert service.tick() == "saved"
    assert opened == [path]  # not completed, so not remembered: read again


def test_a_day_the_memory_lacks_is_read_when_an_unchanged_file_reaches_into_it(tmp_path, opened):
    """An unchanged transcript modified after a day's start is read for that day, never assumed empty."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    tomorrow = DAY + timedelta(days=1)
    path = write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09") + rows(sid(1), at=f"{tomorrow}T09",
                                                                                     uuid_prefix="11111111"))
    _touch(path, noon(tomorrow, 9) + timedelta(minutes=30))  # last written after tomorrow's start
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    service.tick()
    opened.clear()
    clock.moment = noon(tomorrow)
    service.tick()
    assert opened == [path]  # the file is newer than tomorrow's start: no assumption
    record = saved(state)[f"{tomorrow}.json"]["records"][0]
    assert record["first"] == f"{tomorrow}T09:00:00Z" and record["prompts"] > 0


def test_a_broken_newest_day_never_stops_the_days_after_it(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    for back in range(4):
        day = DAY - timedelta(days=back)
        write(config, "-work-a", sid(10 + back), rows(sid(10 + back), at=f"{day}T09"))
    scan(state, 1, noon(DAY - timedelta(days=3)), config_dirs=[config], git=lambda folder: None)
    broken = state / "daymap" / "days" / f"{DAY - timedelta(days=3)}.json"
    broken.write_text("{}", encoding="utf-8")  # a hand edit, or another schema
    current = settings_module.load(state)
    assert catch_up_days(state, current, noon(DAY)) == 3  # from the day after it
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"
    assert days_saved(state) == [str(DAY - timedelta(days=back)) for back in range(3, -1, -1)]
    assert broken.read_text(encoding="utf-8") == "{}"  # left as it is
    assert make_loop(state, config, Clock(noon(DAY) + timedelta(minutes=5))).tick() == "saved"  # and stays so


def test_a_changed_transcript_leaves_its_unchanged_subagent_files_unopened(tmp_path, opened):
    from src.daymap.transcripts import Reader
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    paths = _week(config, DAY)
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    helper = "claude:" + sid(4)

    def tick() -> list:
        opened.clear()
        clock.moment += timedelta(minutes=5)
        service.tick()
        return list(opened)

    def tokens() -> int:
        return {r["thread"]: r for r in saved(state)[f"{DAY}.json"]["records"]}[helper]["out_tokens"]

    tick()
    before = tokens()
    assert tick() == []  # the session is taken from memory, its subagent file carried along
    for minute in (1, 2):  # twice: a subagent map taken from memory is kept for the next tick too
        write(config, "-work-d", sid(4), [_user(sid(4), sid(400 + minute), f"{DAY}T12:0{minute}:00Z",
                                                turnOrigin="human")])
        assert tick() == [paths["helper"]]  # read again, its unchanged subagent file is not
    fresh = Reader(settings_module.load(state), [config], settings_module.digest_key(state),
                   git=lambda folder: None).read(DAY)
    assert tokens() == before == {r["thread"]: r for r in fresh.threads}[helper]["out_tokens"]
    write(config, f"-work-d/{sid(4)}/subagents", sid(4),
          [_assistant("agent", sid(403), f"{DAY}T12:03:00Z", "m-sub", 90)], name="agent-1.jsonl")
    # A changed subagent file reads its session again, the main transcript first; its largest count is now 90.
    assert tick() == [paths["helper"], paths["subagent"]] and tokens() == before + 50


def test_a_subagent_file_that_could_not_be_opened_is_read_and_counted_at_every_tick(tmp_path, monkeypatch):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    paths = _week(config, DAY)
    tried = []

    def refusing(path, link_check=native.is_link):
        if Path(path) == paths["subagent"]:
            tried.append(path)
            raise PermissionError(13, "Permission denied")
        return _real_open(path, link_check)

    monkeypatch.setattr(native, "open_regular", refusing)
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    for tick in range(2):
        service.tick()
        clock.moment += timedelta(minutes=5)
        assert len(tried) == tick + 1 and saved(state)[f"{DAY}.json"]["unreadable"] == 1


def test_catching_up_passes_a_newest_day_that_cannot_be_opened(tmp_path, monkeypatch):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    scan(state, 1, noon(DAY - timedelta(days=2)), config_dirs=[config], git=lambda folder: None)
    held = state / "daymap" / "days" / f"{DAY - timedelta(days=2)}.json"

    def refusing(path, link_check=native.is_link):
        if Path(path) == held:
            raise PermissionError(13, "Permission denied")  # another program holds it, on Windows
        return _real_open(path, link_check)

    monkeypatch.setattr(native, "open_regular", refusing)
    assert catch_up_days(state, settings_module.load(state), noon(DAY)) == 2
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"
    assert str(DAY - timedelta(days=1)) in days_saved(state) and str(DAY) in days_saved(state)


def test_an_unchanged_subagent_file_is_read_for_a_day_the_memory_lacks(tmp_path, opened):
    from src.daymap.transcripts import Reader
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    tomorrow, helper = DAY + timedelta(days=1), sid(4)
    write(config, "-work-d", helper, rows(helper, at=f"{DAY}T11"))
    sub = write(config, f"-work-d/{helper}/subagents", helper,
                [_assistant("agent", sid(401), f"{DAY}T11:30:00Z", "m-sub", 40),
                 _assistant("agent", sid(402), f"{tomorrow}T09:30:00Z", "m-next", 70)], name="agent-1.jsonl")
    main = config / "projects" / "-work-d" / f"{helper}.jsonl"
    _touch(main, noon(DAY, 11) + timedelta(minutes=30))
    _touch(sub, noon(tomorrow, 9) + timedelta(minutes=30))  # unchanged from here on
    clock = Clock(noon(DAY))
    service = make_loop(state, config, clock)
    service.tick()
    write(config, "-work-d", helper, rows(helper, at=f"{tomorrow}T09", uuid_prefix="22222222"))
    _touch(main, noon(tomorrow, 9) + timedelta(minutes=40))
    clock.moment = noon(tomorrow)
    opened.clear()
    service.tick()
    assert sub in opened  # unchanged, it reaches into tomorrow, which the memory never saw
    fresh = Reader(settings_module.load(state), [config], settings_module.digest_key(state),
                   git=lambda folder: None).read(tomorrow)
    record = {r["thread"]: r for r in saved(state)[f"{tomorrow}.json"]["records"]}["claude:" + helper]
    assert record["out_tokens"] == fresh.threads[0]["out_tokens"] and record["out_tokens"] >= 70


def test_a_clock_far_ahead_of_the_newest_day_scans_nothing(tmp_path):
    """A clock set a year ahead would save a day in the future and prune the history before it (#952)."""
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    scan(state, 1, noon(DAY), config_dirs=[config], git=lambda folder: None)
    before = saved(state)
    ahead = DAY + timedelta(days=loop_module.CLOCK_JUMP_DAYS + 1)
    with pytest.raises(loop_module.ClockAhead):
        catch_up_days(state, settings_module.load(state), noon(ahead))
    assert make_loop(state, config, Clock(noon(ahead))).tick() == "failed"
    assert saved(state) == before and read_status(state)["error"] == "ClockAhead"
    near = DAY + timedelta(days=loop_module.CLOCK_JUMP_DAYS)
    assert make_loop(state, config, Clock(noon(near))).tick() == "saved"
    assert str(near) in days_saved(state) and str(DAY) in days_saved(state)


def test_a_directory_named_as_the_newest_day_never_stalls_catching_up(tmp_path):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    scan(state, 1, noon(DAY - timedelta(days=2)), config_dirs=[config], git=lambda folder: None)
    stray = state / "daymap" / "days" / f"{DAY - timedelta(days=1)}.json"
    stray.mkdir()  # never written by the day map: an outside change
    assert catch_up_days(state, settings_module.load(state), noon(DAY)) == 1  # from the day after it
    for minutes in (0, 5):  # and so at every tick, not only the first
        assert make_loop(state, config, Clock(noon(DAY) + timedelta(minutes=minutes))).tick() == "saved"
    assert (state / "daymap" / "days" / f"{DAY}.json").is_file() and stray.is_dir()


def test_enabling_again_leaves_the_days_the_map_was_disabled_unsaved(tmp_path, capsys):
    state, config, first = tmp_path / "state", tmp_path / "config", DAY - timedelta(days=5)
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", noon(first)))
    assert settings_module.load(state).enabled_on == str(first)
    for back in range(6):
        day = DAY - timedelta(days=back)
        write(config, "-work-a", sid(10 + back), rows(sid(10 + back), at=f"{day}T09"))
    service = make_loop(state, config, Clock(noon(first)))
    assert service.tick() == "saved"
    kept = (state / "daymap" / "days" / f"{first}.json").read_bytes()  # scanned at noon: unfinished
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, False))
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", noon(DAY)))
    assert settings_module.load(state).enabled_on == str(DAY)
    service.clock.moment = noon(DAY)
    assert catch_up_days(state, settings_module.load(state), noon(DAY)) == 1
    assert service.tick() == "saved"
    assert days_saved(state) == [str(first), str(DAY)]  # the four days in between stay unsaved
    assert (state / "daymap" / "days" / f"{first}.json").read_bytes() == kept  # its rest is not read either
    # Enabling while enabled keeps the day: changing the zone never shortens the catch-up.
    settings_module.update(state, lambda s: settings_module.enable(s, "Europe/Madrid", noon(DAY + timedelta(days=3))))
    assert settings_module.load(state).enabled_on == str(DAY)
    # A long disable is no clock jump: the newest saved day is old, the day of the enable is not.
    later = DAY + timedelta(days=loop_module.CLOCK_JUMP_DAYS + 10)
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, False))
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", noon(later)))
    assert catch_up_days(state, settings_module.load(state), noon(later)) == 1
    other = tmp_path / "other"
    other.mkdir()
    before = datetime.now(timezone.utc)
    assert cli.main(["--state", str(other), "enable", "--timezone", "UTC"]) == 0  # the command records it
    after = datetime.now(timezone.utc)
    utc = settings_module.Settings(timezone="UTC")
    assert settings_module.load(other).enabled_on in {str(utc.day_of(before)), str(utc.day_of(after))}
    capsys.readouterr()


def test_one_settings_snapshot_plans_and_reads_the_days(tmp_path, monkeypatch):
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    loads, real = [], settings_module.load
    monkeypatch.setattr(settings_module, "load", lambda where: loads.append(where) or real(where))
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"
    assert len(loads) == 1  # a zone changed after it cannot shift the days the scan reads


def test_a_drain_while_the_save_waits_for_the_lock_saves_nothing(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from src.daymap import store
    state, config = enabled(tmp_path / "state"), tmp_path / "config"
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T09"))
    stop, locked = threading.Event(), store._locked

    @contextmanager
    def drained_while_waiting(where):
        stop.set()  # the drain arrives while another holder keeps the lock
        with locked(where) as folder:
            yield folder

    monkeypatch.setattr(store, "_locked", drained_while_waiting)
    assert make_loop(state, config, Clock(noon(DAY))).tick(stop) == "stopped"
    assert not (state / "daymap" / "days").exists() and read_status(state) is None


@pytest.mark.asyncio
async def test_a_drain_before_readiness_holds_the_scan_until_resume(tmp_path):
    from src.daemon.app import create_app
    release = threading.Event()

    def blocked_runtime(port):
        release.wait(10)  # the runtime loads while the drain arrives
        return fake_runtime(port)

    app = create_app(tmp_path / "service", TOKEN, runtime_loader=blocked_runtime)
    service = app.state.service
    headers = {"Authorization": "Bearer " + TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            assert (await http.post("/admin/drain", headers=headers)).json()["state"] == "draining"
            release.set()
            assert await _until(lambda: service.transport is not None)
            await asyncio.sleep(0.2)
            assert not service.daymap.alive  # readiness kept the drain
            await http.post("/admin/resume", headers=headers)
            assert await _until(lambda: service.daymap.alive)
    assert not service.daymap.alive


def test_a_lookup_git_did_not_answer_in_time_is_asked_again_at_the_next_tick(tmp_path, opened):
    from src.daymap import records, transcripts
    state, config, folder = enabled(tmp_path / "state", REPO), tmp_path / "config", str(tmp_path / "repo")
    lines = rows(sid(1), at=f"{DAY}T09")
    lines[0]["cwd"] = folder
    path = write(config, "-work-a", sid(1), lines)
    asked = []

    def git(where):
        asked.append(where)
        return transcripts.TIMED_OUT if len(asked) == 1 else REPO

    clock = Clock(noon(DAY))
    service = ScanLoop(state, clock=clock, config_dirs=[config], git=git)
    service.tick()
    key = settings_module.digest_key(state)
    assert saved(state)[f"{DAY}.json"]["records"][0]["workspace"] == records.private_place(key, folder)
    for expected in ([path], []):  # read again once, then kept with the answer that came
        opened.clear()
        clock.moment += timedelta(minutes=5)
        service.tick()
        assert opened == expected
        assert saved(state)[f"{DAY}.json"]["records"][0]["workspace"] == {"class": "open", "repo": REPO}


def test_git_origin_answers_timed_out_when_git_does_not_answer(tmp_path, monkeypatch):
    import subprocess
    from src.daymap import transcripts

    def hanging(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    monkeypatch.setattr(transcripts.subprocess, "run", hanging)
    assert transcripts._git_origin.__wrapped__(str(tmp_path)) is transcripts.TIMED_OUT


@pytest.mark.asyncio
async def test_a_drain_and_a_resume_before_readiness_leave_the_scan_to_readiness(tmp_path):
    from src.daemon.app import create_app
    release = threading.Event()

    def blocked_runtime(port):
        release.wait(10)
        return fake_runtime(port)

    app = create_app(tmp_path / "service", TOKEN, runtime_loader=blocked_runtime)
    service = app.state.service
    headers = {"Authorization": "Bearer " + TOKEN}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as http:
            await http.post("/admin/drain", headers=headers)
            await http.post("/admin/resume", headers=headers)  # the controller resumes after a failed stop
            release.set()
            assert await _until(lambda: service.transport is not None)
            assert await _until(lambda: service.daymap.alive)  # the drain ended: readiness starts the scan
    assert not service.daymap.alive


def test_a_first_tick_saves_the_days_since_the_map_was_enabled(tmp_path):
    """Enabled while the service was off, nothing saved yet: the days since ``enabled_on`` are filled in."""
    state, config, first = tmp_path / "state", tmp_path / "config", DAY - timedelta(days=3)
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", noon(first)))
    for back in range(5):
        day = DAY - timedelta(days=back)
        write(config, "-work-a", sid(10 + back), rows(sid(10 + back), at=f"{day}T09"))
    assert catch_up_days(state, settings_module.load(state), noon(DAY)) == 4
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"
    assert days_saved(state) == [str(DAY - timedelta(days=back)) for back in range(3, -1, -1)]
    long_ago = tmp_path / "long-ago"  # enabled long before the first tick: still at most 14 days back
    settings_module.update(long_ago, lambda s: settings_module.enable(s, "UTC", noon(DAY - timedelta(days=20))))
    assert catch_up_days(long_ago, settings_module.load(long_ago), noon(DAY)) == CATCH_UP_DAYS + 1
    too_long = noon(DAY + timedelta(days=loop_module.CLOCK_JUMP_DAYS - 20 + 1))  # 31 days after enabled_on
    with pytest.raises(loop_module.ClockAhead):
        catch_up_days(long_ago, settings_module.load(long_ago), too_long)


def test_a_day_before_enabled_on_is_never_scanned(tmp_path):
    """A clock set back gives a today before ``enabled_on``."""
    state, config = tmp_path / "state", tmp_path / "config"
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", noon(DAY)))
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY - timedelta(days=1)}T09"))
    earlier = DAY - timedelta(days=1)
    with pytest.raises(loop_module.BeforeEnabled):
        catch_up_days(state, settings_module.load(state), noon(earlier))
    assert make_loop(state, config, Clock(noon(earlier))).tick() == "failed"
    assert not (state / "daymap" / "days").exists() and read_status(state)["error"] == "BeforeEnabled"
    write(config, "-work-a", sid(2), rows(sid(2), at=f"{DAY}T09"))
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"  # a saved newest day changes nothing
    assert make_loop(state, config, Clock(noon(earlier))).tick() == "failed"
    assert days_saved(state) == [str(DAY)] and read_status(state)["error"] == "BeforeEnabled"


def test_a_zone_further_west_waits_for_enabled_on_and_keeps_it(tmp_path):
    """Enabled in UTC at 05:00, then given Los Angeles, where it is still the evening before: the ticks
    wait for ``enabled_on``, which stays, so a later change back east opens no day before the enable."""
    state, config = tmp_path / "state", tmp_path / "config"
    enabled_at = datetime(DAY.year, DAY.month, DAY.day, 5, tzinfo=timezone.utc)
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", enabled_at))
    west = "America/Los_Angeles"
    settings_module.update(state, lambda s: settings_module.enable(s, west, enabled_at + timedelta(minutes=2)))
    assert settings_module.load(state).enabled_on == str(DAY)
    write(config, "-work-a", sid(1), rows(sid(1), at=f"{DAY}T13"))  # 05:00 in Los Angeles
    service = make_loop(state, config, Clock(enabled_at + timedelta(minutes=90)))  # 22:30 the evening before
    assert service.tick() == "failed" and read_status(state)["error"] == "BeforeEnabled"
    assert not (state / "daymap" / "days").exists()
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", enabled_at + timedelta(minutes=3)))
    assert settings_module.load(state).enabled_on == str(DAY)  # back east: still the day of the enable
    settings_module.update(state, lambda s: settings_module.enable(s, west, enabled_at + timedelta(minutes=4)))
    service.clock.moment = datetime(DAY.year, DAY.month, DAY.day, 14, tzinfo=timezone.utc)  # 06:00 there
    assert service.tick() == "saved" and days_saved(state) == [str(DAY)]


def test_enabling_again_while_a_tick_reads_saves_no_day_before_the_new_day(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from src.daymap import store
    state, config, first = tmp_path / "state", tmp_path / "config", DAY - timedelta(days=3)
    settings_module.update(state, lambda s: settings_module.enable(s, "UTC", noon(first)))
    for back in range(4):
        day = DAY - timedelta(days=back)
        write(config, "-work-a", sid(10 + back), rows(sid(10 + back), at=f"{day}T09"))
    locked = store._locked

    @contextmanager
    def enabled_again_while_reading(where):
        settings_module.update(where, lambda s: settings_module.replace_enabled(s, False))
        settings_module.update(where, lambda s: settings_module.enable(s, "UTC", noon(DAY)))
        with locked(where) as folder:
            yield folder

    with monkeypatch.context() as patch:
        patch.setattr(store, "_locked", enabled_again_while_reading)
        assert make_loop(state, config, Clock(noon(DAY))).tick() == "failed"
    assert not (state / "daymap" / "days").exists() and read_status(state)["error"] == "SettingsError"
    assert settings_module.load(state).enabled_on == str(DAY)
    assert make_loop(state, config, Clock(noon(DAY))).tick() == "saved"
    assert days_saved(state) == [str(DAY)]
    # A deliberate backfill from the command line still reaches the days before enabled_on.
    scan(state, 4, noon(DAY), config_dirs=[config], git=lambda folder: None)
    assert days_saved(state) == [str(DAY - timedelta(days=back)) for back in range(3, -1, -1)]

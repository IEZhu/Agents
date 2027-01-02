"""Durable timers (#878): requests, the store, firing by the wall clock, waits, the command that waits and the tools."""
import asyncio
from contextlib import closing, contextmanager
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

import httpx
import pytest
import uvicorn

from src import mac_notification
from src.daemon import app as daemon_app
from src.daemon.app import create_app
import src.server as server
from src.daemon.workspaces import WorkspaceRegistry, directory_mark
from src.watch import __main__ as command
from src.watch import models, service as service_module, store
from src.watch.models import WatchError
from src.watch.service import Project, WatchService
from tests.service_ready import service_ready
from tests.test_artifact_mcp import rpc, value

TOKEN = "t" * 43
START = 1_800_000_000.0  # 2027-01-15T08:00:00Z
PLACES = tempfile.TemporaryDirectory(prefix="agents-watch-")
HERE, THERE = (Project(str(Path(PLACES.name) / name)) for name in ("here", "there"))
for place in (HERE, THERE):
    Path(place.root).mkdir()


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def timers(tmp_path, clock):
    return started(tmp_path, clock)


def started(tmp_path, clock, **options):
    service = WatchService(tmp_path / "watch", clock=clock, **options)
    service.start()
    return service


async def made(timers, purpose="look at the build", seconds=60, workspace=HERE, **fields):
    return (await timers.create(workspace, purpose=purpose, due_in_seconds=seconds, **fields))[0]


async def states(timers, workspace=HERE):
    return [(watch["purpose"], watch["state"]) for watch in (await timers.listing(workspace, state="all"))["watches"]]


# Requests

@pytest.mark.parametrize("fields, moment", [
    ({"due_in_seconds": 1}, START + 1),
    ({"due_in_seconds": 90.5}, START + 90.5),
    ({"due_in_seconds": models.MAX_SECONDS}, START + models.MAX_SECONDS),
    ({"due_at": "2027-01-15T09:30:00+01:00"}, START + 1800),
    ({"due_at": " 2027-01-15T08:30:00Z "}, START + 1800),
])
def test_a_time_is_read_from_an_offset_time_or_from_seconds(fields, moment):
    assert models.due(START, **fields) == moment


@pytest.mark.parametrize("fields, said", [
    ({}, "exactly one"), ({"due_at": "2027-01-15T09:30:00Z", "due_in_seconds": 5}, "exactly one"),
    ({"due_in_seconds": 0}, "has passed"), ({"due_in_seconds": -5}, "has passed"),
    ({"due_in_seconds": float("nan")}, "has passed"), ({"due_in_seconds": float("inf")}, "at most 366 days"),
    ({"due_in_seconds": models.MAX_SECONDS + 1}, "at most 366 days"), ({"due_in_seconds": True}, "must be a number"),
    ({"due_in_seconds": "60"}, "must be a number"), ({"due_at": "0001-01-01T00:00:00"}, "ISO 8601|has passed"),
    ({"due_at": "2027-01-15T08:00:00Z"}, "2027-01-15T08:00:00Z"), ({"due_at": "tomorrow"}, "ISO 8601"),
    ({"due_at": 5}, "ISO 8601"), ({"due_at": "2029-01-15T08:00:00Z"}, "at most 366 days"),
])
def test_a_time_that_names_no_moment_ahead_is_refused(fields, said):
    with pytest.raises(WatchError, match=said) as refusal:
        models.due(START, **fields)
    assert refusal.value.code == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize("fields, said", [
    ({"purpose": None}, "purpose is required"), ({"purpose": " \n "}, "purpose is required"),
    ({"purpose": "p" * 501}, "at most 500"), ({"purpose": "ring\x1b[2J"}, "cannot be printed"),
    ({"purpose": 5}, "must be text"), ({"task_id": "t" * 201}, "at most 200"),
    ({"node": "step"}, "give task_id too"), ({"operation_id": ["x"]}, "must be text"),
    ({"due_in_seconds": float("nan")}, "has passed"), ({"due_in_seconds": {"minutes": 1}}, "must be a number"),
])
async def test_a_field_that_cannot_be_kept_is_refused_and_nothing_is_stored(timers, fields, said):
    with pytest.raises(WatchError, match=said):
        await timers.create(HERE, **{"purpose": "look", "due_in_seconds": 60, **fields})
    assert await states(timers) == []


@pytest.mark.parametrize("ids", [[], "", ["x"], [5], None, {"a": 1}, [str(uuid.uuid4()) for _ in range(21)]])
def test_only_the_ids_that_the_service_gave_out_are_read(ids):
    with pytest.raises(WatchError):
        models.identifiers(ids)


def test_an_id_is_read_once_in_any_spelling():
    one = str(uuid.uuid4())
    assert models.identifiers([one.upper(), one, "{" + one + "}"]) == models.identifiers(one) == [one]


def test_an_answer_names_no_moment_that_is_still_to_come():
    assert models.iso(START + .999) == "2027-01-15T08:00:00Z"


@pytest.fixture
def madrid(monkeypatch):
    """This computer stands in Madrid, whose clock is an hour further in summer."""
    if not hasattr(time, "tzset"):
        pytest.skip("this platform has no time zone per process")
    monkeypatch.setenv("TZ", "Europe/Madrid")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("asked, utc, local", [
    ("2027-07-05T06:00:00", "2027-07-05T04:00:00Z", "2027-07-05T06:00:00+02:00"),
    ("2027-12-06T06:00", "2027-12-06T05:00:00Z", "2027-12-06T06:00:00+01:00"),
    ("2027-07-05T06:00:00+01:00", "2027-07-05T05:00:00Z", "2027-07-05T07:00:00+02:00"),
])
def test_a_clock_time_set_in_winter_holds_in_summer(madrid, asked, utc, local):
    moment = models.due(START, due_at=asked)
    assert (models.iso(moment), models.local(moment)) == (utc, local)


# A timer's life

@pytest.mark.asyncio
async def test_a_timer_keeps_its_purpose_its_step_and_its_chat(timers):
    watch = await made(timers, purpose="  look at\n the build ", task_id="release", node="timers", session_id="chat-1")
    assert watch.pop("due_local") == models.local(START + 60)
    assert watch == {"watch_id": watch["watch_id"], "kind": "timer", "state": "waiting", "purpose": "look at the build",
                     "due_at": "2027-01-15T08:01:00Z", "due_in_seconds": 60, "task_id": "release", "node": "timers",
                     "session_id": "chat-1", "created_at": "2027-01-15T08:00:00Z"}


@pytest.mark.asyncio
async def test_it_waits_until_its_time_and_not_a_moment_longer(timers, clock):
    watch = await made(timers)
    clock.now += 59.999
    assert await states(timers) == [("look at the build", "waiting")]
    clock.now = START + 60
    answer = (await timers.read(HERE, watch["watch_id"]))["watches"][0]
    assert (answer["state"], answer["fired_at"], answer["late_seconds"]) == ("fired", "2027-01-15T08:01:00Z", 0)


@pytest.mark.asyncio
async def test_a_time_that_passed_while_no_service_ran_fires_once_at_the_start(tmp_path, clock):
    watch = await made(started(tmp_path, clock))
    clock.now += 7200
    later = started(tmp_path, clock)
    assert later.health() == {"state": "ready", "waiting": 0, "fired": 1, "waits": 0}
    first = (await later.read(HERE, watch["watch_id"]))["watches"][0]
    assert first["late_seconds"] == 7140
    clock.now += 7200
    again = (await started(tmp_path, clock).read(HERE, watch["watch_id"]))["watches"][0]
    assert again["fired_at"] == first["fired_at"] == "2027-01-15T10:00:00Z"


@pytest.mark.asyncio
async def test_a_clock_set_back_unfires_nothing(timers, clock):
    await made(timers)
    clock.now += 60
    assert await states(timers) == [("look at the build", "fired")]
    clock.now = START - 86400
    assert await states(timers) == [("look at the build", "fired")]


@pytest.mark.asyncio
async def test_closing_cancels_what_waits_and_marks_handled_what_fired(timers, clock):
    early, late = await made(timers, "early", 10), await made(timers, "late", 100)
    clock.now += 50
    ended = (await timers.cancel(HERE, [late["watch_id"], early["watch_id"]], "the build is green"))["watches"]
    assert [(watch["purpose"], watch["state"], watch["note"]) for watch in ended] == [
        ("late", "cancelled", "the build is green"), ("early", "handled", "the build is green")]
    clock.now += 1000
    repeated = (await timers.cancel(HERE, [late["watch_id"], early["watch_id"]], "another word"))["watches"]
    assert repeated == ended and "fired_at" not in ended[0]


@pytest.mark.asyncio
async def test_the_first_reader_of_a_fired_timer_is_noted_and_a_listing_is_no_reader(timers, clock):
    watch = await made(timers)
    await timers.read(HERE, watch["watch_id"])
    clock.now += 100
    assert "told_at" not in (await timers.listing(HERE))["watches"][0]
    assert (await timers.read(HERE, watch["watch_id"]))["watches"][0]["told_at"] == "2027-01-15T08:01:40Z"
    clock.now += 100
    assert (await timers.read(HERE, watch["watch_id"]))["watches"][0]["told_at"] == "2027-01-15T08:01:40Z"


# Repeats, limits and other projects

@pytest.mark.asyncio
async def test_a_repeated_request_returns_the_timer_it_made_even_after_its_time(timers, clock):
    first, new = await timers.create(HERE, purpose="look", due_at="2027-01-15T08:01:00Z", operation_id="op-1")
    clock.now += 600
    again, second = await timers.create(HERE, purpose="look", due_at="2027-01-15T08:01:00Z", operation_id="op-1")
    assert new and not second and again["watch_id"] == first["watch_id"] and again["state"] == "fired"
    with pytest.raises(WatchError) as refusal:
        await timers.create(HERE, purpose="look again", due_in_seconds=60, operation_id="op-1")
    assert refusal.value.code == "operation_conflict"
    other, new = await timers.create(THERE, purpose="look", due_in_seconds=60, operation_id="op-1")
    assert new and other["watch_id"] != first["watch_id"]
    assert len(await states(timers)) == 1


@pytest.mark.asyncio
async def test_a_project_sees_and_closes_only_its_own_timers(timers):
    watch = await made(timers)
    for call in (timers.read, timers.cancel):
        with pytest.raises(WatchError) as refusal:
            await call(THERE, watch["watch_id"])
        assert refusal.value.code == "unknown_watch"
    assert await states(timers, THERE) == [] and await states(timers) == [("look at the build", "waiting")]


@pytest.mark.asyncio
async def test_open_timers_are_limited_and_a_closed_one_makes_room(timers, clock, monkeypatch):
    monkeypatch.setattr(store, "MAX_OPEN_PER_WORKSPACE", 2)
    monkeypatch.setattr(store, "MAX_WAITING", 3)
    first = await made(timers, "one", 10)
    await made(timers, "two")
    clock.now += 20  # a fired timer that nobody handled is still open
    with pytest.raises(WatchError, match="2 of 2 in this project") as refusal:
        await made(timers, "three")
    assert refusal.value.code == "limit_reached"
    await timers.cancel(HERE, first["watch_id"])
    await made(timers, "three")
    await made(timers, "four", workspace=THERE)
    with pytest.raises(WatchError, match="waiting in all projects: 3 of 3"):
        await made(timers, "five", workspace=THERE)
    clock.now += 100  # what fired in other projects, and may stay so for ever, takes no room from this one
    await made(timers, "five", workspace=THERE)


# A project that moved, and one that is gone

def project(path):
    path.mkdir(exist_ok=True)
    return Project(str(path), directory_mark(path))


@pytest.mark.asyncio
async def test_a_renamed_project_keeps_its_timers_and_a_new_one_at_the_old_path_has_none(timers, clock, tmp_path):
    before = project(tmp_path / "shop")
    made_there, _ = await timers.create(before, purpose="renew the certificate", due_in_seconds=60, operation_id="op")
    (tmp_path / "shop").rename(tmp_path / "store")
    after = project(tmp_path / "store")
    clock.now += 60
    again, new = await timers.create(after, purpose="renew the certificate", due_in_seconds=60, operation_id="op")
    assert not new and again["watch_id"] == made_there["watch_id"]
    (tmp_path / "store").rename(tmp_path / "market")
    after = project(tmp_path / "market")
    assert [watch["watch_id"] for watch in (await timers.listing(after))["watches"]] == [made_there["watch_id"]]
    newcomer = project(tmp_path / "shop")
    assert newcomer.folder != after.folder
    answer = await timers.listing(newcomer, state="all")
    assert answer["watches"] == [] and "lost" not in answer
    with pytest.raises(WatchError):
        await timers.cancel(newcomer, made_there["watch_id"])


@pytest.mark.asyncio
async def test_the_timers_of_a_deleted_project_can_be_found_and_closed_from_any_other(timers, clock, tmp_path):
    deleted = project(tmp_path / "deleted")
    lost = await made(timers, "pay the invoice", 60, workspace=deleted, task_id="money")
    handled = await made(timers, "done long ago", 60, workspace=deleted)
    await timers.cancel(deleted, handled["watch_id"])
    await made(timers, "mine")
    assert "lost" not in await timers.listing(HERE)
    (tmp_path / "deleted").rmdir()
    clock.now += 60
    answer = await timers.listing(HERE)
    assert [watch["purpose"] for watch in answer["watches"]] == ["mine"] and answer["lost"] == 1
    listed = await timers.listing(HERE, state="lost")
    assert [(watch["purpose"], watch["project"]) for watch in listed["watches"]] == [("pay the invoice", deleted.root)]
    assert (await timers.listing(HERE, state="lost", task_id="other"))["watches"] == []
    assert (await timers.read(HERE, lost["watch_id"]))["watches"][0]["project"] == deleted.root
    assert (await timers.cancel(THERE, lost["watch_id"]))["watches"][0]["state"] == "handled"
    assert "lost" not in await timers.listing(HERE)


@pytest.mark.asyncio
async def test_a_folder_that_cannot_be_looked_at_is_not_taken_for_gone(timers, monkeypatch):
    watch = await made(timers, workspace=THERE)
    look = os.stat

    def refused(path, *arguments, **options):
        if path == THERE.root:
            raise PermissionError(path)
        return look(path, *arguments, **options)
    monkeypatch.setattr(service_module.os, "stat", refused)
    assert "lost" not in await timers.listing(HERE)
    with pytest.raises(WatchError):
        await timers.cancel(HERE, watch["watch_id"])


# Two chats and one timer

@pytest.mark.asyncio
async def test_only_one_chat_gets_a_fired_timer_to_act_on(timers, clock):
    watch, early = await made(timers), await made(timers, "later", 90000)
    clock.now += 60
    ids = [watch["watch_id"], early["watch_id"]]
    first, second = await asyncio.gather(timers.read(HERE, ids, take=True, session_id="chat-1"),
                                         timers.read(HERE, ids, take=True, session_id="chat-2"))
    answers = [answer["watches"][0] for answer in (first, second)]
    assert sorted(answer["yours"] for answer in answers) == [False, True]
    winner = next(number for number, answer in enumerate(answers, 1) if answer["yours"])
    assert {answer["taken_by"] for answer in answers} == {f"chat-{winner}"}
    assert [answer["watches"][1]["yours"] for answer in (first, second)] == [False, False], "it has not fired"
    plain = (await timers.read(HERE, ids))["watches"][0]
    assert "yours" not in plain and plain["taken_at"] == "2027-01-15T08:01:00Z"
    clock.now += store.TAKE_SECONDS - 1
    assert (await timers.read(HERE, ids, take=True))["watches"][0]["yours"] is False
    clock.now += 1  # the chat that took it may be gone
    again = (await timers.read(HERE, ids, take=True, session_id="chat-3"))["watches"][0]
    assert again["yours"] is True and again["taken_by"] == "chat-3"
    await timers.cancel(HERE, watch["watch_id"])
    clock.now += store.TAKE_SECONDS
    assert (await timers.read(HERE, ids, take=True))["watches"][0]["yours"] is False
    with pytest.raises(WatchError, match="true or false"):
        await timers.read(HERE, ids, take="yes")


@pytest.mark.asyncio
async def test_a_listing_comes_in_pages_oldest_first_and_keeps_what_was_asked_for(timers, clock):
    for number in range(5):
        await made(timers, str(number), 10 + number, task_id="even" if number % 2 == 0 else "odd")
    page = await timers.listing(HERE, limit=2)
    seen = [watch["purpose"] for watch in page["watches"]]
    while page["next_cursor"] is not None:
        page = await timers.listing(HERE, limit=2, cursor=page["next_cursor"])
        seen += [watch["purpose"] for watch in page["watches"]]
    assert seen == list("01234")
    assert [watch["purpose"] for watch in (await timers.listing(HERE, task_id="odd"))["watches"]] == ["1", "3"]
    clock.now += 11
    await timers.cancel(HERE, (await timers.listing(HERE, state="fired", limit=1))["watches"][0]["watch_id"])
    counted = {state: len((await timers.listing(HERE, state=state))["watches"]) for state in models.VIEWS}
    assert counted == {"waiting": 3, "fired": 1, "handled": 1, "cancelled": 0, "open": 4, "all": 5, "lost": 0}
    for wrong in ({"state": "late"}, {"limit": 0}, {"limit": 101}, {"limit": True}, {"cursor": -1}, {"cursor": "2"}):
        with pytest.raises(WatchError):
            await timers.listing(HERE, **wrong)


@pytest.mark.asyncio
async def test_a_timer_that_ended_long_ago_goes_and_an_open_one_never(tmp_path, clock):
    timers = started(tmp_path, clock)
    forgotten = await made(timers, "forgotten", 10)
    closed, _ = await timers.create(HERE, purpose="closed", due_in_seconds=10, operation_id="op")
    await timers.cancel(HERE, closed["watch_id"])
    clock.now += store.KEEP_ENDED_SECONDS + 1
    later = started(tmp_path, clock)
    assert await states(later) == [("forgotten", "fired")]
    assert (await later.read(HERE, forgotten["watch_id"]))["watches"][0]["late_seconds"] > 0
    assert (await later.create(HERE, purpose="closed", due_in_seconds=10, operation_id="op"))[1] is True


# What a chat is told that did not ask

@pytest.mark.asyncio
async def test_a_chat_that_starts_hears_of_every_timer_that_needs_somebody(timers, clock):
    assert await timers.news(HERE, start=True) is None
    fired = [await made(timers, purpose, 10) for purpose in ("one", "two", "p" * 400, "four")]
    await made(timers, "much later", 90000)
    await made(timers, "of another project", 10, workspace=THERE)
    clock.now += 10
    told = await timers.news(HERE, start=True)
    assert all(watch["watch_id"] in told for watch in fired[:3]) and fired[3]["watch_id"] not in told
    assert '"one"' in told and "p" * 159 + "…" in told and "p" * 160 not in told and "and 1 more" in told
    assert "take=true" in told and "permits nothing" in told and "no command waiting for them: 1." in told
    assert "another project" not in told
    assert await timers.news(HERE, start=False) is None, "they were told at the start"
    await timers.read(HERE, [watch["watch_id"] for watch in fired], take=True)
    with timers._listening([(await timers.listing(HERE, state="waiting"))["watches"][0]["watch_id"]]):
        assert await timers.news(HERE, start=True) is None, "one chat has the fired ones, a command waits for the other"
    clock.now += store.TAKE_SECONDS  # that chat may be gone
    assert fired[0]["watch_id"] in await timers.news(HERE, start=True)


@pytest.mark.asyncio
async def test_a_chat_at_work_hears_once_of_a_timer_that_nobody_was_told_of(timers, clock):
    early, known, late = await made(timers, "early", 10), await made(timers, "known", 10), await made(timers, "late", 20)
    assert await timers.news(HERE, start=False) is None, "what still waits is no news"
    clock.now += 10
    await timers.wait([known["watch_id"]], 0)  # its own chat was waiting
    told = await timers.news(HERE, start=False)
    assert early["watch_id"] in told and known["watch_id"] not in told and "no command" not in told
    assert await timers.news(HERE, start=False) is None
    clock.now += 10
    assert late["watch_id"] in await timers.news(HERE, start=False)


# The store

def test_the_file_is_private_and_a_newer_one_is_left_alone(tmp_path, clock):
    timers = started(tmp_path, clock)
    if os.name != "nt":
        assert timers.store.path.stat().st_mode & 0o777 == 0o600
        assert timers.store.directory.stat().st_mode & 0o777 == 0o700
    with closing(timers.store.connect()) as db:
        db.execute("PRAGMA user_version=2")
    before = timers.store.path.read_bytes()
    with pytest.raises(WatchError, match="newer version"):
        started(tmp_path, clock)
    assert timers.store.path.read_bytes() == before


def test_two_processes_that_see_one_time_fire_it_once(tmp_path, clock):
    first = started(tmp_path, clock)
    for number in range(20):
        asyncio.run(made(first, str(number)))
    second = started(tmp_path, clock)
    clock.now += 60
    fired, gate = [], threading.Barrier(2)

    def evaluate(timers):
        gate.wait()
        fired.extend(timers._transact(None)[1])
    threads = [threading.Thread(target=evaluate, args=(timers,)) for timers in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(fired) == len(set(fired)) == 20


# Firing and waiting

async def running(timers):
    stopped = asyncio.Event()
    return stopped, asyncio.create_task(timers.run(stopped))


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(.005)


@pytest.mark.asyncio
async def test_a_wait_ends_when_the_service_fires_the_timer(tmp_path):
    timers = started(tmp_path, time.time)
    stopped, task = await running(timers)
    await asyncio.sleep(.2)  # the service has looked once and sleeps until its next tick, which is far away
    watch = await made(timers, seconds=1)
    async with asyncio.timeout(10):
        answer = await timers.wait([watch["watch_id"]], 50)
    assert answer["status"] == "ended" and answer["watches"][0]["state"] == "fired"
    assert answer["watches"][0]["told_at"] and timers.waits == 0
    stopped.set()
    await task


@pytest.mark.asyncio
async def test_a_jump_of_the_wall_clock_fires_at_the_next_tick(tmp_path, clock):
    """A Mac that slept: the wall clock moved and the event loop's clock did not."""
    timers = started(tmp_path, clock, tick=.02)
    stopped, task = await running(timers)
    watch = await made(timers, seconds=8 * 3600)
    waiting = asyncio.create_task(timers.wait([watch["watch_id"]], 50))
    await until(lambda: timers.waits)
    assert (await timers.listing(HERE))["watches"][0]["waited_on"] is True
    clock.now += 9 * 3600
    async with asyncio.timeout(10):
        answer = await waiting
    assert answer["watches"][0]["late_seconds"] == 3600
    stopped.set()
    await task


@pytest.mark.asyncio
async def test_a_wait_over_several_timers_names_only_those_that_ended(timers, clock):
    first, second = await made(timers, "first", 10), await made(timers, "second", 20)
    ids = [second["watch_id"], first["watch_id"]]
    still = await timers.wait(ids, 0)
    assert still["status"] == "waiting" and [watch["purpose"] for watch in still["watches"]] == ["second", "first"]
    clock.now += 10
    assert [watch["purpose"] for watch in (await timers.wait(ids, 0))["watches"]] == ["first"]


@pytest.mark.asyncio
async def test_a_cancel_ends_the_wait_and_a_drain_ends_every_wait(timers):
    one, two = await made(timers, "one"), await made(timers, "two")
    waits = [asyncio.create_task(timers.wait([watch["watch_id"]], 50)) for watch in (one, two)]
    await until(lambda: timers.waits == 2)
    await timers.cancel(HERE, one["watch_id"])
    async with asyncio.timeout(10):
        assert (await waits[0])["watches"][0]["state"] == "cancelled"
        timers.begin_drain()
        assert await waits[1] == {"status": "draining"}
    timers.resume()
    assert (await timers.wait([two["watch_id"]], 0))["status"] == "waiting"


@pytest.mark.asyncio
async def test_waits_have_a_limit_and_an_unknown_timer_is_named(timers, monkeypatch):
    monkeypatch.setattr(service_module, "MAX_WAITS", 0)
    watch = await made(timers)
    with pytest.raises(WatchError) as refusal:
        await timers.wait([watch["watch_id"]], 0)
    assert refusal.value.code == "busy"
    monkeypatch.undo()
    lost = str(uuid.uuid4())
    with pytest.raises(WatchError, match=lost):
        await timers.wait([watch["watch_id"], lost], 0)
    assert timers.waits == 0 and not timers._listeners


@pytest.mark.asyncio
async def test_a_store_that_fails_shows_in_health_and_is_tried_again(tmp_path, clock, monkeypatch):
    timers = started(tmp_path, clock, tick=.01)
    fire, broken = store.fire, [True]

    def failing(db, now):
        if broken:
            raise LookupError("anything")
        return fire(db, now)
    monkeypatch.setattr(store, "fire", failing)
    stopped, task = await running(timers)
    await until(lambda: timers.health()["state"] == "failing")
    broken.clear()
    await until(lambda: timers.health()["state"] == "ready")
    stopped.set()
    await task


# The user, when no chat is there

@pytest.mark.asyncio
async def test_the_user_is_notified_once_of_timers_that_no_chat_heard_of(tmp_path, clock):
    shown = []
    timers = started(tmp_path, clock, tick=.01, notify=lambda *words: shown.append(words))
    heard, taken = await made(timers, "heard by its chat", 10), await made(timers, "taken by a chat", 10)
    stopped, task = await running(timers)
    clock.now += 10
    await timers.wait([heard["watch_id"]], 5)
    await timers.read(HERE, taken["watch_id"], take=True)
    alone = [await made(timers, f"alone {number}", 10) for number in range(5)]
    clock.now += 10
    await until(lambda: timers.health()["fired"] == 7)
    clock.now += store.NOTIFY_SECONDS - 1
    await asyncio.sleep(.1)
    assert shown == [], "a chat has a minute to hear of it"
    clock.now += 1
    await until(lambda: shown)
    assert shown == [("Agents-Core: 5 timers fired", "alone 0 (here); alone 1 (here); alone 2 (here); and 2 more")]
    await asyncio.sleep(.1)
    stopped.set()
    await task
    assert len(shown) == 1
    last = (await timers.read(HERE, alone[0]["watch_id"]))["watches"][0]
    assert last["notified_at"] == models.iso(clock.now)
    again = started(tmp_path, clock, tick=.01, notify=lambda *words: shown.append(words))
    assert not again._has_unheard(), "a restart repeats nothing"


@pytest.mark.asyncio
async def test_a_notification_names_only_the_timers_whose_minute_is_over(timers, clock):
    shown = []
    timers.notify = lambda *words: shown.append(words)
    await made(timers, "first", 10)
    await made(timers, "second", 40)
    for seconds in (10, 30, 30, 30):  # the first fires, the second fires, the first is told, the second is told
        clock.now += seconds
        await timers.listing(HERE)
        await timers._notify()
    assert [message for _, message in shown] == ["first (here)", "second (here)"]


@pytest.mark.asyncio
async def test_a_notification_that_fails_is_not_repeated_and_stops_no_timer(tmp_path, clock):
    tried = []

    def broken(*words):
        tried.append(words)
        raise OSError("no screen")
    timers = started(tmp_path, clock, tick=.01, notify=broken)
    await made(timers, "pay the invoice", 10)
    stopped, task = await running(timers)
    clock.now += 10
    await until(lambda: timers.health()["fired"] == 1)
    clock.now += store.NOTIFY_SECONDS
    await until(lambda: tried)
    assert tried == [("Agents-Core: a timer fired", "pay the invoice (here)")]
    late = await made(timers, "next", 10)
    clock.now += 10
    await until(lambda: timers.health() == {"state": "ready", "waiting": 0, "fired": 2, "waits": 0})
    assert len(tried) == 1 and (await timers.read(HERE, late["watch_id"]))["watches"][0]["state"] == "fired"
    stopped.set()
    await task


@pytest.mark.asyncio
async def test_the_service_wakes_for_the_next_moment_it_has_to_act(tmp_path, clock):
    timers = started(tmp_path, clock, tick=100, notify=lambda *words: None)
    assert timers._pause() == 100
    await made(timers, "first", 10)
    assert timers._pause() == 10
    clock.now += 10
    await timers.listing(HERE)
    assert timers._pause() == store.NOTIFY_SECONDS
    timers.notify = None  # nobody to tell, so the moment of the notification is no reason to wake
    assert timers._pause() == 100
    clock.now += store.NOTIFY_SECONDS
    await timers._notify()
    assert "notified_at" not in (await timers.listing(HERE))["watches"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, setting, shows", [("darwin", None, True), ("darwin", "0", False), ("linux", None, False)])
async def test_notifications_are_for_a_mac_and_can_be_turned_off(daemon, monkeypatch, platform, setting, shows):
    app, _, _ = daemon
    monkeypatch.setattr(daemon_app.sys, "platform", platform)
    monkeypatch.delenv("AGENTS_TIMER_NOTIFICATIONS", raising=False)
    if setting is not None:
        monkeypatch.setenv("AGENTS_TIMER_NOTIFICATIONS", setting)
    shown = []
    monkeypatch.setattr(mac_notification, "notify", lambda *words: shown.append(words))
    stopped = asyncio.Event()
    stopped.set()
    await (await app.state.service.start_watches(stopped))
    notify = app.state.service.watches.notify
    assert (notify is not None) is shows
    if shows:
        notify("title", "message")
        assert shown == [("title", "message")]


# The command that waits

ID = str(uuid.uuid4())
WAITING = {"status": "waiting", "watches": [{"watch_id": ID, "state": "waiting", "purpose": "look",
                                             "due_at": models.iso(START + 100)}]}
FIRED = {"status": "ended", "watches": [{"watch_id": ID, "state": "fired", "purpose": 'say "hi"',
                                         "due_at": models.iso(START + 100), "fired_at": models.iso(START + 101)}]}


def waited(answers, clock, **options):
    answers, slept = iter(answers), []

    def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds

    def ask(directory, ids):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    return *command.wait(Path("service"), [ID], ask=ask, clock=clock, sleep=sleep,
                         **{"parent": lambda: 1, **options}), slept


def test_the_command_ends_with_one_line_when_the_timer_fires(clock):
    code, said, slept = waited([(200, WAITING), (200, WAITING), (200, FIRED)], clock)
    assert code == 0 and slept == []
    assert said == (f'Timer {ID} fired at 2027-01-15T08:01:41Z (due 2027-01-15T08:01:40Z). Its note: "say \\"hi\\"". '
                    "Take it with watch_read and take=true before you act, and close it with watch_cancel when it is done.")


def test_the_command_outlives_a_restart_of_the_service(clock):
    down = [ConnectionRefusedError(), (503, {"error": "draining"}), (503, {"error": "starting"}), (401, {"error": "unauthorized"}),
            IncompleteRead(b"{")]
    code, _, slept = waited([(200, WAITING), *down, (200, WAITING), ConnectionRefusedError(), (200, FIRED)], clock)
    assert code == 0 and slept == [1, 2, 4, 8, 16, 1]


def test_the_command_waits_out_a_long_stop_of_the_service_while_the_timer_is_not_due(clock):
    far = {**WAITING, "watches": [{**WAITING["watches"][0], "due_at": models.iso(START + 86400)}]}
    code, _, slept = waited([(200, far)] + [ConnectionRefusedError()] * 100 + [(200, FIRED)], clock)
    assert code == 0 and sum(slept) > 2 * command.PATIENCE_SECONDS and max(slept) == 30


def test_the_command_names_an_unknown_timer(clock):
    code, said, _ = waited([(404, {"error": "unknown_watch", "message": "No such timer: " + ID})], clock)
    assert code == 3 and ID in said


def test_a_due_time_wakes_the_chat_even_when_the_service_does_not_answer(clock):
    code, said, _ = waited([(200, WAITING)] + [ConnectionRefusedError()] * 50, clock)
    assert code == 4 and ID in said and "does not answer" in said
    assert START + 100 + command.GRACE_SECONDS <= clock.now < START + 100 + command.GRACE_SECONDS + 31


@pytest.mark.parametrize("answer", [ConnectionRefusedError(), (404, {"error": "not_found"}), ValueError(), KeyError("port")])
def test_the_command_gives_up_on_a_service_that_never_answered(clock, answer):
    code, said, _ = waited([answer] * 50, clock)
    assert code == 4 and "nobody waits" in said and clock.now >= START + command.PATIENCE_SECONDS


def test_the_command_ends_with_the_session_that_started_it(clock):
    parents = iter([100, 100, 1])
    code, _, _ = waited([(200, WAITING)] * 3, clock, parent=lambda: next(parents))
    assert code == 5


# The service and its tools

def runtime(port):
    mcp = server._WorkerInputMCP("timers", host="127.0.0.1", port=port, stateless_http=True, json_response=True)
    server.watch_tools.register_tools(mcp, server.TOOL_HINTS)
    for name in ("log_interaction", "get_agent_context", "route_and_load"):
        mcp.add_tool(getattr(server, name), **server.TOOL_HINTS[name])
    return mcp, None


@pytest.fixture
def daemon(tmp_path):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    app = create_app(tmp_path / "service", TOKEN, runtime_loader=runtime)
    workspace = WorkspaceRegistry(tmp_path / "service").register(project)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765", headers={
        "Authorization": "Bearer " + TOKEN, "X-Agents-Workspace": workspace,
        "Accept": "application/json, text/event-stream"})
    return app, client, project


@pytest.mark.asyncio
async def test_the_tools_set_read_and_close_a_timer_through_the_service(daemon):
    app, client, project = daemon
    async with app.router.lifespan_context(app), client as http:
        await service_ready(app.state.service)
        made = value(await rpc(http, "watch_create", {"purpose": "look", "due_in_seconds": 3600, "task_id": "release"}))
        watch_id = made["watch"]["watch_id"]
        assert made["status"] == "ok" and made["created"] is True and made["workspace"] == str(project.resolve())
        words = shlex.split(made["wait_command"])
        written = [word.replace("\\", "/") if os.name == "nt" else word for word in (
            sys.executable, str(app.state.service.directory))]
        assert words[0] == written[0] and words[-2:] == [written[1], watch_id]
        listed = value(await rpc(http, "watch_list"))
        assert [watch["watch_id"] for watch in listed["watches"]] == [watch_id] and listed["next_cursor"] is None
        read = value(await rpc(http, "watch_read", {"watch_id": watch_id}))
        assert read["watches"][0]["wait_command"] == made["wait_command"]
        assert (await http.get("/health")).json()["watches"] == {"state": "ready", "waiting": 1, "fired": 0, "waits": 0}
        closed = value(await rpc(http, "watch_cancel", {"watch_id": [watch_id], "note": "not needed"}))
        assert closed["watches"][0]["state"] == "cancelled"
        refused = value(await rpc(http, "watch_create", {"purpose": "look", "due_in_seconds": -1}))
        assert refused["status"] == "error" and refused["code"] == "invalid_request"
        elsewhere = value(await rpc(http, "watch_list", {"workspace": str(project.parent)}))
        assert elsewhere["code"] == "workspace_mismatch" and elsewhere["registered_workspace"] == made["workspace"]


@pytest.mark.asyncio
async def test_a_wait_over_http_is_idle_and_ends_on_a_drain(daemon):
    app, client, _ = daemon
    service = app.state.service
    async with app.router.lifespan_context(app), client as http:
        await service_ready(service)
        watch_id = value(await rpc(http, "watch_create", {"purpose": "look", "due_in_seconds": 3600}))["watch"]["watch_id"]
        quiet = service.last_activity
        assert (await http.get("/watches/wait", params={"id": watch_id, "seconds": 0})).json()["status"] == "waiting"
        waiting = asyncio.create_task(http.get("/watches/wait", params={"id": watch_id, "seconds": 50}))
        await until(lambda: service.watches.waits == 1)
        assert service.inflight == 0 and service.last_activity == quiet
        await http.post("/admin/drain")
        async with asyncio.timeout(10):
            answer = await waiting
        assert answer.status_code == 503 and answer.json() == {"error": "draining"}
        await http.post("/admin/resume")
        for query, status, error in (({"id": str(uuid.uuid4())}, 404, "unknown_watch"), ({"id": "x"}, 400, "invalid_request"),
                                     ({}, 400, "invalid_request"), ({"id": watch_id, "seconds": "soon"}, 400, "invalid_request"),
                                     ({"id": watch_id, "seconds": 51}, 400, "invalid_request")):
            refused = await http.get("/watches/wait", params=query)
            assert (refused.status_code, refused.json()["error"]) == (status, error)
        bare = await http.get("/watches/wait", params={"id": watch_id}, headers={"Authorization": "Bearer wrong"})
        assert bare.status_code == 401


@pytest.mark.asyncio
async def test_a_client_that_went_away_leaves_no_wait_behind(daemon):
    app, client, _ = daemon
    service = app.state.service
    async with app.router.lifespan_context(app), client as http:
        await service_ready(service)
        watch_id = value(await rpc(http, "watch_create", {"purpose": "look", "due_in_seconds": 3600}))["watch"]["watch_id"]
        messages, sent = asyncio.Queue(), []

        async def send(message):
            sent.append(message)
        scope = {"type": "http", "method": "GET", "path": "/watches/wait", "query_string": f"id={watch_id}&seconds=50".encode(),
                 "headers": [(b"authorization", b"Bearer " + TOKEN.encode())]}
        call = asyncio.create_task(service(scope, messages.get, send))
        await until(lambda: service.watches.waits == 1)
        messages.put_nowait({"type": "http.disconnect"})
        async with asyncio.timeout(10):
            await call
        await until(lambda: service.watches.waits == 0)


@pytest.mark.asyncio
async def test_a_service_whose_timers_cannot_open_keeps_its_other_tools(daemon, monkeypatch):
    app, client, _ = daemon

    def broken(self):
        raise OSError("disk")
    monkeypatch.setattr(store.WatchStore, "initialize", broken)
    async with app.router.lifespan_context(app), client as http:
        await service_ready(app.state.service)
        assert app.state.service.state == "ready"
        assert (await http.get("/health")).json()["watches"] == {"state": "unavailable"}
        assert value(await rpc(http, "watch_list"))["code"] == "service_unavailable"
        assert (await http.get("/watches/wait", params={"id": ID})).status_code == 503


@pytest.mark.asyncio
async def test_a_server_without_the_service_refuses():
    answer = await server.watch_tools.watch_create(purpose="look", due_in_seconds=60)
    assert answer["status"] == "error" and answer["code"] == "service_unavailable"


@pytest.mark.asyncio
async def test_a_chat_takes_a_fired_timer_of_a_renamed_project_through_the_tools(daemon):
    app, client, folder = daemon
    async with app.router.lifespan_context(app), client as http:
        await service_ready(app.state.service)
        watch_id = value(await rpc(http, "watch_create", {"purpose": "look", "due_in_seconds": 3600}))["watch"]["watch_id"]
        app.state.service.watches.clock = lambda: time.time() + 3600
        renamed = folder.rename(folder.with_name("renamed"))
        http.headers["X-Agents-Workspace"] = WorkspaceRegistry(app.state.service.directory).register(renamed)
        answers = [value(await rpc(http, "watch_read", {"watch_id": watch_id, "take": True, "session_id": chat}))
                   for chat in ("chat-1", "chat-2")]
        assert [(answer["watches"][0]["yours"], answer["watches"][0]["taken_by"]) for answer in answers] == [
            (True, "chat-1"), (False, "chat-1")]
        assert "project" not in answers[0]["watches"][0], "the project is not gone, it has another name"


@pytest.mark.asyncio
async def test_the_first_activation_a_restore_and_a_turn_log_carry_the_news(daemon, monkeypatch):
    app, client, _ = daemon

    def activation(replaces, status="SUCCESS"):
        async def load(*arguments, **options):
            return json.dumps({"protocol_version": 2, "status": status, "replaces_activation_id": replaces})
        return load

    async def ready(tool):
        return None
    monkeypatch.setattr(server, "_readiness_problem", ready)

    async def answer(http, tool, **arguments):
        return json.loads((await rpc(http, tool, arguments))["content"][0]["text"])
    log = {"agent_name": "universal_agent", "query": "q", "response_content": "a"}
    load = {"agent_name": "universal_agent", "query": "q"}
    async with app.router.lifespan_context(app), client as http:
        await service_ready(app.state.service)
        monkeypatch.setattr(server, "load_persona", activation(None))
        assert "timers" not in await answer(http, "get_agent_context", **load)
        ids = [value(await rpc(http, "watch_create", {"purpose": purpose, "due_in_seconds": seconds}))["watch"]["watch_id"]
               for purpose, seconds in (("first", 60), ("second", 120))]
        app.state.service.watches.clock = lambda: time.time() + 60
        logged = await answer(http, "log_interaction", **log)
        assert logged["history"]["status"] == "recorded" and ids[0] in logged["timers"] and ids[1] not in logged["timers"]
        assert "timers" not in await answer(http, "log_interaction", **{**log, "response_content": "b"})
        first = await answer(http, "get_agent_context", **load)
        assert ids[0] in first["timers"] and "no command waiting for them: 1." in first["timers"]
        monkeypatch.setattr(server, "route_persona", activation(None))
        assert ids[0] in (await answer(http, "route_and_load", query="q"))["timers"]
        monkeypatch.setattr(server, "route_persona", activation(None, "ROUTE_REQUIRED"))
        assert "timers" not in await answer(http, "route_and_load", query="q")
        monkeypatch.setattr(server, "load_persona", activation("another"))
        assert "timers" not in await answer(http, "get_agent_context", **load), "a switch in the middle of the work"
        assert ids[0] in (await answer(http, "get_agent_context", **load, force_reload=True))["timers"]

        def broken(*arguments):
            raise OSError("disk")
        monkeypatch.setattr(app.state.service.watches, "_transact", broken)
        quiet = await answer(http, "log_interaction", **{**log, "response_content": "c"})
        assert quiet["history"]["status"] == "recorded" and "timers" not in quiet


@pytest.mark.asyncio
async def test_a_call_without_a_project_sets_no_timer(daemon):
    app, client, _ = daemon
    async with app.router.lifespan_context(app), client as http:
        await service_ready(app.state.service)
        refused = value(await rpc(http, "watch_create", {"purpose": "look", "due_in_seconds": 60},
                                  headers={"X-Agents-Workspace": ""}))
        assert refused["status"] == "error" and refused["code"] == "workspace_required"
        assert app.state.service.watches.health()["waiting"] == 0


def test_the_real_command_waits_through_a_restart_of_a_real_service(tmp_path):
    """Over a real socket and in a process of its own: the service stops, a new one takes its port and file, and the
    command that waited all the while ends with the timer's purpose."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    directory = tmp_path / "service"
    directory.mkdir()
    (directory / "service.json").write_text(json.dumps({"port": port}))
    (directory / "token").write_text(TOKEN)

    @contextmanager
    def serving():
        app = create_app(directory, TOKEN, port, runtime_loader=runtime)
        web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on"))
        thread = threading.Thread(target=web.run)
        thread.start()
        try:
            until_true(lambda: app.state.service.state == "ready")
            yield app.state.service
        finally:
            httpx.post(f"http://127.0.0.1:{port}/admin/drain", headers={"Authorization": "Bearer " + TOKEN}, trust_env=False)
            web.should_exit = True
            thread.join(30)
            assert not thread.is_alive()
    with serving() as service:
        row, _ = service.watches._transact(lambda db, now: store.create(
            db, now, str(tmp_path), None, {"purpose": "look at the build", "due_at": now + 4}))
        ended = subprocess.Popen(shlex.split(server.watch_tools.wait_command(directory, row["id"])), cwd=tmp_path,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        until_true(lambda: service.watches.waits == 1)
    with serving():
        said, problems = ended.communicate(timeout=60)
    assert ended.returncode == 0, problems
    assert said.startswith(f"Timer {row['id']} fired at ") and '"look at the build"' in said and said.count("\n") == 1


def until_true(condition):
    deadline = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(.01)


def test_the_command_runs_by_its_path_from_any_folder(tmp_path):
    words = shlex.split(server.watch_tools.wait_command(tmp_path, "not an id"))
    ended = subprocess.run(words, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert ended.returncode == 2 and "watch_id that watch_create returned" in ended.stderr


def test_on_windows_the_command_is_written_for_git_bash_and_powershell(monkeypatch):
    monkeypatch.setattr(server.watch_tools, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(server.watch_tools.sys, "executable", "C:\\Users\\me\\.venv\\Scripts\\python.exe")
    written = server.watch_tools.wait_command("C:\\Users\\me\\my state", ID)
    assert written.startswith("C:/Users/me/.venv/Scripts/python.exe ")
    assert written.endswith(f' wait --service-dir "C:/Users/me/my state" {ID}')


@pytest.mark.skipif(os.name != "nt", reason="PowerShell of Windows")
def test_powershell_runs_the_command(tmp_path):
    ended = subprocess.run(["powershell", "-NoProfile", "-Command", server.watch_tools.wait_command(tmp_path, "not-an-id")],
                           capture_output=True, text=True, timeout=120)
    assert "watch_id that watch_create returned" in ended.stderr

"""The timers' one owner inside the shared service: it fires what is due and answers whoever waits."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import logging
import os
import stat
import time
from typing import NamedTuple

from src.cooperation.store import canonical

from . import models, store
from .store import WatchStore

logger = logging.getLogger(__name__)

#: The longest pause between two looks at the wall clock. The event loop's own clock stands still while a Mac sleeps, so
#: a timer that came due in its sleep fires within this time after it wakes.
TICK = 15.0
PRUNE_INTERVAL = 24 * 60 * 60
MAX_WAIT_SECONDS = 50.0
MAX_WAITS = 64


class Project(NamedTuple):
    """Where a session works: the path of its project, and the folder's own mark, which a rename does not change."""
    root: str
    folder: str | None = None


def _is_gone(path: str) -> bool:
    """Whether no folder stands there. One that cannot be looked at now may still be there."""
    try:
        return not stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


class WatchService:
    def __init__(self, directory, *, clock=time.time, tick=TICK, notify=None):
        """``notify(title, message)`` shows the user a notification; None shows none."""
        self.store = WatchStore(directory)
        self.clock = clock
        self.tick = tick
        self.notify = notify
        self.closing = False
        self.waits = 0
        self._facts = {"waiting": 0, "fired": 0, "next_due": None, "first_unheard": None}
        self._pruned = 0.0
        self._failed = False
        self._changed = asyncio.Event()  # a timer was made or ended, so the next due time may be another one
        self._listeners: dict[str, set[asyncio.Event]] = {}

    def start(self):
        """Opens the store and fires what came due while no service ran. Call it in a thread."""
        self.store.initialize()
        self._transact(None)

    def health(self) -> dict:
        return {"state": "failing" if self._failed else "ready", "waiting": self._facts["waiting"],
                "fired": self._facts["fired"], "waits": self.waits}

    def _transact(self, work, *arguments):
        """Every transaction fires first what is due, so no answer shows a timer as waiting after its time."""
        with self.store.transaction() as db:
            now = self.clock()
            fired = store.fire(db, now)
            if now - self._pruned >= PRUNE_INTERVAL:
                store.prune(db, now)
                self._pruned = now
            result = None if work is None else work(db, now, *arguments)
            facts = store.facts(db)
        self._facts = facts
        return result, fired

    async def _run(self, work=None, *arguments):
        result, fired = await asyncio.to_thread(self._transact, work, *arguments)
        self._wake(fired)
        return result

    def _wake(self, ids):
        for watch_id in ids:
            for event in self._listeners.get(watch_id, ()):
                event.set()

    async def run(self, stopped: asyncio.Event):
        """Fires the timers until ``stopped``. A failure is counted in ``health`` and tried again at the next tick."""
        stop = asyncio.ensure_future(stopped.wait())
        try:
            while not stopped.is_set():
                self._changed.clear()
                if not self.closing:
                    try:
                        await self._run()
                        await self._notify()
                        self._failed = False
                    except Exception:  # whatever it is, the next tick tries again: a loop that ended would fire nothing
                        if not self._failed:
                            logger.warning("Timers could not be read; trying again")
                        self._failed = True
                changed = asyncio.ensure_future(self._changed.wait())
                await asyncio.wait({stop, changed}, timeout=self._pause(), return_when=asyncio.FIRST_COMPLETED)
                changed.cancel()
        finally:
            stop.cancel()

    async def _notify(self):
        """Tells the user of the timers that fired while no chat was there to hear it."""
        if self.notify is None or not self._has_unheard():
            return
        rows = await self._run(store.unheard)
        if rows:
            await asyncio.to_thread(self.notify, *models.notification(rows))

    def _has_unheard(self) -> bool:
        fired = self._facts["first_unheard"]
        return fired is not None and fired + store.NOTIFY_SECONDS <= self.clock()

    def _pause(self) -> float:
        """Until the next timer is due or the user has to be notified, and never longer than a tick."""
        if self._failed or self.closing:
            return self.tick
        moments = [self._facts["next_due"]]
        if self.notify is not None and self._facts["first_unheard"] is not None:
            moments.append(self._facts["first_unheard"] + store.NOTIFY_SECONDS)
        return min([self.tick, *(max(0.01, moment - self.clock()) for moment in moments if moment is not None)])

    def begin_drain(self):
        """Ends every wait; the process that comes next goes on with the same file."""
        self.closing = True
        self._wake(list(self._listeners))

    def resume(self):
        self.closing = False
        self._changed.set()

    async def _gone(self, project: Project) -> list[str]:
        """The projects with open timers whose folder no longer exists. Nobody can open them, so any project may look after
        their timers. The folders are looked at outside a transaction: one on a slow volume must not hold the store."""
        def work(db, now):
            store.adopt(db, *project)
            return store.elsewhere(db, project.root)
        others = await self._run(work)
        return await asyncio.to_thread(lambda: list(filter(_is_gone, others)))

    async def create(self, project: Project, *, purpose, due_at=None, due_in_seconds=None, task_id=None, node=None,
                     session_id=None, operation_id=None) -> tuple[dict, bool]:
        fields = {"purpose": models.text(purpose, "purpose", models.MAX_PURPOSE, required=True),
                  "task_id": models.text(task_id, "task_id", models.MAX_LABEL),
                  "node": models.text(node, "node", models.MAX_LABEL),
                  "session_id": models.text(session_id, "session_id", models.MAX_LABEL)}
        if fields["node"] and not fields["task_id"]:
            raise models.invalid("node names a step of the map task_id, so give task_id too")
        operation_id = models.text(operation_id, "operation_id", models.MAX_LABEL)
        # The time as it was given: any value has a spelling, and the transaction below judges it.
        digest = hashlib.sha256(canonical([fields, repr(due_at), repr(due_in_seconds)]).encode()).hexdigest()

        def work(db, now):
            store.adopt(db, *project)
            # A repeat is answered before its time is read, which may have passed by then.
            row = store.made_before(db, project.root, operation_id, digest)
            new = row is None
            if new:
                row = store.create(db, now, *project, {**fields, "due_at": models.due(now, due_at, due_in_seconds),
                                                       "operation_id": operation_id, "digest": digest})
            return models.view(row, now), new
        made = await self._run(work)
        self._changed.set()
        return made

    async def listing(self, project: Project, *, state=None, task_id=None, cursor=None, limit=models.LIST_DEFAULT) -> dict:
        state = models.text(state, "state", models.MAX_LABEL) or "open"
        if state not in models.VIEWS:
            raise models.invalid(f"state is one of {', '.join(models.VIEWS)}")
        for name, value, least, most in (("cursor", cursor or 0, 0, 2**63 - 1), ("limit", limit, 1, models.LIST_MAX)):
            if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
                raise models.invalid(f"{name} must be a whole number from {least} to {most}")
        task_id = models.text(task_id, "task_id", models.MAX_LABEL)
        gone = await self._gone(project)

        def work(db, now):
            lost = state == "lost"
            rows, following = store.listing(db, gone if lost else [project.root], models.VIEWS[state], task_id, cursor or 0,
                                            limit)
            left = len(store.listing(db, gone, models.OPEN, None, 0, models.LIST_MAX)[0])
            return {"now": models.iso(now), "watches": [self._view(row, now, lost) for row in rows], "next_cursor": following,
                    **({"lost": left} if left and not lost else {})}
        return await self._run(work)

    async def read(self, project: Project, ids, *, take=False, session_id=None) -> dict:
        ids, by = models.identifiers(ids), models.text(session_id, "session_id", models.MAX_LABEL)
        if not isinstance(take, bool):
            raise models.invalid("take must be true or false")
        gone = await self._gone(project)

        def work(db, now):
            rows = store.tell(db, now, store.read(db, [project.root, *gone], ids))
            taken = store.take(db, now, rows, by) if take else set()
            watches = [self._view(row, now, row["workspace"] in gone) for row in rows]
            return {"now": models.iso(now), "watches": [
                {**watch, "yours": watch["watch_id"] in taken} if take else watch for watch in watches]}
        return await self._run(work)

    async def cancel(self, project: Project, ids, note=None) -> dict:
        ids, note = models.identifiers(ids), models.text(note, "note", models.MAX_PURPOSE)
        gone = await self._gone(project)

        def work(db, now):
            return {"now": models.iso(now), "watches": [self._view(row, now, row["workspace"] in gone) for row in
                                                        store.close(db, now, [project.root, *gone], ids, note)]}
        ended = await self._run(work)
        self._wake(ids)
        self._changed.set()
        return ended

    async def news(self, project: Project, *, start: bool) -> str | None:
        """What a chat is told that did not ask. At its start: every fired timer that no chat has in hand, and how many
        waiting ones no command waits for. Later: only the fired ones that nobody has been told of, each of them once."""
        def work(db, now):
            store.adopt(db, *project)
            rows = store.listing(db, [project.root], models.OPEN, None, 0, models.LIST_MAX)[0]
            fired = store.free(rows, now)
            if not start:
                return models.news(store.tell(db, now, [row for row in fired if row["told_at"] is None]))
            store.tell(db, now, fired)
            return models.news(fired, sum(row["state"] == models.WAITING and row["id"] not in self._listeners for row in rows))
        return await self._run(work)

    def _view(self, row, now, lost=False):
        return models.view(row, now, waited_on=row["id"] in self._listeners, lost=lost)

    @contextmanager
    def _listening(self, ids):
        if self.waits >= MAX_WAITS:
            raise models.WatchError("busy", "Too many waits; try again later")
        event = asyncio.Event()
        self.waits += 1
        for watch_id in ids:
            self._listeners.setdefault(watch_id, set()).add(event)
        try:
            yield event
        finally:
            self.waits -= 1
            for watch_id in ids:
                self._listeners[watch_id].discard(event)
                if not self._listeners[watch_id]:
                    del self._listeners[watch_id]

    async def wait(self, ids, seconds: float) -> dict:
        """Answers as soon as one of the timers no longer waits, and otherwise after ``seconds``.

        The listener is registered before the first look, so a timer that fires in between is not missed."""
        ids = models.identifiers(ids)
        if not 0 <= seconds <= MAX_WAIT_SECONDS:
            raise models.invalid(f"seconds must be from 0 to {MAX_WAIT_SECONDS:g}")

        def work(db, now):
            rows = store.read(db, None, ids)
            ended = [row for row in rows if row["state"] != models.WAITING]
            return ("ended" if ended else "waiting",
                    [models.view(row, now) for row in store.tell(db, now, ended) or rows])
        loop = asyncio.get_running_loop()
        until = loop.time() + seconds
        with self._listening(ids) as changed:
            while True:
                changed.clear()
                if self.closing:
                    return {"status": "draining"}
                status, watches = await self._run(work)
                left = until - loop.time()
                if status == "ended" or left <= 0:
                    return {"status": status, "watches": watches}
                try:
                    await asyncio.wait_for(changed.wait(), left)
                except TimeoutError:
                    pass

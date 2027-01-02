"""The timers' one owner inside the shared service: it fires what is due and answers whoever waits."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import logging
import time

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


class WatchService:
    def __init__(self, directory, *, clock=time.time, tick=TICK):
        self.store = WatchStore(directory)
        self.clock = clock
        self.tick = tick
        self.closing = False
        self.waits = 0
        self._facts = {"waiting": 0, "fired": 0, "next_due": None}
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

    def _pause(self) -> float:
        due = self._facts["next_due"]
        if self._failed or self.closing or due is None:
            return self.tick
        return min(self.tick, max(0.01, due - self.clock()))

    def begin_drain(self):
        """Ends every wait; the process that comes next goes on with the same file."""
        self.closing = True
        self._wake(list(self._listeners))

    def resume(self):
        self.closing = False
        self._changed.set()

    async def create(self, workspace: str, *, purpose, due_at=None, due_in_seconds=None, task_id=None, node=None,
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
            # A repeat is answered before its time is read, which may have passed by then.
            row = store.made_before(db, workspace, operation_id, digest)
            new = row is None
            if new:
                row = store.create(db, now, workspace, {**fields, "due_at": models.due(now, due_at, due_in_seconds)},
                                   operation_id, digest)
            return models.view(row, now), new
        made = await self._run(work)
        self._changed.set()
        return made

    async def listing(self, workspace: str, *, state=None, task_id=None, cursor=None, limit=models.LIST_DEFAULT) -> dict:
        state = models.text(state, "state", models.MAX_LABEL) or "open"
        if state not in models.VIEWS:
            raise models.invalid(f"state is one of {', '.join(models.VIEWS)}")
        for name, value, least, most in (("cursor", cursor or 0, 0, 2**63 - 1), ("limit", limit, 1, models.LIST_MAX)):
            if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
                raise models.invalid(f"{name} must be a whole number from {least} to {most}")
        task_id = models.text(task_id, "task_id", models.MAX_LABEL)

        def work(db, now):
            rows, following = store.listing(db, workspace, models.VIEWS[state], task_id, cursor or 0, limit)
            return {"now": models.iso(now), "watches": [self._view(row, now) for row in rows], "next_cursor": following}
        return await self._run(work)

    async def read(self, workspace: str, ids) -> dict:
        ids = models.identifiers(ids)

        def work(db, now):
            rows = store.tell(db, now, store.read(db, workspace, ids))
            return {"now": models.iso(now), "watches": [self._view(row, now) for row in rows]}
        return await self._run(work)

    async def cancel(self, workspace: str, ids, note=None) -> dict:
        ids, note = models.identifiers(ids), models.text(note, "note", models.MAX_PURPOSE)

        def work(db, now):
            return {"now": models.iso(now),
                    "watches": [self._view(row, now) for row in store.close(db, now, workspace, ids, note)]}
        ended = await self._run(work)
        self._wake(ids)
        self._changed.set()
        return ended

    def _view(self, row, now):
        return models.view(row, now, waited_on=row["id"] in self._listeners)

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

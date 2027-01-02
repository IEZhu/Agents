"""The timers' own SQLite file. Each change is one transaction, so a second process that evaluates the same file, such as
a later tick of the operating system (#888), fires no timer twice."""
from __future__ import annotations

from contextlib import closing
import os
import uuid

from src.cooperation.store import Store
from src.daemon.state import private_dir

from .models import CANCELLED, FIRED, HANDLED, VIEWS, WAITING, WatchError

SCHEMA_VERSION = 1
SCHEMA = f"""
CREATE TABLE watches (cursor INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, workspace TEXT NOT NULL,
    state TEXT NOT NULL, purpose TEXT NOT NULL, task_id TEXT, node TEXT, session_id TEXT,
    created_at REAL NOT NULL, due_at REAL NOT NULL, fired_at REAL, told_at REAL, ended_at REAL, note TEXT);
CREATE INDEX watches_due ON watches(due_at) WHERE state='{WAITING}';
CREATE INDEX watches_workspace ON watches(workspace, cursor);
CREATE TABLE receipts (workspace TEXT NOT NULL, operation_id TEXT NOT NULL, digest TEXT NOT NULL,
    watch_id TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE, PRIMARY KEY(workspace, operation_id));
"""

#: Open timers, the waiting ones and the fired ones that nobody handled yet.
MAX_OPEN_PER_WORKSPACE = 50
MAX_OPEN = 200
#: How long a timer that ended stays readable.
KEEP_ENDED_SECONDS = 30 * 24 * 60 * 60


class WatchStore(Store):
    """Connections, private files and bounded retries come from the cooperation journal's store."""

    def __init__(self, directory, *, timeout=1.0):
        super().__init__(directory, timeout=timeout)
        self.path = self.directory / "watches.sqlite3"

    def initialize(self):
        private_dir(self.directory)
        with closing(self.connect()) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise WatchError("store_unavailable", "The timers were written by a newer version; update Agents-Core")
            db.execute("PRAGMA journal_mode=DELETE")
            if version == 0:
                try:
                    db.executescript(f"BEGIN IMMEDIATE;{SCHEMA}PRAGMA user_version={SCHEMA_VERSION};COMMIT;")
                except BaseException:
                    if db.in_transaction:
                        db.rollback()
                    raise
        if os.name != "nt":
            self.path.chmod(0o600)


def fire(db, now: float) -> list[str]:
    """Fires every waiting timer that is due, and returns their ids."""
    ids = [row["id"] for row in db.execute("SELECT id FROM watches WHERE state=? AND due_at<=? ORDER BY due_at, cursor",
                                           (WAITING, now))]
    db.executemany("UPDATE watches SET state=?, fired_at=? WHERE id=?", [(FIRED, now, watch_id) for watch_id in ids])
    return ids


def facts(db) -> dict:
    """How many timers wait and how many fired with nobody having handled them, and when the next one is due."""
    counts = dict(db.execute("SELECT state, COUNT(*) FROM watches WHERE state IN (?,?) GROUP BY state", VIEWS["open"]).fetchall())
    return {"waiting": counts.get(WAITING, 0), "fired": counts.get(FIRED, 0),
            "next_due": db.execute("SELECT MIN(due_at) FROM watches WHERE state=?", (WAITING,)).fetchone()[0]}


def made_before(db, workspace: str, operation_id: str | None, digest: str) -> dict | None:
    """The timer that the same request made before."""
    receipt = None if operation_id is None else db.execute(
        "SELECT digest, watch_id FROM receipts WHERE workspace=? AND operation_id=?", (workspace, operation_id)).fetchone()
    if receipt is None:
        return None
    if receipt["digest"] != digest:
        raise WatchError("operation_conflict", "This operation_id made another timer; use a fresh one")
    return read(db, workspace, [receipt["watch_id"]])[0]


def create(db, now: float, workspace: str, fields: dict, operation_id: str | None, digest: str) -> dict:
    marks = ",".join("?" * len(VIEWS["open"]))
    used, here = db.execute(f"SELECT COUNT(*), COALESCE(SUM(workspace=?), 0) FROM watches WHERE state IN ({marks})",
                            (workspace, *VIEWS["open"])).fetchone()
    if here >= MAX_OPEN_PER_WORKSPACE or used >= MAX_OPEN:
        raise WatchError("limit_reached", f"Open timers: {here} of {MAX_OPEN_PER_WORKSPACE} in this project, {used} of "
                                          f"{MAX_OPEN} in all; close the ones that are done with watch_cancel")
    row = {"id": str(uuid.uuid4()), "workspace": workspace, "state": WAITING, "created_at": now, **fields}
    db.execute(f"INSERT INTO watches ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    if operation_id is not None:
        db.execute("INSERT INTO receipts VALUES (?,?,?,?)", (workspace, operation_id, digest, row["id"]))
    return read(db, workspace, [row["id"]])[0]


def read(db, workspace: str | None, ids: list[str]) -> list[dict]:
    """The named timers in the order they were named. A workspace sees only its own; None is the service's waiter, which
    was given the ids."""
    found = {row["id"]: dict(row) for row in db.execute(
        f"SELECT * FROM watches WHERE id IN ({','.join('?' * len(ids))})", ids)
        if workspace is None or row["workspace"] == workspace}
    missing = [watch_id for watch_id in ids if watch_id not in found]
    if missing:
        raise WatchError("unknown_watch", f"No such timer in this project: {', '.join(missing)}")
    return [found[watch_id] for watch_id in ids]


def tell(db, now: float, rows: list[dict]) -> list[dict]:
    """Notes on every fired timer among ``rows`` the first time that somebody was told of it."""
    for row in rows:
        if row["state"] == FIRED and row["told_at"] is None:
            db.execute("UPDATE watches SET told_at=? WHERE id=?", (now, row["id"]))
            row["told_at"] = now
    return rows


def close(db, now: float, workspace: str, ids: list[str], note: str | None) -> list[dict]:
    """Ends the named timers: a waiting one is cancelled, a fired one handled. One that ended before stays as it is."""
    for row in read(db, workspace, ids):
        ended = {WAITING: CANCELLED, FIRED: HANDLED}.get(row["state"])
        if ended is not None:
            db.execute("UPDATE watches SET state=?, ended_at=?, note=? WHERE id=?", (ended, now, note, row["id"]))
    return read(db, workspace, ids)


def listing(db, workspace: str, states: tuple[str, ...], task_id: str | None, after: int, limit: int) -> tuple[list[dict], int | None]:
    """One page, oldest first, and the cursor of the next one or None."""
    rows = [dict(row) for row in db.execute(
        f"SELECT * FROM watches WHERE workspace=? AND cursor>? AND state IN ({','.join('?' * len(states))})"
        " AND (? IS NULL OR task_id=?) ORDER BY cursor LIMIT ?",
        (workspace, after, *states, task_id, task_id, limit + 1))]
    return rows[:limit], rows[limit - 1]["cursor"] if len(rows) > limit else None


def prune(db, now: float) -> None:
    """Drops the timers that ended long ago, with their receipts."""
    db.execute("DELETE FROM watches WHERE ended_at<?", (now - KEEP_ENDED_SECONDS,))

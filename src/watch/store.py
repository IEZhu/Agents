"""The timers' own SQLite file. Each change is one transaction, so a second process that evaluates the same file, such as
a later tick of the operating system (#888), fires no timer twice."""
from __future__ import annotations

from contextlib import closing
import os
import uuid

from src.cooperation.store import Store
from src.daemon.state import private_dir

from .models import CANCELLED, FIRED, HANDLED, OPEN, WAITING, WatchError

SCHEMA_VERSION = 1
SCHEMA = f"""
CREATE TABLE watches (cursor INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, workspace TEXT NOT NULL,
    folder TEXT, state TEXT NOT NULL, purpose TEXT NOT NULL, task_id TEXT, node TEXT, session_id TEXT,
    created_at REAL NOT NULL, due_at REAL NOT NULL, fired_at REAL, told_at REAL, notified_at REAL, taken_at REAL, taken_by TEXT,
    ended_at REAL, note TEXT, operation_id TEXT, digest TEXT);
CREATE INDEX watches_due ON watches(due_at) WHERE state='{WAITING}';
CREATE INDEX watches_workspace ON watches(workspace, cursor);
"""

#: A project counts its open timers, the waiting ones and the fired ones that nobody handled yet, since it can close them.
#: The service counts only the waiting ones: fired timers of projects that nobody opens any more must not stop the others.
MAX_OPEN_PER_WORKSPACE = 50
MAX_WAITING = 500
#: How long a fired timer belongs to the chat that took it. After that another one may, as the first may be gone.
TAKE_SECONDS = 6 * 60 * 60
#: How long a fired timer waits for a chat before the user is notified.
NOTIFY_SECONDS = 60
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


UNHEARD = f"state='{FIRED}' AND told_at IS NULL AND notified_at IS NULL"


def unheard(db, now: float) -> list[dict]:
    """The timers that fired a while ago and that no chat has heard of. They are marked as the user's to know before the
    notification is shown, so a second process or a failure shows none of them twice."""
    rows = [dict(row) for row in db.execute(f"SELECT * FROM watches WHERE {UNHEARD} AND fired_at<=? ORDER BY due_at, cursor",
                                            (now - NOTIFY_SECONDS,))]
    db.executemany("UPDATE watches SET notified_at=? WHERE id=?", [(now, row["id"]) for row in rows])
    return rows


def facts(db) -> dict:
    """How many timers wait and how many fired with nobody having handled them, and when the next one is due."""
    counts = dict(db.execute("SELECT state, COUNT(*) FROM watches WHERE state IN (?,?) GROUP BY state", OPEN).fetchall())
    return {"waiting": counts.get(WAITING, 0), "fired": counts.get(FIRED, 0),
            "next_due": db.execute("SELECT MIN(due_at) FROM watches WHERE state=?", (WAITING,)).fetchone()[0],
            "first_unheard": db.execute(f"SELECT MIN(fired_at) FROM watches WHERE {UNHEARD}").fetchone()[0]}


def adopt(db, workspace: str, folder: str | None) -> None:
    """A project that was renamed or moved keeps its timers: the folder is the one they were set in, at another path."""
    if folder is not None:
        db.execute("UPDATE watches SET workspace=? WHERE folder=? AND workspace<>?", (workspace, folder, workspace))


def elsewhere(db, workspace: str) -> list[str]:
    """The paths of the other projects with open timers."""
    return [row[0] for row in db.execute("SELECT DISTINCT workspace FROM watches WHERE workspace<>? AND state IN (?,?)",
                                         (workspace, *OPEN))]


def made_before(db, workspace: str, operation_id: str | None, digest: str) -> dict | None:
    """The timer that the same request made before."""
    row = None if operation_id is None else db.execute(
        "SELECT * FROM watches WHERE workspace=? AND operation_id=?", (workspace, operation_id)).fetchone()
    if row is not None and row["digest"] != digest:
        raise WatchError("operation_conflict", "This operation_id made another timer; use a fresh one")
    return None if row is None else dict(row)


def create(db, now: float, workspace: str, folder: str | None, fields: dict) -> dict:
    here = db.execute("SELECT COUNT(*) FROM watches WHERE workspace=? AND state IN (?,?)", (workspace, *OPEN)).fetchone()[0]
    waiting = db.execute("SELECT COUNT(*) FROM watches WHERE state=?", (WAITING,)).fetchone()[0]
    if here >= MAX_OPEN_PER_WORKSPACE or waiting >= MAX_WAITING:
        raise WatchError("limit_reached", f"Open timers: {here} of {MAX_OPEN_PER_WORKSPACE} in this project; waiting in all "
                                          f"projects: {waiting} of {MAX_WAITING}. Close with watch_cancel what is done, and "
                                          "look with watch_list and state=lost for timers of projects that are gone")
    row = {"id": str(uuid.uuid4()), "workspace": workspace, "folder": folder, "state": WAITING, "created_at": now, **fields}
    db.execute(f"INSERT INTO watches ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    return read(db, [workspace], [row["id"]])[0]


def read(db, workspaces: list[str] | None, ids: list[str]) -> list[dict]:
    """The named timers of these projects, in the order they were named. None is the service's waiter, which was given the
    ids."""
    found = {row["id"]: dict(row) for row in db.execute(
        f"SELECT * FROM watches WHERE id IN ({','.join('?' * len(ids))})", ids)
        if workspaces is None or row["workspace"] in workspaces}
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


def free(rows: list[dict], now: float) -> list[dict]:
    """The fired timers among ``rows`` that no chat has in hand."""
    return [row for row in rows if row["state"] == FIRED and (row["taken_at"] is None or now - row["taken_at"] >= TAKE_SECONDS)]


def take(db, now: float, rows: list[dict], by: str | None) -> set[str]:
    """Gives the fired timers among ``rows`` to the caller and returns their ids. One that another chat holds stays with
    it, so two chats that were told of one timer do not both act on it."""
    taken = free(rows, now)
    for row in taken:
        db.execute("UPDATE watches SET taken_at=?, taken_by=? WHERE id=?", (now, by, row["id"]))
        row.update(taken_at=now, taken_by=by)
    return {row["id"] for row in taken}


def close(db, now: float, workspaces: list[str], ids: list[str], note: str | None) -> list[dict]:
    """Ends the named timers: a waiting one is cancelled, a fired one handled. One that ended before stays as it is."""
    for row in read(db, workspaces, ids):
        ended = {WAITING: CANCELLED, FIRED: HANDLED}.get(row["state"])
        if ended is not None:
            db.execute("UPDATE watches SET state=?, ended_at=?, note=? WHERE id=?", (ended, now, note, row["id"]))
    return read(db, workspaces, ids)


def listing(db, workspaces: list[str], states: tuple[str, ...], task_id: str | None, after: int,
            limit: int) -> tuple[list[dict], int | None]:
    """One page, oldest first, and the cursor of the next one or None."""
    rows = [dict(row) for row in db.execute(
        f"SELECT * FROM watches WHERE workspace IN ({','.join('?' * len(workspaces))}) AND cursor>?"
        f" AND state IN ({','.join('?' * len(states))}) AND (? IS NULL OR task_id=?) ORDER BY cursor LIMIT ?",
        (*workspaces, after, *states, task_id, task_id, limit + 1))]
    return rows[:limit], rows[limit - 1]["cursor"] if len(rows) > limit else None


def prune(db, now: float) -> None:
    """Drops the timers that ended long ago."""
    db.execute("DELETE FROM watches WHERE ended_at<?", (now - KEEP_ENDED_SECONDS,))

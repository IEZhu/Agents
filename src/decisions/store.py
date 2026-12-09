"""Append-only per-workspace storage of the decision queue.

One JSON line per event in ``<workspace>/data/decisions/decisions.jsonl`` (directory 0700, file 0600,
a ``.gitignore`` holding ``*`` beside it), written only through ``src.safe_store`` while the writer
holds an exclusive lock on the file, and never rewritten or deleted. Each event carries the format
version, its kind (``op``), the decision's id and key, its UTC time and an event id, and the
``batch``, ``seq`` and ``of`` that tie the events of one write together (``fold.py``). The state is
not stored: it is folded from the events on every read, through ``FoldCache`` when nothing changed.

The operations of one call are checked in order against the state the earlier ones leave and are
written together in one append, or the call is refused and nothing is written.
"""
from __future__ import annotations

from collections import OrderedDict
import contextlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Callable
import uuid

from src import safe_store
from src.decisions import fold as decisions_fold
from src.decisions import validation as v
from src.decisions.fold import Decision

DIRECTORY = ("data", "decisions")
STORE_FILE = "decisions.jsonl"
# Above this size the store refuses new events with store_full instead of growing without bound.
MAX_STORE_BYTES = 8 * 1024 * 1024
ORIGINS = ("agent", "ui")


class FoldCache:
    """Each store's folded state, kept while its file's stamp (device, inode, size and modification
    time) stays the same, so a read of an unchanged queue costs one stat instead of a fold. The values
    are shared between threads and only read; the writers fold their own copy under the lock."""

    def __init__(self, limit: int = 32):
        self.limit = limit
        self._entries: OrderedDict[str, tuple[tuple, dict[str, Decision]]] = OrderedDict()
        self._lock = threading.Lock()

    def decisions(self, store: "DecisionStore") -> dict[str, Decision]:
        stamp = store.stamp()
        if stamp is None:
            return {}
        key = str(store.root)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] == stamp:
                self._entries.move_to_end(key)
                return entry[1]
        folded = decisions_fold.fold(store.read())  # a write meanwhile only makes the next read fold again
        with self._lock:
            self._entries[key] = (stamp, folded)
            self._entries.move_to_end(key)
            while len(self._entries) > self.limit:
                self._entries.popitem(last=False)
        return folded


CACHE = FoldCache()


class DecisionStore:
    """The decision queue of one workspace."""

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time,
                 cache: FoldCache | None = CACHE):
        self.root = Path(root)
        self.directory = self.root.joinpath(*DIRECTORY)
        self.path = self.directory / STORE_FILE
        self.clock = clock
        self.cache = cache

    # --- reading -------------------------------------------------------------------------------

    def read(self) -> list:
        """Every record of the file that parses as JSON, in order; [] while there is no file."""
        with safe_store.store_directory(self.root, DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return []
            with safe_store.store_file(directory, STORE_FILE, os.O_RDONLY, "rb", private=False) as handle:
                if handle is None:
                    return []
                return safe_store.read_records(handle.read(MAX_STORE_BYTES + 1), MAX_STORE_BYTES, self.path)

    def stamp(self) -> tuple[int, int, int, int] | None:
        """Device, inode, size and modification time of the file itself, never what a link names;
        None when there is none. The writers only append, so every write changes the size."""
        with safe_store.store_directory(self.root, DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return None
            try:
                if isinstance(directory, int):
                    info = os.stat(STORE_FILE, dir_fd=directory, follow_symlinks=False)
                else:
                    info = os.lstat(Path(directory) / STORE_FILE)
            except FileNotFoundError:
                return None
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def decisions(self) -> dict[str, Decision]:
        """Every decision by id. Through the cache the objects are shared: read them, never change them."""
        if self.cache is None:
            return decisions_fold.fold(self.read())
        return self.cache.decisions(self)

    def get(self, key: object) -> Decision | None:
        return self.decisions().get(v.decision_id(v.key("key", key)))

    # --- writing -------------------------------------------------------------------------------

    @contextlib.contextmanager
    def _writing(self):
        """The open file under its exclusive lock, and the decisions it held when the lock was taken."""
        with safe_store.store_directory(self.root, DIRECTORY, create=True, private=True) as directory, \
                safe_store.store_file(directory, STORE_FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND, "r+b",
                                      private=True) as handle, \
                safe_store.exclusive(handle, self.path):
            handle.seek(0)
            records = safe_store.read_records(handle.read(MAX_STORE_BYTES + 1), MAX_STORE_BYTES, self.path)
            yield handle, decisions_fold.fold(records)

    def apply(self, ops: object, *, origin: str, max_ops: int = v.MAX_OPS) -> dict:
        """Apply the operations of one call together, or none of them.

        ``origin`` is ``agent`` for decision_update and the import command, ``ui`` for the web UI;
        each takes only its own operations. A ``revision`` an operation names is the decision's
        revision as the caller read it, before this call. An ask that changes nothing writes nothing
        and answers ``unchanged``.
        """
        if origin not in ORIGINS:
            raise ValueError(origin)
        if not isinstance(ops, list) or not 1 <= len(ops) <= max_ops:
            raise v.refuse("invalid_request", f"ops is a list of 1 to {max_ops} operations")
        parsed = [v.parse_op(op, f"ops[{index}]", origin) for index, op in enumerate(ops)]
        with self._writing() as (handle, decisions):
            now = int(self.clock())
            before = {decision_id: decision.revision for decision_id, decision in decisions.items()}
            events, results = [], []
            for op in parsed:
                decision_id = op["id"] if "id" in op else v.decision_id(op["key"])
                expected = op["revision"]
                if expected is not None and expected != before.get(decision_id, 0):
                    raise v.refuse("stale_revision", f"{op['where']}: the decision is at revision "
                                                     f"{before.get(decision_id, 0)}, not {expected}")
                planned, change = self._plan(decisions, op, decision_id, now)
                for event in planned:
                    event.update(v=v.FORMAT_VERSION, at=v.iso(now), event=uuid.uuid4().hex[:12])
                    try:
                        decisions_fold.apply_event(decisions, event)
                    except v.DecisionError:
                        raise
                    except (KeyError, TypeError, ValueError) as error:  # the fold would skip it: never written
                        raise v.refuse("invalid_request", f"{op['where']}: the queue would skip this write "
                                                          f"({error})") from None
                    events.append(event)
                decision = decisions[decision_id]
                results.append({"key": decision.key, "id": decision.id, "revision": decision.revision,
                                "status": decision.status, "change": change})
            if events:
                batch = uuid.uuid4().hex[:12]
                for seq, event in enumerate(events):
                    event.update(batch=batch, seq=seq, of=len(events))
                if not all(decisions_fold.well_formed(event) for event in events):
                    raise v.refuse("invalid_request", "the queue would skip this write")  # never written
                data = "".join(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
                               for event in events).encode("utf-8")
                safe_store.append_line(handle, data, MAX_STORE_BYTES, self.path)
        return {"status": "applied" if events else "unchanged", "results": results}

    @staticmethod
    def _plan(decisions: dict[str, Decision], op: dict, decision_id: str, now: int) -> tuple[list[dict], str]:
        """The events one operation writes against the draft state, and what it changes. Each event
        is then applied by ``fold.apply_event``, which holds it to the same rules the fold does."""
        where, name = op["where"], op["op"]
        decision = decisions.get(decision_id)
        if name == "ask":
            if decision is None:
                for required in ("title", "question"):
                    if required not in op["fields"]:
                        raise v.refuse("invalid_request", f"{where}.{required} is required to create a decision")
                fields = {**v.DEFAULTS, **op["fields"]}
            else:
                if decision.status not in decisions_fold.LIVE:
                    raise v.refuse("decision_closed", f"{where}: the decision is {decision.status}; read its "
                                                      "answer with decision_view, or ask under a new key")
                fields = {**decision.fields, **op["fields"]}
            v.check_decision(where, op["key"], fields)
            if decision is not None and fields == decision.fields:
                return [], "unchanged"
            return [{"op": "ask", "id": decision_id, "key": op["key"], "fields": op["fields"]}], (
                "created" if decision is None else "revised")
        if decision is None:
            raise v.refuse("unknown_decision", f"{where}: no decision has this {'key' if 'key' in op else 'id'}")
        base = {"id": decision_id, "key": decision.key}
        if name == "comment":
            return [{**base, "op": "comment", "text": op["text"]}], "commented"
        if name == "reopen":
            if decision.status != "answered":
                raise v.refuse("invalid_transition", f"{where}: only an answered decision is reopened; "
                                                     f"this one is {decision.status}")
            return [{**base, "op": "reopen"}], "reopened"
        # Withdrawing, answering and deferring take an open or deferred decision only.
        if decision.status not in decisions_fold.LIVE:
            raise v.refuse("decision_closed", f"{where}: the decision is {decision.status}")
        if name == "withdraw":
            return [{**base, "op": "withdraw", "reason": op["reason"]}], "withdrawn"
        if name == "defer":
            if not now < op["until"] <= now + v.DEFER_MAX_SECONDS:
                raise v.refuse("invalid_request", f"{where}.until is in the future and at most 90 days ahead")
            return [{**base, "op": "defer", "until": v.iso(op["until"])}], "deferred"
        if name == "accept_recommended":
            if decision.status == "deferred" and not decisions_fold.due(decision, now):
                raise v.refuse("invalid_transition", f"{where}: the decision is deferred and not yet due")
            if decision.fields["recommended"] is None:
                raise v.refuse("invalid_transition", f"{where}: the decision has no recommended option")
            return [{**base, "op": "answer", "by": "ui", "option": decision.fields["recommended"],
                     "text": ""}], "answered"
        if op["option"] is not None and op["option"] not in {item["key"] for item in decision.fields["options"]}:
            raise v.refuse("unknown_option", f"{where}.option names no option of this decision")
        event = {**base, "op": "answer", "by": "chat" if name == "answer_from_chat" else "ui",
                 "option": op["option"], "text": op["text"]}
        if name == "answer_from_chat":
            event.update(quote=op["quote"], recorded_by=op["recorded_by"])
        return [event], "answered"

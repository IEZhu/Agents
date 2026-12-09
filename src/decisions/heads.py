"""The newest head the daemon has seen of each workspace's decision log, so that a rewritten tail is seen.

A rewritten and re-linked tail verifies on its own: its hashes agree again. What the log no longer
holds is a head a reader noted earlier. ``decision_heads.json`` in the service directory
(``src/daemon/state.py``), never in a workspace, keeps for each workspace's registry id the newest
``{seq, hash, at}`` the daemon's readers (the Decisions tab and the tools) have seen. A read of a log
that still holds that head moves it forward to the log's head now; a read of a log that no longer
holds it (another hash at that seq, or fewer events) keeps it and answers a warning instead, until
the log holds it again or a person removes the workspace's entry by hand after checking the log
(docs/decisions.md, The store). The file is the daemon's own state: the log's format says nothing of
it, and a process of the same user that rewrites both the log and this file is a limit it does not
lift. The file is replaced whole and atomically and is readable by this user only (0600).
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time

from src.daemon.state import atomic_private
from src.decisions import validation as v
from src.decisions.fold import Folded
from src.file_lock import file_lock

FILE = "decision_heads.json"
VERSION = 1


def _valid(entry: object) -> bool:
    return (isinstance(entry, dict) and set(entry) == {"seq", "hash", "at"} and isinstance(entry["seq"], int)
            and not isinstance(entry["seq"], bool) and entry["seq"] >= 0 and isinstance(entry["hash"], str)
            and v.is_stamp(entry["at"]))


class HeadBook:
    """The heads the daemon saw, per workspace registry id."""

    def __init__(self, directory: Path | str, clock=time.time):
        self.directory = Path(directory)
        self.path = self.directory / FILE
        self.clock = clock
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return {}  # unreadable: kept nothing, as a missing file does; the next head seen starts it again
        heads = value.get("heads") if isinstance(value, dict) and value.get("v") == VERSION else None
        if not isinstance(heads, dict):
            return {}
        return {key: entry for key, entry in heads.items() if isinstance(key, str) and _valid(entry)}

    def check(self, workspace: str | None, state: Folded) -> dict | None:
        """The head this installation saw of the workspace's log before, ``{seq, hash, at}``, when the
        log no longer holds it; else None, after keeping the log's head when it is newer. A file that
        cannot be written keeps nothing and never keeps a queue from being read."""
        if not workspace:
            return None
        try:
            with self._lock, file_lock(self.directory / (FILE + ".lock")):
                heads = self._read()
                seen = heads.get(workspace)
                if seen is not None and not state.holds(seen):
                    return dict(seen)
                head = state.head
                if seen is not None and seen["seq"] >= head["seq"]:
                    return None
                heads[workspace] = {"seq": head["seq"], "hash": head["hash"], "at": v.iso(self.clock())}
                atomic_private(self.path, json.dumps({"v": VERSION, "heads": heads}, indent=2) + "\n")
                self.path.chmod(0o600)
                return None
        except (OSError, ValueError):
            return None

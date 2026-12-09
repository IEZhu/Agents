"""The Decisions tab of the web UI: the registered workspaces' decision queues, answered by the user.

A queue lives in ``<workspace>/data/decisions/`` (``src/decisions/store.py``); these routes serve the
queues of the workspaces in the daemon's registry, addressed by the registry's workspace id and never by
a path from the request, behind the UI session and the page header.

- ``GET /ui/api/decisions/list?status=``: per registered workspace that has a queue (its id and display
  name), the decisions the status shows as cards (every field but the history) in the queue's order,
  with counts by status and by group, the answered decisions whose review date has come, counts of
  the answers per signer, the log's head and whether its chain verifies. ``status`` is ``open`` (the
  default, with the deferred decisions now due), ``answered``, ``deferred``, ``withdrawn``,
  ``review_due`` or ``all``. Beside them ``waiting``, the Also waiting strip: per registered workspace,
  how many nodes of its open work maps need attention, counts only.
- ``GET /ui/api/decisions/one?workspace=&id=``: one decision with its history.
- ``POST /ui/api/decisions/act`` ``{workspace, id, action, …, revision}``: the user's answer,
  deferral, comment, reopening, outcome or opening of one decision.
- ``POST /ui/api/decisions/batch`` ``{workspace, action: accept_recommended, items: [{id, revision}]}``:
  each listed decision answered with its recommended option, all or none.

The POSTs need the UI session, a matching Origin and the ``X-Agents-UI`` header, as every mutation of
the page does (``flows_ui.py``), and count as activity; the GETs are the page's polls and do not. A
revision that is no longer the decision's answers 409 with ``stale_revision``, any other refusal 400
with its code. Reads and writes run on two threads of their own, so a slow fold never holds the daemon's
shared executor, and no answer names a path: a refusal that would quote one says what failed instead.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.decisions import fold
from src.decisions import validation as v
from src.decisions.store import DecisionStore
from src.safe_store import StoreError
from src.workmap import web
from src.workmap.store import WorkmapStore, map_key
from src.workmap.view import needs_attention
from .state import read_json
from .workspaces import WorkspaceError

PREFIX = "/ui/api/decisions"
# The cards of one workspace a listing sends; the rest are counted in ``omitted``.
CARDS_MAX = 200
BODY_MAX = 64 * 1024
ACTIONS = {"answer": ("option", "text", "confidence", "expected", "review_at", "reveal"), "defer": ("until",),
           "comment": ("text",), "reopen": (), "outcome": ("verdict", "note", "links"), "reveal": ()}
LIST_FILTERS = (*v.STATUSES, "review_due", "all")
_STATUS = {"stale_revision": 409, "unknown_decision": 404, "store_full": 507, "workspace_invalid": 400,
           "workspace_required": 400, "chain_broken": 409, "needs_newer_reader": 409, "already_open": 409}
# Refusals whose message names no path; any other is answered with a plain sentence instead.
_PLAIN = {"invalid_request", "invalid_link", "unknown_option", "unknown_decision", "stale_revision",
          "decision_closed", "invalid_transition", "ui_only", "chain_broken", "needs_newer_reader", "already_open",
          "addendum_conflict"}
_WORDS = {"store_full": "the decision queue is full; archive its file by hand to start a new one"}
_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    """The decision routes' own two threads, made on first use and shared by the process."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agents-decisions")
        return _executor


def is_decisions_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class DecisionsUIError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


class DecisionsUI:
    def __init__(self, service, maps: web.FoldCache | None = None, clock=time.time):
        self.service = service
        # The Work map tab's cache when the page serves both: one fold of a map per change.
        self.maps = maps or web.FoldCache()
        self.clock = clock

    async def handle(self, request: Request, path: str):
        query = request.query_params
        reads = {PREFIX + "/list": lambda: self.listing(query.get("status", "")),
                 PREFIX + "/one": lambda: self.one(query.get("workspace", ""), query.get("id", ""))}
        writes = {PREFIX + "/act": self.act, PREFIX + "/batch": self.batch}
        if path in reads:
            if request.method != "GET":
                return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "GET"})
            work = reads[path]
        elif path in writes:
            if request.method != "POST":
                return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "POST"})
            try:
                body = await self._body(request)
            except DecisionsUIError as error:
                return self._refusal(error.code, str(error), error.status)
            work = lambda: writes[path](body)  # noqa: E731
        else:
            return self._json({"error": "not_found"}, 404)
        try:
            answer = await asyncio.get_running_loop().run_in_executor(_pool(), work)
        except DecisionsUIError as error:
            return self._refusal(error.code, str(error), error.status)
        except StoreError as error:  # DecisionError and WorkmapError are StoreError
            message = str(error) if error.code in _PLAIN else _WORDS.get(
                error.code, "the repository's decision queue cannot be read")
            return self._refusal(error.code, message, _STATUS.get(error.code, 400 if error.code in _PLAIN else 500))
        except WorkspaceError as error:
            return self._refusal(str(error), "the workspace is not registered or is gone", 400)
        except OSError as error:
            return self._refusal("storage_error", error.strerror or "read failed", 500)
        try:
            return self._json(answer)
        except (ValueError, UnicodeError):  # a value JSON cannot carry: one queue never takes a route down
            return self._refusal("unencodable", "the queue holds a value that cannot be sent", 500)

    @staticmethod
    def _json(value, status=200, **kwargs):
        headers = {"Cache-Control": "no-store", **kwargs.pop("headers", {})}
        return JSONResponse(value, status, headers=headers, **kwargs)

    def _refusal(self, code: str, message: str, status: int):
        return self._json({"status": "error", "code": code, "error": f"{code}: {message}"}, status)

    @staticmethod
    async def _body(request: Request) -> dict:
        raw = await request.body()
        if len(raw) > BODY_MAX:
            raise DecisionsUIError("invalid_request", f"the request is larger than {BODY_MAX} bytes", 413)
        try:
            value = json.loads(raw or b"{}")
        except ValueError:
            raise DecisionsUIError("invalid_request", "the body is JSON") from None
        if not isinstance(value, dict):
            raise DecisionsUIError("invalid_request", "the body is a JSON object")
        return value

    # --- workspaces ------------------------------------------------------------------------------

    def _workspaces(self) -> list[tuple[str, Path]]:
        """The registered workspaces that still resolve, as the other tabs accept them."""
        try:
            records = read_json(self.service.registry.path, {})
        except ValueError:
            raise DecisionsUIError("registry_unreadable", "the workspace registry cannot be read", 500) from None
        found = []
        for identity in (records if isinstance(records, dict) else {}):
            try:
                found.append((identity, Path(self.service.registry.resolve(identity))))
            except WorkspaceError:
                continue
        return found

    def _store(self, workspace: object) -> DecisionStore:
        if not isinstance(workspace, str):
            raise WorkspaceError("workspace_required")
        return DecisionStore(self.service.registry.resolve(workspace))

    def _attention(self, root: Path) -> dict | None:
        """How many nodes of the workspace's open work maps need attention, and in how many maps,
        among the maps the Work map tab lists; None when none does or the maps cannot be read."""
        store = WorkmapStore(root)
        try:
            names, _ = store.newest()
        except (StoreError, OSError):
            return None
        nodes = maps = 0
        for name in names:
            try:
                workmap = self.maps.fold(store, name).workmap
            except (StoreError, OSError):
                continue
            if workmap is None or workmap.closed or f"{map_key(workmap.task_id)}.jsonl" != name:
                continue
            count = sum(1 for node in workmap.nodes.values() if needs_attention(node))
            nodes, maps = nodes + count, maps + bool(count)
        return {"nodes": nodes, "maps": maps} if nodes else None

    # --- reads -------------------------------------------------------------------------------------

    def listing(self, status: str) -> dict:
        status = status or "open"
        if status not in LIST_FILTERS:
            raise StoreError("invalid_request", f"status is one of {', '.join(LIST_FILTERS)}")
        now, out, waiting = self.clock(), [], []
        for identity, root in self._workspaces():
            try:
                state = DecisionStore(root).state()
            except (StoreError, OSError):
                out.append({"workspace": identity, "name": root.name, "unreadable": True, "total": 0,
                            "counts": {}, "groups": {}, "decisions": [], "omitted": 0, "review": [], "stats": {},
                            "chain_head": None, "integrity": None})
                state = None
            if state is not None and (state.decisions or state.head["seq"]):
                decisions = state.decisions
                shown = fold.ordered([item for item in decisions.values() if fold.listed(item, status, now)])
                groups: dict[str, int] = {}
                for item in shown:
                    groups[item.fields["group"]] = groups.get(item.fields["group"], 0) + 1
                review = fold.ordered([item for item in decisions.values() if fold.review_due(item, now)])
                out.append({"workspace": identity, "name": root.name, "total": len(decisions),
                            "counts": fold.counts(state, decisions.values(), now), "groups": groups,
                            "decisions": [fold.card(state, item, now) for item in shown[:CARDS_MAX]],
                            "omitted": max(0, len(shown) - CARDS_MAX),
                            "review": [fold.card(state, item, now) for item in review[:CARDS_MAX]],
                            "stats": fold.stats(decisions.values()), "chain_head": dict(state.head),
                            "integrity": dict(state.integrity)})
            attention = self._attention(root)
            if attention:
                waiting.append({"workspace": identity, "name": root.name, **attention})
        out.sort(key=lambda item: (item["name"].lower(), item["workspace"]))
        waiting.sort(key=lambda item: (item["name"].lower(), item["workspace"]))
        return {"status": status, "workspaces": out, "waiting": waiting}

    def one(self, workspace: str, decision_id: str) -> dict:
        store = self._store(workspace)
        state = store.state()
        found = state.decisions.get(v.decision_ref("id", decision_id))
        if found is None:
            raise StoreError("unknown_decision", "no decision has this id")
        return {"workspace": workspace, "name": store.root.name, "decision": fold.record(state, found, self.clock())}

    # --- the user's actions --------------------------------------------------------------------------

    @staticmethod
    def _act_ops(body: dict, *, extra=()) -> list[dict]:
        action = body.get("action")
        if action not in ACTIONS:
            raise StoreError("invalid_request", f"action is one of {', '.join(ACTIONS)}")
        fields = ACTIONS[action]
        if set(body) - {"workspace", "id", "action", "revision", *fields, *extra}:
            raise StoreError("invalid_request", f"{action} takes workspace, id, revision"
                                                + "".join(f", {name}" for name in fields))
        return [{"op": action, "id": body.get("id"), "revision": body.get("revision"),
                 **{name: body[name] for name in fields if name in body}}]

    @staticmethod
    def _batch_ops(body: dict, *, extra=()) -> list[dict]:
        if body.get("action") != "accept_recommended":
            raise StoreError("invalid_request", "action is accept_recommended")
        if set(body) - {"workspace", "action", "items", *extra}:
            raise StoreError("invalid_request", "accept_recommended takes workspace, action and items")
        items = body.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= v.MAX_OPS:
            raise StoreError("invalid_request", f"items is a list of 1 to {v.MAX_OPS} {{id, revision}}")
        ops = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or set(item) - {"id", "revision"}:
                raise StoreError("invalid_request", f"items[{index}] is {{id, revision}}")
            ops.append({"op": "accept_recommended", "id": item.get("id"), "revision": item.get("revision")})
        return ops

    def act(self, body: dict) -> dict:
        ops = self._act_ops(body)
        store = self._store(body.get("workspace"))
        result = store.apply(ops, origin="ui")["results"][0]
        state = store.state()
        return {"status": "applied", "workspace": body["workspace"], "result": result,
                "decision": fold.card(state, state.decisions[result["id"]], self.clock())}

    def batch(self, body: dict) -> dict:
        ops = self._batch_ops(body)
        store = self._store(body.get("workspace"))
        return {"status": "applied", "workspace": body["workspace"],
                "results": store.apply(ops, origin="ui")["results"]}

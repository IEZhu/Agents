"""The Graphs tab of the web UI: read domain and research graphs of registered workspaces.

Every route only reads. Graphs live in ``<workspace>/data/graphs/`` (``src/graphs/store.py``);
these routes serve them behind the UI session and ``X-Agents-UI`` header, addressed by the
registry's workspace id and never by a filesystem path. Cross-graph work-map statuses reuse
the Work map tab's ``FoldCache``.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.graphs import web
from src.graphs.store import GraphError, GraphStore, _graph_id
from src.safe_store import StoreError
from .state import read_json
from .workspaces import WorkspaceError

PREFIX = "/ui/api/graphs"
_STATUS = {
    "unknown_graph": 404, "unknown_node": 404, "invalid_request": 400,
    "key_collision": 409, "graph_too_large": 413, "workspace_invalid": 400, "workspace_required": 400,
}
_PLAIN = {"unknown_graph", "unknown_node", "invalid_request", "key_collision", "graph_too_large"}
_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _reads() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agents-graphs")
        return _executor


def is_graphs_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class GraphsUIError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


class GraphsUI:
    def __init__(self, service, *, workmap_cache=None):
        self.service = service
        self.cache = web.GraphFoldCache()
        self.workmap_cache = workmap_cache

    async def handle(self, request: Request, path: str):
        if request.method != "GET":
            return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "GET"})
        query = request.query_params
        routes = {
            PREFIX + "/list": self.list_all,
            PREFIX + "/graph": lambda: self.graph(query.get("workspace", ""), query.get("graph_id", "")),
            PREFIX + "/node": lambda: self.node(query.get("workspace", ""), query.get("graph_id", ""),
                                                query.get("node", "")),
        }
        work = routes.get(path)
        if work is None:
            return self._json({"error": "not_found"}, 404)
        try:
            answer = await asyncio.get_running_loop().run_in_executor(_reads(), work)
        except GraphsUIError as error:
            return self._json({"status": "error", "error": f"{error.code}: {error}"}, error.status)
        except StoreError as error:
            message = str(error) if error.code in _PLAIN else "the repository's domain graph files cannot be read"
            return self._json({"status": "error", "error": f"{error.code}: {message}"},
                              _STATUS.get(error.code, 500))
        except WorkspaceError as error:
            return self._json({"status": "error", "error": f"{error}: the workspace is not registered or is gone"},
                              400)
        except OSError as error:
            return self._json({"status": "error", "error": f"storage_error: {error.strerror or 'read failed'}"}, 500)
        try:
            return self._json(answer)
        except (ValueError, UnicodeError):
            return self._json({"status": "error", "error": "unencodable: graph holds a value that cannot be sent"},
                              500)

    @staticmethod
    def _json(value, status=200, **kwargs):
        headers = {"Cache-Control": "no-store", **kwargs.pop("headers", {})}
        return JSONResponse(value, status, headers=headers, **kwargs)

    def _workspaces(self) -> list[tuple[str, Path]]:
        try:
            records = read_json(self.service.registry.path, {})
        except ValueError:
            raise GraphsUIError("registry_unreadable", "the workspace registry cannot be read", 500) from None
        found = []
        for identity in (records if isinstance(records, dict) else {}):
            try:
                found.append((identity, Path(self.service.registry.resolve(identity))))
            except WorkspaceError:
                continue
        return found

    def _store(self, workspace: str) -> GraphStore:
        return GraphStore(self.service.registry.resolve(workspace))

    def list_all(self) -> dict:
        out = []
        for identity, root in self._workspaces():
            try:
                listed = web.list_graphs(GraphStore(root), self.cache)
            except (StoreError, OSError):
                out.append({"workspace": identity, "name": root.name, "unreadable": True, "total": 0, "graphs": []})
                continue
            if not listed["total"]:
                continue
            out.append({"workspace": identity, "name": root.name, **listed})
        out.sort(key=lambda repo: repo["name"].lower())
        out.sort(key=lambda repo: max((item["updated"] or "" for item in repo["graphs"]), default=""), reverse=True)
        return {"workspaces": out}

    def _find(self, graph_id: str) -> tuple[str, int]:
        graph_id = _graph_id(graph_id)
        newest, found, candidates = "", None, 0
        for identity, root in self._workspaces():
            try:
                loaded = self.cache.load(GraphStore(root), graph_id)
            except (StoreError, OSError):
                continue
            if loaded is None or not loaded.initialized:
                continue
            candidates += 1
            stamp = loaded.updated or ""
            if found is None or stamp > newest:
                newest, found = stamp, identity
        if found is None:
            raise GraphError("unknown_graph", f"no registered workspace has a domain graph {graph_id}")
        return found, candidates

    def graph(self, workspace: str, graph_id: str) -> dict:
        extra = {}
        if not workspace:
            workspace, extra["candidates"] = self._find(graph_id)
        root = self.service.registry.resolve(workspace)
        return {
            "workspace": workspace,
            "name": Path(root).name,
            **web.load_graph(GraphStore(root), graph_id, self.cache, workmap_cache=self.workmap_cache),
            **extra,
        }

    def node(self, workspace: str, graph_id: str, node_id: str) -> dict:
        return {
            "workspace": workspace,
            **web.node_record(self._store(workspace), graph_id, node_id, self.cache,
                              workmap_cache=self.workmap_cache),
        }

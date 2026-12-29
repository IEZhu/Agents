"""Binds Domain Graphs to subagent preparation (graph_inputs) and contract-scoped proposals."""
from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
import re
import uuid

from pydantic import ValidationError

from src.artifacts import tools as artifact_tools
from src.artifacts.store import ArtifactError
from src.daemon.workspaces import WorkspaceError, resolve_client_context
from src.engine import subagent_exchange
from src.graphs import bridge
from src.graphs.store import GraphError, GraphStore
from src.workmap.store import WorkmapStore

HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_GRAPH_INPUTS = 10
SLICE_BUDGET = 4_000
TEXT_MEDIA_TYPE = "text/markdown"


def _validate_specs(raw: object) -> list[tuple[str, str, int]]:
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_GRAPH_INPUTS):
        raise GraphError("invalid_request", f"graph_inputs is a list of 1 to {MAX_GRAPH_INPUTS} "
                                            "'<graph_id>/<node_id>[@<1..3>]' specs")
    parsed: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        gid, nid, depth = bridge.parse_graph_input_spec(item)
        if (gid, nid) in seen:
            raise GraphError("invalid_request", f"graph_inputs names {gid}/{nid} more than once")
        seen.add((gid, nid))
        parsed.append((gid, nid, depth))
    return parsed


def _render_slices(root: Path, specs: list[tuple[str, str, int]]) -> list[tuple[str, str, str]]:
    """Load each referenced Domain Graph once and render pinned epistemic slices."""
    store = GraphStore(root)
    loaded = {}
    overlays = {}
    slices: list[tuple[str, str, str]] = []
    for gid, nid, depth in specs:
        if gid not in loaded:
            graph = store.load(gid)
            if graph is None or not graph.initialized:
                raise GraphError("unknown_graph", f"no domain graph {gid}")
            loaded[gid] = graph
            overlays[gid] = bridge.build_overlay(graph, root)
        graph = loaded[gid]
        cid = graph.resolve_id(nid)
        if cid not in graph.nodes:
            raise GraphError("unknown_node", f"graph {gid} has no node {nid}")
        text = bridge.slice_subgraph(graph, [cid], depth=depth, budget=SLICE_BUDGET, overlay=overlays[gid])
        slices.append((gid, cid, text))
    return slices


def _data(answer: dict) -> dict:
    if answer.get("status") != "ok":
        error = answer.get("error") or {}
        raise ArtifactError(error.get("code", "artifact_unavailable"),
                            error.get("message", "Artifact storage is unavailable."))
    return answer["data"]


async def prepare_inputs(ctx, task_id: str | None, graph_inputs: object,
                         artifact_manifest: dict | None, *,
                         base_manifest: dict | None = None,
                         workspace: str | None = None
                         ) -> tuple[str, str, dict, list[tuple[str, str]]]:
    """Render and pin Domain Graph slices into an artifact manifest for a delegated worker.

    Returns ``(workspace_root, effective_task_id, verified_manifest, resolved_targets)``, where
    ``resolved_targets`` is ``[(graph_id, canonical_node_id), ...]``.
    When ``base_manifest`` is provided (from ``workmap_inputs``), its entries are preserved in
    the new combined manifest so the worker receives both work-map results and graph slices.
    """
    if artifact_manifest is not None:
        raise GraphError("invalid_request", "graph_inputs builds the artifact manifest; "
                                            "do not pass artifact_manifest too")
    specs = _validate_specs(graph_inputs)
    client = await resolve_client_context(ctx, workspace)
    root = client.require_root()
    client.require_workspace_match()
    try:
        slices = await asyncio.to_thread(partial(_render_slices, root, specs))
    except OSError:
        raise GraphError("graph_unavailable", "The domain graph could not be read; try again.") from None

    effective_task_id = task_id or f"graph-{uuid.uuid4().hex[:12]}"
    owned, service = False, None
    try:
        client, service, owned = await artifact_tools.resolve_service(ctx, client)
        entries: list[dict] = []
        if base_manifest is not None:
            for item in base_manifest.get("entries") or []:
                art = item.get("artifact") if isinstance(item.get("artifact"), dict) else item
                entries.append({
                    "artifact_id": art["artifact_id"],
                    "sha256": art["sha256"],
                    "required": item.get("required", True),
                    "purpose": item.get("purpose", "Pinned task input"),
                })
        targets: list[tuple[str, str]] = []
        for gid, cid, text in slices:
            published = _data(await service.call("artifact_publish", client, {
                "content": text,
                "name": f"graph-{gid}-{cid}.md",
                "media_type": TEXT_MEDIA_TYPE,
            }))
            entries.append({
                "artifact_id": published["artifact_id"],
                "sha256": published["sha256"],
                "required": True,
                "purpose": f"Domain graph slice {gid}/{cid}",
            })
            targets.append((gid, cid))
        created = _data(await service.call("artifact_manifest_create", client, {
            "task_id": effective_task_id,
            "entries": entries,
        }))
        verified = await service.verify_snapshot(client, created)
        return str(root), effective_task_id, verified, targets
    except (ArtifactError, WorkspaceError):
        raise
    except (OSError, ValueError, ValidationError):
        raise ArtifactError("artifact_unavailable", "The artifact store could not pin graph inputs.") from None
    finally:
        if owned and service is not None:
            await service.close()


def record_investigates_links(root: str | Path, task_id: str, workmap_node: str,
                              targets: list[tuple[str, str]]) -> None:
    """Record ``investigates`` links on each Domain Graph targeted by a prepared work-map node."""
    by_graph: dict[str, list[str]] = {}
    for gid, cid in targets:
        by_graph.setdefault(gid, []).append(cid)
    store = GraphStore(root)
    for gid, nids in by_graph.items():
        try:
            store.apply(gid, [{
                "op": "link_workmap",
                "task_id": task_id,
                "workmap_node": workmap_node,
                "targets": nids,
                "relation": "investigates",
            }])
        except (GraphError, OSError):
            # Linking is best-effort after work-map preparation; never fail an already prepared worker.
            continue


def resolve_proposal_contract(contract_revision: object) -> tuple[Path | None, dict]:
    """Resolve a stored worker contract for staged graph proposals.

    Returns ``(bound_workspace_root_or_None, proposal_meta)``.
    """
    if not isinstance(contract_revision, str) or not HEX64.fullmatch(contract_revision):
        raise GraphError("invalid_request", "contract_revision must be 64 lowercase hexadecimal characters")
    try:
        contract = subagent_exchange.load_contract(contract_revision)
    except Exception:
        raise GraphError("contract_unknown", f"no stored contract for revision {contract_revision[:12]}") from None
    binding = contract.get("workmap") if isinstance(contract, dict) else None
    meta: dict = {
        "author": contract.get("agent_name") or "worker",
        "contract_revision": contract_revision,
        "default_level": "V1",
    }
    bound_root: Path | None = None
    if isinstance(binding, dict) and binding.get("root") and binding.get("node"):
        bound_root = Path(binding["root"])
        task_id = contract.get("task_id")
        w_node = binding["node"]
        meta["workmap_task"] = task_id
        meta["workmap_node"] = w_node
        # Verify the bound work map is open and this contract is still the node's current attempt.
        try:
            wm = WorkmapStore(bound_root).load(task_id)
        except Exception:
            raise GraphError("workmap_unavailable", "The bound work map could not be read.") from None
        if wm is None:
            raise GraphError("unknown_map", f"bound work map {task_id} no longer exists")
        if wm.closed:
            raise GraphError("map_closed", f"bound work map {task_id} is closed; proposals are no longer accepted")
        node = wm.nodes.get(w_node)
        if node is None:
            raise GraphError("unknown_node", f"bound work-map node {w_node} no longer exists")
        refs = node.get("refs") or {}
        if refs.get("contract_revision") != contract_revision:
            raise GraphError("stale_contract", f"node {w_node} was prepared again; this contract is no longer current")
        sha = refs.get("result_sha256")
        if sha:
            meta["result_sha256"] = sha
        if node.get("level") in ("V1", "V2", "V3", "V4"):
            meta["default_level"] = node["level"]
    return bound_root, meta

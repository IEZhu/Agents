"""Binds Domain Graphs to subagent preparation (graph_inputs) and contract-scoped proposals."""
from __future__ import annotations

import asyncio
from functools import partial
import hashlib
from pathlib import Path
import re
import uuid

from pydantic import ValidationError

from src import graph_storage
from src.artifacts import tools as artifact_tools
from src.artifacts.store import ArtifactError
from src.daemon.workspaces import WorkspaceError, WorkspaceMismatch, resolve_client_context
from src.engine import subagent_exchange
from src.graphs import bridge
from src.graphs.store import GraphError, GraphStore, graph_key
from src.safe_store import StoreError
from src.workmap.store import UNSETTLING, WorkmapStore, map_key

HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_GRAPH_INPUTS = 10
SLICE_BUDGET = 4_000
ARTIFACT_NAME_MAX = 120
TEXT_MEDIA_TYPE = "text/markdown"


def _slice_artifact_name(gid: str, cid: str) -> str:
    """Build a valid <=120-char artifact filename without separators."""
    raw = f"graph-{gid}-{cid}.md"
    if len(raw) <= ARTIFACT_NAME_MAX:
        return raw
    digest = hashlib.sha256(f"{gid}/{cid}".encode("utf-8")).hexdigest()[:8]
    keep = ARTIFACT_NAME_MAX - len(f"graph---{digest}.md")
    cid_part = cid[:min(len(cid), 32)]
    gid_part = gid[:max(1, keep - len(cid_part))]
    return f"graph-{gid_part}-{cid_part}-{digest}.md"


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


def _render_slices(base_root: Path, physical_root: Path | None, specs: list[tuple[str, str, int]], *,
                   exclude_investigates: tuple[str, str] | None = None
                   ) -> tuple[list[tuple[str, str, str]], dict[str, Path]]:
    """Load each referenced Domain Graph once from its own resolved root and render pinned slices.

    Resolves each ``graph_id`` independently across ``physical_root`` and ``base_root`` so mixed
    tracked and legacy ``graph_inputs`` pin into one manifest regardless of order, while overlays
    read claims from ``base_root`` and work maps across both roots.
    """
    loaded = {}
    overlays = {}
    graph_roots: dict[str, Path] = {}
    resolved_order: list[tuple[str, str]] = []
    resolved_depth: dict[tuple[str, str], int] = {}
    wm_loader = bridge.workmap_loader_for_roots(physical_root or base_root, base_root)
    for gid, nid, depth in specs:
        if gid not in loaded:
            try:
                gkey = graph_key(gid)
            except UnicodeEncodeError:
                raise GraphError("invalid_request", f"invalid graph_id {gid!r}") from None
            g_root = graph_storage.resolve_workspace_root(base_root, physical_root, "domain", item_key=gkey)
            graph = GraphStore(g_root).load(gid)
            if graph is None or not graph.initialized:
                raise GraphError("unknown_graph", f"no domain graph {gid}")
            loaded[gid] = graph
            try:
                graph_roots[gid] = graph_storage.resolve_workspace_root(
                    base_root, physical_root, "domain", item_key=gkey, writing=True)
            except StoreError:
                pass  # Read-only reference (e.g. main-checkout tracked graph): pin slice, skip investigates write.
            overlays[gid] = bridge.build_overlay(
                graph, g_root, claim_root=base_root, workmap_loader=wm_loader,
                exclude_investigates=exclude_investigates,
            )
        graph = loaded[gid]
        cid = graph.resolve_id(nid)
        if cid not in graph.nodes:
            raise GraphError("unknown_node", f"graph {gid} has no node {nid}")
        key = (gid, cid)
        if key not in resolved_depth:
            resolved_order.append(key)
            resolved_depth[key] = depth
        else:
            resolved_depth[key] = max(resolved_depth[key], depth)
    slices: list[tuple[str, str, str]] = []
    for gid, cid in resolved_order:
        graph = loaded[gid]
        rev_for_slice = graph.content_revision if exclude_investigates is not None else graph.revision
        text = bridge.slice_subgraph(graph, [cid], depth=resolved_depth[(gid, cid)], budget=SLICE_BUDGET,
                                     overlay=overlays[gid], revision_override=rev_for_slice)
        slices.append((gid, cid, text))
    return slices, graph_roots


def _data(answer: dict) -> dict:
    if answer.get("status") != "ok":
        error = answer.get("error") or {}
        raise ArtifactError(error.get("code", "artifact_unavailable"),
                            error.get("message", "Artifact storage is unavailable."))
    return answer["data"]


async def _reusable_graph_manifest(service, client, root: Path, task_id: str, workmap_node: str,
                                   attempt_id: str, expected_sig: list[tuple[str, str]]) -> dict | None:
    """Reuse the work-map node's current contract manifest on a same-attempt retry when all
    pinned entries (work-map inputs + domain-graph slices) match byte-for-byte."""
    try:
        workmap = await asyncio.to_thread(WorkmapStore(root).load, task_id)
    except (OSError, Exception):
        return None
    node = workmap.nodes.get(workmap_node) if workmap is not None else None
    refs = (node or {}).get("refs") or {}
    if (node is None or node["status"] not in ("prepared", "needs_attention")
            or refs.get("attempt_id") != attempt_id):
        return None
    try:
        manifest = subagent_exchange.load_contract(refs.get("contract_revision")).get("artifact_manifest")
    except Exception:
        return None
    if not isinstance(manifest, dict):
        return None
    existing_sig: list[tuple[str, str]] = []
    for item in manifest.get("entries") or []:
        art = item.get("artifact") if isinstance(item.get("artifact"), dict) else item
        existing_sig.append((item.get("purpose", ""), art.get("sha256", "")))
    if existing_sig != expected_sig:
        return None
    try:
        return await service.verify_snapshot(client, manifest)
    except (ArtifactError, WorkspaceError, OSError, ValueError, ValidationError):
        return None


def _current_contract_manifest_id(root: Path, task_id: str, workmap_node: str) -> str | None:
    try:
        workmap = WorkmapStore(root).load(task_id)
        node = workmap.nodes.get(workmap_node) if workmap is not None else None
        crev = ((node or {}).get("refs") or {}).get("contract_revision")
        if not crev:
            return None
        manifest = subagent_exchange.load_contract(crev).get("artifact_manifest")
        return manifest.get("manifest_id") if isinstance(manifest, dict) else None
    except Exception:
        return None


async def release_manifest(ctx, manifest: dict | None, *, workspace: str | None = None) -> None:
    """Best-effort release of a newly created manifest when preparation fails or is superseded."""
    if not isinstance(manifest, dict) or not manifest.get("manifest_id") or not manifest.get("sha256"):
        return
    owned, service = False, None
    try:
        client = await resolve_client_context(ctx, workspace)
        client, service, owned = await artifact_tools.resolve_service(ctx, client)
        await service.call("artifact_manifest_release", client, {
            "manifest_id": manifest["manifest_id"],
            "manifest_sha256": manifest["sha256"],
        })
    except Exception:
        pass
    finally:
        if owned and service is not None:
            await service.close()


async def prepare_inputs(ctx, task_id: str | None, graph_inputs: object,
                         artifact_manifest: dict | None, *,
                         base_manifest: dict | None = None,
                         workmap_node: str | None = None,
                         workmap_root: str | Path | None = None,
                         attempt_id: str | None = None,
                         workspace: str | None = None
                         ) -> tuple[dict[str, Path], str, dict, list[tuple[str, str]], bool]:
    """Render and pin Domain Graph slices into an artifact manifest for a delegated worker.

    Returns ``(graph_roots, effective_task_id, verified_manifest, resolved_targets, created_new)``.
    When ``base_manifest`` is provided (from ``workmap_inputs``), its non-graph entries are
    preserved in the combined manifest and any newly created intermediate ``base_manifest``
    (not already held by the work-map node's current contract) is released once replaced.
    """
    if artifact_manifest is not None:
        raise GraphError("invalid_request", "graph_inputs builds the artifact manifest; "
                                            "do not pass artifact_manifest too")
    client = await resolve_client_context(ctx, workspace)
    base_root = client.require_root()
    client.require_workspace_match()
    physical = client.report_root()
    tkey = None
    if isinstance(task_id, str) and task_id:
        try:
            tkey = map_key(task_id)
        except UnicodeEncodeError:
            tkey = None
    wm_root = (Path(workmap_root) if workmap_root is not None else graph_storage.resolve_workspace_root(
        base_root, physical, "workmap", item_key=tkey))
    existing_mid = (await asyncio.to_thread(_current_contract_manifest_id, wm_root, task_id, workmap_node)
                    if workmap_node and task_id else None)

    async def _release_fresh_base(active_service=None) -> None:
        if (isinstance(base_manifest, dict) and base_manifest.get("manifest_id")
                and base_manifest.get("sha256") and base_manifest["manifest_id"] != existing_mid):
            if active_service is not None:
                try:
                    await active_service.call("artifact_manifest_release", client, {
                        "manifest_id": base_manifest["manifest_id"],
                        "manifest_sha256": base_manifest["sha256"],
                    })
                except Exception:
                    pass
            else:
                await release_manifest(ctx, base_manifest, workspace=workspace)

    try:
        specs = _validate_specs(graph_inputs)
    except GraphError:
        await _release_fresh_base()
        raise

    exclude = (task_id, workmap_node) if task_id and workmap_node else None
    try:
        slices, graph_roots = await asyncio.to_thread(
            partial(_render_slices, base_root, physical, specs, exclude_investigates=exclude))
    except GraphError:
        await _release_fresh_base()
        raise
    except OSError:
        await _release_fresh_base()
        raise GraphError("graph_unavailable", "The domain graph could not be read; try again.") from None

    effective_task_id = task_id or f"graph-{uuid.uuid4().hex[:12]}"
    base_entries: list[dict] = []
    if base_manifest is not None:
        for item in base_manifest.get("entries") or []:
            purpose = item.get("purpose", "Pinned task input")
            # A reused workmap_inputs manifest already holds previous graph slices; drop them
            # before comparing/rebuilding so current slices are never duplicated.
            if isinstance(purpose, str) and purpose.startswith("Domain graph slice "):
                continue
            art = item.get("artifact") if isinstance(item.get("artifact"), dict) else item
            base_entries.append({
                "artifact_id": art["artifact_id"],
                "sha256": art["sha256"],
                "required": item.get("required", True),
                "purpose": purpose,
            })
    targets = [(gid, cid) for gid, cid, _ in slices if gid in graph_roots]
    expected_sig = [(e["purpose"], e["sha256"]) for e in base_entries] + [
        (f"Domain graph slice {gid}/{cid}", hashlib.sha256(text.encode("utf-8")).hexdigest())
        for gid, cid, text in slices
    ]

    owned, service = False, None
    try:
        client, service, owned = await artifact_tools.resolve_service(ctx, client)
        if workmap_node is not None and task_id is not None:
            reused = await _reusable_graph_manifest(
                service, client, wm_root, task_id, workmap_node, attempt_id or "1", expected_sig)
            if reused is not None:
                if not isinstance(base_manifest, dict) or base_manifest.get("manifest_id") != reused.get("manifest_id"):
                    await _release_fresh_base(service)
                return graph_roots, effective_task_id, reused, targets, False
        entries: list[dict] = []
        seen_art_ids: set[str] = set()
        for entry in base_entries:
            if entry["artifact_id"] not in seen_art_ids:
                seen_art_ids.add(entry["artifact_id"])
                entries.append(entry)
        for gid, cid, text in slices:
            published = _data(await service.call("artifact_publish", client, {
                "content": text,
                "name": _slice_artifact_name(gid, cid),
                "media_type": TEXT_MEDIA_TYPE,
            }))
            if published["artifact_id"] in seen_art_ids:
                continue
            seen_art_ids.add(published["artifact_id"])
            entries.append({
                "artifact_id": published["artifact_id"],
                "sha256": published["sha256"],
                "required": True,
                "purpose": f"Domain graph slice {gid}/{cid}",
            })
        created = _data(await service.call("artifact_manifest_create", client, {
            "task_id": effective_task_id,
            "entries": entries,
        }))
        try:
            verified = await service.verify_snapshot(client, created)
        except Exception:
            if isinstance(created, dict) and created.get("manifest_id") and created.get("sha256"):
                try:
                    await service.call("artifact_manifest_release", client, {
                        "manifest_id": created["manifest_id"],
                        "manifest_sha256": created["sha256"],
                    })
                except Exception:
                    pass
            raise
        # Release a freshly created intermediate workmap_inputs manifest now superseded by the combined one.
        if (isinstance(base_manifest, dict) and base_manifest.get("manifest_id") != verified.get("manifest_id")):
            await _release_fresh_base(service)
        return graph_roots, effective_task_id, verified, targets, True
    except (ArtifactError, WorkspaceError):
        await _release_fresh_base(service)
        raise
    except (OSError, ValueError, ValidationError):
        await _release_fresh_base(service)
        raise ArtifactError("artifact_unavailable", "The artifact store could not pin graph inputs.") from None
    finally:
        if owned and service is not None:
            await service.close()


def record_investigates_links(root: str | Path | dict[str, Path], task_id: str, workmap_node: str,
                              targets: list[tuple[str, str]]) -> None:
    """Record ``investigates`` links on each Domain Graph targeted by a prepared work-map node."""
    by_graph: dict[str, list[str]] = {}
    for gid, cid in targets:
        by_graph.setdefault(gid, []).append(cid)
    stores: dict[Path, GraphStore] = {}
    for gid, nids in by_graph.items():
        g_root = Path(root[gid]) if isinstance(root, dict) else Path(root)
        store = stores.get(g_root)
        if store is None:
            store = GraphStore(g_root)
            stores[g_root] = store
        try:
            existing = store.load(gid)
            if existing is not None and any(
                link["task_id"] == task_id and link["workmap_node"] == workmap_node
                and link["relation"] == "investigates" and set(nids).issubset(link["targets"])
                for link in existing.workmap_links
            ):
                continue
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


def resolve_proposal_contract(contract_revision: object, *,
                              registered_root: Path | None = None,
                              authorized_roots: tuple[Path, ...] | list[Path] | None = None) -> tuple[Path | None, dict]:
    """Resolve a stored worker contract for staged graph proposals.

    When ``authorized_roots`` or ``registered_root`` is provided, checks that any work-map
    binding's workspace root matches an authorized root before reading the bound work map so
    cross-workspace contracts never probe another workspace's state. Returns
    ``(bound_workspace_root_or_None, proposal_meta)``.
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
        roots = (tuple(authorized_roots) if authorized_roots is not None
                 else ((registered_root,) if registered_root is not None else ()))
        if roots:
            matched = False
            for candidate in roots:
                try:
                    same = candidate.samefile(bound_root)
                except OSError:
                    same = candidate.resolve() == bound_root.resolve()
                if same:
                    matched = True
                    break
            if not matched:
                raise WorkspaceMismatch(registered_root or roots[0], str(bound_root))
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
        if node.get("status") in UNSETTLING or node.get("status") == "blocked":
            raise GraphError("node_not_open",
                             f"bound work-map node {w_node} is {node.get('status')}; proposals are not accepted")
        refs = node.get("refs") or {}
        if refs.get("contract_revision") != contract_revision:
            raise GraphError("stale_contract", f"node {w_node} was prepared again; this contract is no longer current")
        sha = refs.get("result_sha256")
        if sha:
            meta["result_sha256"] = sha
        if node.get("level") in ("V1", "V2", "V3", "V4"):
            meta["default_level"] = node["level"]
    return bound_root, meta

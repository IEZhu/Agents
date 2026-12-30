"""Ties prepared packages to work-map nodes and records what their workers submit."""
from __future__ import annotations

import asyncio
from functools import partial
import hashlib
import logging

from pydantic import ValidationError

from src.artifacts import tools as artifact_tools
from src.artifacts.store import ArtifactError
from src.daemon.workspaces import WorkspaceError, resolve_client_context
from src.engine import subagent_exchange
from src.engine.subagent_text import FINAL_REFUSALS
from src.engine.subagent_validation import canonical_json, parsed_report, rejection_codes
from src.schemas.subagent import PreparationRequest, ValidationResponse, WorkmapReceipt
from src.workmap.store import QUESTION_MAX, SUMMARY_MAX, WorkmapError, WorkmapStore

logger = logging.getLogger(__name__)

TEXT_MEDIA_TYPE = "text/markdown"


async def prepare(ctx, arguments: dict, node: str | None, inputs: list | None,
                  artifact_manifest: dict | None, *, workspace: str | None = None
                  ) -> tuple[str, dict | None, dict | None]:
    """Check the request, the node and its inputs; return the workspace root, the inputs' manifest and pins.

    ``workspace`` finds the map as the work-map tools find it: resolved against the session's grant,
    and refused with WorkspaceMismatch when the grant does not cover it, since preparing writes.

    The request's fields, workmap_node and workmap_inputs included, are validated before anything is
    published, and so are the node and its inputs; prepare_subagent's own checks (the agent profile,
    the size and the context budget) run after the inputs are published. The pins are
    {input node: the sha256 of the stored result that was published for it}.
    """
    task_id = arguments.get("task_id")
    if task_id is None:
        raise WorkmapError("invalid_request", "workmap_node and workmap_inputs need task_id, the map's task ID")
    if inputs is not None and node is None:
        raise WorkmapError("invalid_request", "workmap_inputs needs workmap_node")
    if inputs is not None and artifact_manifest is not None:
        raise WorkmapError("invalid_request", "workmap_inputs builds the artifact manifest; "
                                              "do not pass artifact_manifest too")
    if inputs is not None and not isinstance(inputs, list):
        raise WorkmapError("invalid_request", "workmap_inputs is a list of node IDs")
    PreparationRequest.model_validate({**arguments, "workmap_node": node, "workmap_inputs": inputs})
    client = await resolve_client_context(ctx, workspace)
    root = client.require_root()
    client.require_workspace_match()
    try:
        texts = await asyncio.to_thread(partial(WorkmapStore(root).check_preparable, task_id, node, inputs or [],
                                                result_type=arguments.get("result_type") or "generic"))
    except OSError:
        raise WorkmapError("workmap_unavailable", "The work map could not be read; try again.") from None
    if not texts:
        return str(root), None, None
    pins = {node_id: hashlib.sha256(text.encode("utf-8")).hexdigest() for node_id, text in texts}
    reused = await _reusable_manifest(ctx, client, root, task_id, node, arguments.get("attempt_id") or "1", pins)
    if reused is not None:
        return str(root), reused, pins
    manifest, pins = await _pin(ctx, task_id, texts, client)
    return str(root), manifest, pins


async def _reusable_manifest(ctx, client, root, task_id: str, node_id: str, attempt_id: str,
                             pins: dict) -> dict | None:
    """The manifest of the node's current contract when a retry may reuse it, else None.

    A parent that retries preparation with the same attempt_id while the same input results are
    pinned gets that attempt's manifest again, so the contract and its fingerprint stay the same
    instead of turning the retry into a new attempt. A manifest that no longer verifies is not reused.
    """
    try:
        workmap = await asyncio.to_thread(WorkmapStore(root).load, task_id)
    except (OSError, WorkmapError):
        return None
    node = workmap.nodes.get(node_id) if workmap is not None else None
    refs = (node or {}).get("refs") or {}
    # needs_attention too: an attempt that reached the invalid limit must meet its own contract
    # again, so that attempt_reused refuses it instead of a new manifest reopening it.
    if (node is None or node["status"] not in ("prepared", "needs_attention")
            or refs.get("attempt_id") != attempt_id or refs.get("inputs") != pins):
        return None
    try:
        manifest = subagent_exchange.load_contract(refs.get("contract_revision")).get("artifact_manifest")
    except Exception:  # an unreadable or missing contract only means there is nothing to reuse
        return None
    if not isinstance(manifest, dict):
        return None
    owned, service = False, None
    try:
        client, service, owned = await artifact_tools.resolve_service(ctx, client)
        return await service.verify_snapshot(client, manifest)
    except (ArtifactError, WorkspaceError, OSError, ValueError, ValidationError):
        return None
    finally:
        if owned and service is not None:
            await service.close()


async def _pin(ctx, task_id: str, texts: list[tuple[str, str]], client=None) -> tuple[dict, dict]:
    """Publish each input node's stored result and pin them in one manifest for the task.

    ``client`` is the one prepare resolved and checked for the selected workspace."""
    owned, service = False, None
    try:
        client, service, owned = await artifact_tools.resolve_service(ctx, client)
        entries, pins = [], {}
        for node_id, text in texts:
            published = _data(await service.call("artifact_publish", client, {
                "content": text, "name": f"workmap-{node_id}.md", "media_type": TEXT_MEDIA_TYPE}))
            entries.append({"artifact_id": published["artifact_id"], "sha256": published["sha256"],
                            "required": True, "purpose": f"Stored result of work-map node {node_id}"})
            pins[node_id] = published["sha256"]
        created = _data(await service.call("artifact_manifest_create", client,
                                           {"task_id": task_id, "entries": entries}))
        return await service.verify_snapshot(client, created), pins
    except (ArtifactError, WorkspaceError):
        raise
    except (OSError, ValueError, ValidationError):
        raise ArtifactError("artifact_unavailable", "The artifact store could not pin the inputs.") from None
    finally:
        if owned and service is not None:
            await service.close()


def _data(answer: dict) -> dict:
    if answer.get("status") != "ok":
        error = answer.get("error") or {}
        raise ArtifactError(error.get("code", "artifact_unavailable"),
                            error.get("message", "Artifact storage is unavailable."))
    return answer["data"]


def _escalation(response: ValidationResponse) -> dict | None:
    """The escalation the validation named, as the map keeps it: the complexity a new attempt
    passes, the tier it gets and why."""
    escalation = response.escalation
    return ({"complexity": escalation.complexity, "tier": escalation.tier, "reason": escalation.reason}
            if escalation is not None else None)


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def outcome_of(report, escalation: dict | None = None) -> dict:
    """What a valid result tells the map: status, level, summary and counts, never the text.

    Besides the node's verdict it keeps the worker's own status, its question and the escalation the
    validation named, so the parent sees why a node needs attention without reading the result.
    """
    checks = {"passed": 0, "failed": 0, "not_run": 0}
    for check in report.checks:
        checks[check.status] += 1
    if report.status == "completed" and checks["failed"] == 0:
        status, level = "validated", "V2" if checks["passed"] else "V1"
    else:
        status, level = "needs_attention", "V0"
    findings = None
    if hasattr(report.result, "findings"):
        findings = {}
        for finding in report.result.findings:
            findings[finding.severity] = findings.get(finding.severity, 0) + 1
    return {"status": status, "level": level, "summary": _cut(report.result.summary, SUMMARY_MAX),
            "checks": checks, "findings": findings, "limitations": len(report.limitations),
            "result_status": report.status,
            "question": _cut(report.question, QUESTION_MAX) if report.question else None,
            "escalation": escalation}


def record_submission(contract: dict, result, response: ValidationResponse, *, handback: str,
                      usage: dict | None = None) -> ValidationResponse:
    """Record a submission against a contract the server stored; a refusal leaves the result's validity alone.

    ``usage`` is the usage counters of the transcript the result was read from, None when it came
    from none, and None from the server when the result named another task, attempt or contract,
    whose transcript is not known to be this attempt's. They are kept only with a submission the
    node took: a result it refused still writes nothing. No other tool puts counters on a node.
    The event and the usage are two writes, and the second can fail, or land after another
    submission's. So the same result again, which records no second result, still offers its
    counters, and the store keeps them only when they would take the place of what the node
    shows for the attempt: a retry restores what a failed write lost, an earlier read never
    replaces a later one, and an invalid submission's counters never replace the result's.
    """
    binding = contract["workmap"]
    store = WorkmapStore(binding["root"])
    try:
        if not response.valid:
            store.record_invalid(contract["task_id"], binding["node"], contract_revision=contract["contract_revision"],
                                 codes=[error.code for error in response.errors],
                                 escalation=_escalation(response))
            _keep_usage(contract, response, usage)
            return response
        text = result if isinstance(result, str) else canonical_json(result)
        receipt = store.record_result(contract["task_id"], binding["node"],
                                      contract_revision=contract["contract_revision"],
                                      attempt_id=contract["attempt_id"], text=text, sha256=response.result_sha256,
                                      outcome=outcome_of(parsed_report(contract, result), _escalation(response)),
                                      handback=handback)
    except WorkmapError as error:
        # Only a final refusal says why: the other texts may name a path of the store, and their
        # codes already tell the worker what to do.
        return _refused(response, contract, store, error.code,
                        str(error) if error.code in FINAL_REFUSALS else None)
    except OSError:
        return _refused(response, contract, store, "workmap_unavailable")
    # With the same result again too: the write changes nothing the node already shows, and it
    # is what restores counters whose write failed after the result was recorded.
    _keep_usage(contract, response, usage)
    return response.model_copy(update={"workmap": WorkmapReceipt(**receipt)})


def _keep_usage(contract: dict, response: ValidationResponse, usage: dict | None) -> None:
    """Keep on the node the usage counters of the transcript a recorded submission was read
    from, with the rejection codes of an invalid one (#893); nothing when it came from none.

    The record changes no status and no revision, and the call is safe to repeat: the store
    writes a record only when it would take the place of the one the node shows. A map that
    does not take it never changes the submission's answer: the refusal is logged by its code,
    such as usage_full once the map's usage records have spent their budget, which the node
    record then says too.
    """
    if usage is None:
        return
    binding = contract["workmap"]
    try:
        WorkmapStore(binding["root"]).record_usage(
            contract["task_id"], binding["node"], contract_revision=contract["contract_revision"],
            valid=response.valid, rejection_codes=rejection_codes(response.errors), counters=usage)
    except (WorkmapError, OSError) as error:
        logger.warning("Usage of work-map node %s was not recorded: %s", binding["node"],
                       getattr(error, "code", type(error).__name__))


def _refused(response: ValidationResponse, contract: dict, store: WorkmapStore, code: str,
             reason: str | None = None) -> ValidationResponse:
    """A valid result the map did not take stays valid; the receipt names the refusal and the node's state."""
    if not response.valid:
        return response
    held: dict = {}
    try:
        workmap = store.load(contract["task_id"])
        node = workmap.nodes.get(contract["workmap"]["node"]) if workmap is not None else None
        if node is not None:
            held = {"status": node["status"], "level": node["level"], "revision": workmap.revision}
    except (OSError, WorkmapError):
        pass
    return response.model_copy(update={"workmap": WorkmapReceipt(
        task_id=contract["task_id"], node=contract["workmap"]["node"], refused=code, reason=reason, **held)})

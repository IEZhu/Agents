"""Ties prepared packages to work-map nodes and records what their workers submit.

It also pins the parent's known claims (#998): into the manifest a node's inputs build, or, for a
package with no inputs to pin, into a manifest of their own, and checks them again when a node's
contract is prepared again on its own manifest (recheck_known_claims). And it checks the references
of a refutation that cites a worker's result (contradiction) against what the server recorded when
it prepared that worker's package.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime
from functools import partial
import hashlib
from pathlib import Path
import time
from typing import Callable
import uuid

from pydantic import ValidationError

from src.artifacts import tools as artifact_tools
from src.artifacts.service import ServiceStopping
from src.artifacts.store import ArtifactError
from src.daemon.workspaces import WorkspaceError, resolve_client_context
from src.engine import subagent_exchange
from src.engine.subagent_validation import ContractError, canonical_json, parsed_report
from src.schemas.subagent import PreparationRequest, ValidationResponse, WorkmapReceipt
from src.workmap import known_claims as facts
from src.workmap.store import QUESTION_MAX, SUMMARY_MAX, WorkmapError, WorkmapStore

TEXT_MEDIA_TYPE = "text/markdown"
# The manifest a package without a node pinned for (workspace, task, facts sha256), so that a retry
# with the same keys over unchanged claims gets it again, and with it the same contract_revision.
# A node keeps its manifest in its contract instead (_reusable_manifest). This one is process memory:
# after a restart a retry pins a new manifest, which makes a new contract, as any changed package does.
_FACTS_MANIFESTS: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
_FACTS_MANIFESTS_MAX = 256
# A remembered manifest is reused only while this much of its lifetime remains, half the default 24 hours,
# so a package prepared late never pins one that expires while its worker reads it.
_REUSE_MARGIN_SECONDS = 12 * 3600
_clock = time.time


async def prepare(ctx, arguments: dict, node: str | None, inputs: list | None,
                  artifact_manifest: dict | None, *, workspace: str | None = None,
                  known_claims: list[str] | None = None) -> tuple[str, dict | None, dict | None, str | None]:
    """Check the request, the node and its inputs; return the workspace root, the inputs' manifest, the
    pins and the node's risk the known claims were checked at.

    ``workspace`` finds the map as the work-map tools find it: resolved against the session's grant,
    and refused with WorkspaceMismatch when the grant does not cover it, since preparing writes.

    The request's fields, workmap_node and workmap_inputs included, are validated before anything is
    published, and so are the node and its inputs; prepare_subagent's own checks (the agent profile,
    the size and the context budget) run after the inputs are published. The pins are
    {input node: the sha256 of the stored result that was published for it}.

    ``known_claims``, the keys checked_keys returned, adds the facts text to the same manifest; the
    claims are read only after the node and its inputs passed, and before anything is published. Each
    must be usable at the node's risk now, which is the rule the parent's lookup applied to them. That
    risk is returned, None without known claims, so that record_prepared refuses the package if
    another writer changed the node's risk before it is recorded.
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
    record, known, risk = None, None, None
    if known_claims is not None:
        record = await _node_record(root, task_id, node)
        if record is None:
            raise WorkmapError("workmap_unavailable", "The work map could not be read; try again.")
        risk = record["risk"]
        known = await asyncio.to_thread(facts.facts_text, root, known_claims, risk)
    if not texts and known is None:
        return str(root), None, None, None
    pins = {node_id: _sha256(text) for node_id, text in texts}
    expected = {*pins.values(), *([_sha256(known)] if known is not None else [])}
    attempt_id = arguments.get("attempt_id") or "1"
    record = record or await _node_record(root, task_id, node)
    candidate = await asyncio.to_thread(_contract_manifest, record, attempt_id, pins, expected)
    if candidate is not None:
        # A store that gave no answer about the manifest raises its own error here. Pinning instead
        # could replace a manifest that is still there, and record_prepared refuses the new contract
        # that makes, so the store's error is the answer while the attempt's contract fits.
        reused = await _verified(ctx, client, candidate)
        if reused is not None:
            return str(root), reused, pins or None, risk
        # The contract fits the retry but the store answered that its manifest expired or was
        # released: a new manifest would make a new contract, which record_prepared refuses, so
        # refusing here spends none of the workspace's manifests on it.
        raise WorkmapError("attempt_reused", f"node {node} holds attempt {attempt_id}'s contract, whose "
                                             f"artifact manifest has expired or been released; a new "
                                             f"package needs a new attempt_id")
    refs = (record or {}).get("refs") or {}
    if refs.get("attempt_id") == attempt_id and refs.get("contract_revision") is not None:
        # No manifest of the attempt's contract fits, so a new one makes a new contract, which
        # record_prepared refuses; refusing here publishes nothing for it.
        raise WorkmapError("attempt_reused", f"node {node} already holds another contract for attempt "
                                             f"{attempt_id}; a changed package needs a new attempt_id")
    manifest, pins = await _pin(ctx, task_id, texts, client, known=known)
    return str(root), manifest, pins or None, risk


async def recheck_known_claims(root: str, task_id: str, node: str,
                               contract_revision: str) -> tuple[list[str] | None, str | None]:
    """For a node's package prepared on a caller's artifact_manifest: the keys its contract pinned and the
    node's risk, once those claims passed again at that risk, or (None, None) when it pinned none.

    A retry through artifact_manifest on the manifest and stored context of a contract first prepared with
    known_claims is that contract again, whose context still tells its worker not to re-prove the facts
    the manifest pins. The keys the contract's first prepared event recorded are therefore checked as a
    retry that names them is checked, at the node's risk now (facts.facts_text), and one that no longer
    passes is refused by name. The caller hands the keys and that risk to record_prepared, which refuses
    the package under the map's lock if the risk changed since. Any other contract pinned no claims the
    server checked, so its manifest is the caller's like any other.
    """
    try:
        keys = await asyncio.to_thread(WorkmapStore(root).pinned_claims, task_id, contract_revision)
    except OSError:
        raise WorkmapError("workmap_unavailable", "The work map could not be read; try again.") from None
    if not keys:
        return None, None
    record = await _node_record(root, task_id, node)
    if record is None:
        raise WorkmapError("workmap_unavailable", "The work map could not be read; try again.")
    await asyncio.to_thread(facts.facts_text, root, keys, record["risk"])
    return keys, record["risk"]


async def prepare_known_claims(ctx, arguments: dict, keys: list[str], *, workspace: str | None = None) -> dict:
    """The verified manifest that pins the facts text for a package bound to no work-map node.

    The request's own fields are validated first, then the claims are read, and only then is anything
    published. ``workspace`` is resolved and checked as prepare checks it, since pinning writes.
    """
    PreparationRequest.model_validate(arguments)
    client = await resolve_client_context(ctx, workspace)
    root = client.require_root()
    client.require_workspace_match()
    known = await asyncio.to_thread(facts.facts_text, root, keys)
    task_id = arguments.get("task_id")
    if task_id is None:
        # The request takes the manifest's task, as prepare_subagent does for any manifest. No later call
        # names a generated task, so its manifest is not kept for reuse.
        manifest, _ = await _pin(ctx, str(uuid.uuid4()), [], client, known=known)
        return manifest
    memo = (str(root), task_id, _sha256(known))
    reused = await _remembered(ctx, client, memo)
    if reused is None and memo in _FACTS_MANIFESTS:
        reused = await _remembered(ctx, client, memo)  # another preparation pinned one meanwhile
    if reused is not None:
        return reused
    manifest, _ = await _pin(ctx, task_id, [], client, known=known)
    # An identical preparation that missed the memo as well may have stored its manifest while this
    # one awaited _pin: the manifest stored first serves both, so that both get the same contract,
    # but only while it still verifies. Its holder may have released it since, and a package pinning
    # it would leave its worker without the facts: one the store reports gone gives way to the
    # manifest pinned here, and a store that gives no answer about it raises its own error, as for
    # any remembered manifest. The manifest left unused stays in the store, which has no way to take
    # one back.
    while memo in _FACTS_MANIFESTS:
        stored = await _remembered(ctx, client, memo)
        if stored is not None:
            return stored
    _FACTS_MANIFESTS[memo] = manifest
    while len(_FACTS_MANIFESTS) > _FACTS_MANIFESTS_MAX:
        _FACTS_MANIFESTS.popitem(last=False)
    return manifest


async def _remembered(ctx, client, memo: tuple[str, str, str]) -> dict | None:
    """The manifest the memo holds for ``memo`` while it still verifies, else None.

    An entry is dropped only once it is of no further use: too little of its lifetime remains, or the
    store answered that it is gone. A store that gave no answer raises its own error from _verified,
    and the entry stays for the next retry.

    Another preparation may change the memo while this one awaits the verification, so the entry is
    touched afterwards only when it is still the one that was read.
    """
    cached = _FACTS_MANIFESTS.get(memo)
    if cached is None:
        return None
    reused = await _verified(ctx, client, cached) if _lasting(cached) else None
    if _FACTS_MANIFESTS.get(memo) is cached:
        if reused is None:
            del _FACTS_MANIFESTS[memo]
        else:
            _FACTS_MANIFESTS.move_to_end(memo)
    return reused


def _lasting(manifest: dict) -> bool:
    """Whether at least _REUSE_MARGIN_SECONDS of the manifest's lifetime remain."""
    try:
        expires = datetime.fromisoformat(manifest["expires_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, TypeError, ValueError):
        return False
    return expires - _clock() >= _REUSE_MARGIN_SECONDS


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _node_record(root, task_id: str, node_id: str) -> dict | None:
    """The node as the map holds it now, or None when the map cannot be read."""
    try:
        workmap = await asyncio.to_thread(WorkmapStore(root).load, task_id)
    except (OSError, WorkmapError):
        return None
    return workmap.nodes.get(node_id) if workmap is not None else None


def _contract_manifest(node: dict | None, attempt_id: str, pins: dict, expected: set[str]) -> dict | None:
    """The manifest of the node's current contract when a retry may reuse it, else None.

    A parent that retries preparation with the same attempt_id while the same input results are
    pinned gets that attempt's manifest again, so the contract and its fingerprint stay the same
    instead of turning the retry into a new attempt. ``expected`` is the sha256 of every text the
    retry would pin, the facts text included: a manifest that pins any other set is not reused. The
    caller still verifies the manifest it returns.
    """
    refs = (node or {}).get("refs") or {}
    # needs_attention too: an attempt that reached the invalid limit must meet its own contract
    # again, so that attempt_reused refuses it instead of a new manifest reopening it.
    if (node is None or node["status"] not in ("prepared", "needs_attention")
            or refs.get("attempt_id") != attempt_id or (refs.get("inputs") or {}) != pins):
        return None
    try:
        manifest = subagent_exchange.load_contract(refs.get("contract_revision")).get("artifact_manifest")
    except Exception:  # an unreadable or missing contract only means there is nothing to reuse
        return None
    if not isinstance(manifest, dict) or _pinned(manifest) != expected:
        return None
    return manifest


def _pinned(manifest: dict) -> set[str] | None:
    """The sha256 of every artifact a manifest pins, or None for one whose entries cannot be read."""
    try:
        return {entry["artifact"]["sha256"] for entry in manifest["entries"]}
    except (KeyError, TypeError):
        return None


async def _verified(ctx, client, manifest: dict) -> dict | None:
    """The manifest as the artifact store verifies it now, or None when the store answered that it is gone.

    Gone means the store looked and refused the manifest as artifact_unavailable: it expired, was
    released or no longer matches. A store that could not be resolved, that is stopping (it answers
    the same code without having looked) or that failed in any other way gave no answer about the
    manifest: its own error is raised, as _pin raises it, so that the caller neither reuses the
    manifest nor gives it up.
    """
    owned, service = False, None
    try:
        client, service, owned = await artifact_tools.resolve_service(ctx, client)
        try:
            return await service.verify_snapshot(client, manifest)
        except ArtifactError as error:
            if error.code != "artifact_unavailable" or isinstance(error, ServiceStopping):
                raise
            return None
    except (ArtifactError, WorkspaceError):
        raise
    except (OSError, ValueError, ValidationError):
        raise ArtifactError("artifact_unavailable", "The artifact store could not verify the manifest.") from None
    finally:
        if owned and service is not None:
            await service.close()


async def _pin(ctx, task_id: str, texts: list[tuple[str, str]], client=None, *,
               known: str | None = None) -> tuple[dict, dict]:
    """Publish each input node's stored result, and the facts text when there is one, in one manifest.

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
        if known is not None:
            published = _data(await service.call("artifact_publish", client, {
                "content": known, "name": facts.FACTS_NAME, "media_type": TEXT_MEDIA_TYPE}))
            entries.append({"artifact_id": published["artifact_id"], "sha256": published["sha256"],
                            "required": True, "purpose": facts.FACTS_PURPOSE})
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


def contradiction(root: Path | str, *, key: str, contract_revision: str | None,
                  result_sha256: str | None) -> Callable[[], None]:
    """The check of a refutation that cites a worker result, for ClaimStore.record to run.

    A worker told what the parent already holds names a fact it found false by that fact's key, and
    the parent records the refutation citing the worker's contract and result. The key comes from the
    worker's own text, so a refutation cites a worker result only for what the server can show: claim
    ``key`` is one of the known claims the server pinned in the contract's package, and the work-map
    node the contract serves still holds that contract's result under ``result_sha256``, the one the
    node serves when its result is read. Both come from the node's map: the keys from the prepared
    event the server wrote when it pinned their facts, never from the package's manifest, whose
    entries carry the names and purposes a caller chose and, for bytes published before, the first
    name the artifact store kept. Anything else is refused, since neither a claim the worker was
    never given nor the result of another attempt backs the verdict; that includes a package that
    pinned no known claims, one bound to no node, and a contract this installation does not store (it
    expired or was prepared elsewhere), whose package nothing describes.

    Only the references' presence is checked here. The returned check reads the rest and raises its
    refusal; ClaimStore.record calls it under its lock, once it found no duplicate, so a refutation the
    claim already holds is answered as one whatever became of the contract and its node since, and
    immediately before it appends. That is as close to the write as two stores without a common lock
    allow: a writer in another session can still prepare the node again between the check's read of
    the map and the append (docs/validated-claims.md). The check does not compare the result's time
    with the claim's verdicts: a refutation that passes is filed when it is recorded, as any verdict is.
    """
    if contract_revision is None or result_sha256 is None:
        raise WorkmapError("invalid_request", "a refutation that cites a worker result names both the "
                                              "contract and the result: pass contract_revision and "
                                              "result_sha256, or neither")
    return partial(_cited, Path(root), key, contract_revision, result_sha256)


def _cited(root: Path, key: str, contract_revision: str, result_sha256: str) -> None:
    """``contradiction``'s check: raise its refusal, or return when the refutation may be written."""
    without = "record what your own check finds without contract_revision and result_sha256"
    try:
        contract = subagent_exchange.load_contract(contract_revision)
    except ContractError:
        # record refuses what is no revision at all before it runs this check, so this one is not stored.
        kept = subagent_exchange.RETENTION_SECONDS // 86400
        raise WorkmapError("contract_unknown", "no contract is stored here for this revision (packages are "
                                               f"kept {kept} days), so a refutation cannot be checked "
                                               f"against its package: {without}") from None
    bound = contract.get("workmap")
    if bound is None:
        raise WorkmapError("workmap_unbound", "this contract serves no work-map node, so the server holds no "
                                              f"result of it to check a refutation against: {without}")
    if Path(bound["root"]) != root:
        raise WorkmapError("workspace_mismatch", "this contract's package pinned the claims of another "
                                                 "workspace, where its node's map is")
    try:
        recorded = WorkmapStore(bound["root"]).result_record(contract["task_id"], contract_revision)
    except OSError:
        raise WorkmapError("workmap_unavailable", "The work map could not be read; try again.") from None
    node = bound["node"]
    if recorded is None:
        raise WorkmapError("no_result", f"the work map holds no result of this contract for node {node}: "
                                        "submit the worker's result with workmap_submit first")
    if not recorded["current"]:
        raise WorkmapError("stale_contract", f"node {node} was prepared again and no longer holds this "
                                             "contract's result; a result the node does not serve backs "
                                             "no refutation")
    if recorded["result_sha256"] != result_sha256:
        raise WorkmapError("result_mismatch", f"node {node} holds result {recorded['result_sha256'][:12]} "
                                              f"of this contract, not {result_sha256[:12]}: cite the "
                                              "contract's own result")
    if not recorded["known_claims"]:
        raise WorkmapError("not_pinned", "this contract's package pinned no known claims, so its result "
                                         f"contradicts none: {without}")
    if key not in recorded["known_claims"]:
        raise WorkmapError("not_pinned", f"claim {key} is not one of the known claims this contract's "
                                         "package pinned: a worker's result refutes only a fact it was "
                                         f"given, under that fact's own subject and statement; {without}")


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


def record_submission(contract: dict, result, response: ValidationResponse, *, handback: str) -> ValidationResponse:
    """Record a submission against a contract the server stored; a refusal leaves the result's validity alone."""
    binding = contract["workmap"]
    store = WorkmapStore(binding["root"])
    try:
        if not response.valid:
            store.record_invalid(contract["task_id"], binding["node"], contract_revision=contract["contract_revision"],
                                 codes=[error.code for error in response.errors],
                                 escalation=_escalation(response))
            return response
        text = result if isinstance(result, str) else canonical_json(result)
        receipt = store.record_result(contract["task_id"], binding["node"],
                                      contract_revision=contract["contract_revision"],
                                      attempt_id=contract["attempt_id"], text=text, sha256=response.result_sha256,
                                      outcome=outcome_of(parsed_report(contract, result), _escalation(response)),
                                      handback=handback)
    except WorkmapError as error:
        return _refused(response, contract, store, error.code)
    except OSError:
        return _refused(response, contract, store, "workmap_unavailable")
    return response.model_copy(update={"workmap": WorkmapReceipt(**receipt)})


def _refused(response: ValidationResponse, contract: dict, store: WorkmapStore, code: str) -> ValidationResponse:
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
        task_id=contract["task_id"], node=contract["workmap"]["node"], refused=code, **held)})

"""known_claims: the parent's supported claims pinned into a worker package as one facts artifact (#998)."""
import asyncio
from datetime import datetime
import json
import time

import pytest
from pydantic import ValidationError

import src.server as server
from src.artifacts.service import ArtifactService
from src.claims.store import ClaimStore
from src.engine import config as engine_config
from src.workmap import binding
from src.schemas.subagent import PreparationRequest
from src.workmap import known_claims
from src.workmap.known_claims import CONTEXT_RULE, FACTS_NAME, FACTS_PURPOSE, MAX_CONTEXT_LINES, MAX_KNOWN_CLAIMS
from src.workmap.store import WorkmapStore, map_key
from tests.test_subagent import request, worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_artifacts import artifact_worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_exchange import call
from tests.test_workmap_binding import (TASK, node_of, served, settle_map_code,  # noqa: F401  (fixture)
                                        text_result_for)


@pytest.fixture(autouse=True)
def fresh_memo():
    """Each test starts without the manifests an earlier test's plain preparations pinned."""
    binding._FACTS_MANIFESTS.clear()
    yield
    binding._FACTS_MANIFESTS.clear()


def confirmed(root, subject, claim, level="V2"):
    return ClaimStore(root).record(subject=subject, claim=claim, verdict="confirmed", level=level)["claim"]["key"]


@pytest.fixture
def two_claims(served):
    return [confirmed(served, "src/result_size.py", "INLINE_LIMIT is 50000"),
            confirmed(served, "src/result_size.py", "RESULT_SIZE_CEILING is 500000")]


def contract_of(receipt):
    return json.loads((server.subagent_exchange.exchange_dir()
                       / f"{receipt['contract_revision']}.contract.json").read_text())


async def read_entry(manifest, entry):
    """The whole text of one pinned artifact, read as a worker reads it."""
    text, offset = "", 0
    while True:
        piece = await call("artifact_read", {"manifest_id": manifest["manifest_id"],
                                             "manifest_sha256": manifest["sha256"],
                                             "artifact_id": entry["artifact"]["artifact_id"], "offset": offset})
        assert piece["status"] == "ok", piece
        text += piece["data"]["text"]
        if piece["data"]["eof"]:
            return text
        offset = piece["data"]["next_offset"]


def facts_entry(manifest):
    entries = [entry for entry in manifest["entries"] if entry["artifact"]["name"] == FACTS_NAME]
    assert len(entries) == 1, manifest["entries"]
    return entries[0]


def published_artifacts(service_state_dir):
    return sorted(path.name for path in service_state_dir.rglob("art_*"))


def manifests(service_state_dir):
    return sorted(path.name for path in service_state_dir.rglob("manifest_*.json"))


# A store that gives no answer about a manifest: it cannot be resolved, it is reached and fails with
# anything but its own artifact_unavailable, or it is stopping, which answers artifact_unavailable
# without having looked. Each case is the store call that fails, what that call raises and the
# (code, message) the preparation answers: the store's own, or the one binding gives a failure that
# has none. The stopping service is no raised failure: the next caller gets a service that was closed.
UNRESOLVED = binding.ArtifactError("artifact_unavailable", "Artifact storage is unavailable.")
BUSY = binding.ArtifactError("store_busy", "The artifact store is busy; retry the request.")
COULD_NOT_VERIFY = ("artifact_unavailable", "The artifact store could not verify the manifest.")
STOPPING = ("artifact_unavailable", "Artifact storage is stopping.")
NO_ANSWER = [pytest.param("resolve_service", UNRESOLVED, (UNRESOLVED.code, UNRESOLVED.message), id="unresolved"),
             pytest.param("resolve_service", OSError("down"), COULD_NOT_VERIFY, id="unresolved-os-error"),
             pytest.param("verify_snapshot", BUSY, (BUSY.code, BUSY.message), id="busy"),
             pytest.param("verify_snapshot", OSError("down"), COULD_NOT_VERIFY, id="os-error"),
             pytest.param("close", None, STOPPING, id="stopping")]


def stop_once(monkeypatch):
    """Hand the next caller an artifact service that is closing, as a daemon that shuts down does; the
    callers after it get a working one."""
    resolve, pending = binding.artifact_tools.resolve_service, [True]

    async def closing(ctx, client=None):
        client, service, owned = await resolve(ctx, client)
        if pending:
            pending.pop()
            await service.close()
        return client, service, owned

    monkeypatch.setattr(binding.artifact_tools, "resolve_service", closing)


def fail_once(monkeypatch, where, failure):
    """Make the artifact store's next ``where`` call raise ``failure``; the calls after it work again,
    so a preparation that went on to pin after it would pin a new manifest."""
    if where == "close":
        return stop_once(monkeypatch)
    owner = binding.artifact_tools if where == "resolve_service" else ArtifactService
    real, pending = getattr(owner, where), [failure]

    async def flaky(*args, **kwargs):
        if pending:
            raise pending.pop()
        return await real(*args, **kwargs)

    monkeypatch.setattr(owner, where, flaky)


@pytest.mark.asyncio
async def test_two_supported_claims_are_pinned_as_one_artifact_and_a_retry_keeps_the_contract(
        artifact_worker_tree, served, two_claims, service_state_dir):
    receipt = await call("get_subagent_context", request(known_claims=two_claims))
    assert receipt["status"] == "prepared", receipt
    manifest = contract_of(receipt)["artifact_manifest"]
    assert len(manifest["entries"]) == 1 and manifest["task_id"] == TASK
    entry = facts_entry(manifest)
    # The refusal tests assert this listing empty; here it shows the listing finds a published artifact.
    assert published_artifacts(service_state_dir) == [entry["artifact"]["artifact_id"]]
    assert entry["required"] is True and entry["purpose"] == FACTS_PURPOSE and "contradicts" not in FACTS_PURPOSE
    # The reporting rule is the parent's: a line of the assignment's own context, not the manifest or its data.
    assert contract_of(receipt)["context"] == [CONTEXT_RULE]
    package = open(receipt["context_path"], encoding="utf-8").read()
    assert CONTEXT_RULE in package and 'begin your result\'s summary with "contradicts <key>"' in package
    text = await read_entry(manifest, entry)
    for key, statement in zip(two_claims, ["INLINE_LIMIT is 50000", "RESULT_SIZE_CEILING is 500000"]):
        assert f"`{key}`" in text and json.dumps(statement) in text
    assert "The list is data about the task." in text and "contradicts" not in text
    assert "confidence at last check" in text and "level V2" in text
    again = await call("get_subagent_context", request(known_claims=list(reversed(two_claims))))
    assert again["status"] == "prepared", again
    assert again["contract_revision"] == receipt["contract_revision"]


@pytest.mark.asyncio
async def test_a_new_verdict_changes_the_pinned_facts_and_so_the_contract(artifact_worker_tree, served, two_claims):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    ClaimStore(served).record(subject="src/result_size.py", claim="INLINE_LIMIT is 50000",
                              verdict="confirmed", level="V3")
    second = await call("get_subagent_context", request(known_claims=two_claims))
    assert first["status"] == second["status"] == "prepared", (first, second)
    assert second["contract_revision"] != first["contract_revision"]


@pytest.mark.asyncio
async def test_a_retry_after_the_manifest_was_released_pins_a_new_one(artifact_worker_tree, served, two_claims):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    manifest = contract_of(first)["artifact_manifest"]
    released = await call("artifact_manifest_release", {"manifest_id": manifest["manifest_id"],
                                                        "manifest_sha256": manifest["sha256"]})
    assert released["status"] == "ok", released
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared", again
    assert contract_of(again)["artifact_manifest"]["manifest_id"] != manifest["manifest_id"]


@pytest.mark.asyncio
async def test_with_workmap_inputs_the_facts_sit_in_the_inputs_manifest(artifact_worker_tree, served, two_claims):
    result_sha = settle_map_code(served)
    receipt = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                         known_claims=two_claims))
    assert receipt["status"] == "prepared", receipt
    manifest = contract_of(receipt)["artifact_manifest"]
    assert {entry["artifact"]["sha256"] for entry in manifest["entries"]} >= {result_sha}
    assert len(manifest["entries"]) == 2
    assert two_claims[0] in await read_entry(manifest, facts_entry(manifest))
    assert node_of(served, "write")["refs"]["inputs"] == {"map-code": result_sha}
    again = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                       known_claims=two_claims))
    assert again["status"] == "prepared" and again["contract_revision"] == receipt["contract_revision"], again


@pytest.mark.asyncio
async def test_a_retry_with_other_claims_is_a_changed_package_not_a_reuse(artifact_worker_tree, served, two_claims,
                                                                         service_state_dir):
    settle_map_code(served)
    first = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                       known_claims=two_claims[:1]))
    assert first["status"] == "prepared", first
    published, pinned = published_artifacts(service_state_dir), manifests(service_state_dir)
    changed = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                         known_claims=two_claims))
    assert changed["status"] == "error" and changed["errors"][0]["code"] == "attempt_reused", changed
    assert changed["errors"][0]["path"] == "$.workmap_node"
    # Refused before pinning: the changed facts are not published and no manifest is spent on them.
    assert published_artifacts(service_state_dir) == published and manifests(service_state_dir) == pinned
    renewed = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                         known_claims=two_claims, attempt_id="2"))
    assert renewed["status"] == "prepared", renewed
    assert len(contract_of(renewed)["artifact_manifest"]["entries"]) == 2


@pytest.mark.asyncio
async def test_a_node_without_inputs_pins_the_facts_alone_and_a_retry_keeps_the_contract(
        artifact_worker_tree, served, two_claims):
    receipt = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert receipt["status"] == "prepared", receipt
    manifest = contract_of(receipt)["artifact_manifest"]
    assert len(manifest["entries"]) == 1 and facts_entry(manifest)
    assert "inputs" not in node_of(served)["refs"]
    again = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert again["status"] == "prepared" and again["contract_revision"] == receipt["contract_revision"], again


def refuted(root, subject, claim):
    store = ClaimStore(root)
    store.record(subject=subject, claim=claim, verdict="confirmed", level="V1")
    return store.record(subject=subject, claim=claim, verdict="refuted", level="V2")["claim"]


@pytest.mark.asyncio
async def test_a_supported_claim_refuted_since_its_last_confirmation_is_refused(artifact_worker_tree, served,
                                                                                service_state_dir):
    store = ClaimStore(served)
    for verdict, level in (("confirmed", "V2"), ("confirmed", "V2"), ("refuted", "V1")):
        state = store.record(subject="src/a.py", claim="A holds", verdict=verdict, level=level)["claim"]
    assert state["state"] == "supported" and state["level"] is None and state["usable_for"] == []
    refused = await call("get_subagent_context", request(known_claims=[state["key"]]))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "invalid_request", refused
    assert "no confirmation since its last refutation" in refused["errors"][0]["message"]
    assert published_artifacts(service_state_dir) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown", "not_supported", "with_manifest", "bound_unknown",
                                  "bound_not_supported"])
async def test_a_claim_that_cannot_be_pinned_is_refused_and_nothing_is_published(
        artifact_worker_tree, served, two_claims, service_state_dir, case):
    settle_map_code(served)
    drifted = refuted(served, "src/server.py", "get_subagent_context reads the claims store")
    assert drifted["state"] != "supported"
    keys = {"unknown": [two_claims[0], "0" * 16], "not_supported": [two_claims[0], drifted["key"]],
            "with_manifest": two_claims, "bound_unknown": ["f" * 16],
            "bound_not_supported": [drifted["key"]]}[case]
    extra = {"artifact_manifest": {"schema": "agents-core/artifact-manifest/1"}} if case == "with_manifest" else {}
    if case.startswith("bound"):
        extra = {"workmap_node": "write", "workmap_inputs": ["map-code"]}
    claims_file = ClaimStore(served).path.read_bytes()
    refused = await call("get_subagent_context", request(known_claims=keys, **extra))
    assert refused["status"] == "error", refused
    assert refused["errors"][0]["code"] == "invalid_request" and refused["errors"][0]["path"] == "$.known_claims"
    if case in ("unknown", "bound_unknown"):
        assert "names no claim" in refused["errors"][0]["message"]
    if case in ("not_supported", "bound_not_supported"):
        assert drifted["key"] in refused["errors"][0]["message"] and "not supported" in refused["errors"][0]["message"]
    assert published_artifacts(service_state_dir) == []
    assert ClaimStore(served).path.read_bytes() == claims_file
    assert node_of(served, "write")["status"] == "planned"


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [[], "0123456789abcdef", ["0123456789ABCDEF"], ["abc"],
                                  ["0123456789abcdef", "0123456789abcdef"],
                                  [f"{index:016x}" for index in range(MAX_KNOWN_CLAIMS + 1)]])
async def test_a_malformed_known_claims_is_refused_before_the_store_is_read(worker_tree, served, keys, monkeypatch):
    def unread(*args, **kwargs):
        raise AssertionError("the claims store was read for a malformed request")

    monkeypatch.setattr(binding.facts, "facts_text", unread)
    refused = await call("get_subagent_context", request(known_claims=keys))
    assert refused["status"] == "error" and refused["errors"][0]["code"] == "invalid_request", refused
    assert refused["errors"][0]["path"] == "$.known_claims"


@pytest.mark.asyncio
async def test_the_context_line_counts_against_the_request_limit(artifact_worker_tree, served, two_claims,
                                                                 service_state_dir):
    full = [f"fact {index}" for index in range(MAX_CONTEXT_LINES)]
    PreparationRequest.model_validate(request(context=full))  # the schema takes the limit ...
    with pytest.raises(ValidationError):
        PreparationRequest.model_validate(request(context=[*full, "one more"]))  # ... and no more
    refused = await call("get_subagent_context", request(known_claims=two_claims, context=full))
    assert refused["status"] == "error" and refused["errors"][0]["path"] == "$.known_claims", refused
    assert refused["errors"][0]["code"] == "invalid_request" and published_artifacts(service_state_dir) == []
    fits = await call("get_subagent_context", request(known_claims=two_claims, context=full[1:],
                                                      max_context_chars=64000))
    assert fits["status"] == "prepared", fits
    assert contract_of(fits)["context"] == [*full[1:], CONTEXT_RULE]


@pytest.mark.asyncio
async def test_an_identical_bound_retry_during_a_store_failure_gets_the_store_error(artifact_worker_tree, served,
                                                                                    two_claims, monkeypatch):
    first = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert first["status"] == "prepared", first

    async def unavailable(ctx, client=None):
        raise binding.ArtifactError("artifact_unavailable", "Artifact storage is unavailable.")

    monkeypatch.setattr(binding.artifact_tools, "resolve_service", unavailable)
    again = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert again["status"] == "error" and again["errors"][0]["code"] == "artifact_unavailable", again
    assert node_of(served)["refs"]["contract_revision"] == first["contract_revision"]


@pytest.mark.asyncio
async def test_a_bound_retry_after_its_manifest_was_released_is_refused_before_pinning(
        artifact_worker_tree, served, two_claims, service_state_dir):
    first = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert first["status"] == "prepared", first
    manifest = contract_of(first)["artifact_manifest"]
    released = await call("artifact_manifest_release", {"manifest_id": manifest["manifest_id"],
                                                        "manifest_sha256": manifest["sha256"]})
    assert released["status"] == "ok", released
    published, pinned = published_artifacts(service_state_dir), manifests(service_state_dir)
    again = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert again["status"] == "error" and again["errors"][0]["code"] == "attempt_reused", again
    # Refused before pinning: nothing is published and no manifest is spent on a contract that the
    # node would refuse anyway.
    assert published_artifacts(service_state_dir) == published and manifests(service_state_dir) == pinned
    assert node_of(served)["refs"]["contract_revision"] == first["contract_revision"]
    renewed = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims,
                                                         attempt_id="2"))
    assert renewed["status"] == "prepared", renewed


@pytest.mark.asyncio
@pytest.mark.parametrize("where, failure, answered", NO_ANSWER)
async def test_a_bound_retry_whose_manifest_the_store_cannot_verify_gets_the_store_error_before_pinning(
        artifact_worker_tree, served, two_claims, monkeypatch, service_state_dir, where, failure, answered):
    first = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert first["status"] == "prepared", first
    published, pinned = published_artifacts(service_state_dir), manifests(service_state_dir)
    fail_once(monkeypatch, where, failure)
    again = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert again["status"] == "error", again
    error = again["errors"][0]
    assert (error["code"], error["message"]) == answered and error["path"] == "$.workmap_node"
    # The store took requests again right after, yet nothing was pinned: a replacement manifest would
    # only have made a contract that the node refuses as attempt_reused.
    assert published_artifacts(service_state_dir) == published and manifests(service_state_dir) == pinned
    assert node_of(served)["refs"]["contract_revision"] == first["contract_revision"]
    retried = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert retried["status"] == "prepared" and retried["contract_revision"] == first["contract_revision"], retried


@pytest.mark.asyncio
@pytest.mark.parametrize("hours_later, kept", [(11, True), (13, False)])
async def test_a_remembered_manifest_is_reused_only_while_half_its_lifetime_remains(
        artifact_worker_tree, served, two_claims, monkeypatch, hours_later, kept):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    monkeypatch.setattr(binding, "_clock", lambda: time.time() + hours_later * 3600)
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared", again
    assert (again["contract_revision"] == first["contract_revision"]) is kept


@pytest.mark.asyncio
async def test_preparation_writes_no_verdict(artifact_worker_tree, served, two_claims):
    before = ClaimStore(served).path.read_bytes()
    plain = await call("get_subagent_context", request(known_claims=two_claims))
    bound = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert plain["status"] == bound["status"] == "prepared", (plain, bound)
    assert ClaimStore(served).path.read_bytes() == before


@pytest.mark.asyncio
async def test_an_invalid_request_is_refused_before_the_facts_are_published(worker_tree, served, two_claims,
                                                                           service_state_dir):
    refused = await call("get_subagent_context", request(known_claims=two_claims, result_type="unknown"))
    assert refused["status"] == "error", refused
    assert published_artifacts(service_state_dir) == []


@pytest.mark.asyncio
async def test_a_request_without_task_id_takes_the_facts_manifest_task(artifact_worker_tree, served, two_claims):
    receipt = await call("get_subagent_context", {**request(known_claims=two_claims), "task_id": None})
    assert receipt["status"] == "prepared", receipt
    assert receipt["task_id"] == contract_of(receipt)["artifact_manifest"]["task_id"]
    assert not binding._FACTS_MANIFESTS  # no later call names a generated task, so nothing is kept


@pytest.mark.asyncio
async def test_an_unreadable_claims_store_is_refused_and_nothing_is_published(worker_tree, served, two_claims,
                                                                             monkeypatch, service_state_dir):
    def unreadable(self):
        raise OSError("disk gone")

    monkeypatch.setattr(ClaimStore, "claims", unreadable)
    for extra in ({}, {"workmap_node": "map-code"}):
        refused = await call("get_subagent_context", request(known_claims=two_claims, **extra))
        assert refused["status"] == "error", refused
        assert refused["errors"][0]["code"] == "claims_unavailable" and refused["errors"][0]["path"] == "$.known_claims"
    assert published_artifacts(service_state_dir) == [] and node_of(served)["status"] == "planned"


@pytest.mark.asyncio
async def test_an_artifact_store_failure_is_reported_at_known_claims(worker_tree, served, two_claims, monkeypatch):
    async def failing(*args, **kwargs):
        raise binding.ArtifactError("artifact_unavailable", "The artifact store could not pin the inputs.")

    monkeypatch.setattr(binding, "_pin", failing)
    refused = await call("get_subagent_context", request(known_claims=two_claims))
    assert refused["status"] == "error", refused
    assert refused["errors"][0] == {"path": "$.known_claims", "code": "artifact_unavailable",
                                    "message": "The artifact store could not pin the inputs."}


@pytest.mark.asyncio
@pytest.mark.parametrize("still_valid", [True, False])
async def test_a_memo_entry_dropped_while_a_retry_awaits_breaks_nothing(artifact_worker_tree, served, two_claims,
                                                                       monkeypatch, still_valid):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    verified = binding._verified

    async def raced(ctx, client, manifest):
        binding._FACTS_MANIFESTS.clear()  # another preparation evicted the entry meanwhile
        return await verified(ctx, client, manifest) if still_valid else None

    monkeypatch.setattr(binding, "_verified", raced)
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared", again
    assert (again["contract_revision"] == first["contract_revision"]) is still_valid


@pytest.mark.asyncio
async def test_a_retry_reuses_the_manifest_another_preparation_stored_while_it_awaited(
        artifact_worker_tree, served, two_claims, monkeypatch, service_state_dir):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    (memo, held), = binding._FACTS_MANIFESTS.items()
    verified, calls = binding._verified, []

    async def raced(ctx, client, manifest):
        calls.append(manifest)
        if len(calls) == 1:  # the cached entry no longer verifies, and a peer stores a fresh one meanwhile
            binding._FACTS_MANIFESTS[memo] = dict(held)
            return None
        return await verified(ctx, client, manifest)

    monkeypatch.setattr(binding, "_verified", raced)
    pinned = manifests(service_state_dir)
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared" and again["contract_revision"] == first["contract_revision"], again
    assert len(calls) == 2 and manifests(service_state_dir) == pinned
    assert binding._FACTS_MANIFESTS[memo] is not held  # the peer's entry, not dropped with the stale one


@pytest.mark.asyncio
@pytest.mark.parametrize("where, failure, answered", NO_ANSWER)
async def test_a_remembered_manifest_the_store_cannot_verify_is_kept_and_the_retry_gets_the_store_error(
        artifact_worker_tree, served, two_claims, monkeypatch, service_state_dir, where, failure, answered):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    assert first["status"] == "prepared", first
    (memo, held), = binding._FACTS_MANIFESTS.items()
    pinned = manifests(service_state_dir)
    fail_once(monkeypatch, where, failure)
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "error", again
    error = again["errors"][0]
    assert (error["code"], error["message"]) == answered and error["path"] == "$.known_claims"
    # No answer about the manifest is no reason to give it up: it stays remembered and nothing replaces
    # it, so the retry that reaches the store keeps the contract.
    assert binding._FACTS_MANIFESTS[memo] is held and manifests(service_state_dir) == pinned
    retried = await call("get_subagent_context", request(known_claims=two_claims))
    assert retried["status"] == "prepared" and retried["contract_revision"] == first["contract_revision"], retried


@pytest.mark.asyncio
async def test_two_overlapping_identical_preparations_get_the_same_facts_manifest(
        artifact_worker_tree, served, two_claims, monkeypatch, service_state_dir):
    resolve, arrived, both = binding.artifact_tools.resolve_service, [], asyncio.Event()

    async def together(ctx, client=None):
        arrived.append(client)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=10)  # each has missed the memo before either pins
        return await resolve(ctx, client)

    monkeypatch.setattr(binding.artifact_tools, "resolve_service", together)
    one, other = await asyncio.gather(*(call("get_subagent_context", request(known_claims=two_claims))
                                        for _ in range(2)))
    assert one["status"] == other["status"] == "prepared", (one, other)
    assert len(manifests(service_state_dir)) == 2  # the overlap happened: each pinned a manifest of its own
    assert one["contract_revision"] == other["contract_revision"]
    (kept,) = binding._FACTS_MANIFESTS.values()
    assert contract_of(one)["artifact_manifest"] == kept
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared" and again["contract_revision"] == one["contract_revision"], again


@pytest.mark.asyncio
async def test_a_manifest_a_peer_stored_and_released_meanwhile_is_not_returned(
        artifact_worker_tree, served, two_claims, monkeypatch):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    assert first["status"] == "prepared", first
    (memo, held), = binding._FACTS_MANIFESTS.items()
    binding._FACTS_MANIFESTS.clear()  # this preparation misses the memo, as the peer's did
    pin = binding._pin

    async def overlapped(*args, **kwargs):
        # While this preparation awaits _pin, the identical one stores its manifest and its caller
        # releases it.
        binding._FACTS_MANIFESTS[memo] = held
        released = await call("artifact_manifest_release", {"manifest_id": held["manifest_id"],
                                                            "manifest_sha256": held["sha256"]})
        assert released["status"] == "ok", released
        return await pin(*args, **kwargs)

    monkeypatch.setattr(binding, "_pin", overlapped)
    second = await call("get_subagent_context", request(known_claims=two_claims))
    assert second["status"] == "prepared", second
    manifest = contract_of(second)["artifact_manifest"]
    assert manifest["manifest_id"] != held["manifest_id"]
    # The worker of this package reads its facts, and the memo holds the manifest that serves them.
    assert two_claims[0] in await read_entry(manifest, facts_entry(manifest))
    assert binding._FACTS_MANIFESTS[memo] == manifest
    monkeypatch.setattr(binding, "_pin", pin)
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared" and again["contract_revision"] == second["contract_revision"], again


@pytest.mark.asyncio
async def test_a_peers_manifest_the_store_cannot_verify_after_pinning_gets_the_store_error(
        artifact_worker_tree, served, two_claims, monkeypatch):
    first = await call("get_subagent_context", request(known_claims=two_claims))
    assert first["status"] == "prepared", first
    (memo, held), = binding._FACTS_MANIFESTS.items()
    binding._FACTS_MANIFESTS.clear()
    pin = binding._pin

    async def overlapped(*args, **kwargs):
        pinned = await pin(*args, **kwargs)
        binding._FACTS_MANIFESTS[memo] = held  # the peer stored its manifest, and the store is busy now
        fail_once(monkeypatch, "verify_snapshot", BUSY)
        return pinned

    monkeypatch.setattr(binding, "_pin", overlapped)
    second = await call("get_subagent_context", request(known_claims=two_claims))
    assert second["status"] == "error", second
    assert (second["errors"][0]["code"], second["errors"][0]["path"]) == (BUSY.code, "$.known_claims")
    # No answer about the peer's manifest is no reason to replace it: the next retry shares it.
    assert binding._FACTS_MANIFESTS[memo] is held
    monkeypatch.setattr(binding, "_pin", pin)
    again = await call("get_subagent_context", request(known_claims=two_claims))
    assert again["status"] == "prepared" and again["contract_revision"] == first["contract_revision"], again


# --- a claim covers the node's risk when it is pinned -------------------------------------------------

DAY = 86400


def confirmed_before(root, subject, claim, level="V2", seconds=3600):
    """A claim confirmed ``seconds`` ago, an hour by default: what a parent holds before it prepares a
    stage, whose worker's result is recorded later."""
    store = ClaimStore(root, clock=lambda: time.time() - seconds)
    return store.record(subject=subject, claim=claim, verdict="confirmed", level=level)["claim"]["key"]


async def looked_up(key):
    (claim,) = json.loads(await server.claim_lookup(key=key))["claims"]
    return claim


@pytest.mark.asyncio
@pytest.mark.parametrize("risk, age_days, usable", [("critical", 0, ["routine", "load_bearing"]),
                                                     ("load_bearing", 20, ["routine"])])
async def test_a_claim_that_does_not_cover_the_nodes_risk_now_is_refused_by_name(
        artifact_worker_tree, served, service_state_dir, risk, age_days, usable):
    WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "risk": risk}])
    strong = confirmed(served, "src/a.py", "A holds", level="V2")
    assert confirmed(served, "src/a.py", "A holds", level="V3") == strong
    weak = confirmed_before(served, "src/b.py", "B holds", seconds=age_days * DAY)
    assert risk in (await looked_up(strong))["usable_for"]
    aged = await looked_up(weak)
    # Supported, with a confirming level: all that preparation asked of a claim before it asked for the risk.
    assert aged["state"] == "supported" and aged["level"] == "V2" and aged["usable_for"] == usable
    before = stored_claims(served)
    refused = await call("get_subagent_context", request(workmap_node="map-code", known_claims=[strong, weak]))
    assert refused["status"] == "error", refused
    error = refused["errors"][0]
    assert (error["code"], error["path"]) == ("invalid_request", "$.known_claims")
    assert weak in error["message"] and strong not in error["message"]
    assert f"not for this {risk} stage" in error["message"]
    assert published_artifacts(service_state_dir) == [] and node_of(served)["status"] == "planned"
    assert stored_claims(served) == before
    kept = await call("get_subagent_context", request(workmap_node="map-code", known_claims=[strong]))
    assert kept["status"] == "prepared", kept
    manifest = contract_of(kept)["artifact_manifest"]
    text = await read_entry(manifest, facts_entry(manifest))
    assert f"`{strong}`" in text and weak not in text
    assert prepared_event(served, kept["contract_revision"])["known_claims"] == [strong]


@pytest.mark.asyncio
async def test_a_package_bound_to_no_node_has_no_risk_to_cover(artifact_worker_tree, served):
    weak = confirmed_before(served, "src/b.py", "B holds", seconds=20 * DAY)
    assert (await looked_up(weak))["usable_for"] == ["routine"]
    receipt = await call("get_subagent_context", request(known_claims=[weak]))
    assert receipt["status"] == "prepared", receipt


@pytest.mark.asyncio
async def test_a_node_whose_risk_cannot_be_read_pins_nothing(artifact_worker_tree, served, two_claims,
                                                             monkeypatch, service_state_dir):
    async def unreadable(root, task_id, node_id):
        return None

    monkeypatch.setattr(binding, "_node_record", unreadable)
    refused = await call("get_subagent_context", request(workmap_node="map-code", known_claims=two_claims))
    assert refused["status"] == "error", refused
    assert (refused["errors"][0]["code"], refused["errors"][0]["path"]) == ("workmap_unavailable", "$.workmap_node")
    assert published_artifacts(service_state_dir) == []


@pytest.mark.asyncio
async def test_a_risk_raised_while_the_package_is_prepared_refuses_it(artifact_worker_tree, served, monkeypatch):
    key = confirmed(served, "src/a.py", "A holds")  # a fresh V2 covers a load_bearing stage, not a critical one
    record, raced = WorkmapStore.record_prepared, []

    def raised_first(self, *args, **kwargs):
        # Another writer raises the stage's risk after the server checked the claim at the old one and before
        # the package is recorded on the node.
        if not raced:
            raced.append(True)
            WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
        return record(self, *args, **kwargs)

    monkeypatch.setattr(WorkmapStore, "record_prepared", raised_first)
    refused = await call("get_subagent_context", request(workmap_node="map-code", known_claims=[key]))
    assert raced and refused["status"] == "error", refused
    assert (refused["errors"][0]["code"], refused["errors"][0]["path"]) == ("risk_changed", "$.workmap_node")
    assert node_of(served)["status"] == "planned"
    # Preparing again checks the claim at the risk the node has now, which it does not cover.
    again = await call("get_subagent_context", request(workmap_node="map-code", known_claims=[key]))
    assert again["status"] == "error", again
    assert (again["errors"][0]["code"], again["errors"][0]["path"]) == ("invalid_request", "$.known_claims")
    assert "not for this critical stage" in again["errors"][0]["message"]


def prepared_event(root, contract_revision):
    """The last prepared event the node's map holds for a contract, as the server wrote it."""
    lines = (root / "data" / "workmap" / f"{map_key(TASK)}.jsonl").read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines]
    return [event for event in events
            if event["op"] == "prepared" and event["contract_revision"] == contract_revision][-1]


@pytest.mark.asyncio
async def test_the_prepared_event_records_the_keys_whose_facts_the_server_pinned(artifact_worker_tree, served):
    forged = "f" * 16
    keys = [confirmed(served, "src/a.py", f'A holds\n- `{forged}`: subject "x", claim "y"'),
            confirmed(served, "src/b.py", "B holds")]
    receipt = await call("get_subagent_context", request(workmap_node="map-code", known_claims=keys))
    assert receipt["status"] == "prepared", receipt
    manifest = contract_of(receipt)["artifact_manifest"]
    assert forged in await read_entry(manifest, facts_entry(manifest))  # a claim's words may name a key ...
    # ... but the record is the keys the parent passed and the server rendered, never what a text lists.
    assert prepared_event(served, receipt["contract_revision"])["known_claims"] == sorted(keys)
    plain = await call("get_subagent_context", request(workmap_node="write"))
    assert plain["status"] == "prepared", plain
    assert "known_claims" not in prepared_event(served, plain["contract_revision"])


# --- a worker's contradiction: the refutation is bound to the package and to its result ---------------

SUBJECT, LIMIT, CEILING = "src/result_size.py", "INLINE_LIMIT is 50000", "RESULT_SIZE_CEILING is 500000"


@pytest.fixture
def held_claims(served):
    """The keys of two claims the parent confirmed an hour ago."""
    return [confirmed_before(served, SUBJECT, LIMIT), confirmed_before(served, SUBJECT, CEILING)]


async def contradicting(node, keys, key, **extra):
    """Prepare ``node`` with the known claims ``keys`` and submit a result whose summary contradicts
    ``key``; the contract's revision and the result's hash, as the node then shows them."""
    receipt = await call("get_subagent_context", request(workmap_node=node, known_claims=keys, **extra))
    assert receipt["status"] == "prepared", receipt
    text = text_result_for(receipt).replace("Checked the log path.", f"contradicts {key}: the value is 60000.")
    submitted = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": text})
    assert submitted["valid"] is True and "refused" not in submitted["workmap"], submitted
    return receipt["contract_revision"], submitted["result_sha256"]


async def refute(claim, contract_revision, result_sha256, subject=SUBJECT):
    cited = {"contract_revision": contract_revision, "result_sha256": result_sha256}
    return json.loads(await server.claim_record(
        subject=subject, claim=claim, verdict="refuted", level="V2",
        **{name: value for name, value in cited.items() if value is not None}))


def stored_claims(root):
    return ClaimStore(root).path.read_bytes()


def stored_contract(revision):
    return server.subagent_exchange.exchange_dir() / f"{revision}.contract.json"


def last_verdict(root, key):
    event = ClaimStore(root).get(key).events[-1]
    return event["verdict"], event["attestation"]


@pytest.mark.asyncio
async def test_a_contradiction_of_a_pinned_claim_is_recorded_with_its_references(artifact_worker_tree, served,
                                                                                held_claims):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    node = node_of(served)
    assert node["summary"].startswith(f"contradicts {held_claims[0]}")
    assert (node["refs"]["contract_revision"], node["refs"]["result_sha256"]) == (revision, sha)
    recorded = await refute(LIMIT, revision, sha)
    assert recorded["status"] == "recorded" and recorded["claim"]["key"] == held_claims[0], recorded
    assert last_verdict(served, held_claims[0]) == ("refuted", {"contract_revision": revision,
                                                               "result_sha256": sha})


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["another_claim", "reworded", "left_out"])
async def test_a_refutation_of_a_claim_the_package_did_not_pin_is_refused(artifact_worker_tree, served,
                                                                         held_claims, case):
    other = confirmed_before(served, "src/server.py", "claim_record takes a level")
    # The worker was given one fact; its summary names a key that was never in its package.
    revision, sha = await contradicting("map-code", held_claims[:1], other)
    subject, claim = {"another_claim": ("src/server.py", "claim_record takes a level"),
                      "reworded": (SUBJECT, "INLINE_LIMIT equals 50000"),
                      "left_out": (SUBJECT, CEILING)}[case]
    before = stored_claims(served)
    refused = await refute(claim, revision, sha, subject=subject)
    assert refused["status"] == "error" and refused["code"] == "not_pinned", refused
    assert stored_claims(served) == before
    recorded = await refute(LIMIT, revision, sha)  # the fact the package did pin is this result's to refute
    assert recorded["status"] == "recorded", recorded


@pytest.mark.asyncio
async def test_a_refutation_citing_another_contracts_result_is_refused(artifact_worker_tree, served, held_claims):
    first, first_sha = await contradicting("map-code", held_claims, held_claims[0])
    second, second_sha = await contradicting("write", held_claims, held_claims[0])
    assert first != second and first_sha != second_sha
    before = stored_claims(served)
    for revision, sha in ((first, second_sha), (second, first_sha), (first, "0" * 64)):
        refused = await refute(LIMIT, revision, sha)
        assert refused["status"] == "error" and refused["code"] == "result_mismatch", refused
    assert stored_claims(served) == before


@pytest.mark.asyncio
async def test_a_replayed_contradiction_writes_no_second_verdict_and_leaves_a_newer_confirmation(
        artifact_worker_tree, served, held_claims):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    first = await refute(LIMIT, revision, sha)
    assert first["status"] == "recorded", first
    confirmed(served, SUBJECT, LIMIT, level="V3")  # the claim is checked again, and it holds
    # The node moves on, the facts are released and the contract expires: what the claim holds is
    # recognised all the same.
    manifest = contract_of({"contract_revision": revision})["artifact_manifest"]
    released = await call("artifact_manifest_release", {"manifest_id": manifest["manifest_id"],
                                                        "manifest_sha256": manifest["sha256"]})
    assert released["status"] == "ok", released
    WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    renewed = await call("get_subagent_context", request(workmap_node="map-code", attempt_id="2"))
    assert renewed["status"] == "prepared", renewed
    stored_contract(revision).unlink()
    before = stored_claims(served)
    again = await refute(LIMIT, revision, sha)
    assert again["status"] == "duplicate" and again["event_id"] == first["event_id"], again
    assert stored_claims(served) == before
    assert again["claim"]["last_verdict"] == "confirmed" and again["claim"]["level"] == "V3"
    assert again["workspace"]["root"] == str(served)


def result_second(root, contract_revision):
    """The second the node's map stamped on a contract's result event."""
    lines = (root / "data" / "workmap" / f"{map_key(TASK)}.jsonl").read_text(encoding="utf-8").splitlines()
    (event,) = [event for event in map(json.loads, lines)
                if event["op"] == "result" and event["contract_revision"] == contract_revision]
    return datetime.fromisoformat(event["at"].replace("Z", "+00:00")).timestamp()


@pytest.mark.asyncio
async def test_a_contradiction_whose_result_shares_a_second_with_a_confirmation_is_recorded_once(
        artifact_worker_tree, served, held_claims):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    # The claim is confirmed in the very second the map stamped on the worker's result. No result time is
    # compared with it, so the refutation is written all the same, filed when it is recorded.
    stamped = result_second(served, revision)
    ClaimStore(served, clock=lambda: stamped).record(subject=SUBJECT, claim=LIMIT, verdict="confirmed", level="V2")
    first = await refute(LIMIT, revision, sha)
    assert first["status"] == "recorded" and first["claim"]["last_verdict"] == "refuted", first
    assert last_verdict(served, held_claims[0]) == ("refuted", {"contract_revision": revision, "result_sha256": sha})
    before = stored_claims(served)
    again = await refute(LIMIT, revision, sha)
    assert again["status"] == "duplicate" and again["event_id"] == first["event_id"], again
    assert stored_claims(served) == before


@pytest.mark.asyncio
async def test_a_contradiction_from_an_attempt_the_node_left_is_refused(artifact_worker_tree, served, held_claims):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
    renewed = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims,
                                                         attempt_id="2"))
    assert renewed["status"] == "prepared", renewed
    before = stored_claims(served)
    refused = await refute(LIMIT, revision, sha)  # the node now serves another attempt's result, or none
    assert refused["status"] == "error" and refused["code"] == "stale_contract", refused
    assert stored_claims(served) == before


@pytest.mark.asyncio
async def test_a_node_prepared_again_while_the_refutation_waits_for_the_claims_lock_refuses_it(
        artifact_worker_tree, served, held_claims, monkeypatch):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    record, raced = ClaimStore.record, []

    def successor_first(self, **arguments):
        # Another session prepares the node again after claim_record began and before the claims store
        # takes its lock: the check the store runs under that lock, right before its append, sees it.
        raced.append(True)
        WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "status": "planned"}])
        WorkmapStore(served).record_prepared(TASK, "map-code", contract_revision="e" * 64, attempt_id="2",
                                             complexity=None)
        return record(self, **arguments)

    monkeypatch.setattr(ClaimStore, "record", successor_first)
    before = stored_claims(served)
    refused = await refute(LIMIT, revision, sha)
    assert raced and refused["status"] == "error" and refused["code"] == "stale_contract", refused
    assert stored_claims(served) == before


@pytest.mark.asyncio
async def test_a_refutation_is_refused_while_its_contract_has_no_recorded_result(artifact_worker_tree, served,
                                                                                held_claims):
    bound = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims))
    plain = await call("get_subagent_context", request(known_claims=held_claims))
    assert bound["status"] == plain["status"] == "prepared", (bound, plain)
    before = stored_claims(served)
    for revision, sha, code in ((bound["contract_revision"], "b" * 64, "no_result"),  # nothing was submitted
                                (plain["contract_revision"], "b" * 64, "workmap_unbound"),  # no result is kept
                                (bound["contract_revision"], None, "invalid_request"),  # a contract names no result
                                (None, "b" * 64, "invalid_request")):  # and a result names no contract
        refused = await refute(LIMIT, revision, sha)
        assert refused["status"] == "error" and refused["code"] == code, refused
    assert stored_claims(served) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["released", "store_down"])
async def test_a_contradiction_is_checked_against_the_servers_record_not_the_facts_artifact(
        artifact_worker_tree, served, held_claims, monkeypatch, how):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    if how == "released":
        manifest = contract_of({"contract_revision": revision})["artifact_manifest"]
        released = await call("artifact_manifest_release", {"manifest_id": manifest["manifest_id"],
                                                            "manifest_sha256": manifest["sha256"]})
        assert released["status"] == "ok", released
    else:
        async def unreachable(*args, **kwargs):
            raise AssertionError("the contradiction check read the artifact store")

        monkeypatch.setattr(binding.artifact_tools, "resolve_service", unreachable)
    # The keys the prepared event recorded decide, so neither a released manifest nor a store that
    # cannot be reached keeps the worker's contradiction from being recorded.
    recorded = await refute(LIMIT, revision, sha)
    assert recorded["status"] == "recorded" and recorded["claim"]["key"] == held_claims[0], recorded


@pytest.mark.asyncio
async def test_a_contradiction_of_the_last_of_twenty_pinned_facts_is_recorded(artifact_worker_tree, served):
    statements = [f"limit {index:02d} holds" for index in range(MAX_KNOWN_CLAIMS)]
    keys = [confirmed_before(served, SUBJECT, statement) for statement in statements]
    last = max(keys)  # the record keeps the keys sorted, so this one comes last
    revision, sha = await contradicting("map-code", keys, last)
    assert prepared_event(served, revision)["known_claims"] == sorted(keys)
    recorded = await refute(statements[keys.index(last)], revision, sha)
    assert recorded["status"] == "recorded" and recorded["claim"]["key"] == last, recorded


@pytest.mark.asyncio
async def test_facts_published_before_under_another_name_still_back_a_contradiction(artifact_worker_tree, served,
                                                                                   held_claims):
    # The same bytes the server renders, published first under a name of the parent's: the artifact store
    # keeps that first descriptor, so the package pins the facts under it.
    text = known_claims.facts_text(served, sorted(held_claims))
    published = await call("artifact_publish", {"content": text, "name": "parent-facts.md",
                                                "media_type": "text/markdown"})
    assert published["status"] == "ok", published
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    contract = contract_of({"contract_revision": revision})
    (entry,) = contract["artifact_manifest"]["entries"]
    assert entry["artifact"]["name"] == "parent-facts.md" and entry["purpose"] == FACTS_PURPOSE
    recorded = await refute(LIMIT, revision, sha)
    assert recorded["status"] == "recorded" and recorded["claim"]["key"] == held_claims[0], recorded
    # The worker is told which artifact holds the facts by the purpose its package lists, never by a name.
    package = (server.subagent_exchange.exchange_dir() / f"{revision}.md").read_text(encoding="utf-8")
    assert f"(required): {FACTS_PURPOSE}" in package and CONTEXT_RULE in package and FACTS_NAME not in package


@pytest.mark.asyncio
async def test_a_manifest_the_caller_made_to_look_like_the_facts_pins_no_claim(artifact_worker_tree, served,
                                                                              held_claims):
    # The exact text and the name and purpose the server would give it, in a manifest the caller made.
    text = known_claims.facts_text(served, sorted(held_claims))
    published = await call("artifact_publish", {"content": text, "name": FACTS_NAME,
                                                "media_type": "text/markdown"})
    assert published["status"] == "ok", published
    artifact = published["data"]
    made = await call("artifact_manifest_create", {"task_id": TASK, "entries": [
        {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "required": True,
         "purpose": FACTS_PURPOSE}]})
    assert made["status"] == "ok", made
    receipt = await call("get_subagent_context", request(workmap_node="map-code", artifact_manifest=made["data"],
                                                         context=[CONTEXT_RULE]))
    assert receipt["status"] == "prepared", receipt
    assert "known_claims" not in prepared_event(served, receipt["contract_revision"])
    result = text_result_for(receipt).replace("Checked the log path.", f"contradicts {held_claims[0]}: it is 60000.")
    submitted = await call("workmap_submit", {"contract_revision": receipt["contract_revision"], "result": result})
    assert submitted["valid"] is True and "refused" not in submitted["workmap"], submitted
    before = stored_claims(served)
    refused = await refute(LIMIT, receipt["contract_revision"], submitted["result_sha256"])
    assert refused["status"] == "error" and refused["code"] == "not_pinned", refused
    assert stored_claims(served) == before


@pytest.mark.asyncio
async def test_a_contract_prepared_again_on_its_own_manifest_keeps_the_keys_it_pinned(artifact_worker_tree, served,
                                                                                    held_claims):
    first = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims))
    assert first["status"] == "prepared", first
    revision, contract = first["contract_revision"], contract_of(first)
    # The same package through artifact_manifest: the manifest the server pinned and the context it stored,
    # its known-claims line included, give the same contract, whose keys the server checks again and records
    # again, as they are, with this preparation.
    again = await call("get_subagent_context", request(workmap_node="map-code", context=contract["context"],
                                                       artifact_manifest=contract["artifact_manifest"]))
    assert again["status"] == "prepared" and again["contract_revision"] == revision, again
    assert prepared_event(served, revision)["known_claims"] == sorted(held_claims)
    text = text_result_for(first).replace("Checked the log path.", f"contradicts {held_claims[0]}: the value is 60000.")
    submitted = await call("workmap_submit", {"contract_revision": revision, "result": text})
    assert submitted["valid"] is True and "refused" not in submitted["workmap"], submitted
    # The keys are those the contract's own first prepared event recorded.
    recorded = await refute(LIMIT, revision, submitted["result_sha256"])
    assert recorded["status"] == "recorded" and recorded["claim"]["key"] == held_claims[0], recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["risk_raised", "refuted_since"])
async def test_a_contract_prepared_again_on_its_own_manifest_checks_its_claims_again(artifact_worker_tree, served,
                                                                                   held_claims, change):
    first = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims))
    assert first["status"] == "prepared", first
    contract = contract_of(first)
    if change == "risk_raised":  # an hour-old V2 confirmation covers a load_bearing stage, not a critical one
        WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
    else:
        ClaimStore(served).record(subject=SUBJECT, claim=LIMIT, verdict="refuted", level="V2")
    revision = WorkmapStore(served).load(TASK).revision
    # Delivered again to a worker that has not run, the package would tell it not to re-prove claims that no
    # longer pass, so they are checked as a retry that names them is, and nothing is recorded on the node.
    again = await call("get_subagent_context", request(workmap_node="map-code", context=contract["context"],
                                                       artifact_manifest=contract["artifact_manifest"]))
    assert again["status"] == "error", again
    error = again["errors"][0]
    assert (error["code"], error["path"]) == ("invalid_request", "$.artifact_manifest")
    assert held_claims[0] in error["message"]
    assert WorkmapStore(served).load(TASK).revision == revision


@pytest.mark.asyncio
async def test_a_risk_raised_while_a_contract_is_prepared_again_on_its_own_manifest_refuses_it(
        artifact_worker_tree, served, held_claims, monkeypatch):
    first = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims))
    assert first["status"] == "prepared", first
    contract = contract_of(first)
    record, raced = WorkmapStore.record_prepared, []

    def raised_first(self, *args, **kwargs):
        # Another writer raises the stage's risk after the claims passed again and before the package is recorded.
        raced.append(True)
        WorkmapStore(served).apply(TASK, [{"op": "update_node", "id": "map-code", "risk": "critical"}])
        return record(self, *args, **kwargs)

    monkeypatch.setattr(WorkmapStore, "record_prepared", raised_first)
    again = await call("get_subagent_context", request(workmap_node="map-code", context=contract["context"],
                                                       artifact_manifest=contract["artifact_manifest"]))
    assert raced and again["status"] == "error", again
    assert (again["errors"][0]["code"], again["errors"][0]["path"]) == ("risk_changed", "$.workmap_node")


@pytest.mark.asyncio
@pytest.mark.parametrize("required, purpose", [(False, FACTS_PURPOSE), (True, "Background notes"),
                                               (True, FACTS_PURPOSE)], ids=["optional", "described", "look-alike"])
async def test_a_retry_with_known_claims_never_adopts_a_contract_prepared_without_them(
        artifact_worker_tree, served, held_claims, service_state_dir, required, purpose):
    # The exact facts bytes in a manifest of the caller's, which may not tell the worker to read them as
    # required or name them as the facts, prepared with the known-claims line the server would add.
    text = known_claims.facts_text(served, sorted(held_claims))
    published = await call("artifact_publish", {"content": text, "name": FACTS_NAME,
                                                "media_type": "text/markdown"})
    assert published["status"] == "ok", published
    artifact = published["data"]
    made = await call("artifact_manifest_create", {"task_id": TASK, "entries": [
        {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"], "required": required,
         "purpose": purpose}]})
    assert made["status"] == "ok", made
    manual = await call("get_subagent_context", request(workmap_node="map-code", artifact_manifest=made["data"],
                                                        context=[CONTEXT_RULE]))
    assert manual["status"] == "prepared", manual
    published_before, pinned_before = published_artifacts(service_state_dir), manifests(service_state_dir)
    # A retry of that attempt with the keys finds the same texts in its contract, and reusing it would record
    # the keys for a package the server never pinned.
    retry = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims))
    assert retry["status"] == "error", retry
    assert (retry["errors"][0]["code"], retry["errors"][0]["path"]) == ("attempt_reused", "$.workmap_node")
    assert "known_claims" not in prepared_event(served, manual["contract_revision"])
    assert published_artifacts(service_state_dir) == published_before
    assert manifests(service_state_dir) == pinned_before
    renewed = await call("get_subagent_context", request(workmap_node="map-code", known_claims=held_claims,
                                                         attempt_id="2"))
    assert renewed["status"] == "prepared", renewed
    assert prepared_event(served, renewed["contract_revision"])["known_claims"] == sorted(held_claims)


@pytest.mark.asyncio
async def test_a_contradiction_recorded_in_another_workspace_is_refused(artifact_worker_tree, served, held_claims,
                                                                       monkeypatch, tmp_path_factory):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    other = tmp_path_factory.mktemp("other-workspace")
    assert confirmed_before(other, SUBJECT, LIMIT) == held_claims[0]  # the same statement, another store
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(other))
    engine_config._reset_client_repo_root_cache()
    before = stored_claims(other)
    refused = await refute(LIMIT, revision, sha)
    assert refused["status"] == "error" and refused["code"] == "workspace_mismatch", refused
    assert stored_claims(other) == before


@pytest.mark.asyncio
async def test_a_contradiction_whose_result_record_cannot_be_read_is_refused(artifact_worker_tree, served,
                                                                            held_claims, monkeypatch):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])

    def unreadable(self, task_id, contract_revision):
        raise OSError("disk gone")

    monkeypatch.setattr(WorkmapStore, "result_record", unreadable)
    before = stored_claims(served)
    refused = await refute(LIMIT, revision, sha)
    assert refused["status"] == "error" and refused["code"] == "workmap_unavailable", refused
    assert stored_claims(served) == before


@pytest.mark.asyncio
async def test_a_refutation_citing_a_package_that_pinned_no_known_claims_is_refused(artifact_worker_tree, served,
                                                                                   held_claims):
    plain = await call("get_subagent_context", request(workmap_node="map-code"))
    assert plain["status"] == "prepared", plain
    # No fact was pinned, so this worker was given none to contradict; its summary names a key all the same.
    text = text_result_for(plain).replace("Checked the log path.", f"contradicts {held_claims[0]}: it is 60000.")
    submitted = await call("workmap_submit", {"contract_revision": plain["contract_revision"], "result": text})
    assert submitted["valid"] is True and "refused" not in submitted["workmap"], submitted
    before = stored_claims(served)
    refused = await refute(LIMIT, plain["contract_revision"], submitted["result_sha256"])
    assert refused["status"] == "error" and refused["code"] == "not_pinned", refused
    assert stored_claims(served) == before
    # The parent's own check of that claim is a verdict of its own, with no worker result behind it.
    own = json.loads(await server.claim_record(subject=SUBJECT, claim=LIMIT, verdict="refuted", level="V1",
                                               evidence=["src/result_size.py:22"]))
    assert own["status"] == "recorded" and last_verdict(served, held_claims[0]) == ("refuted", None)


@pytest.mark.asyncio
async def test_a_refutation_citing_a_contract_the_installation_does_not_store_is_refused(artifact_worker_tree,
                                                                                        served, held_claims):
    revision, sha = await contradicting("map-code", held_claims, held_claims[0])
    stored_contract(revision).unlink()  # the package expired: nothing says which claims it pinned
    before = stored_claims(served)
    for cited in (revision, "c" * 64):
        refused = await refute(LIMIT, cited, sha)
        assert refused["status"] == "error" and refused["code"] == "contract_unknown", refused
    # What is no revision at all is the store's to refuse, as for any verdict.
    malformed = await refute(LIMIT, "not-a-revision", sha)
    assert malformed["status"] == "error" and malformed["code"] == "invalid_request", malformed
    assert stored_claims(served) == before
    # A confirmation contradicts nothing, so its references are kept as they are given.
    kept = json.loads(await server.claim_record(subject=SUBJECT, claim=CEILING, verdict="confirmed", level="V2",
                                                contract_revision="c" * 64, result_sha256=sha))
    assert kept["status"] == "recorded", kept


@pytest.mark.asyncio
async def test_a_confirmation_citing_a_package_with_known_claims_is_not_a_contradiction(artifact_worker_tree,
                                                                                       served, held_claims):
    revision, sha = await contradicting("map-code", held_claims[:1], held_claims[0])
    recorded = json.loads(await server.claim_record(subject="src/server.py", claim="claim_record takes a level",
                                                    verdict="confirmed", level="V2", contract_revision=revision,
                                                    result_sha256=sha))
    assert recorded["status"] == "recorded", recorded

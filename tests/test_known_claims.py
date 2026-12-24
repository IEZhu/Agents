"""known_claims: the parent's supported claims pinned into a worker package as one facts artifact (#998)."""
import asyncio
import json
import time

import pytest
from pydantic import ValidationError

import src.server as server
from src.artifacts.service import ArtifactService
from src.claims.store import ClaimStore
from src.workmap import binding
from src.schemas.subagent import PreparationRequest
from src.workmap.known_claims import CONTEXT_RULE, FACTS_NAME, FACTS_PURPOSE, MAX_CONTEXT_LINES, MAX_KNOWN_CLAIMS
from tests.test_subagent import request, worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_artifacts import artifact_worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_exchange import call
from tests.test_workmap_binding import TASK, node_of, served, settle_map_code  # noqa: F401  (fixture)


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


# A store that gives no answer about a manifest: it cannot be resolved, or it is reached and fails with
# anything but its own artifact_unavailable. Each case is the store call that fails, what that call
# raises and the (code, message) the preparation answers: the store's own, or the one binding gives a
# failure that has none.
UNRESOLVED = binding.ArtifactError("artifact_unavailable", "Artifact storage is unavailable.")
BUSY = binding.ArtifactError("store_busy", "The artifact store is busy; retry the request.")
COULD_NOT_VERIFY = ("artifact_unavailable", "The artifact store could not verify the manifest.")
NO_ANSWER = [pytest.param("resolve_service", UNRESOLVED, (UNRESOLVED.code, UNRESOLVED.message), id="unresolved"),
             pytest.param("resolve_service", OSError("down"), COULD_NOT_VERIFY, id="unresolved-os-error"),
             pytest.param("verify_snapshot", BUSY, (BUSY.code, BUSY.message), id="busy"),
             pytest.param("verify_snapshot", OSError("down"), COULD_NOT_VERIFY, id="os-error")]


def fail_once(monkeypatch, where, failure):
    """Make the artifact store's next ``where`` call raise ``failure``; the calls after it work again,
    so a preparation that went on to pin after it would pin a new manifest."""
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

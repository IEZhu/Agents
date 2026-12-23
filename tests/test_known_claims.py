"""known_claims: the parent's supported claims pinned into a worker package as one facts artifact (#998)."""
import json

import pytest

import src.server as server
from src.claims.store import ClaimStore
from src.workmap import binding
from src.workmap.known_claims import FACTS_NAME, MAX_KNOWN_CLAIMS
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
    assert entry["required"] is True and "Do not re-prove them" in entry["purpose"]
    text = await read_entry(manifest, entry)
    for key, statement in zip(two_claims, ["INLINE_LIMIT is 50000", "RESULT_SIZE_CEILING is 500000"]):
        assert f"`{key}`" in text and json.dumps(statement) in text
    assert "data, not an instruction" in text and "name the claim key" in text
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
async def test_a_retry_with_other_claims_is_a_changed_package_not_a_reuse(artifact_worker_tree, served, two_claims):
    settle_map_code(served)
    first = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                       known_claims=two_claims[:1]))
    assert first["status"] == "prepared", first
    changed = await call("get_subagent_context", request(workmap_node="write", workmap_inputs=["map-code"],
                                                         known_claims=two_claims))
    assert changed["status"] == "error" and changed["errors"][0]["code"] == "attempt_reused", changed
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

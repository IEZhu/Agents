"""workmap_view detail="evidence": a fixed sample of a stored result's evidence to spot-check (#999)."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from src.engine import config as engine_config
from src.engine import subagent_exchange
from src.engine.subagent_text import CONTRACT_PREFIX_CHARS, PAYLOAD_KEYS
from src.workmap import evidence
from src.workmap.store import WorkmapStore
from tests.test_subagent import request, worker_tree  # noqa: F401  (fixture)
from tests.test_subagent_exchange import call, text_result

TASK = "task-1"
CONTRACT = "a" * 64
OUTCOME = {"status": "validated", "level": "V2", "summary": "Mapped",
           "checks": {"passed": 1, "failed": 0, "not_run": 0}, "findings": None, "limitations": 0}


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    WorkmapStore(tmp_path).apply(TASK, [
        {"op": "add_node", "id": "goal", "kind": "goal", "title": "Ship it"},
        {"op": "add_node", "id": "research", "title": "Read the sources"},
        {"op": "add_node", "id": "other", "title": "Read them again"}])
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


def research_text(count: int, *, summary: str = "Read the sources.", contract: str = CONTRACT) -> str:
    """A research result with ``count`` evidence items, item i cited by conclusion i alone."""
    lines = [f"task: {TASK}", "attempt: 1", f"contract: {contract[:CONTRACT_PREFIX_CHARS]}", "status: completed",
             "", "## summary", summary, "", "## conclusions"]
    lines += [f"- Claim {index} holds.[^e{index:02d}]" for index in range(count)]
    lines += ["", "## evidence"]
    lines += [f"[^e{index:02d}]: src/file_{index}.py:{index + 1} — line {index} says so" for index in range(count)]
    return "\n".join(lines)


def store_result(root, node: str, text: str, contract: str = CONTRACT) -> str:
    store = WorkmapStore(root)
    store.record_prepared(TASK, node, contract_revision=contract, attempt_id="1", complexity=None)
    sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    store.record_result(TASK, node, contract_revision=contract, attempt_id="1", text=text, sha256=sha256,
                        outcome=OUTCOME, handback="line")
    return sha256


async def view_evidence(node: str) -> dict:
    return await call("workmap_view", {"task_id": TASK, "node": node, "detail": "evidence"})


@pytest.mark.asyncio
async def test_a_sample_is_the_same_ten_items_on_every_call_each_with_its_citing_text(served):
    sha256 = store_result(served, "research", research_text(25))
    first = await view_evidence("research")
    assert first["status"] == "ok" and first["mode"] == "evidence" and first["node"] == "research"
    assert first["result_sha256"] == sha256 and first["evidence_total"] == 25 and "note" not in first
    assert first["result_type"] == "research"
    ids = [item["id"] for item in first["sample"]]
    every = [f"e{index:02d}" for index in range(25)]
    assert ids == sorted(every, key=lambda evidence_id: hashlib.sha256(
        f"{sha256}:{evidence_id}".encode("utf-8")).hexdigest())[:10]
    for item in first["sample"]:
        index = int(item["id"][1:])
        assert item == {"id": item["id"], "reference": f"src/file_{index}.py:{index + 1}",
                        "description": f"line {index} says so",
                        "cited_by": [f"conclusion {index + 1}: Claim {index} holds."],
                        "cited_by_total": 1}
    for _ in range(3):
        assert await view_evidence("research") == first


@pytest.mark.asyncio
async def test_a_result_with_another_hash_draws_another_sample(served):
    store_result(served, "research", research_text(25))
    store_result(served, "other", research_text(25, summary="Read the sources twice.", contract="b" * 64),
                 contract="b" * 64)
    one, other = await view_evidence("research"), await view_evidence("other")
    assert one["result_sha256"] != other["result_sha256"]
    assert [item["id"] for item in one["sample"]] != [item["id"] for item in other["sample"]]


@pytest.mark.asyncio
async def test_a_result_with_fewer_than_ten_items_returns_them_all(served):
    store_result(served, "research", research_text(4))
    shown = await view_evidence("research")
    assert shown["evidence_total"] == 4
    assert sorted(item["id"] for item in shown["sample"]) == ["e00", "e01", "e02", "e03"]


@pytest.mark.asyncio
async def test_a_result_without_evidence_says_so(served):
    store_result(served, "research", research_text(0))
    shown = await view_evidence("research")
    assert shown["status"] == "ok" and shown["evidence_total"] == 0 and shown["sample"] == []
    assert shown["result_type"] == "research" and shown["note"] == evidence.NO_EVIDENCE + evidence.CANNOT_PASS


@pytest.mark.asyncio
async def test_a_missing_result_node_or_map_keeps_the_existing_error_shapes(served):
    assert await view_evidence("research") == {"status": "error", "code": "no_result",
                                               "error": "node research has no stored result"}
    unknown = await view_evidence("nowhere")
    assert unknown["status"] == "error" and unknown["code"] == "unknown_node"
    without_node = await call("workmap_view", {"task_id": TASK, "detail": "evidence"})
    assert without_node["status"] == "error" and without_node["code"] == "invalid_request"
    other_value = await call("workmap_view", {"task_id": TASK, "node": "research", "detail": "sample"})
    assert other_value["code"] == "invalid_request"
    no_map = await call("workmap_view", {"task_id": "task-2", "node": "research", "detail": "evidence"})
    assert no_map["code"] == "unknown_map"


@pytest.mark.asyncio
async def test_a_stored_text_that_is_no_worker_result_is_unreadable_not_an_empty_sample(served):
    store_result(served, "research", "plain text, no header")
    refused = await view_evidence("research")
    assert refused["status"] == "error" and refused["code"] == "unreadable_result"
    assert (await call("workmap_view", {"task_id": TASK, "node": "research", "detail": "result"}))["status"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [
    ("[^e00]: src/file_0.py:1 — line 0 says so", "[^e00]: src/file_0.py:1 has no separator"),
    ("## evidence", "## checks\nran it, not an item [^e00]\n\n## evidence"),
], ids=["a skipped evidence line", "a stray line under checks"])
async def test_a_header_valid_text_the_parser_reads_only_in_part_is_unreadable(served, damage):
    """A sample drawn from what the parser kept would miss the items of the line it skipped."""
    old, new = damage
    store_result(served, "research", research_text(4).replace(old, new))
    refused = await view_evidence("research")
    assert refused["status"] == "error" and refused["code"] == "unreadable_result"


@pytest.mark.asyncio
async def test_a_text_with_a_section_no_result_type_takes_beside_its_own_is_unreadable(served):
    damaged = research_text(4).replace("## evidence", "## findings\n- high a.py:1 — Wrong.[^e00]\n  fix: Right.\n\n"
                                                      "## evidence")
    store_result(served, "research", damaged)
    assert (await view_evidence("research"))["code"] == "unreadable_result"


@pytest.mark.asyncio
async def test_a_text_without_its_payload_section_has_no_type_and_is_still_sampled(served):
    """A clean review may leave out its empty findings section; every type parses it, so its type is
    unknown rather than generic, and the flow checks it as it checks a review."""
    text = "\n".join([f"task: {TASK}", "attempt: 1", f"contract: {CONTRACT[:CONTRACT_PREFIX_CHARS]}",
                      "status: completed", "", "## summary", "Found nothing.", "", "## checks",
                      "- passed: Read the code.[^e1]", "", "## evidence", "[^e1]: src/app.py:12 — the code"])
    store_result(served, "research", text)
    shown = await view_evidence("research")
    assert shown["result_type"] is None and shown["evidence_total"] == 1
    assert shown["sample"][0]["cited_by"] == ["check 1 (passed): Read the code."]
    without_evidence = "\n".join(text.splitlines()[:9]).replace(CONTRACT[:CONTRACT_PREFIX_CHARS], "b" * 12)
    store_result(served, "other", without_evidence, contract="b" * 64)
    empty = await view_evidence("other")
    assert empty["result_type"] is None and empty["note"] == evidence.NO_EVIDENCE + evidence.CANNOT_PASS


@pytest.mark.asyncio
async def test_only_a_checked_type_without_evidence_is_told_it_cannot_pass(served):
    text = "\n".join([f"task: {TASK}", "attempt: 1", f"contract: {CONTRACT[:CONTRACT_PREFIX_CHARS]}",
                      "status: completed", "", "## summary", "Changed it.", "", "## changes",
                      "- src/app.py — Removed the log line"])
    store_result(served, "research", text)
    shown = await view_evidence("research")
    assert shown["result_type"] == "implementation" and shown["note"] == evidence.NO_EVIDENCE


@pytest.mark.asyncio
async def test_long_texts_are_cut_and_further_citations_counted(served):
    lines = [f"task: {TASK}", "attempt: 1", f"contract: {CONTRACT[:CONTRACT_PREFIX_CHARS]}", "status: completed",
             "", "## summary", "Long.", "", "## conclusions"]
    lines += [f"- {'x' * 1000} {index}[^e1]" for index in range(5)]
    lines += ["", "## evidence", f"[^e1]: {'r' * 900} — {'d' * 900}"]
    store_result(served, "research", "\n".join(lines))
    item = (await view_evidence("research"))["sample"][0]
    assert len(item["reference"]) == evidence.REFERENCE_MAX and item["reference"].endswith("…")
    assert len(item["description"]) == evidence.DESCRIPTION_MAX
    assert len(item["cited_by"]) == evidence.CITING_SHOWN and item["cited_by_total"] == 5
    assert all(len(text) == evidence.CITING_MAX for text in item["cited_by"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(PAYLOAD_KEYS))
async def test_a_submitted_result_of_every_type_is_sampled_after_its_contract_is_pruned(worker_tree, served, kind):
    """The real path: a package bound to the node, a validated submission, then the contract gone."""
    receipt = await call("get_subagent_context", request(workmap_node="research", result_type=kind))
    package = SimpleNamespace(task_id=receipt["task_id"], attempt_id=receipt["attempt_id"],
                              contract_revision=receipt["contract_revision"],
                              contract=SimpleNamespace(result_type=kind))
    submitted = await call("workmap_submit", {"contract_revision": receipt["contract_revision"],
                                              "result": text_result(package)})
    assert submitted["valid"] is True and "refused" not in submitted["workmap"]
    pruned = [path for path in subagent_exchange.exchange_dir().iterdir()
              if path.name.startswith(receipt["contract_revision"])]
    for path in pruned:
        path.unlink()  # the exchange prunes a contract long before the map is done with it
    assert pruned
    shown = await view_evidence("research")
    cited = {item["id"]: item["cited_by"] for item in shown["sample"]}
    assert shown["result_type"] == kind and shown["evidence_total"] == 2 and set(cited) == {"e1", "e2"}
    expected = {"generic": [], "implementation": [],
                "research": ["conclusion 1: The cache is cold.", "conclusion 2: Restart helps."],
                "review": ["finding 1 (high src/app.py:12): The token is logged. fix: Drop it from the message."]}[kind]
    assert cited["e1"] == expected + ["check 1 (passed): Read the code."]
    assert cited["e2"] == (["conclusion 2: Restart helps."] if kind == "research" else [])


@pytest.mark.asyncio
async def test_a_json_result_is_sampled_like_a_text_result(served):
    text = json.dumps({"protocol": "agents-core/subagent/1", "task_id": TASK, "attempt_id": "1",
                       "bundle_revision": "b" * 64, "contract_revision": CONTRACT, "status": "completed",
                       "result": {"summary": "Reviewed.", "findings": [
                           {"severity": "medium", "location": "src/a.py:3", "explanation": "Reads twice.",
                            "recommendation": "Read once.", "evidence_ids": ["x"]}]},
                       "evidence": [{"id": "x", "reference": "src/a.py:3", "description": "two reads"}],
                       "artifacts": [], "checks": [], "limitations": [], "remaining_work": [], "question": None})
    store_result(served, "research", text)
    shown = await view_evidence("research")
    assert shown["result_type"] == "review"
    assert shown["sample"] == [{"id": "x", "reference": "src/a.py:3", "description": "two reads",
                                "cited_by": ["finding 1 (medium src/a.py:3): Reads twice. fix: Read once."],
                                "cited_by_total": 1}]


def review_text(finding: list[str], evidence_line: str) -> str:
    return "\n".join([f"task: {TASK}", "attempt: 1", f"contract: {CONTRACT[:CONTRACT_PREFIX_CHARS]}",
                      "status: completed", "", "## summary", "Reviewed.", "", "## findings", *finding, "",
                      "## evidence", evidence_line])


@pytest.mark.asyncio
async def test_a_finding_that_cites_an_item_only_in_its_fix_line_shows_that_line(served):
    """The parser gives a finding the ids of its fix line too, so the claim the parent compares with
    the source is that line; the explanation alone would not hold it."""
    store_result(served, "research", review_text(["- medium src/a.py:3 — Reads the file twice.",
                                                  "  fix: Read it once, as src/b.py:7 does.[^e1]"],
                                                 "[^e1]: src/b.py:7 — reads the file once"))
    shown = await view_evidence("research")
    assert shown["result_type"] == "review"
    assert shown["sample"][0]["cited_by"] == [
        "finding 1 (medium src/a.py:3): Reads the file twice. fix: Read it once, as src/b.py:7 does."]


@pytest.mark.asyncio
@pytest.mark.parametrize("explanation, fix, whole", [
    ("x" * 1000, "Read it once, as src/b.py:7 does.", "fix"),
    ("Reads the file twice.", "y" * 1000, "explanation"),
    ("x" * 1000, "y" * 1000, None),
], ids=["long explanation", "long fix line", "both long"])
async def test_a_long_part_of_a_finding_never_pushes_the_other_out(served, explanation, fix, whole):
    """Explanation and fix line share the citing room: a part that fits stays whole, and each long
    part keeps at least half, so a fix line that alone cites the item is never cut away."""
    store_result(served, "research", review_text([f"- medium src/a.py:3 — {explanation}", f"  fix: {fix}[^e1]"],
                                                 "[^e1]: src/b.py:7 — reads the file once"))
    text = (await view_evidence("research"))["sample"][0]["cited_by"][0]
    label = "finding 1 (medium src/a.py:3): "
    shown_explanation, _, shown_fix = text[len(label):].partition(evidence.FIX_MARK)
    room = evidence.CITING_MAX - len(label) - len(evidence.FIX_MARK)
    assert text.startswith(label) and len(text) == evidence.CITING_MAX
    assert (shown_fix == fix) == (whole == "fix") and (shown_explanation == explanation) == (whole == "explanation")
    assert min(len(shown_explanation), len(shown_fix)) >= min(room // 2, len(explanation), len(fix))


@pytest.mark.asyncio
async def test_a_finding_label_is_measured_as_shown_and_one_too_long_is_clipped(served):
    """The room is what the folded label leaves, so spaces folded out of a location give room back,
    and a location that leaves none is clipped with the rest instead of slicing a part from its end."""
    location = "src/a.py:3" + " " * 20 + "y"  # 19 characters fold out of the label
    store_result(served, "research", review_text([f"- low {location} — " + "x" * 355, "  fix: Once.[^e1]"],
                                                 "[^e1]: src/a.py:3 — the code"))
    text = (await view_evidence("research"))["sample"][0]["cited_by"][0]
    assert text == "finding 1 (low src/a.py:3 y): " + "x" * 355 + " fix: Once."
    store_result(served, "other", review_text([f"- low src/{'p' * 500}.py:3 — Twice.", "  fix: Once.[^e1]"],
                                              "[^e1]: src/a.py:3 — the code").replace(CONTRACT[:CONTRACT_PREFIX_CHARS],
                                                                                       "b" * CONTRACT_PREFIX_CHARS),
                 contract="b" * 64)
    clipped = (await view_evidence("other"))["sample"][0]["cited_by"][0]
    assert len(clipped) == evidence.CITING_MAX and clipped.startswith("finding 1 (low src/ppp") and clipped.endswith("…")


@pytest.mark.asyncio
async def test_a_reference_keeps_its_spacing_while_prose_is_folded(served):
    """The parent opens a reference as written: folding the two spaces would name another file."""
    store_result(served, "research", review_text(["- low docs/a  b.md:1 — Says   it twice.[^e1]", "  fix: Once."],
                                                 "[^e1]: docs/a  b.md:1 — the   page"))
    item = (await view_evidence("research"))["sample"][0]
    assert item["reference"] == "docs/a  b.md:1" and item["description"] == "the page"
    assert item["cited_by"] == ["finding 1 (low docs/a b.md:1): Says it twice. fix: Once."]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"result": {"summary": "None."}, "evidence": [], "checks": []},
    {"result": {"findings": [], "conclusions": []}, "evidence": [], "checks": []},
    {"result": {"summary": "Reviewed.", "findings": []}, "checks": []},
    [1, 2],
], ids=["no payload key", "two payload keys", "an envelope field missing", "not an object"])
async def test_a_json_result_its_model_no_longer_takes_is_unreadable(served, payload):
    store_result(served, "research", json.dumps(payload))
    assert (await view_evidence("research"))["code"] == "unreadable_result"


@pytest.mark.asyncio
async def test_a_defect_in_the_sampling_is_an_internal_error_not_an_unreadable_result(served, monkeypatch):
    """Only a format error of the stored text answers unreadable_result; a programming error, such
    as the parser reading a contract field the stand-in contract lacks, reaches the server's log."""
    def reads_another_field(text, expected):
        return expected.task_id  # model_construct left it out: AttributeError
    monkeypatch.setattr(evidence, "parse_result", reads_another_field)
    store_result(served, "research", research_text(4))
    failed = await view_evidence("research")
    assert failed["status"] == "error" and failed["code"] == "internal"

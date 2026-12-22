"""prompt_ab: arm parsing, resumable answering with reuse, aggregation, reports."""
from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from evals.scripts import _prompt_builder as builder
from evals.scripts import local_ab as la
from evals.scripts import prompt_ab as pab


def test_parse_arm_reads_label_revision_and_flags():
    arm = pab.parse_arm("gate=HEAD:IMPLANT_NEED_GATE=intent,IMPLANT_GATING=zscore")
    assert (arm.label, arm.rev, arm.implants) == ("gate", "HEAD", "production")
    assert arm.env == {"IMPLANT_NEED_GATE": "intent", "IMPLANT_GATING": "zscore"}
    assert pab.parse_arm("old=3a4fc5f").env == {}
    for bad in ("3a4fc5f", "=HEAD", "x=", "x=HEAD:FLAG"):
        with pytest.raises(ValueError):
            pab.parse_arm(bad)


def test_implant_arms_bracket_the_implants_with_two_noise_floors():
    arms = pab.implant_arms("HEAD", ["CoV", "StepBack"])
    assert [(a.label, a.implants, a.reverse) for a in arms] == [
        ("none", "none", False), ("none_repeat", "none", False), ("CoV", "CoV", False),
        ("StepBack", "StepBack", False), ("production", "production", False),
        ("none_reversed", "none", True)]


def test_reversed_arm_is_answered_last_and_backwards(tmp_path):
    cases = [{"id": f"c{i}", "query": f"q{i}"} for i in range(3)]
    arms = [pab.Arm("none", "H", implants="none"), pab.Arm("none_reversed", "H", implants="none", reverse=True)]
    prompts = {a.label: {c["id"]: {"system_prompt": "base"} for c in cases} for a in arms}
    order: list[str] = []

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        order.append(query)
        return "a", {}, 0

    provider = SimpleNamespace(name="local", complete=complete)
    asyncio.run(pab.answer_all(cases, arms, prompts, provider, None, "m", 1, tmp_path / "a.jsonl"))
    assert order == ["q0", "q1", "q2", "q2", "q1", "q0"]


def _manifest(**over):
    base = {"mode": "implants", "provider": "local", "model": "gemma", "judge_model": "qwen", "temperature": "0",
            "samples": 1, "dataset_sha256": "d", "agents_sha256": "a",
            "arms": [{"label": "none", "rev": "HEAD", "env": {}, "implants": "none", "reverse": False, "sha": "s1"}]}
    return {**base, **over}


def test_manifest_refuses_other_settings_but_accepts_added_arms(tmp_path):
    path = tmp_path / "manifest.json"
    pab.check_manifest(path, _manifest())
    with pytest.raises(SystemExit, match="model"):
        pab.check_manifest(path, _manifest(model="qwen3.8"))
    moved = _manifest()
    moved["arms"][0]["sha"] = "s2"
    with pytest.raises(SystemExit, match="arm 'none' changed"):
        pab.check_manifest(path, moved)
    added = _manifest()
    added["arms"].append({"label": "none_reversed", "rev": "HEAD", "env": {}, "implants": "none", "reverse": True, "sha": "s1"})
    pab.check_manifest(path, added)
    assert [a["label"] for a in pab.read_json(path)["arms"]] == ["none", "none_reversed"]
    # A run from before --max-tokens used the default budget, and resumes only with it.
    pab.check_manifest(path, {**added, "max_tokens": pab.MAX_TOKENS})
    with pytest.raises(SystemExit, match="max_tokens"):
        pab.check_manifest(path, {**added, "max_tokens": 1400})
    # A manifest without the embedding model defers to the prompt files (build_prompts);
    # once recorded, a different model is refused.
    pab.check_manifest(path, {**added, "embedding_model": pab.DEFAULT_EMBEDDING_MODEL})
    with pytest.raises(SystemExit, match="embedding_model"):
        pab.check_manifest(path, {**added, "embedding_model": "sentence-transformers/all-MiniLM-L6-v2"})


def test_manifest_pins_request_settings_and_refuses_runs_that_never_recorded_them(tmp_path):
    path = tmp_path / "manifest.json"
    settings = {"reasoning": "low", "seed": "none", "grader_temperature": "0"}
    pab.check_manifest(path, _manifest())
    # Settings of a run recorded before they were pinned cannot be established.
    with pytest.raises(SystemExit, match="fully recorded"):
        pab.check_manifest(path, {**_manifest(), "request_settings": settings})
    fresh = tmp_path / "fresh" / "manifest.json"
    fresh.parent.mkdir()
    pab.check_manifest(fresh, {**_manifest(), "request_settings": settings})
    with pytest.raises(SystemExit, match="request_settings"):
        pab.check_manifest(fresh, {**_manifest(), "request_settings": {**settings, "grader_temperature": "default"}})


def test_cached_prompts_built_with_another_embedding_model_are_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "intfloat/multilingual-e5-large")
    out = tmp_path / "prompts_none.json"
    arm = pab.Arm("none", "HEAD", implants="none")
    for recorded in ("sentence-transformers/all-MiniLM-L6-v2", None):
        pab.write_json_atomic(out, {"embedding_model": recorded, "prompts": {}})
        with pytest.raises(SystemExit, match="embedding model"):
            asyncio.run(pab.build_prompts(tmp_path, tmp_path, tmp_path, out, arm))
    pab.write_json_atomic(out, {"embedding_model": "intfloat/multilingual-e5-large", "prompts": {"c1": {}}})
    assert asyncio.run(pab.build_prompts(tmp_path, tmp_path, tmp_path, out, arm)) == {"c1": {}}


def test_manifest_refuses_reordered_arms_but_accepts_arms_added_in_between(tmp_path):
    path = tmp_path / "manifest.json"

    def arm(label):
        return {"label": label, "rev": "HEAD", "env": {}, "implants": "production", "reverse": False, "sha": "s1"}

    base = {"mode": "revisions", "provider": "local", "model": "m", "judge_model": "j", "temperature": "0",
            "samples": 1, "dataset_sha256": "d", "agents_sha256": None}
    pab.check_manifest(path, {**base, "arms": [arm("old"), arm("new")]})
    # Reports compare every arm with the first: swapping them would change the baseline.
    with pytest.raises(SystemExit, match="reordered"):
        pab.check_manifest(path, {**base, "arms": [arm("new"), arm("old")]})
    pab.check_manifest(path, {**base, "arms": [arm("old"), arm("gate"), arm("new")]})
    # The requested order is stored, so the same command resumes.
    assert [a["label"] for a in pab.read_json(path)["arms"]] == ["old", "gate", "new"]
    pab.check_manifest(path, {**base, "arms": [arm("old"), arm("gate"), arm("new")]})
    # Dropping an arm already run could change the baseline silently.
    with pytest.raises(SystemExit, match="removed or reordered"):
        pab.check_manifest(path, {**base, "arms": [arm("gate"), arm("new")]})
    # A new arm put in front of the first one would silently become the baseline.
    with pytest.raises(SystemExit, match="baseline"):
        pab.check_manifest(path, {**base, "arms": [arm("fresh"), arm("old"), arm("gate"), arm("new")]})


def test_manifest_pins_the_builder_config(tmp_path):
    path = tmp_path / "manifest.json"
    pab.check_manifest(path, {**_manifest(), "builder_config": {"RULES_ENABLED": "0"}})
    with pytest.raises(SystemExit, match="builder_config"):
        pab.check_manifest(path, {**_manifest(), "builder_config": {}})
    legacy = tmp_path / "legacy" / "manifest.json"
    legacy.parent.mkdir()
    pab.check_manifest(legacy, _manifest())
    with pytest.raises(SystemExit, match="fully recorded"):
        pab.check_manifest(legacy, {**_manifest(), "builder_config": {}})


def test_manifest_pins_the_harness_code(tmp_path, monkeypatch):
    assert all(path.is_file() for path in pab.HARNESS_FILES)
    code = tmp_path / "harness.py"
    code.write_text("x = 1\n")
    monkeypatch.setattr(pab, "HARNESS_FILES", (code,))
    path = tmp_path / "manifest.json"
    pab.check_manifest(path, {**_manifest(), "harness_sha256": pab.harness_sha256()})
    pab.check_manifest(path, {**_manifest(), "harness_sha256": pab.harness_sha256()})
    # Edited generation or grading code must not add records to the old ones.
    code.write_text("x = 2\n")
    with pytest.raises(SystemExit, match="harness_sha256"):
        pab.check_manifest(path, {**_manifest(), "harness_sha256": pab.harness_sha256()})
    legacy = tmp_path / "legacy" / "manifest.json"
    legacy.parent.mkdir()
    pab.check_manifest(legacy, _manifest())
    with pytest.raises(SystemExit, match="fully recorded"):
        pab.check_manifest(legacy, {**_manifest(), "harness_sha256": pab.harness_sha256()})


def test_builder_config_records_prompt_settings_the_revision_reads(monkeypatch):
    monkeypatch.setenv("RULES_ENABLED", "0")
    monkeypatch.setenv("IMPLANT_NEED_GATE", "intent")
    monkeypatch.setenv("EMBEDDING_MODEL", "m")
    monkeypatch.setenv("AGENTS_AUTO_UPDATE", "1")
    monkeypatch.setenv("AGENTS_MODEL_PATH", "/models/e5")
    monkeypatch.setenv("AGENTS_MODEL_ARTIFACT", "e5-large-onnx")
    config = pab.builder_config()
    assert config["RULES_ENABLED"] == "0" and config["IMPLANT_NEED_GATE"] == "intent"
    # The embedding artifact is read outside config.py but changes retrieval too.
    assert config["AGENTS_MODEL_PATH"] == "/models/e5" and config["AGENTS_MODEL_ARTIFACT"] == "e5-large-onnx"
    assert "EMBEDDING_MODEL" not in config and "AGENTS_AUTO_UPDATE" not in config


@pytest.mark.parametrize("argv", [
    ["revisions", "--arm", "a=HEAD", "--arm", "a=HEAD~1"],
    ["implants", "--implants", "CoV,CoV"],
    ["implants", "--implants", "none"],
    ["implants", "--implants", "production"],
])
def test_arm_labels_must_be_unique(argv):
    with pytest.raises(SystemExit):
        pab.parse_args([*argv, "--out-dir", "x"])


def test_samples_must_be_positive():
    with pytest.raises(SystemExit):
        pab.parse_args(["implants", "--out-dir", "x", "--samples", "0"])


def test_unreadable_state_files_are_refused_not_rebuilt(tmp_path):
    assert pab.read_json(tmp_path / "absent.json") is None
    broken = tmp_path / "manifest.json"
    broken.write_text("{\"mode\": ")
    with pytest.raises(SystemExit, match="not valid JSON"):
        pab.read_json(broken)
    with pytest.raises(SystemExit, match="not valid JSON"):
        pab.check_manifest(broken, {"mode": "implants", "arms": []})
    assert broken.read_text() == "{\"mode\": "
    for not_an_object in ("[]", "\"manifest\"", "3", "null"):
        broken.write_text(not_an_object)
        with pytest.raises(SystemExit, match="not a JSON object"):
            pab.check_manifest(broken, {"mode": "implants", "arms": []})
        with pytest.raises(SystemExit, match="not a JSON object"):
            pab.agents_pin(tmp_path, None)
    orphan = tmp_path / "orphan"
    for record in ("answers.jsonl", "grades.jsonl", "prompts_none.json"):
        orphan.mkdir(exist_ok=True)
        (orphan / record).write_text("")
        with pytest.raises(SystemExit, match="no manifest"):
            pab.check_manifest(orphan / "manifest.json", {"mode": "implants", "arms": []})
        (orphan / record).unlink()
    pab.check_manifest(orphan / "manifest.json", {"mode": "implants", "arms": []})
    pab.write_json_atomic(broken, {"ok": 1})
    assert pab.read_json(broken) == {"ok": 1} and not (tmp_path / "manifest.json.tmp").exists()


def test_mcnemar_counts_both_directions():
    base = {"a": True, "b": True, "c": False, "d": False}
    other = {"a": False, "b": True, "c": True, "d": False}
    assert pab.mcnemar(base, other, "abcd") == {"fixed": 1, "broken": 1, "p_exact": 1.0}
    assert pab.mcnemar(base, base, "abcd") == {"fixed": 0, "broken": 0, "p_exact": 1.0}
    assert pab.mcnemar({i: True for i in "abcdef"}, {}, "abcdef")["p_exact"] == round(2 / 64, 4)


def _provider(calls):
    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        calls.append(system_prompt)
        return f"answer to {query} under {system_prompt}", {}, 0
    return SimpleNamespace(name="local", complete=complete)


def test_answers_reuse_identical_prompts_but_regenerate_the_noise_floor(tmp_path):
    cases = [{"id": "c1", "query": "q1"}, {"id": "c2", "query": "q2"}]
    arms = [pab.Arm("none", "H", implants="none"), pab.Arm("none_repeat", "H", implants="none"),
            pab.Arm("CoV", "H", implants="CoV"), pab.Arm("production", "H")]
    prompts = {"none": {"c1": {"system_prompt": "base"}, "c2": {"system_prompt": "base"}},
               "none_repeat": {"c1": {"system_prompt": "base"}, "c2": {"system_prompt": "base"}},
               "CoV": {"c1": {"system_prompt": "base+cov"}, "c2": {"system_prompt": "base+cov"}},
               "production": {"c1": {"system_prompt": "base+cov"}, "c2": {"system_prompt": "base+prod"}}}
    calls: list[str] = []
    path = tmp_path / "answers.jsonl"
    asyncio.run(pab.answer_all(cases, arms, prompts, _provider(calls), None, "m", 1, path))
    # none and none_repeat both generate; production c1 reuses CoV's identical prompt.
    assert calls == ["base", "base", "base", "base", "base+cov", "base+cov", "base+prod"]
    records = pab.read_jsonl(path)
    assert [r["reused_from"] for r in records if r["arm"] == "production"] == ["CoV", None]
    # A rerun resumes: nothing is answered twice.
    calls.clear()
    asyncio.run(pab.answer_all(cases, arms, prompts, _provider(calls), None, "m", 1, path))
    assert calls == [] and len(pab.read_jsonl(path)) == 8


def test_answers_seed_each_sample_by_its_persisted_identity(tmp_path):
    cases = [{"id": "c1", "query": "q1"}]
    arms = [pab.Arm("none", "H", implants="none")]
    prompts = {"none": {"c1": {"system_prompt": "base"}}}
    keys: list[str] = []

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        keys.append(seed_key)
        return "a", {}, 0

    path = tmp_path / "answers.jsonl"
    pab.append_jsonl(path, {"arm": "none", "id": "c1", "sample": 0, "answer": "a", "reused_from": None})
    provider = SimpleNamespace(name="local", complete=complete)
    asyncio.run(pab.answer_all(cases, arms, prompts, provider, None, "m", 3, path))
    # Sample 0 was already done; the resumed samples keep their own identities.
    assert keys == ["none:c1:1", "none:c1:2"]


def test_a_resumed_invalid_answer_is_asked_with_the_seed_of_its_next_attempt(tmp_path, monkeypatch):
    """A fresh process restarts the provider's attempt counter. A sampled local answer recorded invalid
    is asked again with the seed of the attempt after those the answers file records, not the seed of
    attempt zero again, which a backend that repeats its output for a seed would answer the same way.
    A sample that never ran keeps attempt zero."""
    from evals.runners import _providers as prov

    monkeypatch.setenv("LOCAL_LLM_TEMPERATURE", "0.7")
    cases = [{"id": "c1", "query": "q1"}]
    arms = [pab.Arm("none", "H", implants="none")]
    prompts = {"none": {"c1": {"system_prompt": "base"}}}
    seeds: list[int] = []
    replies = ["", "", "an answer"]  # empty twice, so invalid twice; then an answer

    async def create(**request):
        seeds.append(request["seed"])
        choice = SimpleNamespace(message=SimpleNamespace(content=replies[len(seeds) - 1]), finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=None, model=request["model"])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    path = tmp_path / "answers.jsonl"
    for _ in replies:  # three runs, each a fresh process with a new attempt counter
        monkeypatch.setattr(prov, "_seed_attempts", prov.collections.Counter())
        asyncio.run(pab.answer_all(cases, arms, prompts, prov.get_provider("local"), client, "m", 1, path))
    monkeypatch.setattr(prov, "_seed_attempts", prov.collections.Counter())
    zero = prov._sample_seed(7, "none:c1:0")  # the seed of attempt zero, LOCAL_LLM_SEED's default 7
    assert seeds == [zero, zero + 1, zero + 2], seeds
    assert [r["status"] for r in pab.read_jsonl(path)] == ["invalid", "invalid", "valid"]


def test_grades_resume_and_a_case_fails_if_any_sample_fails(tmp_path, monkeypatch):
    cases = [{"id": "c1", "category": "fabrication-recall", "query": "q", "reference": "r", "rubric": "r",
              "checks": {"must_not_contain": []}}]
    answers = tmp_path / "answers.jsonl"
    for i, text in enumerate(["good", "bad"]):
        pab.append_jsonl(answers, {"arm": "none", "id": "c1", "sample": i, "answer": text})
    graded = []

    async def fake_grade(provider, client, judge, case, answer, **_):
        graded.append(answer)
        return [], ("FAIL" if answer == "bad" else "PASS"), answer

    monkeypatch.setattr(pab.cr, "grade_sample", fake_grade)
    grades = tmp_path / "grades.jsonl"
    asyncio.run(pab.grade_all(cases, answers, grades, None, None, "j"))
    asyncio.run(pab.grade_all(cases, answers, grades, None, None, "j"))
    assert graded == ["good", "bad"]
    results = pab.arm_results([pab.Arm("none", "H")], pab.read_jsonl(grades), cases=cases, samples=2,
                              answers=pab.read_jsonl(answers))
    assert results["none"].per_case == {"c1": True} and results["none"].reasons == {"c1": "bad"}


def test_implant_report_counts_changed_answers_against_none():
    cases = [{"id": "c1", "category": "fab"}, {"id": "c2", "category": "fab"}]
    arms = [pab.Arm("none", "H", implants="none"), pab.Arm("CoV", "H", implants="CoV")]
    prompts = {"none": {"c1": {"system_prompt": "p"}, "c2": {"system_prompt": "p"}},
               "CoV": {"c1": {"system_prompt": "p+12345"}, "c2": {"system_prompt": "p+12345"}}}
    answers = [{"arm": "none", "id": "c1", "sample": 0, "answer": "x"},
               {"arm": "none", "id": "c2", "sample": 0, "answer": "y"},
               {"arm": "CoV", "id": "c1", "sample": 0, "answer": "x"},
               {"arm": "CoV", "id": "c2", "sample": 0, "answer": "y (not verified)"}]
    results = {"none": pab.cr.ArmResult("none", per_case={"c1": False, "c2": True}),
               "CoV": pab.cr.ArmResult("CoV", per_case={"c1": False, "c2": False})}
    table = pab.implant_table(cases, arms, prompts, answers, results)
    row = next(line for line in table.splitlines() if line.startswith("| CoV"))
    assert "| +6 | 1/2 | 0/2 | 1 / 0 (1.0) | 1 | 0 |" in row


def test_local_ab_runs_prompt_ab_under_its_server():
    args = la.parse_args(["--", "prompt_ab", "implants", "--out-dir", "/abs/out"])
    assert la.ab_command(args)[1:] == ["-m", "evals.scripts.prompt_ab", "implants", "--out-dir", "/abs/out"]
    with pytest.raises(SystemExit):
        la.parse_args(["--", "rm", "-rf", "/"])


def _implant_retriever(metas):
    class Store:
        def get_all_metadatas(self):
            return metas

        def get(self, ids):
            chosen = [m for i in ids for m in metas if m["filename"] == i]
            return SimpleNamespace(ids=[m["filename"] for m in chosen], metadatas=chosen,
                                   documents=["index text"] * len(chosen))

    return SimpleNamespace(store=Store())


def test_builder_records_match_the_preferred_implant_fast_path():
    metas = [{"filename": "implant-chain-of-verification.mdc", "short_name": "CoV", "body": "COV BODY",
              "description": "d"},
             {"filename": "implant-step-back-prompting.mdc", "short_name": "StepBack", "body": "SB", "description": "d"}]
    retriever = _implant_retriever(metas)
    records = builder.implant_records(retriever, ["StepBack", "implant-chain-of-verification"])
    assert [(r["filename"], r["content"]) for r in records] == [
        ("implant-step-back-prompting.mdc", "SB"), ("implant-chain-of-verification.mdc", "COV BODY")]
    with pytest.raises(SystemExit, match="unknown implants"):
        builder.implant_records(retriever, ["Nope"])


@pytest.mark.parametrize("need_gate", [True, False])
def test_a_named_arm_must_load_its_implant_on_every_case(tmp_path, monkeypatch, need_gate):
    """A revision without implants_needed skips lite cases before retrieve, which the builder patches."""
    import evals.runners
    import src
    import src.engine

    retriever = _implant_retriever([
        {"filename": "implant-chain-of-verification.mdc", "short_name": "CoV", "body": "COV", "description": "d"}])
    enrichment = SimpleNamespace(get_implant_retriever=lambda: retriever)
    if need_gate:
        enrichment.implants_needed = lambda query, tier, profile=None: tier != "lite"

    async def load_and_enrich(agent, query, history):
        tier = "lite" if len(query) < 5 else "standard"
        gate = getattr(enrichment, "implants_needed", lambda query, tier: tier != "lite")
        implants = enrichment.get_implant_retriever().retrieve(query) if gate(query, tier) else []
        return "prompt", [], [i["metadata"]["short_name"] for i in implants], [], tier

    fakes = {(src, "server"): SimpleNamespace(SESSION_CACHE={}, _load_and_enrich=load_and_enrich),
             (src.engine, "enrichment"): enrichment,
             (evals.runners, "run_mcp_vs_vanilla"): SimpleNamespace(_strip_platform_instructions=lambda p: p,
                                                                    build_mcp_system_prompt=None)}
    for (parent, name), module in fakes.items():
        monkeypatch.setattr(parent, name, module, raising=False)
        monkeypatch.setitem(sys.modules, f"{parent.__name__}.{name}", module)
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text('{"id": "long", "query": "a standard question"}\n{"id": "hi", "query": "hi"}\n')
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"long": "universal_agent", "hi": "universal_agent"}))
    args = SimpleNamespace(dataset=str(dataset), agents=str(agents), implants="CoV", out=str(tmp_path / "p.json"))
    if need_gate:
        asyncio.run(builder.build(args))
        built = json.loads((tmp_path / "p.json").read_text())["prompts"]
        assert [built[i]["meta"]["implants_loaded"] for i in ("long", "hi")] == [["CoV"], ["CoV"]]
    else:
        with pytest.raises(SystemExit, match=r"case 'hi' \(tier lite\).*predates enrichment.implants_needed"):
            asyncio.run(builder.build(args))
        assert not (tmp_path / "p.json").exists()


def test_run_end_to_end_with_a_stub_builder(tmp_path, monkeypatch):
    """Orchestration only: manifest, relative paths, async builds, answers, grades, report."""
    stub = tmp_path / "stub_builder.py"
    stub.write_text(
        "import json, os, sys\n"
        "a = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
        "rows = [json.loads(l) for l in open(a['--dataset']) if l.strip()]\n"
        "extra = '' if a['--implants'] == 'none' else '+' + a['--implants']\n"
        "json.dump({'embedding_model': os.environ.get('EMBEDDING_MODEL'),"
        " 'prompts': {r['id']: {'system_prompt': 'base' + extra, 'meta': {}} for r in rows}},"
        " open(a['--out'], 'w'))\n")
    monkeypatch.setattr(pab, "BUILDER", stub)
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text("\n".join(json.dumps({"id": f"c{i}", "category": "fabrication-recall", "query": f"q{i}",
                                             "reference": "r", "rubric": "r", "checks": {"must_not_contain": []}})
                                 for i in range(2)))
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"c0": "universal_agent", "c1": "universal_agent"}))

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        return f"{query} under {system_prompt}", {}, 0

    async def grade(provider, client, judge, case, answer, **_):
        return [], ("PASS" if "+CoV" in answer else "FAIL"), "stub"

    provider = SimpleNamespace(name="local", default_model="m", default_judge_model="j", complete=complete,
                               make_async_client=lambda: None, env_key="")
    monkeypatch.setattr("evals.runners._providers.get_provider", lambda name: provider)
    monkeypatch.setattr(pab.cr, "grade_sample", grade)
    monkeypatch.setattr("evals.scripts.local_ab.unload", lambda base, model: None)
    monkeypatch.delenv("LOCAL_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("LOCAL_LLM_TEMPERATURE", "0")
    monkeypatch.chdir(tmp_path)
    args = pab.parse_args(["implants", "--out-dir", "out", "--dataset", "cases.jsonl", "--agents", "agents.json",
                           "--implants", "CoV"])
    assert asyncio.run(pab.run(args)) == 0
    summary = json.loads((tmp_path / "out/summary.json").read_text())
    assert summary["fails"]["CoV"] == [] and summary["fails"]["none"] == ["c0", "c1"]
    assert [a["label"] for a in json.loads((tmp_path / "out/manifest.json").read_text())["arms"]] == [
        "none", "none_repeat", "CoV", "production", "none_reversed"]
    assert "| CoV |" in (tmp_path / "out/report.md").read_text()


def test_bounded_caps_concurrency_and_the_first_failure_cancels_the_rest():
    running, peak, finished = 0, 0, []

    def job(i, fail=False):
        async def run():
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01 if not fail else 0)
            running -= 1
            if fail:
                raise RuntimeError("boom")
            finished.append(i)
        return run

    asyncio.run(pab.bounded([job(i) for i in range(7)], 3))
    assert peak == 3 and sorted(finished) == list(range(7))
    finished.clear()
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(pab.bounded([job(0, fail=True)] + [job(i) for i in range(1, 7)], 2))
    assert len(finished) < 6


def test_concurrent_answers_keep_twin_reuse_across_arms(tmp_path):
    cases = [{"id": f"c{i}", "query": f"q{i}"} for i in range(5)]
    arms = [pab.Arm("none", "H", implants="none"), pab.Arm("CoV", "H", implants="CoV"),
            pab.Arm("production", "H")]
    prompts = {"none": {c["id"]: {"system_prompt": "base"} for c in cases},
               "CoV": {c["id"]: {"system_prompt": "base+cov"} for c in cases},
               "production": {c["id"]: {"system_prompt": "base+cov"} for c in cases}}
    calls: list[str] = []
    path = tmp_path / "answers.jsonl"
    asyncio.run(pab.answer_all(cases, arms, prompts, _provider(calls), None, "m", 1, path, concurrency=4))
    assert sorted(calls) == ["base"] * 5 + ["base+cov"] * 5
    records = pab.read_jsonl(path)
    assert len(records) == 15
    assert {r["reused_from"] for r in records if r["arm"] == "production"} == {"CoV"}


def _run_args(tmp_path, *extra):
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text(json.dumps({"id": "c0", "category": "fabrication-recall", "query": "q", "reference": "r",
                                   "rubric": "r", "checks": {"must_not_contain": []}}))
    return pab.parse_args(["implants", "--out-dir", str(tmp_path / "out"), "--dataset", str(dataset), *extra])


@pytest.mark.parametrize("name, env, extra, message", [
    ("local", {}, ["--concurrency", "2"], "hosted providers"),
    ("local", {}, ["--samples", "2"], "LOCAL_LLM_TEMPERATURE > 0"),
    ("openrouter", {"OPENROUTER_TEMPERATURE": "0.7"}, [], "OPENROUTER_TEMPERATURE=0"),
    ("openrouter", {"OPENROUTER_API_KEY": None}, [], "needs OPENROUTER_API_KEY"),
    ("openrouter", {"OPENROUTER_PROVIDER": None}, [], "OPENROUTER_PROVIDER"),
])
def test_run_refuses_settings_that_would_spoil_the_measurement(tmp_path, monkeypatch, name, env, extra, message):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_PROVIDER", "novita/bf16")
    monkeypatch.setenv("LOCAL_LLM_TEMPERATURE", "0")
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit, match=message):
        asyncio.run(pab.run(_run_args(tmp_path, "--provider", name, *extra)))


def test_hosted_implant_runs_may_repeat_samples_and_pin_the_answer_budget(tmp_path, monkeypatch):
    """Hosted models vary at temperature 0, so repeated samples measure failure rates."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_TEMPERATURE", "default")
    stub = tmp_path / "stub_builder.py"
    stub.write_text(
        "import json, os, sys\n"
        "a = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
        "rows = [json.loads(l) for l in open(a['--dataset']) if l.strip()]\n"
        "json.dump({'embedding_model': os.environ.get('EMBEDDING_MODEL'),"
        " 'prompts': {r['id']: {'system_prompt': 'p' + a['--implants'], 'meta': {}} for r in rows}},"
        " open(a['--out'], 'w'))\n")
    monkeypatch.setattr(pab, "BUILDER", stub)
    budgets = []

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        budgets.append(max_tokens)
        return "answer", {}, 0

    async def grade(provider, client, judge, case, answer, **_):
        return [], "PASS", "stub"

    provider = SimpleNamespace(name="openrouter", default_model="m", default_judge_model="j", complete=complete,
                               make_async_client=lambda: None, env_key="OPENROUTER_API_KEY")
    monkeypatch.setenv("OPENROUTER_PROVIDER", "novita/bf16")
    monkeypatch.setattr("evals.runners._providers.get_provider", lambda name: provider)
    monkeypatch.setattr(pab.cr, "grade_sample", grade)
    checkouts = []
    real_get = pab.Worktrees.get
    monkeypatch.setattr(pab.Worktrees, "get", lambda self, rev: checkouts.append(rev) or real_get(self, rev))
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"c0": "universal_agent"}))
    args = _run_args(tmp_path, "--provider", "openrouter", "--samples", "2", "--max-tokens", "1400",
                     "--implants", "CoV", "--rev", "HEAD", "--agents", str(agents))
    assert asyncio.run(pab.run(args)) == 0
    assert set(budgets) == {1400} and len(budgets) == 5 * 2
    manifest = json.loads((tmp_path / "out/manifest.json").read_text())
    assert manifest["max_tokens"] == 1400 and manifest["samples"] == 2 and manifest["temperature"] == "default"
    # Prompts are built from the commit the manifest records, not from a name that can move.
    assert checkouts and set(checkouts) == {a["sha"] for a in manifest["arms"]}
    assert all(len(rev) == 40 for rev in checkouts)


def test_every_case_needs_an_agent_before_prompts_are_built(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_TEMPERATURE", "0")
    provider = SimpleNamespace(name="local", default_model="m", default_judge_model="j", env_key="",
                               make_async_client=lambda: None)
    monkeypatch.setattr("evals.runners._providers.get_provider", lambda name: provider)
    monkeypatch.setattr("evals.scripts.local_ab.unload", lambda base, model: None)
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"other": "universal_agent"}))
    with pytest.raises(SystemExit, match="no agent for 1 cases"):
        asyncio.run(pab.run(_run_args(tmp_path, "--agents", str(agents))))
    # Refused before the manifest pins it, so a fixed map can be used in the same out dir.
    assert not (tmp_path / "out/manifest.json").exists()
    with pytest.raises(SystemExit, match="does not exist or is not a JSON object"):
        asyncio.run(pab.run(_run_args(tmp_path, "--agents", str(tmp_path / "absent.json"))))


def test_a_truncated_last_record_is_dropped_but_a_bad_inner_one_is_an_error(tmp_path):
    path = tmp_path / "answers.jsonl"
    path.write_text('{"a": 1}\n{"a": 2}\n{"a": ')
    assert pab.read_jsonl(path) == [{"a": 1}, {"a": 2}]
    pab.append_jsonl(path, {"a": 3})
    assert pab.read_jsonl(path) == [{"a": 1}, {"a": 2}, {"a": 3}]
    path.write_text('{"a": 1}\n{"a": \n{"a": 3}\n')
    with pytest.raises(json.JSONDecodeError):
        pab.read_jsonl(path)


def test_a_complete_last_record_without_its_newline_gets_one_before_the_next_append(tmp_path):
    path = tmp_path / "answers.jsonl"
    path.write_text('{"a": 1}')
    assert pab.read_jsonl(path) == [{"a": 1}]
    pab.append_jsonl(path, {"a": 2})
    assert pab.read_jsonl(path) == [{"a": 1}, {"a": 2}]
    assert path.read_text() == '{"a": 1}\n{"a": 2}\n'


def test_records_whose_text_holds_unicode_line_separators_read_back(tmp_path):
    path = tmp_path / "answers.jsonl"
    records = [{"answer": "one two"}, {"answer": "three\x85four"}]
    for record in records:
        pab.append_jsonl(path, record)
    assert pab.read_jsonl(path) == records


def _generated_agents_run(tmp_path, monkeypatch):
    """A local run with a stub builder, answers and grades; the agent map is generated in out/."""
    monkeypatch.setenv("LOCAL_LLM_TEMPERATURE", "0")
    stub = tmp_path / "stub_builder.py"
    stub.write_text(
        "import json, os, sys\n"
        "a = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
        "rows = [json.loads(l) for l in open(a['--dataset']) if l.strip()]\n"
        "json.dump({'embedding_model': os.environ.get('EMBEDDING_MODEL'),"
        " 'prompts': {r['id']: {'system_prompt': 'p', 'meta': {}} for r in rows}}, open(a['--out'], 'w'))\n")
    monkeypatch.setattr(pab, "BUILDER", stub)

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        return "answer", {}, 0

    async def grade(provider, client, judge, case, answer, **_):
        return [], "PASS", "stub"

    provider = SimpleNamespace(name="local", default_model="m", default_judge_model="j", complete=complete,
                               make_async_client=lambda: None, env_key="")
    monkeypatch.setattr("evals.runners._providers.get_provider", lambda name: provider)
    monkeypatch.setattr(pab.cr, "grade_sample", grade)
    monkeypatch.setattr("evals.scripts.local_ab.unload", lambda base, model: None)
    out = tmp_path / "out"
    out.mkdir()
    (out / "catalog.json").write_text("{}")
    return out


async def _pick_universal(cases, provider, client, model, catalog_path, path, **_):
    agents = pab.read_json(path) or {c["id"]: "universal_agent" for c in cases}
    pab.write_json_atomic(path, agents)
    return agents


def test_a_generated_agent_map_is_pinned_like_a_supplied_one(tmp_path, monkeypatch):
    out = _generated_agents_run(tmp_path, monkeypatch)
    monkeypatch.setattr(pab, "pick_agents", _pick_universal)
    assert asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV"))) == 0
    manifest = pab.read_json(out / "manifest.json")
    assert manifest["agents_sha256"] == pab.sha256_file(out / "agents.json")
    # A replaced agent map no longer matches the run and is refused.
    (out / "agents.json").write_text(json.dumps({"c0": "lawyer"}))
    with pytest.raises(SystemExit, match="agents_sha256"):
        asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV")))


def test_a_generated_agent_map_a_kill_left_unpinned_is_adopted(tmp_path, monkeypatch):
    out = _generated_agents_run(tmp_path, monkeypatch)

    async def killed(*args, **kwargs):
        await _pick_universal(*args)
        raise RuntimeError("killed")  # after the map is written, before the manifest pins it

    monkeypatch.setattr(pab, "pick_agents", killed)
    with pytest.raises(RuntimeError, match="killed"):
        asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV")))
    assert pab.read_json(out / "manifest.json")["agents_sha256"] is None and (out / "agents.json").exists()
    monkeypatch.setattr(pab, "pick_agents", _pick_universal)
    assert asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV"))) == 0
    assert pab.read_json(out / "manifest.json")["agents_sha256"] == pab.sha256_file(out / "agents.json")


def test_an_incomplete_generated_agent_map_is_not_pinned(tmp_path, monkeypatch):
    out = _generated_agents_run(tmp_path, monkeypatch)

    async def partial(cases, provider, client, model, catalog_path, path, **_):
        pab.write_json_atomic(path, {})
        return {}

    monkeypatch.setattr(pab, "pick_agents", partial)
    with pytest.raises(SystemExit, match="has no agent"):
        asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV")))
    assert pab.read_json(out / "manifest.json")["agents_sha256"] is None
    # The unpinned map is removed, so the next run picks a complete one.
    assert not (out / "agents.json").exists()
    monkeypatch.setattr(pab, "pick_agents", _pick_universal)
    assert asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV"))) == 0
    assert pab.read_json(out / "manifest.json")["agents_sha256"] == pab.sha256_file(out / "agents.json")


def test_an_agent_map_on_disk_must_be_an_object(tmp_path):
    for not_an_object in ("[]", "\"lawyer\"", "3"):
        (tmp_path / "agents.json").write_text(not_an_object)
        with pytest.raises(SystemExit, match="not a JSON object"):
            asyncio.run(pab.pick_agents([], None, None, "m", tmp_path / "catalog.json", tmp_path / "agents.json"))


def test_an_unpinned_agent_map_is_not_adopted_once_records_exist(tmp_path):
    (tmp_path / "agents.json").write_text("{}")
    pinned = pab.sha256_file(tmp_path / "agents.json")
    # A generated map with no manifest was made under settings nothing recorded.
    with pytest.raises(SystemExit, match="no manifest"):
        pab.agents_pin(tmp_path, None)
    # ... even when --agents supplies another map, which would leave it lying there.
    supplied = tmp_path / "mine.json"
    supplied.write_text('{"c0": "lawyer"}')
    with pytest.raises(SystemExit, match="no manifest"):
        pab.agents_pin(tmp_path, supplied)
    # A map supplied with --agents may live in the out dir of a fresh run.
    assert pab.agents_pin(tmp_path, tmp_path / "agents.json") == pinned
    pab.check_manifest(tmp_path / "manifest.json", {"agents_sha256": pinned})
    (tmp_path / "manifest.json").unlink()
    pab.write_json_atomic(tmp_path / "manifest.json", {"agents_sha256": None})
    assert pab.agents_pin(tmp_path, None) is None
    for state in ("prompts_none.json", "answers.jsonl", "grades.jsonl"):
        (tmp_path / state).write_text("")
        assert pab.agents_pin(tmp_path, None) == pinned
        # The hash, not None, is what makes check_manifest refuse the unpinned map.
        with pytest.raises(SystemExit, match="agents_sha256"):
            pab.check_manifest(tmp_path / "manifest.json", {"agents_sha256": pinned})
        (tmp_path / state).unlink()
    supplied = tmp_path / "mine.json"
    supplied.write_text('{"c0": "lawyer"}')
    assert pab.agents_pin(tmp_path, supplied) == pab.sha256_file(supplied)
    # Records whose generated map is gone are refused, pinned or not.
    (tmp_path / "agents.json").unlink()
    for state in ("prompts_none.json", "answers.jsonl", "grades.jsonl"):
        (tmp_path / state).write_text("")
        with pytest.raises(SystemExit, match="no agents.json"):
            pab.agents_pin(tmp_path, None)
        (tmp_path / state).unlink()
    assert pab.agents_pin(tmp_path, None) is None



# --------------------------------------------------------------------------- #
# Valid and invalid records, resume and completeness
# --------------------------------------------------------------------------- #


def test_a_rerun_asks_an_invalid_answer_again_and_keeps_the_valid_ones(tmp_path):
    from evals.runners._providers import InvalidAnswer

    cases = [{"id": "c1", "query": "q1"}, {"id": "c2", "query": "q2"}]
    arms = [pab.Arm("none", "H", implants="none")]
    prompts = {"none": {"c1": {"system_prompt": "p"}, "c2": {"system_prompt": "p"}}}
    asked: list[str] = []
    fail_once = {"q2"}

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        asked.append(query)
        if query in fail_once:
            fail_once.discard(query)
            raise InvalidAnswer("OpenAI generation answer has no text (finish_reason=length)")
        return f"answer to {query}", {}, 0

    provider = SimpleNamespace(name="openai", complete=complete)
    path = tmp_path / "answers.jsonl"
    asyncio.run(pab.answer_all(cases, arms, prompts, provider, None, "m", 1, path))
    records = pab.read_jsonl(path)
    assert [(r["id"], r["status"]) for r in records] == [("c1", "valid"), ("c2", "invalid")]
    assert "finish_reason=length" in records[1]["reason"]
    asked.clear()
    asyncio.run(pab.answer_all(cases, arms, prompts, provider, None, "m", 1, path))
    assert asked == ["q2"]  # only the damaged answer is asked again
    assert set(pab.valid_answers(pab.read_jsonl(path))) == {("none", "c1", 0), ("none", "c2", 0)}


def test_an_invalid_grade_is_graded_again_and_keeps_its_answer(tmp_path, monkeypatch):
    cases = [{"id": "c1", "category": "fabrication-recall", "query": "q", "reference": "r", "rubric": "r",
              "checks": {"must_not_contain": []}}]
    answers = tmp_path / "answers.jsonl"
    pab.append_jsonl(answers, {"arm": "none", "id": "c1", "sample": 0, "answer": "kept", "status": "valid"})
    verdicts = iter(["invalid", "PASS"])
    graded = []

    async def grade(provider, client, judge, case, answer, **_):
        graded.append(answer)
        return [], next(verdicts), "grader reply has no VERDICT line" if not graded[1:] else "ok"

    monkeypatch.setattr(pab.cr, "grade_sample", grade)
    grades = tmp_path / "grades.jsonl"
    asyncio.run(pab.grade_all(cases, answers, grades, None, None, "j"))
    results = pab.arm_results([pab.Arm("none", "H")], pab.read_jsonl(grades), cases=cases, samples=1,
                              answers=pab.read_jsonl(answers))
    assert results["none"].per_case == {} and "invalid: grade" in results["none"].incomplete["c1"]
    # An invalid record is not a grading done: the rerun grades again, the answer stays.
    asyncio.run(pab.grade_all(cases, answers, grades, None, None, "j"))
    asyncio.run(pab.grade_all(cases, answers, grades, None, None, "j"))
    assert graded == ["kept", "kept"]
    results = pab.arm_results([pab.Arm("none", "H")], pab.read_jsonl(grades), cases=cases, samples=1,
                              answers=pab.read_jsonl(answers))
    assert results["none"].per_case == {"c1": False}


def test_a_grade_never_stands_for_another_answer_text(tmp_path):
    answers = [{"arm": "none", "id": "c1", "sample": 0, "answer": "new text", "status": "valid"}]
    grades = [{"arm": "none", "id": "c1", "sample": 0, "verdict": "FAIL", "reason": "old",
               "answer_sha256": pab.answer_sha256("old text")}]
    assert pab.valid_grades(grades, pab.valid_answers(answers)) == {}


def test_a_missing_repeat_gives_insufficient_data_never_a_comparison():
    cases = [{"id": "c1", "category": "fab"}, {"id": "c2", "category": "fab"}]
    arms = [pab.Arm("none", "H", implants="none"), pab.Arm("CoV", "H", implants="CoV")]
    prompts = {"none": {"c1": {"system_prompt": "p"}, "c2": {"system_prompt": "p"}},
               "CoV": {"c1": {"system_prompt": "p+"}, "c2": {"system_prompt": "p+"}}}
    answers = [{"arm": a, "id": c, "sample": 0, "answer": "x", "status": "valid"} for a in ("none", "CoV")
               for c in ("c1", "c2")]
    grades = [{"arm": a, "id": c, "sample": 0, "verdict": "PASS", "reason": "", "answer_sha256": pab.answer_sha256("x")}
              for a, c in (("none", "c1"), ("none", "c2"), ("CoV", "c1"))]  # CoV's c2 never graded
    results = pab.arm_results(arms, grades, cases=cases, samples=1, answers=answers)
    assert results["CoV"].incomplete == {"c2": "sample 0 missing"}
    row = next(line for line in pab.implant_table(cases, arms, prompts, answers, results).splitlines()
               if line.startswith("| CoV"))
    assert "| 0/1 of 2 |" in row and "insufficient data (1/2 cases)" in row


def test_revisions_report_says_insufficient_data(tmp_path):
    cases = [{"id": "f1", "category": "fabrication-recall"}, {"id": "o1", "category": "overhedge-precision"},
             {"id": "d1", "category": "deliver-carveout"}]
    arms = [pab.Arm("old", "H"), pab.Arm("new", "H")]
    results = {"old": pab.cr.ArmResult("old"), "new": pab.cr.ArmResult("new")}
    for label in ("old", "new"):
        for c in cases:
            results[label].decide(c["id"], [("PASS", "")])
    results["new"].per_case.pop("f1")
    results["new"].incomplete["f1"] = "sample 0 invalid: answer: refused"
    cfg = {"dataset": "d", "provider": "openai", "model": "m", "judge_model": "j", "samples": 1, "temperature": "0"}
    summary = pab.write_reports("revisions", cases, arms, {}, [], results, cfg, tmp_path)
    report = (tmp_path / "report.md").read_text()
    assert "Merge gate: INSUFFICIENT DATA" in report and "`new`: 2 of 3 cases decided" in report
    assert summary["vs_first"]["new"]["insufficient_data"] is True and summary["vs_first"]["new"]["compared"] == 2


def test_the_manifest_refuses_a_changed_effort_or_price_but_not_a_newer_check(tmp_path):
    path = tmp_path / "manifest.json"
    judge = {"provider": "openai", "channel": "direct", "model": "gpt-6.2-sol", "source": "built-in",
             "role": "openai.direct.eval.judge", "profile": "openai_judge_low", "effort": "low", "strict": True,
             "temperature": None, "scope": "proj_a", "checked_at": None, "note": None,
             "price": {"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_creation": 0.0, "basis": "estimate"}}
    pab.check_manifest(path, {**_manifest(), "calls": {"judge": judge}})
    newer = {**judge, "source": "models.json", "checked_at": "2026-12-20T00:00:00Z", "note": "checked again",
             "price": {**judge["price"], "basis": "confirmed: models.json"}}
    pab.check_manifest(path, {**_manifest(), "calls": {"judge": newer}})
    with pytest.raises(SystemExit, match="calls"):
        pab.check_manifest(path, {**_manifest(), "calls": {"judge": {**judge, "effort": "medium"}}})
    with pytest.raises(SystemExit, match="calls"):
        pab.check_manifest(path, {**_manifest(), "calls": {"judge": {**judge, "price": {**judge["price"], "output": 12.0}}}})
    legacy = tmp_path / "legacy" / "manifest.json"
    legacy.parent.mkdir()
    pab.check_manifest(legacy, _manifest())
    with pytest.raises(SystemExit, match="fully recorded"):
        pab.check_manifest(legacy, {**_manifest(), "calls": {"judge": judge}})


@pytest.mark.parametrize("provider_name, judge_model, grader, budget", [
    ("openai", None, "gpt-6.2-sol", 4096),  # the judge role grades at effort low
    ("anthropic", "claude-sonnet-5-5", "claude-sonnet-5-5", 16_000),  # no tool is forced; it thinks by default
])
def test_a_run_pins_the_budgets_its_grades_and_picks_are_sent_with(tmp_path, monkeypatch, provider_name, judge_model,
                                                                   grader, budget):
    """The grader's budget follows its call and is part of the manifest's calls, so a resume that
    would grade with another budget is refused."""
    for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "OPENAI_PROJECT_ID", "JUDGE_PROVIDER", "JUDGE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    stub = tmp_path / "stub_builder.py"
    stub.write_text(
        "import json, os, sys\n"
        "a = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
        "rows = [json.loads(l) for l in open(a['--dataset']) if l.strip()]\n"
        "json.dump({'embedding_model': os.environ.get('EMBEDDING_MODEL'),"
        " 'prompts': {r['id']: {'system_prompt': 'p' + a['--implants'], 'meta': {}} for r in rows}},"
        " open(a['--out'], 'w'))\n")
    monkeypatch.setattr(pab, "BUILDER", stub)
    seen = []

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        seen.append((call.purpose, model, max_tokens))
        return ("VERDICT: PASS\nREASON: ok" if call.purpose == "grader" else "answer"), {}, 0

    provider = SimpleNamespace(name=provider_name, complete=complete, make_async_client=lambda: None,
                               env_key=f"{provider_name.upper()}_API_KEY")
    monkeypatch.setattr("evals.runners._providers.get_provider", lambda name: provider)
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"c0": "universal_agent"}))
    extra = ["--judge-model", judge_model] if judge_model else []
    args = _run_args(tmp_path, "--provider", provider_name, "--implants", "CoV", "--agents", str(agents), *extra)
    assert asyncio.run(pab.run(args)) == 0
    assert {entry for entry in seen if entry[0] == "grader"} == {("grader", grader, budget)}
    manifest_path = tmp_path / "out/manifest.json"
    manifest = json.loads(manifest_path.read_text())
    assert manifest["calls"]["judge"]["budgets"] == {"grader": budget}
    assert manifest["calls"]["responder"]["budgets"] == {"picker": 32}  # its built-in picks without reasoning
    # Grades made with the old short budget are not resumed with the new one.
    manifest["calls"]["judge"]["budgets"] = {"grader": 300}
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SystemExit, match="calls"):
        asyncio.run(pab.run(args))


def test_picking_agents_patches_nothing_and_an_unusable_pick_leaves_the_case_without_agent(tmp_path, monkeypatch):
    from evals.runners import run_mcp_vs_vanilla as rmv

    original = rmv._get_router
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps([{"name": "lawyer", "role": "law"}, {"name": "universal_agent", "role": "any"}]))
    replies = iter(["lawyer", "no idea", "no idea", "no idea"])

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        assert (call.purpose, max_tokens) == ("picker", 32)
        return next(replies), {}, 0

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(rmv.asyncio, "sleep", no_sleep)
    cases = [{"id": "c1", "query": "q1"}, {"id": "c2", "query": "q2"}]
    agents = asyncio.run(pab.pick_agents(cases, SimpleNamespace(complete=complete), None, "m", catalog,
                                         tmp_path / "agents.json"))
    assert agents == {"c1": "lawyer"} and pab.missing_agents(cases, agents) == ["c2"]
    assert rmv._get_router is original


def test_a_resumed_run_counts_each_answer_once(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_TEMPERATURE", "0")
    stub = tmp_path / "stub_builder.py"
    stub.write_text(
        "import json, os, sys\n"
        "a = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
        "rows = [json.loads(l) for l in open(a['--dataset']) if l.strip()]\n"
        "json.dump({'embedding_model': os.environ.get('EMBEDDING_MODEL'),"
        " 'prompts': {r['id']: {'system_prompt': 'p' + a['--implants'], 'meta': {}} for r in rows}},"
        " open(a['--out'], 'w'))\n")
    monkeypatch.setattr(pab, "BUILDER", stub)
    usage = {"input_tokens": 10, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}

    async def complete(client, model, query, system_prompt, max_tokens, *, call, seed_key=None):
        call.ledger.record(call, "local", model, model, usage, "stop")
        return "answer", usage, 0

    async def grade(provider, client, judge, case, answer, *, call):
        call.ledger.record(call, "local", judge, judge, usage, "stop")
        return [], "PASS", "ok"

    provider = SimpleNamespace(name="local", default_model="m", default_judge_model="j", complete=complete,
                               make_async_client=lambda: None, env_key="")
    monkeypatch.setattr("evals.runners._providers.get_provider", lambda name: provider)
    monkeypatch.setattr(pab.cr, "grade_sample", grade)
    monkeypatch.setattr("evals.scripts.local_ab.unload", lambda base, model: None)
    agents = tmp_path / "agents.json"
    agents.write_text(json.dumps({"c0": "universal_agent"}))
    for _ in range(2):
        assert asyncio.run(pab.run(_run_args(tmp_path, "--implants", "CoV", "--agents", str(agents)))) == 0
    spend = [json.loads(line) for line in (tmp_path / "out/spend.jsonl").read_text().splitlines()]
    # Five arms, one case, one sample: five answers and five grades, made by the first run; the
    # second run resumes, asks nothing and counts nothing twice.
    assert [a["purpose"] for a in spend].count("generation") == 5
    assert [a["purpose"] for a in spend].count("grader") == 5
    summary = json.loads((tmp_path / "out/summary.json").read_text())
    assert {row["label"]: row["answers"] for row in summary["costs"]} == {
        "agent picks": 0, "answers": 5, "grades": 5, "TOTAL": 10}
    assert summary["costs"][-1]["total_usd"] == "$0.0000"  # local answers cost nothing per token
    manifest = json.loads((tmp_path / "out/manifest.json").read_text())
    assert manifest["calls"]["responder"]["channel"] == "local" and manifest["calls"]["judge"]["model"] == "j"

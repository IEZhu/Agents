"""The ablation harness refuses gaps instead of reporting a partial run as complete.

``evals/ablation`` is a script directory, not a package, so the modules are loaded
from their paths. Nothing here loads the embedding model: ``build_contexts`` is only
driven down the paths that stop or return before its heavy imports.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1] / "evals" / "ablation"


def _module(name: str):
    spec = importlib.util.spec_from_file_location(f"ablation_{name}", HARNESS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


aggregate = _module("aggregate")
build_judges = _module("build_judges")
build_contexts = _module("build_contexts")
components = _module("components")

VERDICT = {"winner": "B", "margin": "small",
           "rubric": [{"item": 1, "A": "met", "B": "met"}, {"item": 2, "A": "partial", "B": "met"}],
           "reasons": "B covers item 2.", "factual_errors": {"A": [], "B": []}}


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _judged_run(tmp_path: Path) -> Path:
    """One component, one case with a two-item rubric, judged in both orders."""
    run = tmp_path / "run"
    _write(run / "cases" / "skill-x.json",
           {"component": "skill-x", "cases": [{"id": "c1", "user_message": "q", "rubric": ["a", "b"]}]})
    _write(run / "judge_plan.json", {"s__o1": {"component": "skill-x", "case": "c1", "A": "with", "B": "without"},
                                     "s__o2": {"component": "skill-x", "case": "c1", "A": "without", "B": "with"}})
    for stem in ("s__o1", "s__o2"):
        _write(run / "judge" / f"{stem}.verdict.json", VERDICT)
    return run


@pytest.mark.parametrize("change", [
    {"margin": None},
    {"winner": "C"},
    {"rubric": []},
    {"rubric": [{"item": 1, "A": "met", "B": "maybe"}]},
    {"rubric": [{"item": True, "A": "met", "B": "met"}]},
    {"reasons": 3},
    {"factual_errors": {"A": [1], "B": []}},
    {"factual_errors": {"A": []}},
    {"factual_errors": []},
    {"factual_errors": ""},
])
def test_a_malformed_verdict_is_rejected(tmp_path, change):
    path = _write(tmp_path / "v.json", {**VERDICT, **change})
    with pytest.raises(ValueError):
        aggregate.read_verdict(path)


def test_a_verdict_that_is_not_an_object_is_rejected_and_null_errors_mean_none(tmp_path):
    with pytest.raises(ValueError):
        aggregate.read_verdict(_write(tmp_path / "v.json", []))
    for absent in ({**VERDICT, "factual_errors": None}, {k: v for k, v in VERDICT.items() if k != "factual_errors"}):
        _v, errors = aggregate.read_verdict(_write(tmp_path / "v.json", absent))
        assert errors == {"A": [], "B": []}


def test_a_complete_run_aggregates_and_exits_zero(tmp_path, capsys):
    run = _judged_run(tmp_path)
    _write(run / "cases" / "skill-y.json", {"component": "skill-y", "cases": [], "untestable": "tool use only"})
    assert aggregate.main([run]) == 0
    assert "skill-y: tool use only" in (run / "RESULTS.md").read_text()
    result = json.loads((run / "results.json").read_text())
    assert len(result["verdicts"]) == 2 and result["missing"] == []


@pytest.mark.parametrize("gap", ["verdict", "rubric", "unknown case", "skipped", "build", "empty cases", "bad utf-8",
                                 "empty plan"])
def test_any_gap_is_listed_as_missing_and_fails_unless_partial_is_allowed(tmp_path, capsys, gap):
    run = _judged_run(tmp_path)
    if gap == "verdict":
        (run / "judge" / "s__o2.verdict.json").unlink()
    elif gap == "rubric":  # only one of the case's two rubric items is graded
        _write(run / "judge" / "s__o2.verdict.json", {**VERDICT, "rubric": VERDICT["rubric"][:1]})
    elif gap == "unknown case":  # the verdict stays, the case it was judged on is gone
        _write(run / "cases" / "skill-x.json",
               {"component": "skill-x", "cases": [{"id": "c9", "user_message": "q", "rubric": ["a", "b"]}]})
    elif gap == "skipped":
        _write(run / "judge_skipped.json", ["skill-x/c2"])
    elif gap == "empty cases":  # a cases step that wrote nothing and gave no reason
        _write(run / "cases" / "skill-y.json", {"component": "skill-y", "cases": []})
    elif gap == "empty plan":  # cases exist, yet nothing was planned for judging
        _write(run / "judge_plan.json", {})
    elif gap == "bad utf-8":
        (run / "judge" / "s__o2.verdict.json").write_bytes(b'{"winner": "\xff"}')
    else:
        _write(run / "build_errors.json", [{"component": "skill-x", "case": "c3", "error": "arms identical"}])
    assert aggregate.main([run]) == 1
    assert len(json.loads((run / "results.json").read_text())["missing"]) == (2 if gap == "unknown case" else 1)
    assert aggregate.main([run], allow_partial=True) == 0


def test_build_judges_records_a_pair_with_a_missing_answer(tmp_path, capsys):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-x.json", {"component": "skill-x", "cases": [
        {"id": c, "user_message": "q", "rubric": ["a"]} for c in ("c1", "c2")]})
    plan = {f"{c}-{arm}": {"component": "skill-x", "case": c, "arm": arm}
            for c in ("c1", "c2") for arm in ("with", "without")}
    _write(run / "plan.json", plan)
    for token in plan:
        (run / "answers").mkdir(exist_ok=True)
        (run / "answers" / f"{token}.md").write_text("answer")
    assert build_judges.main(run) == 0
    assert len(json.loads((run / "judge_plan.json").read_text())) == 4
    (run / "answers" / "c2-without.md").unlink()
    assert build_judges.main(run) == 1
    assert json.loads((run / "judge_skipped.json").read_text()) == ["skill-x/c2"]
    assert len(json.loads((run / "judge_plan.json").read_text())) == 2
    assert build_judges.main(run, allow_partial=True) == 0
    # A case removed from cases/ after the contexts were built stops the step with a hint.
    _write(run / "cases" / "skill-x.json", {"component": "skill-x", "cases": [
        {"id": "c1", "user_message": "q", "rubric": ["a"]}]})
    with pytest.raises(SystemExit, match=r"no longer in cases/: \['skill-x/c2'\]"):
        build_judges.main(run)


def test_rebuilding_judges_drops_only_verdicts_whose_input_changed(tmp_path, capsys):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-x.json", {"component": "skill-x", "cases": [
        {"id": c, "user_message": "q", "rubric": ["a"]} for c in ("c1", "c2")]})
    plan = {f"{c}-{arm}": {"component": "skill-x", "case": c, "arm": arm}
            for c in ("c1", "c2") for arm in ("with", "without")}
    _write(run / "plan.json", plan)
    (run / "answers").mkdir()
    for token in plan:
        (run / "answers" / f"{token}.md").write_text("answer")
    build_judges.main(run)
    stems = json.loads((run / "judge_plan.json").read_text())
    for stem in stems:
        _write(run / "judge" / f"{stem}.verdict.json", VERDICT)
    build_judges.main(run)  # nothing changed: every verdict stays
    assert all((run / "judge" / f"{stem}.verdict.json").exists() for stem in stems)
    (run / "answers" / "c2-with.md").write_text("a revised answer")
    build_judges.main(run)
    kept = {stems[stem]["case"] for stem in stems if (run / "judge" / f"{stem}.verdict.json").exists()}
    assert kept == {"c1"}


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    """A repository root whose components.json lists one present and one removed skill."""
    root = tmp_path / "repo"
    (root / "skills").mkdir(parents=True)
    (root / "skills" / "skill-kept.mdc").write_text("---\n---\n")
    _write(root / "evals" / "ablation" / "components.json", [
        {"id": "skill-kept", "file": "skills/skill-kept.mdc"},
        {"id": "skill-gone", "file": "skills/skill-gone.mdc"}])
    monkeypatch.setattr(build_contexts, "ROOT", root)
    return root


def test_build_contexts_refuses_a_run_with_no_cases(tmp_path, snapshot):
    (tmp_path / "run" / "cases").mkdir(parents=True)
    with pytest.raises(SystemExit, match="no case files"):
        asyncio.run(build_contexts.main(tmp_path / "run"))


def test_build_contexts_refuses_a_listed_component_without_cases(tmp_path, snapshot):
    run = tmp_path / "run"
    (run / "cases").mkdir(parents=True)
    (run / "ids.txt").write_text("skill-kept\nskill-gone\n")
    with pytest.raises(SystemExit, match=r"no cases file for \['skill-kept'\]"):
        asyncio.run(build_contexts.main(run))


def test_build_contexts_refuses_case_files_it_was_not_asked_to_build(tmp_path, snapshot):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-kept.json", {"component": "skill-kept", "cases": [], "untestable": "tool use only", "checked": True})
    (run / "ids.txt").write_text("skill-gone\n")
    with pytest.raises(SystemExit, match="not in ids.txt"):
        asyncio.run(build_contexts.main(run))


def test_build_contexts_refuses_a_case_file_naming_another_component(tmp_path, snapshot):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-kept.json", {"component": "skill-gone", "cases": [], "checked": True})
    with pytest.raises(SystemExit, match="does not match the file name"):
        asyncio.run(build_contexts.main(run))


def test_build_contexts_refuses_a_repeated_case_id(tmp_path, snapshot):
    run = tmp_path / "run"
    case = {"id": "c1", "user_message": "q", "rubric": ["a"]}
    _write(run / "cases" / "skill-kept.json",
           {"component": "skill-kept", "cases": [case, {**case, "user_message": "r"}], "checked": True})
    with pytest.raises(SystemExit, match="repeated case id"):
        asyncio.run(build_contexts.main(run))


@pytest.fixture
def no_model(monkeypatch):
    """Fail the test if build_contexts gets as far as its heavy imports."""
    monkeypatch.setitem(__import__("sys").modules, "evals.runners.run_mcp_vs_vanilla", None)


def test_build_contexts_refuses_an_empty_case_file_without_a_reason(tmp_path, snapshot, no_model):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-kept.json", {"component": "skill-kept", "cases": [], "checked": True})
    with pytest.raises(SystemExit, match="no untestable reason"):
        asyncio.run(build_contexts.main(run))


def test_build_contexts_skips_the_model_when_only_untestable_components_are_left(tmp_path, snapshot, no_model, capsys):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-kept.json", {"component": "skill-kept", "cases": [], "untestable": "tool use only", "checked": True})
    asyncio.run(build_contexts.main(run))
    assert json.loads((run / "plan.json").read_text()) == {}
    assert json.loads((run / "build_errors.json").read_text()) == []


def test_build_contexts_records_a_removed_component_without_loading_the_model(tmp_path, snapshot, no_model, capsys):
    run = tmp_path / "run"
    (run / "cases").mkdir(parents=True)
    (run / "ids.txt").write_text("skill-gone\n")
    asyncio.run(build_contexts.main(run))
    errors = json.loads((run / "build_errors.json").read_text())
    assert [(e["component"], e["error"].split(":")[0]) for e in errors] == [("skill-gone", "not in store")]
    assert json.loads((run / "plan.json").read_text()) == {}
    assert set(json.loads((run / "build_meta.json").read_text())) == {"commit", "dirty", "embedding_model"}


def test_a_rebuilt_context_that_changed_loses_its_answer(tmp_path):
    run = tmp_path / "run"
    (run / "ctx").mkdir(parents=True)
    (run / "answers").mkdir()

    def answered(token):
        (run / "answers" / f"{token}.md").write_text("answer")
        return run / "answers" / f"{token}.md"

    same = build_contexts.ctx_sha256("context")
    # The previous plan knows the hash: a changed context loses its answer, an unchanged one keeps it.
    build_contexts.drop_stale_answer(run, "t1", "context", {"t1": {"ctx_sha256": same}})
    assert answered("t1").exists()
    build_contexts.drop_stale_answer(run, "t1", "revised context", {"t1": {"ctx_sha256": same}})
    assert not (run / "answers" / "t1.md").exists()
    # A run from before the hash was recorded falls back to the ctx file, when there is one.
    answered("t2")
    (run / "ctx" / "t2.md").write_text("context")
    build_contexts.drop_stale_answer(run, "t2", "revised context", {})
    assert not (run / "answers" / "t2.md").exists()
    # Nothing to compare with (an old published run without hash or ctx): the answer goes too.
    answered("t3")
    build_contexts.drop_stale_answer(run, "t3", "context", {})
    assert not (run / "answers" / "t3.md").exists()


def test_the_components_snapshot_is_not_replaced_by_accident(tmp_path, monkeypatch):
    snapshot = _write(tmp_path / "components.json", [{"id": f"skill-{i}"} for i in range(25)])
    monkeypatch.setattr(components, "OUT", snapshot)
    for argv in ([], ["--write"], ["--batch", "0"], ["--batch", "4"]):
        monkeypatch.setattr("sys.argv", ["components.py", *argv])
        with pytest.raises(SystemExit):
            components.main()
    assert len(json.loads(snapshot.read_text())) == 25


def test_the_skill_arms_keep_production_order_and_change_only_the_target():
    a, b, target = ({"filename": f"{n}.mdc"} for n in ("skill-a", "skill-b", "skill-t"))
    forced = [{"filename": "skill-t.mdc", "forced": True}]
    # Retrieval already has the skill: the with arm is production unchanged.
    assert build_contexts.skill_arm([a, target, b], "skill-t.mdc", "with", forced) == [a, target, b]
    assert build_contexts.skill_arm([a, target, b], "skill-t.mdc", "without", forced) == [a, b]
    # Retrieval missed it: the with arm appends it.
    assert build_contexts.skill_arm([a, b], "skill-t.mdc", "with", forced) == [a, b, *forced]
    assert build_contexts.skill_arm([a, b], "skill-t.mdc", "without", forced) == [a, b]


def test_build_contexts_refuses_case_files_the_checker_did_not_mark(tmp_path, snapshot, no_model):
    run = tmp_path / "run"
    _write(run / "cases" / "skill-kept.json", {"component": "skill-kept", "cases": [], "untestable": "tool use only"})
    with pytest.raises(SystemExit, match="checker did not mark"):
        asyncio.run(build_contexts.main(run))


def test_aggregate_stops_clearly_without_a_judge_plan(tmp_path):
    (tmp_path / "run" / "cases").mkdir(parents=True)
    with pytest.raises(SystemExit, match="run build_judges.py first"):
        aggregate.main([tmp_path / "run"])


def test_importing_build_contexts_leaves_the_environment_alone(monkeypatch):
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    _module("build_contexts")
    assert "EMBEDDING_MODEL" not in __import__("os").environ



def test_an_arm_build_keeps_the_other_arms_entries_and_errors():
    previous = {"t1": {"arm": "with", "case": "c1"}, "t2": {"arm": "without", "case": "c1"}}
    errors = [{"case": "c2", "arm": "with", "error": "x"}, {"case": "c3", "arm": "without", "error": "y"},
              {"case": "c4", "error": "not in store"},
              {"case": "c5", "arm": "without", "error": "arms identical", "ctx_sha256": "h"}]
    plan, kept = build_contexts.start_plan(previous, errors, "without")
    assert plan == {"t1": previous["t1"]}
    assert kept == [errors[0], errors[3]]  # an "arms identical" record stays, whichever arm found it
    assert build_contexts.start_plan(previous, errors, None) == ({}, [])


def test_an_arm_build_drops_the_entries_and_records_of_removed_cases():
    previous = {"t1": {"component": "embed-x", "case": "gone", "arm": "with"},
                "t2": {"component": "embed-x", "case": "c1", "arm": "with"}}
    errors = [{"component": "embed-x", "case": "gone", "arm": "with", "error": "arms identical", "ctx_sha256": "h"},
              {"component": "embed-x", "case": "c1", "arm": "with", "error": "arms identical", "ctx_sha256": "h"},
              {"component": "embed-x", "case": "gone", "arm": "with", "error": "x"}]
    plan, kept = build_contexts.start_plan(previous, errors, "without", {("embed-x", "c1")})
    assert plan == {"t2": previous["t2"]} and kept == [errors[1]]


def test_a_failed_arm_rebuild_is_a_build_gap_not_identical_arms():
    errors = [{"component": "embed-x", "case": "c1", "arm": "with", "error": "arms identical", "ctx_sha256": "h"},
              {"component": "embed-x", "case": "c2", "arm": "with", "error": "arms identical", "ctx_sha256": "h"}]
    build_contexts.record_failure(errors, "embed-x", "c1", "RuntimeError('boom')", "without")
    assert [(e["case"], e["error"]) for e in errors] == [("c2", "arms identical"), ("c1", "RuntimeError('boom')")]
    assert errors[-1]["arm"] == "without"


def _place(plan, errors, arm, text, other_built=True):
    """build_contexts.main's handling of one case of an --arm build, without the model."""
    written = build_contexts.place_arm(plan, errors, "embed-x", "c1", arm, text, other_built)
    if written:
        plan[build_contexts.token_of("embed-x", "c1", arm)] = {
            "component": "embed-x", "case": "c1", "arm": arm, "ctx_sha256": build_contexts.ctx_sha256(text)}
    return written


def test_identical_arms_stay_out_whichever_arm_is_rebuilt():
    text = "# Operating context loaded for this conversation\nP\n\n# Conversation"
    plan, errors = {}, []
    assert _place(plan, errors, "without", text, other_built=False)
    assert not _place(plan, errors, "with", text)
    assert plan == {}
    assert errors == [{"component": "embed-x", "case": "c1", "error": "arms identical", "arm": "with",
                       "ctx_sha256": build_contexts.ctx_sha256(text)}]
    for arm in ("with", "without", "with"):
        plan, errors = build_contexts.start_plan(plan, errors, arm)
        assert not _place(plan, errors, arm, text)
        assert plan == {} and [e["error"] for e in errors] == ["arms identical"]


def test_a_changed_arm_is_written_and_waits_for_the_other_arm():
    text = "# Operating context loaded for this conversation\nP\n\n# Conversation"
    plan, errors = {}, []
    _place(plan, errors, "without", text, other_built=False)
    _place(plan, errors, "with", text)  # identical: both arms out
    plan, errors = build_contexts.start_plan(plan, errors, "without")
    assert _place(plan, errors, "without", text + " changed")
    assert errors == [{"component": "embed-x", "case": "c1", "error": "other arm not built", "arm": "without"}]
    plan, errors = build_contexts.start_plan(plan, errors, "with")
    assert _place(plan, errors, "with", text)
    assert errors == [] and sorted(p["arm"] for p in plan.values()) == ["with", "without"]


def test_arms_that_match_again_leave_no_unpaired_note():
    text = "# Operating context loaded for this conversation\nP\n\n# Conversation"
    plan, errors = {}, []
    _place(plan, errors, "without", text, other_built=False)
    _place(plan, errors, "with", text)  # identical
    plan, errors = build_contexts.start_plan(plan, errors, "without")
    _place(plan, errors, "without", text + " changed")  # unpaired until the other arm is rebuilt
    plan, errors = build_contexts.start_plan(plan, errors, "with")
    assert not _place(plan, errors, "with", text + " changed")  # the arms match again
    assert [e["error"] for e in errors] == ["arms identical"]


def test_an_arm_built_for_another_conversation_is_dropped_until_rebuilt():
    other = build_contexts.token_of("embed-x", "c1", "without")
    plan = {other: {"component": "embed-x", "case": "c1", "arm": "without", "ctx_sha256": "x",
                    "conversation_sha256": "old"}}
    errors = []
    assert build_contexts.place_arm(plan, errors, "embed-x", "c1", "with", "ctx", True, "new")
    assert other not in plan
    assert [(e["error"], e["arm"]) for e in errors] == [("other arm not built", "with")]
    # An entry without a recorded conversation (an older build) is kept.
    plan = {other: {"component": "embed-x", "case": "c1", "arm": "without", "ctx_sha256": "x"}}
    assert build_contexts.place_arm(plan, [], "embed-x", "c1", "with", "ctx", True, "new") and other in plan


def test_the_first_arm_of_a_run_is_not_reported_unpaired():
    text = "# Operating context loaded for this conversation\nP\n\n# Conversation"
    errors = []
    assert _place({}, errors, "without", text, other_built=False) and errors == []
    assert _place({}, errors, "with", text, other_built=True)
    assert [e["error"] for e in errors] == ["other arm not built"]


def test_an_arm_build_finds_the_other_arm_with_the_same_context():
    text = "# Operating context loaded for this conversation\nP\n\n# Conversation"
    other = build_contexts.token_of("embed-x", "c1", "without")
    plan = {other: {"arm": "without", "ctx_sha256": build_contexts.ctx_sha256(text)}}
    assert build_contexts.identical_other_arm(plan, "embed-x", "c1", "with", text) == other
    assert build_contexts.identical_other_arm(plan, "embed-x", "c1", "with", text + " changed") is None
    assert build_contexts.identical_other_arm({}, "embed-x", "c1", "with", text) is None


def test_build_meta_records_each_arm_of_an_arm_build():
    meta = build_contexts.merge_build_meta({}, "without", {"commit": "a"})
    meta = build_contexts.merge_build_meta(meta, "with", {"commit": "b", "embedding_model": "m"})
    assert meta == {"arms": {"without": {"commit": "a"}, "with": {"commit": "b", "embedding_model": "m"}}}
    assert build_contexts.merge_build_meta(meta, None, {"commit": "c"}) == {"commit": "c"}
    # After a two-arm build, an --arm build keeps that build's meta for the other arm.
    assert build_contexts.merge_build_meta({"commit": "c"}, "with", {"commit": "d"}) == {
        "arms": {"with": {"commit": "d"}, "without": {"commit": "c"}}}
    # Tokens do not depend on the build mode, so both arms of a case pair up for the judges.
    assert build_contexts.token_of("embed-x", "c1", "with") != build_contexts.token_of("embed-x", "c1", "without")


def test_a_rule_and_a_law_are_each_cut_from_a_prompt_by_their_own_heading():
    from src.engine import rules

    loaded = rules.load_all_rules(strict=True)
    prompt = rules.format_rules_for_prompt(loaded)
    for rule in loaded:
        cut = build_contexts.cut_section(prompt, build_contexts.rule_header(f"rule-{rule.name}"))
        left = [line.split(": ", 1)[1] for line in cut.splitlines() if line.startswith(("### Law: ", "### Rule: "))]
        assert left == [other.name for other in loaded if other.name != rule.name]

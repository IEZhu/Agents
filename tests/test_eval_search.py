"""The search evaluation as a whole: what it runs on, its stored numbers, and the gate that holds a
change of read_history, read_shared_memory or claim_lookup to them (docs/README.md#evaluation-guides)."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from evals.metrics.search import Answer
from evals.runners import _recorded_vectors as recorded, _search_corpus as corpus, run_search
from src import actuality
from src.claims.store import ClaimStore
from src.engine import config as engine_config, embedder, onnx_embedding
from src.memory import entry_actuality, shared

ROOT = Path(__file__).resolve().parents[1]


def _touched(*_args, **_kwargs):
    raise AssertionError("the evaluation touched the model or the network")


@contextmanager
def no_model_no_network():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(embedder, "_get_model", _touched)
        patch.setattr(onnx_embedding.TextEmbedding, "__init__", _touched)
        patch.setattr(socket, "getaddrinfo", _touched)
        patch.setattr(socket.socket, "connect", _touched)
        yield


@pytest.fixture(scope="module")
def measured():
    """One run of today's searches, shared by the tests that only read it. It fails at the first
    touch of the model or the network."""
    with no_model_no_network():
        return run_search.run()


@pytest.fixture(scope="module")
def stores(tmp_path_factory):
    return corpus.Stores(tmp_path_factory.mktemp("search-eval"))


# --- the gate ---------------------------------------------------------------------------------------


def test_no_search_is_worse_than_its_thresholds(measured):
    """A change that means to trade one number for another writes them again, as the next test says."""
    problems = run_search.failures(measured, run_search.read_thresholds())
    assert not problems, "\n".join(problems)


def test_the_committed_report_and_thresholds_are_what_a_run_writes(measured):
    """Better numbers are recorded too: the thresholds then hold the next change to them."""
    allowed = run_search.read_thresholds()
    command = "./scripts/eval.sh search --baseline <version>, then commit the report and the thresholds"
    assert run_search.thresholds(measured, allowed["measured_on"]) == allowed, command
    report = run_search.render(measured, allowed["measured_on"])
    assert run_search.REPORT.read_bytes() == report.encode("utf-8"), command


def _reversed(name):
    """The double of a search whose last row comes first."""
    def factory(stores):
        search = corpus.SEARCHES[name](stores)

        def backwards(query):
            answer = search(query)
            return replace(answer, rows=answer.rows[::-1])
        return backwards
    return {name: factory}


def _unarranged(patch):
    patch.setattr(entry_actuality, "arrange", lambda rows, replaced_by, **_: rows)


def _words_only(patch):
    patch.setattr(shared.SharedMemoryIndex, "semantic", lambda self, query, documents: ({}, {}))


def _replaced_claims_first(patch):
    search = ClaimStore.search
    patch.setattr(ClaimStore, "search", lambda self, **asked: sorted(
        search(self, **asked), key=lambda pair: pair[0].replaced_by is None))


def _broken(measured, searches):
    """The gate's answer when the other searches stay as they are."""
    broken = run_search.run(searches)
    cases = {**measured.cases, **broken.cases}
    return run_search.failures(replace(measured, cases=cases), run_search.read_thresholds())


@pytest.mark.parametrize("name", corpus.SEARCHES)
def test_the_gate_fails_on_a_ranking_turned_upside_down(measured, name):
    problems = _broken(measured, _reversed(name))
    assert problems and all(problem.startswith(f"{name}, ") for problem in problems)
    assert any(f"{name}, all: mrr_at_10" in problem for problem in problems)


@pytest.mark.parametrize(("name", "break_it", "metric"), [
    ("read_history", _unarranged, "repeated_in_5"), ("read_history", _unarranged, "old_above_new"),
    ("read_shared_memory", _words_only, "recall_at_10"), ("claim_lookup", _replaced_claims_first, "old_above_new")])
def test_the_gate_fails_on_a_search_that_lost_one_of_its_steps(measured, monkeypatch, name, break_it, metric):
    """The step is taken out of the search itself, so the run measures the code and not a copy of it."""
    break_it(monkeypatch)
    problems = _broken(measured, {name: corpus.SEARCHES[name]})
    assert any(problem.startswith(f"{name}, all: {metric} is ") for problem in problems), problems


def test_the_gate_refuses_thresholds_of_other_data(measured):
    [problem] = run_search.failures(measured, {**run_search.read_thresholds(), "data": "0" * 12})
    assert "--baseline" in problem


def test_another_search_is_measured_with_the_same_questions(measured):
    """#870 passes its own search here; this one knows every answer and says when there is none."""
    def knows(stores):
        answers = {question["query"]: tuple(question["expected"]) for question in stores.questions}
        return lambda query: Answer(answers[query], not answers[query])

    perfect = run_search.run({name: knows for name in corpus.SEARCHES}).summaries()
    assert {name: found["all"]["recall_at_5"].value for name, found in perfect.items()} == dict.fromkeys(perfect, 1.0)
    assert all(found["all"]["says_nothing"].value == 1.0 for found in perfect.values())
    # And today's searches leave room to be better, or the evaluation could not show it.
    assert all(found["all"]["recall_at_10"].value < 0.9 for found in measured.summaries().values())


# --- recorded vectors -------------------------------------------------------------------------------


def test_a_run_needs_no_model_and_no_network(measured):
    """``measured`` ran under a guard, which proves something only if the guard can fail."""
    assert len(measured.answers) == len(corpus.rows("queries"))
    with no_model_no_network():
        for touch in (lambda: embedder.embed_query("a question"), lambda: embedder.embed_texts(["a document"]),
                      lambda: onnx_embedding.TextEmbedding("a/model"),
                      lambda: socket.create_connection(("localhost", 9))):
            with pytest.raises(AssertionError, match="touched"):
                touch()


def _changed_copy(directory: Path, name: str, old: str, new: str) -> Path:
    shutil.copytree(corpus.DATA, directory)
    path = directory / f"{name}.jsonl"
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
    return directory


@pytest.mark.parametrize(("name", "old", "new", "culprit"), [
    ("queries", "#214 findings", "#214 remarks", "hq-069"),
    ("queries", "map_mode", "map mode", "mq-033"),
    ("history", "We send labels in groups of ten", "We send labels in groups of twelve", "h-019"),
    ("memory", "Closing the browser with forty tabs", "Closing a browser with forty tabs", "m-005")])
def test_a_text_without_a_recorded_vector_stops_the_run(tmp_path, name, old, new, culprit):
    """Also in shared memory, which catches the error and would go on with its words alone."""
    with pytest.raises(recorded.MissingVector) as raised:
        run_search.run(directory=_changed_copy(tmp_path / "data", name, old, new))
    assert str(raised.value) == f"{culprit} has no recorded vector; record it with: ./scripts/eval.sh search --record"


def test_vectors_of_another_embedding_contract_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(recorded, "EMBEDDING_CONTRACT", "another-contract")
    with pytest.raises(recorded.MissingVector, match="--record"):
        recorded.read(corpus.DATA)


def test_the_fingerprint_is_the_default_models_whatever_this_machine_runs(monkeypatch):
    described = json.loads((corpus.DATA / recorded.KEYS).read_text(encoding="utf-8"))
    monkeypatch.setattr(engine_config, "EMBEDDING_MODEL", "another/model")
    monkeypatch.setenv("AGENTS_MODEL_ARTIFACT", "another-artifact")
    assert recorded.fingerprint() == described["fingerprint"]


def test_no_number_hangs_on_the_precision_that_was_given_up(measured):
    """Any vector between two neighbours of half precision was stored as the nearer one. So draw the
    lost digits again, over the whole width of a step: the run must see no difference."""
    stored = np.load(corpus.DATA / recorded.VECTORS)
    assert stored.dtype == recorded.STORED
    described = json.loads((corpus.DATA / recorded.KEYS).read_text(encoding="utf-8"))
    lost = np.random.default_rng(866).uniform(-0.5, 0.5, stored.shape) * np.spacing(np.abs(stored)).astype(np.float64)
    drawn = dict(zip(described["texts"], (stored + lost).astype(np.float32), strict=True))
    again = run_search.run(vectors=recorded.RecordedVectors(drawn, str))
    assert again.verdicts() == measured.verdicts()


class _Model:
    """A stand-in for the model at recording: the recorded vectors, one of them moved by ``nudge``."""

    def __init__(self, nudge: float = 0.0):
        vectors = recorded.read(corpus.DATA)
        self._real, self.vectors, self._nudge = recorded.RecordedVectors(vectors, str), {}, nudge

    def _keep(self, read: str, vector: np.ndarray) -> np.ndarray:
        return self.vectors.setdefault(recorded._key(read), vector + np.float32(self._nudge))

    def embed_query(self, text):
        return self._keep(recorded.as_query(recorded.DEFAULT_MODEL, text), self._real.embed_query(text))

    def embed_texts(self, texts):
        return np.array([self._keep(recorded.as_passage(recorded.DEFAULT_MODEL, text), vector)
                         for text, vector in zip(texts, self._real.embed_texts(texts))])

    def check(self):
        pass


def test_recording_writes_every_text_the_searches_ask_for_and_nothing_else(tmp_path):
    shutil.copytree(corpus.DATA, tmp_path / "data")
    for name in (recorded.VECTORS, recorded.KEYS):
        (tmp_path / "data" / name).unlink()
    run_search.record(tmp_path / "data", _Model())
    written, committed = recorded.read(tmp_path / "data"), recorded.read(corpus.DATA)
    assert written.keys() == committed.keys()
    assert (tmp_path / "data" / recorded.VECTORS).read_bytes() == (corpus.DATA / recorded.VECTORS).read_bytes()


def test_recording_refuses_a_stored_form_that_changes_a_rank(tmp_path, monkeypatch):
    shutil.copytree(corpus.DATA, tmp_path / "data")
    before = (tmp_path / "data" / recorded.VECTORS).read_bytes()
    monkeypatch.setattr(recorded, "STORED", np.dtype("i1"))  # whole numbers: every component becomes 0
    with pytest.raises(SystemExit, match="keep more precision"):
        run_search.record(tmp_path / "data", _Model())
    assert (tmp_path / "data" / recorded.VECTORS).read_bytes() == before


def test_vectors_are_recorded_with_the_default_model_only(monkeypatch):
    monkeypatch.setattr(engine_config, "EMBEDDING_MODEL", "another/model")
    with pytest.raises(SystemExit, match="another/model"):
        recorded.Recorder()


# --- the searches are the tools' ----------------------------------------------------------------------


@pytest.fixture
def served(stores, monkeypatch):
    """The MCP server over the corpus, with the recorded vectors in the place of the model."""
    import src.server as server

    async def ready(name):
        return None

    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(stores.project))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    monkeypatch.setattr(embedder, "embed_query", stores.vectors.embed_query)
    monkeypatch.setattr(embedder, "embed_texts", stores.vectors.embed_texts)
    monkeypatch.setattr(server, "_readiness_problem", ready)
    monkeypatch.setattr(actuality, "clock", lambda: corpus.NOW)  # the time the evaluation asks at
    monkeypatch.setattr(server.readiness, "is_ready", lambda: True)
    index = shared.SharedMemoryIndex(str(stores.index_directory / "served"), fingerprint=recorded.fingerprint,
                                     busy=lambda: False)
    index.refresh(shared.documents_of(shared.collect(stores.memory).facts.values()))
    index.join()
    monkeypatch.setattr(shared, "get_index", lambda: index)
    monkeypatch.setattr(shared, "discover", lambda: stores.memory)
    yield server
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "rows", "key"), [
    ("read_history", "entries", "id"), ("read_shared_memory", "facts", "id"), ("claim_lookup", "claims", "key")])
async def test_the_evaluation_ranks_as_the_tool_answers(served, stores, name, rows, key):
    """The tool's handler puts the search together from the same calls; when that changes, this fails
    and the evaluation has to follow."""
    names = {**{entry: row for row, entry in stores.entry_ids.items()}, **stores.fact_ids,
             **{claim: row for row, claim in stores.claim_keys.items()}}
    search = corpus.SEARCHES[name](stores)
    asked = [question for question in stores.questions if question["search"] == name][::4]
    assert len(asked) > 10
    for question in asked:
        answer = json.loads(await getattr(served, name)(query=question["query"], limit=10))
        assert tuple(names[row[key]] for row in answer[rows]) == search(question["query"]).rows, question["id"]


def test_the_notes_of_another_project_stay_out_of_every_answer(measured, stores):
    hidden = {row["id"] for row in stores.corpus["memory"] if row["places"] == ["claude-other"]}
    assert hidden and not any(hidden.intersection(answer.rows) for answer in measured.answers.values())


# --- the command ------------------------------------------------------------------------------------------


def test_the_command_prints_the_report_and_fails_when_a_number_is_worse(measured, monkeypatch, capsys):
    monkeypatch.setattr(run_search, "run", lambda: measured)
    assert run_search.main([]) == 0
    printed = capsys.readouterr()
    assert printed.out == run_search.REPORT.read_text(encoding="utf-8") and not printed.err
    strict = run_search.read_thresholds()
    strict["searches"]["claim_lookup"]["all"]["recall_at_5"] = 1.0
    monkeypatch.setattr(run_search, "read_thresholds", lambda: strict)
    assert run_search.main(["--json"]) == 1
    printed = capsys.readouterr()
    found = json.loads(printed.out)
    assert found["searches"]["read_history"]["all"]["recall_at_5"]["questions"] == 98
    assert len(found["questions"]) == len(corpus.rows("queries"))
    assert printed.err.startswith("claim_lookup, all: recall_at_5 is ")


def test_the_baseline_command_writes_the_report_and_the_thresholds(measured, monkeypatch, tmp_path):
    shutil.copytree(corpus.DATA, tmp_path / "data")
    monkeypatch.setattr(run_search, "run", lambda: measured)
    monkeypatch.setattr(run_search, "REPORT", tmp_path / "report.md")
    monkeypatch.setattr(run_search.corpus, "DATA", tmp_path / "data")
    assert run_search.main(["--baseline", "0123abcd"]) == 0
    assert "on dev `0123abcd`" in (tmp_path / "report.md").read_text(encoding="utf-8")
    written = json.loads((tmp_path / "data" / run_search.THRESHOLDS).read_text(encoding="utf-8"))
    assert written["measured_on"] == "0123abcd"
    assert written["searches"] == run_search.read_thresholds()["searches"]


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="eval.sh is a POSIX script")
def test_the_evaluation_has_a_command_of_its_own(tmp_path):
    """It needs neither the `datasets` extra nor a download, unlike its neighbours in eval.sh."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "eval.sh", tmp_path / "scripts")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\necho "ran: $*"\n', encoding="utf-8")
    python.chmod(0o755)

    def call(*args):
        return subprocess.run(["bash", str(tmp_path / "scripts" / "eval.sh"), *args], capture_output=True, text=True,
                              check=True, timeout=60).stdout
    assert call("search", "--json") == "ran: -m evals.runners.run_search --json\n"
    assert "search [args]" in call("help")


@pytest.mark.skipif(not (ROOT / ".git").exists() or not shutil.which("git"), reason="needs a git checkout")
def test_git_keeps_the_report_and_ignores_the_private_questions():
    def ignored(path):
        return subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT, timeout=60).returncode == 0
    assert not ignored("evals/reports/search_baseline.md")
    assert not any(ignored(f"evals/datasets/search/{path.name}") for path in corpus.DATA.iterdir())
    assert ignored("evals/datasets/_search_private.jsonl")

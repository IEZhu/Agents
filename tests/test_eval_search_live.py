"""``./scripts/eval.sh search --live``: the owner's questions against the owner's stores, here temporary
ones, and not a word of either in what comes out (evals/runners/_search_live.py)."""
from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace

import numpy as np
import pytest

from evals.runners import _search_corpus as corpus, _search_live as live, run_search
from src.engine import config, embedder as engine_embedder
from src.memory import shared
from src.memory.history import HistoryStore

# Everything a live answer may hold in a string: an id of an entry, a fact, a claim or a question, and
# the names of searches, metrics and states that this repository defines.
ALLOWED = re.compile(r"[0-9a-f]{12}|[0-9a-f]{16}|[hmc]q-\d{3}|[a-z_]+(?:_at_\d+|_in_\d+)?")


def strings(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from strings(inner)
    elif isinstance(value, str):
        yield value


class Owner:
    """A machine with the corpus as its owner's history, notes and claims, and their questions in a file."""

    def __init__(self, root):
        self.stores = corpus.Stores(root / "machine")
        self.workspace = self.stores.project
        ids = {**self.stores.entry_ids, **{row: fact for fact, row in self.stores.fact_ids.items()},
               **self.stores.claim_keys}
        self.names = {stored: row for row, stored in ids.items()}
        self.questions = root / "_search_private.jsonl"
        self.asked = self.stores.questions[::5]
        rows = [{"id": question["id"], "search": question["search"], "query": question["query"],
                 "expected": [ids[one] for one in question["expected"]]} for question in self.asked]
        self.questions.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                                  encoding="utf-8")
        self.entries = len(self.stores.corpus["history"])
        self.chunks = len(shared.documents_of(shared.collect(self.stores.memory).facts.values()))
        self.embedded = 0  # documents the model was asked for
        self.memory_index = root / "installed" / "memory"

    def embed_texts(self, texts):
        self.embedded += len(texts)
        return self.stores.vectors.embed_texts(texts)

    @property
    def embedder(self):
        # The installed index is labelled with the fingerprint the engine computes, as in the service.
        return SimpleNamespace(embed_query=self.stores.vectors.embed_query, embed_texts=self.embed_texts,
                               fingerprint=engine_embedder.model_fingerprint)

    def run(self):
        return live.run(self.questions, self.workspace, embedder=self.embedder, clients=self.stores.memory,
                        memory_index=self.memory_index)

    def install_indexes(self, service_state):
        key = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        history = service_state / "history" / key
        HistoryStore(str(self.workspace / "history.md"), str(history)).ensure_index(self.embed_texts)
        index = shared.SharedMemoryIndex(str(self.memory_index), embed_texts=self.embed_texts,
                                         fingerprint=engine_embedder.model_fingerprint, busy=lambda: False)
        index.refresh(shared.documents_of(shared.collect(self.stores.memory).facts.values()))
        index.join()
        return [path for directory in (history, self.memory_index) for path in directory.iterdir()
                if path.suffix != ".lock"]


@pytest.fixture
def owner(tmp_path):
    return Owner(tmp_path)


def test_a_live_run_ranks_as_the_evaluation_and_writes_ids_ranks_and_index_states(owner):
    found = owner.run()
    searches = {name: factory(owner.stores) for name, factory in corpus.SEARCHES.items()}
    assert [row["id"] for row in found["questions"]] == [question["id"] for question in owner.asked]
    for question, row in zip(owner.asked, found["questions"]):
        rows = [owner.names[one] for one in row["rows"]]
        assert tuple(rows) == searches[question["search"]](question["query"]).rows, question["id"]
        assert {owner.names[one]: rank for one, rank in row["ranks"].items()} == {
            one: rows.index(one) + 1 if one in rows else None for one in question["expected"]}
    assert found["summary"]["read_history"]["recall_at_5"]["questions"] == sum(
        question["search"] == "read_history" and bool(question["expected"]) for question in owner.asked)
    assert found["index"] == {"read_history": {"entries": owner.entries, "with_a_vector": 0},
                              "read_shared_memory": {"chunks": owner.chunks, "with_a_vector": 0},
                              "claim_lookup": {"claims": len(owner.stores.corpus["claims"])}}


def test_a_live_run_writes_no_text(owner):
    texts = list(strings(owner.run()))
    assert len(texts) > 200
    assert [text for text in texts if not ALLOWED.fullmatch(text)] == []


def test_installed_indexes_are_used_and_left_as_they_are(owner, service_state_dir):
    files = owner.install_indexes(service_state_dir)
    before = {path: path.read_bytes() for path in files}
    assert len(before) >= 4 and owner.embedded == owner.entries + owner.chunks
    owner.embedded = 0
    found = owner.run()
    assert found["index"]["read_history"] == {"entries": owner.entries, "with_a_vector": owner.entries}
    assert found["index"]["read_shared_memory"] == {"chunks": owner.chunks, "with_a_vector": owner.chunks}
    assert owner.embedded == 0
    assert {path: path.read_bytes() for path in files} == before


@pytest.mark.parametrize("place", ["service", "slot", "workspace", "named"])
def test_the_history_index_is_found_wherever_a_server_keeps_it(owner, service_state_dir, tmp_path, monkeypatch, place):
    monkeypatch.setattr(config, "INSTALL_DATA_DIR", str(tmp_path / "installation"))
    monkeypatch.delenv("AGENTS_DERIVED_DIR", raising=False)
    base = {"service": service_state_dir / "history", "slot": tmp_path / "installation" / "stdio" / "1",
            "workspace": owner.workspace / "data" / "memory", "named": tmp_path / "derived"}[place]
    if place == "named":
        monkeypatch.setenv("AGENTS_DERIVED_DIR", str(base))
    key = hashlib.sha256(str(owner.workspace).encode()).hexdigest()
    HistoryStore(str(owner.workspace / "history.md"), str(base / key)).ensure_index(owner.embed_texts)
    assert owner.run()["index"]["read_history"] == {"entries": owner.entries, "with_a_vector": owner.entries}


def test_an_index_of_another_model_counts_as_none(owner, service_state_dir, monkeypatch):
    owner.install_indexes(service_state_dir)
    monkeypatch.setattr(engine_embedder, "_model_fingerprint", "another-model")
    assert owner.run()["index"]["read_history"] == {"entries": owner.entries, "with_a_vector": 0}


def test_a_note_written_while_the_run_goes_on_is_searched_with_its_vector(owner):
    """The owner's other sessions keep writing notes; an index that lacks one is no reason to stop."""
    def vector(text):
        return np.eye(8, dtype=np.float32)[len(text) % 8]
    index = shared.SharedMemoryIndex(str(owner.memory_index), embed_query=vector, busy=lambda: False,
                                     embed_texts=lambda texts: np.array([vector(text) for text in texts]),
                                     fingerprint=lambda: "a model")
    search = corpus.memory_facts(owner.workspace, owner.stores.memory, index, now=corpus.NOW)
    assert search("lighthouse lantern")
    note = owner.stores.memory[0].path / "memory" / "new.md"
    note.write_text("A lighthouse lantern needs oil.\n", encoding="utf-8")
    assert search("lighthouse lantern")[0]["match"]["semantic"]


@pytest.mark.parametrize(("line", "rule"), [
    ("the secret plan", "is not JSON"), ('["the secret plan"]', "not an object"),
    ('{"id": "the secret plan"}', "id is 1 to 40"),
    ('{"id": "q1", "search": "the secret plan"}', "search is one of"),
    ('{"id": "q1", "search": "claim_lookup", "query": " "}', "query is a text"),
    ('{"id": "q1", "search": "claim_lookup", "query": "a", "expected": ["the secret plan"]}', "expected is a list")])
def test_a_malformed_question_is_named_by_its_line(tmp_path, line, rule):
    path = tmp_path / "questions.jsonl"
    path.write_text("\n" + line + "\n", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        live.questions(path)
    assert "line 2 " in str(raised.value) and rule in str(raised.value) and "secret" not in str(raised.value)


def test_a_question_cannot_bring_a_text_of_its_own_into_the_output(owner):
    row = json.loads(owner.questions.read_text(encoding="utf-8").splitlines()[0])
    owner.questions.write_text(json.dumps({**row, "language": "the secret plan", "class": "the secret plan"}) + "\n",
                               encoding="utf-8")
    assert "secret" not in json.dumps(owner.run())


@pytest.fixture
def command(owner, monkeypatch):
    """The command on the owner's machine."""
    monkeypatch.setattr(live, "_embedder", lambda: owner.embedder)
    monkeypatch.setattr(shared, "discover", lambda: owner.stores.memory)
    return lambda: run_search.main(["--live", "--questions", str(owner.questions), "--workspace", str(owner.workspace)])


def test_the_command_prints_what_the_run_found(command, capsys):
    assert command() == 0
    printed = capsys.readouterr()
    assert set(json.loads(printed.out)) == {"index", "questions", "summary"} and printed.err == ""


@pytest.mark.parametrize(("search", "kind"), [("read_history", "ValueError"), ("read_shared_memory", "RuntimeError")])
def test_a_failure_tells_its_kind_and_no_text(owner, command, monkeypatch, capsys, caplog, search, kind):
    """An error can quote an entry. Shared memory catches it and writes it into the log instead."""
    def broken(text):
        raise ValueError(f"cannot embed {text}")
    monkeypatch.setattr(owner.stores.vectors, "embed_query", broken)
    lines = owner.questions.read_text(encoding="utf-8").splitlines(keepends=True)
    owner.questions.write_text("".join(line for line in lines if json.loads(line)["search"] == search),
                               encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        command()
    assert str(raised.value) == f"the live run failed: {kind}"
    printed = capsys.readouterr()
    assert printed.out == printed.err == "" and not caplog.records


def test_the_questions_are_read_from_the_private_file(monkeypatch):
    asked = []
    monkeypatch.setattr(live, "run", lambda path, workspace: asked.append(path) or {})
    assert run_search.main(["--live"]) == 0
    assert asked == [corpus.DATA.parent / "_search_private.jsonl"]  # test_eval_search.py: Git ignores it

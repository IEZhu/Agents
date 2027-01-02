"""The synthetic corpus of the search evaluation, in the stores that the three searches read.

``Stores`` writes ``evals/datasets/search`` into an empty directory: a journal and a claims store
through their own writers, and the memory directories of two clients. ``SEARCHES`` then calls each
search as its MCP tool does and answers with the corpus' ids.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable

import yaml

from evals.metrics.search import DEPTH, Answer
from evals.runners import _recorded_vectors as recorded
from src.claims.store import ClaimStore, claim_key
from src.memory import entry_actuality, native, shared
from src.memory.history import HistoryEntry, HistoryReader, HistoryStore, HistoryWriter

DATA = Path(__file__).resolve().parents[1] / "datasets" / "search"
STORES = {"read_history": "history", "read_shared_memory": "memory", "claim_lookup": "claims"}
# The evening after the corpus' last entry: the clock every question is asked at.
NOW = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc).timestamp()

Search = Callable[[str], Answer]


def rows(name: str, directory: Path = DATA) -> list[dict]:
    text = (directory / f"{name}.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def version(directory: Path = DATA) -> str:
    """The version of the data: a digest of the corpus and the questions."""
    digest = hashlib.sha256()
    for name in (*STORES.values(), "queries"):
        digest.update((directory / f"{name}.jsonl").read_text(encoding="utf-8").encode("utf-8"))
    return digest.hexdigest()[:12]


def groups(corpus: dict[str, list[dict]]) -> dict[str, str]:
    """Every entry that says again what another one said, under the id of that one."""
    return {row["id"]: row["repeats"] for kind in corpus.values() for row in kind if "repeats" in row}


def _seconds(value: str) -> float:
    moment = datetime.fromisoformat(value)
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


class Stores:
    """The corpus on disk below ``root``, and ``vectors`` (``RecordedVectors`` or ``Recorder``)."""

    def __init__(self, root: Path, vectors=None, directory: Path = DATA):
        root = root.resolve()  # as the servers spell a workspace, which names a project's memory directory
        self.corpus = {name: rows(name, directory) for name in STORES.values()}
        self.questions = rows("queries", directory)
        self.vectors = vectors or recorded.RecordedVectors(recorded.read(directory), self.name_of)
        self.project = root / "project"
        self.project.mkdir(parents=True)
        self.entry_ids = {row["id"]: hashlib.sha256(row["id"].encode()).hexdigest()[:12]
                          for row in self.corpus["history"]}
        self.fact_ids: dict[str, str] = {}
        self.claim_keys = {row["id"]: claim_key(row["subject"], row["claim"]) for row in self.corpus["claims"]}
        self.index_directory = root / "index"
        self._write_history()
        self._write_memory(root)
        self._write_claims()

    def name_of(self, text: str) -> str:
        """The id of the question or the entry that ``text`` comes from, for an error message."""
        for question in self.questions:
            if question["query"] == text:
                return question["id"]
        for row in self.corpus["history"]:
            if row["outcome"] in text:
                return row["id"]
        for row in self.corpus["memory"]:
            if row["name"] in text:
                return row["id"]
        return f"a text of {len(text)} characters that is not in the corpus"

    def _write_history(self) -> None:
        # No rotation: an archive is outside the index a search ranks.
        writer = HistoryWriter(str(self.project / "history.md"), rotation_kb=1_000_000)
        for row in self.corpus["history"]:
            replaced = [self.entry_ids[row["supersedes"]]] if "supersedes" in row else []
            metadata = {entry_actuality.KEY: {"supersedes": replaced}} if replaced else None
            writer.append_existing(HistoryEntry(self.entry_ids[row["id"]], row["at"], row["intent"], row["action"],
                                                row["outcome"], row.get("files", []), row["tags"], metadata))

    def _write_memory(self, root: Path) -> None:
        claude, codex = root / "claude", root / "codex"
        directories = {"claude-user": claude / "memory", "codex": codex / native.CODEX_MEMORY_DIRS[0],
                       "claude-project": claude / "projects" / native.project_name(self.project) / "memory",
                       "claude-other": claude / "projects" / "another-project" / "memory"}
        files = {row["id"]: row["file"] for row in self.corpus["memory"]}
        for row in self.corpus["memory"]:
            about = {"type": row["type"], "modified": row["modified"]}
            if "supersedes" in row:
                about["supersedes"] = files[row["supersedes"]]
            head = yaml.safe_dump({"name": row["name"], "description": row["description"], "metadata": about},
                                  allow_unicode=True, sort_keys=False)
            data = f"---\n{head}---\n{row['body']}\n".encode("utf-8")
            self.fact_ids[hashlib.sha256(data).hexdigest()[:12]] = row["id"]
            for place in row["places"]:
                directories[place].mkdir(parents=True, exist_ok=True)
                path = directories[place] / row["file"]
                path.write_bytes(data)
                os.utime(path, (_seconds(row["modified"]),) * 2)
        self.memory = [native.Store(claude, "claude", "~/.claude"), native.Store(codex, "codex", "~/.codex")]

    def _write_claims(self) -> None:
        for row in self.corpus["claims"]:
            at = _seconds(row["at"])
            ClaimStore(self.project, clock=lambda: at).record(
                subject=row["subject"], claim=row["claim"], verdict=row["verdict"], level=row["level"],
                evidence=row["evidence"],
                supersedes=self.claim_keys[row["supersedes"]] if "supersedes" in row else None)


# --- the three searches, called as their tools call them ---------------------------------------------


def history_rows(project: Path, index: Path, embedder) -> Callable[[str], list[str]]:
    """Entry ids as ``read_history(query=...)`` ranks them: by the whole index, then with the copies of a
    turn folded and a replacement above what it replaces."""
    journal, archive = str(project / "history.md"), str(project / "history")
    store, reader = HistoryStore(journal, str(index), archive_dir=archive), HistoryReader(journal, archive)

    def search(query: str) -> list[str]:
        found = store.search(query, limit=entry_actuality.WHOLE_INDEX, embed_query=embedder.embed_query,
                             embed_texts=embedder.embed_texts)
        entries, unmatched = entry_actuality.evidence(found, reader.search_entries())
        found = entry_actuality.arrange(found, entry_actuality.replacements(entries),
                                        turns=entry_actuality.turn_keys(entries), apart=unmatched)
        return [row["id"] for row in found[:DEPTH]]
    return search


def memory_facts(project: Path, clients: list[native.Store], index: shared.SharedMemoryIndex, *,
                 now: float) -> Callable[..., list[dict]]:
    """A page of the facts that ``read_shared_memory(query=..., limit=..., offset=...)`` lists for ``project``,
    once every note has its vectors."""
    index.refresh(shared.documents_of(shared.collect(clients).facts.values()))
    index.join()

    def search(query: str, limit: int = DEPTH, offset: int = 0) -> list[dict]:
        for _ in range(2):
            payload = shared.read(root=project, query=query, limit=limit, offset=offset, stores=clients,
                                  index=index, now=now)
            state = payload["index"]
            if state["covered"] == state["total"]:
                break
            index.join()  # a note changed since the index was built, and this read began to embed it
        if state["covered"] != state["total"] or "semantic_error" in state or "omitted" in payload:
            raise RuntimeError("shared memory was not searched whole")
        return payload["facts"]
    return search


def claim_rows(project: Path, *, now: float) -> Callable[[str], list[str]]:
    """Claim keys as ``claim_lookup(query=...)`` lists them: those that contain the text, newest verdict first."""
    store = ClaimStore(project)
    return lambda query: [claim.key for claim, _ in store.search(query=query, now=now)[:DEPTH]]


def _answers(search: Callable[[str], list[str]], names: dict[str, str]) -> Search:
    def answer(query: str) -> Answer:
        found = search(query)
        return Answer(tuple(names[one] for one in found), not found)
    return answer


def read_history(stores: Stores) -> Search:
    return _answers(history_rows(stores.project, stores.index_directory / "history", stores.vectors),
                    {entry: row for row, entry in stores.entry_ids.items()})


def _memory(stores: Stores) -> Callable[..., list[dict]]:
    index = shared.SharedMemoryIndex(str(stores.index_directory / "memory"), embed_texts=stores.vectors.embed_texts,
                                     embed_query=stores.vectors.embed_query, fingerprint=recorded.fingerprint,
                                     busy=lambda: False)
    search = memory_facts(stores.project, stores.memory, index, now=NOW)
    stores.vectors.check()  # the build and the search report an embedder's error and go on without vectors

    def facts(query: str, **page: int) -> list[dict]:
        try:
            return search(query, **page)
        finally:
            stores.vectors.check()
    return facts


def read_shared_memory(stores: Stores) -> Search:
    facts = _memory(stores)
    return _answers(lambda query: [fact["id"] for fact in facts(query)], stores.fact_ids)


def memory_rankers(stores: Stores) -> dict[str, Search]:
    """Shared memory's two rankings before they are fused, as its answer states them in ``match``."""
    facts = _memory(stores)

    @lru_cache(maxsize=None)
    def whole(query: str) -> list[dict]:
        """Every page: a fact that one ranking puts first can stand anywhere in the fused one."""
        size = 30  # as many as one answer of the tool holds without leaving the last ones out
        pages = [facts(query, limit=size)]
        while len(pages[-1]) == size:
            pages.append(facts(query, limit=size, offset=size * len(pages)))
        return [fact for page in pages for fact in page]

    def ranker(kind: str) -> Search:
        def ranked(query: str) -> list[str]:
            found = [fact for fact in whole(query) if fact["match"][kind]]
            return [fact["id"] for fact in sorted(found, key=lambda fact: fact["match"][kind]["rank"])[:DEPTH]]
        return _answers(ranked, stores.fact_ids)
    return {"words alone": ranker("lexical"), "vectors alone": ranker("semantic")}


def claim_lookup(stores: Stores) -> Search:
    return _answers(claim_rows(stores.project, now=NOW), {key: row for row, key in stores.claim_keys.items()})


# What a run measures, by the search whose questions it is asked. Another search over the same
# stores is measured by passing its own factory under these names.
SEARCHES: dict[str, Callable[[Stores], Search]] = {
    "read_history": read_history, "read_shared_memory": read_shared_memory, "claim_lookup": claim_lookup}


__all__ = ["DATA", "NOW", "SEARCHES", "STORES", "Search", "Stores", "claim_lookup", "claim_rows", "groups",
           "history_rows", "memory_facts", "memory_rankers", "read_history", "read_shared_memory", "rows", "version"]

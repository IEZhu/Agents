"""The owner's own questions against the owner's own stores, without a word of either in the output.

The searches are those of the evaluation. They run on copies of the installed indexes in a temporary
directory that is removed at the end, so a run embeds only what the installation has not embedded and
leaves its indexes as they are. What comes back holds ids, ranks, counts and index states.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

from evals.metrics.search import Answer, judged, summarize
from evals.runners._search_corpus import STORES, claim_rows, history_rows, memory_facts
from src import actuality
from src.claims.store import ClaimStore
from src.file_lock import file_lock
from src.memory import history as journal, shared
from src.memory.config import HISTORY_VECTOR_STORE_NAME

QUESTION_ID = re.compile(r"[A-Za-z0-9._-]{1,40}")
# A journal entry's and a fact's id have 12 hexadecimal digits, a claim's key has 16.
STORED_ID = re.compile(r"[0-9a-f]{12}|[0-9a-f]{16}")


def questions(path: Path) -> list[dict]:
    """The questions of ``path``. An error names the line and the rule, never what the line holds."""
    found = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise SystemExit(f"line {number} of the questions is not JSON") from None
        problem = _problem(row)
        if problem:
            raise SystemExit(f"line {number} of the questions: {problem}")
        # One slice: a language or a class of the owner's would be their words in the output.
        found.append({"superseded": [], **row, "language": "any", "class": "any"})
    if len({row["id"] for row in found}) != len(found):
        raise SystemExit("two questions have the same id")
    return found


def _problem(row: object) -> str | None:
    if not isinstance(row, dict):
        return "it is not an object"
    if not isinstance(row.get("id"), str) or not QUESTION_ID.fullmatch(row["id"]):
        return "id is 1 to 40 letters, digits, dots, dashes or underscores"
    if row.get("search") not in STORES:
        return f"search is one of {', '.join(STORES)}"
    if not isinstance(row.get("query"), str) or not row["query"].strip():
        return "query is a text"
    for name in ("expected", "superseded"):
        ids = row.get(name, [] if name == "superseded" else None)
        if not isinstance(ids, list) or not all(isinstance(one, str) and STORED_ID.fullmatch(one) for one in ids):
            return f"{name} is a list of ids as the tool returns them"
    return None


def _embedder():
    from src.engine import embedder
    return SimpleNamespace(embed_query=embedder.embed_query, embed_texts=embedder.embed_texts,
                           fingerprint=embedder.model_fingerprint)


def _installed_history_index(workspace: Path) -> Path | None:
    """Where the servers keep this workspace's index (``HistoryStores``): the shared service in its state
    directory, a stdio server in its slot of the installation (``stdio_derived_state``), one started without
    the bootstrap in the workspace; the one saved last when several do."""
    from src.daemon.state import state_dir
    from src.engine import config
    key = hashlib.sha256(str(workspace).encode()).hexdigest()
    saved = [(path.stat().st_mtime, path.parent)
             for base in (state_dir() / "history", *(Path(config.INSTALL_DATA_DIR) / "stdio").glob("*"),
                          Path(os.environ.get("AGENTS_DERIVED_DIR", str(workspace / "data" / "memory"))))
             if (path := base / key / f"{HISTORY_VECTOR_STORE_NAME}.json").is_file()]
    return max(saved)[1] if saved else None


def _copied(source: Path | None, lock: str, target: Path) -> Path:
    """A copy of the index in ``source``, taken while nobody saves it."""
    if source is None or not source.is_dir():
        target.mkdir(parents=True)
    else:
        with file_lock(source / lock, shared=True):
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("*.lock"))
    return target


class _Machines:
    """The other machines' history as the servers merge it, read only."""

    def machines(self, history_path: str):
        from src.user_sync.history import machine_history
        return machine_history(Path(history_path).parent)


def _history_state(workspace: Path, index: Path, fingerprint: str) -> dict:
    from src.engine.vector_store import NumpyVectorStore
    entries = {entry.id for entry in
               journal.HistoryReader(str(workspace / "history.md"), str(workspace / "history")).search_entries()}
    marker = index / ".history_fingerprint"
    same = marker.is_file() and marker.read_text(encoding="utf-8").partition(":")[2] == fingerprint
    stored = NumpyVectorStore(HISTORY_VECTOR_STORE_NAME, str(index)).get(sorted(entries)).ids if same else []
    return {"entries": len(entries), "with_a_vector": len(stored)}


def run(path: Path, workspace: Path, *, embedder=None, clients=None, memory_index: Path | None = None) -> dict:
    """``{index, questions, summary}`` of the questions in ``path``; the last three arguments are for tests."""
    asked = questions(path)
    embedder = embedder or _embedder()
    workspace = workspace.resolve()
    now = actuality.clock()
    if memory_index is None:
        from src.engine import config
        memory_index = Path(config.INSTALL_DATA_DIR) / "memory"
    used = {question["search"] for question in asked}
    searches, state = {}, {}
    previous = journal.set_sync(_Machines())
    try:
        with tempfile.TemporaryDirectory(prefix="search-live-", ignore_cleanup_errors=True) as temporary:
            root = Path(temporary)
            if "read_history" in used:
                index = _copied(_installed_history_index(workspace), f".{HISTORY_VECTOR_STORE_NAME}.save.lock",
                                root / "history")
                state["read_history"] = _history_state(workspace, index, embedder.fingerprint())
                searches["read_history"] = history_rows(workspace, index, embedder)
            if "read_shared_memory" in used:
                clients = shared.discover() if clients is None else clients
                copied = _copied(memory_index, shared.SAVE_LOCK_NAME, root / "memory")
                index = shared.SharedMemoryIndex(str(copied), embed_texts=embedder.embed_texts,
                                                 embed_query=embedder.embed_query, fingerprint=embedder.fingerprint)
                documents = shared.documents_of(shared.collect(clients).facts.values())
                before = index.coverage(documents)
                state["read_shared_memory"] = {"chunks": before["total"], "with_a_vector": before["covered"]}
                facts = memory_facts(workspace, clients, index, now=now)
                searches["read_shared_memory"] = lambda query: [fact["id"] for fact in facts(query)]
            if "claim_lookup" in used:
                state["claim_lookup"] = {"claims": len(ClaimStore(workspace).claims())}
                searches["claim_lookup"] = claim_rows(workspace, now=now)
            answers = {question["id"]: tuple(searches[question["search"]](question["query"])) for question in asked}
    finally:
        journal.set_sync(previous)
    return {"index": state, "questions": [_answered(question, answers[question["id"]]) for question in asked],
            "summary": _summary(asked, answers)}


def _answered(question: dict, rows: tuple[str, ...]) -> dict:
    return {"id": question["id"], "search": question["search"], "rows": list(rows),
            "ranks": {one: rows.index(one) + 1 if one in rows else None for one in question["expected"]}}


def _summary(asked: list[dict], answers: dict[str, tuple[str, ...]]) -> dict:
    out = {}
    for search in STORES:
        cases = [judged(question, Answer(answers[question["id"]], not answers[question["id"]]), {})
                 for question in asked if question["search"] == search]
        if cases:
            out[search] = {metric: {"value": round(found.value, 4), "questions": found.questions}
                           for metric, found in summarize(cases)["all"].items()}
    return out


__all__ = ["questions", "run"]

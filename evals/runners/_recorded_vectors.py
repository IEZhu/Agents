"""Embeddings recorded once, so that the search evaluation needs no model and no network.

``vectors.npy`` holds one row per text and ``vectors.json`` the SHA-256 of each row's text, as the
model read it (after its prompt template, which differs for a question and a document), under the
fingerprint of the embedding contract. A text or a contract they do not hold stops the run: a
search that quietly lost one vector would be measured on another corpus.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Iterable, Mapping

import numpy as np

from src.engine.embedding_prompts import MAX_INPUT_TOKENS, as_passage, as_query, pinned_revision, templates
from src.engine.fingerprint import PREPROCESSING
from src.engine.onnx_embedding import EMBEDDING_CONTRACT
from src.model_migration import DEFAULT_MODEL

VECTORS, KEYS = "vectors.npy", "vectors.json"
RECORD = "./scripts/eval.sh search --record"
# Half precision: half the size of what the model returns, and ``run_search.record`` refuses to store
# vectors whose rounding changes any number.
STORED = np.dtype("<f2")


class MissingVector(RuntimeError):
    """A text the searches embed has no recorded vector, or the vectors belong to another contract."""


def contract() -> dict:
    """What decides a text's vector: the repository's default model, never this machine's choice of one.

    ``src.engine.fingerprint`` also counts the ONNX Runtime version, because an installed index is
    cheap to rebuild. Here every release of it would stop CI without a change in this repository, so
    the version that recorded the vectors is only noted beside them.
    """
    return {"model": DEFAULT_MODEL, "revision": pinned_revision(DEFAULT_MODEL), "preprocessing": PREPROCESSING,
            "prompts": list(templates(DEFAULT_MODEL)), "max_input_tokens": MAX_INPUT_TOKENS,
            "embedding_contract": EMBEDDING_CONTRACT}


def fingerprint() -> str:
    return hashlib.sha256(json.dumps(contract(), sort_keys=True).encode()).hexdigest()


def _key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RecordedVectors:
    """The two functions a search takes to embed, answered from ``vectors`` (text key -> vector).

    ``name`` turns a text into the id the error shows. The first miss is kept in ``missed``: shared
    memory catches what its embedder raises and goes on without vectors, so a caller checks it.
    """

    def __init__(self, vectors: Mapping[str, np.ndarray], name: Callable[[str], str]):
        self._vectors, self._name = vectors, name
        self.missed: MissingVector | None = None

    def embed_query(self, text: str) -> np.ndarray:
        return self._vector(text, as_query(DEFAULT_MODEL, text))

    def embed_texts(self, texts: Iterable[str]) -> np.ndarray:
        return np.array([self._vector(text, as_passage(DEFAULT_MODEL, text)) for text in texts])

    def check(self) -> None:
        if self.missed is not None:
            raise self.missed

    def _vector(self, text: str, read: str) -> np.ndarray:
        vector = self._vectors.get(_key(read))
        if vector is None:
            self.missed = self.missed or MissingVector(
                f"{self._name(text)} has no recorded vector; record it with: {RECORD}")
            raise self.missed
        return vector


class Recorder:
    """The same two functions over the real model, keeping every vector they returned."""

    def __init__(self):
        from src.engine import config, embedder
        if config.EMBEDDING_MODEL != DEFAULT_MODEL:
            raise SystemExit(f"vectors are recorded with the default model {DEFAULT_MODEL}, and this "
                             f"environment sets EMBEDDING_MODEL={config.EMBEDDING_MODEL}")
        self._query, self._texts = embedder.embed_query, embedder.embed_texts
        self.vectors: dict[str, np.ndarray] = {}

    def embed_query(self, text: str) -> np.ndarray:
        key = _key(as_query(DEFAULT_MODEL, text))
        if key not in self.vectors:
            self.vectors[key] = np.asarray(self._query(text), dtype=np.float32)
        return self.vectors[key]

    def embed_texts(self, texts: Iterable[str]) -> np.ndarray:
        texts = list(texts)
        keys = [_key(as_passage(DEFAULT_MODEL, text)) for text in texts]
        new = [index for index, key in enumerate(keys) if key not in self.vectors]
        if new:
            for index, vector in zip(new, self._texts([texts[index] for index in new]), strict=True):
                self.vectors[keys[index]] = np.asarray(vector, dtype=np.float32)
        return np.array([self.vectors[key] for key in keys])

    def check(self) -> None:
        """A model answers every text."""


def write(directory: Path, vectors: Mapping[str, np.ndarray]) -> None:
    from importlib.metadata import version
    keys = sorted(vectors)
    np.save(directory / VECTORS, np.array([vectors[key] for key in keys], dtype=STORED), allow_pickle=False)
    described = {"fingerprint": fingerprint(), "contract": contract(), "onnxruntime": version("onnxruntime"),
                 "texts": keys}
    (directory / KEYS).write_text(json.dumps(described, indent=1) + "\n", encoding="utf-8", newline="\n")


def read(directory: Path) -> dict[str, np.ndarray]:
    described = json.loads((directory / KEYS).read_text(encoding="utf-8"))
    if described["fingerprint"] != fingerprint():
        raise MissingVector("the recorded vectors belong to another embedding contract than this "
                            f"repository's; record them again with: {RECORD}")
    matrix = np.load(directory / VECTORS, allow_pickle=False).astype(np.float32)
    return dict(zip(described["texts"], matrix, strict=True))


__all__ = ["KEYS", "MissingVector", "RECORD", "RecordedVectors", "Recorder", "STORED", "VECTORS", "contract",
           "fingerprint", "read", "write"]

"""Append-only per-workspace domain and research graphs.

One JSON line per event in ``<workspace>/data/graphs/<key>.jsonl``, where ``key`` is the
first 16 hexadecimal characters of the SHA-256 of ``graph_id``. State is never persisted
separately: it is folded from the event log on every read. All events of one ``apply``
batch carry the batch's final revision (``commit``), so a torn write applies none of them.

Unlike a work map (a finite per-task DAG with fixed execution statuses), a domain graph
holds subject-matter knowledge across tasks and sessions:
- Two-layer schema: fixed epistemic core (state, verification level V0..V4, claim link,
  provenance refs, aliases) plus a bot-declared ontology (up to 12 node types and 12 edge
  types, optional starter presets, cyclic networks or strict DAGs).
- Staged proposals: delegated workers submit validated graph patches bound to their
  ``contract_revision`` / ``workmap`` node without mutating canonical nodes directly; the
  parent reviews compact diffs and accepts or rejects them.
- Cross-graph links: immutable references (``workmap:<task>/<node>[@<sha>]``,
  ``claim:<16hex>``, ``artifact:...``, ``decision:<key>``, ``graph:<id>/<node>``) and
  explicit ``link_workmap`` records without cross-file write transactions.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import unicodedata
import uuid
from typing import Callable

from src import graph_storage, safe_store
from src.safe_store import StoreError

FORMAT_VERSION = 1
MAX_STORE_BYTES = 20 * 1024 * 1024
DIRECTORY = ("data", "graphs")
MAX_OPS = 50
LIST_LIMIT = 40
MAX_NODE_TYPES = 12
MAX_EDGE_TYPES = 12
MAX_NODES = 2_000
MAX_EDGES = 6_000
MAX_PROPOSALS_OPEN = 50
TITLE_MAX = 120
SUMMARY_MAX = 300
REASON_MAX = 300
ATTRS_MAX = 12
ATTR_KEY_MAX = 40
ATTR_VALUE_MAX = 120
ALIASES_MAX = 8
ALIAS_MAX = 80
REFS_MAX = 12
REF_MAX = 300
TARGETS_MAX = 25

GRAPH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
NODE_ID = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,38}[a-z0-9])?")
TYPE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
ATTR_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,39}")
PROPOSAL_ID = re.compile(r"p-[0-9a-f]{8,16}")
GRAPH_FILE = re.compile(r"[0-9a-f]{16}\.jsonl")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
CLAIM_KEY = re.compile(r"[0-9a-f]{16}")
HEX_SHA = re.compile(r"[0-9a-f]{12,64}")
WORKMAP_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
WORKMAP_NODE_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
WORKMAP_REF = re.compile(
    r"^workmap:([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})/([a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?)(?:@([0-9a-f]{12,64}))?$"
)
GRAPH_REF = re.compile(
    r"^graph:([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})/([a-z0-9](?:[a-z0-9_-]{0,38}[a-z0-9])?)$"
)
CLAIM_REF = re.compile(r"^claim:([0-9a-f]{16})$")
DECISION_REF = re.compile(r"^decision:([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})$")
PLAIN_REF_PREFIXES = ("workmap:", "claim:", "artifact:", "artifact://", "decision:", "graph:",
                      "https://", "http://", "doi:", "pmid:", "nct:", "isrctn:", "actrn:",
                      "arxiv:", "commit:", "file:")

TOPOLOGIES = ("network", "dag", "causal")
NODE_ROLES = ("concept", "entity", "mechanism", "hypothesis", "evidence", "intervention",
              "observation", "question", "risk", "decision")
POLARITIES = ("positive", "negative", "neutral")
EDGE_STYLES = ("solid", "dashed", "dotted")
EPISTEMIC_STATES = ("proposed", "open", "supported", "contested", "refuted", "superseded", "archived")
LEVELS = ("V0", "V1", "V2", "V3", "V4")
LINK_RELATIONS = ("investigates", "produces", "verifies", "governs")
PROPOSAL_STATUSES = ("pending", "accepted", "rejected")

SCHEMA_PRESETS: dict[str, dict] = {
    "research": {
        "topology": "network",
        "node_types": {
            "entity": {"label": "Entity", "role": "entity"},
            "mechanism": {"label": "Mechanism", "role": "mechanism"},
            "hypothesis": {"label": "Hypothesis", "role": "hypothesis"},
            "evidence": {"label": "Evidence", "role": "evidence"},
            "intervention": {"label": "Intervention", "role": "intervention"},
            "observation": {"label": "Observation", "role": "observation"},
            "question": {"label": "Question", "role": "question"},
            "gap": {"label": "Gap", "role": "risk"},
        },
        "edge_types": {
            "supports": {"label": "Supports", "polarity": "positive", "directed": True, "style": "solid"},
            "refutes": {"label": "Refutes", "polarity": "negative", "directed": True, "style": "dashed"},
            "activates": {"label": "Activates", "polarity": "positive", "directed": True, "style": "solid"},
            "inhibits": {"label": "Inhibits", "polarity": "negative", "directed": True, "style": "dashed"},
            "causes": {"label": "Causes", "polarity": "positive", "directed": True, "style": "solid"},
            "correlates": {"label": "Correlates", "polarity": "neutral", "directed": False, "style": "dotted"},
            "targets": {"label": "Targets", "polarity": "neutral", "directed": True, "style": "solid"},
            "depends_on": {"label": "Depends on", "polarity": "neutral", "directed": True, "style": "solid"},
            "part_of": {"label": "Part of", "polarity": "neutral", "directed": True, "style": "dotted"},
            "answers": {"label": "Answers", "polarity": "positive", "directed": True, "style": "solid"},
        },
    },
    "causal": {
        "topology": "network",
        "node_types": {
            "factor": {"label": "Factor", "role": "entity"},
            "mechanism": {"label": "Mechanism", "role": "mechanism"},
            "outcome": {"label": "Outcome", "role": "observation"},
            "intervention": {"label": "Intervention", "role": "intervention"},
            "confounder": {"label": "Confounder", "role": "risk"},
            "assumption": {"label": "Assumption", "role": "hypothesis"},
            "question": {"label": "Question", "role": "question"},
        },
        "edge_types": {
            "causes": {"label": "Causes", "polarity": "positive", "directed": True, "style": "solid"},
            "inhibits": {"label": "Inhibits", "polarity": "negative", "directed": True, "style": "dashed"},
            "amplifies": {"label": "Amplifies", "polarity": "positive", "directed": True, "style": "solid"},
            "confounds": {"label": "Confounds", "polarity": "neutral", "directed": True, "style": "dotted"},
            "mitigates": {"label": "Mitigates", "polarity": "negative", "directed": True, "style": "dashed"},
            "depends_on": {"label": "Depends on", "polarity": "neutral", "directed": True, "style": "solid"},
            "correlates": {"label": "Correlates", "polarity": "neutral", "directed": False, "style": "dotted"},
        },
    },
    "argument": {
        "topology": "dag",
        "node_types": {
            "thesis": {"label": "Thesis", "role": "hypothesis"},
            "claim": {"label": "Claim", "role": "concept"},
            "evidence": {"label": "Evidence", "role": "evidence"},
            "rebuttal": {"label": "Rebuttal", "role": "risk"},
            "assumption": {"label": "Assumption", "role": "hypothesis"},
            "question": {"label": "Question", "role": "question"},
        },
        "edge_types": {
            "supports": {"label": "Supports", "polarity": "positive", "directed": True, "style": "solid"},
            "refutes": {"label": "Refutes", "polarity": "negative", "directed": True, "style": "dashed"},
            "qualifies": {"label": "Qualifies", "polarity": "neutral", "directed": True, "style": "dotted"},
            "assumes": {"label": "Assumes", "polarity": "neutral", "directed": True, "style": "dashed"},
            "answers": {"label": "Answers", "polarity": "positive", "directed": True, "style": "solid"},
        },
    },
    "architecture": {
        "topology": "network",
        "node_types": {
            "system": {"label": "System", "role": "entity"},
            "component": {"label": "Component", "role": "entity"},
            "interface": {"label": "Interface", "role": "concept"},
            "invariant": {"label": "Invariant", "role": "hypothesis"},
            "constraint": {"label": "Constraint", "role": "concept"},
            "risk": {"label": "Risk", "role": "risk"},
            "decision": {"label": "Decision", "role": "decision"},
            "question": {"label": "Question", "role": "question"},
        },
        "edge_types": {
            "depends_on": {"label": "Depends on", "polarity": "neutral", "directed": True, "style": "solid"},
            "calls": {"label": "Calls", "polarity": "neutral", "directed": True, "style": "solid"},
            "owns": {"label": "Owns", "polarity": "neutral", "directed": True, "style": "dotted"},
            "enforces": {"label": "Enforces", "polarity": "positive", "directed": True, "style": "solid"},
            "threatens": {"label": "Threatens", "polarity": "negative", "directed": True, "style": "dashed"},
            "mitigates": {"label": "Mitigates", "polarity": "positive", "directed": True, "style": "dashed"},
            "supersedes": {"label": "Supersedes", "polarity": "neutral", "directed": True, "style": "dotted"},
        },
    },
}

OPERATIONS: dict[str, set[str]] = {
    "init": {"op", "title", "summary", "preset", "topology", "node_types", "edge_types"},
    "define_node_type": {"op", "name", "label", "role", "required_attrs", "deprecated"},
    "define_edge_type": {"op", "name", "label", "polarity", "directed", "style", "deprecated"},
    "add_node": {"op", "id", "type", "title", "summary", "state", "level", "aliases", "attrs", "refs",
                 "claim_key", "allow_similar_title"},
    "update_node": {"op", "id", "type", "title", "summary", "state", "level", "reason",
                    "add_aliases", "remove_aliases", "attrs", "add_refs", "remove_refs", "claim_key",
                    "allow_similar_title"},
    "merge_nodes": {"op", "source", "target", "reason"},
    "add_edge": {"op", "from", "to", "type", "summary", "state", "level", "refs", "claim_key", "weight"},
    "update_edge": {"op", "from", "to", "type", "summary", "state", "level", "refs",
                    "add_refs", "remove_refs", "claim_key", "weight"},
    "remove_edge": {"op", "from", "to", "type", "reason"},
    "link_workmap": {"op", "task_id", "workmap_node", "targets", "relation", "sha256"},
    "accept_proposal": {"op", "proposal_id", "note"},
    "reject_proposal": {"op", "proposal_id", "reason"},
    "archive": {"op", "reason"},
    "reopen": {"op"},
}

PROPOSAL_ALLOWED_OPS = frozenset({"add_node", "update_node", "add_edge", "update_edge", "remove_edge"})

GraphError = StoreError


def graph_key(graph_id: str) -> str:
    """File stem: 16 hex chars of SHA-256 so dots/colons never touch the filesystem."""
    return hashlib.sha256(graph_id.encode("utf-8")).hexdigest()[:16]


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_token(text: str) -> str:
    """Normalize an identifier, title or alias for duplicate detection."""
    folded = unicodedata.normalize("NFC", text).casefold()
    cleaned = re.sub(r"[^a-z0-9\u0400-\u04ff]+", " ", folded)
    return " ".join(cleaned.split())


def parse_workmap_ref(ref: str) -> tuple[str, str, str | None] | None:
    """Return ``(task_id, node_id, sha_or_None)`` for a ``workmap:`` ref, else None."""
    match = WORKMAP_REF.fullmatch(ref)
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


def parse_claim_ref(ref: str) -> str | None:
    match = CLAIM_REF.fullmatch(ref)
    return match.group(1) if match else None


def parse_graph_ref(ref: str) -> tuple[str, str] | None:
    match = GRAPH_REF.fullmatch(ref)
    return (match.group(1), match.group(2)) if match else None


def parse_decision_ref(ref: str) -> str | None:
    match = DECISION_REF.fullmatch(ref)
    return match.group(1) if match else None


def _graph_id(value: object) -> str:
    if not isinstance(value, str) or not GRAPH_ID.fullmatch(value):
        raise GraphError("invalid_request", "graph_id is 1 to 128 letters, digits, '_', '.', ':' or '-', "
                                            "starting with a letter or digit")
    return value


def _node_id(value: object, where: str) -> str:
    if not isinstance(value, str) or not NODE_ID.fullmatch(value):
        raise GraphError("invalid_request", f"{where}: node id is 1 to 40 chars of a-z, 0-9, '-' or '_', "
                                            "starting and ending with a letter or digit")
    return value


def _type_name(value: object, where: str) -> str:
    if not isinstance(value, str) or not TYPE_NAME.fullmatch(value):
        raise GraphError("invalid_request", f"{where}: type name is 1 to 32 chars starting with a-z, "
                                            "using a-z, 0-9, '-' or '_'")
    return value


def _text(where: str, value: object, limit: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise GraphError("invalid_request", f"{where} is required text")
    value = " ".join(value.split())
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise GraphError("invalid_request", f"{where} holds a character UTF-8 cannot encode") from None
    if len(value) > limit:
        raise GraphError("invalid_request", f"{where} is {len(value)} characters; at most {limit}")
    return value


def _bool_field(where: str, value: object, *, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise GraphError("invalid_request", f"{where} must be a boolean")
    return value


def _stat_entry(directory, name: str) -> os.stat_result:
    if isinstance(directory, int):
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    return os.lstat(Path(directory) / name)


def _choice(where: str, value: object, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise GraphError("invalid_request", f"{where} must be one of {', '.join(allowed)}; got {value!r}")
    return value


def _claim_key(where: str, value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.startswith("claim:"):
        value = value[6:]
    if not isinstance(value, str) or not CLAIM_KEY.fullmatch(value):
        raise GraphError("invalid_request", f"{where}: claim_key is 16 lowercase hexadecimal characters")
    return value


def _ref(where: str, value: object) -> str:
    text = _text(where, value, REF_MAX)
    if text.startswith("workmap:"):
        if parse_workmap_ref(text) is None:
            raise GraphError("invalid_request", f"{where}: workmap ref must be workmap:<task_id>/<node_id>[@<sha>]")
        return text
    if text.startswith("claim:"):
        if parse_claim_ref(text) is None:
            raise GraphError("invalid_request", f"{where}: claim ref must be claim:<16 hex>")
        return text
    if text.startswith("graph:"):
        if parse_graph_ref(text) is None:
            raise GraphError("invalid_request", f"{where}: graph ref must be graph:<graph_id>/<node_id>")
        return text
    if text.startswith("decision:"):
        if parse_decision_ref(text) is None:
            raise GraphError("invalid_request", f"{where}: decision ref must be decision:<key>")
        return text
    if not text.startswith(PLAIN_REF_PREFIXES):
        raise GraphError("invalid_request", f"{where}: ref must start with one of {', '.join(PLAIN_REF_PREFIXES)}")
    return text


def _refs(where: str, value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > REFS_MAX:
        raise GraphError("invalid_request", f"{where}: at most {REFS_MAX} references")
    out: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        cleaned = _ref(f"{where}[{index}]", item)
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _aliases(where: str, value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > ALIASES_MAX:
        raise GraphError("invalid_request", f"{where}: at most {ALIASES_MAX} aliases")
    out: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        cleaned = _text(f"{where}[{index}]", item, ALIAS_MAX)
        norm = normalize_token(cleaned)
        if not norm:
            raise GraphError("invalid_request", f"{where}[{index}]: alias must hold letters or digits")
        if norm not in seen:
            seen.add(norm)
            out.append(cleaned)
    return out


def _attrs(where: str, value: object) -> dict[str, str | int | float | bool | None]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise GraphError("invalid_request", f"{where}: attrs must be a JSON object")
    if len(value) > ATTRS_MAX:
        raise GraphError("invalid_request", f"{where}: at most {ATTRS_MAX} attributes")
    cleaned: dict[str, str | int | float | bool | None] = {}
    for key, val in value.items():
        if not isinstance(key, str) or not ATTR_KEY.fullmatch(key):
            raise GraphError("invalid_request", f"{where}: attr key {key!r} must match [a-z][a-z0-9_.-]{{0,39}}")
        if val is None or isinstance(val, bool):
            cleaned[key] = val
        elif isinstance(val, (int, float)):
            if isinstance(val, float) and (val != val or val in (float("inf"), float("-inf"))):
                raise GraphError("invalid_request", f"{where}.{key}: non-finite number")
            cleaned[key] = val
        elif isinstance(val, str):
            cleaned[key] = _text(f"{where}.{key}", val, ATTR_VALUE_MAX, allow_empty=True)
        else:
            raise GraphError("invalid_request", f"{where}.{key}: attr value must be string, number, bool or null")
    return cleaned


def _parse_node_type_spec(where: str, name: str, raw: object) -> dict:
    name = _type_name(name, where)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise GraphError("invalid_request", f"{where}: node type spec must be an object")
    extra = set(raw) - {"name", "label", "role", "required_attrs", "deprecated"}
    if extra:
        raise GraphError("invalid_request", f"{where}: unknown node type fields {', '.join(sorted(extra))}")
    label = _text(f"{where}.label", raw.get("label") or name.replace("_", " ").replace("-", " ").title(), 48)
    role = _choice(f"{where}.role", raw.get("role") or "concept", NODE_ROLES)
    req_raw = raw.get("required_attrs") or []
    if not isinstance(req_raw, list) or len(req_raw) > 6:
        raise GraphError("invalid_request", f"{where}.required_attrs: list of at most 6 attr keys")
    req: list[str] = []
    for item in req_raw:
        if not isinstance(item, str) or not ATTR_KEY.fullmatch(item):
            raise GraphError("invalid_request", f"{where}.required_attrs: invalid key {item!r}")
        if item not in req:
            req.append(item)
    deprecated = _bool_field(f"{where}.deprecated", raw.get("deprecated"), default=False)
    return {"name": name, "label": label, "role": role, "required_attrs": req, "deprecated": deprecated}


def _parse_edge_type_spec(where: str, name: str, raw: object) -> dict:
    name = _type_name(name, where)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise GraphError("invalid_request", f"{where}: edge type spec must be an object")
    extra = set(raw) - {"name", "label", "polarity", "directed", "style", "deprecated"}
    if extra:
        raise GraphError("invalid_request", f"{where}: unknown edge type fields {', '.join(sorted(extra))}")
    label = _text(f"{where}.label", raw.get("label") or name.replace("_", " ").replace("-", " ").title(), 48)
    polarity = _choice(f"{where}.polarity", raw.get("polarity") or "neutral", POLARITIES)
    directed = _bool_field(f"{where}.directed", raw.get("directed"), default=True)
    style = _choice(f"{where}.style", raw.get("style") or "solid", EDGE_STYLES)
    deprecated = _bool_field(f"{where}.deprecated", raw.get("deprecated"), default=False)
    return {"name": name, "label": label, "polarity": polarity, "directed": directed,
            "style": style, "deprecated": deprecated}


def _parse_type_collection(where: str, raw: object, parser) -> dict[str, dict]:
    """Accept either ``{name: spec}`` or ``[{name: ..., ...}, ...]`` or ``[name, ...]``."""
    if raw is None:
        return {}
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for name, spec in raw.items():
            parsed = parser(f"{where}.{name}", name, spec)
            out[parsed["name"]] = parsed
        return out
    if isinstance(raw, list):
        for index, item in enumerate(raw):
            if isinstance(item, str):
                parsed = parser(f"{where}[{index}]", item, {})
            elif isinstance(item, dict) and "name" in item:
                parsed = parser(f"{where}[{index}]", item["name"], item)
            else:
                raise GraphError("invalid_request", f"{where}[{index}]: expected type name or {{name, ...}}")
            out[parsed["name"]] = parsed
        return out
    raise GraphError("invalid_request", f"{where}: expected object or list of type specs")


@dataclass
class DomainGraph:
    """Folded state of one domain / research graph."""

    graph_id: str
    title: str = ""
    summary: str = ""
    topology: str = "network"
    preset: str | None = None
    revision: int = 0
    content_revision: int = 0
    initialized: bool = False
    archived: bool = False
    archive_reason: str | None = None
    updated: str = ""
    node_types: dict[str, dict] = field(default_factory=dict)
    edge_types: dict[str, dict] = field(default_factory=dict)
    nodes: dict[str, dict] = field(default_factory=dict)
    edges: dict[tuple[str, str, str], dict] = field(default_factory=dict)
    redirects: dict[str, str] = field(default_factory=dict)
    proposals: dict[str, dict] = field(default_factory=dict)
    workmap_links: list[dict] = field(default_factory=list)
    last_touched: list[str] = field(default_factory=list)
    location: str = ""
    git_tracked: bool = False
    _out: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict, init=False, repr=False, compare=False)
    _in: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict, init=False, repr=False, compare=False)
    _edge_count: int = field(default=-1, init=False, repr=False, compare=False)

    def _ensure_index(self) -> None:
        if self._edge_count == len(self.edges):
            return
        out: dict[str, list[tuple[str, str, str]]] = {}
        inc: dict[str, list[tuple[str, str, str]]] = {}
        for key in self.edges:
            src, dst, _ = key
            out.setdefault(src, []).append(key)
            inc.setdefault(dst, []).append(key)
        self._out, self._in = out, inc
        self._edge_count = len(self.edges)

    def invalidate_index(self) -> None:
        self._edge_count = -1

    def outgoing(self, node_id: str) -> list[dict]:
        self._ensure_index()
        return [self.edges[k] for k in self._out.get(node_id, ()) if k in self.edges]

    def incoming(self, node_id: str) -> list[dict]:
        self._ensure_index()
        return [self.edges[k] for k in self._in.get(node_id, ()) if k in self.edges]

    def degree(self, node_id: str) -> int:
        self._ensure_index()
        return len(self._out.get(node_id, ())) + len(self._in.get(node_id, ()))

    def resolve_id(self, node_id: str) -> str:
        """Follow merge redirects to the canonical node ID."""
        seen: set[str] = set()
        current = node_id
        while current in self.redirects and current not in seen:
            seen.add(current)
            current = self.redirects[current]
        return current

    def active_node_types(self) -> list[str]:
        return [name for name, spec in self.node_types.items() if not spec.get("deprecated")]

    def active_edge_types(self) -> list[str]:
        return [name for name, spec in self.edge_types.items() if not spec.get("deprecated")]

    def find_alias_owner(self, norm: str, *, exclude: str | None = None) -> str | None:
        """Return node id owning normalized alias or id, else None."""
        for nid, node in self.nodes.items():
            if nid == exclude:
                continue
            if normalize_token(nid) == norm:
                return nid
            for alias in node["aliases"]:
                if normalize_token(alias) == norm:
                    return nid
        return None

    def find_similar_title(self, node_type: str, norm_title: str, *, exclude: str | None = None) -> str | None:
        for nid, node in self.nodes.items():
            if nid == exclude:
                continue
            if node["type"] == node_type and normalize_token(node["title"]) == norm_title:
                return nid
        return None

    def has_path(self, start: str, goal: str) -> bool:
        """Directed reachability check used when ``topology == 'dag'``."""
        if start == goal:
            return True
        self._ensure_index()
        visited = {start}
        stack = [start]
        while stack:
            current = stack.pop()
            for _, nxt, etype in self._out.get(current, ()):
                spec = self.edge_types.get(etype) or {}
                if not spec.get("directed", True):
                    continue
                if nxt == goal:
                    return True
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        return False


def _append_workmap_ref(refs: list[str], task_id: str, w_node: str, sha: str | None) -> bool:
    """Append a canonical ``workmap:<task>/<node>[@<16hex>]`` ref unless already covered.

    Avoids duplicating ``@16hex`` and ``@64hex`` refs for the same work-map stage revision.
    Returns True if ``refs`` was modified.
    """
    canon_sha = sha[:16] if sha else None
    wref = f"workmap:{task_id}/{w_node}" + (f"@{canon_sha}" if canon_sha else "")
    for existing in refs:
        parsed = parse_workmap_ref(existing)
        if not parsed or parsed[0] != task_id or parsed[1] != w_node:
            continue
        ex_sha = parsed[2]
        if canon_sha is None and ex_sha is None:
            return False
        if canon_sha is not None and ex_sha is not None and (ex_sha.startswith(canon_sha) or canon_sha.startswith(ex_sha)):
            return False
    if len(refs) >= REFS_MAX:
        return False
    refs.append(wref)
    return True


def _merge_refs(existing: list[str], added: list[str], removed: list[str]) -> list[str]:
    drop = set(removed)
    merged = [r for r in existing if r not in drop]
    seen = set(merged)
    for r in added:
        if r not in seen:
            seen.add(r)
            merged.append(r)
    if len(merged) > REFS_MAX:
        raise GraphError("invalid_request", f"at most {REFS_MAX} references per item")
    return merged


def _inject_provenance(ops: list[dict], provenance_refs: list[str], default_level: str | None) -> list[dict]:
    """Attach server-verified provenance refs and default level to proposal operations."""
    if not provenance_refs and not default_level:
        return copy.deepcopy(ops)
    stamped: list[dict] = []
    for raw in ops:
        op = copy.deepcopy(raw)
        kind = op.get("op")
        if kind in ("add_node", "add_edge"):
            raw_refs = op.get("refs")
            if raw_refs is not None and not isinstance(raw_refs, list):
                raise GraphError("invalid_request", f"{kind}.refs: expected a list of references")
            existing = list(raw_refs or [])
            for ref in provenance_refs:
                if ref not in existing:
                    if len(existing) >= REFS_MAX:
                        raise GraphError("invalid_request",
                                         f"{kind}: too many refs ({len(existing)}) to attach server provenance")
                    existing.append(ref)
            op["refs"] = existing
            if default_level and not op.get("level"):
                op["level"] = default_level
            if kind == "add_node" and not op.get("state"):
                op["state"] = "proposed"
        elif kind in ("update_node", "update_edge"):
            if not provenance_refs:
                stamped.append(op)
                continue
            if kind == "update_edge" and op.get("refs") is not None:
                # If caller passed both refs and add_refs/remove_refs, leave untouched so _apply_one rejects it.
                if "add_refs" not in op and "remove_refs" not in op:
                    if not isinstance(op["refs"], list):
                        raise GraphError("invalid_request", f"{kind}.refs: expected a list of references")
                    existing = list(op["refs"])
                    for ref in provenance_refs:
                        if ref not in existing:
                            if len(existing) >= REFS_MAX:
                                raise GraphError("invalid_request",
                                                 f"{kind}: too many refs ({len(existing)}) to attach server provenance")
                            existing.append(ref)
                    op["refs"] = existing
            else:
                raw_add = op.get("add_refs")
                if raw_add is not None and not isinstance(raw_add, list):
                    raise GraphError("invalid_request", f"{kind}.add_refs: expected a list of references")
                existing = list(raw_add or [])
                for ref in provenance_refs:
                    if ref not in existing:
                        if len(existing) >= REFS_MAX:
                            raise GraphError("invalid_request",
                                             f"{kind}: too many add_refs ({len(existing)}) to attach server provenance")
                        existing.append(ref)
                op["add_refs"] = existing
        stamped.append(op)
    return stamped


def _apply_one(graph: DomainGraph, op: dict, *, where: str, rev: int, at: str,
               touched: list[str], allow_proposal_ops: bool = True) -> dict:
    """Validate and apply one operation in place on ``graph``, returning the canonical event dict."""
    if not isinstance(op, dict):
        raise GraphError("invalid_request", f"{where}: operation must be an object")
    kind = op.get("op")
    if kind not in OPERATIONS:
        raise GraphError("invalid_request", f"{where}: unknown op {kind!r}; expected one of "
                                            f"{', '.join(sorted(OPERATIONS))}")
    extra = set(op) - OPERATIONS[kind]
    if extra:
        raise GraphError("invalid_request", f"{where}: unknown fields {', '.join(sorted(extra))}")

    if kind == "init":
        if graph.initialized:
            raise GraphError("already_initialized", f"{where}: graph {graph.graph_id} is already initialized; "
                                                    "use define_node_type / define_edge_type to evolve its schema")
        title = _text(f"{where}.title", op.get("title"), TITLE_MAX)
        summary = _text(f"{where}.summary", op["summary"], SUMMARY_MAX, allow_empty=True) if "summary" in op and op["summary"] is not None else ""
        preset_name = op.get("preset")
        node_types: dict[str, dict] = {}
        edge_types: dict[str, dict] = {}
        topology = "network"
        if preset_name is not None:
            if preset_name not in SCHEMA_PRESETS:
                raise GraphError("invalid_request", f"{where}.preset: unknown preset {preset_name!r}; "
                                                    f"choose from {', '.join(sorted(SCHEMA_PRESETS))}")
            preset = SCHEMA_PRESETS[preset_name]
            topology = preset["topology"]
            for name, spec in preset["node_types"].items():
                node_types[name] = _parse_node_type_spec(f"{where}.preset", name, spec)
            for name, spec in preset["edge_types"].items():
                edge_types[name] = _parse_edge_type_spec(f"{where}.preset", name, spec)
        if op.get("topology") is not None:
            topology = _choice(f"{where}.topology", op["topology"], TOPOLOGIES)
        if op.get("node_types") is not None:
            node_types.update(_parse_type_collection(f"{where}.node_types", op["node_types"], _parse_node_type_spec))
        if op.get("edge_types") is not None:
            edge_types.update(_parse_type_collection(f"{where}.edge_types", op["edge_types"], _parse_edge_type_spec))
        if not node_types:
            raise GraphError("invalid_request", f"{where}: declare at least one node type or choose a preset "
                                                f"({', '.join(sorted(SCHEMA_PRESETS))})")
        if not edge_types:
            raise GraphError("invalid_request", f"{where}: declare at least one edge type or choose a preset "
                                                f"({', '.join(sorted(SCHEMA_PRESETS))})")
        if len(node_types) > MAX_NODE_TYPES:
            raise GraphError("invalid_request", f"{where}: at most {MAX_NODE_TYPES} node types")
        if len(edge_types) > MAX_EDGE_TYPES:
            raise GraphError("invalid_request", f"{where}: at most {MAX_EDGE_TYPES} edge types")
        graph.initialized = True
        graph.title = title
        graph.summary = summary
        graph.topology = topology
        graph.preset = preset_name
        graph.node_types = node_types
        graph.edge_types = edge_types
        graph.updated = at
        return {"op": "init", "title": title, "summary": summary, "preset": preset_name,
                "topology": topology, "node_types": copy.deepcopy(node_types),
                "edge_types": copy.deepcopy(edge_types)}

    if not graph.initialized:
        raise GraphError("not_initialized", f"{where}: initialize graph {graph.graph_id} first with an 'init' op")

    if kind == "reopen":
        if not graph.archived:
            raise GraphError("invalid_transition", f"{where}: graph {graph.graph_id} is not archived")
        graph.archived = False
        graph.archive_reason = None
        graph.updated = at
        return {"op": "reopen"}

    if graph.archived:
        raise GraphError("graph_archived", f"{where}: graph {graph.graph_id} is archived; reopen it before editing")

    if kind == "archive":
        reason = _text(f"{where}.reason", op["reason"], REASON_MAX, allow_empty=True) if op.get("reason") else ""
        graph.archived = True
        graph.archive_reason = reason or None
        graph.updated = at
        return {"op": "archive", "reason": reason}

    if kind == "define_node_type":
        name = _type_name(op.get("name"), where)
        merged_raw = dict(graph.node_types[name]) if name in graph.node_types else {}
        for k, v in op.items():
            if k != "op" and v is not None:
                merged_raw[k] = v
        spec = _parse_node_type_spec(where, name, merged_raw)
        is_new = spec["name"] not in graph.node_types
        active_count = len(graph.active_node_types())
        if not spec["deprecated"] and (is_new or graph.node_types[spec["name"]].get("deprecated")):
            if active_count >= MAX_NODE_TYPES:
                raise GraphError("schema_limit", f"{where}: at most {MAX_NODE_TYPES} active node types")
        graph.node_types[spec["name"]] = spec
        graph.updated = at
        return {"op": "define_node_type", "spec": copy.deepcopy(spec)}

    if kind == "define_edge_type":
        name = _type_name(op.get("name"), where)
        merged_raw = dict(graph.edge_types[name]) if name in graph.edge_types else {}
        for k, v in op.items():
            if k != "op" and v is not None:
                merged_raw[k] = v
        spec = _parse_edge_type_spec(where, name, merged_raw)
        is_new = spec["name"] not in graph.edge_types
        if not is_new and graph.edge_types[spec["name"]].get("directed", True) != spec["directed"]:
            if any(etype == spec["name"] for _, _, etype in graph.edges):
                raise GraphError("invalid_transition",
                                 f"{where}: cannot change directed on edge type {spec['name']!r} while edges of "
                                 "that type exist")
        active_count = len(graph.active_edge_types())
        if not spec["deprecated"] and (is_new or graph.edge_types[spec["name"]].get("deprecated")):
            if active_count >= MAX_EDGE_TYPES:
                raise GraphError("schema_limit", f"{where}: at most {MAX_EDGE_TYPES} active edge types")
        graph.edge_types[spec["name"]] = spec
        graph.updated = at
        return {"op": "define_edge_type", "spec": copy.deepcopy(spec)}

    if kind == "add_node":
        if len(graph.nodes) >= MAX_NODES:
            raise GraphError("store_full", f"{where}: graph holds the maximum of {MAX_NODES} nodes")
        nid = _node_id(op.get("id"), f"{where}.id")
        if nid in graph.nodes:
            raise GraphError("node_exists", f"{where}: node {nid} already exists; use update_node")
        if nid in graph.redirects:
            target = graph.resolve_id(nid)
            raise GraphError("node_merged", f"{where}: node {nid} was merged into {target}; update {target} instead")
        alias_owner = graph.find_alias_owner(normalize_token(nid))
        if alias_owner is not None:
            raise GraphError("duplicate_alias", f"{where}: id {nid!r} already belongs as an alias to node {alias_owner}; "
                                                "update or merge instead")
        ntype = _type_name(op.get("type"), f"{where}.type")
        tspec = graph.node_types.get(ntype)
        if tspec is None or tspec.get("deprecated"):
            raise GraphError("unknown_node_type", f"{where}: undeclared or deprecated node type {ntype!r}; "
                                                  f"declared: {', '.join(graph.active_node_types())}")
        title = _text(f"{where}.title", op.get("title"), TITLE_MAX)
        summary = _text(f"{where}.summary", op["summary"], SUMMARY_MAX, allow_empty=True) if op.get("summary") is not None else ""
        state = _choice(f"{where}.state", op.get("state") or "open", EPISTEMIC_STATES)
        level = _choice(f"{where}.level", op.get("level") or "V0", LEVELS)
        aliases = _aliases(f"{where}.aliases", op.get("aliases"))
        attrs = _attrs(f"{where}.attrs", op.get("attrs"))
        for req_attr in tspec.get("required_attrs", ()):
            if req_attr not in attrs or attrs[req_attr] in (None, ""):
                raise GraphError("missing_attr", f"{where}: node type {ntype!r} requires attr {req_attr!r}")
        refs = _refs(f"{where}.refs", op.get("refs"))
        claim_key = _claim_key(f"{where}.claim_key", op.get("claim_key"))
        if claim_key is None:
            for r in refs:
                ck = parse_claim_ref(r)
                if ck:
                    claim_key = ck
                    break
        # Duplicate protection on normalized aliases and same-type titles.
        for alias in aliases:
            owner = graph.find_alias_owner(normalize_token(alias))
            if owner is not None:
                raise GraphError("duplicate_alias", f"{where}: alias {alias!r} already belongs to node {owner}; "
                                                    "update or merge instead")
        if not _bool_field(f"{where}.allow_similar_title", op.get("allow_similar_title"), default=False):
            norm_title = normalize_token(title)
            if norm_title:
                similar = graph.find_similar_title(ntype, norm_title)
                if similar is not None:
                    raise GraphError("duplicate_node", f"{where}: {ntype} with matching title already exists as "
                                                       f"{similar}; update it, merge, or set allow_similar_title=true")
        node = {
            "id": nid, "type": ntype, "title": title, "summary": summary,
            "state": state, "level": level, "reason": None,
            "aliases": aliases, "attrs": attrs, "refs": refs, "claim_key": claim_key,
            "changed": rev, "created": at, "updated": at,
        }
        graph.nodes[nid] = node
        graph.updated = at
        touched.append(nid)
        return {"op": "add_node", "node": copy.deepcopy(node)}

    if kind == "update_node":
        raw_id = _node_id(op.get("id"), f"{where}.id")
        nid = graph.resolve_id(raw_id)
        node = graph.nodes.get(nid)
        if node is None:
            raise GraphError("unknown_node", f"{where}: unknown node {raw_id}")
        patch: dict = {}
        if "type" in op and op["type"] is not None:
            ntype = _type_name(op["type"], f"{where}.type")
            tspec = graph.node_types.get(ntype)
            if tspec is None or tspec.get("deprecated"):
                raise GraphError("unknown_node_type", f"{where}: undeclared or deprecated node type {ntype!r}; "
                                                      f"declared: {', '.join(graph.active_node_types())}")
            patch["type"] = ntype
        if "title" in op and op["title"] is not None:
            patch["title"] = _text(f"{where}.title", op["title"], TITLE_MAX)
        if "summary" in op and op["summary"] is not None:
            patch["summary"] = _text(f"{where}.summary", op["summary"], SUMMARY_MAX, allow_empty=True)
        if "state" in op and op["state"] is not None:
            patch["state"] = _choice(f"{where}.state", op["state"], EPISTEMIC_STATES)
        if "level" in op and op["level"] is not None:
            patch["level"] = _choice(f"{where}.level", op["level"], LEVELS)
        if "reason" in op and op["reason"] is not None:
            patch["reason"] = _text(f"{where}.reason", op["reason"], REASON_MAX, allow_empty=True) or None
        if "claim_key" in op:
            patch["claim_key"] = _claim_key(f"{where}.claim_key", op["claim_key"])
        if "add_aliases" in op or "remove_aliases" in op:
            add_a = _aliases(f"{where}.add_aliases", op.get("add_aliases"))
            rem_a = {normalize_token(a) for a in _aliases(f"{where}.remove_aliases", op.get("remove_aliases"))}
            for alias in add_a:
                owner = graph.find_alias_owner(normalize_token(alias), exclude=nid)
                if owner is not None:
                    raise GraphError("duplicate_alias", f"{where}: alias {alias!r} already belongs to node {owner}")
            kept = [a for a in node["aliases"] if normalize_token(a) not in rem_a]
            seen = {normalize_token(a) for a in kept}
            for alias in add_a:
                if normalize_token(alias) not in seen:
                    seen.add(normalize_token(alias))
                    kept.append(alias)
            if len(kept) > ALIASES_MAX:
                raise GraphError("invalid_request", f"{where}: at most {ALIASES_MAX} aliases per node")
            patch["aliases"] = kept
        if "attrs" in op and op["attrs"] is not None:
            new_attrs = dict(node["attrs"])
            for k, v in _attrs(f"{where}.attrs", op["attrs"]).items():
                if v is None:
                    new_attrs.pop(k, None)
                else:
                    new_attrs[k] = v
            if len(new_attrs) > ATTRS_MAX:
                raise GraphError("invalid_request", f"{where}: at most {ATTRS_MAX} attrs per node")
            patch["attrs"] = new_attrs
        if "add_refs" in op or "remove_refs" in op:
            add_r = _refs(f"{where}.add_refs", op.get("add_refs"))
            rem_r = _refs(f"{where}.remove_refs", op.get("remove_refs"))
            patch["refs"] = _merge_refs(node["refs"], add_r, rem_r)
            if "claim_key" not in op and node.get("claim_key") is None:
                for r in patch["refs"]:
                    ck = parse_claim_ref(r)
                    if ck:
                        patch["claim_key"] = ck
                        break
        if not patch:
            raise GraphError("invalid_request", f"{where}: update_node needs at least one field to change")
        # Check required attrs and duplicate-title protection on effective type/title.
        eff_type = patch.get("type", node["type"])
        eff_title = patch.get("title", node["title"])
        eff_attrs = patch.get("attrs", node["attrs"])
        allow_similar = _bool_field(f"{where}.allow_similar_title", op.get("allow_similar_title"), default=False)
        if ("type" in patch or "title" in patch) and not allow_similar:
            norm_title = normalize_token(eff_title)
            if norm_title:
                similar = graph.find_similar_title(eff_type, norm_title, exclude=nid)
                if similar is not None:
                    raise GraphError("duplicate_node",
                                     f"{where}: {eff_type} with matching title already exists as {similar}; "
                                     "merge nodes or set allow_similar_title=true")
        tspec = graph.node_types.get(eff_type) or {}
        for req_attr in tspec.get("required_attrs", ()):
            if req_attr not in eff_attrs or eff_attrs[req_attr] in (None, ""):
                raise GraphError("missing_attr", f"{where}: node type {eff_type!r} requires attr {req_attr!r}")
        node.update(patch)
        node["changed"] = rev
        node["updated"] = at
        graph.updated = at
        touched.append(nid)
        return {"op": "update_node", "id": nid, "patch": copy.deepcopy(patch)}

    if kind == "merge_nodes":
        raw_src = _node_id(op.get("source"), f"{where}.source")
        raw_dst = _node_id(op.get("target"), f"{where}.target")
        src = graph.resolve_id(raw_src)
        dst = graph.resolve_id(raw_dst)
        if src not in graph.nodes:
            raise GraphError("unknown_node", f"{where}: unknown source node {raw_src}")
        if dst not in graph.nodes:
            raise GraphError("unknown_node", f"{where}: unknown target node {raw_dst}")
        if src == dst:
            raise GraphError("invalid_request", f"{where}: source and target resolve to the same node {dst}")
        reason = _text(f"{where}.reason", op["reason"], REASON_MAX, allow_empty=True) if op.get("reason") else ""
        src_node = graph.nodes.pop(src)
        dst_node = graph.nodes[dst]
        # Transfer aliases (including source id and title if distinct), attrs, refs, strongest level.
        seen_alias = {normalize_token(dst)} | {normalize_token(a) for a in dst_node["aliases"]}
        merged_aliases = list(dst_node["aliases"])
        for candidate in [src, src_node["title"], *src_node["aliases"]]:
            norm = normalize_token(candidate)
            if (norm and norm not in seen_alias and len(merged_aliases) < ALIASES_MAX
                    and graph.find_alias_owner(norm, exclude=dst) is None):
                seen_alias.add(norm)
                merged_aliases.append(candidate[:ALIAS_MAX])
        dst_node["aliases"] = merged_aliases
        for k, v in src_node["attrs"].items():
            if k not in dst_node["attrs"] and len(dst_node["attrs"]) < ATTRS_MAX:
                dst_node["attrs"][k] = v
        merged_refs = list(dst_node["refs"])
        for r in src_node["refs"]:
            if r not in merged_refs and len(merged_refs) < REFS_MAX:
                merged_refs.append(r)
        dst_node["refs"] = merged_refs
        if LEVELS.index(src_node["level"]) > LEVELS.index(dst_node["level"]):
            dst_node["level"] = src_node["level"]
        if not dst_node["claim_key"] and src_node["claim_key"]:
            dst_node["claim_key"] = src_node["claim_key"]
        dst_node["changed"] = rev
        dst_node["updated"] = at
        # Rewire edges pointing to/from src; keep untouched edges unmodified and preserve
        # dst-anchored metadata when a rewired edge collides with an existing edge.
        new_edges: dict[tuple[str, str, str], dict] = {}
        to_rewire: list[tuple[tuple[str, str, str], dict]] = []
        for key, edge in graph.edges.items():
            efrom, eto, _ = key
            if efrom != src and eto != src:
                new_edges[key] = copy.deepcopy(edge)
            else:
                to_rewire.append((key, edge))
        for (efrom, eto, etype), edge in to_rewire:
            nfrom = dst if efrom == src else efrom
            nto = dst if eto == src else eto
            if nfrom == nto:
                continue  # drop self-loop created by merge
            espec = graph.edge_types.get(etype) or {}
            if not espec.get("directed", True) and nfrom > nto:
                nfrom, nto = nto, nfrom
            key = (nfrom, nto, etype)
            if key in new_edges:
                cur = new_edges[key]
                for r in edge["refs"]:
                    if r not in cur["refs"] and len(cur["refs"]) < REFS_MAX:
                        cur["refs"].append(r)
                if LEVELS.index(edge["level"]) > LEVELS.index(cur["level"]):
                    cur["level"] = edge["level"]
                if not cur.get("claim_key") and edge.get("claim_key"):
                    cur["claim_key"] = edge["claim_key"]
                if not cur.get("summary") and edge.get("summary"):
                    cur["summary"] = edge["summary"]
                if cur.get("weight") is None and edge.get("weight") is not None:
                    cur["weight"] = edge["weight"]
                if edge["state"] == "contested" or {cur["state"], edge["state"]} == {"supported", "refuted"}:
                    cur["state"] = "contested"
                elif cur["state"] in ("proposed", "open") and edge["state"] in ("supported", "refuted"):
                    cur["state"] = edge["state"]
                cur["changed"] = rev
                cur["updated"] = at
            else:
                rewired = copy.deepcopy(edge)
                rewired["from"], rewired["to"] = nfrom, nto
                rewired["changed"] = rev
                rewired["updated"] = at
                new_edges[key] = rewired
        graph.edges = new_edges
        graph.invalidate_index()
        if graph.topology == "dag":
            # Verify merge did not introduce a directed cycle.
            for (efrom, eto, etype) in graph.edges:
                spec = graph.edge_types.get(etype) or {}
                if spec.get("directed", True) and graph.has_path(eto, efrom):
                    raise GraphError("cycle", f"{where}: merging {src} into {dst} would create a cycle in a dag graph")
        graph.redirects[src] = dst
        # Re-point existing redirects and workmap link targets to dst.
        for old, target in list(graph.redirects.items()):
            if target == src:
                graph.redirects[old] = dst
        for link in graph.workmap_links:
            if src in link["targets"]:
                link["targets"] = list(dict.fromkeys(dst if t == src else t for t in link["targets"]))
        graph.updated = at
        touched.append(dst)
        return {"op": "merge_nodes", "source": src, "target": dst, "reason": reason}

    if kind == "add_edge":
        if len(graph.edges) >= MAX_EDGES:
            raise GraphError("store_full", f"{where}: graph holds the maximum of {MAX_EDGES} edges")
        raw_from = _node_id(op.get("from"), f"{where}.from")
        raw_to = _node_id(op.get("to"), f"{where}.to")
        src = graph.resolve_id(raw_from)
        dst = graph.resolve_id(raw_to)
        if src not in graph.nodes:
            raise GraphError("unknown_node", f"{where}: unknown source node {raw_from}")
        if dst not in graph.nodes:
            raise GraphError("unknown_node", f"{where}: unknown target node {raw_to}")
        if src == dst:
            raise GraphError("invalid_request", f"{where}: self-edge on {src} is not allowed")
        etype = _type_name(op.get("type"), f"{where}.type")
        espec = graph.edge_types.get(etype)
        if espec is None or espec.get("deprecated"):
            raise GraphError("unknown_edge_type", f"{where}: undeclared or deprecated edge type {etype!r}; "
                                                  f"declared: {', '.join(graph.active_edge_types())}")
        if not espec.get("directed", True) and src > dst:
            src, dst = dst, src
        key = (src, dst, etype)
        if key in graph.edges:
            raise GraphError("edge_exists", f"{where}: edge {src} -[{etype}]-> {dst} already exists; use update_edge")
        if graph.topology == "dag" and espec.get("directed", True) and graph.has_path(dst, src):
            raise GraphError("cycle", f"{where}: edge {src} -[{etype}]-> {dst} creates a cycle in a dag graph")
        summary = _text(f"{where}.summary", op["summary"], SUMMARY_MAX, allow_empty=True) if op.get("summary") is not None else ""
        state = _choice(f"{where}.state", op.get("state") or "open", EPISTEMIC_STATES)
        level = _choice(f"{where}.level", op.get("level") or "V0", LEVELS)
        refs = _refs(f"{where}.refs", op.get("refs"))
        claim_key = _claim_key(f"{where}.claim_key", op.get("claim_key"))
        if claim_key is None:
            for r in refs:
                ck = parse_claim_ref(r)
                if ck:
                    claim_key = ck
                    break
        weight = op.get("weight")
        if weight is not None:
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not (0.0 <= float(weight) <= 1.0):
                raise GraphError("invalid_request", f"{where}.weight: number between 0 and 1")
            weight = round(float(weight), 4)
        edge = {
            "from": src, "to": dst, "type": etype, "summary": summary,
            "state": state, "level": level, "refs": refs, "claim_key": claim_key,
            "weight": weight, "changed": rev, "created": at, "updated": at,
        }
        graph.edges[key] = edge
        graph.invalidate_index()
        graph.updated = at
        touched.extend([src, dst])
        return {"op": "add_edge", "edge": copy.deepcopy(edge)}

    if kind == "update_edge":
        raw_from = _node_id(op.get("from"), f"{where}.from")
        raw_to = _node_id(op.get("to"), f"{where}.to")
        src = graph.resolve_id(raw_from)
        dst = graph.resolve_id(raw_to)
        etype = _type_name(op.get("type"), f"{where}.type")
        espec = graph.edge_types.get(etype) or {}
        if not espec.get("directed", True) and src > dst:
            src, dst = dst, src
        key = (src, dst, etype)
        edge = graph.edges.get(key)
        if edge is None:
            raise GraphError("unknown_edge", f"{where}: unknown edge {src} -[{etype}]-> {dst}")
        patch = {}
        if "summary" in op and op["summary"] is not None:
            patch["summary"] = _text(f"{where}.summary", op["summary"], SUMMARY_MAX, allow_empty=True)
        if "state" in op and op["state"] is not None:
            patch["state"] = _choice(f"{where}.state", op["state"], EPISTEMIC_STATES)
        if "level" in op and op["level"] is not None:
            patch["level"] = _choice(f"{where}.level", op["level"], LEVELS)
        if "claim_key" in op:
            patch["claim_key"] = _claim_key(f"{where}.claim_key", op["claim_key"])
        if "weight" in op:
            weight = op["weight"]
            if weight is None:
                patch["weight"] = None
            elif isinstance(weight, bool) or not isinstance(weight, (int, float)) or not (0.0 <= float(weight) <= 1.0):
                raise GraphError("invalid_request", f"{where}.weight: number between 0 and 1")
            else:
                patch["weight"] = round(float(weight), 4)
        if "refs" in op and op["refs"] is not None:
            if "add_refs" in op or "remove_refs" in op:
                raise GraphError("invalid_request", f"{where}: pass either refs or add_refs/remove_refs, not both")
            patch["refs"] = _refs(f"{where}.refs", op["refs"])
        elif "add_refs" in op or "remove_refs" in op:
            patch["refs"] = _merge_refs(edge["refs"], _refs(f"{where}.add_refs", op.get("add_refs")),
                                        _refs(f"{where}.remove_refs", op.get("remove_refs")))
        if "refs" in patch and "claim_key" not in op and edge.get("claim_key") is None:
            for r in patch["refs"]:
                ck = parse_claim_ref(r)
                if ck:
                    patch["claim_key"] = ck
                    break
        if not patch:
            raise GraphError("invalid_request", f"{where}: update_edge needs at least one field to change")
        edge.update(patch)
        edge["changed"] = rev
        edge["updated"] = at
        graph.updated = at
        touched.extend([src, dst])
        return {"op": "update_edge", "from": src, "to": dst, "type": etype, "patch": copy.deepcopy(patch)}

    if kind == "remove_edge":
        raw_from = _node_id(op.get("from"), f"{where}.from")
        raw_to = _node_id(op.get("to"), f"{where}.to")
        src = graph.resolve_id(raw_from)
        dst = graph.resolve_id(raw_to)
        etype = _type_name(op.get("type"), f"{where}.type")
        espec = graph.edge_types.get(etype) or {}
        if not espec.get("directed", True) and src > dst:
            src, dst = dst, src
        key = (src, dst, etype)
        if key not in graph.edges:
            raise GraphError("unknown_edge", f"{where}: unknown edge {src} -[{etype}]-> {dst}")
        reason = _text(f"{where}.reason", op["reason"], REASON_MAX, allow_empty=True) if op.get("reason") else ""
        del graph.edges[key]
        graph.invalidate_index()
        graph.updated = at
        touched.extend([src, dst])
        return {"op": "remove_edge", "from": src, "to": dst, "type": etype, "reason": reason}

    if kind == "link_workmap":
        task_id = op.get("task_id")
        if not isinstance(task_id, str) or not WORKMAP_TASK_ID.fullmatch(task_id):
            raise GraphError("invalid_request", f"{where}.task_id: invalid workmap task_id")
        w_node = op.get("workmap_node")
        if not isinstance(w_node, str) or not WORKMAP_NODE_ID.fullmatch(w_node):
            raise GraphError("invalid_request", f"{where}.workmap_node: invalid workmap node id")
        raw_targets = op.get("targets")
        if not isinstance(raw_targets, list) or not (1 <= len(raw_targets) <= TARGETS_MAX):
            raise GraphError("invalid_request", f"{where}.targets: list of 1 to {TARGETS_MAX} graph node IDs")
        targets: list[str] = []
        for idx, tid in enumerate(raw_targets):
            resolved = graph.resolve_id(_node_id(tid, f"{where}.targets[{idx}]"))
            if resolved not in graph.nodes:
                raise GraphError("unknown_node", f"{where}.targets[{idx}]: unknown node {tid}")
            if resolved not in targets:
                targets.append(resolved)
        relation = _choice(f"{where}.relation", op.get("relation") or "investigates", LINK_RELATIONS)
        sha = op.get("sha256")
        if sha is not None:
            if not isinstance(sha, str) or not HEX_SHA.fullmatch(sha):
                raise GraphError("invalid_request", f"{where}.sha256: 12 to 64 lowercase hex chars")
        link = {"task_id": task_id, "workmap_node": w_node, "targets": targets,
                "relation": relation, "sha256": sha, "at": at, "revision": rev}
        # Deduplicate exact same (task_id, workmap_node, relation) by updating its targets & sha.
        replaced = False
        for existing in graph.workmap_links:
            if (existing["task_id"] == task_id and existing["workmap_node"] == w_node
                    and existing["relation"] == relation):
                merged_t = list(dict.fromkeys([*existing["targets"], *targets]))
                if len(merged_t) > TARGETS_MAX:
                    raise GraphError("invalid_request",
                                     f"{where}.targets: link would hold {len(merged_t)} targets; at most {TARGETS_MAX}")
                existing["targets"] = merged_t
                if sha is not None:
                    existing["sha256"] = sha
                existing["at"] = at
                existing["revision"] = rev
                replaced = True
                break
        if not replaced:
            graph.workmap_links.append(copy.deepcopy(link))
        # Also stamp canonical workmap ref onto target nodes if relation is produces/verifies.
        if relation in ("produces", "verifies"):
            for tid in targets:
                node = graph.nodes[tid]
                if _append_workmap_ref(node["refs"], task_id, w_node, sha):
                    node["changed"] = rev
                    node["updated"] = at
        graph.updated = at
        touched.extend(targets)
        return {"op": "link_workmap", "link": copy.deepcopy(link)}

    if kind == "accept_proposal":
        if not allow_proposal_ops:
            raise GraphError("invalid_request", f"{where}: accept_proposal cannot run inside a proposal")
        pid = op.get("proposal_id")
        if not isinstance(pid, str) or not PROPOSAL_ID.fullmatch(pid):
            raise GraphError("invalid_request", f"{where}.proposal_id: invalid proposal id")
        proposal = graph.proposals.get(pid)
        if proposal is None:
            raise GraphError("unknown_proposal", f"{where}: unknown proposal {pid}")
        if proposal["status"] != "pending":
            raise GraphError("invalid_transition", f"{where}: proposal {pid} is already {proposal['status']}")
        note = _text(f"{where}.note", op["note"], REASON_MAX, allow_empty=True) if op.get("note") else ""
        # Replay the staged ops onto canonical graph atomically.
        prov_refs: list[str] = []
        if proposal.get("workmap_task") and proposal.get("workmap_node"):
            sha = proposal.get("result_sha256")
            prov_refs.append(
                f"workmap:{proposal['workmap_task']}/{proposal['workmap_node']}"
                + (f"@{sha[:16]}" if sha else "")
            )
        replayed = _inject_provenance(proposal["ops"], prov_refs, None)
        prop_touched: list[str] = []
        sub_events = []
        for idx, sub in enumerate(replayed):
            sub_events.append(_apply_one(graph, sub, where=f"{where}.proposal[{idx}]", rev=rev, at=at,
                                         touched=prop_touched, allow_proposal_ops=False))
        if proposal.get("workmap_task") and proposal.get("workmap_node") and prop_touched:
            link_targets = list(dict.fromkeys(t for t in prop_touched if t in graph.nodes))[:TARGETS_MAX]
            if link_targets:
                sub_events.append(_apply_one(graph, {
                    "op": "link_workmap", "task_id": proposal["workmap_task"],
                    "workmap_node": proposal["workmap_node"], "targets": link_targets,
                    "relation": "produces", "sha256": proposal.get("result_sha256"),
                }, where=f"{where}.link", rev=rev, at=at, touched=prop_touched, allow_proposal_ops=False))
        touched.extend(prop_touched)
        proposal["status"] = "accepted"
        proposal["note"] = note or None
        proposal["resolved_at"] = at
        graph.updated = at
        return {"op": "accept_proposal", "proposal_id": pid, "note": note, "applied": sub_events}

    if kind == "reject_proposal":
        if not allow_proposal_ops:
            raise GraphError("invalid_request", f"{where}: reject_proposal cannot run inside a proposal")
        pid = op.get("proposal_id")
        if not isinstance(pid, str) or not PROPOSAL_ID.fullmatch(pid):
            raise GraphError("invalid_request", f"{where}.proposal_id: invalid proposal id")
        proposal = graph.proposals.get(pid)
        if proposal is None:
            raise GraphError("unknown_proposal", f"{where}: unknown proposal {pid}")
        if proposal["status"] != "pending":
            raise GraphError("invalid_transition", f"{where}: proposal {pid} is already {proposal['status']}")
        reason = _text(f"{where}.reason", op.get("reason"), REASON_MAX)
        proposal["status"] = "rejected"
        proposal["reason"] = reason
        proposal["resolved_at"] = at
        graph.updated = at
        return {"op": "reject_proposal", "proposal_id": pid, "reason": reason}

    raise AssertionError(f"unhandled op {kind}")


def _replay_event(graph: DomainGraph, event: dict) -> None:
    """Fold one committed event record from disk onto ``graph``."""
    kind = event.get("op")
    rev = event.get("rev", graph.revision)
    at = event.get("at", "")
    if kind == "init":
        if not graph.initialized:
            graph.initialized = True
            graph.title = event["title"]
            graph.summary = event.get("summary", "")
            graph.preset = event.get("preset")
            graph.topology = event.get("topology", "network")
            graph.node_types = copy.deepcopy(event["node_types"])
            graph.edge_types = copy.deepcopy(event["edge_types"])
        else:
            # Concurrent init merged via git merge=union: absorb novel types without clobbering.
            for tname, tspec in (event.get("node_types") or {}).items():
                if tname not in graph.node_types and len(graph.active_node_types()) < MAX_NODE_TYPES:
                    graph.node_types[tname] = copy.deepcopy(tspec)
            for tname, tspec in (event.get("edge_types") or {}).items():
                if tname not in graph.edge_types and len(graph.active_edge_types()) < MAX_EDGE_TYPES:
                    graph.edge_types[tname] = copy.deepcopy(tspec)
    elif kind == "define_node_type":
        spec = copy.deepcopy(event["spec"])
        graph.node_types[spec["name"]] = spec
    elif kind == "define_edge_type":
        spec = copy.deepcopy(event["spec"])
        graph.edge_types[spec["name"]] = spec
    elif kind == "add_node":
        node = copy.deepcopy(event["node"])
        nid = graph.resolve_id(node["id"])
        if nid in graph.nodes:
            # Concurrent merge adding the same node ID on two branches: merge non-destructively.
            cur = graph.nodes[nid]
            for alias in node.get("aliases") or ():
                owner = graph.find_alias_owner(normalize_token(alias))
                if owner is None and alias not in cur["aliases"] and len(cur["aliases"]) < ALIASES_MAX:
                    cur["aliases"].append(alias)
            for ref in node.get("refs") or ():
                if ref not in cur["refs"] and len(cur["refs"]) < REFS_MAX:
                    cur["refs"].append(ref)
            for ak, av in (node.get("attrs") or {}).items():
                if ak not in cur["attrs"] and len(cur["attrs"]) < ATTRS_MAX:
                    cur["attrs"][ak] = av
            if not cur.get("summary") and node.get("summary"):
                cur["summary"] = node["summary"]
            if not cur.get("claim_key") and node.get("claim_key"):
                cur["claim_key"] = node["claim_key"]
            if node.get("level") in LEVELS and LEVELS.index(node["level"]) > LEVELS.index(cur["level"]):
                cur["level"] = node["level"]
            if node.get("state") == "contested" or {cur["state"], node.get("state")} == {"supported", "refuted"}:
                cur["state"] = "contested"
            cur["changed"] = rev
            cur["updated"] = at
        else:
            # Reject if node ID collides with another node's alias; strip any already-owned aliases
            # so concurrent branch merges never assign one alias to two nodes.
            if graph.find_alias_owner(normalize_token(node["id"])) is None:
                clean_aliases: list[str] = []
                seen_norms = {normalize_token(node["id"])}
                for alias in node.get("aliases") or ():
                    norm = normalize_token(alias)
                    if norm not in seen_norms and graph.find_alias_owner(norm) is None:
                        seen_norms.add(norm)
                        clean_aliases.append(alias)
                node["aliases"] = clean_aliases
                node["changed"] = rev
                graph.nodes[node["id"]] = node
    elif kind == "update_node":
        nid = graph.resolve_id(event["id"])
        if nid in graph.nodes:
            patch = copy.deepcopy(event["patch"])
            if "aliases" in patch and isinstance(patch["aliases"], list):
                seen_norms = {normalize_token(nid)}
                clean_aliases = []
                for alias in patch["aliases"]:
                    norm = normalize_token(alias)
                    if norm not in seen_norms and graph.find_alias_owner(norm) in (None, nid):
                        seen_norms.add(norm)
                        clean_aliases.append(alias)
                patch["aliases"] = clean_aliases
            graph.nodes[nid].update(patch)
            graph.nodes[nid]["changed"] = rev
            graph.nodes[nid]["updated"] = at
    elif kind == "merge_nodes":
        src = graph.resolve_id(event["source"])
        dst = graph.resolve_id(event["target"])
        if src != dst and src in graph.nodes and dst in graph.nodes:
            trial = copy.deepcopy(graph)
            trial.archived = False
            try:
                _apply_one(trial, {"op": "merge_nodes", "source": src,
                                   "target": dst, "reason": event.get("reason", "")},
                           where="replay", rev=rev, at=at, touched=[])
            except GraphError:
                pass  # Discard partial mutation on conflicting concurrent merge (e.g. DAG cycle).
            else:
                graph.nodes = trial.nodes
                graph.edges = trial.edges
                graph.redirects = trial.redirects
                graph.workmap_links = trial.workmap_links
                graph.updated = trial.updated
                graph.invalidate_index()
    elif kind == "add_edge":
        edge = copy.deepcopy(event["edge"])
        efrom = graph.resolve_id(edge["from"])
        eto = graph.resolve_id(edge["to"])
        etype = edge["type"]
        espec = graph.edge_types.get(etype) or {}
        directed = espec.get("directed", True)
        if not directed and efrom > eto:
            efrom, eto = eto, efrom
        if efrom == eto or efrom not in graph.nodes or eto not in graph.nodes:
            pass  # Drop self-loop or dangling edge created by a concurrent merge.
        else:
            edge["from"], edge["to"] = efrom, eto
            key = (efrom, eto, etype)
            if key in graph.edges:
                cur = graph.edges[key]
                for ref in edge.get("refs") or ():
                    if ref not in cur["refs"] and len(cur["refs"]) < REFS_MAX:
                        cur["refs"].append(ref)
                if edge.get("level") in LEVELS and LEVELS.index(edge["level"]) > LEVELS.index(cur["level"]):
                    cur["level"] = edge["level"]
                if not cur.get("summary") and edge.get("summary"):
                    cur["summary"] = edge["summary"]
                if not cur.get("claim_key") and edge.get("claim_key"):
                    cur["claim_key"] = edge["claim_key"]
                if cur.get("weight") is None and edge.get("weight") is not None:
                    cur["weight"] = edge["weight"]
                if edge.get("state") == "contested" or {cur["state"], edge.get("state")} == {"supported", "refuted"}:
                    cur["state"] = "contested"
                cur["changed"] = rev
                cur["updated"] = at
            elif graph.topology == "dag" and directed and graph.has_path(eto, efrom):
                pass  # Drop conflicting concurrent edge that would introduce a cycle in a DAG graph.
            else:
                edge["changed"] = rev
                graph.edges[key] = edge
                graph.invalidate_index()
    elif kind == "update_edge":
        efrom = graph.resolve_id(event["from"])
        eto = graph.resolve_id(event["to"])
        etype = event["type"]
        if not (graph.edge_types.get(etype) or {}).get("directed", True) and efrom > eto:
            efrom, eto = eto, efrom
        key = (efrom, eto, etype)
        if key in graph.edges:
            graph.edges[key].update(copy.deepcopy(event["patch"]))
            graph.edges[key]["changed"] = rev
            graph.edges[key]["updated"] = at
    elif kind == "remove_edge":
        efrom = graph.resolve_id(event["from"])
        eto = graph.resolve_id(event["to"])
        etype = event["type"]
        if not (graph.edge_types.get(etype) or {}).get("directed", True) and efrom > eto:
            efrom, eto = eto, efrom
        if graph.edges.pop((efrom, eto, etype), None) is not None:
            graph.invalidate_index()
    elif kind == "link_workmap":
        link = copy.deepcopy(event["link"])
        link["targets"] = list(dict.fromkeys(graph.resolve_id(t) for t in link.get("targets") or ()))[:TARGETS_MAX]
        link["revision"] = rev
        replaced = False
        for existing in graph.workmap_links:
            if (existing["task_id"] == link["task_id"] and existing["workmap_node"] == link["workmap_node"]
                    and existing["relation"] == link["relation"]):
                for t in link["targets"]:
                    if t not in existing["targets"] and len(existing["targets"]) < TARGETS_MAX:
                        existing["targets"].append(t)
                if link.get("sha256"):
                    existing["sha256"] = link["sha256"]
                existing["at"] = link["at"]
                existing["revision"] = rev
                replaced = True
                break
        if not replaced:
            graph.workmap_links.append(link)
        if link["relation"] in ("produces", "verifies"):
            for tid in link["targets"]:
                node = graph.nodes.get(graph.resolve_id(tid))
                if node is not None and _append_workmap_ref(node["refs"], link["task_id"],
                                                            link["workmap_node"], link.get("sha256")):
                    node["changed"] = rev
                    node["updated"] = at
    elif kind == "stage_proposal":
        prop = copy.deepcopy(event["proposal"])
        prop["revision"] = rev
        graph.proposals[prop["id"]] = prop
    elif kind == "accept_proposal":
        for sub in event.get("applied", ()):
            _replay_event(graph, {**sub, "rev": rev, "at": at})
        prop = graph.proposals.get(event["proposal_id"])
        if prop is not None:
            prop["status"] = "accepted"
            prop["note"] = event.get("note") or None
            prop["resolved_at"] = at
    elif kind == "reject_proposal":
        prop = graph.proposals.get(event["proposal_id"])
        if prop is not None:
            prop["status"] = "rejected"
            prop["reason"] = event.get("reason")
            prop["resolved_at"] = at
    elif kind == "archive":
        graph.archived = True
        graph.archive_reason = event.get("reason") or None
    elif kind == "reopen":
        graph.archived = False
        graph.archive_reason = None
    graph.revision = max(graph.revision, rev)
    is_investigates_link = kind == "link_workmap" and (event.get("link") or {}).get("relation") == "investigates"
    if not is_investigates_link:
        graph.content_revision = max(graph.content_revision, rev)
    if at and STAMP.fullmatch(at):
        graph.updated = at


def fold_records(graph_id: str, records: list[dict]) -> DomainGraph | None:
    """Fold raw parsed JSONL records into a ``DomainGraph``.

    Drops torn/incomplete commits while replaying complete concurrent commits merged via Git
    ``merge=union`` (identified by ``base`` + ``batch``) with monotonically rebased revisions.
    """
    if not records:
        return None
    first = records[0]
    stored_id = first.get("graph_id")
    if stored_id != graph_id:
        raise GraphError("key_collision", f"graph key for {graph_id} already belongs to {stored_id}")
    graph = DomainGraph(graph_id=graph_id)
    committed_rev = 0
    seen_batches: set[str] = set()
    by_commit: list[tuple[int, list[dict]]] = []
    cur_commit: int | None = None
    cur_batch_id: object = None
    cur_batch: list[dict] = []

    def _flush_batch() -> None:
        nonlocal committed_rev, cur_commit, cur_batch_id, cur_batch
        if cur_batch and cur_commit is not None:
            is_dup = isinstance(cur_batch_id, str) and cur_batch_id in seen_batches
            start_rev = cur_batch[0]["rev"]
            end_rev = cur_batch[-1]["rev"]
            contiguous = (end_rev == cur_commit
                          and all(cur_batch[i]["rev"] == start_rev + i for i in range(len(cur_batch))))
            base = cur_batch[0].get("base")
            has_base = isinstance(base, int) and not isinstance(base, bool)
            if not is_dup and contiguous:
                if start_rev == committed_rev + 1 and (not has_base or base == committed_rev):
                    by_commit.append((cur_commit, cur_batch))
                    committed_rev = cur_commit
                    if isinstance(cur_batch_id, str):
                        seen_batches.add(cur_batch_id)
                elif (has_base and isinstance(cur_batch_id, str)
                      and start_rev == base + 1 and 0 <= base <= committed_rev):
                    # Complete concurrent branch batch from git merge=union: rebase logical revisions.
                    new_commit = committed_rev + len(cur_batch)
                    rebased = [
                        {**ev, "rev": committed_rev + 1 + i, "commit": new_commit}
                        for i, ev in enumerate(cur_batch)
                    ]
                    by_commit.append((new_commit, rebased))
                    committed_rev = new_commit
                    seen_batches.add(cur_batch_id)
        cur_commit = None
        cur_batch_id = None
        cur_batch = []

    for record in records:
        if not isinstance(record, dict) or record.get("v") != FORMAT_VERSION:
            continue
        commit = record.get("commit")
        rev = record.get("rev")
        if (isinstance(commit, bool) or not isinstance(commit, int)
                or isinstance(rev, bool) or not isinstance(rev, int)):
            continue
        batch_id = record.get("batch")
        if cur_batch and (commit != cur_commit or batch_id != cur_batch_id
                          or rev != cur_batch[-1]["rev"] + 1):
            _flush_batch()
        if not cur_batch:
            cur_commit = commit
            cur_batch_id = batch_id
            cur_batch = [record]
        else:
            cur_batch.append(record)
    _flush_batch()
    last_touched: list[str] = []
    for _, batch in by_commit:
        last_touched = []
        for event in batch:
            _replay_event(graph, event)
            op = event.get("op")
            if op == "add_node" and isinstance(event.get("node"), dict):
                resolved_id = graph.resolve_id(event["node"]["id"])
                if resolved_id in graph.nodes:
                    last_touched.append(resolved_id)
            elif op == "update_node" and isinstance(event.get("id"), str):
                last_touched.append(graph.resolve_id(event["id"]))
            elif op == "merge_nodes" and isinstance(event.get("target"), str):
                last_touched.append(graph.resolve_id(event["target"]))
            elif op in ("add_edge", "update_edge", "remove_edge"):
                edge_obj = event.get("edge") if op == "add_edge" else event
                if isinstance(edge_obj, dict):
                    for field_name in ("from", "to"):
                        if isinstance(edge_obj.get(field_name), str):
                            last_touched.append(graph.resolve_id(edge_obj[field_name]))
            elif op == "accept_proposal":
                for sub in event.get("applied", ()):
                    sop = sub.get("op")
                    if sop == "add_node" and isinstance(sub.get("node"), dict):
                        last_touched.append(graph.resolve_id(sub["node"]["id"]))
                    elif sop == "update_node" and isinstance(sub.get("id"), str):
                        last_touched.append(graph.resolve_id(sub["id"]))
                    elif sop in ("add_edge", "update_edge", "remove_edge"):
                        eobj = sub.get("edge") if sop == "add_edge" else sub
                        if isinstance(eobj, dict):
                            for fn in ("from", "to"):
                                if isinstance(eobj.get(fn), str):
                                    last_touched.append(graph.resolve_id(eobj[fn]))
    graph.last_touched = list(dict.fromkeys(last_touched))
    return graph


class GraphStore:
    """Per-workspace append-only store of domain and research graphs."""

    def __init__(self, root: Path | str, *, clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.directory = self.root.joinpath(*DIRECTORY)
        self.clock = clock

    def _file_name(self, graph_id: str) -> str:
        return f"{graph_key(graph_id)}.jsonl"

    def _file_path(self, graph_id: str) -> Path:
        found = graph_storage.find_existing(self.root, "domain", graph_key(graph_id))
        if found is not None:
            loc, name = found
            return self.root.joinpath(*loc.parts, name)
        return self.directory / self._file_name(graph_id)

    def _load_at(self, graph_id: str, loc: graph_storage.StoreLocation, name: str) -> DomainGraph | None:
        path = self.root.joinpath(*loc.parts, name)
        with safe_store.store_directory(self.root, loc.parts, create=False, private=False) as directory:
            if directory is None:
                return None
            with safe_store.store_file(directory, name, os.O_RDONLY, "rb", private=False) as handle:
                if handle is None:
                    return None
                raw = handle.read(MAX_STORE_BYTES + 1)
        records = safe_store.read_records(raw, MAX_STORE_BYTES, path, keep=lambda r: isinstance(r, dict))
        folded = fold_records(graph_id, records)
        if folded is not None:
            folded.location = f"{loc.rel_dir}/{name}"
            folded.git_tracked = loc.tracked
        return folded

    def load(self, graph_id: str, *, project_dir: object = None) -> DomainGraph | None:
        graph_id = _graph_id(graph_id)
        found = graph_storage.resolve_target(
            self.root, "domain", graph_id, graph_key(graph_id), project_dir=project_dir, create=False)
        if found is None:
            return None
        loc, name = found
        return self._load_at(graph_id, loc, name)

    def list_graphs(self, *, limit: int = LIST_LIMIT, project_dir: object = None) -> tuple[list[DomainGraph], int]:
        """Return ``(graphs, total)``, newest modified first across all configured locations."""
        entries: list[tuple[float, graph_storage.StoreLocation, str]] = []
        seen_keys: set[str] = set()
        for loc in graph_storage.locations(self.root, "domain", project_dir=project_dir):
            with safe_store.store_directory(self.root, loc.parts, create=False, private=False) as directory:
                if directory is None:
                    continue
                try:
                    names = os.listdir(directory)
                except OSError:
                    continue
                for name in names:
                    key = graph_storage.extract_key(name)
                    if key is None or key in seen_keys:
                        continue
                    try:
                        info = _stat_entry(directory, name)
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    seen_keys.add(key)
                    entries.append((info.st_mtime, loc, name))
        entries.sort(key=lambda item: (item[0], item[2]), reverse=True)
        total = len(entries)
        graphs: list[DomainGraph] = []
        for _, loc, name in entries[:limit]:
            try:
                path = self.root.joinpath(*loc.parts, name)
                with safe_store.store_directory(self.root, loc.parts, create=False, private=False) as directory:
                    if directory is None:
                        continue
                    with safe_store.store_file(directory, name, os.O_RDONLY, "rb", private=False) as handle:
                        if handle is None:
                            continue
                        raw = handle.read(MAX_STORE_BYTES + 1)
                records = safe_store.read_records(raw, MAX_STORE_BYTES, path, keep=lambda r: isinstance(r, dict))
                if not records:
                    continue
                gid = records[0].get("graph_id")
                if (not isinstance(gid, str) or not GRAPH_ID.fullmatch(gid)
                        or graph_storage.extract_key(name) != graph_key(gid)):
                    continue
                folded = fold_records(gid, records)
                if folded is not None:
                    folded.location = f"{loc.rel_dir}/{name}"
                    folded.git_tracked = loc.tracked
                    graphs.append(folded)
            except (StoreError, OSError):
                continue
        return graphs, total

    def apply(self, graph_id: str, ops: object, expected_revision: int | None = None, *,
              propose: bool = False, proposal_meta: dict | None = None,
              project_dir: object = None) -> dict:
        """Apply 1..50 operations atomically, or stage them as a proposal."""
        graph_id = _graph_id(graph_id)
        if not isinstance(ops, list) or not (1 <= len(ops) <= MAX_OPS):
            raise GraphError("invalid_request", f"ops must be a list of 1 to {MAX_OPS} operations")
        if expected_revision is not None and (isinstance(expected_revision, bool) or not isinstance(expected_revision, int)
                                              or expected_revision < 0):
            raise GraphError("invalid_request", "expected_revision must be a non-negative integer")
        gkey = graph_key(graph_id)
        with graph_storage.item_creation_lock(self.root, "domain", gkey):
            existing = graph_storage.find_existing(self.root, "domain", gkey, extra_project_dir=project_dir)
            if existing is not None and expected_revision == 0:
                ex_loc, ex_name = existing
                ex_graph = self._load_at(graph_id, ex_loc, ex_name)
                ex_rev = ex_graph.revision if ex_graph is not None else 0
                if ex_rev != 0:
                    raise GraphError("revision_conflict", f"graph {graph_id} is at revision {ex_rev}, not 0")
            resolved = graph_storage.resolve_target(
                self.root, "domain", graph_id, gkey, project_dir=project_dir, create=True)
            assert resolved is not None
            loc, name = resolved
            if loc.tracked and existing is None:
                # Validate before creating tracked directories or updating .agents-graphs.json.
                if expected_revision is not None and expected_revision != 0:
                    raise GraphError("revision_conflict", f"graph {graph_id} is at revision 0, not {expected_revision}")
                if propose or proposal_meta is not None:
                    raise GraphError("not_initialized", f"graph {graph_id} must be initialized before staging proposals")
                trial = DomainGraph(graph_id=graph_id)
                trial_now = _iso(self.clock())
                for idx, op in enumerate(ops):
                    _apply_one(trial, op, where=f"ops[{idx}]", rev=idx + 1, at=trial_now, touched=[])
            if loc.tracked:
                graph_storage.prepare_tracked_bundle(self.root, loc.base_parts, track_results=loc.track_results)
            path = self.root.joinpath(*loc.parts, name)
            private = not loc.tracked
            git_ignore = None if loc.tracked else safe_store.IGNORE_TEXT
            with safe_store.store_directory(self.root, loc.parts, create=True, private=private,
                                            git_ignore=git_ignore) as directory, \
                    safe_store.store_file(directory, name, os.O_RDWR | os.O_CREAT | os.O_APPEND, "r+b",
                                          private=private) as handle, \
                    safe_store.exclusive(handle, path):
                handle.seek(0)
                raw = handle.read(MAX_STORE_BYTES + 1)
                records = safe_store.read_records(raw, MAX_STORE_BYTES, path, keep=lambda r: isinstance(r, dict))
                current = fold_records(graph_id, records) if records else DomainGraph(graph_id=graph_id)
                if expected_revision is not None and current.revision != expected_revision:
                    raise GraphError("revision_conflict", f"graph {graph_id} is at revision {current.revision}, "
                                                          f"not {expected_revision}")
                now = _iso(self.clock())
                if propose or proposal_meta is not None:
                    res = self._stage_proposal(handle, path, current, ops, now, proposal_meta or {})
                else:
                    res = self._apply_canonical(handle, path, current, ops, now)
        res["location"] = f"{loc.rel_dir}/{name}"
        res["git_tracked"] = loc.tracked
        return res

    def _apply_canonical(self, handle, path: Path, current: DomainGraph, ops: list[dict], now: str) -> dict:
        working = copy.deepcopy(current)
        touched: list[str] = []
        events: list[dict] = []
        base_rev = working.revision
        for idx, op in enumerate(ops):
            rev = base_rev + idx + 1
            payload = _apply_one(working, op, where=f"ops[{idx}]", rev=rev, at=now, touched=touched)
            events.append(copy.deepcopy(payload))
        commit_rev = base_rev + len(events)
        batch_id = uuid.uuid4().hex[:12]
        lines = []
        for idx, payload in enumerate(events):
            record = {"v": FORMAT_VERSION, "graph_id": current.graph_id, "rev": base_rev + idx + 1,
                      "base": base_rev, "commit": commit_rev, "batch": batch_id, "at": now, **payload}
            lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True))
        blob = ("\n".join(lines) + "\n").encode("utf-8")
        safe_store.append_line(handle, blob, MAX_STORE_BYTES, path)
        return {
            "status": "applied",
            "graph_id": current.graph_id,
            "revision": commit_rev,
            "changed": list(dict.fromkeys(touched)),
            "node_count": len(working.nodes),
            "edge_count": len(working.edges),
        }

    def _stage_proposal(self, handle, path: Path, current: DomainGraph, ops: list[dict],
                        now: str, meta: dict) -> dict:
        if not current.initialized:
            raise GraphError("not_initialized", f"graph {current.graph_id} must be initialized before staging proposals")
        if current.archived:
            raise GraphError("graph_archived", f"graph {current.graph_id} is archived")
        open_count = sum(1 for p in current.proposals.values() if p["status"] == "pending")
        if open_count >= MAX_PROPOSALS_OPEN:
            raise GraphError("proposals_full", f"graph has {open_count} pending proposals; accept or reject some first")
        for idx, op in enumerate(ops):
            if not isinstance(op, dict) or op.get("op") not in PROPOSAL_ALLOWED_OPS:
                raise GraphError("proposal_op_forbidden",
                                 f"ops[{idx}]: staged proposals allow only {', '.join(sorted(PROPOSAL_ALLOWED_OPS))}")
        # Stamp provenance and dry-run validate on a clone without mutating canonical state.
        prov_refs: list[str] = []
        w_task = meta.get("workmap_task")
        w_node = meta.get("workmap_node")
        sha = meta.get("result_sha256")
        if w_task and w_node:
            prov_refs.append(f"workmap:{w_task}/{w_node}" + (f"@{sha[:16]}" if sha else ""))
        stamped_ops = _inject_provenance(ops, prov_refs, meta.get("default_level"))
        working = copy.deepcopy(current)
        touched: list[str] = []
        warnings: list[str] = []
        for idx, op in enumerate(stamped_ops):
            # Flag updates that touch V3/V4 canonical nodes so parent notices during review.
            if op.get("op") == "update_node" and isinstance(op.get("id"), str):
                target = working.nodes.get(working.resolve_id(op["id"]))
                if target is not None and target["level"] in ("V3", "V4"):
                    warnings.append(f"modifies {target['level']} canonical node {target['id']}")
            _apply_one(working, op, where=f"ops[{idx}]", rev=working.revision + idx + 1, at=now,
                       touched=touched, allow_proposal_ops=False)
        pid = f"p-{uuid.uuid4().hex[:10]}"
        base_rev = current.revision
        rev = base_rev + 1
        proposal = {
            "id": pid,
            "status": "pending",
            "created": now,
            "resolved_at": None,
            "author": meta.get("author") or "worker",
            "contract_revision": meta.get("contract_revision"),
            "workmap_task": w_task,
            "workmap_node": w_node,
            "result_sha256": sha,
            "summary": _text("proposal.summary", meta["summary"], SUMMARY_MAX, allow_empty=True)
            if meta.get("summary") else f"{len(ops)} staged ops touching {len(dict.fromkeys(touched))} nodes",
            "ops": stamped_ops,
            "warnings": warnings,
            "note": None,
            "reason": None,
            "revision": rev,
        }
        record = {"v": FORMAT_VERSION, "graph_id": current.graph_id, "rev": rev, "base": base_rev,
                  "commit": rev, "batch": uuid.uuid4().hex[:12], "at": now,
                  "op": "stage_proposal", "proposal": proposal}
        blob = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        safe_store.append_line(handle, blob, MAX_STORE_BYTES, path)
        return {
            "status": "proposed",
            "graph_id": current.graph_id,
            "proposal_id": pid,
            "revision": rev,
            "ops_count": len(stamped_ops),
            "touched": list(dict.fromkeys(touched)),
            "warnings": warnings,
        }

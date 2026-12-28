"""Advisory flow and claim hints for subagent preparation and validation.

Hints are read-only, size-bounded, subprocess-free, and strictly scoped to an authorized
workspace:
- Flow hints read only ``builtin:`` flows and the primary library's ``repo:`` flows for the
  matched workspace (never ``user:`` flows and never ``AGENTS_FLOW_LIBRARIES``), matching
  repository flow groups purely from files on disk without spawning ``git``.
- Claim hints read ``data/claims/claims.jsonl`` only while its size is at most
  ``HINT_MAX_STORE_BYTES`` (1 MiB), using lowercase ASCII/English tokenization.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from src import safe_store
from src.claims import model as claim_model
from src.claims.store import STORE_FILE, Claim, ClaimStore, normalize
from src.flows import FLOW_ID, MAX_FLOW_BYTES, FlowCatalog, flow_title
from src.safe_store import StoreError
from src.schemas.subagent import ValidationResponse
from src.user_flows import REPO_LOCAL, REPO_META, normalize_origin

HINT_MAX_STORE_BYTES = 1024 * 1024
MAX_HINTS = 3
MAX_HINT_CHARS = 140
_RESULT_SCAN_CHARS = 8192
_ASCII_TOKEN = re.compile(r"[a-z0-9][a-z0-9_./:-]{2,}")
_TOKEN_PART = re.compile(r"[a-z0-9_]{3,}")
_REMOTE_ORIGIN_RE = re.compile(
    r'\[remote\s+"origin"\][^\[]*?^\s*url\s*=\s*(.+?)\s*$',
    re.MULTILINE | re.DOTALL,
)
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "are", "was", "were",
    "has", "have", "had", "not", "but", "can", "will", "all", "any", "its", "only",
    "when", "where", "which", "while", "after", "before", "under", "over", "each",
    "both", "does", "did", "done", "use", "used", "using", "uses", "new", "one", "two",
    "may", "must", "should", "without", "within", "still", "always", "never",
    "check", "checks", "task", "work", "file", "files", "path", "code", "run", "flow",
})


def _english_tokens(text: str) -> set[str]:
    """Lowercase ASCII tokens for advisory matching (paths, identifiers, English words)."""
    lowered = normalize(text)
    tokens: set[str] = set()
    for match in _ASCII_TOKEN.findall(lowered):
        cleaned = match.strip(".:/-")
        if len(cleaned) >= 3 and cleaned not in _STOPWORDS:
            tokens.add(cleaned)
        for part in _TOKEN_PART.findall(cleaned):
            if len(part) >= 3 and part not in _STOPWORDS:
                tokens.add(part)
    return tokens


def _clip(text: str, limit: int = MAX_HINT_CHARS) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def _primary_user_flows_dir(catalog: FlowCatalog) -> Path:
    configured = os.environ.get("AGENTS_USER_FLOWS_DIR")
    return Path(configured).expanduser().resolve() if configured else catalog.directory / ".user"


def _git_origin_no_subprocess(repo_root: Path) -> str | None:
    """Read ``remote.origin.url`` directly from ``.git/config`` without spawning ``git``."""
    try:
        dot_git = repo_root / ".git"
        git_dir: Path | None = None
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            head = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if head.startswith("gitdir:"):
                raw_dir = Path(head.split(":", 1)[1].strip())
                git_dir = raw_dir if raw_dir.is_absolute() else (repo_root / raw_dir)
                commondir = git_dir / "commondir"
                if commondir.is_file():
                    rel = commondir.read_text(encoding="utf-8", errors="ignore").strip()
                    git_dir = (git_dir / rel).resolve()
        if git_dir is None:
            return None
        config_path = git_dir / "config"
        if not config_path.is_file() or config_path.stat().st_size > 256 * 1024:
            return None
        text = config_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = _REMOTE_ORIGIN_RE.search(text)
    return normalize_origin(match.group(1)) if match else None


def _expected_repo_keys(repo_root: Path) -> set[str]:
    """Candidate ``repos/<key>`` names for ``repo_root`` computed purely in Python."""
    keys: set[str] = set()
    origin = _git_origin_no_subprocess(repo_root)
    if origin:
        key = re.sub(r"[^a-z0-9._-]+", "-", origin).strip("-.")
        if len(key) > 96:
            key = f"{key[:80]}-{hashlib.sha256(origin.encode()).hexdigest()[:8]}"
        if key:
            keys.add(key)
    name = re.sub(r"[^a-z0-9._-]+", "-", repo_root.name.lower()).strip("-.") or "repo"
    keys.add(f"{name[:60]}-{hashlib.sha256(str(repo_root).encode()).hexdigest()[:8]}")
    return keys


def _read_json_dict(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_flow_title(path: Path, flow_id: str) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            return flow_id
        with path.open("rb") as handle:
            raw = handle.read(min(MAX_FLOW_BYTES, 8192))
        return flow_title(raw.decode("utf-8", errors="ignore"), flow_id)
    except OSError:
        return flow_id


def _repo_flows(repo_root: Path, catalog: FlowCatalog) -> list[tuple[str, str, str]]:
    """``(qualified_id, flow_id, title)`` for ``repo:`` flows of ``repo_root`` only.

    Reads only the primary personal library's ``repos/`` directory: never ``common/`` (``user:``)
    and never ``AGENTS_FLOW_LIBRARIES``.
    """
    repos_dir = _primary_user_flows_dir(catalog) / "repos"
    if not repos_dir.is_dir() or repos_dir.is_symlink():
        return []
    try:
        resolved_root = repo_root.resolve()
    except OSError:
        return []
    expected_keys = _expected_repo_keys(resolved_root)
    matched_dirs: list[Path] = []
    try:
        entries = sorted(repos_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or entry.is_symlink():
            continue
        matched = entry.name in expected_keys
        if not matched:
            for meta_name in (REPO_LOCAL, REPO_META):
                meta = _read_json_dict(entry / meta_name)
                recorded = meta.get("path")
                if isinstance(recorded, str):
                    try:
                        if Path(recorded).resolve() == resolved_root:
                            matched = True
                            break
                    except OSError:
                        continue
        if matched:
            matched_dirs.append(entry)
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for directory in matched_dirs:
        try:
            md_files = sorted(directory.glob("*.md"))
        except OSError:
            continue
        for md_path in md_files:
            stem = md_path.stem
            if not FLOW_ID.fullmatch(stem) or md_path.is_symlink() or stem in seen:
                continue
            seen.add(stem)
            found.append((f"repo:{stem}", stem, _read_flow_title(md_path, stem)))
    return found


def _builtin_flows(catalog: FlowCatalog) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for flow_id in catalog.ids():
        path = catalog.directory / f"{flow_id}.md"
        found.append((f"builtin:{flow_id}", flow_id, _read_flow_title(path, flow_id)))
    return found


def _matching_flows(task: str, repo_root: Path | None) -> list[str]:
    catalog = FlowCatalog()
    candidates = (_repo_flows(repo_root, catalog) if repo_root is not None else []) + _builtin_flows(catalog)
    lowered_task = task.lower()
    task_tokens = _english_tokens(task)
    scored: list[tuple[int, int, str]] = []
    for qualified_id, flow_id, title in candidates:
        exact_id = re.search(rf"(?<![a-z0-9-]){re.escape(flow_id)}(?![a-z0-9-])", lowered_task) is not None
        flow_tokens = _english_tokens(f"{flow_id.replace('-', ' ')} {title}")
        overlap = len(task_tokens & flow_tokens)
        if not (exact_id or overlap >= 2):
            continue
        is_repo = 1 if qualified_id.startswith("repo:") else 0
        score = (5 if exact_id else 0) + overlap
        scored.append((is_repo, score, qualified_id))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[2] for item in scored[:3]]


def _read_claims_bounded(repo_root: Path) -> list[Claim]:
    """Read workspace claims only while ``claims.jsonl`` fits ``HINT_MAX_STORE_BYTES``."""
    store = ClaimStore(repo_root)
    try:
        with safe_store.store_directory(store.root, store.DIRECTORY, create=False, private=False) as directory:
            if directory is None:
                return []
            with safe_store.store_file(directory, STORE_FILE, os.O_RDONLY, "rb", private=False) as handle:
                if handle is None:
                    return []
                if os.fstat(handle.fileno()).st_size > HINT_MAX_STORE_BYTES:
                    return []
                raw = handle.read(HINT_MAX_STORE_BYTES + 1)
                if len(raw) > HINT_MAX_STORE_BYTES:
                    return []
                events = store._parse(raw)
    except (StoreError, OSError):
        return []
    return list(ClaimStore._group(events).values())


def _matching_claims(repo_root: Path, text: str, *, limit: int = 3) -> list[tuple[Claim, claim_model.Assessment]]:
    claims = _read_claims_bounded(repo_root)
    if not claims or not text:
        return []
    now = ClaimStore(repo_root).clock()
    norm_text = normalize(text)
    text_tokens = _english_tokens(text)
    scored: list[tuple[int, int, float, Claim, claim_model.Assessment]] = []
    for claim in claims:
        norm_subj = normalize(claim.subject)
        subj_match = len(norm_subj) >= 4 and norm_subj in norm_text
        key_match = claim.key in norm_text
        claim_tokens = _english_tokens(claim.text)
        all_tokens = _english_tokens(claim.subject) | claim_tokens
        claim_overlap = len(text_tokens & claim_tokens)
        all_overlap = len(text_tokens & all_tokens)
        if not (key_match or (subj_match and claim_overlap >= 1) or all_overlap >= 3):
            continue
        assessment = claim.assess(now)
        urgent = 1 if assessment.state in ("contested", "stale") else 0
        score = (5 if key_match else 0) + (3 if subj_match else 0) + all_overlap
        scored.append((urgent, score, assessment.last_at, claim, assessment))
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [(item[3], item[4]) for item in scored[:limit]]


def preparation_hints(
    *,
    task: str,
    context: list[str] | None = None,
    repo_root: Path | None = None,
) -> list[str] | None:
    """Concise advisory hints for ``get_subagent_context`` (max 3 items, <= 140 chars each)."""
    hints: list[str] = []
    flows = _matching_flows(task, repo_root)
    if flows:
        hints.append(_clip(f"Related flows: {', '.join(flows)} (consult with get_flow or run_flow)."))
    if repo_root is not None:
        query_text = " ".join([task, *(context or [])[:5]])
        matched = _matching_claims(repo_root, query_text, limit=3)
        if matched:
            flagged = [claim.key for claim, assess in matched if assess.state in ("contested", "stale")]
            if flagged:
                states = sorted({assess.state for _, assess in matched if assess.state in ("contested", "stale")})
                label = "/".join(states)
                hints.append(_clip(
                    f"Workspace has {label} claims matching this task ({', '.join(flagged)}); "
                    "check claim_lookup first."
                ))
            else:
                keys = [claim.key for claim, _ in matched]
                hints.append(_clip(
                    f"Related workspace claims ({', '.join(keys)}): check claim_lookup; "
                    "pass facts to workers only as pinned artifacts."
                ))
    return hints[:MAX_HINTS] or None


def _result_text_sample(result: Any) -> str:
    if isinstance(result, str):
        return result[:_RESULT_SCAN_CHARS]
    try:
        return json.dumps(result, ensure_ascii=False)[:_RESULT_SCAN_CHARS]
    except (TypeError, ValueError):
        return ""


def validation_hints(
    *,
    response: ValidationResponse,
    contract: dict,
    result: Any,
    repo_root: Path | None = None,
) -> list[str] | None:
    """Concise advisory hints for ``validate_subagent_result`` on valid results."""
    if not response.valid or repo_root is None:
        return None
    sample = _result_text_sample(result)
    matched = _matching_claims(repo_root, sample, limit=3)
    if not matched:
        return None
    hints: list[str] = []
    flagged = [claim.key for claim, assess in matched if assess.state in ("contested", "stale")]
    if flagged:
        states = sorted({assess.state for _, assess in matched if assess.state in ("contested", "stale")})
        label = "/".join(states)
        hints.append(_clip(
            f"Validated result touches {label} claims ({', '.join(flagged)}); "
            "consider recording fresh verdicts with claim_record."
        ))
    elif isinstance(contract, dict) and contract.get("result_type") in ("research", "review"):
        keys = [claim.key for claim, _ in matched]
        hints.append(_clip(
            f"Validated result relates to workspace claims ({', '.join(keys)}); "
            "check claim_lookup if any verdict changed."
        ))
    return hints[:MAX_HINTS] or None

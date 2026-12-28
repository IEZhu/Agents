"""Bounded, hardened 40-hex commit SHA verification for ``get_subagent_context``.

Warns the parent when a prepared worker brief cites a 40-hex commit ID that does
not resolve to any commit in the authorized workspace's git repository. Designed
as a standalone advisory preflight helper with strict process and filesystem
boundaries:

- Sets ``GIT_CEILING_DIRECTORIES`` to the workspace parent so git never climbs
  into an unrelated ancestor repository.
- Never passes ``safe.directory=*`` and skips repositories whose
  ``objects/info/alternates`` references paths outside the repository tree.
- Strips inherited ``GIT_*`` repo/config overrides, sets ``GIT_NO_LAZY_FETCH=1``,
  ``GIT_TERMINAL_PROMPT=0``, and ``-c core.fsmonitor=false``.
- Bounds concurrency with a process-wide semaphore and routes subprocess I/O
  through temporary files to avoid pipe deadlocks; output is capped at
  ``MAX_WARNING_CHARS`` (600 characters).
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading

from src import executables

COMMIT_SHA_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{40}(?![0-9A-Za-z])")
MAX_SHAS = 20
TIMEOUT_SECONDS = 2.0
MAX_WARNING_CHARS = 600
MAX_STDOUT_BYTES = 32 * 1024
_GIT_SEMAPHORE = threading.Semaphore(4)
_GIT_OVERRIDES = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_INDEX_FILE",
})


def _is_unsafe_path(path: Path) -> bool:
    raw = str(path)
    return not raw or "\x00" in raw or raw.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./"))


def _git_common_dir(repo_root: Path) -> Path | None:
    """Resolve the repository's git common directory strictly from ``repo_root/.git``."""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_symlink():
            return None
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            head = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if not head.startswith("gitdir:"):
                return None
            raw_dir = Path(head.split(":", 1)[1].strip())
            git_dir = (raw_dir if raw_dir.is_absolute() else (repo_root / raw_dir)).resolve()
            commondir = git_dir / "commondir"
            if commondir.is_file() and not commondir.is_symlink():
                rel = commondir.read_text(encoding="utf-8", errors="ignore").strip()
                return (git_dir / rel).resolve()
            return git_dir
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _has_external_alternates(common_dir: Path) -> bool:
    """Return True if ``objects/info/alternates`` exists and points outside ``common_dir``."""
    alternates = common_dir / "objects" / "info" / "alternates"
    try:
        if not alternates.exists():
            return False
        if alternates.is_symlink():
            return True
        text = alternates.read_text(encoding="utf-8", errors="ignore")
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            target = Path(line)
            resolved = (target if target.is_absolute() else (common_dir / "objects" / target)).resolve()
            if not resolved.is_relative_to(common_dir):
                return True
    except (OSError, RuntimeError, ValueError):
        return True
    return False


def extract_commit_shas(texts: list[str]) -> list[str]:
    """Distinct 40-hex commit IDs in order, up to ``MAX_SHAS`` (64-hex hashes excluded)."""
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        for match in COMMIT_SHA_RE.finditer(text):
            sha = match.group(0)
            if sha not in seen:
                seen.add(sha)
                found.append(sha)
                if len(found) >= MAX_SHAS:
                    return found
    return found


def _hardened_git_env(repo_root: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in _GIT_OVERRIDES and not key.startswith("GIT_CONFIG")
    }
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CEILING_DIRECTORIES"] = str(repo_root.parent)
    return env


def missing_commit_shas(repo_root: Path, shas: list[str]) -> list[str] | None:
    """Return the subset of ``shas`` not found as commits in ``repo_root``, or None if skipped."""
    if not shas or _is_unsafe_path(repo_root):
        return None
    try:
        resolved = repo_root.resolve()
        if not resolved.is_dir():
            return None
    except (OSError, RuntimeError):
        return None
    common_dir = _git_common_dir(resolved)
    if common_dir is None or _has_external_alternates(common_dir):
        return None
    try:
        git_bin = executables.path("git")
    except FileNotFoundError:
        return None

    queries = "".join(f"{sha}^{{commit}}\n" for sha in shas).encode("ascii")
    if not _GIT_SEMAPHORE.acquire(timeout=TIMEOUT_SECONDS):
        return None
    try:
        with tempfile.TemporaryFile() as stdin_file, tempfile.TemporaryFile() as stdout_file:
            stdin_file.write(queries)
            stdin_file.seek(0)
            completed = subprocess.run(
                [git_bin, "--no-pager", "-c", "core.fsmonitor=false", "-C", str(resolved),
                 "cat-file", "--batch-check"],
                stdin=stdin_file,
                stdout=stdout_file,
                stderr=subprocess.DEVNULL,
                env=_hardened_git_env(resolved),
                timeout=TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            if completed.returncode != 0:
                return None
            stdout_file.seek(0)
            raw_out = stdout_file.read(MAX_STDOUT_BYTES).decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    finally:
        _GIT_SEMAPHORE.release()

    lines = raw_out.splitlines()
    if len(lines) != len(shas):
        return None
    missing = [sha for sha, line in zip(shas, lines) if line.endswith(" missing")]
    return missing


def unread_sha_warnings(
    *,
    task: str,
    acceptance_criteria: list[str],
    context: list[str],
    scope: list[str],
    non_goals: list[str],
    repo_root: Path | None,
) -> list[str] | None:
    """Return a single bounded warning when cited 40-hex SHAs are missing from ``repo_root``."""
    if repo_root is None:
        return None
    shas = extract_commit_shas([task, *acceptance_criteria, *context, *scope, *non_goals])
    if not shas:
        return None
    missing = missing_commit_shas(repo_root, shas)
    if not missing:
        return None
    shown = ", ".join(missing[:4])
    more = f" (+{len(missing) - 4} more)" if len(missing) > 4 else ""
    warning = (
        f"Unread commit SHA warning: {shown}{more} not found as a commit in the workspace git "
        "repository. Verify each SHA with `git rev-parse` or `git fetch` before launching the "
        "worker so it inspects the intended commits."
    )
    if len(warning) > MAX_WARNING_CHARS:
        warning = warning[: MAX_WARNING_CHARS - 1].rstrip() + "…"
    return [warning]

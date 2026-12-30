"""CI content-hygiene guard for the public centralized hook platform (Tier 2).

Ensures no personal paths, personal rule references, or Cyrillic text leak into
``src/hooks/`` or ``bridge/hook_shim.*``.
"""
from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
FORBIDDEN_PATTERNS = (
    re.compile(r"~/\.claude\b"),
    re.compile(r"/Users/"),
    re.compile(r"\bccd-[a-z0-9-]+\b"),
    re.compile(r"\bwebsearch-mode\b"),
    re.compile(r"\btracked CLAUDE\.md\b"),
)


def _hook_sources() -> list[Path]:
    files = sorted((ROOT / "src" / "hooks").rglob("*.py"))
    for name in ("hook_shim.py", "hook_shim.mjs"):
        candidate = ROOT / "bridge" / name
        if candidate.is_file():
            files.append(candidate)
    return files


def test_hook_platform_sources_contain_no_personal_rules_or_cyrillic():
    sources = _hook_sources()
    assert sources, "expected hook platform sources under src/hooks/ and bridge/"
    violations: list[str] = []
    for path in sources:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT).as_posix()
        if CYRILLIC_RE.search(text):
            violations.append(f"{rel}: contains Cyrillic characters")
        for pattern in FORBIDDEN_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel}: matches forbidden pattern {pattern.pattern!r}")
    assert not violations, "\n".join(violations)

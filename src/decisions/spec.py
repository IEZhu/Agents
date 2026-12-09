"""The decision log's specification: the addenda this reader knows, pinned by hash.

The specification is append-only (docs/decisions-spec/): ``0000-core.md`` is the core, and every
extension is a new numbered addendum that only adds. An addendum is named by its four-digit id and
identified by the SHA-256 of its file's bytes, which this table pins; tests/test_decisions_chain.py
fails when a listed file's bytes change. A log records in a ``spec`` event when each addendum came
into force, and every header names in ``uses`` the addenda it relies on beyond the core.
"""
from __future__ import annotations

from pathlib import Path
import re

CORE = "0000"
ADDENDA = {
    "0000": "sha256:7239b3d060067707f0342d5515f179d1a723d452d3aa182a56aa3adb6f26aa4d",
}
ADDENDUM_ID = re.compile(r"[0-9]{4}")
DIRECTORY = Path(__file__).resolve().parents[2] / "docs" / "decisions-spec"

# The event kinds the core defines. A kind a reader does not know stays in the chain, is verified
# by hash and signature and changes nothing in the folded state.
DECISION_KINDS = ("ask", "withdraw", "answer", "defer", "comment", "reopen", "outcome", "reveal", "publish")
LOG_KINDS = ("signer", "spec", "origin")
# The log events a signer signs: an origin it adds. The others are never signed.
SIGNED_LOG_KINDS = ("origin",)
# The events that open a decision's entries: the opening itself, and a later publish of what followed.
SHARING_KINDS = ("reveal", "publish")
KINDS = DECISION_KINDS + LOG_KINDS


def known(addendum: str) -> bool:
    return addendum in ADDENDA


def addendum_file(addendum: str, directory: Path = DIRECTORY) -> Path | None:
    """The file of a numbered addendum, ``<id>-<slug>.md``; None when there is none."""
    found = sorted(directory.glob(f"{addendum}-*.md"))
    return found[0] if found else None

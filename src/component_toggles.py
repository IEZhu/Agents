"""Installation-wide on/off switches for rules, skills and implants.

State lives in the git-ignored ``flows/.user/components.json`` (``AGENTS_USER_FLOWS_DIR``
overrides the directory, as for personal flows)::

    {"disabled": {"rules": ["no-fabrication"], "skills": [], "implants": []}}

Only disabled IDs are stored, so everything is enabled by default. The rules in
``config.MANDATORY_RULES`` have no switch: ``set_enabled`` refuses to turn one off, and
one that the file names anyway (edited by hand, synced from another machine) stays on.
A file that is not valid as a whole is ignored as a whole. Rules use their
``name``; skills and implants use the file name without ``.mdc``. The file is read
fresh on every call, so a change made in the web UI reaches the next bundle that any
process of the installation builds. Writes are atomic under the library's lock, and
a change goes to the listeners of ``src.user_library``. A missing, unreadable or
malformed file means "everything enabled": a switch must never turn an activation
into an error.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from src import user_library
from src.engine.config import FLOWS_DIR, MANDATORY_RULES
from src.file_lock import file_lock

KINDS = ("rules", "skills", "implants")
_ID = re.compile(r"[A-Za-z0-9_-]+")


class ToggleError(ValueError):
    """The request names an unknown kind, an invalid component ID or a rule without a switch."""


def is_mandatory(kind: str, component_id: str) -> bool:
    """Whether the component has no switch: nothing turns it off."""
    return kind == "rules" and component_id in MANDATORY_RULES


def _path() -> Path:
    configured = os.environ.get("AGENTS_USER_FLOWS_DIR")
    root = Path(configured).expanduser() if configured else Path(FLOWS_DIR) / ".user"
    return root / "components.json"


def _read() -> dict[str, set[str]]:
    """The stored state, or everything enabled when any part of the file is malformed."""
    try:
        with _path().open(encoding="utf-8") as stream:
            data = json.load(stream)
        disabled = data["disabled"]
        if not isinstance(disabled, dict):
            raise ValueError("disabled must be an object")
        if set(disabled) - set(KINDS):
            raise ValueError("unknown component kind in disabled")
        result = {kind: set() for kind in KINDS}
        for kind in KINDS:
            values = disabled.get(kind, [])
            if not isinstance(values, list) or not all(
                    isinstance(v, str) and _ID.fullmatch(v) for v in values):
                raise ValueError(f"{kind} must be a list of component IDs")
            result[kind] = {value for value in values if not is_mandatory(kind, value)}
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return {kind: set() for kind in KINDS}


def disabled(kind: str) -> frozenset[str]:
    """IDs currently switched off for ``kind``; empty when nothing is stored."""
    if kind not in KINDS:
        raise ToggleError(f"unknown component kind: {kind!r}")
    return frozenset(_read()[kind])


def is_enabled(kind: str, component_id: str) -> bool:
    return component_id not in disabled(kind)


def set_enabled(kind: str, component_id: str, enabled: bool) -> None:
    """Switch one component on or off.

    Raises ``ToggleError`` for a bad kind or ID, and for turning a mandatory rule off.
    """
    if kind not in KINDS:
        raise ToggleError(f"unknown component kind: {kind!r}")
    if not isinstance(component_id, str) or not _ID.fullmatch(component_id):
        raise ToggleError(f"invalid component ID: {component_id!r}")
    if not enabled and is_mandatory(kind, component_id):
        raise ToggleError(f"component_mandatory: the rule {component_id} cannot be switched off")
    path = _path()
    root = path.parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    changed = []
    try:
        with file_lock(root / ".lock"):
            state = _read()
            if enabled:
                state[kind].discard(component_id)
            else:
                state[kind].add(component_id)
            payload = json.dumps(
                {"disabled": {k: sorted(state[k]) for k in KINDS}}, indent=2,
            ).encode("utf-8") + b"\n"
            try:
                unchanged = path.read_bytes() == payload
            except OSError:
                unchanged = False
            if not unchanged:
                user_library.atomic_write(path, payload)
                changed.append(path.name)
            changed += user_library.ensure_root_files(root)
    finally:
        user_library.notify(root, changed)

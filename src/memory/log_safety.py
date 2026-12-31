"""Pre-write safety checks for ``log_interaction``: redaction, glued-parameter detection, and revises guard."""
from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any

from src.memory.turn_redaction import environment_secrets, redact

WITHHELD_FIELD = "[withheld: redaction could not verify this field is free of secrets]"
REDACTION_DEADLINE_SECONDS = 5.0
SHORT_REVISION_MIN_CHARS = 200
SHORT_REVISION_RATIO = 0.25

# Narrowed to explicit tool-call parameter/invoke XML markup so ordinary prose discussing
# bare tags such as </action> or </query> does not trigger false positives.
GLUED_PARAMETER_RE = re.compile(
    r"<(?:\w+:)?parameter\s+name=[\"'][^\"']+[\"']>"
    r"|</(?:\w+:)?parameter>"
    r"|<(?:\w+:)?invoke\s+name=[\"'][^\"']+[\"']>"
)


def _redact_text(text: str, known: tuple[str, ...], deadline: float) -> tuple[str, bool]:
    """Wrapper around ``turn_redaction.redact`` so tests can substitute redaction behavior."""
    return redact(text, known, deadline)


def answer_body(text: str) -> str:
    """``text`` without the footer it ends with, whitespace collapsed: what a short note is measured by.

    The footer is the end of the text from its last ``**Agent**:`` on, when that is one line that names
    the skills too, as every footer the server builds does. A label anywhere else is part of the text.
    An entry's one-line outcome is measured alike, so the footer need not begin its line."""
    text = text.rstrip()
    start = text.rfind("**Agent**:")
    footer = text[start:] if start >= 0 else ""
    ends = "\n" not in footer and "**Skills**:" in footer
    return " ".join((text[:start] if ends else text).split())


def is_destructive_revision(later: str, earlier: str) -> bool:
    """True when ``later`` is a short note (<25%) that would overwrite a substantive earlier entry."""
    earlier_body = answer_body(earlier)
    if len(earlier_body) < SHORT_REVISION_MIN_CHARS:
        return False
    return len(answer_body(later)) < SHORT_REVISION_RATIO * len(earlier_body)


def detect_glued_parameters(fields: dict[str, Any]) -> list[str]:
    """Return field names containing leaked XML tool-call parameter markup."""
    found: list[str] = []
    for name, value in fields.items():
        if isinstance(value, str) and value and GLUED_PARAMETER_RE.search(value):
            found.append(name)
    return found


@dataclass(frozen=True)
class SanitizedLogFields:
    values: dict[str, Any]
    redacted: tuple[str, ...]
    withheld: tuple[str, ...]
    glued_parameters: tuple[str, ...]
    write_warnings: tuple[str, ...]


def sanitize_log_fields(
    fields: dict[str, Any],
    *,
    deadline_seconds: float = REDACTION_DEADLINE_SECONDS,
) -> SanitizedLogFields:
    """Redact secret-like values and flag glued XML parameters before history and telemetry sinks."""
    glued = tuple(detect_glued_parameters(fields))
    known = tuple(environment_secrets())
    deadline = time.monotonic() + deadline_seconds

    values: dict[str, Any] = {}
    cache: dict[str, tuple[str, bool]] = {}
    redacted: list[str] = []
    withheld: list[str] = []

    for name, value in fields.items():
        if not isinstance(value, str) or not value:
            values[name] = value
            continue
        cached = cache.get(value)
        if cached is None:
            cached = _redact_text(value, known, deadline)
            cache[value] = cached
        cleaned, is_clean = cached
        if not is_clean:
            values[name] = WITHHELD_FIELD
            withheld.append(name)
        elif cleaned != value:
            values[name] = cleaned
            redacted.append(name)
        else:
            values[name] = value

    warnings: list[str] = []
    if withheld:
        warnings.append(
            f"redaction_withheld: {', '.join(withheld)} could not be verified free of secrets "
            "and was withheld before writing."
        )
    if redacted:
        warnings.append(
            f"redaction_applied: secret-like content in {', '.join(redacted)} was redacted "
            "before writing to history and telemetry."
        )
    if glued:
        warnings.append(
            f"glued_parameters: tool-call XML parameter markup detected in {', '.join(glued)}; "
            "verify arguments were not merged."
        )

    return SanitizedLogFields(
        values=values,
        redacted=tuple(redacted),
        withheld=tuple(withheld),
        glued_parameters=glued,
        write_warnings=tuple(warnings),
    )

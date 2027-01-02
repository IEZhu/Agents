"""Argument types whose advertised JSON Schema survives client rendering.

Some MCP clients drop every ``anyOf``/``$ref`` property to ``{"default": null}``, so
the model never sees a type or shape. These aliases advertise a plain ``type`` plus a
``description`` (no ``anyOf``, ``$ref``, ``enum``, ``pattern`` or nested ``required``)
and accept the shapes models actually send. Each factory takes the parameter's
description, which is the only place the contract text reaches the model.

FastMCP json-decodes a string argument whose annotation is not exactly ``str``, so a
free-text value that looks like JSON arrives as a dict or list; ``opt_str`` turns it
back into text.
"""

import json
import re
from typing import Annotated, Any

from pydantic import BeforeValidator, WithJsonSchema

_STR = {"type": "string"}
_STRS = {"type": "array", "items": {"type": "string"}}
PERSONA_PROPERTIES = {
    "agent": _STR,
    "activation_id": _STR,
    "bundle_revision": _STR,
    "scope": _STR,
    "skills_loaded": _STRS,
    "implants_loaded": _STRS,
    "rules_loaded": _STRS,
}


def _clean(item: Any) -> str:
    return " ".join(str(item).split())


def _split(pattern: str):
    """Never rejects: strings are split, list items stringified, other shapes ignored."""
    def convert(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            return [part.strip() for part in re.split(pattern, value) if part.strip()]
        if isinstance(value, (int, float)):
            return [_clean(value)]
        if isinstance(value, list):
            return [c for c in (_clean(i) for i in value if isinstance(i, (str, int, float))) if c]
        return []
    return convert


def _as_text(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None or isinstance(value, str):
        return value
    return str(value)


def opt_str(description: str):
    """Optional free text; JSON-looking input stays text."""
    return Annotated[Any, BeforeValidator(_as_text),
                     WithJsonSchema({**_STR, "description": description})]


def str_list(description: str, *, separators: str = r"[,\n]"):
    """Optional list of strings; a plain string is split on ``separators``."""
    return Annotated[Any, BeforeValidator(_split(separators)),
                     WithJsonSchema({**_STRS, "description": description})]


def _strict_list(value: Any) -> Any:
    """For mutating tools: a bad shape is an input error, never an empty list."""
    if value is None:
        return None
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,\n]", value) if part.strip()]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError("expected a JSON array of strings")


def strict_str_list(description: str):
    """Like ``str_list`` but rejects malformed shapes instead of coercing them."""
    return Annotated[Any, BeforeValidator(_strict_list),
                     WithJsonSchema({**_STRS, "description": description})]


def _whole_items(value: Any) -> Any:
    """A list of strings, or one string kept whole as a single item: never split on commas."""
    if value is None:
        return None
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError("expected a string or a JSON array of strings")


def whole_str_list(description: str):
    """Like ``strict_str_list``, but a plain string is one item: for text such as command output."""
    return Annotated[Any, BeforeValidator(_whole_items),
                     WithJsonSchema({**_STRS, "description": description})]


def persona_arg(description: str):
    """A persona descriptor object; the body validates it (strictly or leniently)."""
    return Annotated[Any, WithJsonSchema({
        "type": "object", "properties": PERSONA_PROPERTIES, "description": description})]


_RECORD_ITEM = {"type": "object"}
# Every tool listing carries these, so a field gets a phrase only where its name and type do not
# say its shape. The values, limits and meanings are in docs/turn-records.md.
RECORD_PROPERTIES = {
    "v": {"type": "integer"},
    "kind": {"type": "string", "description": "report, patch-apply or status."},
    "session": {"type": "string"},
    "close_ordinal": {"type": "integer"},
    "findings": {"type": "array", "items": _RECORD_ITEM,
                 "description": "[{slug,status,cause,miss_at,level}]"},
    "patches": {"type": "array", "items": _RECORD_ITEM,
                "description": "[{id,layer,slug,state,applied_at}]"},
    "verifier": {"type": "object",
                 "description": "{claims,confirmed,refuted,unconfirmed,invalid_rounds}"},
    "prep_failures": {"type": "integer"},
    "unexecutable": {"type": "array", "items": _RECORD_ITEM, "description": "[{step,code}]"},
    "duration_s": {"type": "integer"},
    "responses": {"type": "integer"},
    "output_tokens": {"type": "integer"},
}


def record_arg(description: str):
    """A turn's structured record (``src.memory.record``); the body validates it strictly."""
    return Annotated[Any, WithJsonSchema({
        "type": "object", "properties": RECORD_PROPERTIES, "description": description})]


def text_or_lines(description: str):
    """Optional history: a list of strings, or one string (the body normalizes it)."""
    return Annotated[list[str] | str | None, WithJsonSchema({**_STRS, "description": description})]


# Parameter descriptions shared by the persona-carrying tools.
CURRENT_PERSONA_DESC = (
    "Last SUCCESS/NO_CHANGE `persona`, verbatim, all 7 keys; null at first."
)
REFRESH_PERSONA_DESC = (
    "Required: last SUCCESS/NO_CHANGE `persona`, verbatim, all 7 keys."
)
CHAT_HISTORY_DESC = "Optional relevant earlier conversation facts, as a JSON array of strings."
REPO_PATH_DESC = "Optional directory within the caller workspace; defaults to the workspace."
NODE_DESC = (
    "Optional file or folder, as a path from repo_path (\"src/app.py\", \"docs/\"): returns its "
    "neighbours in the repository graph instead of the description."
)
WORKSPACE_DESC = (
    "Absolute path of your working directory, the project this session works in. Pass it "
    "whenever you have one. It never widens this session's grant: over HTTP the workspace "
    "registered for the connection decides, and over stdio it is checked against the "
    "client's own MCP roots unless this session's root is already pinned, when it is "
    "ignored. Each tool's description says what it does with a path that grant does not "
    "cover."
)

LOG_PERSONA_DESC = (
    "Last SUCCESS/NO_CHANGE `persona`, verbatim, all 7 keys; omit if none."
)
LOG_PERSONA_ACTION_DESC = "keep, switch, refresh or restore; only together with persona."
LOG_FILES_DESC = 'Files touched, a JSON array, e.g. ["src/a.py"].'
LOG_TAGS_DESC = 'Tags, a JSON array, e.g. ["bug", "fix"].'
# log_interaction's own, shorter than WORKSPACE_DESC: its docstring says what happens to a path
# outside the grant (workspace_note), and the full rule is in docs/memory-acceptance.md.
LOG_WORKSPACE_DESC = (
    "Absolute working directory; never widens the grant (HTTP registration, pinned root or "
    "MCP roots)."
)


def unparsed_arg(schema_type: str, description: str, *, items: dict | None = None):
    """Advertise a plain schema while preserving exact input for body validation.

    FastMCP 1.28 pre-parses every string whose field annotation is not ``str``;
    that discards duplicate object keys and accepts stringified arrays. A str
    annotation with a plain validator deliberately passes values through unchanged.
    The worker tools then validate every shape strictly and return bounded errors.
    No existing permissive tool arguments use this helper.
    """
    from pydantic import PlainValidator

    schema = {"type": schema_type, "description": description}
    if items is not None:
        schema["items"] = items
    return Annotated[str, PlainValidator(lambda value: value), WithJsonSchema(schema)]

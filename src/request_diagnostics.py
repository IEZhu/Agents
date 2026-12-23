"""Where a request that a closed pydantic model refused is wrong, without its values (#599).

A refusal that only says "invalid request" costs its caller one round trip per guess, or a
read of the whole schema. A diagnostic names the JSON path of one problem, a stable code and
what the schema expects there, so one refusal is enough to correct the request.

It never carries a value of the request, which can hold a capability, a message body or
private artifact content. Errors are read without their inputs, and the only caller-written
text that reaches a diagnostic is the name of a field the model does not have, cut and
escaped by ``segment``. A validator's own message is shown as it is: write it without the
value it refuses.

Pydantic adds to an error's location the tag of a discriminated union's branch and the label
of a plain union's; neither is a key of the request. Both are dropped where they follow a
field or a list item whose schema carries the discriminator or lists the branches, and the
problems of every branch of a plain union then stand under that one path. Where the schema
is not known, a tag or a label keeps its place: in the value of a mapping and below a plain
union, where a diagnostic has its path and code but no hint from the schema. A plain union
whose branches share one JSON schema keeps its label too. Every union of the cooperation
and artifact request models is a nullable field or a discriminated union under a field.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ValidationError

ROOT = "$"
PATH_MAX = 256
MESSAGE_MAX = 300
# A field name the caller wrote is shown up to this many characters of its escaped form.
KEY_MAX = 64

MISSING = "missing"
UNKNOWN_FIELD = "unknown_field"
INVALID_TYPE = "invalid_type"
NOT_ONE_OF = "not_one_of"
OUT_OF_RANGE = "out_of_range"
INVALID_FORMAT = "invalid_format"
INVALID_VALUE = "invalid_value"
CODES = (MISSING, UNKNOWN_FIELD, INVALID_TYPE, NOT_ONE_OF, OUT_OF_RANGE, INVALID_FORMAT, INVALID_VALUE)

UNKNOWN_FIELD_MESSAGE = "Unknown field."
_NULL = {"type": "null"}
_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TYPE_MESSAGES = {
    "string_type": "Must be a string.",
    "int_type": "Must be an integer.",
    "float_type": "Must be a number.",
    "bool_type": "Must be true or false.",
    "list_type": "Must be a list.",
    "dict_type": "Must be an object.",
    "model_type": "Must be an object.",
    "model_attributes_type": "Must be an object.",
}
_SCALARS = {"string": "a string", "integer": "an integer", "number": "a number",
            "boolean": "true or false"}


def segment(part: Any) -> str:
    """One step of a path: an index, a plain field name, or a quoted and bounded other key."""
    if isinstance(part, int):
        return f"[{part}]"
    key = str(part)
    if len(key) <= KEY_MAX and _PLAIN_KEY.match(key):
        return f".{key}"
    escaped = json.dumps(key, ensure_ascii=True)[1:-1]
    if len(escaped) > KEY_MAX:
        escaped = escaped[:KEY_MAX] + "..."
    return f'["{escaped}"]'


def render_path(parts: tuple | list) -> str:
    return (ROOT + "".join(segment(part) for part in parts))[:PATH_MAX]


@lru_cache(maxsize=None)
def _schema(model: type[BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def _resolve(node: Any, root: dict[str, Any]) -> dict[str, Any] | None:
    """The schema a reference or a nullable wrapper stands for; None when there is none."""
    for _ in range(8):
        if not isinstance(node, dict):
            return None
        if "$ref" in node:
            node = root.get("$defs", {}).get(str(node["$ref"]).rsplit("/", 1)[-1])
            continue
        branches = [branch for branch in node.get("anyOf", ()) if branch != _NULL]
        if len(branches) != 1:
            return node
        node = branches[0]
    return None


def _tags(node: dict | None) -> tuple[str | None, list[str]]:
    """The field that selects a branch of a discriminated union, and the values it takes."""
    discriminator = (node or {}).get("discriminator") or {}
    return discriminator.get("propertyName"), list(discriminator.get("mapping", {}))


def _plain_union(node: dict) -> bool:
    """Whether the schema is a union of several branches that no field selects.

    An object that states a rule of its own with ``anyOf`` or ``oneOf`` beside its
    ``properties`` is not one: pydantic adds no label there, and the next part is a real key.
    """
    branches = [branch for branch in node.get("anyOf") or node.get("oneOf") or () if branch != _NULL]
    return len(branches) > 1 and not node.get("discriminator") and "properties" not in node


def _locate(root: dict[str, Any], location: tuple) -> tuple[list, dict | None, Any]:
    """A location's path parts, the schema of the object that holds its last part, and its own.

    Pydantic puts the tag that selected a branch of a discriminated union into the location,
    after the field that holds the union. The tag is not a key of the request, so it selects
    the branch here and stays out of the path. The label of a plain union's branch stays out
    too, and the schema is unknown below it. The location's own schema is returned as the
    parent declares it, unresolved, because that is where a null beside it is visible.
    """
    parts: list = []
    parent: dict | None = None
    declared: Any = root
    node = _resolve(root, root)
    for part in location:
        if node is not None and isinstance(part, str):
            branch = (node.get("discriminator") or {}).get("mapping", {}).get(part)
            if branch is not None:
                declared = {"$ref": branch}
                node = _resolve(declared, root)
                continue
            if _plain_union(node):
                declared = node = None
                continue
        parts.append(part)
        parent = node
        if node is None:
            declared = None
        elif isinstance(part, int):
            declared = node.get("items")
        else:
            declared = node.get("properties", {}).get(part)
        node = _resolve(declared, root)
    return parts, parent, declared


def _listed(values: Any) -> str:
    return ", ".join(str(value) for value in values)


def _count(number: Any, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _allowed(node: dict | None) -> str:
    """The values a schema fixes its value to, as ``a`` or ``one of a, b``; empty when it fixes none."""
    if node is None:
        return ""
    if "const" in node:
        return str(node["const"])
    return f"one of {_listed(node['enum'])}" if node.get("enum") else ""


def _shape(declared: Any, root: dict[str, Any]) -> str:
    """What a value has to be, from its schema: its allowed values, its required keys, its type."""
    node = _resolve(declared, root)
    if node is None:
        return ""
    name, tags = _tags(node)
    kind = node.get("type")
    allowed = _allowed(node)
    if allowed:
        shape = allowed
    elif name:
        shape = f"an object whose {name} is one of {_listed(tags)}"
    elif kind == "object":
        required = node.get("required")
        shape = f"an object with {_listed(required)}" if required else "an object"
    elif kind == "array":
        item = _resolve(node.get("items"), root) or {}
        required = item.get("required") if item.get("type") == "object" else None
        shape = f"a list of objects with {_listed(required)}" if required else "a list"
    else:
        shape = _SCALARS.get(kind, "")
    nullable = isinstance(declared, dict) and _NULL in declared.get("anyOf", ())
    return f"{shape} or null" if shape and nullable else shape


def required_shape(model: type[BaseModel]) -> str:
    """A model's required fields with the required keys of their objects, as ``{a,b{c},d[{e}]}``.

    For a tool description that has to name what a first call needs without quoting the schema.
    A field the model fixes to one value, such as a union's tag, is left out.
    """
    root = _schema(model)

    def fields(node: dict | None, depth: int) -> str:
        if node is None or depth > 2:
            return ""
        if node.get("type") == "array":
            inner = fields(_resolve(node.get("items"), root), depth)
            return f"[{inner}]" if inner else ""
        if node.get("type") != "object":
            return ""
        names = []
        for name in node.get("required", ()):
            child = _resolve(node.get("properties", {}).get(name), root)
            if child is not None and "const" in child:
                continue
            names.append(name + fields(child, depth + 1))
        return "{" + ",".join(names) + "}"

    return fields(_resolve(root, root), 0) or "{}"


def _sentence(text: str) -> str:
    text = text.strip() or "Invalid value"
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


def _describe(item: dict[str, Any], parent: dict | None, declared: Any,
              root: dict[str, Any]) -> tuple[str, str]:
    """The code and message of one pydantic error, built from the schema and never the input."""
    kind = item["type"]
    context = item.get("ctx") or {}
    if kind == "missing":
        shape = _shape(declared, root)
        return MISSING, f"Required: {shape}." if shape else "Required."
    if kind == "extra_forbidden":
        known = (parent or {}).get("properties")
        return UNKNOWN_FIELD, (f"{UNKNOWN_FIELD_MESSAGE} This object takes: {_listed(known)}." if known
                               else UNKNOWN_FIELD_MESSAGE)
    if kind in _TYPE_MESSAGES:
        return INVALID_TYPE, _TYPE_MESSAGES[kind]
    if kind == "literal_error":
        # The shape of a fixed value is its allowed values, with the null a nullable one takes.
        return NOT_ONE_OF, f"Must be {_shape(declared, root) or 'one of the allowed values'}."
    if kind in ("union_tag_invalid", "union_tag_not_found"):
        tags = _listed(_tags(_resolve(declared, root))[1]) or "the allowed values"
        return ((NOT_ONE_OF, f"Must be one of {tags}.") if kind == "union_tag_invalid"
                else (MISSING, f"Required: one of {tags}."))
    if kind in ("greater_than_equal", "greater_than"):
        bound = context.get("ge", context.get("gt"))
        return OUT_OF_RANGE, f"Must be {'at least' if kind.endswith('equal') else 'greater than'} {bound}."
    if kind in ("less_than_equal", "less_than"):
        bound = context.get("le", context.get("lt"))
        return OUT_OF_RANGE, f"Must be {'at most' if kind.endswith('equal') else 'less than'} {bound}."
    if kind in ("too_long", "too_short"):
        limit = context.get("max_length" if kind == "too_long" else "min_length")
        return OUT_OF_RANGE, (f"Must have at {'most' if kind == 'too_long' else 'least'} "
                              f"{_count(limit, 'item')}, not {context.get('actual_length')}.")
    if kind == "string_too_long":
        return OUT_OF_RANGE, f"Must have at most {_count(context.get('max_length'), 'character')}."
    if kind == "string_too_short":
        return OUT_OF_RANGE, f"Must have at least {_count(context.get('min_length'), 'character')}."
    if kind == "finite_number":
        return OUT_OF_RANGE, "Must be a finite number."
    if kind == "string_unicode":
        return INVALID_VALUE, "Must be valid UTF-8 text."
    if kind == "string_pattern_mismatch":
        return INVALID_FORMAT, f"Must match the pattern {context.get('pattern')}."
    if kind in ("value_error", "assertion_error"):
        return INVALID_VALUE, _sentence(str(context.get("error", "")))
    return INVALID_VALUE, "Invalid value."


def diagnostics(error: ValidationError, model: type[BaseModel],
                limit: int) -> tuple[list[dict[str, str]], int]:
    """The first ``limit`` problems of a refused request, and how many the model reported.

    ``model`` is the model that raised ``error``; its schema says what each place expects.
    """
    root = _schema(model)
    items = error.errors(include_url=False, include_input=False)
    found = []
    said: set[str] = set()
    for item in items[:limit]:
        parts, parent, declared = _locate(root, item["loc"])
        if item["type"] in ("union_tag_invalid", "union_tag_not_found"):
            name = _tags(_resolve(declared, root))[0]
            if name:
                parts = [*parts, name]
        code, message = _describe(item, parent, declared, root)
        if code == UNKNOWN_FIELD:
            # Several unknown fields of one kind of object list what it takes once.
            if message in said:
                message = UNKNOWN_FIELD_MESSAGE
            said.add(message)
        found.append({"path": render_path(parts), "code": code, "message": message[:MESSAGE_MAX]})
    return found, len(items)

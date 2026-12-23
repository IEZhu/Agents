"""What a caller is told about the shape of a cooperation request (#599).

Ahead of the call, the tool descriptions name the values and fields a first request needs;
after a refusal, the error names each field the request got wrong. Both are derived from the
request models, so neither can drift from what the parser accepts.

A refusal never carries a value of the request: see ``src.request_diagnostics``.
"""
from __future__ import annotations

import json
from itertools import islice
from typing import Any, get_args

from pydantic import ValidationError

from src import request_diagnostics
from src.request_diagnostics import (INVALID_TYPE, MESSAGE_MAX, MISSING, NOT_ONE_OF, OUT_OF_RANGE,
                                     PATH_MAX)

from . import models
from .models import MAX_DIAGNOSTICS, MAX_REQUEST_BYTES, PROTOCOL, InvalidRequest

# The model each operation's parser validates against: models.parse_<operation>.
REQUEST_MODELS = {
    "register": models.RegisterRequest, "read": models.ReadRequest, "apply": models.ApplyRequest,
    "send": models.SendRequest, "receive": models.ReceiveRequest, "ack": models.AckRequest,
    "request_status": models.RequestStatusRequest, "request_update": models.RequestUpdateRequest,
    "wait": models.WaitRequest,
}
TOOL_ARGUMENTS = ("request", "workspace")
MAX_WORKSPACE_CHARS = 4000
MALFORMED_REQUEST = "malformed_request"
UNKNOWN_ARGUMENT = "unknown_argument"
INVALID_REQUEST = "Invalid cooperation request."

# For the tool descriptions: the values a resource takes, and what the actions of a work
# unit, the ones every claim holder sends, require.
RESOURCE_VALUES = (f"resource_type ({'/'.join(get_args(models.ResourceType))}), resource_key "
                   f"and access ({'/'.join(get_args(models.Access))})")
WORK_UNIT_ACTIONS = ", ".join(
    f"{get_args(model.model_fields['kind'].annotation)[0]}{request_diagnostics.required_shape(model)}"
    for model in (models.Acquire, models.Heartbeat, models.Checkpoint, models.Release))


def _diagnostic(path: str, code: str, message: str) -> dict[str, str]:
    return {"path": path[:PATH_MAX], "code": code, "message": message[:MESSAGE_MAX]}


def _error(code: str, lead: str, found: list[dict[str, str]], total: int) -> dict[str, Any]:
    """An error response whose message leads with the first problem and counts the others."""
    first = found[0]
    if total == 1:
        counted = ""
    elif total == len(found):
        counted = f"{total} problems, all in diagnostics; the first: "
    else:
        counted = f"{total} problems, the first {len(found)} in diagnostics; the first: "
    return {"protocol": PROTOCOL, "status": "error", "error": code,
            "message": f"{lead} {counted}{first['path']}: {first['message']}", "diagnostics": found}


def refusal(operation: str, error: ValueError) -> dict[str, Any]:
    """The error response for a request that ``models.parse_<operation>`` refused."""
    if isinstance(error, ValidationError):
        found, total = request_diagnostics.diagnostics(error, REQUEST_MODELS[operation], MAX_DIAGNOSTICS)
        return _error("invalid_request", INVALID_REQUEST, found, total)
    if getattr(error, "code", None) == "unsupported_version":
        found = [_diagnostic("$.protocol", NOT_ONE_OF, f"Must be {PROTOCOL}.")]
        return _error("unsupported_version", "Unsupported cooperation protocol.", found, 1)
    # InvalidRequest words its own bounded messages, which never include request values.
    message = f"{error}." if isinstance(error, InvalidRequest) else "The request could not be read."
    return _error("invalid_request", INVALID_REQUEST, [_diagnostic("$", MALFORMED_REQUEST, message)], 1)


def _workspace_problem(workspace: Any) -> dict[str, str] | None:
    if workspace is None:
        return None
    if type(workspace) is not str:
        return _diagnostic("arguments.workspace", INVALID_TYPE, "Must be a string.")
    if len(workspace) > MAX_WORKSPACE_CHARS:
        return _diagnostic("arguments.workspace", OUT_OF_RANGE,
                           f"Must have at most {MAX_WORKSPACE_CHARS} characters.")
    return None


def workspace_refusal(workspace: Any) -> dict[str, Any] | None:
    """The error response for a workspace argument that is not bounded text; None when it is."""
    problem = _workspace_problem(workspace)
    return None if problem is None else _error("invalid_request", INVALID_REQUEST, [problem], 1)


def argument_refusal(arguments: Any) -> dict[str, Any] | None:
    """The error response for tool arguments that are not one request and an optional workspace.

    None when they are. A path here starts with ``arguments``, not ``$``: the problem is beside
    the request, such as its fields sent as tool arguments instead of inside ``request``.
    """
    if type(arguments) is not dict:
        found = [_diagnostic("arguments", INVALID_TYPE, "Must be an object with request and an optional workspace.")]
        return _error("invalid_request", INVALID_REQUEST, found, 1)
    found = []
    if "request" not in arguments:
        found.append(_diagnostic("arguments.request", MISSING,
                                 "Required: the object that holds every field of the request."))
    # Every unknown argument is counted, but only as many are described as a refusal shows:
    # the work is bounded by MAX_DIAGNOSTICS and not by what the caller sent.
    unknown = len(arguments) - sum(1 for name in TOOL_ARGUMENTS if name in arguments)
    described = islice((name for name in arguments if name not in TOOL_ARGUMENTS), MAX_DIAGNOSTICS)
    for index, name in enumerate(described):
        # The first one says where a field belongs; the others only name themselves.
        found.append(_diagnostic(
            "arguments" + request_diagnostics.segment(name), UNKNOWN_ARGUMENT,
            "Unknown tool argument." if index else
            "Unknown tool argument. The tool takes request and workspace; a field of the "
            "request goes inside request."))
    problem = _workspace_problem(arguments.get("workspace"))
    if problem is not None:
        found.append(problem)
    if not found:
        try:
            encoded = json.dumps(arguments, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            oversized = len(encoded.encode("utf-8")) > MAX_REQUEST_BYTES
        except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
            found.append(_diagnostic("arguments", MALFORMED_REQUEST,
                                     "The arguments are not finite, bounded JSON."))
        else:
            if oversized:
                found.append(_diagnostic("arguments", MALFORMED_REQUEST,
                                         f"The arguments exceed {MAX_REQUEST_BYTES} UTF-8 bytes."))
    if not found:
        return None
    total = len(found) + max(0, unknown - MAX_DIAGNOSTICS)
    return _error("invalid_request", INVALID_REQUEST, found[:MAX_DIAGNOSTICS], total)

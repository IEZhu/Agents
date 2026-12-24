"""Bounded structural validation. References are data and are never dereferenced."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any

from pydantic import ValidationError

from src.engine import model_tiers
from src.engine.subagent_text import (TextFormatError, dropped_positions, excerpt, header_values,
                                      is_text_result, parse_result, stands_for, unfence)
from src.schemas.subagent import (ContractExecution, Diagnostic, Escalation, MAX_ERRORS,
                                  MAX_JSON_DEPTH, MAX_JSON_NODES, MAX_REQUEST_CHARS,
                                  MAX_RESULT_CHARS, RESULT_MODELS,
                                  TaskContract, Truncation, ValidationResponse)

# The identity the header carries, checked against the retained contract in every path.
IDENTITY_FIELDS = ("protocol", "task_id", "attempt_id", "bundle_revision", "contract_revision")
# The diagnostics that decide what the parent does next — hand the result back, prepare a new
# attempt, or ask the worker to reformat lines — rather than which line to correct. They are
# reported before the per-line ones so the cap drops a format error instead of one of these (#589).
DECIDING_PATHS = frozenset([f"$.result.{field}" for field in IDENTITY_FIELDS] + ["$.result.status"])
DECIDING_CODES = frozenset({"identity_mismatch", "completed_incomplete", "question_required",
                            "remaining_work_required", "failure_reason_required"})


class ContractError(ValueError):
    def __init__(self, code: str, message: str, path: str = "$"):
        super().__init__(message)
        self.code, self.path = code, path


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def contract_fingerprint(contract: dict) -> str:
    return fingerprint({key: value for key, value in contract.items()
                        if key != "contract_revision"})


# Diagnostic.message is capped at this length in the schema; a longer one is cut.
DIAGNOSTIC_MESSAGE_MAX = 240


def diagnostic(path: str, code: str, message: str) -> Diagnostic:
    return Diagnostic(path=path[:256], code=code[:80], message=message[:DIAGNOSTIC_MESSAGE_MAX])


# Pydantic names a string's allowed length but not the length it was given, while its list
# error already ends in ", not <n>". Without the actual length a worker whose summary was
# rejected for length cannot tell by how much to shorten it, and each guess costs a correction
# round (#640). Only the input's length is read here; this message never quotes the input.
LENGTH_CODES = frozenset({"string_too_long", "string_too_short"})


def _schema_message(item: dict[str, Any]) -> str:
    """Pydantic's message, with a string's actual length where only the allowed one is named."""
    value = item.get("input")
    if item["type"] in LENGTH_CODES and isinstance(value, str):
        return f"{item['msg']}, not {len(value)}"
    return item["msg"]


def diagnostics(error: Exception, prefix: str = "$",
                limit: int | None = MAX_ERRORS) -> list[Diagnostic]:
    """Every diagnostic one error carries, capped at `limit`.

    A caller that reports the produced count passes `limit=None` and caps through `capped`
    instead; the list stays bounded by the already bounded size of the input it describes.
    """
    if isinstance(error, ValidationError):
        return [diagnostic(prefix + "".join(f"[{part}]" if isinstance(part, int) else f".{part}"
                                           for part in item["loc"]), item["type"],
                           _schema_message(item))
                for item in error.errors(include_url=False)[:limit]]
    if isinstance(error, ContractError):
        return [diagnostic(prefix + error.path[1:], error.code, str(error))]
    return [diagnostic(prefix, "invalid_input", "Input could not be validated.")]


# What a client that could not map the arguments onto the tool's schema sends instead of them.
WRAPPER_KEYS = frozenset({"__unparsedToolInput", "unparsedToolInput"})


def _field_lists(label: str, names: list[str]) -> list[str]:
    """`label: a, b.` split over as many messages as the diagnostic cap needs, no name cut."""
    messages, current = [], ""
    for name in names:
        piece = f"{label}: {name}" if not current else f"{current}, {name}"
        if current and len(piece) + 1 > DIAGNOSTIC_MESSAGE_MAX:
            messages.append(current + ".")
            piece = f"{label} (continued): {name}"
        current = piece
    if current:
        messages.append(current + ".")
    return messages


def wrapped_arguments(arguments: dict, fields: dict[str, bool]) -> list[Diagnostic] | None:
    """Diagnostics for a request that arrived as one unnamed field, or None when it did not.

    `fields` maps every accepted argument to whether it is required. Only the wrapper's name,
    type and size are reported, never its content, and an ordinary unknown field is not a
    wrapper: it stays `extra_forbidden` in the caller (#630).
    """
    key = next((name for name in arguments if name in WRAPPER_KEYS), None)
    if key is None:
        return None
    value = arguments[key]
    kind = "string" if isinstance(value, str) else type(value).__name__
    size = len(value) if isinstance(value, str) else len(json.dumps(value, ensure_ascii=False, default=str))
    path = f"$.{key}"
    listed = [diagnostic(path, "arguments_wrapped", message)
              for label, wanted in (("Required", True), ("Optional", False))
              for message in _field_lists(label, [name for name, needed in fields.items() if needed is wanted])]
    return [
        diagnostic(path, "arguments_wrapped",
                   f"Arguments arrived as one unnamed field, {key} ({kind}, {size} chars), not as named "
                   "fields. The server cannot read it; resend each field by name."),
        *listed,
        diagnostic(path, "arguments_wrapped",
                   f"Limits: request {MAX_REQUEST_CHARS} JSON chars; task and each list item 4000 chars; "
                   "lists 50 items. The tool description lists every limit; load its schema first."),
    ]


def rejection_codes(errors: list[Diagnostic]) -> list[str]:
    """The distinct codes of a response's diagnostics, in the order reported: all the tier ledger
    and a work-map node keep of a rejection. A path or a message may quote the result; a code is
    one of the validator's own names and never does."""
    return list(dict.fromkeys(error.code for error in errors))


# The header lines that carry a text result's identity, by the field each one gives.
TEXT_IDENTITY = {"task": "task_id", "attempt": "attempt_id", "contract": "contract_revision"}
# The identity fields that hold a revision, where a prefix stands for the whole (``stands_for``).
REVISION_FIELDS = frozenset({"bundle_revision", "contract_revision"})


# JSON's insignificant whitespace, which raw_decode does not skip by itself.
_JSON_SPACE = re.compile(r"[ \t\n\r]*")
_JSON = json.JSONDecoder()


def _members(text: str) -> list[tuple[str, Any]]:
    """The top-level members of the JSON object ``text`` starts with, in order and a repeated key
    with each of its values, as far as they parse: reading stops at the first member that does
    not, so an object cut short or broken further on still gives the members before that."""
    members: list[tuple[str, Any]] = []
    index = _JSON_SPACE.match(text, 1).end()  # past the "{" that is_text_result found
    while True:
        try:
            key, index = _JSON.raw_decode(text, index)
            index = _JSON_SPACE.match(text, index).end()
            if not isinstance(key, str) or not text.startswith(":", index):
                break
            value, index = _JSON.raw_decode(text, _JSON_SPACE.match(text, index + 1).end())
        except (ValueError, RecursionError):
            break
        members.append((key, value))
        index = _JSON_SPACE.match(text, index).end()
        if not text.startswith(",", index):
            break
        index = _JSON_SPACE.match(text, index + 1).end()
    return members


def _identity_given(result: Any) -> list[tuple[str, Any]]:
    """Each identity field the result gives, with each value it gives it, read on its own and
    whatever else in the result fails: a text result's header lines and a JSON object's
    top-level members, a fence around it ignored. It reads the first MAX_RESULT_CHARS
    characters, all that validation ever reads, and of a JSON object the members that parse
    before the first one that does not, so an object cut short or too long still gives the
    identity it starts with. A text line that the limit cuts holds only a prefix of its value,
    so it is left out: a cut JSON string never parses, and is left out the same way."""
    if is_text_result(result):
        head = result[:MAX_RESULT_CHARS]
        if len(result) > MAX_RESULT_CHARS:
            # Lines end where header_values ends them, at any break splitlines knows.
            lines = head.splitlines(keepends=True)
            if lines and lines[-1].splitlines() == [lines[-1]]:  # the last one has no break: cut
                lines.pop()
            head = "".join(lines)
        header = header_values(head)
        return [(field, value) for key, field in TEXT_IDENTITY.items() for value in header.get(key, ())]
    if not isinstance(result, str):
        return []
    return [(key, value) for key, value in _members(unfence(result).lstrip()[:MAX_RESULT_CHARS])
            if key in IDENTITY_FIELDS]


def _names_other(contract: dict, field: str, value: Any) -> bool:
    """Whether one identity value names another than the retained contract's: a string other
    than the contract's own, or for a revision one that does not stand for it as a text result's
    prefix does. A value of another type names nothing."""
    if not isinstance(value, str):
        return False
    expected = contract.get(field)
    if field in REVISION_FIELDS:
        return not (isinstance(expected, str) and stands_for(value, expected))
    return value != expected


def names_another_contract(contract: Any, result: Any, errors: list[Diagnostic]) -> bool:
    """Whether a result names another identity than the retained contract's: another task,
    attempt, bundle or contract, whichever check of the validation rejected it first.

    The diagnostics say so (``identity_mismatch``) only where the identity was compared, and
    validation reports the first stage that failed, so a result that also breaks the text
    format, the schema or the size limit can be rejected before that (#1048). The result's own
    identity fields are therefore read as well (``_identity_given``), and any value there that
    is not the contract's names another identity. A field the result does not give, or gives in
    a form that cannot be read, names nothing, so a result whose identity cannot be read at all
    names no other.

    A transcript such a result was read from is not known to be this contract's worker's: it
    may be another worker's, handed in by mistake. So its usage counters are kept nowhere
    under this contract, neither in the tier ledger nor on a work-map node (#1048)."""
    if any(error.code == "identity_mismatch" for error in errors):
        return True
    return isinstance(contract, dict) and any(_names_other(contract, field, value)
                                              for field, value in _identity_given(result))


def decides_next_action(reported: Diagnostic) -> bool:
    """Whether this diagnostic is an identity or a status one, which outrank the per-line ones."""
    return reported.path in DECIDING_PATHS or reported.code in DECIDING_CODES


def capped(reported: list[Diagnostic]) -> tuple[list[Diagnostic], Truncation | None]:
    """The diagnostics a response carries, identity and status first, and what the cap dropped.

    `sorted` is stable, so everything else keeps the order it was produced in. The marker is
    returned only when the cap actually dropped something, so a response at or under the cap
    carries none and a valid result is unchanged (#589).
    """
    ordered = sorted(reported, key=lambda item: not decides_next_action(item))
    produced = len(ordered)
    return ordered[:MAX_ERRORS], Truncation(produced=produced) if produced > MAX_ERRORS else None


def _pairs(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("duplicate_key", "Duplicate JSON object keys are forbidden.")
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise ContractError("non_finite", "Non-finite numbers are forbidden.")


def bounded_object(value: Any, *, max_chars: int, allow_json: bool = False) -> dict:
    """Validate a JSON tree before serialization/models; cap recursion and work."""
    if isinstance(value, str) and allow_json:
        if len(value) > max_chars:
            raise ContractError("payload_too_large", f"Payload exceeds {max_chars} characters.")
        try:
            value = json.loads(value, object_pairs_hook=_pairs, parse_constant=_nonfinite)
        except (json.JSONDecodeError, RecursionError, ValueError) as error:
            if isinstance(error, ContractError):
                raise
            raise ContractError("invalid_json", "Expected exactly one strict JSON object.") from None
    if type(value) is not dict:
        raise ContractError("object_required", "Expected a JSON object.")
    nodes = 0
    char_count = 0

    def visit(item: Any, depth: int, path: str = "$") -> None:
        nonlocal nodes, char_count
        nodes += 1
        if nodes > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            raise ContractError("structure_too_large", "JSON exceeds the node or nesting limit.")
        if type(item) is dict:
            if len(item) > 100:
                raise ContractError("object_too_large", "JSON objects may have at most 100 keys.")
            for key, child in item.items():
                if type(key) is not str or len(key) > 128:
                    raise ContractError("invalid_key", "JSON keys must be strings up to 128 characters.")
                char_count += len(key)
                visit(child, depth + 1, f"{path}.{key}")
        elif type(item) is list:
            if len(item) > 100:
                raise ContractError(
                    "array_too_large",
                    f"JSON arrays may have at most 100 items; {path} has {len(item)}.")
            for index, child in enumerate(item):
                visit(child, depth + 1, f"{path}[{index}]")
        elif type(item) is str:
            char_count += len(item)
        elif item is None or type(item) in (bool, int):
            pass
        elif type(item) is float and math.isfinite(item):
            pass
        else:
            raise ContractError("invalid_json_value", "Expected finite JSON values only.")
        if char_count > max_chars:
            raise ContractError("payload_too_large", f"Payload exceeds {max_chars} characters.")

    visit(value, 0)
    try:
        encoded = canonical_json(value)
        if len(encoded) > max_chars:
            raise ContractError("payload_too_large", f"Payload exceeds {max_chars} characters.")
        encoded.encode("utf-8")
    except (ValueError, UnicodeError) as error:
        if isinstance(error, ContractError):
            raise
        raise ContractError("invalid_json_value", "JSON cannot be canonically encoded as UTF-8.") from None
    return value


@dataclass(frozen=True)
class Outcome:
    """What a validation of a tiered contract observed, for the tier ledger."""
    task_id: str
    attempt_id: str
    execution: ContractExecution
    valid: bool
    status: str | None
    failed_checks: int
    escalation: Escalation | None
    # The validated contract: the ledger counts one outcome per contract, its last validation.
    contract_revision: str | None = None
    # Why an invalid result was rejected: the distinct codes of the response's diagnostics.
    rejection_codes: tuple[str, ...] = ()


def _source_position(position: int, dropped: list[int]) -> int:
    """The position a parsed entry had before the collected errors shortened its list."""
    for index in sorted(dropped):
        if index <= position:
            position += 1
    return position


def _with_line(message: str, line: str) -> str:
    """The diagnostic's own message, followed by the worker's line wherever one is known.

    A rejection over one line of a long result is unusable without it: the parent would see
    only a path into the parsed model and could not tell which line to correct (#526).
    """
    return f"{message} Line: {line}" if line else message


def _source_line(sources: dict[str, list[str]], path: str, position: int) -> str:
    """The line one list position was parsed from, where the parse recorded it."""
    lines = sources.get(path, [])
    return excerpt(lines[position]) if position < len(lines) else ""


def _schema_diagnostics(error: Exception, positions: dict[str, list[int]],
                        sources: dict[str, list[str]]) -> list[Diagnostic]:
    """`diagnostics` with every list position translated back to the line that holds it,
    and that line quoted, so a schema or size error names it too.

    Uncapped: `capped` orders and cuts the collected list once, and counts what it dropped.
    """
    if not isinstance(error, ValidationError):
        return diagnostics(error, "$.result")
    reported = []
    for item in error.errors(include_url=False):
        path, line = "$.result", ""
        for part in item["loc"]:
            if isinstance(part, int):
                position = _source_position(part, positions.get(path, []))
                line = _source_line(sources, path, position)
                path += f"[{position}]"
            else:
                path += f".{part}"
        reported.append(diagnostic(path, item["type"], _with_line(_schema_message(item), line)))
    return reported


def partial_diagnostics(value: dict, text_errors: list[TextFormatError],
                        expected: TaskContract,
                        sources: dict[str, list[str]]) -> list[Diagnostic]:
    """Everything one validation can say when some lines of a text result did not parse.

    The identity reads the header alone, so it is reported now instead of in the round after
    the format fixes. The status invariants and evidence references are not: they would only
    describe the lines that were skipped (#526).
    """
    reported = [diagnostic(f"$.result.{field}", "identity_mismatch",
                           "Does not match the retained contract.")
                for field in IDENTITY_FIELDS
                if value.get(field) != getattr(expected, field)]
    reported += [diagnostic(error.path, error.code, _with_line(str(error), error.line))
                 for error in text_errors]
    try:
        RESULT_MODELS[expected.result_type].model_validate(
            bounded_object(value, max_chars=MAX_RESULT_CHARS))
    except (ContractError, ValidationError) as error:
        reported += _schema_diagnostics(error, dropped_positions(text_errors), sources)
    return reported


def validate_result(contract: Any, result: Any) -> ValidationResponse:
    """The parent must supply its retained contract, never a worker replacement."""
    return assess_result(contract, result)[0]


def assess_result(contract: Any, result: Any) -> tuple[ValidationResponse, Outcome | None]:
    """Validate like `validate_result`; also return the observed outcome of a tiered contract."""
    try:
        source = bounded_object(contract, max_chars=64000)
        expected = TaskContract.model_validate(source)
        if contract_fingerprint(source) != expected.contract_revision:
            raise ContractError("contract_revision_mismatch", "Contract fingerprint does not match.",
                                "$.contract_revision")
    except (ContractError, ValidationError) as error:
        errors, truncated = capped(diagnostics(error, "$.contract", limit=None))
        return ValidationResponse(valid=False, errors=errors, truncated=truncated), None

    digest = None
    sources: dict[str, list[str]] = {}

    def finish(reported: list, status: str | None = None, failed_checks: int = 0):
        errors, truncated = capped(reported)
        valid = not errors
        if expected.execution is None:
            return ValidationResponse(valid=valid, errors=errors, result_sha256=digest,
                                      truncated=truncated), None
        escalation = model_tiers.escalation(expected.execution, valid=valid, status=status,
                                            failed_checks=failed_checks)
        outcome = Outcome(expected.task_id, expected.attempt_id, expected.execution, valid, status,
                          failed_checks, escalation, expected.contract_revision,
                          tuple(rejection_codes(errors)))
        return ValidationResponse(valid=valid, errors=errors, escalation=escalation,
                                  result_sha256=digest, truncated=truncated), outcome

    try:
        if is_text_result(result):
            if len(result) > MAX_RESULT_CHARS:
                raise ContractError("payload_too_large", f"Payload exceeds {MAX_RESULT_CHARS} characters.")
            try:
                digest = hashlib.sha256(result.encode("utf-8")).hexdigest()
            except UnicodeEncodeError:
                raise ContractError("invalid_text", "The result is not valid UTF-8 text.") from None
            try:
                value, text_errors, sources = parse_result(result, expected)
            except TextFormatError as error:
                raise ContractError(error.code, _with_line(str(error), error.line),
                                    "$" + error.path[len("$.result"):]) from None
            if text_errors:
                return finish(partial_diagnostics(value, text_errors, expected, sources))
            value = bounded_object(value, max_chars=MAX_RESULT_CHARS)
        else:
            value = bounded_object(result, max_chars=MAX_RESULT_CHARS, allow_json=True)
            digest = hashlib.sha256((result if isinstance(result, str) else canonical_json(value))
                                    .encode("utf-8")).hexdigest()
        report = RESULT_MODELS[expected.result_type].model_validate(value)
    except (ContractError, ValidationError) as error:
        return finish(_schema_diagnostics(error, {}, sources))

    errors = []

    def reject(path: str, code: str, message: str) -> None:
        """Collect without capping: `finish` orders the list, cuts it and counts the rest."""
        errors.append(diagnostic(path, code, message))

    for field in IDENTITY_FIELDS:
        if getattr(report, field) != getattr(expected, field):
            reject(f"$.result.{field}", "identity_mismatch", "Does not match the retained contract.")
    if report.status == "completed" and (report.remaining_work or report.question is not None):
        reject("$.result.status", "completed_incomplete", "Completed requires no remaining work or question.")
    if report.status == "input_required" and report.question is None:
        reject("$.result.question", "question_required", "Input required needs a concrete question.")
    if report.status == "partial" and not report.remaining_work:
        reject("$.result.remaining_work", "remaining_work_required", "Partial needs remaining work.")
    if report.status == "failed" and not report.limitations:
        reject("$.result.limitations", "failure_reason_required", "Failed needs a limitation explaining failure.")
    known = set()
    for index, evidence in enumerate(report.evidence):
        if evidence.id in known:
            reject(f"$.result.evidence[{index}].id", "duplicate_evidence_id", "Evidence IDs must be unique.")
        known.add(evidence.id)
    references = [(f"$.result.checks[{i}].evidence_ids", check.evidence_ids)
                  for i, check in enumerate(report.checks)]
    for field in ("findings", "conclusions"):
        references.extend((f"$.result.result.{field}[{i}].evidence_ids", item.evidence_ids)
                          for i, item in enumerate(getattr(report.result, field, [])))
    for path, ids in references:
        if len(ids) != len(set(ids)):
            reject(path, "duplicate_evidence_reference", "Evidence references must be unique.")
        if any(evidence_id not in known for evidence_id in ids):
            reject(path, "unknown_evidence_id", "Evidence reference does not identify an evidence item.")
    return finish(errors, report.status, sum(check.status == "failed" for check in report.checks))



def parsed_report(contract: dict, result: Any):
    """The result model of an output that ``assess_result`` already found valid."""
    expected = TaskContract.model_validate(contract)
    if is_text_result(result):
        value, _errors, _sources = parse_result(result, expected)
        value = bounded_object(value, max_chars=MAX_RESULT_CHARS)
    else:
        value = bounded_object(result, max_chars=MAX_RESULT_CHARS, allow_json=True)
    return RESULT_MODELS[expected.result_type].model_validate(value)
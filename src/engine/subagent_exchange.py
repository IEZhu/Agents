"""Files of the compact worker exchange, so the parent's context carries none of it.

``get_subagent_context`` writes the worker package to a private file the worker reads itself
and keeps the contract here, keyed by its revision; ``validate_subagent_result`` loads that
contract by revision and can read the worker's result from a file or a client transcript
(#453). The parent then holds a short receipt instead of the package, never retypes the
contract or the result, and cannot alter what is validated. A transcript read this way can
also be counted: ``WorkerOutput.usage`` gives its usage counters and nothing else of it (#893).

Files live in the installation's ``data/subagent-exchange`` (0700 directory, 0600 files) and
are removed after `RETENTION_SECONDS`. They hold task text, so they stay on this machine.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time

from src import transcript_usage
from src.engine.subagent_validation import ContractError, canonical_json, contract_fingerprint
from src.schemas.subagent import (CONTEXT_BUDGET_REASON, MAX_RESULT_CHARS, PreparedPackage,
                                  PreparedReceipt)

RETENTION_SECONDS = 7 * 24 * 3600
MAX_CONTRACT_BYTES = 256 * 1024
MAX_RESULT_FILE_BYTES = MAX_RESULT_CHARS * 4  # UTF-8 bytes of at most MAX_RESULT_CHARS characters
MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
TRANSCRIPT_SUFFIXES = (".jsonl", ".output")  # Claude Code agent transcripts and task outputs, Codex rollouts
HANDBACK_TOOL = "SubagentHandback"  # the call a Claude Code worker ends its run with, carrying its result
_REVISION = re.compile(r"[a-f0-9]{64}")


def exchange_dir() -> Path:
    from src.engine import config  # at call time: tests and installations redirect the data directory

    return Path(config.INSTALL_DATA_DIR) / "subagent-exchange"


def _write_private(path: Path, text: str) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _prune(directory: Path, now: float) -> None:
    for entry in directory.iterdir():
        try:
            if entry.is_file() and now - entry.stat().st_mtime > RETENTION_SECONDS:
                entry.unlink()
        except OSError:
            continue  # another server process may prune the same file


def launch_text(path: Path, chars: int, *, bound: bool = False) -> str:
    ending = ("Submit the result and reply exactly as it says." if bound
              else "Reply with only the result it specifies.")
    return (f"You are a fresh worker. Read the file {path} ({chars} characters) completely before doing "
            "anything else and follow it exactly: it is your whole assignment, role, rules and result "
            f"format. {ending}")


def store(package: PreparedPackage) -> PreparedReceipt:
    """Write the package and its contract; the receipt is what the parent keeps."""
    contract = package.contract.model_dump(mode="json")
    revision = package.contract_revision
    if contract_fingerprint(contract) != revision:  # the stored copy must be the one validation expects
        raise ContractError("contract_revision_mismatch", "Serialized contract does not match its revision.")
    directory = exchange_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _prune(directory, time.time())
    _write_private(directory / f"{revision}.contract.json", canonical_json(contract))
    context_path = directory / f"{revision}.md"
    _write_private(context_path, package.worker_context)
    return PreparedReceipt(
        task_id=package.task_id, attempt_id=package.attempt_id, contract_revision=revision,
        context_path=str(context_path), context_chars=package.context_chars,
        context_sha256=hashlib.sha256(package.worker_context.encode("utf-8")).hexdigest(),
        launch=launch_text(context_path, package.context_chars, bound=package.contract.workmap is not None), descriptor=package.descriptor,
        execution=package.execution, omitted=[f"{decision.kind}/{decision.id}"
                                              for decision in package.selection
                                              if not decision.selected
                                              and decision.reason == CONTEXT_BUDGET_REASON] or None,
        warnings=package.warnings)


def load_contract(revision) -> dict:
    """The contract stored at preparation; validation rechecks its fingerprint."""
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        raise ContractError("invalid_revision", "contract_revision must be 64 lowercase hex characters.",
                            "$.contract_revision")
    path = exchange_dir() / f"{revision}.contract.json"
    try:
        if path.stat().st_size > MAX_CONTRACT_BYTES:
            raise ContractError("contract_unknown", "The stored contract is too large.", "$.contract_revision")
        contract = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ContractError("contract_unknown", "No contract is stored for this revision: it expired, was "
                            "prepared by another installation or with delivery inline. Pass the retained "
                            "contract instead.", "$.contract_revision") from None
    if not isinstance(contract, dict) or contract.get("contract_revision") != revision:
        raise ContractError("contract_revision_mismatch", "The stored contract does not carry this revision.",
                            "$.contract_revision")
    return contract


def _resolved(paths) -> list[Path]:
    resolved = []
    for path in paths:
        try:
            if path.is_dir():
                resolved.append(path.resolve())
        except OSError:
            continue
    return resolved


def _result_roots() -> list[Path]:
    """Where a result file may be read: the exchange and the temporary directories."""
    return _resolved([exchange_dir(), Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/folders")])


def _transcript_roots() -> list[Path]:
    """Client homes, where only transcripts may be read: they also hold settings and credentials."""
    home = Path.home()
    homes = [home / ".codex", *home.glob(".claude*")]
    homes += [Path(os.environ[name]) for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME") if os.environ.get(name)]
    return _result_roots() + _resolved(homes)


def _claude_text(record: dict) -> tuple[str | None, str | None, bool]:
    """(message id, text, hand-back) of a Claude Code assistant record.

    A ``SubagentHandback`` message is the worker's result, so it is returned alone: the text
    blocks of the same message are the worker's own narration, and a result preceded by a
    sentence such as "Composing the envelope" would be read as malformed (#581). A hand-back
    whose message is empty or blank carries no result and is not one of them, so a result in
    the text blocks beside it is still read.
    """
    message = record.get("message")
    if (record.get("type") != "assistant" or not isinstance(message, dict)
            or not isinstance(message.get("id"), str)):  # Claude message IDs are strings
        return None, None, False
    texts, handbacks = [], []
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif (block.get("type") == "tool_use" and block.get("name") == HANDBACK_TOOL
              and isinstance(block.get("input"), dict) and isinstance(block["input"].get("message"), str)
              and block["input"]["message"].strip()):  # a blank hand-back carries no result
            handbacks.append(block["input"]["message"])
    parts = handbacks or texts
    return message.get("id"), ("\n".join(parts) if parts else None), bool(handbacks)


def _hands_back(message: dict) -> bool:
    """Whether a Claude Code assistant message, as one record holds it, holds calls and every
    one of them is ``SubagentHandback``, a blank one included: such a record ends the run."""
    content = message.get("content")
    calls = [block for block in (content if isinstance(content, list) else [])
             if isinstance(block, dict) and block.get("type") == "tool_use"]
    return bool(calls) and all(call.get("name") == HANDBACK_TOOL for call in calls)


def _waits_on_tool(message: dict) -> bool:
    """Whether a Claude Code assistant message, as one record holds it, leaves the worker
    waiting on a tool call.

    ``stop_reason`` ``tool_use`` closes a message that asked for a tool, and the run goes on
    with that tool's answer, so the text before the call narrates a step. ``SubagentHandback``
    is the one call that ends the run instead (#955). Claude Code writes one record per
    content block and stamps each with the stop reason of the whole message, so the thinking
    and text records of such a message say ``tool_use`` too, while the record of its call may
    not be on disk yet or be half written. A record that says ``tool_use`` therefore waits
    unless it holds calls and every one of them is the hand-back, a blank one included
    (`_hands_back`).
    """
    return message.get("stop_reason") == "tool_use" and not _hands_back(message)


def _codex_text(record: dict) -> str | None:
    payload = record.get("payload")
    if (record.get("type") != "response_item" or not isinstance(payload, dict)
            or payload.get("type") != "message" or payload.get("role") != "assistant"):
        return None
    content = payload.get("content")
    parts = [block["text"] for block in (content if isinstance(content, list) else [])
             if isinstance(block, dict) and block.get("type") == "output_text" and isinstance(block.get("text"), str)]
    return "".join(parts) or None


def _scan_transcript(lines) -> tuple[str | None, bool]:
    """(the last assistant message, whether the worker still waits on a tool call) of a
    Claude Code or Codex transcript, given its lines; `final_message` describes the first.

    Each record that carries text, and each Claude Code record that states a stop reason,
    decides the wait anew: the worker waits when that record stopped for a tool call
    (`_waits_on_tool`) and its message has handed nothing back so far, neither a non-blank
    hand-back nor a record whose calls are all the hand-back, a blank one included
    (`_hands_back`). So a thinking or text record stamped ``tool_use`` keeps it waiting until
    its message hands back, and the later records of that message do not restart the wait:
    the text beside a blank hand-back is the result whichever record carries it. A record
    with another stop reason, a non-blank hand-back or text without a stop reason ends the
    wait. The tool's answer changes nothing, and neither does a record with no text and no
    stop reason: its message is still being written. A Codex rollout has no such record, so
    its worker never waits here.
    """
    final, final_id, final_handback, ended_id, waiting = None, None, False, None, False
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        try:  # a record of any other shape is skipped whole, so a later valid one still counts
            message_id, text, handback = _claude_text(record)
            if message_id is not None and (handback or _hands_back(record["message"])):
                ended_id = message_id  # no later record of this message waits, even after a blank hand-back
            closed = message_id is not None and record["message"].get("stop_reason") is not None
            waits = closed and message_id != ended_id and _waits_on_tool(record["message"])
            if text is None:
                text, message_id, handback = _codex_text(record), None, False
        except (AttributeError, KeyError, TypeError):
            continue
        if closed or text is not None:
            waiting = waits
        if text is None:
            continue
        if message_id is not None and message_id == final_id and final is not None:
            if final_handback and not handback:
                continue  # this message handed its result back; its narration is not part of it
            if handback == final_handback:
                final += "\n" + text
                continue
        final, final_id, final_handback = text, message_id, handback
    return (final.strip() if final and final.strip() else None), waiting


def final_message(lines) -> str | None:
    """The last assistant message of a Claude Code or Codex transcript, given its lines.

    Claude Code writes one line per content block, so the text blocks of one message id are
    joined; a later message without text leaves the earlier text as the final one. A
    ``SubagentHandback`` message is the result of its own message: it replaces that message's
    text blocks instead of joining them, whichever record carries them (#581).

    That text is the last one whether or not the transcript goes on: the turn log reads the
    answer given before a closing call through it. `read_result` asks whether a worker is done.
    """
    return _scan_transcript(lines)[0]


# The one place this sentence is written: diagnostic() cuts a message at 240 characters, so the
# surface test that checks every result_ref wording reads it from here instead of a raised error.
EMPTY_REFERENCE = ("result_ref holds no result yet: the worker may be running, or its .output is empty. "
                   "Pass an absolute path: projects/<project>/<session>/subagents/agent-<id>.jsonl, "
                   "or workflows/wf_<id>/ in it, under CLAUDE_CONFIG_DIR or the .claude home.")


class WorkerOutput:
    """A worker's result as ``result_ref`` names it, and the transcript it was read from, if any."""

    def __init__(self, text: str, transcript: str | None = None):
        self.text = text
        self._transcript = transcript

    def usage(self) -> dict | None:
        """The usage counters of the transcript (``transcript_usage.usage_of``), counted when
        asked for, since most validations keep them nowhere. None for a plain result file and
        for a transcript that names no model response, such as a Codex rollout."""
        if self._transcript is None:
            return None
        return transcript_usage.usage_of(io.StringIO(self._transcript))


def read_result(reference) -> str:
    """The worker's result named by ``result_ref``: a result file, or the final assistant
    message of a Claude Code agent transcript (``agent-<id>.jsonl``, a task ``.output``) or a
    Codex rollout (``rollout-*.jsonl``).

    A Claude Code transcript whose worker still waits on a tool call holds no result yet: its
    last text narrates a step, and judged as the result it answered ``invalid_header`` and an
    escalation for work that was not finished (#955)."""
    return read_output(reference).text


def read_output(reference) -> WorkerOutput:
    """``read_result`` together with the transcript the result was read from, for its counters."""
    if not isinstance(reference, str) or not reference or not Path(reference).is_absolute():
        raise ContractError("invalid_result_ref", "result_ref must be an absolute file path.", "$.result_ref")
    try:
        path = Path(reference).resolve(strict=True)
        size = path.stat().st_size
    except (OSError, ValueError):  # ValueError: an embedded NUL byte
        raise ContractError("result_ref_missing", "result_ref does not name a readable file.", "$.result_ref") from None
    transcript = path.suffix in TRANSCRIPT_SUFFIXES
    if not any(path.is_relative_to(root) for root in (_transcript_roots() if transcript else _result_roots())):
        raise ContractError("result_ref_outside", "result_ref must be a result file under a temporary directory "
                            "or the subagent exchange directory, or a transcript there or in a Claude or Codex "
                            "home.", "$.result_ref")
    if not path.is_file():
        raise ContractError("result_ref_missing", "result_ref does not name a regular file.", "$.result_ref")
    limit = MAX_TRANSCRIPT_BYTES if transcript else MAX_RESULT_FILE_BYTES
    too_large = ContractError("result_ref_too_large", "result_ref is larger than a result can be.", "$.result_ref")
    if size > limit:
        raise too_large
    try:
        with path.open("rb") as handle:  # one bounded read: a worker may still be appending
            raw = handle.read(limit + 1)
    except OSError:
        raise ContractError("result_ref_unreadable", "result_ref could not be read.", "$.result_ref") from None
    if len(raw) > limit:
        raise too_large
    decoded = None
    if transcript:  # undecodable bytes in unrelated records are tolerated, as the client wrote them
        decoded = raw.decode("utf-8", errors="replace")
        text, waiting = _scan_transcript(io.StringIO(decoded))
        if waiting:
            text = None  # narration of a step the worker has not finished, never its result
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ContractError("invalid_text", "The result file is not valid UTF-8 text.", "$.result_ref") from None
    if not text or not text.strip():
        raise ContractError("result_ref_empty", EMPTY_REFERENCE, "$.result_ref")
    return WorkerOutput(text, decoded)

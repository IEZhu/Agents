"""One exact action a human decides about: the call of a tool, written out so that the human reads what the gate compares.

An action is the tool's name and its whole input, so its addressee and its text are in it whatever the tool calls
them, and ``digest`` is the SHA-256 of both. ``question`` writes it out for the decision queue and for the client's own
question: every field with its value, short ones first, a character nobody would see as an escape, and each local file
the input names with its size and SHA-256, since the text a page is published from is in the file and not in the call.
What the human reads is this module's text and never the asking agent's, and the gate (``gate.py``) writes it again from
the call that follows and compares the two (docs/human-gate.md).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

from src.decisions import validation as v
from src.decisions.printable import printable

APPROVE, REJECT = "approve", "reject"
# The refusal stands first, so that an answer given in passing is no approval.
OPTIONS = [{"key": REJECT, "label": "Do not do it", "detail": "The AI does not do this."},
           {"key": APPROVE, "label": "Do exactly this, once", "detail": "The AI may do this one action once, and nothing "
                                                                      "else."}]
GROUP = "About a person"
# What the client's question shows above it, at most 12 characters.
HEADER = "One action"
QUESTION_TOOL = "AskUserQuestion"
TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,127}")
# The question ends with the action's digest, by which the client's report of a pressed button finds its action.
MARK = re.compile(r"\nAction: sha256:([0-9a-f]{64})\Z")
INLINE_MAX = 100  # a longer value, or one of several lines, stands below its field's name
FILE_MAX_BYTES = 64 * 1024 * 1024
PATH_MAX = 1024
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]+")


def digest(tool: str, value: dict) -> str:
    """The SHA-256 of the tool and its whole input as JSON, members in one order: another text, addressee or tool has
    another one. ValueError for what JSON in UTF-8 cannot carry."""
    text = json.dumps({"tool": tool, "input": value}, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def leaves(value: object, path: str = ""):
    """Every value of the input that is no filled object or array, with the path that leads to it."""
    if isinstance(value, dict) and value:
        for name, item in value.items():
            shown = name if _PLAIN_NAME.fullmatch(name) else json.dumps(printable(name), ensure_ascii=False)
            yield from leaves(item, f"{path}.{shown}" if path else shown)
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from leaves(item, f"{path}[{index}]")
    else:
        yield path, value


def files(value: object, base: Path | str) -> dict[str, tuple[int, str]]:
    """The local files the input names, by the text that names them: size and SHA-256. A relative path is looked for
    under ``base`` and under every directory the input names, as a page's files under its root."""
    texts = [leaf for _, leaf in leaves(value) if isinstance(leaf, str) and 0 < len(leaf) <= PATH_MAX
             and "\n" not in leaf and ("/" in leaf or "." in leaf or os.sep in leaf)]
    names = {text: os.path.expanduser(text) for text in texts}
    folders = [str(base), *(name for name in names.values() if os.path.isabs(name) and os.path.isdir(name))]
    found: dict[str, tuple[int, str]] = {}
    for text, name in names.items():
        path = next(filter(os.path.isfile, (os.path.join(folder, name) for folder in folders)), None)
        if path is None:
            continue
        with open(path, "rb") as handle:
            content = handle.read(FILE_MAX_BYTES + 1)
        if len(content) > FILE_MAX_BYTES:
            raise v.refuse("invalid_request", "action.input names a file larger than 64 MiB, which no question can name "
                                              "exactly")
        found[text] = (len(content), hashlib.sha256(content).hexdigest())
    return found


def _field(path: str, leaf: object) -> list[str]:
    """One field of the input. Every line of a longer text starts with a bar, so no text can pass for a field."""
    if not isinstance(leaf, str):
        return [f"{path}: {json.dumps(leaf)}"]
    rows = [printable(row) for row in leaf.split("\n")]
    if len(rows) == 1 and len(leaf) <= INLINE_MAX:
        return [f'{path}: "{rows[0]}"']
    return [f"{path}:", *(f"| {row}" if row else "|" for row in rows)]


def question(tool: str, value: dict, base: Path | str) -> str:
    """The question about exactly this action, as the queue keeps it and the client shows it."""
    found, shown = files(value, base), list(leaves(value))
    if sum(len(leaf) for _, leaf in shown if isinstance(leaf, str)) > 2 * v.QUESTION_MAX:
        raise _too_long()
    lines = ["May the AI do exactly this, once?", "", f"Tool: {tool}"]
    for path, leaf in sorted(shown, key=lambda item: (len(_field(*item)) > 1, item[0])):
        lines += _field(path, leaf)
        if isinstance(leaf, str) and leaf in found:
            size, content = found[leaf]
            lines.append(f"  (a file of {size} bytes, SHA-256 {content}; read it before you decide)")
    if not found and not any(isinstance(leaf, str) and " " in leaf.strip() for _, leaf in shown):
        lines.append("  (no text is shown here: what the tool sends is kept elsewhere and can still change)")
    lines += ["", f"Action: sha256:{digest(tool, value)}"]
    try:
        return v.text("action", "\n".join(lines), v.QUESTION_MAX, required=True)
    except v.DecisionError as error:
        raise _too_long() if "characters; at most" in str(error) else error


def _too_long() -> v.DecisionError:
    return v.refuse("action_too_long", f"the action does not fit the {v.QUESTION_MAX} characters a question shows, and "
                                       "the human signs only what they can read: shorten the text, or hand it to the "
                                       "human and leave the act to them")


def asked(op: dict, base: Path | str) -> dict:
    """An ask that names its ``action`` as the plain ask the queue keeps: the title, the question and the options are
    this module's, and it recommends no option, so no touch that accepts recommendations signs it with others."""
    given = op["action"]
    if (not isinstance(given, dict) or set(given) != {"tool", "input"} or not isinstance(given["input"], dict)
            or not isinstance(given["tool"], str) or not TOOL.fullmatch(given["tool"])):
        raise v.refuse("invalid_request", "action is {tool, input}: the exact name of the tool and the whole input of "
                                          "the call you want to make")
    taken = sorted({"title", "question", "options", "recommended"} & set(op))
    if taken:
        raise v.refuse("invalid_request", f"an ask with an action takes no {', '.join(taken)}: the server writes them "
                                          "from the action; your opinion goes into recommendation")
    if not isinstance(op.get("context"), str) or not op["context"].strip():
        raise v.refuse("invalid_request", "an ask with an action needs context: the facts, the risks and what you do "
                                          "not know")
    try:
        text = question(given["tool"], given["input"], base)
    except OSError:
        raise v.refuse("invalid_request", "action.input names a file that cannot be read") from None
    except (TypeError, UnicodeError):
        raise v.refuse("invalid_request", "action.input holds a value JSON in UTF-8 cannot carry") from None
    rest = {name: item for name, item in op.items() if name != "action"}
    return {"group": GROUP, "priority": "now", **rest, "title": f"A decision about a person: {given['tool']}",
            "question": text, "options": [dict(option) for option in OPTIONS], "recommended": None}


def buttons(text: str) -> dict:
    """The input of the client's own question about the same action, for a machine where no passkey is enrolled."""
    return {"questions": [{"question": text, "header": HEADER, "multiSelect": False,
                           "options": [{"label": option["label"], "description": option["detail"]}
                                       for option in OPTIONS]}]}


def pressed(report: object, text: str) -> str | None:
    """The option whose button the client reports as pressed under the question ``text``: only for exactly that question
    with its two buttons, and None for a typed answer, words added to a button, or a question that ran out of time."""
    if not isinstance(report, dict) or report.get("questions") != buttons(text)["questions"]:
        return None
    notes, answers = report.get("annotations"), report.get("answers")
    if report.get("response") or "afkTimeoutMs" in report or (isinstance(notes, dict) and any(notes.values())):
        return None
    if not isinstance(answers, dict) or set(answers) != {text}:
        return None
    return next((option["key"] for option in OPTIONS if option["label"] == answers[text]), None)

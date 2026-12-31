"""One exact action a human decides about: the call of a tool, written out so that the human reads what the gate compares.

An action is the tool's name and its whole input, so its addressee and its text are in it whatever the tool calls
them, and ``digest`` is the SHA-256 of both. ``question`` writes it out for the decision queue and for the client's own
question: every field with its value, short ones first, a character nobody would see as an escape, each local file the
input names with its size and SHA-256, since the text a page is published from is in the file and not in the call, and
what the input only points to. What the human reads is this module's text and never the asking agent's, and the gate
(``gate.py``) writes it again from the call that follows and compares the two (docs/human-gate.md). ``summary`` says the
same of an ordinary send in a few lines.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Iterable

from src.decisions import tools, validation as v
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
# The same line in a question into which the agent wrote words of its own.
NAMED = re.compile(r"Action: sha256:([0-9a-f]{64})(?![0-9a-f])")
INLINE_MAX = 100  # a longer value, or one of several lines, stands below its field's name
FILES_MAX_BYTES = 64 * 1024 * 1024  # of all the files one action names
PATH_MAX = 4_096  # no longer path fits a question
# What a call may hold for the gate to read it: far more than any message, and little enough to be read at once.
VALUES_MAX, PLACE_MAX = 100_000, 1_000
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]+")

# What a field holds, by the words of its name (``role``). A text, by the last word:
TEXTS = frozenset("text body message content subject title comment description note caption html markdown summary msg "
                  "snippet".split())
TEXT_FROM = 40  # a longer value of several words is a text in any field
# whom it is for, by the last word that is no mere form of a name,
ADDRESSEES = frozenset("to cc bcc recipient address email mail phone number channel chat conversation thread room group "
                       "user member person contact guest attendee participant invitee assignee reviewer customer patient "
                       "audience destination target".split())
FORMS = frozenset("id ids uuid key name ts handle number address slug".split())
# and from whom, by any word: a value that stands in every call of one account.
SENDERS = frozenset("from sender account author as my me own self".split())
# of which these may name somebody else, to whom the answers go or whose words they are.
ANSWERED = frozenset("reply author account".split())
# The words that say that a value names a local file or folder, and those of one that only points to something.
FILES = frozenset("file files filename filepath path paths attachment attachments folder directory dir root image "
                  "images".split())
POINTERS = frozenset("id ids uuid ts url uri link href".split())
_LOCAL_PATH = re.compile(r"(?:file:|~?[/\\]|\.\.?[/\\]|[A-Za-z]:[/\\])", re.IGNORECASE)
_WEB = re.compile(r"(?!file:)[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# How much of an ordinary send its prompt shows.
SUMMARY_FIELDS, SUMMARY_CHARS = 5, 120
MAIL_TO, COPIES = frozenset({"to", "cc", "bcc"}), frozenset({"cc", "bcc"})


class Unreadable(ValueError):
    """A call that holds more than the gate reads."""


def words(name: str) -> list[str]:
    return [word.lower() for word in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+", name)]


def digest(tool: str, value: dict) -> str:
    """The SHA-256 of the tool and its whole input as JSON, members in one order: another text, addressee or tool has
    another one. ValueError for what JSON in UTF-8 cannot carry."""
    text = json.dumps({"tool": tool, "input": value}, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def leaves(value: object):
    """Every value of the input that is no filled object or array: the path that leads to it, the names of the last three
    members on the way and the value. ``Unreadable`` for an input of more values, or deeper, than the gate reads."""
    waiting, seen = [("", (), value)], 0
    while waiting:
        path, names, item = waiting.pop()
        if not item or not isinstance(item, (dict, list)):
            yield path, names, item
            continue
        seen += len(item)
        if seen > VALUES_MAX:
            raise Unreadable(f"it holds more than {VALUES_MAX} values")
        inner = ([(name if _PLAIN_NAME.fullmatch(name) else json.dumps(name, ensure_ascii=False), name)
                  for name in item] if isinstance(item, dict) else [(f"[{index}]", None) for index in range(len(item))])
        if len(path) + max(len(shown) for shown, _ in inner) >= PLACE_MAX:
            raise Unreadable("it is nested too deeply or its names are too long")
        dot = "." if path and isinstance(item, dict) else ""
        waiting += [(f"{path}{dot}{shown}", names if name is None else (*names[-2:], name), child) for (shown, name), child
                    in zip(reversed(inner), reversed(list(item.values()) if isinstance(item, dict) else item))]


@functools.lru_cache(maxsize=VALUES_MAX)
def role(names: tuple[str, ...]) -> str:
    """What a field holds, by its name and those of the members around it: a ``text``, whom it goes ``to``, whom it comes
    ``from``, or any other ``place``, which may say where it goes in words nobody listed."""
    found = [word for name in names for word in words(name) if not word.isdigit()]
    last = found[-1] if found else ""
    if last.removesuffix("s") in TEXTS:
        return "text"
    whose = found[found.index("user") + 1:] if "user" in found else []  # user_google_email is the account's own
    if SENDERS.intersection(found) or found[-2:] == ["reply", "to"] or set(whose) - (FORMS - {"address"}):
        return "from"
    named = [word for word in found if word not in FORMS][-1:]
    return "to" if any(word in ADDRESSEES or word.removesuffix("s") in ADDRESSEES for word in (last, *named)) else "place"


def holds(names: tuple[str, ...], leaf: object) -> str:
    """What one value of a call holds: its field's ``role``, or who gets a ``copy``, a ``flag``, or a ``text`` where a
    longer value of several words stands in a field of another name."""
    if isinstance(leaf, bool):
        return "flag"
    kind = role(names)
    if kind == "to" and COPIES.intersection(word for name in names for word in words(name)):
        return "copy"
    plain = " ".join(str(leaf).split())
    return "text" if kind == "place" and " " in plain and len(plain) > TEXT_FROM else kind


def prose(leaf: object) -> bool:
    """Whether a value reads as words to somebody, whatever its field is called: twelve characters or more with a space."""
    plain = " ".join(str(leaf).split())
    return " " in plain and len(plain) >= 12


def _local(text: str) -> str:
    """The path a text names: a file's URL as its path, a home directory written out."""
    if text[:5].lower() == "file:":
        from urllib.parse import urlsplit  # here, because the hook starts for every call and hardly any holds one
        from urllib.request import url2pathname
        with contextlib.suppress(ValueError):  # no URL after all
            return url2pathname(urlsplit(text).path)
    return os.path.expanduser(text)


def _names_a_file(names: tuple[str, ...], text: str) -> bool:
    """Whether a value says that it names a local file, by its own form or by its field's name. A name may hold a line
    break, but a text of several lines is a file's name only where there is such a file (``files``)."""
    if len(text) > PATH_MAX or _WEB.match(text):
        return False
    found = [word for name in names for word in words(name)]
    return _LOCAL_PATH.match(text) is not None or (bool(FILES.intersection(found)) and found[-1] not in POINTERS)


def files(value: object, bases: Iterable[Path | str]) -> dict[str, list[tuple[str, int, str]]]:
    """The local files the input names, by the text that names them: path, size and SHA-256 of each file it can mean. A
    relative name is looked for under every folder the input names, as a page's files under its root, a folder's name
    among them, and under each of ``bases``. Which of them the tool takes is the tool's to say, so all that are there
    count. A folder has size -1."""
    texts = dict.fromkeys(leaf for _, names, leaf in leaves(value) if isinstance(leaf, str) and 0 < len(leaf) <= PATH_MAX
                          and "\0" not in leaf and not _WEB.match(leaf)
                          and ("/" in leaf or "." in leaf or os.sep in leaf or _names_a_file(names, leaf)))
    bases = [os.path.abspath(base) for base in bases]
    places = {text: [os.path.join(base, _local(text)) for base in bases] for text in texts}
    folders = dict.fromkeys(os.path.realpath(path) for paths in places.values() for path in paths if os.path.isdir(path))
    below = [os.path.join(folder, _local(text)) for text in places if not os.path.isabs(_local(text)) for folder in folders]
    folders.update(dict.fromkeys(os.path.realpath(path) for path in below if os.path.isdir(path)))
    found, read, left = {}, {}, FILES_MAX_BYTES
    for text, paths in places.items():
        named = [os.path.join(folder, _local(text)) for folder in folders if not os.path.isabs(_local(text))]
        for path in dict.fromkeys(os.path.realpath(path) for path in (*named, *paths)):
            if os.path.isdir(path):
                read[path] = (path, -1, "")
            elif os.path.isfile(path) and path not in read:
                with open(path, "rb") as handle:
                    content = handle.read(left + 1)
                left -= len(content)
                if left < 0:
                    raise v.refuse("invalid_request", "action.input names files of more than 64 MiB, which no question can "
                                                      "name exactly")
                read[path] = (path, len(content), hashlib.sha256(content).hexdigest())
            if path in read:
                found.setdefault(text, []).append(read[path])
        if len(found) > v.QUESTION_MAX // INLINE_MAX:  # each takes a longer line than that
            raise _too_long()
    return found


def _field(path: str, leaf: object) -> list[str]:
    """One field of the input. Every line of a longer text starts with a bar, so no text can pass for a field."""
    path = printable(path)
    if not isinstance(leaf, str):
        return [f"{path}: {json.dumps(leaf)}"]
    rows = [printable(row) for row in leaf.split("\n")]
    if len(rows) == 1 and len(leaf) <= INLINE_MAX:
        return [f'{path}: "{rows[0]}"']
    return [f"{path}:", *(f"| {row}" if row else "|" for row in rows)]


def _of_file(text: str, path: str, size: int, content: str, among: int) -> str:
    """What the question says of a file its action names, or of each one that a relative name can mean."""
    what = "folder" if size < 0 else "file" if among == 1 else f"file, one of {among} of that name"
    named = f"a {what}" if path == text else f"a {what}: {printable(path)}"
    if size < 0:
        return f"  ({named}; this question does not hold what is in it)"
    return f"  ({named}, {size} bytes, SHA-256 {content}; read it before you decide)"


def question(tool: str, value: dict, bases: Iterable[Path | str]) -> str:
    """The question about exactly this action, as the queue keeps it and the client shows it. ``bases`` are the
    directories a relative file name may be meant from."""
    shown = list(leaves(value))
    if sum(len(path) + (len(leaf) if isinstance(leaf, str) else 0) for path, _, leaf in shown) > 2 * v.QUESTION_MAX:
        raise _too_long()
    found, elsewhere = files(value, bases), []
    lines = ["May the AI do exactly this, once?", "", f"Tool: {tool}"]
    if not value:
        shown = []
        lines.append("(the call has no input)")
    for path, names, leaf in sorted(shown, key=lambda item: (len(_field(item[0], item[2])) > 1, item[0])):
        lines += _field(path, leaf)
        text = leaf if isinstance(leaf, str) else ""
        if text in found:
            lines += [_of_file(text, *item, len(found[text])) for item in found[text]]
        elif text and "\n" not in text and _names_a_file(names, text):
            lines.append("  (no file of that name was found here, so this question does not hold what is in it)")
        elif _WEB.match(text) or (leaf not in (None, "") and not isinstance(leaf, (bool, dict, list)) and names
                                  and POINTERS.intersection(words(names[-1])[-1:])):
            elsewhere.append(printable(path))
    if elsewhere:
        lines.append(f"Not shown here, because it is kept elsewhere and can still change: what {', '.join(elsewhere)} "
                     f"point{'s' if len(elsewhere) == 1 else ''} to")
    elif not found and not any(isinstance(leaf, str) and " " in leaf.strip() for _, _, leaf in shown):
        lines.append("Not shown here: any text. What the tool sends is kept elsewhere and can still change")
    if any("  " in line.lstrip(" ") for line in lines):  # as ``text`` below leaves them, and the queue keeps them
        lines.append("Where several spaces stand in a row, this question shows one")
    lines += ["", f"Action: sha256:{digest(tool, value)}"]
    try:
        return v.text("action", "\n".join(lines), v.QUESTION_MAX, required=True)
    except v.DecisionError as error:
        raise _too_long() if "characters; at most" in str(error) else error


def _too_long() -> v.DecisionError:
    return v.refuse("action_too_long", f"the action does not fit the {v.QUESTION_MAX} characters a question shows, and "
                                       "the human signs only what they can read: shorten the text, or hand it to the "
                                       "human and leave the act to them")


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def summary(tool: str, value: dict) -> str:
    """What an ordinary send is about to do, for the client's prompt: the tool, whom it goes to, one text of it at least
    and how many of both are left out. The values stand in quotes, which none of them can close, because they are the
    agent's words or somebody else's."""
    server, _, name = tool.removeprefix("mcp__").partition("__")
    if program := tools.program(tool):
        name = tool.removeprefix(f"{program}__")
        server = f"{program.removeprefix(f'mcp__{server}__')}, connected through {server}"
    lines = [f"The AI wants to reach other people with {f'{name} of {server}' if name else tool}:"]
    page = (tool in tools.CHANGES_PAGE or tool in tools.NEW_PAGE) and tools.names_readers(value)

    def reader(path: str) -> bool:
        """Whether a value stands in the field that says whom a page is open to. It is shown also where it is empty."""
        return page and re.split(r"[.\[]", path, maxsplit=1)[0] == tools.READERS

    shown = [(path, "to" if reader(path) else
              "words" if (kind := holds(names, leaf)) == "place" and prose(leaf) else kind, leaf, names)
             for path, names, leaf in leaves(value) if reader(path) or leaf not in (None, "", {}, [])]
    # Whom a mail goes to stands before every other addressee, and the message always has a line: the longest text, or,
    # where no field reads as one, the longest words in a field nobody listed.
    kinds = [item[1] for item in shown]
    message = max((item for item in shown if item[1] == ("text" if "text" in kinds else "words")),
                  key=lambda item: len(str(item[2])), default=None)

    def rank(item):
        named = item[1] in ("to", "copy")
        mail = named and MAIL_TO.intersection(word for name in item[3] for word in words(name))
        return item != message, not mail, not named, item[1] not in ("text", "words")

    rows = sorted(shown, key=rank)[:SUMMARY_FIELDS]
    for path, _, leaf, _ in sorted(rows, key=shown.index):
        first, more, _ = str(leaf).strip().partition("\n") if isinstance(leaf, str) else (json.dumps(leaf), "", "")
        text = cut(printable(first[:SUMMARY_CHARS + 1]), SUMMARY_CHARS).replace('"', "'") + (" \u2026" if more else "")
        lines.append(f'  {cut(printable(path), INLINE_MAX)}: ' + (f'"{text}"' if isinstance(leaf, str) else text))
    left = [{"copy": "to", "words": "text"}.get(item[1], item[1]) for item in shown if item not in rows]
    if left:
        which = [f"{left.count(kind)} {name}" for kind, name in (("to", "saying who gets it"), ("text", "with text"))
                 if left.count(kind)]
        lines.append(f"  and {len(left)} more field{'s' if len(left) != 1 else ''}"
                     + (f", {' and '.join(which)}" if which else ""))
    if not any(item[1] in ("to", "copy") for item in shown):
        lines.append("  The call does not say who gets it.")
    return "\n".join(lines)


def asked(op: dict, bases: Iterable[Path | str]) -> dict:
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
        text = question(given["tool"], given["input"], bases)
    except Unreadable as error:
        raise v.refuse("invalid_request", f"action.input cannot be shown: {error}") from None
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


def said(report: object, text: str) -> str | None:
    """What the human answered under the question ``text``: the approving button only as ``pressed`` takes it, the refusing
    one also where the agent showed the question another way, and ``words`` for everything else they wrote or added. None
    when they gave no answer, or approved something that is not this question."""
    if not isinstance(report, dict) or "afkTimeoutMs" in report:
        return None
    notes, answers = report.get("annotations"), report.get("answers")
    note = notes.get(text) if isinstance(notes, dict) else None
    if isinstance(note, dict) and "unanswered" in note:
        return None
    given = answers.get(text) if isinstance(answers, dict) else None
    if pressed(report, text) or report.get("response") or note or (given and given != OPTIONS[1]["label"]):
        return pressed(report, text) or (REJECT if given == OPTIONS[0]["label"] else "words")
    return None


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

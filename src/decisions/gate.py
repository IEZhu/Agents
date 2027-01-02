"""The gate for decisions about people: whether an agent may do to others what it is about to do.

Claude Code runs ``scripts/human_gate.py`` before a tool call that may reach other people or write a file, and after its
own question to the human. ``decide`` answers the first in one place, and ``STATES`` is the one table of what it can
answer; ``heard`` keeps the button the client reports as pressed. docs/human-gate.md holds the design, the threats and
the limits, and says first what the gate is not: a lock against an agent that has a shell and sets out to get around it.

- Level 1, an ordinary send: the human's allow rule for the tool, or the client's own prompt, is the permission.
- Level 2, an action the agent marked as one about a person by asking about it (``update``, behind decision_update):
  refused until the human approved exactly this action, by the enrolled passkey's signature, or by a button where no
  passkey is enrolled. An approval lets one call through and is taken by making a file only one process can make.
- The files both levels stand on are kept from the agent's own file tools (``guarded.py``).

The queue holds the questions and the signed answers. The gate's own state, in the service's private directory, holds
only pointers: ``asked/`` names for each question the gate worded the queue and its key, one file for each wording, which
nothing changes later; ``stands/`` says since when the queue holds that question, ``pressed/`` what the human answered to
it in the client, ``used/`` holds the approvals taken, ``saw/`` the asks the hook itself saw go by, and ``passkey`` says
that one was ever enrolled. A pointer proves nothing by itself: what it points to is read and checked again.

What the caller's input makes impossible to check is refused, and so is whatever fails once a mark is found. Any other
failure leaves this module as an exception, and the hook then fails: the registration has the client block a tool that
sends and report the failure for the others.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

from src.daemon.state import StateFileError, atomic_private, private_dir, read_state_json, state_dir
from src.decisions import action, allowed, guarded, pages, tools
from src.file_lock import file_lock
from src.runtime_paths import installation_root

FOLDER = "human-gate"
# How long an approval can be used: a signature a day, a button, which no key protects, an hour.
SIGNED_SECONDS = 24 * 3600
PRESSED_SECONDS = 3600
# How long an open question, or an answer, holds back other mail to the same place.
HOLD_SECONDS = 24 * 3600
# A clock that ran backwards by more than this makes an approval's age unknown, and so no approval.
CLOCK_SECONDS = 300
# How long the gate's own state is kept once it holds nothing back: far longer than any approval lives.
KEEP_SECONDS = 90 * 24 * 3600
STATE_MAX_BYTES, STATE_DEPTH = 256 * 1024, 4
# How much of the agent's own names stands in a sentence the human reads.
LABEL_CHARS = 40
LABELS = {option["label"]: option["key"] for option in action.OPTIONS}
# Why an answer is no plain approval: what the human wrote instead of a button or beside it, and whose question it was.
WORDS = "they answered in words of their own"
REWORDED = "the question they answered was no longer in the gate's words"
# The client writes its transcript with a delay, so a missing row is looked for again for this long.
TRANSCRIPT_SECONDS = 2.0
# How often the daemon's memory of heads is asked for, whose lock another reader may hold for a moment.
HEAD_TRIES = 4
# A check that takes longer is a refusal: past its own limit of 15 seconds the client would let a tool go on whose name
# does not say that it sends.
CHECK_SECONDS = 10.0
# How long the hook's sight of an ask stands for a hook that is there.
SAW_SECONDS = 3600
# A mark's file: the action's digest, and which queue, key and wording its question has.
_MARK = re.compile(r"[0-9a-f]{64}\.[0-9a-f]{16}\.json")
# The fields of a question that the gate words, and how an address and a telephone number are found in a value.
WORDED = ("title", "question", "options", "recommended")
_APART = re.compile(r"[\s<>\"'(),;:\[\]]+")
_TELEPHONE = re.compile(r"(?:tel:)?\+?[0-9][0-9 ().-]{5,}")
_DIALLED = re.compile(r"(?<![\w.@+-])(?:tel:\+?|\+|00)[0-9][0-9 ().-]{5,}(?![\w@])")

# --- the table ------------------------------------------------------------------------------------------------------

AGAIN = "Ask the human again, under a new key when this one was answered."


@dataclass(frozen=True)
class State:
    answer: str | None  # what the client is told: deny, allow or ask; None leaves the call to the client
    agent: str  # what the agent reads
    human: str  # what the human sees


STATES = {
    "unreadable": State("deny", "This call cannot be checked, so it is refused: {why}.",
                        "A call was refused, because it cannot be checked: {why}."),
    # The files the gate stands on.
    "kept": State("deny", "No tool of yours writes this file: it is {why}, from which the gate reads what the human "
                          "decided. If it has to change, tell the human, who does it by hand.",
                  "The AI was kept from writing {why}."),
    "unasked": State("deny", "In this permission mode Claude Code can write {why} without asking anybody, so the gate "
                             "refuses it. Tell the human what should change: they do it by hand, or ask you again in "
                             "another permission mode.",
                     "The AI was kept from writing {why}: in this permission mode Claude Code might not have asked you."),
    "guarded": State("ask", "", "The AI wants to write {why}. Say Yes only if you asked for this change."),
    # Level 2: an action somebody asked the human about, or one that is like it.
    "waiting": State("deny", "The human has not decided on '{key}' yet. {why} Then make exactly this call again, once. Do "
                             "not do it another way.",
                     "An action about a person waits for your decision '{key}'."),
    "rejected": State("deny", "The human decided against this action ('{key}'). Do not do it, and not another way either.",
                      "An action about a person was refused: you decided against it in '{key}'."),
    "unsigned": State("deny", "'{key}' has an answer, but not the human's signature: {why}. " + AGAIN,
                      "An action about a person waits: the answer to '{key}' is not signed with your passkey."),
    "unproven": State("deny", "A button was reported for '{key}', but {why}. Show the human the question that "
                              "decision_update returns, unchanged.",
                      "An action about a person waits: no button you pressed is on record for '{key}'."),
    "corrected": State("deny", "The human did not simply approve '{key}': {why}. Read what they said, change the action "
                               "and ask about the new one under a new key.",
                       "An action about a person waits: you added words to '{key}'."),
    "withdrawn": State("deny", "The question '{key}' was withdrawn. Ask the human again, under a new key.",
                       "An action about a person was refused: the question '{key}' was withdrawn."),
    "expired": State("deny", "The approval of '{key}' is too old: {why}. " + AGAIN,
                     "An action about a person waits: your approval of '{key}' is too old."),
    "used": State("deny", "The approval of '{key}' is used up: it let one action through, or its outcome is recorded. "
                          + AGAIN, "An action about a person waits: your approval of '{key}' was used up."),
    "changed": State("deny", "The question '{key}' is not this action any more: the question was revised, or a file it "
                             "names changed or stands somewhere else from here. Name files by their whole path, and ask "
                             "about the action as it is now, under a new key.",
                     "An action about a person waits: it changed after '{key}' was asked."),
    "other": State("deny", "This is not the action the human was asked about in '{key}': {why}. If it is about that person "
                           "too, ask about exactly this call with decision_update. If it is about something else, leave it "
                           "until '{key}' is decided and done, at most a day after it was asked, and do not withdraw that "
                           "question for it.",
                   "An action was refused: it is not the one you were asked about in '{key}' ({why})."),
    "similar": State("ask", "", "This is not the action about a person that you were asked about under the AI's name "
                                "'{key}', but it goes to the same place ({why}), and the AI did not mark it. If somebody's "
                                "life, health or reputation depends on it, say No and ask for a signed decision."),
    "missing": State("deny", "The queue no longer holds '{key}'. Ask the human again.",
                     "An action about a person waits: the queue no longer holds '{key}'."),
    "broken": State("deny", "The gate cannot check '{key}': {why}. Nothing passes until that is mended; tell the human.",
                    "An action about a person was refused: '{key}' cannot be checked ({why})."),
    "signed": State("allow", "", "An action about a person was let through once, on your signature for '{key}'."),
    "pressed": State("allow", "", "An action about a person was let through once, on the button you pressed for '{key}'."),
    # Level 1: an ordinary send, and what is none.
    "unpermitted": State("ask", "", "{why}\nIt did not mark this as a decision about a person. If somebody's life, health "
                                    "or reputation depends on it, say No and ask for a signed decision."),
    "permitted": State(None, "", "This send was not marked as a decision about a person."),
    "quiet": State(None, "", ""),
}
WAITING_PASSKEY = "They sign it in the Decisions tab of the local web UI."
WAITING_BUTTON = (f"Show them the question that decision_update returned, unchanged, with {action.QUESTION_TOOL}: only a "
                  "pressed button counts. The same ask returns it again.")


@dataclass(frozen=True)
class Verdict:
    """What the gate says about one call: a state of the table, the key of the decision it stands on, and why."""

    state: str
    key: str = ""
    why: str = ""

    def output(self) -> dict | None:
        """The hook's answer in the client's own format; None leaves the call to the client without a word."""
        state = STATES[self.state]
        if not state.human:
            return None
        human = f"Agents-Core: {state.human.format(key=action.cut(self.key, LABEL_CHARS), why=self.why)}"
        if state.answer is None:
            return {"systemMessage": human}
        agent = state.agent.format(key=self.key, why=self.why)
        said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": state.answer,
                                       "permissionDecisionReason": f"Gate for decisions about people: {agent}" if agent
                                       else human}}
        # The client shows the reason of an ask in the prompt itself, and a message beside the call for the others.
        return said if state.answer == "ask" else {**said, "systemMessage": human}


# --- the gate's own state --------------------------------------------------------------------------------------------


def state_directory() -> Path:
    """The service's private state directory, which the daemon, the tools and the hook's process share: the one
    AGENTS_SERVICE_DIR names, as in the daemon, else the one the installed daemon recorded, else the default."""
    recorded = None if os.environ.get("AGENTS_SERVICE_DIR") else _recorded()
    return recorded or state_dir()


def _recorded() -> Path | None:
    marker = read_state_json(installation_root() / "data" / ".shared-service.json", None, limit=STATE_MAX_BYTES,
                             depth=STATE_DEPTH)
    return Path(marker["directory"]) if isinstance(marker, dict) and isinstance(marker.get("directory"), str) else None


def hook_directory(named: str | None) -> Path:
    """Where the hook looks: the directory its registration names, else the one the installed daemon recorded. A project's
    settings can set every variable the hook inherits, so AGENTS_SERVICE_DIR counts only where neither is there."""
    return Path(named) if named else _recorded() or state_dir()


def _read(directory: Path, drawer: str, name: str) -> dict | None:
    """One record of the gate's state, None when there is none; StateFileError for anything that is no plain file of
    JSON the gate wrote."""
    record = read_state_json(directory / FOLDER / drawer / f"{name}.json", None, limit=STATE_MAX_BYTES,
                             depth=STATE_DEPTH)
    if record is not None and not isinstance(record, dict):
        raise StateFileError(f"{name}.json is not one the gate wrote")
    return record


def _write(directory: Path, drawer: str, name: str, record: dict) -> None:
    atomic_private(_drawer(directory, drawer) / f"{name}.json", json.dumps(record))


def _drawer(directory: Path, drawer: str) -> Path:
    private_dir(directory)
    private_dir(directory / FOLDER)
    return private_dir(directory / FOLDER / drawer)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _name(digest: str, root: str, key: str, wording: dict) -> str:
    """The name of the mark of one question: the action's digest and, after a point, which question about it. Another
    wording, such as after a file changed, is another question, so no ask ever writes over what an earlier one left."""
    words = json.dumps([wording[field] for field in WORDED], sort_keys=True)
    return f"{digest}.{_hash(chr(0).join((root, key, words)))[:16]}"


def _marks(directory: Path) -> list[str]:
    """The name of every mark that is kept; NotADirectoryError where a file took the place of a folder, which Windows
    tells apart from no folder at all only when asked."""
    folder = directory / FOLDER / "asked"
    try:
        with os.scandir(folder) as entries:
            return [entry.name[:-5] for entry in entries if _MARK.fullmatch(entry.name)]
    except FileNotFoundError:
        for place in (folder, folder.parent, directory):
            if os.path.lexists(place) and not os.path.isdir(place):
                raise NotADirectoryError(f"{place.name} is no folder") from None
        return []


def _mark(directory: Path, name: str) -> dict | None:
    """One mark with the times at which its question was asked first and last, None when it is gone; StateFileError or
    OSError when it cannot be read as the gate wrote it. A mark without those times does not stand: the queue never took
    its question, so nothing holds by it and no answer counts for it."""
    mark = _read(directory, "asked", name)
    if mark is None:
        return None
    times = _read(directory, "stands", name)
    if not (all(isinstance(mark.get(field), str) for field in ("key", "root", "tool", "question"))
            and isinstance(mark.get("fields"), dict)) or (times is not None and not all(
                isinstance(times.get(field), (int, float)) for field in ("at", "last"))):
        raise StateFileError(f"{name}.json is not one the gate wrote")
    return {**mark, **(times or {"at": 0, "last": 0}), "name": name, "stands": times is not None}


def _taken(directory: Path, approval: str) -> bool:
    return os.path.lexists(directory / FOLDER / "used" / _hash(approval))


def _take(directory: Path, approval: str) -> bool:
    """Take an approval for one action: whoever makes the file named after it has it, and everyone after is too late."""
    try:
        os.close(os.open(_drawer(directory, "used") / _hash(approval), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    return True


def _press(directory: Path, name: str, answer: dict) -> bool:
    """Keep the human's answer to one question. Two reports about it can cross, so an approval never takes the place of
    a later answer, and a No always takes that of an approval. False when a later answer stands."""
    _drawer(directory, "pressed")
    with file_lock(directory / FOLDER / "pressed.lock"):
        try:
            kept = _read(directory, "pressed", name)
            refused, approves = kept and kept["answer"] != action.APPROVE, answer["answer"] == action.APPROVE
            # A clock can give both the same moment, and then the No is the last, as everywhere (``_when``).
            later = kept is not None and (refused or approves) and (
                kept["at"] > answer["at"] or (approves and refused and kept["at"] == answer["at"]))
        except (OSError, ValueError, KeyError, TypeError):  # what cannot be read is no answer
            later = False
        if not later:
            _write(directory, "pressed", name, answer)
    return not later


def _tidy(directory: Path, now: float) -> None:
    """Drop what the gate no longer needs, so that a call never reads through years of questions. The questions about one
    action go together, once all are old and none of them holds anything back: a No, an open question and an approval
    nobody used stay however old they are. That an approval was used is kept for good, in an empty file: without it a
    letter that went out would count as one that did not."""
    drawers = {name: _drawer(directory, name) for name in ("asked", "stands", "pressed", "saw")}
    asked, logs = {}, {}
    for name in _marks(directory):
        asked.setdefault(name[:64], []).append(f"{name}.json")
    for files in asked.values():
        with contextlib.suppress(OSError):  # another session tidies too, and what is no file the gate made stays
            if all(_old(drawers["asked"] / file, now) for file in files) and not _keeps(files, directory, now, logs):
                for path in (drawers[name] / file for file in files for name in ("asked", "stands", "pressed")):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)
    for drawer, folder in drawers.items():
        for entry in list(os.scandir(folder)):
            of_a_question = drawer in ("asked", "stands", "pressed") and os.path.lexists(drawers["asked"] / entry.name)
            with contextlib.suppress(OSError):
                if not (of_a_question and _MARK.fullmatch(entry.name)) and _old(entry.path, now):
                    os.unlink(entry.path)


def _old(path: Path | str, now: float) -> bool:
    return now - os.stat(path, follow_symlinks=False).st_mtime > KEEP_SECONDS


def _keeps(files: list[str], directory: Path, now: float, logs: dict) -> bool:
    """Whether the questions about one action still hold it, or a call that carries its message, back; also when that
    cannot be told."""
    try:
        marks = [mark for file in files if (mark := _mark(directory, file[:-5])) is not None]
    except (OSError, ValueError):
        return True
    return bool(marks) and _held(sorted(marks, key=_asked), True, directory, now, logs) is not None


def _passkey(directory: Path) -> str:
    """Whether a passkey signs here: ``enrolled``; ``gone``, when one did and its file is not there any more; ``none``.
    The gate notes a passkey it saw, so that no button takes the place of one whose file is gone."""
    from src.decisions.signers import SignerBook
    note = directory / FOLDER / "passkey"
    if not SignerBook(directory).enrolled():
        return "gone" if os.path.lexists(note) else "none"
    if not os.path.lexists(note):
        _drawer(directory, "asked")
        atomic_private(note, "A passkey was enrolled here. While this file stays, no button takes its place.\n")
    return "enrolled"


def _fields(value: dict) -> dict[str, list]:
    """What tells one action from another, by field and as digests, never as words: the value in its plain form, whatever
    its case and spacing; how much it tells, 1 from six characters on, 2 for prose, twelve or more with a space, and 3 for
    the longest prose of the call, its message; what the field ``action.holds``; and each address a field for people
    names, however it is written."""
    found, message = {}, ("", 0)
    for path, names, leaf in action.leaves(value):
        if leaf in (None, "", {}, []):  # as good as left out
            continue
        plain, holds = " ".join(str(leaf).casefold().split()), action.holds(names, leaf)
        prose = action.prose(plain)
        found[path] = [_hash(plain), (len(plain) >= 6) + prose, holds,
                       [_hash(place) for place in _addresses(plain)] if holds in ("to", "copy", "from") else []]
        if prose and holds in ("text", "place") and len(plain) > message[1]:
            message = path, len(plain)
    if message[1]:
        found[message[0]][1] = 3
    return found


def _addresses(plain: str) -> list[str]:
    """The mail addresses a value names, beside a name, in angle brackets or several in one; else the digits of its
    telephone numbers, written with ``+``, ``00`` or ``tel:`` where something stands beside them; else the value itself.
    Each look at a value is one pass over it, since a long one must not outlast the client's patience."""
    mail = {word.strip(".") for word in _APART.split(plain) if "@" in word[1:-1]}
    numbers = [plain] if _TELEPHONE.fullmatch(plain) else _DIALLED.findall(plain)
    return sorted(mail) or sorted({re.sub(r"\D", "", number).lstrip("0") for number in numbers}) or [plain]


# --- asking ---------------------------------------------------------------------------------------------------------


def update(store, ops: object, *, memory=None, now: float | None = None) -> dict:
    """decision_update's write. An ask that names an ``action`` becomes the question about exactly that call and marks
    the call for the gate; the mark is written first, so the queue never holds a question about an action the gate does
    not know, and stands once the queue took the question. A refused ask so changes nothing about what stands already.
    Everything else goes to the store as it is."""
    named = [index for index, op in enumerate(ops) if isinstance(op, dict) and op.get("op") == "ask"
             and "action" in op] if isinstance(ops, list) else []
    if not named:
        return store.apply(ops, origin="agent", memory=memory)
    from src.decisions import validation as v
    if len(named) > 1:
        raise v.refuse("invalid_request", "ask about one action at a time: each is a decision of its own")
    op, now = ops[named[0]], time.time() if now is None else now
    plain = action.asked(op, [store.root])
    key, tool, value = v.key("key", op.get("key")), op["action"]["tool"], op["action"]["input"]
    directory, digest = state_directory(), action.digest(tool, value)
    _tidy(directory, now)
    name = _name(digest, str(store.root), key, plain)
    # The words decide what a mark holds, so it is written once, and two asks at once do each other no harm.
    mark = {"key": key, "root": str(store.root), "tool": tool, "question": _hash(plain["question"]),
            "fields": _fields(value)}
    try:
        kept = _read(directory, "asked", name) == mark
    except (OSError, ValueError):
        kept = False
    if kept:
        os.utime(directory / FOLDER / "asked" / f"{name}.json")
    else:
        _write(directory, "asked", name, mark)
    result = store.apply([plain if index == named[0] else item for index, item in enumerate(ops)], origin="agent",
                         memory=memory)
    # Only now: no answer to what else stands under this key, such as a question in the agent's own words, counts for it.
    try:
        first = _read(directory, "stands", name)
        since = float(first["at"]) if first else now
    except (OSError, ValueError, KeyError, TypeError):
        since = now
    _write(directory, "stands", name, {"at": since, "last": now})
    told = {"key": key, "sign": "button" if _passkey(directory) == "none" else "passkey",
            "held": _saw(directory, digest, now)}
    told["next"] = " ".join((
        WAITING_PASSKEY if told["sign"] == "passkey" else f"Pass ask_user_question to {action.QUESTION_TOOL} unchanged: only "
        "a pressed button counts. Record it with answer_from_chat, as option approve or reject.",
        "Then make exactly this call, once.",
        "The gate's hook in Claude Code saw this ask and holds the call until then." if told["held"] else
        "No hook of the gate saw this ask, so nothing holds the call: look at decision_view yourself before you make it."
        if tools.seen(tool) else "No hook sees this tool, so nothing holds the call: look at decision_view yourself before "
        "you make it."))
    if told["sign"] == "button":
        told["ask_user_question"] = action.buttons(plain["question"])
    return {**result, "action": told}


def _announce(directory: Path, value: dict, now: float) -> None:
    """The hook saw decision_update being asked about these actions: the note by which the server's answer knows that a
    hook runs for this call, and that both keep their state in one place."""
    ops = value.get("ops")
    for op in ops if isinstance(ops, list) else ():
        asked = op.get("action") if isinstance(op, dict) else None
        if not isinstance(asked, dict) or not isinstance(asked.get("tool"), str) or not tools.seen(asked["tool"]):
            continue
        with contextlib.suppress(ValueError):  # what JSON cannot carry is refused by the server
            _write(directory, "saw", action.digest(asked["tool"], asked.get("input")), {"at": now})


def _saw(directory: Path, digest: str, now: float) -> bool:
    try:
        return abs(now - _read(directory, "saw", digest)["at"]) <= SAW_SECONDS
    except (OSError, ValueError, TypeError, KeyError):
        return False


def heard(event: dict, now: float, directory: Path) -> dict | None:
    """The client reports how its own question was answered. What the human answered to a question of the gate is kept for
    the decision that was asked last about this action, and for no later one, with the session and the call the client
    names; an ordinary question is none of the gate's business. An approval has to be the button itself under the gate's
    own question. A No is one in any words, also where the agent wrote words of its own before the gate's. Returns what the
    agent should know when an answer approves nothing though it is no plain No."""
    report = event.get("tool_response")
    questions = report.get("questions") if isinstance(report, dict) else None
    texts = [item.get("question") for item in questions if isinstance(item, dict)] if isinstance(questions, list) else []
    about = [text for text in texts if isinstance(text, str) and action.NAMED.search(text)]
    why = list(dict.fromkeys(filter(None, [_keep(text, report, event, now, directory) for text in about])))
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext":
                                   f"Gate for decisions about people: this answer approves nothing, because "
                                   f"{', and '.join(why)}."}} if why else None


def _keep(text: str, report: dict, event: dict, now: float, directory: Path) -> str | None:
    """Keep the human's answer to one question that names an action by its digest, and say why it approves nothing where
    the agent should know. A No under words of the agent's counts for every action they name."""
    answer, named = action.said(report, text), {*action.NAMED.findall(text)}
    about = [_mark(directory, name) for name in _marks(directory) if name[:64] in named]
    about = [mark for mark in about if mark is not None and mark["stands"]]
    exact = [mark for mark in about if mark["question"] == _hash(text)]
    session, call = event.get("session_id"), event.get("tool_use_id")
    passkey = _passkey(directory) != "none"
    if answer in (action.REJECT, "words") and about:
        last = {mark["name"][:64]: mark["name"] for mark in sorted(exact or about, key=lambda mark: mark["last"])}
        for name in last.values():
            _press(directory, name, {"answer": answer, "session": str(session), "call": str(call), "at": now})
        return None if answer == action.REJECT else (
            "only one of the two buttons counts, pressed with no words added. It is kept as a No until the human approves "
            "this action with " + ("their passkey" if passkey else "the button alone"))
    if not exact:
        return "the question is not the one decision_update returned"
    if answer == action.APPROVE and passkey:
        return "a passkey is enrolled here, so only the signature in the Decisions tab counts"
    if answer != action.APPROVE or not isinstance(session, str) or not isinstance(call, str):
        return "only one of the two buttons counts, pressed with no words added"
    name = max(exact, key=lambda mark: mark["last"])["name"]
    kept = _press(directory, name, {"answer": answer, "session": session, "call": call, "at": now})
    return None if kept else "a later answer to this question stands"


# --- the one place that decides --------------------------------------------------------------------------------------


def decide(event: dict, now: float, directory: Path) -> Verdict:
    """What the gate says about the call the client is about to make. ``event`` is the client's PreToolUse input."""
    tool, value = event.get("tool_name"), event.get("tool_input")
    if not isinstance(tool, str) or not isinstance(value, dict):
        return Verdict("unreadable", why="it names no tool with an input")
    with _in_time():
        state, why = guarded.rule(tool, value, event, directory, FOLDER) or ("quiet", "")
        written = Verdict(state, why=why)
        if not tools.seen(tool) or STATES[state].answer == "deny":
            return written
        said = _reaches(tool, value, event, directory, now)
        return said if state == "quiet" or STATES[said.state].answer == "deny" else written


def _reaches(tool: str, value: dict, event: dict, directory: Path, now: float) -> Verdict:
    """What the gate says about what a call may do to other people."""
    try:
        fields = _fields(value)
        digest = action.digest(tool, value)
    except action.Unreadable as error:
        return Verdict("unreadable", why=str(error))
    except RecursionError:
        return Verdict("unreadable", why="it is nested too deeply")
    except ValueError:  # JSON cannot carry it, so nobody could ask about it
        digest = None
    names = _marks(directory)
    mine = [name for name in names if digest and name.startswith(digest)]
    if mine:
        return _about_a_person(mine, tool, value, event, directory, now)
    if tools.own(tool, event):
        if tool.endswith("__decision_update"):
            _announce(directory, value, now)
        return Verdict("quiet")
    does = tools.kind(tool, value)
    beside = _beside(names, directory, tool, fields, does, now)
    if beside is not None:
        return beside
    alone = tools.new_page(tool, value, event) or tools.page_update(tool, value, event) and pages.users_alone(
        event, value["slug"], value["base_version"], now)
    if alone or does != "sends" and tool in tools.CHANGES_PAGE:
        # Neither the call nor the server names another reader. What the human refused stays refused, whichever tool saves it.
        asks = _anything_held(names, directory, now) or tool in tools.CHANGES_PAGE and pages.refused(event, value.get("slug"))
    else:
        asks = does == "sends"
    if not asks:
        return Verdict("quiet")
    return Verdict("permitted") if allowed.permitted(tool, event) else Verdict("unpermitted",
                                                                               why=action.summary(tool, value))


@contextlib.contextmanager
def _in_time():
    """A check that hangs or takes too long ends the process with a refusal."""
    def refuse():
        print("The gate for decisions about people refuses this call, because checking it took too long.", file=sys.stderr,
              flush=True)
        os._exit(2)
    timer = threading.Timer(CHECK_SECONDS, refuse)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()  # a thread that still runs while the interpreter ends can crash it


def _beside(names: list[str], directory: Path, tool: str, mine: dict, does: str, now: float) -> Verdict | None:
    """What the marked actions that are still to be held make of an unmarked call that is like one of them: it is refused
    beside one, and asked about when it only goes to the same place. None when there is no such action."""
    actions: dict[str, list[dict]] = {}
    for name in names:
        try:
            mark = _mark(directory, name)
        except (OSError, ValueError) as error:
            # Nobody can tell whether it is like the action that mark names.
            if does == "sends" or tool in tools.CHANGES_PAGE:
                return Verdict("broken", name[:12], f"the gate's own state cannot be read ({type(error).__name__})")
            continue
        if mark is not None and mark["stands"]:
            actions.setdefault(name[:64], []).append(mark)
    alike = [(sorted(marks, key=_asked), *found) for marks in actions.values()
             if (found := _likeness(marks[0], tool, mine, does)) is not None]
    logs: dict = {}  # each queue's log is read once, however many old questions name the same person
    for marks, state, why, message in sorted(alike, key=lambda item: (item[1] != "other", -item[0][-1]["at"])):
        key = _held(marks, message, directory, now, logs)
        if key is not None:
            return Verdict(state, key, why)
    return None


def _anything_held(names: list[str], directory: Path, now: float) -> bool:
    """Whether any marked action was asked about or refused within a day, whatever its tool. A page's file is named by
    its path, and nobody reads it here, so the text of a refused letter in it is like no marked action to ``_beside``."""
    actions: dict[str, list[dict]] = {}
    for name in names:
        try:
            mark = _mark(directory, name)
        except (OSError, ValueError):  # it could be read in ``_beside``, a moment ago
            return True
        if mark is not None and mark["stands"]:
            actions.setdefault(name[:64], []).append(mark)
    logs: dict = {}
    return any(_held(sorted(marks, key=_asked), False, directory, now, logs) is not None for marks in actions.values())


def _likeness(mark: dict, tool: str, mine: dict, does: str) -> tuple[str, str, bool] | None:
    """How an unmarked call is like a marked action: the state it puts the call in, why, and whether it carries the
    action's message, or is the very action in other case and spacing. ``other``: it carries the message or another text
    of the action, or it is the same call but for its texts and flags. ``similar``: it only goes to the same place. With
    another tool that is an address both calls name as whom they send to, one of them at most as a copy, or a name in
    prose. Of a call that reads or prepares a draft only the message counts, and the very action again."""
    theirs, same, nothing = mark["fields"], mark["tool"] == tool, ["", 0, "flag", []]
    pairs = {path: (mine.get(path, nothing), theirs.get(path, nothing)) for path in sorted({*mine, *theirs})}
    differs = {path: {one[2], two[2]} for path, (one, two) in pairs.items() if one[0] != two[0] and not (
        one[3] and one[3] == two[3])}
    values = {field[0] for field in mine.values()}
    shared = {path: field for path, field in sorted(theirs.items()) if field[1] and field[0] in values}
    message = any(field[1] == 3 for field in shared.values())
    again = same and not differs
    if does == "reads" and not (message or again):
        return None
    if message or any(field[1:3] == [2, "text"] for field in shared.values()) or (
            same and all("text" in holds or holds == {"flag"} for holds in differs.values())):
        return "other", ("another tool" if not same else f"it differs in {_quoted(differs)}" if differs
                         else "it differs in case, spacing or an empty field"), message or again
    # What stands in every call of one account is no likeness: its sender, and the copy that the sender of the marked
    # action gets. Whom the unmarked call names as its own sender says nothing, since that may be the very addressee.
    def places(fields: dict, *kinds: str) -> set[str]:
        return {place for field in fields.values() if field[2] in kinds for place in field[3]}

    sender = places({path: field for path, field in theirs.items() if not action.ANSWERED.intersection(
        action.words(path))}, "from")
    reached = places(mine, "to") | (places(mine, "copy") - sender)
    beside = {field[0] for field in mine.values() if field[2] not in ("from", "to", "copy")}

    def goes_there(path: str, field: list) -> bool:
        there = bool(reached.intersection(field[3]))
        if same:  # a short place, such as a channel's name, only in the same field
            return there and (field[1] > 0 or mine.get(path, nothing)[3] == field[3]) or (
                field[1] > 0 and field[0] in beside)
        if field[2] == "copy" and field[1] < 2:  # who only got a copy counts where the other call goes to them
            there = bool((places(mine, "to") - sender).intersection(field[3]))
        return (field[1] == 2 and (there or field[0] in beside)) or (there and field[1] > 0 and does == "sends")

    found = [path for path, field in sorted(theirs.items()) if field[2] in ("to", "copy") and goes_there(path, field)]
    return ("similar", _quoted(found), False) if found else None


def _quoted(paths) -> str:
    """Field names, which may be the agent's own words, for a sentence of the gate's: in quotes, short and few."""
    paths = list(paths)
    shown = ", ".join(f"'{action.cut(action.printable(path), LABEL_CHARS)}'" for path in paths[:3])
    return shown + (f" and {len(paths) - 3} more" if len(paths) > 3 else "")


def _held(marks: list[dict], message: bool, directory: Path, now: float, logs: dict) -> str | None:
    """The key of the decision for which an action still holds back a call like it, or None. An open question and the
    human's last answer hold what goes to the same place for a day, and the ``message`` itself for as long as it has not
    gone out and the question was not withdrawn. An answer without the human's signature is none, so its question counts
    as open. When that cannot be told, it is held."""
    try:
        found = [(mark, _standing(mark, _log(mark["root"], directory, logs), None, directory, now)) for mark in marks]
        answered = [item for item in found if item[1].at is not None]
        counts = [item for item in reversed(found) if item[1].at is None] + ([max(answered, key=_when)] if answered else [])
    except Exception:  # noqa: BLE001 - a queue that cannot be read frees nothing
        return marks[-1]["key"]
    return next((mark["key"] for mark, standing in counts if standing.state not in FREE
                 and (message or not (standing.old or standing.state in OVER))), None)


def _about_a_person(names: list[str], tool: str, value: dict, event: dict, directory: Path, now: float) -> Verdict:
    """Level 2: the decisions the marks of this action point to, held to the question written again from this call, and
    the approval taken for this one call. Whatever fails here refuses."""
    key = names[0][:12]
    try:
        logs, wanted, found = {}, {}, []
        for mark in sorted(filter(None, (_mark(directory, name) for name in names)), key=_asked):
            key, root = mark["key"], mark["root"]
            standing = _standing(mark, _log(root, directory, logs), event, directory, now)
            if standing.fields is not None:
                if root not in wanted:  # the files the call names are read once for each workspace
                    wanted[root] = _question(root, tool, value, event)
                if any(standing.fields[name] != item for name, item in wanted[root].items()):
                    standing = replace(standing, state="changed", why="", approval="")
            found.append((mark, standing))
        mark, standing = _word(found)
        if standing.approval and not _take(directory, standing.approval):  # another session was a moment earlier
            return Verdict("used", mark["key"])
        return Verdict(standing.state, mark["key"], standing.why)
    except (OSError, StateFileError) as error:
        return Verdict("broken", key, f"the gate's own state cannot be read ({type(error).__name__})")
    except Exception as error:  # noqa: BLE001 - a marked action never passes because the gate failed
        return Verdict("broken", key, f"the check failed ({getattr(error, 'code', None) or type(error).__name__})")


def _question(root: str, tool: str, value: dict, event: dict) -> dict:
    """What a question about this call says now, with every file it names as it is now, looked for from where the question
    was asked, the workspace's root, and from where the call is made."""
    here = event.get("cwd")
    asked = action.asked({"action": {"tool": tool, "input": value}, "context": "-"},
                         dict.fromkeys([root, *([here] if isinstance(here, str) and here else [])]))
    return {name: asked[name] for name in WORDED}


@dataclass(frozen=True)
class Standing:
    """Where a decision stands: its state, why, the approval to take when it is one, the question as asked, when the human
    answered, None while they have not, and whether the question, or the answer, is older than what holds other mail
    back."""

    state: str
    why: str = ""
    approval: str = ""
    fields: dict | None = None
    at: float | None = None
    old: bool = False


# The states that hold nothing back any more, and those in which a decision is over.
FREE = frozenset({"withdrawn", "missing", "used"})
OVER = FREE | {"expired", "changed"}


def _asked(mark: dict) -> float:
    return mark["at"]


def _when(item: tuple[dict, Standing]) -> tuple:
    """When the human answered, to the second as the log has it; of two answers in one second a No is the last."""
    return int(item[1].at), item[1].state in ("rejected", "corrected"), _asked(item[0])


def _word(found: list[tuple[dict, Standing]]) -> tuple[dict, Standing]:
    """Of the decisions about one action, in the order they were asked, the one that counts: one that cannot be checked,
    else the human's last answer, else the question asked last that is still open, else the last that is over."""
    broken = [item for item in found if item[1].state == "broken"]
    answered = [item for item in found if item[1].at is not None]
    last = max(answered, key=_when) if answered else None
    opened = [item for item in found if item[1].at is None and item[1].state not in OVER]
    if broken or not (last or opened):
        return (broken or found)[-1]
    return last if last and (last[1].state not in OVER or not opened) else opened[-1]


def _log(root: str, directory: Path, logs: dict):
    """One queue's log, read once and checked as the queue's own readers do; a Standing when the workspace is gone or the
    log does not verify, which is then where every decision in it stands."""
    if root not in logs:
        logs[root] = _fold(root, directory)
    return logs[root]


def _fold(root: str, directory: Path):
    from src.decisions import fold, heads
    from src.decisions.installed import open_queue
    if not os.path.isdir(root):
        return Standing("missing")
    queue = open_queue(root, directory)

    def read():
        return fold.fold(queue.read(), keep_events=True, trust=queue.trust)

    state, warning = read(), None
    for _ in range(HEAD_TRIES):
        warning = heads.HeadBook(directory).check(queue.trust.workspace, state, note=False,
                                                  directory=queue.trust.directory)
        if warning is None:
            break
        if warning["reason"] == heads.LOST:
            # Another session may have written since: a log read again that holds the remembered head has its end.
            state = read()
            warning = None if state.holds(warning) else warning
            break
    if not state.ok:
        return Standing("broken", f"the decision log fails its check at event {state.integrity['seq']}")
    if warning is not None:
        return Standing("broken", "the log's end was rewritten or cut" if warning["reason"] == heads.LOST
                        else "the daemon's memory of the log cannot be used")
    passkey = _passkey(directory)
    if passkey == "none" and state.signers:  # so no button takes the place of a passkey that is gone
        return Standing("broken", "the log holds signatures of a passkey, and none is enrolled now")
    if passkey == "gone":
        return Standing("broken", "a passkey was enrolled here, and its file is gone")
    return state


def _standing(mark: dict, state, event: dict | None, directory: Path, now: float) -> Standing:
    """Where the decision a mark points to stands: the human's last answer to the question the gate worded, from its
    queue's log (``_log``) or from the client. Nothing the agent can do to the queue takes a No away. Without ``event``
    nothing is asked of the client's record: only what the decision still holds back."""
    from src.decisions import validation as v
    from src.decisions.signers import SignerBook
    if not mark["stands"]:
        return Standing("missing")
    press = _read(directory, "pressed", mark["name"])
    no = None if press is None or press["answer"] == action.APPROVE else Standing(
        *(("rejected",) if press["answer"] == action.REJECT else ("corrected", WORDS)), at=press["at"],
        old=_aged(press["at"], now))
    if isinstance(state, Standing):
        return no or state
    decision = state.get(mark["key"])
    if decision is None:
        return no or Standing("missing")
    if state.needs_newer_reader or decision.id in state.newer:
        return Standing("broken", "the decision needs a newer version of Agents-Core")
    book = SignerBook(directory)
    passkey = book.enrolled()
    if passkey:
        book.signers()  # raises for a file that cannot be read, which then counts for nothing
    if press and press["answer"] == action.APPROVE:
        since = [entry for entry in decision.history if v.seconds(entry["at"]) >= int(press["at"])]
        stops = [v.seconds(entry["at"]) for entry in since if entry["kind"] == "comment"]
        if any(entry["kind"] == "reopen" for entry in since):  # they took the question up again: it waits for a new press
            press = None
        elif stops and not _taken(directory, _button_of(press)):
            no = Standing("corrected", "they wrote a comment after it", at=max(stops), old=_aged(max(stops), now))
    worded = _worded(mark, decision, directory)
    given = _answered(state, decision, press, worded, passkey, directory, now) if (
        decision.status == "answered" and worded != "replaced") else None
    if no and (given is None or given.at is None or int(given.at) <= int(no.at)):
        return no
    if given is None and (worded == "replaced" or decision.status == "withdrawn"):
        return Standing("withdrawn")
    if given is None and not passkey and worded == "ours":
        given = _button(press, decision, event, directory, now)
    return replace(given or Standing("waiting", WAITING_PASSKEY if passkey else WAITING_BUTTON,
                                     old=_aged(mark["at"], now)), fields=decision.fields)


def _aged(at: float, now: float) -> bool:
    return not -CLOCK_SECONDS <= now - at <= HOLD_SECONDS


def _worded(mark: dict, decision, directory: Path) -> str:
    """Whose words the question on record has: ``ours``, those of this mark; ``replaced``, those the gate gave a later
    question under the same key, about another action or a file that changed, which so took this one's place; or
    ``reworded``, the agent's own, to which no answer is an approval."""
    found = action.MARK.search(decision.fields["question"])
    name = found and _name(found[1], mark["root"], mark["key"], decision.fields)
    if name == mark["name"]:
        return "ours"
    later = _mark(directory, name) if name else None
    return "replaced" if later and later["stands"] else "reworded"


def _answered(state, decision, press: dict | None, worded: str, passkey: bool, directory: Path,
              now: float) -> Standing | None:
    """Where an answered decision stands; None when the answer is an approval that only a button can carry here. Every
    answer but a plain approval of the gate's own question is a kind of No, whoever wrote it down, and stays one. Only
    an approval can be used up or ended by an outcome, which the agent records."""
    from src.decisions import validation as v
    answer = decision.answer
    place = max(entry["seq"] for entry in decision.history if entry["kind"] == "answer")
    after = {entry["kind"]: v.seconds(entry["at"]) for entry in decision.history if entry["seq"] > place}
    at, human = v.seconds(answer["at"]), answer["by"] == "ui"
    given = Standing("rejected", at=at, old=_aged(at, now))
    option, words = answer["option"], answer["text"]
    if not human and option is None and words in LABELS:  # the button's label, written down as words from the chat
        option, words = LABELS[words], ""
    plain = (option, words) == (action.APPROVE, "")
    if option == action.REJECT and worded == "ours":
        return given
    if not plain:
        return replace(given, state="corrected", why="they wrote words of their own" if worded == "ours" else REWORDED)
    # Named after the challenge the passkey signed, which no rewriting of the log around it changes.
    approval = f"signature {next(event.challenge for event in state.events if event.seq == place)}"
    if worded == "ours" and press and _taken(directory, _button_of(press)):  # dated by the press: the agent records it
        return Standing("used", at=press["at"], old=_aged(press["at"], now))  # when it likes, also after a later No
    if worded == "ours" and _taken(directory, approval):
        return replace(given, state="used")
    if after.keys() - {"reveal", "publish", "outcome"}:
        stop = max(after[kind] for kind in after.keys() - {"reveal", "publish", "outcome"})
        return replace(given, state="corrected", why="they wrote a comment after it", at=stop, old=_aged(stop, now))
    if not human or (passkey and answer["signer_enrolled"] is not True):  # no answer of the human's, as far as this shows
        return Standing("unsigned", "it was given in the chat" if not human else "it carries no signature"
                        if answer["signer"] is None else "another key signed it",
                        old=_aged(at, now)) if passkey else None
    if worded != "ours":
        return replace(given, state="corrected", why=REWORDED)
    if not passkey:
        return None
    if "outcome" in after:
        return replace(given, state="used")
    if not -CLOCK_SECONDS <= now - at <= SIGNED_SECONDS:
        return replace(given, state="expired", why="a signature counts for 24 hours")
    return replace(given, state="signed", approval=approval)


def _button_of(press: dict) -> str:
    return f"button {press['session']} {press['call']}"


def _button(press: dict | None, decision, event: dict | None, directory: Path, now: float) -> Standing | None:
    """Where a decision stands on a machine without an enrolled passkey by the approving button the client reported for
    it, None when it reported none."""
    from src.decisions import validation as v
    if press is None or press["answer"] != action.APPROVE:
        return None
    text, approval = decision.fields["question"], _button_of(press)
    given = Standing("used", at=press["at"], old=_aged(press["at"], now))
    since = [entry["kind"] for entry in decision.history if v.seconds(entry["at"]) >= int(press["at"])]
    if _taken(directory, approval) or "outcome" in since:
        return given
    if "defer" in since:  # put off after the press, so it waits for a new one
        return None
    if event is not None:
        if press["session"] != event.get("session_id"):
            return replace(given, state="unproven", why="it was pressed in another session")
        at = _on_record(event.get("transcript_path"), press, text)
        if at is None:
            return replace(given, state="unproven", why="the client's own record of this session does not show it")
        given = replace(given, at=at)
    if not -CLOCK_SECONDS <= now - given.at <= PRESSED_SECONDS:
        return replace(given, state="expired", why="a button counts for an hour")
    return replace(given, state="pressed", approval=approval)


def _on_record(transcript: object, press: dict, text: str) -> float | None:
    """When the button was pressed, by the client's own transcript of the session: it shows this very question, asked as
    decision_update wrote it and without an answer of the model's, and this button as its only result. The hook's input
    can be written by whoever runs the hook, these rows only by the client or by a process with the user's own rights.
    None when they are not there."""
    if not isinstance(transcript, str):
        return None
    deadline = time.monotonic() + TRANSCRIPT_SECONDS
    while True:
        asked, answers = [], []
        for row in _rows(transcript, press["call"]):
            blocks = row["message"]["content"]
            asked += [block.get("name") == action.QUESTION_TOOL and block.get("input") == action.buttons(text)
                      for block in blocks if block.get("type") == "tool_use" and block.get("id") == press["call"]]
            # The report stands on the row and not on the block, so a row with a second result says nothing about this one.
            if [block.get("tool_use_id") for block in blocks if block.get("type") == "tool_result"] == [press["call"]]:
                same = action.pressed(row.get("toolUseResult"), text) == press["answer"]
                answers.append(pages.moment(row.get("timestamp")) if same else None)
        if asked and all(asked) and answers and None not in answers:
            return min(answers)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def _rows(transcript: str, call: str) -> list[dict]:
    """The rows of a transcript that name the tool call and hold a message of blocks; none while one is half written."""
    found = []
    try:
        with io.TextIOWrapper(allowed.open_plain(transcript), encoding="utf-8", errors="replace") as lines:
            for line in lines:
                row = json.loads(line) if call in line else None
                message = row.get("message") if isinstance(row, dict) else None
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list) and all(isinstance(block, dict) for block in content):
                    found.append(row)
    except (OSError, ValueError, RecursionError):
        return []
    return found


def answer(event: dict, now: float | None = None, directory: str | None = None) -> dict | None:
    """What the hook prints for one event of the client, or None for nothing. ``directory`` is the service's state
    directory as the hook's registration names it."""
    name, now = event.get("hook_event_name"), time.time() if now is None else now
    if name == "PreToolUse":
        return decide(event, now, hook_directory(directory)).output()
    if name == "PostToolUse" and event.get("tool_name") == action.QUESTION_TOOL:
        return heard(event, now, hook_directory(directory))
    return None

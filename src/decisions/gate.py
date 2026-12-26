"""The gate for decisions about people: whether an agent may do to others what it is about to do.

Claude Code runs ``scripts/human_gate.py`` before a tool call that may reach other people and after its own question to
the human. ``decide`` answers the first in one place, and ``STATES`` is the one table of what it can answer; ``heard``
keeps the button the client reports as pressed. docs/human-gate.md holds the design, the threats and the limits.

- Level 1, an ordinary send: the human's allow rule for the tool, or the client's own prompt, is the permission.
- Level 2, an action the agent marked as one about a person by asking about it (``update``, behind decision_update):
  refused until the human approved exactly this action, by the enrolled passkey's signature, or by a button where no
  passkey is enrolled. An approval lets one call through and is taken by making a file only one process can make.

The queue holds the questions and the signed answers. The gate's own state, in the service's private directory, holds
only pointers: ``asked/`` names for each action the queue and the key of its question, ``pressed/`` the reported buttons
and ``used/`` the approvals taken. A pointer proves nothing by itself: what it points to is read and checked again.

A failure after a mark is found is a refusal (``broken``). Any other failure leaves this module as an exception, and the
hook then fails: the registration has the client block a tool that sends and report the failure for the others.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import time

from src.daemon.state import StateFileError, atomic_private, private_dir, read_state_json, state_dir
from src.decisions import action
from src.runtime_paths import installation_root

FOLDER = "human-gate"
# How long an approval can be used: a signature a day, a button, which no key protects, an hour.
SIGNED_SECONDS = 24 * 3600
PRESSED_SECONDS = 3600
# A clock that ran backwards by more than this makes an approval's age unknown, and so no approval.
CLOCK_SECONDS = 300
# How long the gate's own state is kept: far longer than any approval lives.
KEEP_SECONDS = 90 * 24 * 3600
STATE_MAX_BYTES, STATE_DEPTH = 256 * 1024, 4
# The fields that hold what a message says, by the last word of their name; a longer value is a text in any field.
TEXTS = frozenset("text body message content subject title comment description note caption html markdown summary".split())
TEXT_FROM = 40
SETTINGS_MAX_BYTES = 8 * 1024 * 1024
# The client writes its transcript with a delay, so a missing row is looked for again for this long.
TRANSCRIPT_SECONDS = 2.0
# How often the daemon's memory of heads is asked for, whose lock another reader may hold for a moment.
HEAD_TRIES = 4

# --- the table ------------------------------------------------------------------------------------------------------

AGAIN = "Ask the human again, under a new key when this one was answered."


@dataclass(frozen=True)
class State:
    answer: str | None  # what the client is told: deny, allow or ask; None leaves the call to the client
    agent: str  # what the agent reads
    human: str  # what the human sees


STATES = {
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
    "corrected": State("deny", "The human did not simply approve '{key}': {why}. Read it with decision_view, change the "
                               "action and ask about the new one under a new key.",
                       "An action about a person waits: you added words to '{key}'."),
    "withdrawn": State("deny", "The question '{key}' was withdrawn. Ask the human again, under a new key.",
                       "An action about a person was refused: the question '{key}' was withdrawn."),
    "expired": State("deny", "The approval of '{key}' is too old: {why}. " + AGAIN,
                     "An action about a person waits: your approval of '{key}' is too old."),
    "used": State("deny", "The approval of '{key}' is used up: it let one action through, or its outcome is recorded. "
                          + AGAIN, "An action about a person waits: your approval of '{key}' was used up."),
    "changed": State("deny", "The question '{key}' is not this action any more: the question was revised, or a file it "
                             "names changed. Ask about the action as it is now, under a new key.",
                     "An action about a person waits: it changed after '{key}' was asked."),
    "other": State("deny", "This is not the action the human was asked about in '{key}': {why}. If it is about that person "
                           "too, ask about exactly this call with decision_update. If it is about something else, it "
                           "waits until '{key}' is over: decided and done, withdrawn when it is not wanted any more, or "
                           "closed with an outcome when it was answered.",
                   "An action was refused: it is not the one you were asked about in '{key}' ({why})."),
    "similar": State("ask", "", "This is not the action about a person that you were asked about in '{key}', but it has the "
                                "same {why}, and the agent did not mark it. If a person's life, health or reputation "
                                "depends on it, say No and ask for a signed decision."),
    "missing": State("deny", "The queue no longer holds '{key}'. Ask the human again.",
                     "An action about a person waits: the queue no longer holds '{key}'."),
    "broken": State("deny", "The gate cannot check '{key}': {why}. Nothing passes until that is mended; tell the human.",
                    "An action about a person was refused: '{key}' cannot be checked ({why})."),
    "signed": State("allow", "", "An action about a person was let through once, on your signature for '{key}'."),
    "pressed": State("allow", "", "An action about a person was let through once, on the button you pressed for '{key}'."),
    # Level 1: an ordinary send, and what is none.
    "unpermitted": State("ask", "", "The agent did not mark this as a decision about a person. If a person's life, health "
                                    "or reputation depends on it, say No and ask for a signed decision. An allow rule "
                                    "for this tool in Claude Code permits its ordinary sends for good."),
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
        state, words = STATES[self.state], {"key": self.key, "why": self.why}
        if not state.human:
            return None
        human = f"Agents-Core: {state.human.format(**words)}"
        if state.answer is None:
            return {"systemMessage": human}
        reason = f"Gate for decisions about people: {state.agent.format(**words)}" if state.agent else human
        said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": state.answer,
                                       "permissionDecisionReason": reason}}
        # The client shows the reason of an ask in the prompt itself, and a message beside the call for the others.
        return said if state.answer == "ask" else {**said, "systemMessage": human}


# --- which tools send -----------------------------------------------------------------------------------------------

# The client's own tools that publish or write for others, with the values of ``action`` that do; None: every call does.
BUILT_IN = {"Artifact": (None, "publish", "delete"), "ArtifactComments": ("reply", "resolve"),
            "ArtifactData": ("set", "update", "str_replace", "delete", "batch"), "CodeHost": None,
            "ShareOnboardingGuide": None}
# An MCP tool goes by the words of its name, and the first of these words says what it does.
READS = frozenset("get list search read find fetch query view show download export count describe lookup check status "
                  "preview guide".split())
SENDS = frozenset("send reply respond forward post publish share comment invite announce broadcast notify tweet "
                  "submit".split())
CHANGES = frozenset("create add insert append write update edit replace modify save upload import copy move rename "
                    "delete remove trash batch schedule".split())
# What others read when it is created or changed, and the servers on which everything is such a thing.
THINGS = frozenset("message mail email comment page event issue ticket discussion review document doc canvas "
                   "article".split())
SHARED = re.compile(r"drive|docs|sheets|slides|notion|confluence|sharepoint|onedrive|dropbox|canva|figma|miro|airtable|"
                    r"wordpress|webflow", re.IGNORECASE)
# Servers whose tools reach no other person: this project's own, and the client's own for its sessions.
OWN = r"(?:plugin_agents-core_)?Agents[-_](?:Core(?:[-_]Desktop)?|Readiness)__|ccd_"
_OWN = re.compile(f"mcp__(?:{OWN})")
_VERB = "|".join(f"(?:^|[^a-z]){word}(?![a-z])|{word.capitalize()}(?![a-z])" for word in sorted(SENDS | CHANGES))
# The two matchers of the hook's registration, regular expressions the client tests against a tool's name. The first
# holds every tool that may send; the second every other MCP tool, for the calls that carry a marked action elsewhere.
SENDING_MATCHER = f"^(?:{'|'.join(BUILT_IN)})$|^mcp__(?!{OWN}).*(?:{_VERB})"
OTHER_MATCHER = f"^mcp__(?!{OWN})(?!.*(?:{_VERB}))"


def _words(name: str) -> list[str]:
    return [word.lower() for word in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+", name)]


def kind(tool: str, value: dict) -> str:
    """What a call the hook sees does, as far as the tool's name says: it ``sends``, publishes or changes something for
    others, it only ``reads`` or prepares a draft, or its name says ``neither``."""
    if tool in BUILT_IN:
        return "sends" if BUILT_IN[tool] is None or value.get("action") in BUILT_IN[tool] else "reads"
    server, _, name = tool.removeprefix("mcp__").rpartition("__")
    words = _words(name)
    first = next((word for word in words if word in READS | SENDS | CHANGES), None)
    if first in READS or ("draft" in words and not SENDS.intersection(words)):
        return "reads"
    thing = any(word in THINGS or word.removesuffix("s") in THINGS for word in words)
    return "sends" if first and (SENDS.intersection(words) or thing or SHARED.search(server)) else "neither"


def seen(tool: str) -> bool:
    """Whether the hook looks at the tool at all: every other tool, a shell command first, is outside the gate."""
    return tool in BUILT_IN or (tool.startswith("mcp__") and not _OWN.match(tool))


# --- level 1 --------------------------------------------------------------------------------------------------------


def _permitted(tool: str, event: dict) -> bool:
    """Whether an ordinary send needs no question from the gate: a rule of the human covers the tool, or the client
    refuses by itself what nobody allowed. Everywhere else the client is made to ask, whatever its permission mode, and
    the prompt then carries the gate's words: a note beside a call is shown only after the human answered."""
    mode, entry = event.get("permission_mode"), os.environ.get("CLAUDE_CODE_ENTRYPOINT", "")
    if mode == "dontAsk" or (mode in ("default", "acceptEdits") and entry.startswith("sdk")):
        return True
    from src.client_paths import client_home
    places = [client_home("claude") / "settings.json"]
    start = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd")
    if isinstance(start, str) and os.path.isabs(start):
        places += [folder / ".claude" / "settings.local.json" for folder in _projects(Path(start))]
    return any(_covers(rule, tool) for place in places for rule in _allow_rules(place))


def _projects(start: Path) -> list[Path]:
    """Where the client keeps "don't ask again" for a project: its directory, its repository's root, and for a worktree
    the main checkout, where the client saves the approvals of every worktree."""
    found = [start]
    for folder in (start, *start.parents):
        marker = folder / ".git"
        if marker.is_dir():
            return [*found, folder]
        if marker.is_file():
            main = re.match(r"gitdir: (.+)[/\\]\.git[/\\]worktrees[/\\]", marker.read_text(encoding="utf-8",
                                                                                           errors="replace"))
            return [*found, folder, *([Path(main[1])] if main else [])]
    return found


def _allow_rules(path: Path) -> list:
    """The allow rules of one settings file; none when it is not there or cannot be read, so the client asks."""
    try:
        with open(path, "rb") as handle:
            value = json.loads(handle.read(SETTINGS_MAX_BYTES).decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return []
    permissions = value.get("permissions") if isinstance(value, dict) else None
    rules = permissions.get("allow") if isinstance(permissions, dict) else None
    return rules if isinstance(rules, list) else []


def _covers(rule: object, tool: str) -> bool:
    """Whether an allow rule covers the whole tool, by the client's own syntax: the tool's name, its MCP server, or a
    pattern after a server written out. A rule for some of a tool's calls, in parentheses, matches no MCP tool."""
    if not isinstance(rule, str):
        return False
    if rule == tool or (tool in BUILT_IN and rule == f"{tool}(*)"):
        return True
    server, separator, name = rule.removeprefix("mcp__").partition("__")
    if not rule.startswith("mcp__") or not server or "*" in server:
        return False
    if not separator:
        return tool.startswith(f"{rule}__") and "__" not in tool.removeprefix(f"{rule}__")
    return re.fullmatch(".*".join(re.escape(part) for part in rule.split("*")), tool, re.DOTALL) is not None


# --- the gate's own state --------------------------------------------------------------------------------------------


def state_directory() -> Path:
    """The service's private state directory, which the daemon, the tools and the hook's process share: the one
    AGENTS_SERVICE_DIR names, as in the daemon, else the one the installed daemon recorded, else the default."""
    if not os.environ.get("AGENTS_SERVICE_DIR"):
        marker = read_state_json(installation_root() / "data" / ".shared-service.json", None, limit=STATE_MAX_BYTES,
                                 depth=STATE_DEPTH)
        if isinstance(marker, dict) and isinstance(marker.get("directory"), str):
            return Path(marker["directory"])
    return state_dir()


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


def _taken(directory: Path, approval: str) -> bool:
    return os.path.lexists(directory / FOLDER / "used" / _hash(approval))


def _take(directory: Path, approval: str) -> bool:
    """Take an approval for one action: whoever makes the file named after it has it, and everyone after is too late."""
    try:
        os.close(os.open(_drawer(directory, "used") / _hash(approval), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    return True


def _tidy(directory: Path, now: float) -> None:
    """Drop what the gate no longer needs, so that a call never reads through years of questions."""
    for drawer in ("asked", "pressed", "used"):
        for entry in list(os.scandir(_drawer(directory, drawer))):
            with contextlib.suppress(FileNotFoundError):  # another session tidies too
                if now - entry.stat(follow_symlinks=False).st_mtime > KEEP_SECONDS:
                    os.unlink(entry.path)


def _fields(value: dict) -> dict[str, list]:
    """What tells one action from another, by field and as digests, never as words: the value in its plain form, whatever
    its case and spacing; how much it tells, 1 from six characters on and 2 for prose, twelve or more with a space; and
    what the field holds: a ``text``, a ``flag``, or a ``place``, which is everything else, the addressee first."""
    found = {}
    for path, leaf in action.leaves(value):
        if leaf in (None, "", {}, []):  # as good as left out
            continue
        plain = " ".join(str(leaf).casefold().split())
        name = next((word for word in reversed(_words(path)) if not word.isdigit()), "")
        text = name.removesuffix("s") in TEXTS or (" " in plain and len(plain) > TEXT_FROM)
        found[path] = [_hash(plain), (len(plain) >= 6) + (" " in plain and len(plain) >= 12),
                       "flag" if isinstance(leaf, bool) else "text" if text else "place"]
    return found


# --- asking ---------------------------------------------------------------------------------------------------------


def update(store, ops: object, *, memory=None, now: float | None = None) -> dict:
    """decision_update's write. An ask that names an ``action`` becomes the question about exactly that call and marks
    the call for the gate; the mark is written first, so the queue never holds a question about an action the gate does
    not know. Everything else goes to the store as it is."""
    named = [index for index, op in enumerate(ops) if isinstance(op, dict) and op.get("op") == "ask"
             and "action" in op] if isinstance(ops, list) else []
    if not named:
        return store.apply(ops, origin="agent", memory=memory)
    from src.decisions import validation as v
    from src.decisions.signers import SignerBook
    if len(named) > 1:
        raise v.refuse("invalid_request", "ask about one action at a time: each is a decision of its own")
    op, now = ops[named[0]], time.time() if now is None else now
    plain = action.asked(op, store.root)
    key, tool, value = v.key("key", op.get("key")), op["action"]["tool"], op["action"]["input"]
    directory = state_directory()
    _tidy(directory, now)
    _write(directory, "asked", action.digest(tool, value),
           {"key": key, "root": str(store.root), "tool": tool, "at": now, "question": _hash(plain["question"]),
            "fields": _fields(value)})
    result = store.apply([plain if index == named[0] else item for index, item in enumerate(ops)], origin="agent",
                         memory=memory)
    told = {"key": key, "sign": "passkey" if SignerBook(directory).enrolled() else "button", "held": seen(tool)}
    told["next"] = " ".join((
        WAITING_PASSKEY if told["sign"] == "passkey" else f"Pass ask_user_question to {action.QUESTION_TOOL} unchanged: only "
        "a pressed button counts. Record the answer with answer_from_chat.",
        "Then make exactly this call, once.",
        "The gate's hook in Claude Code holds it until then; without that hook, look at decision_view yourself before you make "
        "it." if told["held"] else "No hook sees this tool, so nothing holds the call: look at decision_view yourself before "
        "you make it."))
    if told["sign"] == "button":
        told["ask_user_question"] = action.buttons(plain["question"])
    return {**result, "action": told}


def heard(event: dict, now: float | None = None) -> dict | None:
    """The client reports how its own question was answered. A button pressed under a question of the gate is kept, for
    the session and the call the client names; an ordinary question is none of the gate's business. Returns what the
    agent should know when an answer does not count."""
    report = event.get("tool_response")
    questions = report.get("questions") if isinstance(report, dict) else None
    texts = [item.get("question") for item in questions if isinstance(item, dict)] if isinstance(questions, list) else []
    found = next(filter(None, (action.MARK.search(text) for text in texts if isinstance(text, str))), None)
    if found is None:
        return None
    from src.decisions.signers import SignerBook
    text, name, directory = found.string, found[1], state_directory()
    mark, answer = _read(directory, "asked", name), action.pressed(report, text)
    session, call = event.get("session_id"), event.get("tool_use_id")
    if mark is None or mark["question"] != _hash(text):
        why = "the question is not the one decision_update returned"
    elif SignerBook(directory).enrolled():
        why = "a passkey is enrolled here, so only the signature in the Decisions tab counts"
    elif answer is None or not isinstance(session, str) or not isinstance(call, str):
        why = "only one of the two buttons counts, pressed with no words added"
    else:
        _write(directory, "pressed", name, {"answer": answer, "session": session, "call": call,
                                            "at": time.time() if now is None else now})
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext":
                                   f"Gate for decisions about people: this answer approves nothing, because {why}."}}


# --- the one place that decides --------------------------------------------------------------------------------------


def decide(event: dict, now: float | None = None) -> Verdict:
    """What the gate says about the call the client is about to make. ``event`` is the client's PreToolUse input."""
    tool, value = event.get("tool_name"), event.get("tool_input")
    if not isinstance(tool, str) or not isinstance(value, dict):
        raise ValueError("the event names no tool call")
    if not seen(tool):
        return Verdict("quiet")
    now, directory = time.time() if now is None else now, state_directory()
    mark = _asked(directory, tool, value)
    if mark is not None:
        return _about_a_person(mark, tool, value, event, directory, now)
    does = kind(tool, value)
    beside = _beside(directory, tool, _fields(value), now) if does != "reads" else None
    if beside is not None:
        return beside
    if does != "sends":
        return Verdict("quiet")
    return Verdict("permitted" if _permitted(tool, event) else "unpermitted")


def _asked(directory: Path, tool: str, value: dict) -> dict | None:
    """The mark of exactly this action. One that is there and cannot be read still marks it."""
    try:
        name = action.digest(tool, value)
    except ValueError:  # JSON cannot carry it, so nobody could ask about it
        return None
    try:
        return _read(directory, "asked", name)
    except (OSError, ValueError) as error:
        return {"key": name[:12], "unreadable": f"the gate's own state cannot be read ({type(error).__name__})"}


def _beside(directory: Path, tool: str, mine: dict, now: float) -> Verdict | None:
    """What the marked actions that are still to be held make of an unmarked call that is like one of them: it is refused
    beside one, and asked about when it only shares a value with one. None when there is no such action."""
    try:
        names = [entry.name.removesuffix(".json") for entry in os.scandir(directory / FOLDER / "asked")
                 if entry.name.endswith(".json")]  # a file still being written has another ending
    except FileNotFoundError:
        return None
    marks = [mark for mark in (_read(directory, "asked", name) for name in names) if mark is not None]
    alike = [(mark, *found) for mark in marks if (found := _likeness(mark, tool, mine)) is not None]
    logs: dict = {}  # each queue's log is read once, however many old questions name the same person
    for mark, state, why in sorted(alike, key=lambda item: (item[1] != "other", -item[0]["at"])):
        if _live(mark, directory, now, logs):
            return Verdict(state, mark["key"], why)
    return None


def _likeness(mark: dict, tool: str, mine: dict) -> tuple[str, str] | None:
    """How an unmarked call is like a marked action, as the state it puts the call in and why. ``other``: it carries the
    action's text, in whatever call, or it is the same call but for its texts and flags. ``similar``: it only shares a
    value, such as the addressee, or a constant of the tool; with another tool only prose counts."""
    theirs, same, nothing = mark["fields"], mark["tool"] == tool, ["", 0, "flag"]
    pairs = {path: (mine.get(path, nothing), theirs.get(path, nothing)) for path in sorted({*mine, *theirs})}
    differs = {path: {one[2], two[2]} for path, (one, two) in pairs.items() if one[0] != two[0]}
    values = {field[0] for field in mine.values()}
    shared = [path for path, field in sorted(theirs.items()) if field[1] and field[0] in values]
    if (any(theirs[path][1:] == [2, "text"] for path in shared)
            or (same and all("text" in holds or "place" not in holds for holds in differs.values()))):
        return "other", ("another tool" if not same else f"it differs in {', '.join(differs)}" if differs
                         else "it differs in case, spacing or an empty field")[:200]
    shared = [path for path in shared if same or theirs[path][1] == 2]
    return ("similar", ", ".join(shared)[:200]) if shared else None


def _live(mark: dict, directory: Path, now: float, logs: dict) -> bool:
    """Whether the action a mark names is still to be held, and so one like it; when that cannot be told, it is."""
    try:
        if mark["root"] not in logs:
            logs[mark["root"]] = _log(mark["root"], directory)
        return _standing(mark, logs[mark["root"]], None, directory, now).live
    except Exception:  # noqa: BLE001 - a queue that cannot be read frees nothing
        return True


def _about_a_person(mark: dict, tool: str, value: dict, event: dict, directory: Path, now: float) -> Verdict:
    """Level 2: the decision the mark points to, held to the question written again from this call, and its approval
    taken for this one call. Whatever fails here refuses."""
    try:
        if "unreadable" in mark:
            return Verdict("broken", mark["key"], mark["unreadable"])
        found = _standing(mark, _log(mark["root"], directory), event, directory, now)
        if found.fields is not None:
            wanted = action.asked({"action": {"tool": tool, "input": value}, "context": "-"}, event.get("cwd") or "/")
            if any(found.fields[name] != wanted[name] for name in ("title", "question", "options", "recommended")):
                return Verdict("changed", mark["key"])
        if found.approval and not _take(directory, found.approval):  # another session was a moment earlier
            return Verdict("used", mark["key"])
        return Verdict(found.state, mark["key"], found.why)
    except Exception as error:  # noqa: BLE001 - a marked action never passes because the gate failed
        code = getattr(error, "code", None) or type(error).__name__
        return Verdict("broken", str(mark.get("key", "")), f"the check failed ({code})")


@dataclass(frozen=True)
class Standing:
    """Where a decision stands: its state, why, the approval to take when it is one, and the question as asked."""

    state: str
    why: str = ""
    approval: str = ""
    fields: dict | None = None
    old: bool = False  # answered longer ago than a signature lives

    @property
    def live(self) -> bool:
        """Whether an action like this one is still to be held: it is open, or was decided within a signature's life."""
        return self.state not in ("withdrawn", "expired", "used", "missing") and not self.old


def _log(root: str, directory: Path):
    """One queue's log, read and checked as the queue's own readers do; a Standing when the workspace is gone or the log
    does not verify, which is then where every decision in it stands."""
    from src.decisions import fold, heads
    from src.decisions.installed import open_queue
    from src.decisions.signers import SignerBook
    if not os.path.isdir(root):
        return Standing("missing")
    queue = open_queue(root, directory)

    def read():
        return fold.fold(queue.read(), keep_events=True, trust=queue.trust)

    state, warning = read(), None
    for _ in range(HEAD_TRIES):
        warning = heads.HeadBook(directory).check(queue.trust.workspace, state, note=False, reread=read,
                                                  directory=queue.trust.directory)
        if warning is None or warning["reason"] == heads.LOST:
            break
    if not state.ok:
        return Standing("broken", f"the decision log fails its check at event {state.integrity['seq']}")
    if warning is not None:
        return Standing("broken", "the log's end was rewritten or cut" if warning["reason"] == heads.LOST
                        else "the daemon's memory of the log cannot be used")
    if state.signers and not SignerBook(directory).enrolled():  # so no button takes the place of a passkey that is gone
        return Standing("broken", "the log holds signatures of a passkey, and none is enrolled now")
    return state


def _standing(mark: dict, state, event: dict | None, directory: Path, now: float) -> Standing:
    """Where the decision a mark points to stands in its queue's log (``_log``). Without ``event`` nothing is asked of the
    client's record: only whether the decision is still live."""
    from src.decisions.signers import SignerBook
    if isinstance(state, Standing):
        return state
    decision = state.get(mark["key"])
    if decision is None:
        return Standing("missing")
    if state.needs_newer_reader or decision.id in state.newer:
        return Standing("broken", "the decision needs a newer version of Agents-Core")
    if decision.status == "withdrawn":
        return Standing("withdrawn")
    book = SignerBook(directory)
    passkey = book.enrolled()
    if passkey:
        book.signers()  # raises for a file that cannot be read, which then counts for nothing
    found = _answered(state, decision, passkey, directory, now) if decision.status == "answered" else None
    if found is None and passkey:
        found = Standing("waiting", WAITING_PASSKEY)
    elif found is None:
        found = _button(decision.fields["question"], event, directory, now)
    return replace(found, fields=decision.fields)


def _answered(state, decision, passkey: bool, directory: Path, now: float) -> Standing | None:
    """Where an answered decision stands; None when the answer is an approval that only a button can carry here."""
    from src.decisions import validation as v
    answer = decision.answer
    place = max(entry["seq"] for entry in decision.history if entry["kind"] == "answer")
    after = [entry["kind"] for entry in decision.history if entry["seq"] > place]
    old = not -CLOCK_SECONDS <= now - v.seconds(answer["at"]) <= SIGNED_SECONDS
    # Named after the challenge the passkey signed, which no rewriting of the log around it changes.
    approval = f"signature {next(event.challenge for event in state.events if event.seq == place)}"
    if answer["option"] == action.REJECT:
        return Standing("rejected", old=old)
    if "outcome" in after or _taken(directory, approval):
        return Standing("used")
    if passkey and (answer["by"] != "ui" or answer["signer_enrolled"] is not True):
        return Standing("unsigned", "it was given in the chat" if answer["by"] != "ui" else
                        "it carries no signature" if answer["signer"] is None else "another key signed it", old=old)
    if (answer["option"], answer["text"]) != (action.APPROVE, ""):
        return Standing("corrected", "they wrote words of their own", old=old)
    if set(after) - {"reveal", "publish"}:
        return Standing("corrected", "they wrote a comment after it", old=old)
    if not passkey:
        return None
    return Standing("expired", "a signature counts for 24 hours") if old else Standing("signed", approval=approval)


def _button(text: str, event: dict | None, directory: Path, now: float) -> Standing:
    """Where the question ``text`` stands on a machine without an enrolled passkey: on the button the client reported."""
    found = action.MARK.search(text)
    press = _read(directory, "pressed", found[1]) if found else None
    if press is None:
        return Standing("waiting", WAITING_BUTTON)
    at, approval = press["at"], f"button {press['session']} {press['call']}"
    if press["answer"] != action.APPROVE:
        return Standing("rejected", old=now - at > SIGNED_SECONDS)
    if _taken(directory, approval):
        return Standing("used")
    if event is not None:
        if press["session"] != event.get("session_id"):
            return Standing("unproven", "it was pressed in another session")
        at = _on_record(event.get("transcript_path"), press, text)
        if at is None:
            return Standing("unproven", "the client's own record of this session does not show it")
    if not -CLOCK_SECONDS <= now - at <= PRESSED_SECONDS:
        return Standing("expired", "a button counts for an hour")
    return Standing("pressed", approval=approval)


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
                answers.append(_moment(row.get("timestamp")) if same else None)
        if asked and all(asked) and answers and None not in answers:
            return min(answers)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def _rows(transcript: str, call: str) -> list[dict]:
    """The rows of a transcript that name the tool call and hold a message of blocks; none while one is half written."""
    found = []
    try:
        with open(transcript, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                row = json.loads(line) if call in line else None
                message = row.get("message") if isinstance(row, dict) else None
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list) and all(isinstance(block, dict) for block in content):
                    found.append(row)
    except (OSError, ValueError, RecursionError):
        return []
    return found


def _moment(stamp: object) -> float | None:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def answer(event: dict, now: float | None = None) -> dict | None:
    """What the hook prints for one event of the client, or None for nothing."""
    name = event.get("hook_event_name")
    if name == "PreToolUse":
        return decide(event, now).output()
    if name == "PostToolUse" and event.get("tool_name") == action.QUESTION_TOOL:
        return heard(event, now)
    return None

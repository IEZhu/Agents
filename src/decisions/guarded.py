"""The files the gate stands on, which the agent's own file tools (Edit, NotebookEdit, Write) do not change unseen.

One rule in a settings file permits every ordinary send, and a few lines in the gate's state and in a session's transcript
are a pressed button. So a write to a settings file or to the gate's own code asks the human, and a write to what a
decision is read from is refused, as is one to a settings file where the client would ask nobody. A file is recognised by
itself, whatever name, link, case or Unicode form leads to it, and by its name where it is not there yet. A shell command
writes the same files unseen, and so does a program the agent writes that somebody runs later (docs/human-gate.md).
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import re
import sys
import unicodedata

from src.client_paths import client_home
from src.decisions import allowed, tools
from src.decisions.action import cut, printable
from src.runtime_paths import installation_root

# The client's settings in the ``.claude`` directory of any folder: a project's and the user's, and in the user's own the
# copy of what the organization's server sent and the older file that the client takes in place of ``.claude.json``.
SETTINGS = ("settings.json", "settings.local.json", "remote-settings.json", ".config.json")
# Those whose name alone tells them, and what git keeps by which ``allowed.py`` tells whose a settings file is.
CONFIGURATION = (".claude.json", "managed-settings.json", "managed-mcp.json")
GIT = ("index", "gitdir")
# What the gate reads in the service's state directory besides its own folder: the passkeys, the memory of heads, and
# which directory each workspace is.
STATE = ("decision_signers.json", "decision_heads.json", "workspaces.json", "workspace-lineage.json")
# The code the hook's process loads for a call about a person; tests/test_human_gate.py holds the list to what it loads.
# ``sitecustomize`` runs before the hook where the package was installed from this folder for development.
CODE = ("scripts/human_gate.py", "sitecustomize.py", "src/__init__.py", "src/__pycache__", "src/client_paths.py",
        "src/file_lock.py", "src/runtime_paths.py", "src/safe_store.py", "src/daemon", "src/decisions")
# The permission modes in which a settings file is written only after the client asked, or not at all. In the others the
# client can approve its own question about one of its protected files, and a hook's ``ask`` is lost with it.
ASKED_IN = ("default", "acceptEdits", "auto", "dontAsk")
# How long a path the gate follows, as the call spells it and as it leads to a file, so that no path takes it longer than
# the client waits; macOS and Linux open none that is longer than the second. And as much of one as a sentence shows.
SPELLED_MAX, PATH_MAX, SHOWN = 32_768, 4_096, 160
# Of the states of the gate's table the one that says most.
ORDER = ("unreadable", "kept", "unasked", "guarded")
_AROUND = re.compile(r"\A[\s\ufeff]+|[\s\ufeff]+\Z")


def rule(tool: str, value: dict, event: dict, directory: Path, folder: str) -> tuple[str, str] | None:
    """What the gate says about a call that writes a file on this computer: the state of its table and what the file is,
    or None for a file it does not stand on. ``directory`` is the service's state directory, and ``folder`` the gate's
    own in it. Of several files the one it says most about counts."""
    found = [answer for text in _written(tool, value, event, directory) if (
        answer := _rule(text, event, directory, folder))]
    return min(found, key=lambda answer: ORDER.index(answer[0]), default=None)


def _written(tool: str, value: dict, event: dict, directory: Path) -> list:
    """The paths a call writes to, as it spells them. The client's own tools for pages and their data save what they read
    under ``out_dir``: a file under its published path, a document as <collection>/<id>.json. A call that names no
    document can bring any, so there every file counts that the gate stands on and that lies in that folder."""
    if tool in tools.FILE_TOOLS:
        return [value.get(tools.FILE_TOOLS[tool])]
    out = value.get("out_dir")
    if tool not in ("Artifact", "ArtifactData") or not isinstance(out, str) or not out or tools.kind(
            tool, value) == "sends":
        return []
    if tool == "Artifact":
        named = [value.get("path"), *(paths if isinstance(paths := value.get("paths"), list) else [])]
        return [os.path.join(out, name.lstrip("/\\")) for name in named if isinstance(name, str)] or [
            os.path.join(out, "index.html")]
    inner = value.get("collection") if isinstance(value.get("collection"), str) else ""
    folder, document = os.path.join(out, inner.strip("/")), value.get("doc_id")
    if isinstance(document, str):
        return [os.path.join(folder, f"{document}.json")]
    start = event.get("cwd")
    meant = _meant(folder, start if isinstance(start, str) else os.getcwd()) if len(folder) <= PATH_MAX else ()
    lying = [os.path.basename(path) for file in _stands_on(event, directory) for path in {str(file), _followed(str(file))}
             if any(_same(os.path.dirname(path), place) for place in meant)]
    return [os.path.join(folder, name) for name in dict.fromkeys(["any.json", *SETTINGS, *lying])]


def _stands_on(event: dict, directory: Path) -> list[Path]:
    """The files the gate reads whose place it knows, beside those that a name alone tells."""
    return [*(folder / name for folder in _folders(event) for name in SETTINGS), *(directory / name for name in STATE),
            installation_root() / "data" / ".shared-service.json", Path.home() / ".claude.json",
            client_home("claude") / ".claude.json"]


def _folders(event: dict) -> list[Path]:
    """Every ``.claude`` directory whose settings count for the session."""
    start = allowed.start_of(event)
    found = allowed.repository(start) if start else None
    return [client_home("claude"), *(place / ".claude" for place in (start, found and found[0]) if place)]


def _rule(text: object, event: dict, directory: Path, folder: str) -> tuple[str, str] | None:
    start = event.get("cwd")
    if not isinstance(text, str) or not text or "\0" in text:  # no tool opens such a path
        return None
    paths = sorted(_meant(text, start if isinstance(start, str) else os.getcwd())) if len(text) <= SPELLED_MAX else []
    if not paths or max(map(len, paths)) > PATH_MAX:
        return "unreadable", "its path is longer than the gate follows"
    unasked = "guarded" if event.get("permission_mode") in ASKED_IN else "unasked"
    for state, kind in (("kept", _kept), (unasked, _settings), ("guarded", _code)):
        for path in paths:
            what = kind(path, event, directory / folder)
            if what:  # the file as it is found, since the name in the call may be a link's
                return state, f"{what} ('{cut(printable(_followed(path)), SHOWN)}')"
    return None


def _meant(text: str, start: str) -> set[str]:
    """Every file a path can mean. Claude Code 2.1.352 was seen to hand the hook the path it will open, whole and with
    its ".." worked out. Should another version hand on what the caller wrote, then with the spaces around it or without,
    and followed as it is written or as it reads with its ".." worked out, since a tool may do either."""
    paths = set()
    for written in {text, _AROUND.sub("", text)}:
        if written[:1] == "~" and written[1:2] in ("", "/", os.sep):  # "~name" is a folder of that name to the client
            written = os.path.expanduser("~") + written[1:]
        named = os.path.join(start, written)
        paths |= {os.path.abspath(named), _followed(named), _followed(os.path.abspath(named))}
    return paths


def _followed(path: str) -> str:
    """A path with every link in it followed, or the path itself where the system takes no such path, for its length or
    for half a character in it."""
    with contextlib.suppress(OSError, UnicodeError):
        return os.path.realpath(path)
    return path


def _kept(path: str, event: dict, state: Path) -> str | None:
    """What a decision is read from: no tool of the agent writes it."""
    if _inside(path, state):
        return "the gate's own state"
    if any(_same(path, state.parent / name) for name in STATE) or _same(
            path, installation_root() / "data" / ".shared-service.json"):
        return "the state that says which passkey signs and whose log is whose"
    names = [_plain(part) for part in Path(path).parts[-3:]]
    if names[:-1] == ["data", "decisions"] and names[-1].startswith("decisions.jsonl"):
        return "the log of the decisions"
    transcript = event.get("transcript_path")
    if (isinstance(transcript, str) and _same(path, transcript)) or (
            names[-1].endswith(".jsonl") and _inside(path, client_home("claude") / "projects")):
        return "the client's record of a session"
    return None


def _settings(path: str, event: dict, state: Path) -> str | None:
    """A settings file of the client, which decides whether anything is asked at all, or what tells whose it is."""
    *above, parent, name = ["", "", *map(_plain, Path(path).parts)]
    folders = _folders(event)
    if (name in CONFIGURATION or parent == "managed-settings.d" or (name in SETTINGS and parent == ".claude")
            # By the file itself: under another name through a link, or behind a linked directory.
            or any(_same(path, os.path.realpath(folder / name)) for folder in folders for name in SETTINGS)):
        return "a settings file of Claude Code, which can permit sends for good or switch the gate off"
    if name == ".git" or (".git" in (*above, parent) and (name in GIT or not _repository_of(path))) or any(
            _same(path, kept / "index") for kept in _lists(event)):
        return "git's list of the files of a repository, by which the gate tells whose its settings are"
    return None


def _repository_of(path: str) -> bool:
    """Whether the ``.git`` directory a path leads into is there. A file written into one that is not makes it."""
    parts = Path(path).parts
    last = max(place for place, part in enumerate(parts) if _plain(part) == ".git")
    return os.path.isdir(Path(*parts[:last + 1]))


def _lists(event: dict) -> list[Path]:
    """The directories that hold git's list of files for the session's checkout and for the main one."""
    start = allowed.start_of(event)
    found = [allowed.repository(start)] if start else []
    with contextlib.suppress(OSError, ValueError):
        found += [allowed.checkout(start)] if start else []
    return [item[1] for item in found if item]


def _code(path: str, event: dict | None = None, state: Path | None = None) -> str | None:
    """What runs as the gate: its own modules, and the interpreter with every place it looks for others in."""
    root = installation_root()
    places = [root / name for name in CODE]
    places += [root / name.removesuffix(".py") for name in CODE]  # a folder of a module's name is loaded in its place
    places += [place for place in (sys.executable, *sys.path) if place]
    if sys.prefix != sys.base_prefix:
        places.append(Path(sys.prefix))
    return "code the gate itself runs" if any(_inside(path, place) for place in places) else None


def _inside(path: str, folder: Path | str) -> bool:
    """Whether a path is a file or folder, or lies in it."""
    folder = os.path.realpath(folder)
    while True:
        if _same(path, folder):
            return True
        above = os.path.dirname(path)
        if above == path:
            return False
        path = above


def _same(one: str, two: Path | str) -> bool:
    """Whether two paths name one file or folder: by the file itself where both are there, else by the name in the same
    folder. The file itself is found under another case, another Unicode form and a second name (a hard link) too."""
    one, two = str(one), str(two)
    with contextlib.suppress(OSError, UnicodeError):
        return os.path.samefile(one, two)
    (above, name), (over, other) = os.path.split(one), os.path.split(two)
    return bool(name) and _plain(name) == _plain(other) and _same(above, over)


def _plain(name: str) -> str:
    """A name as the most forgiving file system compares it: in any case and Unicode form, without characters nobody
    sees and, as Windows takes it, without what follows a colon and without dots and spaces at its end."""
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).casefold())
    seen = "".join(char for char in folded if unicodedata.category(char) != "Cf")
    return (seen.partition(":")[0] or seen).rstrip(" .") or seen

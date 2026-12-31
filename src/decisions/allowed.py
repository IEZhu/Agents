"""What the human allowed for good: the client's allow rules that are this human's own.

They stand in the user's settings file and in the project's local settings file, where the client saves "don't ask again".
Both are read as the client's documentation says that it reads them (docs/human-gate.md, What the client documents). A
rule that came with a repository is nobody's permission here, whether or not the client applies it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import unicodedata

from src.client_paths import client_home
from src.decisions import tools

SETTINGS_MAX_BYTES = 8 * 1024 * 1024
INDEX_MAX_BYTES = 64 * 1024 * 1024
LINE_MAX_BYTES = 64 * 1024
LOCAL = (".claude", "settings.local.json")


def open_plain(path: Path | str):
    """A regular file, opened to be read as bytes, also through a link; OSError for anything else. A FIFO is refused at
    once instead of waited for."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    handle = os.fdopen(descriptor, "rb")
    if stat.S_ISREG(os.fstat(descriptor).st_mode):
        return handle
    handle.close()
    raise OSError("not a regular file")


def start_of(event: dict) -> Path | None:
    """The directory the session's project settings belong to."""
    start = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd")
    return Path(start) if isinstance(start, str) and os.path.isabs(start) else None


def repository(start: Path) -> tuple[Path, Path] | None:
    """The root of the repository ``start`` is in and the directory git keeps for it; for a worktree those of the main
    checkout, and only when that names the worktree too, so a ``.git`` file cannot name any directory it likes."""
    for folder in (start, *start.parents):
        marker = folder / ".git"
        if os.path.isdir(marker):
            return folder, marker
        if os.path.isfile(marker):
            try:
                kept = folder / _line(marker).removeprefix("gitdir: ")
                if kept.parent.name != "worktrees":  # a submodule, which is a repository of its own
                    return folder, kept
                main = kept.parent.parent
                known = main.name == ".git" and os.path.samefile(kept / _line(kept / "gitdir"), marker)
                return (main.parent, main) if known else None
            except (OSError, ValueError):
                return None
    return None


def checkout(folder: Path) -> tuple[Path, Path] | None:
    """The root of the checkout ``folder`` is in and the directory that holds its index: a worktree's own, and not those
    of the main checkout. None outside a repository; ValueError where a ``.git`` file names no directory, so nobody can
    tell what is tracked."""
    for above in (folder, *folder.parents):
        marker = above / ".git"
        if os.path.isdir(marker):
            return above, marker
        if os.path.isfile(marker):
            kept = above / _line(marker).removeprefix("gitdir: ")
            if not os.path.isdir(kept):
                raise ValueError("the checkout's list of files is not there")
            return above, kept
    return None


def _line(path: Path) -> str:
    """The one line of a file git keeps to name a directory, a relative one from where the file stands."""
    with open_plain(path) as handle:
        return handle.read(LINE_MAX_BYTES).decode("utf-8").strip()


def permitted(tool: str, event: dict) -> bool:
    """Whether a rule of the human covers every call of the tool."""
    server = event.get("mcp_server")
    name = server.get("name") if isinstance(server, dict) else None
    if any(_covers(rule, tool, name) for rule in _rules(client_home("claude") / "settings.json")):
        return True
    start = start_of(event)
    if start is None:
        return False
    found = repository(start)
    # Since 2.1.211 the client keeps the file at the root; it still reads one an earlier version left where it started.
    places = [start, *([found[0]] if found and _at_root(*found) else [])]
    return any(any(_covers(rule, tool, name) for rule in _rules(folder.joinpath(*LOCAL))) and _humans(folder)
               for folder in dict.fromkeys(places))


def _own(*paths: Path) -> bool:
    return os.name == "nt" or all(os.stat(path).st_uid == os.getuid() for path in paths)


def _at_root(root: Path, git: Path) -> bool:
    """Whether the client keeps a repository's local settings at its root, and not where the session started."""
    try:
        return os.name != "nt" and not os.path.samefile(root, Path.home()) and _own(root, git, root / LOCAL[0])
    except OSError:
        return False


def _humans(folder: Path) -> bool:
    """Whether a local settings file is this human's: in their own ``.claude`` directory, neither of them a link, and not
    brought by the repository, by the index of the very checkout it lies in. The folder counts as what it is and not as
    it was named: a repository can bring a link to a folder of its own, and its index knows no path through a link. For a
    file that is tracked the client waits until the folder is trusted."""
    try:
        folder = folder.resolve(strict=True)
        path = folder.joinpath(*LOCAL)
        if os.path.islink(path.parent) or os.path.islink(path) or not _own(path):
            return False
        found = checkout(folder)
        return found is None or not _tracked(found[1], path.relative_to(found[0]).as_posix())
    except (OSError, ValueError, RuntimeError):  # nobody can tell whether the repository brought it
        return False


def _tracked(git: Path, name: str) -> bool:
    """Whether the repository's index names the file. An index this does not read (its fourth version, which shortens the
    names, or one split into two files) may name it."""
    try:
        with open_plain(git / "index") as handle:
            raw = handle.read(INDEX_MAX_BYTES + 1)
    except FileNotFoundError:  # nothing was ever added
        return False
    if raw[:4] != b"DIRC" or raw[4:8] not in (b"\0\0\0\2", b"\0\0\0\3") or len(raw) > INDEX_MAX_BYTES or any(
            git.glob("sharedindex.*")):
        return True
    # A whole entry: the two bytes before a name, or before two bytes more in version 3, hold its length. So a file whose
    # path only ends like this one is another file.
    names = raw.lower()
    # Git may keep a name in the other form of Unicode than the file system, and some names change in both forms.
    for form in {name, unicodedata.normalize("NFC", name), unicodedata.normalize("NFD", name)}:
        wanted = form.encode().lower()
        at = names.find(wanted + b"\0")
        while at >= 0:
            if any(int.from_bytes(raw[at - back:at - back + 2], "big") & 0xFFF == min(len(wanted), 0xFFF)
                   for back in (2, 4)):
                return True
            at = names.find(wanted + b"\0", at + 1)
    return False


def _rules(path: Path) -> list:
    """The allow rules of one settings file; none when it is not there or cannot be read, so the client asks."""
    try:
        with open_plain(path) as handle:
            value = json.loads(handle.read(SETTINGS_MAX_BYTES).decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return []
    permissions = value.get("permissions") if isinstance(value, dict) else None
    rules = permissions.get("allow") if isinstance(permissions, dict) else None
    return rules if isinstance(rules, list) else []


def _covers(rule: object, tool: str, server: object = None) -> bool:
    """Whether an allow rule covers the whole tool, by the client's own syntax: the tool's name, its MCP server, or a
    pattern after a server written out. A rule for some of a tool's calls, in parentheses, matches no MCP tool. The
    client's name for the ``server`` tells where it ends in a tool's name that holds more than one ``__``. A rule for
    this project's whole server says nothing about a program connected through it: that one needs a rule of its own."""
    if not isinstance(rule, str):
        return False
    if rule == tool or (tool in tools.BUILT_IN and rule == f"{tool}(*)"):
        return True
    whole = tools.program(tool) or (
        "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", server) if isinstance(server, str) else "")
    if not whole or not tool.startswith(f"{whole}__"):  # a client that does not say it, or spells it another way
        whole = tool.rpartition("__")[0]
    if not whole.startswith("mcp__"):
        return False
    if rule == whole:  # the client takes this form for a server without "__" in its name or "_" at its end
        return "__" not in whole.removeprefix("mcp__") and not whole.endswith("_")
    head, star, _ = rule.partition("*")
    return bool(star) and head.startswith(f"{whole}__") and re.fullmatch(
        ".*".join(re.escape(part) for part in rule.split("*")), tool, re.DOTALL) is not None

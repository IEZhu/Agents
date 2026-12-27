#!/usr/bin/env python3
"""Install, refresh or remove the gate for decisions about people in Claude Code's user settings (docs/human-gate.md).

The hook runs from this installation, never from a copy, because the gate needs the decision queue's own code: run this
from the installation that serves the client. Four entries carry it. The first holds the tools that send, and with
``onFailure: block`` the client refuses the call when the hook cannot run or takes too long. The second holds the other
MCP tools and the third the tools that write a file, where a hook that cannot run is reported and holds nothing back. The
fourth hears which button was pressed. Everything else in the settings file stays byte for byte.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import install_session_readiness as helpers  # noqa: E402
from scripts.install_thread_status import refuse_symlinks  # noqa: E402
from src.client_paths import client_config_path, client_home  # noqa: E402
from src.daemon.state import read_json  # noqa: E402
from src.decisions import action, gate, tools  # noqa: E402
from src.json_edit import append_json, remove_handlers  # noqa: E402

CLIENTS = ("claude",)
SCRIPT = "scripts/human_gate.py"
# Far above the tenth of a second a check takes; past it the client counts the hook as failed.
TIMEOUT = 15
# Python ends with 2 for a script that is not there, which the client takes for a refusal: every call the hook sees would
# stop, reading and editing files too. These lines end with 1 instead, a failure, and each entry says what that stops.
LAUNCH = ("import os, runpy, sys; script = sys.argv[-1]; "
          "os.path.isfile(script) or sys.exit('The gate for decisions about people is not there: ' + script); "
          "runpy.run_path(script, run_name='__main__')")
BACKUP = ".backup.human-gate"
# Before this version the client does not know onFailure, so a gate that cannot run lets a send go on.
CLIENT_VERSION = (2, 1, 295)


def handler(**options) -> dict:
    """The interpreter and the script as an argument list, which the client starts without a shell on every system, with
    the directory in which the service keeps its state now. The script stands last: by it the gate is known again."""
    return {"type": "command", "command": sys.executable, "args": ["-I", "-c", LAUNCH, "--state",
                                                                   str(gate.state_directory()), str(ROOT / SCRIPT)],
            "timeout": TIMEOUT, **options}


def entries() -> dict[str, list[dict]]:
    return {"PreToolUse": [{"matcher": tools.SENDING_MATCHER, "hooks": [handler(onFailure="block")]},
                           {"matcher": tools.OTHER_MATCHER, "hooks": [handler()]},
                           {"matcher": tools.FILE_MATCHER, "hooks": [handler()]}],
            "PostToolUse": [{"matcher": action.QUESTION_TOOL, "hooks": [handler()]}]}


def owns(item: dict) -> bool:
    """A handler of the gate, whatever its other arguments, of this installation or of another: one that a removed
    installation left behind would block every send, and two would each ask about the same one."""
    arguments = item.get("args")
    return (item.get("type") == "command" and isinstance(arguments, list) and bool(arguments)
            and isinstance(arguments[-1], str) and arguments[-1].replace("\\", "/").endswith("/" + SCRIPT))


def configured(content: bytes, *, remove: bool = False) -> bytes:
    """The settings with the gate's entries at the end of their events, or without them; the same bytes when they already
    are so."""
    document = json.loads(content.decode("utf-8-sig"))
    hooks = document.get("hooks", {}) if isinstance(document, dict) else None
    if not isinstance(hooks, dict) or any(
            not isinstance(groups, list) or any(
                not isinstance(group, dict) or not isinstance(group.get("hooks", []), list)
                or any(not isinstance(item, dict) for item in group.get("hooks", [])) for group in groups)
            for groups in hooks.values()):
        raise ValueError("Expected a JSON object whose hooks are lists of groups of handlers")
    ours = {event: [group for group in groups if any(map(owns, group.get("hooks", [])))] for event, groups in hooks.items()}
    wanted = {} if remove else entries()
    if {event: groups for event, groups in ours.items() if groups} == wanted:
        return content
    content = remove_handlers(content, owns)
    for event, groups in wanted.items():
        content = append_json(content, ("hooks", event), groups)
    return content


def write(target: Path, original: bytes | None, content: bytes) -> Path | None:
    """Replace the settings, after a copy of what was there. The copy has a name of its own, so a later change leaves no
    second one. The last look at the file is as close to the replacement as it can be: the client writes it too."""
    backup = None if original is None else target.with_name(target.name + BACKUP)
    if backup is not None:
        refuse_symlinks(backup)
        helpers.atomic_write(backup, original)
        os.chmod(backup, 0o600)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        if original is not None:
            shutil.copymode(target, temporary)
        helpers.require_unchanged(target, original)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return backup


def install(client: str = "claude", *, dry_run: bool = False, remove: bool = False) -> dict:
    if client not in CLIENTS:
        raise ValueError("The gate has no hook for the client " + client)
    target = client_home(client) / "settings.json"
    refuse_symlinks(target)
    original = target.read_bytes() if target.exists() else None
    if original is None and remove:
        content = original
    else:
        content = configured(b"{}\n" if original is None else original, remove=remove)
    changed, backup = content != original, None
    if changed and not dry_run:
        backup = write(target, original, content)
    return {"client": client, "config": str(target), "script": str(ROOT / SCRIPT), "changed": changed,
            "removed": remove, "dry_run": dry_run, "backup": str(backup) if backup else None,
            "warnings": [] if remove else _warnings(content)}


# --- what the installation cannot mend by itself -------------------------------------------------------------------


def _warnings(content: bytes) -> list[str]:
    found = []
    for check in (lambda: _off(content), _older, _elsewhere):
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):  # a file of the client this cannot read
            found.append(check())
    return [text for text in found if text]


def _off(content: bytes) -> str | None:
    if json.loads(content.decode("utf-8-sig")).get("disableAllHooks") is not True:
        return None
    return "disableAllHooks is on in these settings, so no hook runs and the gate holds nothing"


def _older() -> str | None:
    """The client on the PATH is one that does not know ``onFailure``."""
    client = shutil.which("claude")
    if not client:
        return None
    try:
        said = subprocess.run([client, "--version"], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", said)
    if found is None or tuple(map(int, found.groups())) >= CLIENT_VERSION:
        return None
    return (f"Claude Code {found[0]} is older than {'.'.join(map(str, CLIENT_VERSION))}: there a gate that cannot run lets "
            "a send go on. Update Claude Code")


def _elsewhere() -> str | None:
    """Agents-Core is registered in the client, but never from this installation: the server that marks an action and the
    hook that looks for the mark may then keep their state apart."""
    document, state = read_json(client_config_path("claude"), {}), gate.state_directory()
    projects = document.get("projects")
    scopes = [document, *(projects.values() if isinstance(projects, dict) else ())]
    servers = [servers["Agents-Core"] for servers in (scope.get("mcpServers") for scope in scopes if isinstance(scope, dict))
               if isinstance(servers, dict) and isinstance(servers.get("Agents-Core"), dict)]

    def here(server: dict) -> bool:
        if isinstance(server.get("url"), str):  # the shared service, by its port
            return urlsplit(server["url"]).port == read_json(state / "service.json", {}).get("port")
        arguments = server.get("args")
        texts = [server.get("command"), *(arguments if isinstance(arguments, list) else [])]
        return any(isinstance(text, str) and os.path.isabs(text) and Path(os.path.realpath(text)).is_relative_to(
            os.path.realpath(root)) for text in texts for root in (ROOT, state))
    if not servers or any(map(here, servers)):
        return None
    return (f"Claude Code runs Agents-Core from another place than {ROOT}. This hook holds a question asked there only if "
            "both keep their state in one directory: run this installer from that installation instead")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report what would change and change nothing")
    parser.add_argument("--remove", action="store_true", help="take the gate out of the settings again")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(install(dry_run=args.dry_run, remove=args.remove), ensure_ascii=False))
    except (OSError, ValueError, TypeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

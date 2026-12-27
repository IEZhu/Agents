#!/usr/bin/env python3
"""Install, refresh or remove the gate for decisions about people in Claude Code's user settings (docs/human-gate.md).

The hook runs from this installation, never from a copy, because the gate needs the decision queue's own code: run this
from the installation that serves the client. Four entries carry it. The first holds the tools that send, and with
``onFailure: block`` the client refuses the call when the hook cannot run or takes too long. The second holds the other
MCP tools and the third the tools that write a file, where a hook that cannot run is reported and holds nothing back. The
fourth hears which button was pressed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import install_session_readiness as helpers  # noqa: E402
from scripts._helpers.backup_file import backup_file  # noqa: E402
from scripts.install_thread_status import refuse_symlinks  # noqa: E402
from src.client_paths import client_home  # noqa: E402
from src.decisions import action, gate, tools  # noqa: E402

CLIENTS = ("claude",)
SCRIPT = "scripts/human_gate.py"
# Far above the tenth of a second a check takes; past it the client counts the hook as failed.
TIMEOUT = 15
# Python ends with 2 for a script that is not there, which the client takes for a refusal: every call the hook sees would
# stop, reading and editing files too. These lines end with 1 instead, a failure, and each entry says what that stops.
LAUNCH = ("import os, runpy, sys; script = sys.argv[-1]; "
          "os.path.isfile(script) or sys.exit('The gate for decisions about people is not there: ' + script); "
          "runpy.run_path(script, run_name='__main__')")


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


def configure(document: dict, *, remove: bool = False) -> None:
    """Put the gate's entries at the end of their events, or take them out; every other handler stays as it is."""
    hooks = document.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Expected an object at hooks")
    for event, wanted in entries().items():
        groups = hooks.get(event, [])
        if not isinstance(groups, list) or any(
                not isinstance(group, dict) or not isinstance(group.get("hooks"), list)
                or any(not isinstance(item, dict) for item in group["hooks"]) for group in groups):
            raise ValueError(f"Expected hook groups at hooks.{event}")
        ours = [group for group in groups if any(map(owns, group["hooks"]))]
        if ours == ([] if remove else wanted):
            continue
        kept = []
        for group in groups:
            others = [item for item in group["hooks"] if not owns(item)]
            if group not in ours:
                kept.append(group)
            elif others:  # a group the user shares with another hook of their own
                kept.append({**group, "hooks": others})
        hooks[event] = kept if remove else [*kept, *wanted]
        if not hooks[event]:
            del hooks[event]
    if not hooks:
        del document["hooks"]


def install(client: str = "claude", *, dry_run: bool = False, remove: bool = False) -> dict:
    if client not in CLIENTS:
        raise ValueError("The gate has no hook for the client " + client)
    target = client_home(client) / "settings.json"
    refuse_symlinks(target)
    original = target.read_bytes() if target.exists() else None
    document = json.loads(original) if original is not None else {}
    if not isinstance(document, dict):
        raise ValueError(f"Expected a JSON object in {target}")
    before, backup = json.dumps(document), None
    configure(document, remove=remove)
    changed = json.dumps(document) != before
    if changed and not dry_run:
        backup = backup_file(target) if original is not None else None
        helpers.require_unchanged(target, original)  # right before the write: the client writes this file too
        helpers.atomic_write(target, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode())
    return {"client": client, "config": str(target), "script": str(ROOT / SCRIPT), "changed": changed,
            "removed": remove, "dry_run": dry_run, "backup": str(backup) if backup else None}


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

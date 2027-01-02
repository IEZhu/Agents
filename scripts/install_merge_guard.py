#!/usr/bin/env python3
"""Install the merge-protection guard (scripts/merge_protection_guard.py) for Claude, Codex and Cursor."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts._helpers.backup_file import backup_file  # noqa: E402
from scripts import install_session_readiness as helpers  # noqa: E402
from scripts import install_thread_status as thread_status  # noqa: E402

CLIENTS = ("claude", "codex", "cursor")
SCRIPT_NAME = "agents-core-merge-guard.py"
# Every tool that runs a shell command, and the merge tool of a GitHub MCP server.
MATCHER = "^(Bash|Monitor|PowerShell|mcp__terminal__run_in_terminal|mcp__.+__merge_pull_request)$"
CURSOR_EVENTS = ("beforeShellExecution", "beforeMCPExecution")


def client_paths(client: str) -> tuple[Path, Path]:
    target, script = thread_status.client_paths(client)
    return target, script.with_name(SCRIPT_NAME)


def configure(document: dict, client: str, script: Path) -> None:
    """Add our handler, or bring it up to date, and keep every other hook as it is."""
    hooks = document.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Expected an object at hooks")
    if client == "cursor":
        version = document.setdefault("version", 1)
        if type(version) is not int or version != 1:
            raise ValueError("Only Cursor hooks version 1 is supported")
        entry = {"command": helpers.command_for(script, "--client", client), "timeout": 5}
        events, owned = CURSOR_EVENTS, helpers.owns_handler
    else:
        entry = {"matcher": MATCHER,
                 "hooks": [{"type": "command", "command": helpers.command_for(script), "timeout": 5}]}
        events, owned = ("PreToolUse",), helpers.owns_group
    for event in events:
        items = hooks.setdefault(event, [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ValueError(f"Expected hook objects at hooks.{event}")
        helpers.upsert(items, entry, lambda item: owned(item, script))


def install(client: str, *, dry_run: bool = False) -> dict:
    target, script = client_paths(client)
    for path in (target, script):
        thread_status.refuse_symlinks(path)
    original = target.read_bytes() if target.exists() else None
    document = json.loads(original) if original is not None else {}
    if not isinstance(document, dict):
        raise ValueError(f"Expected a JSON object in {target}")
    configure(document, client, script)
    runtime = (ROOT / "scripts/merge_protection_guard.py").read_bytes()
    changes = {}
    if not script.exists() or script.read_bytes() != runtime:
        changes[script] = runtime
    if original is None or document != json.loads(original):
        changes[target] = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode()
    backups = {}
    if not dry_run:
        helpers.require_unchanged(target, original)
        # Back up every file first; the guard is in place before a client is told to run it.
        for path in changes:
            if path.exists():
                backups[str(path)] = str(backup_file(path))
        for path, content in changes.items():
            helpers.require_unchanged(target, original)
            helpers.atomic_write(path, content)
    return {"client": client, "config": str(target), "script": str(script), "changed": bool(changes),
            "dry_run": dry_run, "backups": backups}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=thread_status.parse_clients, default=CLIENTS,
                        help="all (default), or select claude,codex,cursor")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    failed = False
    for client in args.clients:
        try:
            print(json.dumps(install(client, dry_run=args.dry_run), ensure_ascii=False))
        except (OSError, ValueError, TypeError) as error:
            print(f"ERROR ({client}): {error}", file=sys.stderr)
            failed = True
    if "codex" in args.clients:
        print("Codex: start a fresh session, then review and trust the new hook in /hooks.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

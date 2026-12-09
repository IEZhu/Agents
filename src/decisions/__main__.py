"""Seed and read a workspace's decision queue from the command line.

    python -m src.decisions import <file.json> --workspace <absolute path>
    python -m src.decisions list --workspace <absolute path>

``import`` reads a JSON array of ask operations (``op`` may be left out), applies them all or none,
and prints how many decisions it created, revised and left unchanged. ``list`` prints the open
decisions, the deferred ones that are due included, one line each, in the order decision_view lists
them. Both write and read ``<workspace>/data/decisions/`` directly; no daemon is needed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

from src.decisions import fold
from src.decisions import validation as v
from src.decisions.store import DecisionStore
from src.safe_store import StoreError

# The largest file the import reads; an array of the import's 1,000 largest asks stays far below it.
IMPORT_MAX_BYTES = 64 * 1024 * 1024


def _workspace(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        raise argparse.ArgumentTypeError("the workspace is the absolute path of an existing directory")
    return path


def _ask_ops(items: object) -> list:
    """The array as ask operations: ``op`` defaults to ask, and nothing else is imported."""
    if not isinstance(items, list):
        raise StoreError("invalid_request", "the file holds a JSON array of ask operations")
    ops = []
    for index, item in enumerate(items):
        if isinstance(item, dict):
            name = item.get("op", "ask")
            if name in v.UI_OPS:
                raise StoreError("ui_only", f"ops[{index}]: {name} is the user's own action, taken in the "
                                            "Decisions tab of the web UI")
            if name != "ask":
                raise StoreError("invalid_request", f"ops[{index}]: the import takes ask operations only")
            item = {**item, "op": "ask"}
        ops.append(item)
    return ops


def import_file(path: Path, workspace: Path) -> dict:
    with path.open("rb") as handle:
        raw = handle.read(IMPORT_MAX_BYTES + 1)
    if len(raw) > IMPORT_MAX_BYTES:
        raise StoreError("invalid_request", f"the file is larger than {IMPORT_MAX_BYTES} bytes")
    try:
        items = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise StoreError("invalid_request", "the file is not JSON in UTF-8") from None
    result = DecisionStore(workspace).apply(_ask_ops(items), origin="agent", max_ops=v.IMPORT_MAX_OPS)
    tally = {"created": 0, "revised": 0, "unchanged": 0}
    for item in result["results"]:
        tally[item["change"]] += 1
    return tally


def list_lines(workspace: Path, now: float) -> list[str]:
    decisions = DecisionStore(workspace, cache=None).decisions().values()
    shown = fold.ordered([item for item in decisions if fold.listed(item, "open", now)])
    lines = []
    for decision in shown:
        fields = decision.fields
        line = f"{fields['priority']:<5} {decision.key} · {fields['title']}"
        if fields["group"]:
            line += f" [{fields['group']}]"
        if fields["blocks"]:
            line += f" · blocks {len(fields['blocks'])}"
        if fold.due(decision, now):
            line += " · due"
        lines.append(line)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.decisions", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    imported = commands.add_parser("import", help="apply a JSON array of ask operations, all or none")
    imported.add_argument("file", type=Path)
    imported.add_argument("--workspace", type=_workspace, required=True)
    listed = commands.add_parser("list", help="print the open decisions, one line each")
    listed.add_argument("--workspace", type=_workspace, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            tally = import_file(args.file, args.workspace)
            print(f"created {tally['created']}, revised {tally['revised']}, unchanged {tally['unchanged']}")
            return 0
        lines = list_lines(args.workspace, time.time())
        print("\n".join(lines) if lines else "no open decisions")
        return 0
    except StoreError as error:
        print(f"error: {error.code}: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"error: {error.strerror or error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

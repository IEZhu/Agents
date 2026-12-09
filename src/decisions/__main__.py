"""Seed, read, check and share a workspace's decision queue from the command line.

    python -m src.decisions import <file.json> --workspace <absolute path>
    python -m src.decisions list --workspace <absolute path>
    python -m src.decisions verify --workspace <absolute path> [--events]
    python -m src.decisions verify --shared <file> [--events]
    python -m src.decisions export --workspace <absolute path> --out <file>

``import`` reads a JSON array of ask operations (``op`` may be left out), applies them all or none,
and prints how many decisions it created, revised and left unchanged. ``list`` prints the open
decisions, the deferred ones that are due included, one line each, in the order decision_view lists
them. ``verify`` checks the hash chain, every body against its commitment and every signature with the
statement it signs, and prints what the log holds and each failure with its seq; it exits 1 on a
failure. ``export`` writes the shareable projection: every header, with the bodies of the open
decisions and of the spec and signer events only; ``verify --shared`` checks such a file alone. All
of them work on ``<workspace>/data/decisions/`` directly; no daemon is needed.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

from src.decisions import fold
from src.decisions import validation as v
from src.decisions.canonical import canonical
from src.decisions.store import DecisionStore, parse_lines
from src.safe_store import StoreError

# The largest file the import reads; an array of the import's 1,000 largest asks stays far below it.
IMPORT_MAX_BYTES = 64 * 1024 * 1024
# The largest export ``verify --shared`` reads: a log's cap and room for nothing else.
SHARED_MAX_BYTES = 16 * 1024 * 1024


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
            if name in v.UI_OPS and name not in v.AGENT_OPS:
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


# --- verify and export ------------------------------------------------------------------------------


def report(state: fold.Folded, *, shared: bool, events: bool) -> list[str]:
    """What a checked log holds, one line each, and its failure when it has one."""
    tally = {"signed": 0, "unsigned": 0, "chat": 0, "outcomes": 0, "signed_outcomes": 0, "agent_outcomes": 0,
             "reveals": 0, "closed": 0}
    listing = []
    for event in state.events:
        header, body = event.header, event.body
        signer = header["signature"]["key_id"] if header["signature"] else None
        if body is None:
            tally["closed"] += 1
        elif event.kind == "answer":
            tally["signed" if signer else "chat" if body.get("by") == "chat" else "unsigned"] += 1
        elif event.kind == "outcome":
            tally["outcomes"] += 1
            tally["signed_outcomes"] += bool(signer)
            tally["agent_outcomes"] += body.get("by") == "agent"
        elif event.kind == "reveal":
            tally["reveals"] += 1
        if events:
            uid = (header["uid"] or "-")[:12]
            listing.append((f"  {header['seq']:>6} {header['at']} {header['kind']:<8} {uid:<12} "
                            f"{header['visibility']:<6}" + (f" signed {signer}" if signer else "")).rstrip())
    head = state.head
    lines = [f"log: {head['seq']} events, head {head['seq']} {head['hash']}"]
    signers = ", ".join(f"{key} {signer['label']}" for key, signer in sorted(state.signers.items()))
    lines.append(f"signers: {len(state.signers)}" + (f" ({signers})" if signers else ""))
    lines.append(f"addenda: {', '.join(f'{key} {value}' for key, value in sorted(state.addenda.items())) or 'none'}")
    if shared:
        lines.append(f"events whose body is not shared (closed): {tally['closed']}")
    lines.append(f"answers: {tally['signed']} signed, {tally['unsigned']} unsigned from the web UI, "
                 f"{tally['chat']} from chat")
    lines.append(f"outcomes: {tally['outcomes']} ({tally['signed_outcomes']} signed, {tally['agent_outcomes']} "
                 "by agents)")
    lines.append(f"decisions opened: {tally['reveals']}")
    lines.append(f"unknown events: {len(state.unknown)}")
    if not shared:
        lines.append(f"writes not applied: {len(state.skipped)}")
    lines.extend(listing)
    if state.ok:
        lines.append("integrity: ok")
    else:
        failure = state.integrity
        lines.append(f"failure at seq {failure['seq']}: {failure['reason']}: {failure['error']}")
    return lines


def verify_workspace(workspace: Path, *, events: bool = False) -> tuple[bool, list[str]]:
    state = fold.fold(DecisionStore(workspace, cache=None).read(), keep_events=True)
    return state.ok, report(state, shared=False, events=events)


def verify_shared(path: Path, *, events: bool = False) -> tuple[bool, list[str]]:
    with path.open("rb") as handle:
        raw = handle.read(SHARED_MAX_BYTES + 1)
    if len(raw) > SHARED_MAX_BYTES:
        raise StoreError("invalid_request", f"the file is larger than {SHARED_MAX_BYTES} bytes")
    state = fold.fold(parse_lines(raw, tail_complete=True), shared=True, keep_events=True)
    return state.ok, report(state, shared=True, events=events)


def export(workspace: Path, out: Path) -> int:
    """Write the shareable projection to a new file; returns how many events it holds."""
    lines = DecisionStore(workspace, cache=None).export()
    data = b"".join(canonical(line) + b"\n" for line in lines)
    descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return len(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.decisions", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    imported = commands.add_parser("import", help="apply a JSON array of ask operations, all or none")
    imported.add_argument("file", type=Path)
    imported.add_argument("--workspace", type=_workspace, required=True)
    listed = commands.add_parser("list", help="print the open decisions, one line each")
    listed.add_argument("--workspace", type=_workspace, required=True)
    verified = commands.add_parser("verify", help="check the hash chain, the bodies and every signature")
    source = verified.add_mutually_exclusive_group(required=True)
    source.add_argument("--workspace", type=_workspace)
    source.add_argument("--shared", type=Path, help="an export written by the export command")
    verified.add_argument("--events", action="store_true", help="print every event, one line each")
    exported = commands.add_parser("export", help="write the shareable projection of the log to a new file")
    exported.add_argument("--workspace", type=_workspace, required=True)
    exported.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            tally = import_file(args.file, args.workspace)
            print(f"created {tally['created']}, revised {tally['revised']}, unchanged {tally['unchanged']}")
            return 0
        if args.command == "verify":
            if args.workspace is not None:
                ok, lines = verify_workspace(args.workspace, events=args.events)
            else:
                ok, lines = verify_shared(args.shared, events=args.events)
            print("\n".join(lines))
            return 0 if ok else 1
        if args.command == "export":
            count = export(args.workspace, args.out)
            print(f"exported {count} events")
            return 0
        lines = list_lines(args.workspace, time.time())
        print("\n".join(lines) if lines else "no open decisions")
        return 0
    except StoreError as error:
        print(f"error: {error.code}: {error}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("error: the output file exists; name a new one", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"error: {error.strerror or error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Seed, read, check and share a workspace's decision queue from the command line.

    python -m src.decisions import <file.json> --workspace <absolute path>
    python -m src.decisions list --workspace <absolute path>
    python -m src.decisions verify --workspace <absolute path> [--events] [--signer <key>] [--origin <origin>]
                                   [--workspace-id <registry id>]
    python -m src.decisions verify --shared <file> [--events] [--signer <key>] [--origin <origin>]
    python -m src.decisions export --workspace <absolute path> --out <file> [--signer <key>] [--origin <origin>]

``import`` reads a JSON array of ask operations (``op`` may be left out), applies them all or none,
and prints how many decisions it created, revised and left unchanged. ``list`` prints the open
decisions, the deferred ones that are due included, one line each, in the order decision_view lists
them. ``verify`` checks the hash chain, every body against its commitment, every signature with the
origin it was made at and the statement it signs, and what each signed body records against it; it
prints what the log holds, which signer is the enrolled passkey, every opening with its signer, the
writes that did not apply and why, and each failure with its seq, and it exits 1 on a failure.
``export`` writes the shareable projection: every header, with the bodies of the log's own events and
of what the owner opened or published only; ``verify --shared`` checks such a file alone and names an
event it marks shareable that comes without its body.

The enrolled passkey is the one in this installation's signer file, or the one ``--signer`` names (a
key id, or a file holding its SubjectPublicKeyInfo DER or that DER in base64url), with the origins
``--origin`` names or else those the log recorded for it. Everything verify prints from the log is
escaped, so a value in the log cannot rewrite what the terminal shows. All of them work on
``<workspace>/data/decisions/`` directly; no daemon is needed.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import unicodedata

from src.decisions import fold
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import canonical
from src.decisions.chain import KEY_ID
from src.decisions.signers import SignerBook
from src.decisions.store import DecisionStore, parse_lines
from src.decisions.trust import ANY_ORIGIN, Trust
from src.safe_store import StoreError

# The largest file the import reads; an array of the import's 1,000 largest asks stays far below it.
IMPORT_MAX_BYTES = 64 * 1024 * 1024
# The largest export ``verify --shared`` reads: a log's cap and room for nothing else.
SHARED_MAX_BYTES = 16 * 1024 * 1024
# The largest file --signer reads: a public key, DER or base64url.
SIGNER_FILE_MAX = 4_096


def _workspace(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        raise argparse.ArgumentTypeError("the workspace is the absolute path of an existing directory")
    return path


def _origin(value: str) -> str:
    if not webauthn.LOCAL_ORIGIN.fullmatch(value):
        raise argparse.ArgumentTypeError("an origin is http://localhost or http://localhost:<port>")
    return value


def printable(text: object) -> str:
    """Text as verify prints it: every control, format and line separator character escaped, so a
    value from the log can neither move the terminal's cursor nor rewrite a line."""
    out = []
    for char in str(text):
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp"):
            code = ord(char)
            out.append(f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}")
        else:
            out.append(char)
    return "".join(out)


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


# --- the enrolled passkey ---------------------------------------------------------------------------


def installation_signers() -> SignerBook:
    """This installation's signer file, in the service's private state directory."""
    from src.daemon.state import state_dir
    return SignerBook(state_dir())


def signer_key(value: str) -> str:
    """A key id from --signer: the id itself, or a file holding the SPKI DER or that DER in base64url."""
    if KEY_ID.fullmatch(value):
        return value
    path = Path(value)
    with path.open("rb") as handle:
        raw = handle.read(SIGNER_FILE_MAX + 1)
    if len(raw) > SIGNER_FILE_MAX:
        raise StoreError("invalid_request", "the signer file is larger than a public key")
    for spki in (raw, raw.strip()):
        try:
            webauthn.load_public_key(spki)
            return webauthn.key_id(spki)
        except webauthn.WebAuthnError:
            pass
    try:
        spki = webauthn.b64url_decode(raw.strip().decode("ascii"), webauthn.PUBLIC_KEY_MAX)
        webauthn.load_public_key(spki)
    except (UnicodeDecodeError, webauthn.WebAuthnError):
        raise StoreError("invalid_request", "--signer is a key id of 16 hexadecimal characters or a file with a "
                                            "P-256 SubjectPublicKeyInfo DER, raw or in base64url") from None
    return webauthn.key_id(spki)


def trust_of(args: argparse.Namespace, *, exporting: bool) -> tuple[Trust, str]:
    """What the reader trusts beyond the log, and a sentence that says where it comes from. Without
    --signer, the installation's signer file; without one, verify checks the log alone while export
    takes no signed opening as the owner's."""
    origins = tuple(args.origin or ())
    workspace = getattr(args, "workspace_id", None)
    if args.signer:
        key = signer_key(args.signer)
        given = origins or (ANY_ORIGIN,)
        source = "from --signer" + (", origins from --origin" if origins else ", at any origin the log recorded")
        return Trust.of({key: given}, workspace), source
    book = installation_signers()
    if book.enrolled():
        try:
            records = {record["key_id"]: list(origins) or [entry["origin"] for entry in record["origins"]]
                       for record in book.signers()}
        except StoreError:
            return Trust.of({}, workspace), "this installation's signer file cannot be read, so no signer counts"
        return Trust.of(records, workspace), "from this installation's signer file"
    if exporting:
        return Trust.of({}, workspace), "none: no passkey is enrolled in this installation"
    return Trust.of(None, workspace), "not given: pass --signer to check which signer is the owner's"


# --- verify and export ------------------------------------------------------------------------------


def _signed_by(state: fold.Folded, event) -> str:
    """Who signed an event, as verify prints it."""
    if event.signer is None:
        return "unsigned"
    enrolled = state.trust.signed_by_enrolled(event.signer, event.origin)
    word = {True: "the enrolled passkey", False: "another key", None: "not checked against an enrolled passkey"}
    return f"signed by {event.signer} ({word[enrolled]}) at {event.origin}"


def report(state: fold.Folded, *, shared: bool, events: bool, source: str = "") -> list[str]:
    """What a checked log holds, one line each, and its failure when it has one."""
    tally = {"signed": 0, "enrolled": 0, "unsigned": 0, "chat": 0, "outcomes": 0, "signed_outcomes": 0,
             "agent_outcomes": 0, "publishes": 0, "comments": 0, "closed": 0}
    openings, listing = [], []
    withheld = {item["seq"] for item in state.withheld}
    for event in state.events:
        header, body = event.header, event.body
        applied = event.seq not in state.not_applied and (shared or event.seq in state.applied)
        signed = event.signer is not None
        enrolled = state.trust.signed_by_enrolled(event.signer, event.origin) is True
        if body is None:
            tally["closed"] += event.seq not in withheld
        elif not applied:
            pass  # a write that did not apply is listed below, never counted as an answer
        elif event.kind == "answer":
            tally["signed" if signed else "chat" if body.get("by") == "chat" else "unsigned"] += 1
            tally["enrolled"] += enrolled
        elif event.kind == "outcome":
            tally["outcomes"] += 1
            tally["signed_outcomes"] += signed
            tally["agent_outcomes"] += body.get("by") == "agent"
        elif event.kind == "reveal":
            openings.append(f"  opened {(header['uid'] or '-')[:12]} at seq {event.seq}, {_signed_by(state, event)}")
        elif event.kind == "publish":
            tally["publishes"] += 1
        elif event.kind == "comment":
            tally["comments"] += 1
        if events:
            uid = (header["uid"] or "-")[:12]
            line = f"  {header['seq']:>6} {header['at']} {header['kind']:<8} {uid:<12} {header['visibility']:<6}"
            if signed:
                line += f" {_signed_by(state, event)}"
            if event.seq in state.not_applied:
                line += f" not applied: {state.not_applied[event.seq]}"
            elif event.seq in withheld:
                line += " withheld"
            listing.append(line.rstrip())
    head = state.head
    lines = [f"log: {head['seq']} events, head {head['seq']} {head['hash']}", f"signers: {len(state.signers)}"]
    for key, signer in sorted(state.signers.items(), key=lambda pair: pair[1]["seq"]):
        spki = webauthn.b64url_decode(signer["public_key"], webauthn.PUBLIC_KEY_MAX)
        mark = {True: ", the enrolled passkey", False: "", None: ""}[
            None if not state.trust.knows_enrolled else state.trust.origins(key) is not None]
        lines.append(f"  signer {key} {signer['label']}, fingerprint {webauthn.fingerprint(spki)}, origins "
                     f"{', '.join(signer['origins'])}{mark}")
    if state.trust.knows_enrolled:
        named = ", ".join(f"{key} at {', '.join(origins)}" for key, origins in state.trust.enrolled) or "none"
        lines.append(f"enrolled passkey: {named} ({source})" if source else f"enrolled passkey: {named}")
    else:
        lines.append(f"enrolled passkey: {source or 'not given'}")
    if state.trust.workspace is not None:
        lines.append(f"workspace: {state.trust.workspace} (every statement must name it)")
    lines.append(f"addenda: {', '.join(f'{key} {value}' for key, value in sorted(state.addenda.items())) or 'none'}")
    if shared:
        lines.append(f"events whose body is not shared (closed): {tally['closed']}")
        lines.append(f"events the export marks shareable that come without their body (withheld): {len(withheld)}"
                     + (f" (seq {', '.join(str(seq) for seq in sorted(withheld))})" if withheld else ""))
    checked = (f"{tally['enrolled']} by the enrolled passkey" if state.trust.knows_enrolled
               else "not checked against an enrolled passkey")
    lines.append(f"answers: {tally['signed']} signed ({checked}), {tally['unsigned']} unsigned from the web UI, "
                 f"{tally['chat']} from chat")
    lines.append(f"outcomes: {tally['outcomes']} ({tally['signed_outcomes']} signed, {tally['agent_outcomes']} "
                 "by agents)")
    lines.append(f"openings: {len(openings)}")
    lines.extend(openings)
    lines.append(f"publishes: {tally['publishes']}, comments: {tally['comments']}")
    lines.append(f"unknown events: {len(state.unknown)}")
    newer = ", ".join(f"seq {item['seq']} ({item['kind']}, uses {' '.join(item['uses'])})" for item in state.newer_events)
    lines.append(f"needs a newer reader: {newer or 'none'}")
    lines.append(f"writes not applied: {len(state.skipped)}")
    lines.extend(f"  seq {item['seq']}: {item['reason']} ({item['events']} event{'s' if item['events'] != 1 else ''})"
                 for item in state.skipped)
    lines.extend(listing)
    if state.ok:
        lines.append("integrity: ok")
    else:
        failure = state.integrity
        lines.append(f"failure at seq {failure['seq']}: {failure['reason']}: {failure['error']}")
    return [printable(line) for line in lines]


def verify_workspace(workspace: Path, *, events: bool = False, trust: Trust | None = None,
                     source: str = "") -> tuple[bool, list[str]]:
    state = fold.fold(DecisionStore(workspace, cache=None).read(), keep_events=True, trust=trust or Trust())
    return state.ok, report(state, shared=False, events=events, source=source)


def verify_shared(path: Path, *, events: bool = False, trust: Trust | None = None,
                  source: str = "") -> tuple[bool, list[str]]:
    with path.open("rb") as handle:
        raw = handle.read(SHARED_MAX_BYTES + 1)
    if len(raw) > SHARED_MAX_BYTES:
        raise StoreError("invalid_request", f"the file is larger than {SHARED_MAX_BYTES} bytes")
    state = fold.fold(parse_lines(raw, tail_complete=True), shared=True, keep_events=True, trust=trust or Trust())
    return state.ok, report(state, shared=True, events=events, source=source)


def export(workspace: Path, out: Path, trust: Trust | None = None) -> int:
    """Write the shareable projection to a new file; returns how many events it holds."""
    lines = DecisionStore(workspace, cache=None, trust=trust or Trust.of({})).export()
    data = b"".join(canonical(line) + b"\n" for line in lines)
    descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return len(lines)


def _trust_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--signer", help="the owner's passkey: its key id, or a file with its public key")
    parser.add_argument("--origin", type=_origin, action="append",
                        help="an origin the owner's passkey signs at (repeat for more)")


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
    verified.add_argument("--workspace-id", help="the workspace's registry id, which every statement names")
    _trust_options(verified)
    exported = commands.add_parser("export", help="write the shareable projection of the log to a new file")
    exported.add_argument("--workspace", type=_workspace, required=True)
    exported.add_argument("--out", type=Path, required=True)
    _trust_options(exported)
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            tally = import_file(args.file, args.workspace)
            print(f"created {tally['created']}, revised {tally['revised']}, unchanged {tally['unchanged']}")
            return 0
        if args.command == "verify":
            trust, said = trust_of(args, exporting=False)
            if args.workspace is not None:
                ok, lines = verify_workspace(args.workspace, events=args.events, trust=trust, source=said)
            else:
                ok, lines = verify_shared(args.shared, events=args.events, trust=trust, source=said)
            print("\n".join(lines))
            return 0 if ok else 1
        if args.command == "export":
            trust, _ = trust_of(args, exporting=True)
            count = export(args.workspace, args.out, trust)
            print(f"exported {count} events")
            return 0
        lines = list_lines(args.workspace, time.time())
        print("\n".join(printable(line) for line in lines) if lines else "no open decisions")
        return 0
    except StoreError as error:
        print(printable(f"error: {error.code}: {error}"), file=sys.stderr)
        return 1
    except FileExistsError:
        print("error: the output file exists; name a new one", file=sys.stderr)
        return 1
    except OSError as error:
        print(printable(f"error: {error.strerror or error}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Seed, read, check and share a workspace's decision queue from the command line.

    python -m src.decisions import <file.json> --workspace <absolute path>
    python -m src.decisions list --workspace <absolute path>
    python -m src.decisions verify --workspace <absolute path> [--events] [--signer <key>] [--label <label>]
                                   [--origin <origin>] [--workspace-id <registry id>]
    python -m src.decisions verify --shared <file> [--events] [--signer <key>] [--label <label>] [--origin <origin>]
                                   [--workspace-id <registry id>] [--accept-unshown <seq,...>]
    python -m src.decisions export --workspace <absolute path> --out <file> [--signer <key>] [--label <label>]
                                   [--origin <origin>] [--workspace-id <registry id>]
                                   [--include-unvouched <seq:hash,...>] [--accept-unshown <seq,...>]
                                   [--despite-head-warning] [--no-workspace-id]

``import`` reads a JSON array of ask operations (``op`` may be left out), applies them all or none,
and prints how many decisions it created, revised and left unchanged; it reads its file as ``verify
--shared`` does, never through a link and never waiting, and in a workspace this installation's registry
knows it reads the log as decision_update does and its write holds the daemon's memory of heads as
decision_update's does and notes there the head it will produce before its append. ``list`` prints the open
decisions, the deferred ones that are due included, one line each, in the order decision_view lists
them, and exits 1 naming the failing event when the log fails its check. ``verify`` checks the hash chain, every body against its commitment, every signature with the
origin it was made at and the statement it signs, and what each signed body records against it; it
prints what the log holds, which signer is the enrolled passkey, every opening with its signer, the
writes that did not apply and why, what an export would share that the owner did not open, and each
failure with its seq, and it exits 1 on a failure. ``export`` writes the shareable projection: every
header, with the bodies of the log's own events of writes that applied and of what the owner opened or
published with the enrolled passkey only, and refuses while it would share what the owner did not open
unless ``--include-unvouched`` names every item of that list by its seq and the first 32 hexadecimal
characters of its header's hash, as the list prints it; before it answers it reads the bytes it wrote
back through the descriptor it wrote them with, holds them to the bytes written and checks them as
``verify --shared`` does, empties and removes the file when either check fails, and exits 3, keeping it, when the check finds what only a newer reader can
check. ``verify --shared`` reads its file without following a link or waiting, as a regular file within
the log's cap, and checks it alone: it names an event it marks shareable that comes without its body,
holds a signed event that comes without its body to no statement, holds to nothing an event without its
body whose signer, signing origin or addendum the file does not count, fails on a body it does not vouch
for, holds every shared signed item to the wording the file shows (``--accept-unshown`` accepts the events
without a body it names), and exits 3 for a file that holds what only a newer reader can check.

The enrolled passkey is the one in this installation's signer file, or the one ``--signer`` names (a
file holding its SubjectPublicKeyInfo DER or that DER in base64url, read as ``verify --shared`` reads
its file, or the 64 hexadecimal characters of the SHA-256 of that DER: the whole key, never a key id
alone), with the origins ``--origin`` names
or else those the log recorded for it, and the label and enrollment time the signer file keeps for
that key, or the label ``--label`` names. ``--workspace-id`` names the workspace's registry id, which
every statement names; without it, verify and export of ``--workspace`` take the id this
installation's registry holds for that directory, with the ids it kept from earlier registrations.
When they know no workspace id (a directory the registry does not know), verify says that the
statements were held to no workspace, and export refuses unless ``--no-workspace-id`` is given.
Everything verify prints from the log is escaped, and a signer's label comes last and quoted, so a
value in the log cannot rewrite what the terminal shows nor pass for what verify says. All of them
work on ``<workspace>/data/decisions/`` directly; no daemon is needed. When this installation's
registry knows the workspace, verify and export also read the daemon's memory of the newest head it
saw of the log (``heads.py``) without changing it, under the id that registry holds for the directory
even when ``--workspace-id`` names another: verify prints a warning that stands, and export refuses
while one does unless ``--despite-head-warning`` is given; before either says that the log lost a head, it
reads the log once more, so an import that landed after its first read is not taken for a cut. In such a
workspace import, verify and export read the registry once (``bound``): its id, the mark of the directory at
its path and the ids kept for that mark, and they open the log through the directory with that mark or read
and write nothing (content_changed), so the ids, the remembered head and the log are of one directory.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from typing import NamedTuple
import unicodedata

from src.decisions import fold
from src.decisions import heads
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import canonical
from src.decisions.chain import KEY_ID
from src.decisions.signers import SignerBook
from src.decisions.store import MAX_STORE_BYTES, DecisionStore, Unvouched, directory_changed, parse_lines
from src.decisions.trust import ANY_ORIGIN, KEY_DIGEST, Trust, key_digest
from src.safe_store import StoreError

# The largest file the import reads; an array of the import's 1,000 largest asks stays far below it.
IMPORT_MAX_BYTES = 64 * 1024 * 1024
# Opening flags that refuse a symbolic link and never wait on a FIFO, where the platform has them: how verify --shared
# opens its input, --signer its key file, import its file of asks and the export the file it writes, as safe_store opens
# the log.
_NO_FOLLOW = (getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
              | getattr(os, "O_BINARY", 0))
# The largest file --signer reads: a public key, DER or base64url.
SIGNER_FILE_MAX = 4_096
# Whether a file a descriptor of this process holds open can be renamed and removed. Windows refuses both while one is
# open (os.open there shares neither, WinError 32), so an export takes its file back after closing it (_remove_written).
_MOVES_OPEN_FILES = os.name != "nt"
# What verify --shared exits with for a file that holds bodies only a newer reader can vouch for: neither intact (0)
# nor failed (1) for this version, and apart from argparse's own 2.
NEEDS_NEWER_STATUS = 3


def _workspace(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        raise argparse.ArgumentTypeError("the workspace is the absolute path of an existing directory")
    return path


def _registry_id(value: str) -> str:
    from src.daemon.workspaces import is_registry_id
    if not is_registry_id(value):
        raise argparse.ArgumentTypeError("a workspace id is the registry's: the 36 characters of a UUID")
    return value


def _origin(value: str) -> str:
    if not webauthn.LOCAL_ORIGIN.fullmatch(value):
        raise argparse.ArgumentTypeError("an origin is http://localhost or http://localhost:<port>")
    return value


# What verify draws as an escape: the control, format, separator, private use and unassigned categories, every code
# point of the core's tables of those that draw nothing or no ink and of the overlay marks, every whitespace but
# U+0020, every U+0020 before a line feed or at the end of the text, and every combining mark of a run after the
# second (a mark of the core's table, or of the categories Mn and Me by this Python's own Unicode data).
HIDDEN_CATEGORIES = ("Cc", "Cf", "Zl", "Zp", "Co", "Cn")
MARK_CATEGORIES = ("Mn", "Me")
# How many combining marks of a run verify draws before it draws the next one as an escape, as the page does.
MARKS_SHOWN = 2
_ENDING_SPACES = re.compile(r" +(?=\n|\Z)")


def printable(text: object) -> str:
    """Text as verify prints it: every control, format, separator, private use or unassigned character, every code
    point that draws nothing or no ink, every overlay mark, every whitespace other than U+0020, every U+0020 that ends a
    line or the text, and every combining mark of a run after the second, written as a visible escape
    (``\\u{XXXX}``), so a value from the log can neither move the terminal's cursor, rewrite a line nor hide text in
    what verify shows."""
    value = str(text)
    ending = {index for found in _ENDING_SPACES.finditer(value) for index in range(found.start(), found.end())}
    out, marks = [], 0
    for index, char in enumerate(value):
        marks = marks + 1 if v.MARK.match(char) or unicodedata.category(char) in MARK_CATEGORIES else 0
        if (unicodedata.category(char) in HIDDEN_CATEGORIES or v.INVISIBLE.match(char) or v.BLANK.match(char)
                or v.OVERLAY.match(char) or v.REFUSED_SPACE.match(char) or index in ending or marks > MARKS_SHOWN):
            out.append(f"\\u{{{ord(char):04X}}}")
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


def read_regular(path: Path, limit: int, *, given: str, what: str, larger: str) -> bytes:
    """The bytes of a file a command reads, opened as the decision log is: never through a symbolic link and never
    waiting (a FIFO answers at once), only as a regular file of at most ``limit`` bytes. Anything else is a visible
    refusal that names ``given``, what names the file on the command line, never a stall or a traceback. The path is
    looked at first without following it, since Windows has no flag that refuses a link at the open; the file it then
    opens must be the one it looked at."""
    before = os.lstat(path)
    if stat.S_ISLNK(before.st_mode):
        raise StoreError("invalid_request", f"{given} names a symbolic link; name {what} itself")
    if not stat.S_ISREG(before.st_mode):
        raise StoreError("invalid_request", f"{given} names a FIFO, a directory or another file that is not a regular "
                                            f"file; name {what} itself")
    try:
        descriptor = os.open(path, os.O_RDONLY | _NO_FOLLOW)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise StoreError("invalid_request", f"{given} names a symbolic link; name {what} itself") from None
        raise
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise StoreError("invalid_request", f"{given} names a FIFO, a directory or another file that is not a regular "
                                            f"file; name {what} itself")
    if not os.path.samestat(before, info):
        os.close(descriptor)
        raise StoreError("invalid_request", f"{given} names a file that was replaced while it was opened; name {what} "
                                            "again")
    with os.fdopen(descriptor, "rb") as handle:
        raw = handle.read(limit + 1) if info.st_size <= limit else b""
    if info.st_size > limit or len(raw) > limit:
        raise StoreError("invalid_request", larger)
    return raw


def import_file(path: Path, workspace: Path) -> tuple[dict, dict | None]:
    """How many decisions the import created, revised and left unchanged, and the head warning its write answered.
    In a workspace this installation's registry knows, the write holds the daemon's memory of heads as decision_update's
    does: from before its append, inside the log's lock, noting there the head it will produce before it appends, and
    it is refused with memory_unavailable, nothing appended, when that memory cannot be held or that note cannot be
    written. No daemon needs to run."""
    raw = read_regular(path, IMPORT_MAX_BYTES, given="import", what="the JSON file of asks",
                       larger=f"the file is larger than {IMPORT_MAX_BYTES} bytes")
    try:
        items = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise StoreError("invalid_request", "the file is not JSON in UTF-8") from None
    found, memory, trust = bound(workspace), None, Trust()
    if found.identity is not None:
        from src.daemon.state import state_dir
        book = heads.HeadBook(state_dir())
        memory = lambda: book.held(found.identity, directory=found.directory)  # noqa: E731
        # Read as decision_update reads it, and through the directory whose head the memory holds it to, or not at all.
        trust = Trust.of(None, found.identity, found.earlier, directory=found.directory)
    result = DecisionStore(workspace, trust=trust).apply(_ask_ops(items), origin="agent", max_ops=v.IMPORT_MAX_OPS,
                                                         memory=memory)
    tally = {"created": 0, "revised": 0, "unchanged": 0}
    for item in result["results"]:
        tally[item["change"]] += 1
    return tally, result.get("head_warning")


def list_lines(workspace: Path, now: float) -> tuple[list[str], dict | None]:
    """The open decisions, one line each, and the log's failure when its chain does not verify: the decisions listed
    are then those the events before it made."""
    state = DecisionStore(workspace, cache=None).state()
    shown = fold.ordered([item for item in state.decisions.values() if fold.listed(item, "open", now)])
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
    return lines, None if state.ok else dict(state.integrity)


# --- the enrolled passkey ---------------------------------------------------------------------------


def installation_signers() -> SignerBook:
    """This installation's signer file, in the service's private state directory."""
    from src.daemon.state import state_dir
    return SignerBook(state_dir())


SIGNER_HELP = ("--signer is a file with a P-256 SubjectPublicKeyInfo DER, raw or in base64url, or the 64 hexadecimal "
               "characters of the SHA-256 of that DER; a key id names too little of a key to compare")


def signer_key(value: str) -> tuple[str, str]:
    """The key id and the whole SHA-256 of the public key --signer names: a file holding the SPKI DER or
    that DER in base64url, or that SHA-256 itself. A key id alone names 64 bits of a key, which a reader
    never takes as the whole key."""
    if KEY_DIGEST.fullmatch(value):
        return value[:16], value
    if KEY_ID.fullmatch(value):
        raise StoreError("invalid_request", SIGNER_HELP)
    raw = read_regular(Path(value), SIGNER_FILE_MAX, given="--signer", what="the key file",
                       larger="the signer file is larger than a public key")
    for spki in (raw, raw.strip()):
        try:
            webauthn.load_public_key(spki)
            return webauthn.key_id(spki), key_digest(spki)
        except webauthn.WebAuthnError:
            pass
    try:
        spki = webauthn.b64url_decode(raw.strip().decode("ascii"), webauthn.PUBLIC_KEY_MAX)
        webauthn.load_public_key(spki)
    except (UnicodeDecodeError, webauthn.WebAuthnError):
        raise StoreError("invalid_request", SIGNER_HELP) from None
    return webauthn.key_id(spki), key_digest(spki)


class Bound(NamedTuple):
    """What this installation's registry holds for the --workspace directory, read once (``bound``): the registry id
    that keys the daemon's memory of its log's head, the mark of the directory that stands at its path, the ids the
    registry keeps for that directory at its other paths, and why none was taken when its lineage cannot be read. A
    directory the registry does not know has none of them, and its log is read alone."""

    identity: str | None = None
    directory: str | None = None
    earlier: tuple[str, ...] = ()
    problem: str | None = None


def bound(workspace: Path | None) -> Bound:
    """What the registry holds for ``workspace``, its mark and its ids taken in one read of the registry's lineage: the
    command opens the log through the directory with that mark or reads and writes nothing (content_changed,
    ``DecisionStore._bound``, through the trust that carries the mark), so the ids its statements are held to, the head
    the daemon's memory holds it to and the log it folds or writes describe one directory, whatever --workspace-id
    names. A registered workspace whose mark cannot be read with its ids is refused the same way."""
    if workspace is None:
        return Bound()
    from src.daemon.state import state_dir
    from src.daemon.workspaces import WorkspaceRegistry
    registry = WorkspaceRegistry(state_dir())
    identity = registry.identity_of(workspace)
    if identity is None:
        return Bound()
    mark, earlier, problem = registry.lineage(identity)
    if mark is None:
        raise directory_changed()
    return Bound(identity, mark, tuple(earlier), problem)


def _recorded(digest: str) -> dict:
    """The label and enrollment time this installation's signer file keeps for the key with this whole digest,
    when it keeps that key."""
    book = installation_signers()
    try:
        trusted = book.trusted() if book.enrolled() else {}
    except StoreError:
        trusted = {}
    found = next((entry for entry in trusted.values() if entry["digest"] == digest), None)
    return {} if found is None else {"label": found["label"], "created_at": found["created_at"]}


def trust_of(args: argparse.Namespace, *, exporting: bool, found: Bound = Bound()) -> tuple[Trust, str]:
    """What the reader trusts beyond the log, and a sentence that says where it comes from. Without
    --signer, the installation's signer file; without one, verify checks the log alone while export
    takes no signature as the owner's, and so shares no decision's body. With --signer, the label and
    enrollment time come from the signer file's record of that key, or the label from --label. The workspace
    ids are --workspace-id when given, else the registry's for the --workspace directory with its earlier ids;
    the mark of that directory (``found``) holds the store to it either way."""
    origins = tuple(args.origin or ())
    given_id = getattr(args, "workspace_id", None)
    workspace, earlier = (given_id, ()) if given_id else (found.identity, found.earlier)
    directory = found.directory
    label = getattr(args, "label", None)
    if label is not None and not args.signer:
        raise StoreError("invalid_request", "--label names the label of the key --signer names")
    if args.signer:
        key, digest = signer_key(args.signer)
        given = origins or (ANY_ORIGIN,)
        record = _recorded(digest)
        if label is not None:
            record["label"] = v.signer_label("--label", label)
        source = ("from --signer" + (", origins from --origin" if origins else ", at any origin the log recorded")
                  + (", label and enrollment time from this installation's signer file" if "created_at" in record
                     else ", label from --label" if label is not None else ""))
        return Trust.of({key: {"digest": digest, "origins": given, **record}}, workspace, earlier,
                        directory=directory), source
    book = installation_signers()
    if book.enrolled():
        try:
            read = book.signers()  # read once: the sentence below describes the records the reader trusts
        except StoreError:
            return (Trust.of({}, workspace, earlier, directory=directory),
                    "this installation's signer file cannot be read, so no signer counts")
        records = {key: {**entry, "origins": list(origins) or entry["origins"]}
                   for key, entry in book.trusted(read).items()}
        return Trust.of(records, workspace, earlier, directory=directory), "from this installation's signer file"
    if exporting:
        return (Trust.of({}, workspace, earlier, directory=directory),
                "none: no passkey is enrolled in this installation")
    return (Trust.of(None, workspace, earlier, directory=directory),
            "not given: pass --signer to check which signer is the owner's")


# --- verify and export ------------------------------------------------------------------------------


def _signed_by(state: fold.Folded, event) -> str:
    """Who signed an event, as verify prints it: the enrolled passkey's key at an origin it does not
    sign at is named so, never "another key". A signed event of an export that comes without its body is
    held to no statement: it carries a signature that verifies with that key, and what it signs is not shown,
    so it is never named as signed by anyone. One held to nothing has a signature object that names a key and
    was not checked, and is said so."""
    if event.signer is None:
        return "unsigned"
    if event.held is not None:
        return (f"its signature object names key {event.signer} and was not checked, held to nothing: "
                f"{held_words(event.held)}")
    if event.body is None:
        if event.public_key is None:  # a log event of an export that comes without its body: it counts for nothing
            return "carries a signature of a log event that comes without its body, which counts for nothing here"
        whose = ("the enrolled passkey's key" if state.trust.key(event.signer, event.public_key) is not None
                 else "the key of another signer")
        return (f"carries a signature that verifies with {whose}, {event.signer}, at {event.origin}; what it signs "
                "is not shown")
    enrolled = state.trust.signed_by_enrolled(event.signer, event.origin, event.public_key)
    if enrolled is False and state.trust.key(event.signer, event.public_key) is not None:
        word = "the enrolled passkey at an origin it does not sign at"
    else:
        word = {True: "the enrolled passkey", False: "another key", None: "not checked against an enrolled passkey"}[
            enrolled]
    return f"signed by {event.signer} ({word}) at {event.origin}"


def _quoted(text: object) -> str:
    """A value of the log printed last on its line and quoted, its quotes and backslashes escaped."""
    return json.dumps(str(text), ensure_ascii=False)


def unvouched_lines(items: list[dict]) -> list[str]:
    """What an export would share that the owner did not open, one line each, its free text last and
    quoted."""
    return [f"  {fold.unvouched_text(item)}" for item in items]


def head_memory(found: Bound):
    """What reads the daemon's memory of the newest head it saw of the workspace's log, without changing it, under the
    registry id this installation's registry holds for the workspace's directory and the mark read with it
    (``bound``), the directory the command's store is held to; None when it holds none. --workspace-id never takes
    the id's place: it names which workspace the statements are held to, not whose remembered head the log is held
    to."""
    if found.identity is None:
        return None
    from src.daemon.state import state_dir
    book = heads.HeadBook(state_dir())
    return lambda state: book.check(found.identity, state, note=False, directory=found.directory)


def report(state: fold.Folded, *, shared: bool, events: bool, source: str = "",
           head_warning: dict | None = None, lineage: str | None = None) -> list[str]:
    """What a checked log holds, one line each, and its failure when it has one. Of an export, a signed event
    that comes without its body is held to no statement, so it is never counted as anyone's."""
    tally = {"signed": 0, "enrolled": 0, "unsigned": 0, "chat": 0, "outcomes": 0, "signed_outcomes": 0,
             "agent_outcomes": 0, "publishes": 0, "comments": 0, "closed": 0}
    openings, listing, anywhere = [], [], []
    withheld = {item["seq"] for item in state.withheld}
    any_origin = any(ANY_ORIGIN in entry.origins for entry in state.trust.enrolled or ())
    for event in state.events:
        header, body = event.header, event.body
        applied = event.seq not in state.not_applied and event.seq not in state.passed and (
            shared or event.seq in state.applied)
        signed = event.signer is not None
        enrolled = body is not None and state.trust.signed_by_enrolled(event.signer, event.origin,
                                                                        event.public_key) is True
        if enrolled and any_origin and header["uid"] is not None:
            # Counted as the enrolled passkey's at any origin the log recorded: the person checks each origin.
            anywhere.append(f"  seq {event.seq} {header['kind']} at {event.origin}")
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
            shares = "" if enrolled else ", which shares nothing until the enrolled passkey publishes it"
            openings.append(f"  opened {(header['uid'] or '-')[:12]} at seq {event.seq}, {_signed_by(state, event)}"
                            + shares)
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
            elif event.seq in state.passed:
                line += f" changed nothing here: {state.passed[event.seq]}"
            elif event.seq in withheld:
                line += " withheld"
            listing.append(line.rstrip())
    head = state.head
    lines = [f"log: {head['seq']} events, head {head['seq']} {head['hash']}", f"signers: {len(state.signers)}"]
    for key, signer in sorted(state.signers.items(), key=lambda pair: pair[1]["seq"]):
        spki = webauthn.b64url_decode(signer["public_key"], webauthn.PUBLIC_KEY_MAX)
        mark = ", the enrolled passkey" if state.trust.key(key, spki) is not None else ""
        # What verify computes first; the label, the signer event's own text, last and quoted.
        lines.append(f"  signer {key}, fingerprint {webauthn.fingerprint(spki)}, sha256 {key_digest(spki)}, origins "
                     f"{', '.join(signer['origins'])}{mark}, label {_quoted(signer['label'])}")
    if state.trust.knows_enrolled:
        named = ", ".join(f"{entry.key_id} (sha256 {entry.digest}) at {', '.join(entry.origins)}"
                          for entry in state.trust.enrolled) or "none"
        lines.append(f"enrolled passkey: {named} ({source})" if source else f"enrolled passkey: {named}")
        if any(entry.created_at is None for entry in state.trust.enrolled):
            lines.append("its enrollment time is not known here, so a signer event's created_at is not compared")
    else:
        lines.append(f"enrolled passkey: {source or 'not given'}")
    if anywhere:
        lines.append(f"signed events counted as the enrolled passkey's at any origin the log recorded: {len(anywhere)} "
                     "(check that each origin is the daemon's own page)")
        lines.extend(anywhere)
    if state.trust.workspace is not None:
        earlier = state.trust.workspaces[1:]
        lines.append(f"workspace: {state.trust.workspace}"
                     + (f", earlier {', '.join(earlier)}" if earlier else "") + " (every statement must name one)")
    elif shared:
        lines.append("workspace: none known, so no statement of the file was held to a workspace; pass --workspace-id")
    else:
        lines.append("workspace: none known, so no statement was held to a workspace: this installation's registry "
                     "does not know this directory; pass --workspace-id")
    if lineage is not None:
        lines.append(f"workspace lineage: {lineage}, so no earlier workspace id was taken")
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
    found = fold.unvouched(state)
    lines.append(f"what an export shares that the owner did not open (unvouched): {len(found)}")
    lines.extend(unvouched_lines(found))
    if shared:
        lines.extend(held_lines(state))
        lines.extend(uncounted_lines(state))
        lines.extend(unshown_lines(state))
        lines.extend(newer_lines(state))
    lines.extend(listing)
    if head_warning is not None:
        lines.append(f"head warning: {heads.words(head_warning)}")
    if not state.ok:
        failure = state.integrity
        lines.append(f"failure at seq {failure['seq']}: {failure['reason']}: {failure['error']}")
    elif shared and state.newer_bodies:
        lines.append("integrity: not established here: the file holds what only a newer reader can check "
                     f"(needs_newer_reader); this version exits {NEEDS_NEWER_STATUS} for it")
    else:
        lines.append("integrity: ok")
    return [printable(line) for line in lines]


def held_words(item: dict) -> str:
    """Why an event of an export that comes without its body is held to nothing."""
    if item["why"] == "signer":
        return f"its signer {item['key_id']} is not counted in this file"
    if item["why"] == "origin":
        return (f"the origin its signature was made at, {_quoted(item['origin'])}, is not counted in this file for its "
                "key")
    return f"the addendum it uses, {' '.join(item['uses'])}, is not counted in this file"


def held_lines(state: fold.Folded) -> list[str]:
    """Of an export: each event without its body held to nothing, since its signer, the origin its signature was made
    at or an addendum it uses is not counted in the file (its write did not apply, so its log events came without their
    bodies); it fails nothing and is no one's."""
    lines = [f"events held to nothing, whose signer, signing origin or addendum this file does not count: "
             f"{len(state.held)}"]
    lines.extend(f"  seq {item['seq']} ({item['kind']}): {held_words(item)}, so it is counted as no one's"
                 for item in state.held)
    return lines


def uncounted_lines(state: fold.Folded) -> list[str]:
    """Of an export: each event without its body that this reader takes as one the shared signed item after it does
    not count, since the item's revision counts exactly the events of its decision that come with their bodies. It is
    the inference it is, worded so: a reader of an export cannot tell a refused whole write from one that applied."""
    if not state.uncounted:
        return []
    lines = [f"events without a body this reader takes as ones no shared signature counts: {len(state.uncounted)}"]
    for item in sorted(state.uncounted, key=lambda entry: entry["seq"]):
        signed = ", ".join(str(one) for one in item["signed"]) + _more(item["more"])
        whose = (f"the signature at seq {signed} does not count, since its revision counts"
                 if len(item["signed"]) + item["more"] == 1 else
                 f"the signatures at seq {signed} do not count, since their revisions count")
        lines.append(f"  seq {item['seq']} ({item['kind']}) comes without its body, and this reader takes it as one "
                     f"{whose} exactly the events of its decision that come with their bodies")
    return lines


def _more(count: int) -> str:
    """The signed items after an event without a body that its line counts and does not name."""
    return f" and {count} more after them" if count else ""


def unshown_lines(state: fold.Folded) -> list[str]:
    """Of an export: each event without its body that comes before a shared signed item of its decision, so the
    file does not show the wording that signature was given for, with the signed events it stands before."""
    if not state.unshown:
        return []
    count = len(state.unshown)
    lines = [f"signatures given for a wording this file does not show: {count} event"
             f"{'s' if count != 1 else ''} without a body before a shared signed item"]
    for item in sorted(state.unshown, key=lambda entry: entry["seq"]):
        signed = ", ".join(str(one) for one in item["signed"]) + _more(item["more"])
        lines.append(f"  seq {item['seq']} ({item['kind']}) comes without its body, so the signature at seq {signed} was "
                     f"given for a wording this file does not show" + (" (accepted)" if item["accepted"] else ""))
    return lines


def newer_lines(state: fold.Folded) -> list[str]:
    """Of an export: each body this reader cannot show whole or whose decision it marks needs_newer_reader, which
    it vouches for no more than it reads as an edit."""
    if not state.newer_bodies:
        return []
    decisions = sorted({item["uid"] for item in state.newer_bodies})
    lines = [f"needs a newer reader: {len(state.newer_bodies)} bod{'y' if len(state.newer_bodies) == 1 else 'ies'} of "
             f"{len(decisions)} decision{'s' if len(decisions) != 1 else ''} this version cannot read, so it vouches "
             "for nothing of those decisions"]
    lines.extend(f"  seq {item['seq']} ({item['kind']}) of decision {item['uid'][:12]}: needs_newer_reader"
                 for item in state.newer_bodies)
    return lines


def verify_workspace(workspace: Path, *, events: bool = False, trust: Trust | None = None,
                     source: str = "", lineage: str | None = None, found: Bound = Bound()) -> tuple[int, list[str]]:
    """Verify's status (0 or 1) and lines for a workspace's log, read through the directory whose mark ``trust``
    carries (``bound``) or not at all. When the daemon's memory remembers a head the fold does not hold, the log is
    read and folded once more before that is said: a write that landed after the first read, an import of this
    command line that noted its head, is in the second, and what is printed is the fold the warning was checked
    against."""
    trust = trust or Trust()
    store = DecisionStore(workspace, cache=None, trust=trust)
    memory = head_memory(found)
    state = fold.fold(store.read(), keep_events=True, trust=trust)
    warning = memory(state) if memory is not None else None
    if warning is not None and warning["reason"] == heads.LOST:
        state = fold.fold(store.read(), keep_events=True, trust=trust)
        warning = memory(state)
    return (0 if state.ok else 1), report(state, shared=False, events=events, source=source, head_warning=warning,
                                          lineage=lineage)


def read_shared(path: Path) -> bytes:
    """The bytes of an export verify --shared reads (``read_regular``), a regular file of at most MAX_STORE_BYTES, which
    every export of a log fits in."""
    return read_regular(path, MAX_STORE_BYTES, given="--shared", what="the export",
                        larger=f"the file is larger than {MAX_STORE_BYTES} bytes, more than any export of a log holds")


def shared_status(raw: bytes, *, events: bool = False, trust: Trust | None = None, source: str = "",
                  accepted_unshown=()) -> tuple[int, list[str]]:
    """Verify's status and lines for the bytes of an export: 0 when it is intact, 1 on a failure, and
    NEEDS_NEWER_STATUS when it holds bodies only a newer reader can vouch for, which this one neither vouches for nor
    reads as an edit."""
    state = fold.fold(parse_lines(raw, tail_complete=True), shared=True, keep_events=True, trust=trust or Trust(),
                      accepted_unshown=accepted_unshown)
    status = 1 if not state.ok else NEEDS_NEWER_STATUS if state.newer_bodies else 0
    return status, report(state, shared=True, events=events, source=source)


def verify_shared(path: Path, *, events: bool = False, trust: Trust | None = None, source: str = "",
                  accepted_unshown=()) -> tuple[int, list[str]]:
    """Verify's status and lines for an export file, opened without following a link or waiting (``read_shared``)."""
    return shared_status(read_shared(path), events=events, trust=trust, source=source,
                         accepted_unshown=accepted_unshown)


class _ReadAgain(Exception):
    """The fold an export's guard looked at no longer holds a head the daemon's memory remembers: read it again."""


class SharedCheckFailed(StoreError):
    """The file an export wrote does not pass verify --shared, run on it at once with the export's own trust: it
    was emptied and removed, and ``lines`` say why."""

    def __init__(self, message: str, lines: list[str]):
        super().__init__("shared_check_failed", message)
        self.lines = lines


def _names_written(out: Path, written: os.stat_result) -> bool:
    """Whether the path ``out`` still names the file the export wrote, ``written`` being what its descriptor said of
    that file: the same device and inode, the path itself never followed."""
    try:
        return os.path.samestat(os.lstat(out), written)
    except OSError:
        return False


def _remove_written(out: Path, handle) -> str | None:
    """Take back a file the export wrote: empty it through the descriptor it was written with, wherever it is now, and
    take it off ``out`` only when that path still names it, by the device and inode that descriptor gave. Whatever
    ``out`` names is first moved aside, under a name of this export's own in the same directory, and removed only when
    it is the file the export wrote; a file another process put at ``out`` goes back there, never over one that took
    the path since, and stays aside, said, when one did. A process stopped between the move and the return leaves it
    aside with no word of it, which the guide says. A look at the path followed by a removal by its name would remove
    a file that took its place between the two. Where a file this process holds open cannot be moved
    (``_MOVES_OPEN_FILES``: Windows), the descriptor is closed once the file is emptied, before the move; elsewhere it
    stays open until the export is done, so the file it names keeps its inode meanwhile. Returns None when nothing
    this export wrote stands at ``out`` any more, else what still stands where and why, for the person to remove."""
    written = os.fstat(handle.fileno())
    try:
        os.ftruncate(handle.fileno(), 0)
        emptied = True
    except OSError:
        emptied = False
    if not _MOVES_OPEN_FILES:
        handle.close()
    what = "emptied" if emptied else "with the bytes it wrote, since it could not be emptied"
    aside = out.with_name(f".{out.name}.{secrets.token_hex(8)}.taken-back")
    try:
        os.rename(out, aside)
    except FileNotFoundError:
        return None  # --out names nothing now
    except OSError as error:
        if not _names_written(out, written):
            return None  # what stands at --out is not this export's, and stays there
        return (f"the file it wrote could not be removed ({error.strerror or error}) and still stands at --out, {what}; "
                "remove it before exporting again")
    if _names_written(aside, written):
        try:
            os.unlink(aside)
        except OSError as error:
            return f"the file it wrote could not be removed ({error.strerror or error}) and stands at {aside}, {what}"
        return None
    try:  # another process's file stood at --out: back it goes, never over a file that took the path since
        os.link(aside, out)
    except OSError as error:
        return (f"another process's file had taken the place of the file it wrote at --out and could not be put back "
                f"there ({error.strerror or error}); it stands at {aside}")
    try:
        os.unlink(aside)
    except OSError:
        return f"another process's file had taken --out's place; it is back there, and also at {aside}"
    return None


def _write_all(handle, data: bytes) -> None:
    """Every byte of ``data`` through an unbuffered handle, or an error: a short write is written on from where it
    stopped, and a write that takes nothing fails."""
    view = memoryview(data)
    while view:
        written = handle.write(view)
        if not written:
            raise OSError(errno.EIO, "the file took none of the bytes written to it")
        view = view[written:]


def _read_all(handle, limit: int) -> bytes:
    """At most ``limit`` bytes from an unbuffered handle, read on until the end of the file."""
    chunks, size = [], 0
    while size < limit:
        chunk = handle.read(limit - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def export(workspace: Path, out: Path, trust: Trust | None = None, *, include_unvouched=(),
           despite_head_warning: bool = False, accepted_unshown=(),
           found: Bound = Bound()) -> tuple[int, int, list[str]]:
    """Write the shareable projection to a new file; returns how many events it holds, the status of its own shared
    check and that check's lines. It refuses (``Unvouched``) while it would share what the owner did not open, unless
    ``include_unvouched`` names the seq and header hash of every item of that list, and while the daemon's memory warns
    of the log's head, unless ``despite_head_warning``. Before it answers it checks the bytes it wrote, read back
    through the descriptor it wrote them with (no link followed, no FIFO waited on), as verify --shared does, with the
    same trust and the events ``accepted_unshown`` names: a failure empties and removes the file
    (``SharedCheckFailed``), and NEEDS_NEWER_STATUS keeps it, since only a newer reader can check what it names. So a
    log that verifies never gives an export that does not, unnoticed. Last, it holds ``out`` to the file it wrote once
    more: when that path no longer names it (another process moved or replaced it), it refuses (output_replaced)
    rather than answer that the path holds the export. A head the daemon's memory remembers that the fold does not
    hold sends the export back to read and fold the log once more, as verify does, before it refuses: what it then
    writes is that second fold, the one the warning was checked against. The log is read through the directory whose
    mark ``trust`` carries (``bound``) or not at all."""
    trust = trust or Trust.of({})
    memory = head_memory(found)
    first = {"read": True}

    def guard(state: fold.Folded) -> None:
        warning = memory(state) if memory is not None else None
        if warning is not None and warning["reason"] == heads.LOST and first["read"]:
            first["read"] = False
            raise _ReadAgain()
        if warning is not None and not despite_head_warning:
            raise StoreError("head_warning", f"{heads.words(warning)}; pass --despite-head-warning to export it "
                                             "anyway")

    store = DecisionStore(workspace, cache=None, trust=trust)
    try:
        lines = store.export(include_unvouched=include_unvouched, guard=guard)
    except _ReadAgain:  # a write that landed after the read noted a newer head: the export is of the log as it is now
        lines = store.export(include_unvouched=include_unvouched, guard=guard)
    data = b"".join(canonical(line) + b"\n" for line in lines)
    descriptor = os.open(out, os.O_RDWR | os.O_CREAT | os.O_EXCL | _NO_FOLLOW, 0o600)
    # Unbuffered: a byte is in the file or its write failed, so no byte waits in a buffer that closing the handle
    # would write back into the file after a failure emptied it.
    with os.fdopen(descriptor, "w+b", buffering=0) as handle:
        try:
            _write_all(handle, data)
            handle.seek(0)
            back = _read_all(handle, MAX_STORE_BYTES + 1)
            # The bytes read back are first held to the bytes written: a file emptied or changed in place meanwhile
            # could still pass the shared check, as an empty export does.
            status, said = (shared_status(back, trust=trust, accepted_unshown=accepted_unshown) if back == data else
                            (1, ["failure: the file no longer holds the bytes the export wrote: another process "
                                 "changed it in place"]))
        except BaseException:
            left = _remove_written(out, handle)
            if left is not None:  # the error stays the answer; what it left at --out is said beside it
                print(printable(f"note: {left}"), file=sys.stderr)
            raise
        if status == 1:
            left = _remove_written(out, handle)
            last = said[-1]
            raise SharedCheckFailed(f"the file it wrote does not pass its own shared check, so it was removed: {last}"
                                    if left is None else
                                    f"the file it wrote does not pass its own shared check: {last}; {left}",
                                    [line for line in said if line.startswith(("  seq ", "failure", "integrity",
                                                                              "signatures given", "needs a newer"))])
        if not _names_written(out, os.fstat(handle.fileno())):
            raise StoreError("output_replaced", "the export wrote and checked its file, but --out no longer names that "
                                                "file: another process moved or replaced it, so what the path holds now "
                                                "is not this export; export again to a new path")
    return len(lines), status, said


def _accepted(value: str) -> list[tuple[int, str]]:
    """What --include-unvouched names: each item of the export's list as the list prints it, its seq and the first
    32 hexadecimal characters (128 bits) of its header's hash (``7:ab12cd34ef56ab12cd34ef56ab12cd34``),
    comma-separated; checked when it is used, so a malformed one, or one of another length, is refused as
    invalid_request."""
    found = []
    for item in value.split(","):
        seq, _, header = item.strip().partition(":")
        if not (seq.isdigit() and int(seq) >= 1 and re.fullmatch(f"[0-9a-f]{{{fold.ACCEPT_HEX}}}", header)):
            raise StoreError("invalid_request", "--include-unvouched takes each item as the list prints it, its seq and "
                                                f"the first {fold.ACCEPT_HEX} hexadecimal characters of its header "
                                                "hash, such as 7:ab12cd34ef56ab12cd34ef56ab12cd34, separated by commas")
        found.append((int(seq), header))
    return found


def _seqs(value: str) -> list[int]:
    try:
        found = [int(item) for item in value.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("seqs are whole numbers separated by commas, such as 4,5") from None
    if not found or any(item < 1 for item in found):
        raise argparse.ArgumentTypeError("seqs are whole numbers from 1, separated by commas")
    return found


def _unshown_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--accept-unshown", type=_seqs, action="append", default=[], metavar="SEQ,...",
                        help="accept these events without a body, which a shared signed item of their decision comes "
                             "after, by their seqs, after reading verify --shared's list of them (repeatable)")


def _trust_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--signer", help="the owner's passkey: a file with its public key, or the SHA-256 of it")
    parser.add_argument("--label", help="the label the owner's passkey was enrolled with, beside --signer (by default "
                                        "the one this installation's signer file keeps for that key)")
    parser.add_argument("--origin", type=_origin, action="append",
                        help="an origin the owner's passkey signs at (repeat for more)")
    parser.add_argument("--workspace-id", type=_registry_id,
                        help="the workspace's registry id, which every statement names (by default the one this "
                             "installation's registry holds for --workspace)")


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
    _trust_options(verified)
    _unshown_option(verified)
    exported = commands.add_parser("export", help="write the shareable projection of the log to a new file")
    exported.add_argument("--workspace", type=_workspace, required=True)
    exported.add_argument("--out", type=Path, required=True)
    exported.add_argument("--include-unvouched", action="append", default=[], metavar="SEQ:HASH,...",
                          help="share these items of what the owner did not open too, each as the list prints it, its "
                               "seq and the first 32 hexadecimal characters of its header hash, after checking them "
                               "with verify (repeatable)")
    _unshown_option(exported)
    exported.add_argument("--despite-head-warning", action="store_true",
                          help="export although the daemon warns that the log no longer holds a head it saw")
    exported.add_argument("--no-workspace-id", action="store_true",
                          help="export although no workspace id is known, so no statement is held to one")
    _trust_options(exported)
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            tally, warning = import_file(args.file, args.workspace)
            print(f"created {tally['created']}, revised {tally['revised']}, unchanged {tally['unchanged']}")
            if warning is not None:  # the import stands; the warning says what the memory could not see
                print(printable(f"head warning: {heads.words(warning)}"), file=sys.stderr)
            return 0
        accepted_unshown = {seq for group in getattr(args, "accept_unshown", []) for seq in group}
        if args.command == "verify":
            found = bound(args.workspace)
            trust, said = trust_of(args, exporting=False, found=found)
            lineage = None if args.workspace_id else found.problem
            if args.workspace is not None:
                if accepted_unshown:
                    raise StoreError("invalid_request", "--accept-unshown is for verify --shared and export")
                status, lines = verify_workspace(args.workspace, events=args.events, trust=trust, source=said,
                                                 lineage=lineage, found=found)
            else:
                status, lines = verify_shared(args.shared, events=args.events, trust=trust, source=said,
                                              accepted_unshown=accepted_unshown)
            print("\n".join(lines))
            return status
        if args.command == "export":
            found = bound(args.workspace)
            trust, _ = trust_of(args, exporting=True, found=found)
            if trust.workspace is None and not args.no_workspace_id:
                raise StoreError("workspace_unknown", "this installation's registry does not know this directory, so "
                                                      "no statement would be held to a workspace: pass --workspace-id, "
                                                      "or --no-workspace-id to export it anyway")
            try:
                count, status, said = export(
                    args.workspace, args.out, trust,
                    include_unvouched=[pair for group in args.include_unvouched for pair in _accepted(group)],
                    despite_head_warning=args.despite_head_warning, accepted_unshown=accepted_unshown, found=found)
            except Unvouched as refused:
                print("\n".join(printable(line) for line in unvouched_lines(refused.items)), file=sys.stderr)
                raise
            except SharedCheckFailed as failed:
                print("\n".join(printable(line) for line in failed.lines), file=sys.stderr)
                raise
            print(f"exported {count} events")
            if status == NEEDS_NEWER_STATUS:
                # The file stays: only a newer reader can check what it names, and this version vouches for none of it.
                print("\n".join(line for line in said if line.startswith(("needs a newer", "integrity"))
                                or line.endswith(": needs_newer_reader")), file=sys.stderr)
            return status
        lines, failure = list_lines(args.workspace, time.time())
        if failure is not None:  # never "no open decisions" for a log that fails its check
            if lines:
                print("\n".join(printable(line) for line in lines))
            print(printable(f"error: chain_broken: the decision log fails its check at event {failure['seq']} "
                            f"({failure['reason']}); what is listed is what the events before it made"),
                  file=sys.stderr)
            return 1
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
    except Exception as error:  # noqa: BLE001 - the command answers with one line, never a traceback
        print(printable(f"error: reader_error: this command could not finish ({type(error).__name__})"),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

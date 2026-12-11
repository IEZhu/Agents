"""The statements a passkey signs: what the user answered, opened or saw happen, bound to the log.

A decision statement names its kind, the workspace (the digest of its registry id, never a path), the
log's head when it was made, the server's time and a random nonce, and one item per decision as the
digest of that item. Each item names the decision, its key, the revision and the content hash of the
question as the user saw it, what is signed about it (an answer, an outcome, a comment, the entries an
opening or a publish shares, by their header hashes) and a nonce of its own. The challenge the passkey
signs is the SHA-256 of the statement's canonical bytes.

An item travels as its digest so that opening one decision of a batch, which shares the statement
and that decision's item, reveals nothing about the others: their digests are of nonced items.

An origin statement belongs to no decision: it adds an origin a signer signs at, after the daemon's
port moved, and is signed at that origin in the daemon's own page.
"""
from __future__ import annotations

import hashlib
import re
import secrets

from src.decisions import validation as v
from src.decisions.canonical import canonical, digest, is_digest, value_digest
from src.decisions.webauthn import LOCAL_ORIGIN

VERSION = 1
ORIGIN = "origin"
# The owner's acceptance of a log the daemon warned about: signed in the tab, kept in the daemon's state only.
ACCEPT = "accept_head"
# The decision statements: what one touch signs about 1 to 50 decisions.
DECISION_KINDS = ("answer", "accept_recommended", "outcome", "reveal", "publish", "comment", "reopen")
KINDS = (*DECISION_KINDS, ORIGIN)
# Which statement kinds an event of each kind may carry.
EVENT_STATEMENTS = {"answer": ("answer", "accept_recommended"), "outcome": ("outcome",), "reveal": ("reveal", "answer"),
                    "publish": ("publish", "answer"), "comment": ("comment",), "reopen": ("reopen",), "origin": (ORIGIN,)}
# The events one write holds per item of a statement of each kind: one, or an answer and its opening, or an answer and
# the publish of what its open decision added since its opening.
WRITE_EVENTS = {"answer": ("answer",), "accept_recommended": ("answer",), "outcome": ("outcome",),
                "reveal": ("reveal",), "publish": ("publish",), "comment": ("comment",), "reopen": ("reopen",)}
OPENED_ANSWER_EVENTS = ("answer", "reveal")
PUBLISHED_ANSWER_EVENTS = ("answer", "publish")
# What an answer statement may also sign in its write: the opening of a closed decision or the publish of an open one's
# new entries, each ``true`` when present, never both.
ANSWER_FLAGS = ("reveal", "publish")
# What an item signs about its decision, by the kind of the event that carries it: the item's member
# and the body's members it holds, which the event's body must repeat. An opening and a publish name
# the entries they share by their header hashes, in seq order.
PAYLOADS = {"answer": ("answer", ("option", "text")), "outcome": ("outcome", ("verdict", "note", "links")),
            "comment": ("comment", ("text",)), "reveal": ("reveal", ("entries",)),
            "publish": ("publish", ("through", "entries"))}
NONCE = re.compile(r"[0-9a-f]{64}")
KEY_ID = re.compile(r"[0-9a-f]{16}")
# A statement and an item of a kind this core defines hold the members it names and ext, and nothing else: an
# addendum that signs more puts it in ext. Beside the members every decision statement has, an answer statement
# may give confidence, expected and review_at, and reveal: true when the answer also opens its decision or publish: true
# when it also publishes what its open decision added since its opening.
DECISION_MEMBERS = ("v", "kind", "workspace", "items", "chain_head", "at", "nonce")
ORIGIN_MEMBERS = ("v", "kind", "key_id", "origin", "at", "nonce")
STATEMENT_OPTIONAL = {"answer": ("confidence", "expected", "review_at", *ANSWER_FLAGS)}
ITEM_MEMBERS = ("decision_id", "key", "revision", "content_hash", "nonce")
# What an item of each statement kind signs about its decision, beside ext.
ITEM_PAYLOADS = {"answer": ("answer",), "accept_recommended": ("answer",), "outcome": ("outcome",),
                 "reveal": ("reveal",), "publish": ("publish",), "comment": ("comment",), "reopen": ()}


def nonce() -> str:
    return secrets.token_hex(32)


def workspace_digest(registry_id: str) -> str:
    return digest(registry_id.encode("utf-8"))


def content_hash(fields: dict) -> str:
    """The digest of the question fields as the user saw them."""
    return value_digest(v.content(fields))


def entries_hash(hashes) -> str:
    """The digest of the list of a decision's applied entries' header hashes, in seq order: what the
    page keeps with a card as it drew it and sends back with an action."""
    return value_digest(list(hashes))


def item_digest(item: dict) -> str:
    return value_digest(item)


def challenge(statement: dict) -> bytes:
    """What the passkey signs: the SHA-256 of the statement's canonical bytes."""
    return hashlib.sha256(canonical(statement)).digest()


def item(decision, *, payload: dict | None = None) -> dict:
    """One decision's item: what it is, as the user saw it, and what is signed about it."""
    found = {"decision_id": decision.id, "key": decision.key, "revision": decision.revision,
             "content_hash": content_hash(decision.fields), "nonce": nonce()}
    if payload:
        found.update(payload)
    return found


def build(kind: str, registry_id: str, items: list[dict], head: dict, at: str, extra: dict | None = None) -> dict:
    statement = {"v": VERSION, "kind": kind, "workspace": workspace_digest(registry_id),
                 "items": [item_digest(entry) for entry in items], "chain_head": dict(head), "at": at,
                 "nonce": nonce()}
    statement.update(extra or {})
    return statement


def build_accept(registry_id: str, seen: dict, head: dict, at: str) -> dict:
    """What the owner signs to accept a workspace's log as it is now, after the daemon saw a head it no longer
    holds: daemon state, never a log event, and of no kind a log's statements have."""
    return {"v": VERSION, "kind": ACCEPT, "workspace": workspace_digest(registry_id), "seen": dict(seen),
            "head": dict(head), "at": at, "nonce": nonce()}


def build_origin(key: str, origin: str, at: str) -> dict:
    """What a signer signs to add an origin: its key id, the origin, the server's time and a nonce."""
    return {"v": VERSION, "kind": ORIGIN, "key_id": key, "origin": origin, "at": at, "nonce": nonce()}


def _ext_or_absent(value: dict) -> bool:
    """No ext, or an ext as a statement or an item holds it: one level less deep than a body's, since it stands one
    level deeper in its line."""
    if "ext" not in value:
        return True
    try:
        v.ext("ext", value["ext"], depth=v.EXT_SIGNED_DEPTH_MAX)
    except v.DecisionError:
        return False
    return True


def closed(statement: dict) -> bool:
    """A statement of a kind this core defines holds the members this core names for it and ext, and nothing
    else; one of a kind this reader does not know may hold others."""
    kind = statement.get("kind")
    if kind == ORIGIN:
        allowed = set(ORIGIN_MEMBERS)
    elif kind in DECISION_KINDS:
        allowed = {*DECISION_MEMBERS, *STATEMENT_OPTIONAL.get(kind, ())}
    else:
        return True
    if set(statement) - allowed - {"ext"} or not _ext_or_absent(statement):
        return False
    flags = [flag for flag in ANSWER_FLAGS if flag in statement]
    return len(flags) <= 1 and all(statement[flag] is True for flag in flags)


def item_closed(entry: dict, statement: dict) -> bool:
    """An item of a statement of a kind this core defines holds the members every item has, what that kind
    signs about its decision (an answer that opens its decision signs its opening too, and one that publishes its
    open decision's new entries that publish) and ext, and nothing else."""
    kind = statement.get("kind")
    if kind not in ITEM_PAYLOADS:
        return True
    payloads = set(ITEM_PAYLOADS[kind])
    if kind == "answer":
        payloads.update(flag for flag in ANSWER_FLAGS if statement.get(flag) is True)
    return not set(entry) - {*ITEM_MEMBERS, *payloads, "ext"} and _ext_or_absent(entry)


def well_formed(statement: object) -> bool:
    """The fields a statement has: an origin statement its own, every other kind those of a decision
    statement, and a kind this core defines nothing else (``closed``). A decision kind this reader does
    not know still verifies as a signature, since the challenge is the hash of the statement's bytes."""
    if not isinstance(statement, dict) or statement.get("v") != VERSION or not isinstance(statement.get("kind"), str):
        return False
    if not (v.is_stamp(statement.get("at")) and isinstance(statement.get("nonce"), str)
            and NONCE.fullmatch(statement["nonce"]) is not None):
        return False
    if not closed(statement):
        return False
    if statement["kind"] == ORIGIN:
        return (isinstance(statement.get("key_id"), str) and KEY_ID.fullmatch(statement["key_id"]) is not None
                and isinstance(statement.get("origin"), str) and LOCAL_ORIGIN.fullmatch(statement["origin"]) is not None)
    head = statement.get("chain_head")
    items = statement.get("items")
    return (is_digest(statement.get("workspace")) and isinstance(items, list) and 1 <= len(items) <= v.MAX_OPS
            and all(is_digest(entry) for entry in items) and isinstance(head, dict) and set(head) == {"seq", "hash"}
            and isinstance(head["seq"], int) and not isinstance(head["seq"], bool) and head["seq"] >= 0
            and is_digest(head["hash"]))


def item_well_formed(entry: object) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("decision_id"), str)
            and v.UID.fullmatch(entry["decision_id"]) is not None and isinstance(entry.get("key"), str)
            and isinstance(entry.get("revision"), int) and not isinstance(entry.get("revision"), bool)
            and is_digest(entry.get("content_hash")) and isinstance(entry.get("nonce"), str)
            and NONCE.fullmatch(entry["nonce"]) is not None)


def write_events(statement: dict) -> tuple[str, ...] | None:
    """The event kinds one write holds per item of ``statement``, or None for a kind this reader does
    not know."""
    if statement.get("kind") == "answer" and statement.get("reveal") is True:
        return OPENED_ANSWER_EVENTS
    if statement.get("kind") == "answer" and statement.get("publish") is True:
        return PUBLISHED_ANSWER_EVENTS
    return WRITE_EVENTS.get(statement.get("kind"))

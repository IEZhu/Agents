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
# The decision statements: what one touch signs about 1 to 50 decisions.
DECISION_KINDS = ("answer", "accept_recommended", "outcome", "reveal", "publish", "comment", "reopen")
KINDS = (*DECISION_KINDS, ORIGIN)
# Which statement kinds an event of each kind may carry.
EVENT_STATEMENTS = {"answer": ("answer", "accept_recommended"), "outcome": ("outcome",), "reveal": ("reveal", "answer"),
                    "publish": ("publish",), "comment": ("comment",), "reopen": ("reopen",), "origin": (ORIGIN,)}
# The events one write holds per item of a statement of each kind: one, or an answer and its opening.
WRITE_EVENTS = {"answer": ("answer",), "accept_recommended": ("answer",), "outcome": ("outcome",),
                "reveal": ("reveal",), "publish": ("publish",), "comment": ("comment",), "reopen": ("reopen",)}
OPENED_ANSWER_EVENTS = ("answer", "reveal")
# What an item signs about its decision, by the kind of the event that carries it: the item's member
# and the body's members it holds, which the event's body must repeat. An opening and a publish name
# the entries they share by their header hashes, in seq order.
PAYLOADS = {"answer": ("answer", ("option", "text")), "outcome": ("outcome", ("verdict", "note", "links")),
            "comment": ("comment", ("text",)), "reveal": ("reveal", ("entries",)),
            "publish": ("publish", ("through", "entries"))}
NONCE = re.compile(r"[0-9a-f]{64}")
KEY_ID = re.compile(r"[0-9a-f]{16}")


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


def build_origin(key: str, origin: str, at: str) -> dict:
    """What a signer signs to add an origin: its key id, the origin, the server's time and a nonce."""
    return {"v": VERSION, "kind": ORIGIN, "key_id": key, "origin": origin, "at": at, "nonce": nonce()}


def well_formed(statement: object) -> bool:
    """The fields a statement has: an origin statement its own, every other kind those of a decision
    statement. A decision kind this reader does not know still verifies as a signature, since the
    challenge is the hash of the statement's bytes."""
    if not isinstance(statement, dict) or statement.get("v") != VERSION or not isinstance(statement.get("kind"), str):
        return False
    if not (v.is_stamp(statement.get("at")) and isinstance(statement.get("nonce"), str)
            and NONCE.fullmatch(statement["nonce"]) is not None):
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
    return WRITE_EVENTS.get(statement.get("kind"))

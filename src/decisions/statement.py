"""The statements a passkey signs: what the user answered, opened or saw happen, bound to the log.

A statement names its kind, the workspace (the digest of its registry id, never a path), the log's
head when it was made, the server's time and a random nonce, and one item per decision as the
digest of that item. Each item names the decision, its key, the revision and the content hash of the
question as the user saw it, the answer or outcome, and a nonce of its own. The challenge the
passkey signs is the SHA-256 of the statement's canonical bytes.

An item travels as its digest so that opening one decision of a batch, which shares the statement
and that decision's item, reveals nothing about the others: their digests are of nonced items.
"""
from __future__ import annotations

import hashlib
import re
import secrets

from src.decisions import validation as v
from src.decisions.canonical import canonical, digest, is_digest, value_digest

VERSION = 1
KINDS = ("answer", "accept_recommended", "outcome", "reveal")
# Which statement kinds an event of each kind may carry.
EVENT_STATEMENTS = {"answer": ("answer", "accept_recommended"), "outcome": ("outcome",),
                    "reveal": ("reveal", "answer")}
NONCE = re.compile(r"[0-9a-f]{64}")


def nonce() -> str:
    return secrets.token_hex(32)


def workspace_digest(registry_id: str) -> str:
    return digest(registry_id.encode("utf-8"))


def content_hash(fields: dict) -> str:
    """The digest of the question fields as the user saw them."""
    return value_digest(v.content(fields))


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


def well_formed(statement: object) -> bool:
    """The fields every statement has, whatever its kind; a kind this reader does not know still
    verifies as a signature, since the challenge is the hash of the statement's bytes."""
    if not isinstance(statement, dict):
        return False
    head = statement.get("chain_head")
    items = statement.get("items")
    return (statement.get("v") == VERSION and isinstance(statement.get("kind"), str)
            and is_digest(statement.get("workspace")) and isinstance(items, list) and 1 <= len(items) <= v.MAX_OPS
            and all(is_digest(entry) for entry in items) and isinstance(head, dict) and set(head) == {"seq", "hash"}
            and isinstance(head["seq"], int) and not isinstance(head["seq"], bool) and head["seq"] >= 0
            and is_digest(head["hash"]) and v.is_stamp(statement.get("at"))
            and isinstance(statement.get("nonce"), str) and NONCE.fullmatch(statement["nonce"]) is not None)


def item_well_formed(entry: object) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("decision_id"), str)
            and v.UID.fullmatch(entry["decision_id"]) is not None and isinstance(entry.get("key"), str)
            and isinstance(entry.get("revision"), int) and not isinstance(entry.get("revision"), bool)
            and is_digest(entry.get("content_hash")) and isinstance(entry.get("nonce"), str)
            and NONCE.fullmatch(entry["nonce"]) is not None)

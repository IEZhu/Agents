"""What a reader of a decision log knows from outside the log.

A log holds the signer events of every key that signed in it, and a process of the same user can
write one for a key of its own. Whose key is the owner's comes from outside the log: the passkey
enrolled in this installation (``decision_signers.json``, ``signers.py``) with the origins it signs
at and the label it was enrolled with, or the public key and the ``--origin`` a person gives
``verify``. A reader compares the whole public key, never the 64-bit key id alone. The registry ids
of the workspace (the one it has now and those the registry keeps for the directory that stands
at its path, by that directory's mark) say which workspace a statement must name, and that mark says
whose heads the daemon's memory holds the log to (``heads.py``). A reader that knows neither checks
the log alone and says so.

Trust decides only what a reader shares and what ``signer_enrolled`` says, never the folded state:
every reader of one log folds the same decisions.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

# The SHA-256 of a public key's SubjectPublicKeyInfo DER, in lowercase hexadecimal.
KEY_DIGEST = re.compile(r"[0-9a-f]{64}")


def _encodable(item: object) -> bool:
    if not isinstance(item, str) or not item:
        return False
    try:
        item.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def key_digest(spki: bytes) -> str:
    """What a reader compares: the whole SHA-256 of a public key's SPKI DER."""
    return hashlib.sha256(spki).hexdigest()


@dataclass(frozen=True)
class Enrolled:
    """One enrolled passkey: its key id, the SHA-256 of its whole public key, the origins it signs at
    and, when the reader knows them, the label it was enrolled with and when."""

    key_id: str
    digest: str
    origins: tuple[str, ...]
    label: str | None = None
    created_at: str | None = None

    def signs_at(self, origin: str | None) -> bool:
        return origin in self.origins or ANY_ORIGIN in self.origins


@dataclass(frozen=True)
class Trust:
    """``enrolled``: each enrolled passkey, or None when the reader does not know the enrolled
    passkeys; an empty tuple means none is enrolled. ``workspaces``: the registry id of the workspace
    first, then the earlier ids the registry keeps for the directory at its path; empty when the reader
    knows none. ``directory``: that directory's mark, read when those ids were, under which the daemon's
    memory keeps the heads it saw of it; None when the reader knows none. A store that reads or writes
    with it opens that directory or nothing (``store.DecisionStore._bound``), so its fold, the head it
    notes and these ids describe one directory: on POSIX it opens the log from the root's own descriptor,
    which pins it; Windows opens by path, so there the root at the path is compared before and after the log
    is opened (``store.DecisionStore._still``), which no single swap passes, while several swaps, each timed
    between two of those comparisons, are not caught (docs/decisions.md, The store)."""

    enrolled: tuple[Enrolled, ...] | None = None
    workspaces: tuple[str, ...] = ()
    directory: str | None = None

    @classmethod
    def of(cls, enrolled: dict[str, dict] | None = None, workspace: str | None = None,
           earlier: tuple[str, ...] | list[str] = (), directory: str | None = None) -> "Trust":
        """From a mapping of key id to ``{digest, origins, label?, created_at?}`` (None when not known), the
        workspace's registry id, its earlier ids and the mark of its directory; an id UTF-8 cannot encode is
        no id."""
        ids = tuple(dict.fromkeys(item for item in (workspace, *earlier) if _encodable(item))) if workspace else ()
        directory = directory if ids else None
        if enrolled is None:
            return cls(None, ids, directory)
        # Ordered by key id and digest: Enrolled itself has no order, and two enrolled passkeys must not raise.
        found = tuple(sorted((Enrolled(key, entry["digest"], tuple(sorted(entry["origins"])), entry.get("label"),
                                       entry.get("created_at"))
                              for key, entry in enrolled.items()), key=lambda item: (item.key_id, item.digest)))
        return cls(found, ids, directory)

    @property
    def workspace(self) -> str | None:
        return self.workspaces[0] if self.workspaces else None

    @property
    def knows_enrolled(self) -> bool:
        return self.enrolled is not None

    def key(self, key: str | None, spki: bytes | None) -> Enrolled | None:
        """The enrolled passkey a log's signer is, compared by its whole public key; None when it is
        none of them or the reader does not know the enrolled passkeys."""
        if self.enrolled is None or key is None or spki is None:
            return None
        digest = key_digest(spki)
        return next((entry for entry in self.enrolled if entry.key_id == key and entry.digest == digest), None)

    def origins(self, key: str | None, spki: bytes | None) -> tuple[str, ...] | None:
        """The origins an enrolled passkey signs at; None when the key is not enrolled or not known."""
        found = self.key(key, spki)
        return None if found is None else found.origins

    def signed_by_enrolled(self, key: str | None, origin: str | None, spki: bytes | None) -> bool | None:
        """Whether a signature of ``key`` (whose public key is ``spki``) made at ``origin`` is the
        enrolled passkey's: False for no signature, None when the reader does not know the enrolled
        passkeys."""
        if key is None:
            return False
        if self.enrolled is None:
            return None
        found = self.key(key, spki)
        return found is not None and found.signs_at(origin)


# A key given without its origins: any origin the log recorded for it counts, which verify says.
ANY_ORIGIN = "*"
UNKNOWN = Trust()

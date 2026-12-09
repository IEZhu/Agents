"""What a reader of a decision log knows from outside the log.

A log holds the signer events of every key that signed in it, and a process of the same user can
write one for a key of its own. Whose key is the owner's comes from outside the log: the passkey
enrolled in this installation (``decision_signers.json``, ``signers.py``) with the origins it signs
at, or the ``--signer`` and ``--origin`` a person gives ``verify``. The registry id of the workspace
says which workspace a statement must name. A reader that knows neither checks the log alone and
says so.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Trust:
    """``enrolled``: each enrolled key id with the origins it signs at, or None when the reader does not
    know the enrolled passkeys; an empty tuple means none is enrolled. ``workspace``: the registry id of
    the workspace, or None."""

    enrolled: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    workspace: str | None = None

    @classmethod
    def of(cls, enrolled: dict[str, object] | None = None, workspace: str | None = None) -> "Trust":
        """From a mapping of key id to its origins (None when not known)."""
        if enrolled is None:
            return cls(None, workspace)
        return cls(tuple(sorted((key, tuple(sorted(origins))) for key, origins in enrolled.items())), workspace)

    @property
    def knows_enrolled(self) -> bool:
        return self.enrolled is not None

    def origins(self, key: str) -> tuple[str, ...] | None:
        """The origins an enrolled key signs at; None when the key is not enrolled or not known."""
        return None if self.enrolled is None else dict(self.enrolled).get(key)

    def signed_by_enrolled(self, key: str | None, origin: str | None) -> bool | None:
        """Whether a signature of ``key`` made at ``origin`` is the enrolled passkey's: False for no
        signature, None when the reader does not know the enrolled passkeys."""
        if key is None:
            return False
        if self.enrolled is None:
            return None
        origins = dict(self.enrolled).get(key)
        return origins is not None and (origin in origins or ANY_ORIGIN in origins)


# A key given without its origins: any origin the log recorded for it counts, which verify says.
ANY_ORIGIN = "*"
UNKNOWN = Trust()

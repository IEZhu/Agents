"""A workspace's decision queue as this installation reads and writes it, whichever process does: the tools, the gate."""
from __future__ import annotations

from pathlib import Path

from src.daemon.state import state_dir
from src.daemon.workspaces import WorkspaceRegistry
from src.decisions.heads import HeadBook
from src.decisions.signers import SignerBook
from src.decisions.store import DecisionStore, directory_changed
from src.decisions.trust import Trust


def open_queue(root: Path | str, directory: Path | None = None) -> DecisionStore:
    """A workspace's decision queue, read as the daemon reads it: with the passkey enrolled in this
    installation (which signer is the owner's, ``signer_enrolled``, and what an opening shares) and
    with the registry id this installation's registry holds for the workspace's root, and the ids it
    keeps for the directory that stands there now, one of which every statement in the log must name,
    with that directory's mark, read now, under which the daemon remembers the heads it saw of it: the store
    opens that directory or nothing (``DecisionStore._bound``). A registered workspace whose mark could not be
    read with its ids is refused (content_changed), never read or written unbound. ``directory`` is the
    service's private state directory, ``state_dir()`` when it is not given."""
    directory = directory or state_dir()
    registry = WorkspaceRegistry(directory)
    identity = registry.identity_of(root)
    mark, earlier, _ = registry.lineage(identity) if identity else (None, (), None)
    if identity and mark is None:
        raise directory_changed()
    return DecisionStore(root, trust=Trust.of(SignerBook(directory).trusted(), identity, earlier, directory=mark))


def memory(store: DecisionStore, directory: Path | None = None):
    """The daemon's memory of heads held for a write of decision_update: from before its append, inside the log's
    lock, where the head the write will produce is noted before the append; the write is refused with
    memory_unavailable, nothing appended, when the memory cannot be held or that note cannot be written."""
    return lambda: HeadBook(directory or state_dir()).held(store.trust.workspace, directory=store.trust.directory)

"""Coherent token rotation across managed private client files."""
from pathlib import Path
import secrets

from src.file_lock import file_lock
from src.hooks.tokens import hook_token, workspace_sign_key
from .clients import ClientMigration
from .state import atomic_private, read_json, write_json


def _replace_derived_hook_tokens(text: str, old: str, new: str) -> str:
    """Replace derived hook credentials alongside the master token in managed hook configs."""
    updated = text.replace(old, new)
    updated = updated.replace(hook_token(old), hook_token(new))
    updated = updated.replace(workspace_sign_key(old), workspace_sign_key(new))
    return updated


def rotate_token(controller):
    with file_lock(controller.directory / "control.lock", blocking=False):
        if (controller.directory / "transaction.json").exists():
            raise RuntimeError("Recover the pending service transaction first")
        migration = ClientMigration(controller.directory)
        old = migration.token
        new = secrets.token_urlsafe(48)
        token_path = controller.directory / "token"
        paths = set(controller.directory.glob("bridges/*.json"))
        paths.update(controller.directory.glob("hooks/*.json"))
        # Only files our own migration journals prove were managed are touched.
        for journal in (controller.directory / "backups").glob("*/changes.json"):
            paths.update(Path(entry["path"]) for entry in read_json(journal, []))
        # Earlier rotations journal the token too; update it only once below.
        paths.discard(token_path)
        changes = []
        for path in paths:
            if path.exists():
                original = migration.read_config(path, as_json=False)
                updated = _replace_derived_hook_tokens(original, old, new)
                if updated != original:
                    changes.append((path, updated, True))
        changes.append((token_path, new + "\n", True))
        journal = {"operation": "token_rotate",
                   "was_running": controller.status().get("state") in ("ready", "starting", "draining")}
        from .update import phase, probation, cleanup
        phase(controller, journal, "draining")  # the journal first, so `recover` finds it (update.MARKERS)
        write_json(controller.directory / "maintenance.json", {"operation": "token_rotate"})
        try:
            controller._stop()
            def prepared(backup):
                journal["backup"] = str(backup)
                phase(controller, journal, "rotating")
            migration.apply(changes, on_prepared=prepared)
            if journal["was_running"]: probation(controller, journal)
        except BaseException:
            restore_rotation(controller, journal)
            raise
        # Verified, as an update's commit (update.finish_committed): an error or a killed controller
        # from here leaves the journal for `recover`, which keeps the rotation once it says committed.
        phase(controller, journal, "committed")
        cleanup(controller)
        return {"state": "rotated", "files": len(changes)}


def restore_rotation(controller, journal):
    from .update import probation, cleanup
    controller._stop()
    if journal.get("backup"):
        ClientMigration(controller.directory).restore(journal["backup"], check=False)
    if journal.get("was_running"):
        probation(controller, journal)
    cleanup(controller)
    return {"state": "token_rotation_rolled_back"}

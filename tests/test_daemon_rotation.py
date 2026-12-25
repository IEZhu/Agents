import json
from pathlib import Path

import pytest

from src.daemon.clients import ClientMigration
from src.daemon.rotation import rotate_token
from src.daemon.state import atomic_private, write_json
from tests.test_daemon_update import fail_the_first_barrier_removal, installation


@pytest.mark.parametrize("fail_ready", [False, True])
@pytest.mark.parametrize("initial_state", ["ready", "starting", "draining", "stopped"])
def test_rotation_is_coherent_or_restores_token_and_clients(installation, tmp_path, monkeypatch, fail_ready, initial_state):
    controller, _, _, _ = installation
    old = "old-private-token-" * 4
    write_json(controller.directory / "service.json", controller.config)
    atomic_private(controller.directory / "token", old + "\n")
    target = tmp_path / "client.json"
    content = json.dumps({"headers": {"Authorization": "Bearer " + old}})
    ClientMigration(controller.directory).apply([(target, content, True)])
    controller.running = initial_state != "stopped"
    monkeypatch.setattr(controller, "status", lambda: {"state": initial_state})
    controller.fail_ready = 1 if fail_ready else 0
    should_rollback = fail_ready and controller.running
    if should_rollback:
        with pytest.raises(RuntimeError, match="warmup"):
            rotate_token(controller)
    else:
        assert rotate_token(controller)["state"] == "rotated"
    token = (controller.directory / "token").read_text().strip()
    assert (token == old) == should_rollback
    assert json.loads(target.read_text())["headers"]["Authorization"] == "Bearer " + token
    assert controller.running == (initial_state != "stopped")
    assert not (controller.directory / "transaction.json").exists()
    assert not (controller.directory / "maintenance.json").exists()


def test_a_rotation_interrupted_at_its_barrier_leaves_the_journal_for_recover(installation, monkeypatch):
    """Review of #1077: the rotation wrote maintenance.json before its journal, so a controller that died
    between the two left a barrier that recover answered with no_transaction. The journal goes first."""
    from src.daemon import rotation
    from src.daemon.update import recover
    controller, _, _, _ = installation
    old = "old-private-token-" * 4
    write_json(controller.directory / "service.json", controller.config)
    atomic_private(controller.directory / "token", old + "\n")
    write = rotation.write_json

    def die_at_the_barrier(path, value):
        if Path(path).name == "maintenance.json":
            raise KeyboardInterrupt  # the controller dies before its second marker
        return write(path, value)
    monkeypatch.setattr(rotation, "write_json", die_at_the_barrier)
    with pytest.raises(KeyboardInterrupt):
        rotate_token(controller)
    monkeypatch.setattr(rotation, "write_json", write)
    assert (controller.directory / "transaction.json").exists()
    assert recover(controller) == {"state": "token_rotation_rolled_back"}
    assert (controller.directory / "token").read_text().strip() == old and controller.running
    assert not any((controller.directory / name).exists()
                   for name in ("transaction.json", "maintenance.json", "probation.json"))


@pytest.mark.parametrize("failure", ["error", "crash"])
@pytest.mark.parametrize("initial_state", ["ready", "stopped"])
def test_a_rotation_interrupted_in_its_cleanup_after_the_commit_keeps_the_new_token(installation, tmp_path,
                                                                                    monkeypatch, failure,
                                                                                    initial_state):
    """Review of #1077: with the journal removed last, an error or a killed controller inside the rotation's cleanup
    left the journal behind, and the rotation's own handler, then recover, restored the old token over a rotation
    that had completed. The journal says committed before the cleanup, which runs outside the restore, and recover
    keeps a committed rotation."""
    from src.daemon import rotation
    from src.daemon.update import recover
    controller, _, _, _ = installation
    old = "old-private-token-" * 4
    write_json(controller.directory / "service.json", controller.config)
    atomic_private(controller.directory / "token", old + "\n")
    client = tmp_path / "client.json"
    ClientMigration(controller.directory).apply(
        [(client, json.dumps({"headers": {"Authorization": "Bearer " + old}}), True)])
    controller.running = initial_state == "ready"
    phases = fail_the_first_barrier_removal(monkeypatch, controller.directory,
                                            KeyboardInterrupt() if failure == "crash" else PermissionError("in use"))
    restore = rotation.restore_rotation
    if failure == "crash":
        monkeypatch.setattr(rotation, "restore_rotation", lambda *args: None)  # a killed controller runs no handler
    with pytest.raises(KeyboardInterrupt if failure == "crash" else PermissionError):
        rotate_token(controller)
    monkeypatch.setattr(rotation, "restore_rotation", restore)
    token = (controller.directory / "token").read_text().strip()
    assert token != old and (controller.directory / "maintenance.json").exists()

    result = recover(controller)
    assert (controller.directory / "token").read_text().strip() == token  # recover keeps the rotated token
    assert json.loads(client.read_text())["headers"]["Authorization"] == "Bearer " + token
    assert result["state"] == "recovered_committed"
    assert (result["health"] is not None) == controller.running == (initial_state == "ready")
    assert not any((controller.directory / name).exists()
                   for name in ("transaction.json", "maintenance.json", "probation.json"))
    assert phases == ["committed"]  # the cleanup failed after the journal said committed


def test_a_rotation_whose_committed_write_fails_is_left_to_recover(installation, monkeypatch):
    """As for an update, the restore handler does not cover the committed write: recover goes the way the journal on
    disk says, and restores a rotation whose committed write did not land."""
    from src.daemon import update
    from src.daemon.update import recover
    controller, _, _, _ = installation
    old = "old-private-token-" * 4
    write_json(controller.directory / "service.json", controller.config)
    atomic_private(controller.directory / "token", old + "\n")
    write = update.write_json

    def refuse_the_commit(path, value):
        if Path(path).name == "transaction.json" and value.get("phase") == "committed":
            raise OSError("disk full")
        return write(path, value)
    monkeypatch.setattr(update, "write_json", refuse_the_commit)
    with pytest.raises(OSError, match="disk full"):
        rotate_token(controller)
    monkeypatch.setattr(update, "write_json", write)
    assert (controller.directory / "token").read_text().strip() != old and controller.running
    assert recover(controller) == {"state": "token_rotation_rolled_back"}
    assert (controller.directory / "token").read_text().strip() == old and controller.running
    assert not any((controller.directory / name).exists()
                   for name in ("transaction.json", "maintenance.json", "probation.json"))


def test_repeated_rotation_updates_token_and_managed_client(installation, tmp_path):
    controller, _, _, _ = installation
    old = "old-private-token-" * 4
    write_json(controller.directory / "service.json", controller.config)
    token_path = controller.directory / "token"
    atomic_private(token_path, old + "\n")
    target = tmp_path / "client.json"
    content = json.dumps({"headers": {"Authorization": "Bearer " + old}})
    ClientMigration(controller.directory).apply([(target, content, True)])
    tokens = {old}

    for _ in range(2):
        assert rotate_token(controller) == {"state": "rotated", "files": 2}
        token = token_path.read_text().strip()
        assert token not in tokens
        tokens.add(token)
        assert json.loads(target.read_text())["headers"]["Authorization"] == "Bearer " + token
        assert controller.running
        assert not (controller.directory / "transaction.json").exists()
        assert not (controller.directory / "maintenance.json").exists()


@pytest.mark.parametrize("project_scoped", [False, True])
def test_custom_profile_rotation_survives_removed_environment(installation, tmp_path, monkeypatch, project_scoped):
    controller, _, _, _ = installation
    controller.config["port"] = 8765
    write_json(controller.directory / "service.json", controller.config)
    atomic_private(controller.directory / "token", "original-profile-token")
    profile = tmp_path / "alternate-claude"
    project = tmp_path / "repo" if project_scoped else None
    if project:
        project.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    migration = ClientMigration(controller.directory)
    migration.apply([migration.prepare("claude", project)])
    config_path = profile / ".claude.json"

    def profile_entry():
        document = json.loads(config_path.read_text())
        scope = document["projects"][str(project.resolve())] if project else document
        return scope["mcpServers"]["Agents-Core"]

    before = profile_entry()
    bridge_path = Path(before["args"][1]) if project is None else None
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")

    assert rotate_token(controller)["state"] == "rotated"

    token = (controller.directory / "token").read_text().strip()
    entry = profile_entry()
    assert token != "original-profile-token"
    if project:
        assert entry["headers"]["Authorization"] == "Bearer " + token
        assert entry["headers"]["X-Agents-Workspace"] == before["headers"]["X-Agents-Workspace"]
        assert entry["url"] == before["url"]
    else:
        assert entry == before
        assert "headers" not in entry and "url" not in entry
        assert token not in config_path.read_text()
        settings = json.loads(bridge_path.read_text())
        assert settings["headers"]["Authorization"] == "Bearer " + token
        assert settings["workspace"] == "auto"
        assert settings["url"] == "http://127.0.0.1:8765/mcp"
        assert settings["headers"]["X-Agents-Client"] == "claude-code"
        assert "X-Agents-Workspace" not in settings["headers"]


def test_rotation_rewrites_the_stdio_bridge_configuration(installation):
    """#266: a stdio server of the installation reaches the service with the rotated token."""
    import sys
    controller, _, _, _ = installation
    controller.config.update(node=sys.executable, port=8765)
    write_json(controller.directory / "service.json", controller.config)
    atomic_private(controller.directory / "token", "old-private-token-" * 4 + "\n")
    path = ClientMigration(controller.directory).stdio_bridge()
    assert rotate_token(controller)["state"] == "rotated"
    token = (controller.directory / "token").read_text().strip()
    assert json.loads(path.read_text())["headers"]["Authorization"] == "Bearer " + token

"""The merge-protection guard's installation and removal, in temporary client profiles."""
import json
import shlex
import subprocess

import pytest

from scripts import install_human_gate as human_gate
from scripts import install_merge_guard as installer
from src import uninstall

ROOT = installer.ROOT
OTHER = {
    "claude": {"theme": "keep", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"command": "other"}]}]}},
    "codex": {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"command": "other"}]}]}},
    "cursor": {"version": 1, "hooks": {"beforeShellExecution": [{"command": "other"}]}},
}


def fake_runner(argv, *, input=None, env=None):
    return subprocess.CompletedProcess(list(argv), 0, b"", b"")


@pytest.fixture(params=["linux", "win32"])
def machine(request, tmp_path, monkeypatch):
    """A fake installation and one profile per client; no real profile is read."""
    home = tmp_path / "O'Neil home with spaces"
    installation = home / ".agents-core"
    windows = request.param == "win32"
    python = installation / (".venv/Scripts/python.exe" if windows else ".venv/bin/python")
    for path, content in ((installation / "scripts/merge_protection_guard.py",
                           (ROOT / "scripts/merge_protection_guard.py").read_bytes()), (python, b"never executed")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    monkeypatch.setattr(installer, "ROOT", installation)
    monkeypatch.setattr(installer.helpers.sys, "executable", str(python))
    monkeypatch.setattr(installer.helpers, "WINDOWS_HOOKS", windows)
    paths = {client: (home / f".{client}" / ("settings.json" if client == "claude" else "hooks.json"),
                      home / f".{client}/hooks" / installer.SCRIPT_NAME) for client in installer.CLIENTS}
    for client, (target, _) in paths.items():
        target.parent.mkdir()
        target.write_text(json.dumps(OTHER[client], indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr(installer, "client_paths", lambda client: paths[client])
    ctx = uninstall.Context(home=home, platform=request.param, environ={}, runner=fake_runner,
                            source_root=installation, stamp="T")
    return ctx, paths


def remove(ctx):
    items = uninstall.merge_guard_items(ctx, uninstall.Backups(ctx), ctx.source_root)
    report = uninstall.execute(items, credentials=False)
    assert not report["failed"] and not report["refused"]
    return items


def entries(document, client):
    events = installer.CURSOR_EVENTS if client == "cursor" else ("PreToolUse",)
    return [document["hooks"][event][-1] for event in events]


@pytest.mark.parametrize("client", installer.CLIENTS)
def test_install_adds_one_entry_and_keeps_the_rest(machine, client):
    _, paths = machine
    target, script = paths[client]
    before = target.read_bytes()
    assert installer.install(client, dry_run=True)["changed"]
    assert target.read_bytes() == before and not script.exists()
    result = installer.install(client)
    assert result["changed"] and list(result["backups"]) == [str(target)]
    assert script.read_bytes() == (ROOT / "scripts/merge_protection_guard.py").read_bytes()
    document = json.loads(target.read_text(encoding="utf-8"))
    for event, others in OTHER[client]["hooks"].items():
        assert document["hooks"][event][:-1] == others
    for entry in entries(document, client):
        handler = entry if client == "cursor" else entry["hooks"][0]
        assert installer.helpers.owns_handler(handler, script)
        assert client == "cursor" or entry["matcher"] == uninstall.MERGE_GUARD_MATCHER
    assert not installer.install(client)["changed"]


@pytest.mark.parametrize("client", installer.CLIENTS)
def test_an_outdated_copy_is_replaced_after_a_backup(machine, client):
    _, paths = machine
    target, script = paths[client]
    installer.install(client)
    registered = target.read_bytes()
    script.write_bytes(b"# an older guard\n")
    result = installer.install(client)
    assert list(result["backups"]) == [str(script)]
    assert target.read_bytes() == registered
    assert script.read_bytes() == (ROOT / "scripts/merge_protection_guard.py").read_bytes()


def test_unsupported_configurations_are_left_alone(machine):
    _, paths = machine
    target, script = paths["cursor"]
    for content in ('{"version": 2}', '{"hooks": []}', '{"hooks": {"beforeShellExecution": {}}}', "[]", "{broken"):
        target.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            installer.install("cursor")
        assert target.read_text(encoding="utf-8") == content and not script.exists()


def test_uninstall_restores_every_profile(machine):
    ctx, paths = machine
    for client in installer.CLIENTS:
        installer.install(client)
    remove(ctx)
    for client, (target, script) in paths.items():
        assert json.loads(target.read_text(encoding="utf-8")) == OTHER[client]
        assert not script.exists()
    assert remove(ctx) == []


def test_uninstall_beside_the_gate_removes_the_copy_and_leaves_the_gate(machine, monkeypatch):
    """The gate names its interpreter and its arguments apart, so an apostrophe in its path is no open quote."""
    ctx, paths = machine
    target, script = paths["claude"]
    monkeypatch.setattr(human_gate, "ROOT", ctx.source_root)
    document = json.loads(target.read_text(encoding="utf-8"))
    for event, groups in human_gate.entries().items():
        document["hooks"].setdefault(event, []).extend(groups)
    target.write_text(json.dumps(document), encoding="utf-8")
    installer.install("claude")
    assert "keep" not in {item.action for item in remove(ctx)}
    assert not script.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == document


@pytest.mark.parametrize("handler", [
    {"command": "python3 'unclosed"},  # a line for a shell that nobody can read may name the script
    {"command": "python3", "args": ["{script}"]},
    {"command": "{script}", "args": []},
    {"command": "{quoted}", "args": []},
    # A client that knows no `args` gives these to a shell; nobody can read them, so they may name it too.
    {"command": "python3 {quoted} # don't", "args": []},
    {"command": "powershell.exe -NoProfile -NonInteractive -EncodedCommand AAAA", "args": []},
])
def test_uninstall_keeps_a_script_that_another_hook_may_run(machine, handler):
    ctx, paths = machine
    target, script = paths["claude"]
    fill = lambda text: text.replace("{script}", str(script)).replace("{quoted}", shlex.quote(str(script)))
    handler = {"command": fill(handler["command"]), **({"args": list(map(fill, handler["args"]))} if "args" in handler else {})}
    document = json.loads(target.read_text(encoding="utf-8"))
    document["hooks"]["Stop"] = [{"hooks": [{"type": "command", **handler}]}]
    target.write_text(json.dumps(document), encoding="utf-8")
    installer.install("claude")
    remove(ctx)
    assert script.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == document


def test_uninstall_leaves_another_version_of_cursor_hooks_alone(machine):
    ctx, paths = machine
    target, script = paths["cursor"]
    installer.install("cursor")
    document = json.loads(target.read_text(encoding="utf-8"))
    target.write_text(json.dumps({**document, "version": 2}), encoding="utf-8")
    before = target.read_bytes()
    assert {item.action for item in remove(ctx)} == {"keep"}
    assert target.read_bytes() == before and script.exists()


@pytest.mark.parametrize("client", installer.CLIENTS)
def test_uninstall_keeps_a_changed_hook_and_its_script(machine, client):
    ctx, paths = machine
    target, script = paths[client]
    installer.install(client)
    document = json.loads(target.read_text(encoding="utf-8"))
    for entry in entries(document, client):
        (entry if client == "cursor" else entry["hooks"][0])["timeout"] = 60
    target.write_text(json.dumps(document), encoding="utf-8")
    before = target.read_bytes()
    assert {item.action for item in remove(ctx)} == {"keep"}
    assert target.read_bytes() == before and script.exists()


def test_the_uninstaller_knows_what_the_installer_writes():
    assert uninstall.MERGE_GUARD_MATCHER == installer.MATCHER
    assert uninstall.MERGE_GUARD_SCRIPT == installer.SCRIPT_NAME

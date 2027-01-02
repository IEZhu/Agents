"""The gate's hook goes into Claude Code's settings and out of them through the project's own installer and uninstaller.

Every profile and installation here is a temporary one. What the installer wrote is then run as the client runs it."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import install_client_hooks as setup
from scripts import install_human_gate as installer
from src import uninstall
from src.decisions import action, gate, tools

ROOT = Path(__file__).resolve().parents[1]
OTHER = {"type": "command", "command": "other", "timeout": 3}
OWN = {"theme": "keep", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [OTHER]}],
                                  "Stop": [{"hooks": [OTHER]}]}}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "AGENTS_CURSOR_MCP_CONFIG", "AGENTS_CLAUDE_DESKTOP_CONFIG",
                 "AGENTS_ANTIGRAVITY_MCP_CONFIG", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData/Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData/Local"))
    monkeypatch.setattr(setup.shutil, "which", lambda command: None)
    monkeypatch.setattr(setup, "ensure_claude_title_sdk", lambda: None)
    (tmp_path / ".claude").mkdir()
    return tmp_path


def settings(profile: Path) -> Path:
    return profile / ".claude" / "settings.json"


def write(path: Path, document) -> bytes:
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return path.read_bytes()


def gates(document: dict) -> list[dict]:
    return [handler for groups in document.get("hooks", {}).values() for group in groups for handler in group["hooks"]
            if installer.owns(handler)]


def test_a_fresh_installation_writes_four_entries_and_only_the_first_blocks_when_it_fails(profile):
    result = installer.install()
    assert result["changed"] and result["backup"] is None and result["config"] == str(settings(profile))
    hooks = json.loads(settings(profile).read_text())["hooks"]
    assert [group["matcher"] for group in hooks["PreToolUse"]] == [tools.SENDING_MATCHER, tools.OTHER_MATCHER,
                                                                   tools.FILE_MATCHER]
    assert hooks["PostToolUse"][0]["matcher"] == action.QUESTION_TOOL
    assert [handler.get("onFailure") for handler in gates({"hooks": hooks})] == ["block", None, None, None]
    for handler in gates({"hooks": hooks}):
        assert handler["command"] == sys.executable and handler["args"][-3:] == [
            "--state", str(gate.state_directory()), str(ROOT / "scripts" / "human_gate.py")]


def starts(profile: Path, name: str, value: dict, change=lambda handler: handler, **environ) -> tuple[str, str]:
    """What the client does with a call, by its documentation: it starts the first entry whose matcher holds the tool, and
    a hook that cannot start, or ends with another code than 0 or 2, stops the call only under ``onFailure: block``."""
    import re
    groups = json.loads(settings(profile).read_text())["hooks"]["PreToolUse"]
    [handler] = [change(group["hooks"][0]) for group in groups if re.search(
        group["matcher"] if re.search(r"[^\w| ,-]", group["matcher"]) else f"^(?:{group['matcher']})$", name)]
    event = {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": value, "permission_mode": "bypassPermissions",
             "cwd": str(profile), "session_id": "s", "tool_use_id": "t"}
    try:
        done = subprocess.run([handler["command"], *handler["args"]], input=json.dumps(event), capture_output=True, text=True,
                              cwd=profile, timeout=handler["timeout"], env={
                                  **os.environ, "HOME": str(profile), "CLAUDE_CONFIG_DIR": str(profile / ".claude"),
                                  **environ})
    except OSError as error:
        return ("refused" if handler.get("onFailure") == "block" else "goes on, with a notice"), type(error).__name__
    if done.returncode == 2 or (done.returncode and handler.get("onFailure") == "block"):
        return "refused", done.stderr
    if done.returncode:
        return "goes on, with a notice", done.stderr
    said = json.loads(done.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision")
    return {"deny": "refused", "ask": "asked about", None: "goes on"}[said], done.stdout


CALLS = [("mcp__mail__send_message", {"to": "jane@example.org"}), ("mcp__mail__get_message", {"id": 1}),
         ("mcp__chrome__navigate_page", {"url": "https://example.org"}), ("mcp__filesystem__edit_file", {"path": "x"}),
         ("Write", {"file_path": "/tmp/note.txt", "content": "x"}), ("Edit", {"file_path": "/tmp/note.txt"}),
         ("NotebookEdit", {"notebook_path": "/tmp/note.ipynb"})]


def test_what_the_installer_wrote_runs_as_the_client_runs_it(profile):
    installer.install()
    assert [starts(profile, *call)[0] for call in CALLS] == ["asked about"] + ["goes on"] * 6


@pytest.mark.parametrize("broken, says", [
    (lambda handler: {**handler, "args": [*handler["args"][:-1], "/gone/scripts/human_gate.py"]}, "is not there: /gone/"),
    (lambda handler: {**handler, "command": "/gone/bin/python"}, "FileNotFoundError"),
    # A tree the script is in and nothing else, as after half an update: the gate cannot be imported.
    (lambda handler: {**handler, "args": [*handler["args"][:-1], "SCRIPT_ALONE"]}, "could not check this call")])
def test_a_broken_gate_stops_what_sends_and_no_reading_or_editing(profile, broken, says):
    """A missing script, a missing interpreter and a failing hook. Python's own exit code for a script that is gone is 2,
    which the client takes for a refusal, and every tool the hook sees used to stop with the sends."""
    installer.install()
    alone = profile / "half" / "scripts" / "human_gate.py"
    alone.parent.mkdir(parents=True)
    alone.write_bytes((ROOT / "scripts" / "human_gate.py").read_bytes())

    def change(handler: dict) -> dict:
        handler = broken(handler)
        return {**handler, "args": [str(alone) if part == "SCRIPT_ALONE" else part for part in handler["args"]]}
    said = [starts(profile, *call, change) for call in CALLS]
    assert [does for does, _ in said] == ["refused"] + ["goes on, with a notice"] * 6
    assert all(says in why for _, why in said), said


def test_a_gate_whose_own_state_cannot_be_read_stops_no_reading_or_editing(profile, monkeypatch):
    """The state directory is a file, so every look at it fails."""
    (profile / "state").write_text("no folder")
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(profile / "state"))
    installer.install()
    assert [starts(profile, *call)[0] for call in CALLS] == ["refused"] + ["goes on, with a notice"] * 3 + ["goes on"] * 3


def test_other_hooks_stay_and_a_second_run_changes_nothing(profile):
    original = write(settings(profile), OWN)
    assert installer.install(dry_run=True)["changed"] and settings(profile).read_bytes() == original
    result = installer.install()
    assert Path(result["backup"]).read_bytes() == original
    document = json.loads(settings(profile).read_text())
    assert document["theme"] == "keep" and document["hooks"]["Stop"] == OWN["hooks"]["Stop"]
    assert document["hooks"]["PreToolUse"][0] == OWN["hooks"]["PreToolUse"][0] and len(gates(document)) == 4
    installed = settings(profile).read_bytes()
    assert not installer.install()["changed"] and settings(profile).read_bytes() == installed
    assert installer.main(["--remove"]) == 0
    assert settings(profile).read_bytes() == original
    assert not installer.install(remove=True)["changed"]


# A user's own hand: four spaces, an escaped letter, compact arrays, a number JSON readers would change, no last newline.
HAND = [('{\n    "theme": "caf\\u00e9",\n    "ratio": 1.0,\n    "big": 12345678901234567890,\n    "limit": 1E400,\n'
         '    "permissions": {"allow": ["mcp__mail"], "deny": []},\n'
         '    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}\n}').encode(),
        b'{"model": "a", "model": "b"}', b"{}", b"{}\n", b'{ "a" : 1 , "b" : [1,\n 2] }\n',
        b'\xef\xbb\xbf{\r\n\t"a": 1,\r\n\t"hooks": {\r\n\t\t"PreToolUse": [\r\n\t\t\t{"hooks": []}\r\n\t\t]\r\n\t}\r\n}\r\n',
        b'{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"command": "x"}]}], "Stop": []}, "last": null}']


@pytest.mark.parametrize("original", HAND)
def test_installing_and_removing_gives_every_byte_back(profile, original):
    settings(profile).write_bytes(original)
    os.chmod(settings(profile), 0o640)
    assert installer.install()["changed"]
    installed = settings(profile).read_bytes()
    assert len(gates(json.loads(installed.decode("utf-8-sig")))) == 4 and not installer.install()["changed"]
    rest = iter(installed)
    assert all(byte in rest for byte in original)  # everything that was there still is, in its order
    assert b"Infinity" not in installed and (os.name == "nt" or settings(profile).stat().st_mode & 0o777 == 0o640)
    assert installer.install(remove=True)["changed"] and settings(profile).read_bytes() == original


def test_one_copy_of_the_settings_is_kept_however_often_they_change(profile, monkeypatch):
    original = write(settings(profile), OWN)
    for remove in (False, True, False, True):
        assert installer.install(remove=remove)["changed"]
    before = settings(profile).read_bytes()
    monkeypatch.setattr(installer.helpers, "require_unchanged", lambda *_: (_ for _ in ()).throw(OSError(28, "disk full")))
    assert installer.main([]) == 1 and settings(profile).read_bytes() == before == original
    [copy] = [path for path in settings(profile).parent.iterdir() if path != settings(profile)]
    assert copy.name == "settings.json.backup.human-gate" and copy.read_bytes() == original
    assert os.name == "nt" or copy.stat().st_mode & 0o777 == 0o600


def test_an_older_or_foreign_gate_is_replaced_and_a_shared_group_keeps_the_users_hook(profile):
    """Two gates would each ask, and one of an installation that is gone would block every send."""
    left = {**installer.handler(), "args": ["-I", "/gone/installation/scripts/human_gate.py"]}
    write(settings(profile), {"hooks": {"PreToolUse": [{"matcher": "mcp__.*", "hooks": [OTHER, left]},
                                                       {"matcher": "old", "hooks": [left]}],
                                        "PostToolUse": [{"matcher": "AskUserQuestion", "hooks": [left]}],
                                        "Stop": [{"hooks": [left]}]}})
    installer.install()
    document = json.loads(settings(profile).read_text())
    assert document["hooks"] == {"PreToolUse": [{"matcher": "mcp__.*", "hooks": [OTHER]}, *installer.entries()["PreToolUse"]],
                                 "PostToolUse": installer.entries()["PostToolUse"]}


def test_a_handler_the_user_changed_is_still_the_gates_and_gets_no_second_one_beside_it(profile):
    """Two before one call would share one approval: the first takes it and the second refuses."""
    installer.install()
    document = json.loads(settings(profile).read_text())
    for handler in gates(document):
        handler["args"].insert(1, "-B")
        handler["timeout"] = 60
    write(settings(profile), document)
    assert installer.install()["changed"]
    assert json.loads(settings(profile).read_text())["hooks"] == installer.entries()


@pytest.mark.parametrize("content", [b'{"token": "never-print-this", broken', b"[]", b'{"hooks": []}',
                                     b'{"hooks": {"PreToolUse": [{"hooks": "x"}]}}', b'{"hooks": {"PreToolUse": ["x"]}}',
                                     b'{"hooks": {}, "hooks": {"PreToolUse": []}}'])
def test_settings_it_cannot_read_stay_as_they_are(profile, capsys, content):
    settings(profile).write_bytes(content)
    assert installer.main([]) == 1
    assert settings(profile).read_bytes() == content
    said = capsys.readouterr()
    assert "ERROR" in said.err and "never-print-this" not in said.err + said.out


def test_what_the_client_writes_during_setup_is_not_overwritten(profile, monkeypatch):
    """The last look is right before the replacement, after everything that takes time."""
    write(settings(profile), OWN)
    look, edited = installer.helpers.require_unchanged, b'{"theme": "the client just wrote this"}'

    def edit_meanwhile(path, expected):
        assert [name for name in os.listdir(path.parent) if name.startswith("settings.json.") and "backup" not in name]
        settings(profile).write_bytes(edited)
        return look(path, expected)
    monkeypatch.setattr(installer.helpers, "require_unchanged", edit_meanwhile)
    with pytest.raises(ValueError, match="changed during setup"):
        installer.install()
    assert settings(profile).read_bytes() == edited
    assert not [name for name in os.listdir(profile / ".claude") if "backup" not in name and name != "settings.json"]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for the client is a shell script")
@pytest.mark.parametrize("version, warned", [("2.1.294 (Claude Code)", True), ("2.1.295 (Claude Code)", False),
                                             ("3.0.0", False), ("no version", False)])
def test_setup_says_when_the_client_is_too_old_to_stop_a_send_by_a_broken_gate(profile, monkeypatch, capsys, version, warned):
    client = profile / "claude"
    client.write_text(f"#!/bin/sh\necho '{version}'\n")
    client.chmod(0o755)
    monkeypatch.setattr(installer.shutil, "which", lambda command: str(client) if command == "claude" else None)
    assert setup.main(["--yes"]) == 0
    assert ("is older than 2.1.295" in capsys.readouterr().err) is warned


def test_setup_says_when_hooks_are_off_and_when_the_server_runs_from_another_installation(profile):
    write(settings(profile), {"disableAllHooks": True})
    [warning] = installer.install()["warnings"]
    assert "disableAllHooks is on" in warning
    write(settings(profile), {})
    state = gate.state_directory()
    (state / "service.json").write_text(json.dumps({"port": 8123}))
    for server, warned in (({"command": "python", "args": [str(ROOT / "src" / "server.py")]}, False),
                           ({"command": "node", "args": ["/x/stdio.mjs", str(state / "bridges" / "a.json")]}, False),
                           ({"type": "http", "url": "http://127.0.0.1:8123/mcp"}, False),
                           ({"type": "http", "url": "http://127.0.0.1:8124/mcp"}, True),
                           ({"command": "python", "args": ["/another/src/server.py"]}, True),
                           ({"command": 7, "args": 7}, True)):
        scope = {"mcpServers": {"Agents-Core": server}}
        for document in (scope, {"projects": {"/p": scope}}):
            (profile / ".claude.json").write_text(json.dumps(document))
            assert bool(installer.install(dry_run=True)["warnings"]) is warned, document
    (profile / ".claude.json").write_text("{ broken")
    assert installer.install()["warnings"] == [] and installer.install(remove=True)["warnings"] == []


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_linked_settings_file_is_refused(profile):
    target = profile / "dotfiles.json"
    write(target, OWN)
    settings(profile).symlink_to(target)
    for dry_run in (True, False):  # a dry run says so too
        with pytest.raises(ValueError, match="symbolic link"):
            installer.install(dry_run=dry_run)
    assert json.loads(target.read_text()) == OWN


@pytest.mark.parametrize("flags, installed", [(["--yes"], True), (["--yes", "--skip-human-gate"], False)])
def test_normal_setup_offers_the_gate_beside_the_other_hooks(profile, flags, installed):
    assert setup.main(flags) == 0
    document = json.loads(settings(profile).read_text())
    assert bool(gates(document)) is installed and "SessionStart" in document["hooks"]


def test_interactive_setup_asks_about_the_gate_on_its_own(profile, monkeypatch, capsys):
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "n")
    assert setup.main([]) == 0
    assert "Install gate for sends and for decisions about people? [Y/n]: " in asked and not settings(profile).exists()


# --- removal ---------------------------------------------------------------------------------------------------------


def runner(argv, *, input=None, env=None):
    output = b"0\n" if len(argv) > 3 and argv[0] == "git" and argv[3] == "rev-list" else b""
    return subprocess.CompletedProcess(list(argv), 0, output, b"")


@pytest.fixture
def installation(profile, monkeypatch):
    """A one-command installation whose own installer wrote the gate into a settings file with other hooks."""
    root = profile / ".agents-core"
    for name, content in (("scripts/init_repo.sh", "#!/bin/sh\n"), ("src/server.py", ""), (".venv/bin/python", ""),
                          ("scripts/human_gate.py", "")):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
    (root / ".git/objects").mkdir(parents=True)
    monkeypatch.setattr(installer, "ROOT", root)
    ctx = uninstall.Context(home=profile, platform="linux", environ={"CLAUDE_CONFIG_DIR": str(profile / ".claude")},
                            runner=runner, source_root=root, stamp="T")
    return root, ctx


def test_uninstalling_takes_the_gate_out_and_leaves_the_rest_byte_for_byte(profile, installation):
    root, ctx = installation
    original = write(settings(profile), OWN)
    installer.install()
    installed = settings(profile).read_bytes()
    assert uninstall.main(["--dry-run"], ctx=ctx, interactive=False) == 0 and settings(profile).read_bytes() == installed
    assert uninstall.main(["--yes"], ctx=ctx, interactive=False) == 0
    assert settings(profile).read_bytes() == original and not root.exists()
    assert not settings(profile).with_name("settings.json.backup.human-gate").exists()
    saved = json.loads((ctx.backup_root / "manifest.json").read_bytes())
    assert any(Path(entry["backup"]).read_bytes() == installed for entry in saved)


def test_a_settings_file_that_held_only_the_gate_goes(profile, installation):
    _, ctx = installation
    installer.install()
    assert uninstall.main(["--yes"], ctx=ctx, interactive=False) == 0 and not settings(profile).exists()


def test_a_changed_entry_goes_too_and_a_foreign_one_is_kept_and_named(profile, installation):
    root, ctx = installation
    installer.install()
    document = json.loads(settings(profile).read_text())
    document["hooks"]["PreToolUse"][0]["hooks"][0].update(timeout=60, statusMessage="Gate")
    document["hooks"]["PreToolUse"][1]["hooks"].append(OTHER)
    foreign = {"type": "command", "command": "python", "args": ["-I", "/another/scripts/human_gate.py"]}
    document["hooks"]["PreToolUse"].append({"hooks": [foreign]})
    write(settings(profile), document)
    for item in uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root):
        item.apply()
    left = json.loads(settings(profile).read_text())["hooks"]
    assert left == {"PreToolUse": [{"matcher": tools.OTHER_MATCHER, "hooks": [OTHER]}, {"hooks": [foreign]}]}
    kept = uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root)
    assert [(item.action, item.apply) for item in kept] == [("keep", None)] and "another installation" in kept[0].detail


def test_a_settings_file_it_cannot_edit_is_named_when_it_holds_the_gate(profile, installation):
    """The installation would go and leave an entry behind that blocks every send."""
    root, ctx = installation

    def plan() -> list[tuple[str, bool, str]]:
        return [(item.action, item.apply is None, item.detail) for item in
                uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root)]
    settings(profile).write_text("{ broken")
    assert plan() == []
    settings(profile).write_text("{}")
    installer.install()
    settings(profile).with_name("settings.json.backup.human-gate").unlink()
    text = settings(profile).read_text()
    settings(profile).write_text(text.rstrip()[:-1] + ", // my note\n}")
    [(does, nothing, detail)] = plan()
    assert does == "keep" and nothing and "cannot be edited as JSON" in detail and "refuses every send" in detail
    if os.name != "nt" and os.getuid():
        os.chmod(settings(profile), 0)
        [(does, nothing, detail)] = plan()
        os.chmod(settings(profile), 0o600)
        assert does == "keep" and nothing and "cannot be read" in detail and "refuses every send" in detail


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_the_uninstaller_names_the_file_behind_a_linked_settings_file(profile, installation, tmp_path_factory):
    """CodeRabbit on #1139: it only said that it edits no link, and went on to remove the script the hook runs."""
    root, ctx = installation
    write(settings(profile), OWN)
    installer.install()
    kept = tmp_path_factory.mktemp("dotfiles") / "claude.json"
    settings(profile).rename(kept)
    settings(profile).symlink_to(kept)
    text = kept.read_bytes()
    [item] = [item for item in uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root) if item.kind == "registration"]
    assert (item.action, item.apply) == ("keep", None) and kept.read_bytes() == text
    assert str(kept.resolve()) in item.detail and "refuses every send" in item.detail


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_the_gate_of_an_installation_behind_a_link_is_known(profile, installation, tmp_path_factory):
    """The installer writes the resolved path of its script, the uninstaller names the installation as the home does."""
    root, ctx = installation
    volume = tmp_path_factory.mktemp("volume") / "agents-core"
    root.rename(volume)
    root.symlink_to(volume)
    installer.ROOT = volume.resolve()  # the fixture's monkeypatch puts it back
    original = write(settings(profile), OWN)
    installer.install()
    items = uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root)
    assert sorted(item.action for item in items) == ["edit", "remove"]
    for item in items:
        item.apply()
    assert settings(profile).read_bytes() == original


def test_what_the_client_writes_during_the_removal_is_not_overwritten(profile, installation, monkeypatch):
    root, ctx = installation
    write(settings(profile), OWN)
    installer.install()
    [edit] = [item for item in uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root) if item.action == "edit"]
    copymode = uninstall.shutil.copymode

    def edit_meanwhile(source, target):
        settings(profile).write_text('{"theme": "the client just wrote this"}')
        return copymode(source, target)
    monkeypatch.setattr(uninstall.shutil, "copymode", edit_meanwhile)
    with pytest.raises(uninstall.Refused, match="changed while it was edited"):
        edit.apply()
    assert settings(profile).read_text() == '{"theme": "the client just wrote this"}'

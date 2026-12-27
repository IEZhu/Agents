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
from src.decisions import action, tools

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


def test_a_fresh_installation_writes_three_entries_and_the_client_blocks_a_send_when_the_first_fails(profile):
    result = installer.install()
    assert result["changed"] and result["backup"] is None and result["config"] == str(settings(profile))
    hooks = json.loads(settings(profile).read_text())["hooks"]
    sending, rest = hooks["PreToolUse"]
    assert (sending["matcher"], rest["matcher"]) == (tools.SENDING_MATCHER, tools.OTHER_MATCHER)
    assert hooks["PostToolUse"][0]["matcher"] == action.QUESTION_TOOL
    assert sending["hooks"][0]["onFailure"] == "block" and "onFailure" not in rest["hooks"][0]
    for handler in gates({"hooks": hooks}):
        assert handler["command"] == sys.executable and handler["args"] == ["-I", str(ROOT / "scripts" / "human_gate.py")]


@pytest.mark.parametrize("name, answer", [("mcp__mail__send_message", "ask"), ("mcp__mail__get_message", None)])
def test_what_the_installer_wrote_runs_as_the_client_runs_it(profile, name, answer):
    installer.install()
    before = json.loads(settings(profile).read_text())["hooks"]["PreToolUse"][0 if answer else 1]["hooks"][0]
    event = {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": {"to": "jane@example.org"},
             "permission_mode": "auto", "cwd": str(profile), "session_id": "s", "tool_use_id": "t"}
    done = subprocess.run([before["command"], *before["args"]], input=json.dumps(event), capture_output=True, text=True,
                          cwd=profile, timeout=before["timeout"], env={
                              **os.environ, "HOME": str(profile), "CLAUDE_CONFIG_DIR": str(profile / ".claude")})
    assert done.returncode == 0, done.stderr
    said = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout else None
    assert said == answer


def test_other_hooks_stay_and_a_second_run_changes_nothing(profile):
    original = write(settings(profile), OWN)
    assert installer.install(dry_run=True)["changed"] and settings(profile).read_bytes() == original
    result = installer.install()
    assert Path(result["backup"]).read_bytes() == original
    document = json.loads(settings(profile).read_text())
    assert document["theme"] == "keep" and document["hooks"]["Stop"] == OWN["hooks"]["Stop"]
    assert document["hooks"]["PreToolUse"][0] == OWN["hooks"]["PreToolUse"][0] and len(gates(document)) == 3
    installed = settings(profile).read_bytes()
    assert not installer.install()["changed"] and settings(profile).read_bytes() == installed
    assert installer.main(["--remove"]) == 0
    assert json.loads(settings(profile).read_text()) == OWN
    assert not installer.install(remove=True)["changed"]


def test_an_older_or_foreign_gate_is_replaced_and_a_shared_group_keeps_the_users_hook(profile):
    """Two gates would each ask, and one of an installation that is gone would block every send."""
    left = {**installer.handler(), "args": ["-I", "/gone/installation/scripts/human_gate.py"]}
    write(settings(profile), {"hooks": {"PreToolUse": [{"matcher": "mcp__.*", "hooks": [OTHER, left]},
                                                       {"matcher": "old", "hooks": [left]}],
                                        "PostToolUse": [{"matcher": "AskUserQuestion", "hooks": [left]}]}})
    installer.install()
    document = json.loads(settings(profile).read_text())
    assert document["hooks"] == {"PreToolUse": [{"matcher": "mcp__.*", "hooks": [OTHER]}, *installer.entries()["PreToolUse"]],
                                 "PostToolUse": installer.entries()["PostToolUse"]}


@pytest.mark.parametrize("content", [b'{"token": "never-print-this", broken', b"[]", b'{"hooks": []}',
                                     b'{"hooks": {"PreToolUse": [{"command": "x"}]}}'])
def test_settings_it_cannot_read_stay_as_they_are(profile, capsys, content):
    settings(profile).write_bytes(content)
    assert installer.main([]) == 1
    assert settings(profile).read_bytes() == content
    said = capsys.readouterr()
    assert "ERROR" in said.err and "never-print-this" not in said.err + said.out


def test_what_the_client_writes_during_setup_is_not_overwritten(profile, monkeypatch):
    write(settings(profile), OWN)
    backup, edited = installer.backup_file, b'{"theme": "the client just wrote this"}'

    def edit_meanwhile(path):
        saved = backup(path)
        settings(profile).write_bytes(edited)
        return saved
    monkeypatch.setattr(installer, "backup_file", edit_meanwhile)
    with pytest.raises(ValueError, match="changed during setup"):
        installer.install()
    assert settings(profile).read_bytes() == edited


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
    assert json.loads(settings(profile).read_bytes()) == json.loads(original) and not root.exists()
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
    settings(profile).write_text("{ broken human_gate.py")
    assert uninstall.human_gate_items(ctx, uninstall.Backups(ctx), root) == []

"""Execute the real installer instruction hooks without dependency or MCP setup.

Each harness contains the installer's own template selector, skip-MCP guard, and
Codex hook. Only unrelated installation stages are omitted. Temporary checkout
and home paths contain spaces to exercise the shell/batch argument boundaries.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
BEGIN = b"# >>> Agents-Core Routing Protocol (managed by init_repo) >>>"


def between(source, start, end):
    first = source.index(start)
    return source[first:source.index(end, first)]


@pytest.fixture(params=["bash", "cmd"], ids=["unix", "windows"])
def installer_hook(request, tmp_path):
    kind = request.param
    if kind == "cmd" and sys.platform != "win32":
        pytest.skip("requires native cmd.exe")
    if kind == "bash" and sys.platform == "win32":
        pytest.skip("Unix hook runs on Unix; Windows exercises native cmd.exe")
    interpreter = os.environ.get("COMSPEC") if kind == "cmd" else shutil.which("bash")
    if not interpreter:
        pytest.skip(f"{kind} is unavailable")

    checkout = tmp_path / "checkout with spaces"
    helpers = checkout / "scripts" / "_helpers"
    templates = checkout / "scripts" / "templates"
    helpers.mkdir(parents=True)
    templates.mkdir()
    for name in ("install_codex_instructions.py", "install_codex_mcp.py", "inject_claude_md.py", "backup_file.py",
                 "ensure_workspace_bindings.py"):
        shutil.copyfile(ROOT / "scripts" / "_helpers" / name, helpers / name)
    shutil.copyfile(ROOT / "scripts" / "templates" / "routing-protocol-core.md",
                    templates / "routing-protocol-core.md")
    shutil.copytree(ROOT / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("install_setup_options.py", "install_client_hooks.py", "install_session_readiness.py", "install_thread_status.py",
                 "install_human_gate.py", "thread_status.py", "session_readiness.py", "session_readiness_mcp.py",
                 "install_merge_guard.py", "merge_protection_guard.py"):
        shutil.copyfile(ROOT / "scripts" / name, checkout / "scripts" / name)
    codex_home = tmp_path / "custom codex home"
    profile = tmp_path / "isolated profile"
    profile.mkdir()
    inherited = {key: value for key, value in os.environ.items()
                 if not key.startswith("AGENTS_") and key not in {
                     "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA"}}
    env = dict(inherited, HOME=str(profile), USERPROFILE=str(profile),
               CODEX_HOME=str(codex_home), APPDATA=str(profile / "AppData/Roaming"),
               LOCALAPPDATA=str(profile / "AppData/Local"), REPO_ROOT=str(checkout),
               PYTHON_ABS=sys.executable, HELPERS=str(helpers), SERVER_ABS=str(checkout / "src/server.py"),
               RED="", GREEN="", YELLOW="", BLUE="", CYAN="", NC="",
               PYTHONUTF8="1", PATH="", ASSUME_YES="true", SKIP_HOOKS="false",
               SKIP_READINESS="false", SKIP_THREAD_STATUS="false", SKIP_HUMAN_GATE="false", SKIP_MERGE_GUARD="false",
               SKIP_DAEMON="true", SKIP_COOPERATION="true")
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(name, None)

    if kind == "bash":
        source = (ROOT / "scripts" / "init_repo.sh").read_text(encoding="utf-8")
        selector = between(source, 'ROUTING_TEMPLATE="$REPO_ROOT/scripts/templates/routing-protocol-core.md"',
                           "# Canonical managed-section markers")
        functions = between(source, "print_header() {", "# Fatal error handler")
        guard = between(source, 'if [ "$SKIP_MCP" = true ]; then',
                        "    # Track which environments were configured")
        hook = between(source, "    # --- Configure Codex instructions ---",
                       "    # --- Summary ---")
        closing = between(source, "    # --- Summary ---",
                          "# ============== Sync Between Machines ==============")
        script = checkout / "instructions.sh"
        script.write_text("set -e\nCONFIGURED_ENVS=()\n" + functions + selector + guard + hook + closing,
                          encoding="utf-8")
        command = [interpreter, str(script)]
    else:
        source = (ROOT / "scripts" / "init_repo.bat").read_text(encoding="utf-8")
        selector = between(source, 'set "ROUTING_TEMPLATE=%REPO_ROOT%\\scripts\\templates\\routing-protocol-core.md"',
                           "REM ============== Pre-flight Checks")
        guard = between(source, 'if "%SKIP_MCP%"=="true" (', 'set "CONFIGURED_ENVS="')
        hook = between(source, "REM --- Configure Codex instructions ---", "REM --- MCP Summary ---")
        closing = between(source, "\n:mcp_done\n", "REM ============== Sync Between Machines ==============")
        script = checkout / "instructions.bat"
        script.write_bytes(("@echo off\nsetlocal enabledelayedexpansion\n" + selector + guard + hook
                            + closing + "exit /b 0\n").replace("\n", "\r\n").encode("utf-8"))
        command = [interpreter, "/d", "/c", script.name]

    def run(protocol_env=None, skip_mcp=False, hook_flags=None):
        process_env = dict(env, SKIP_MCP="true" if skip_mcp else "false")
        process_env.update(hook_flags or {})
        if protocol_env is None:
            process_env.pop("AGENTS_PERSONA_PROTOCOL", None)
        else:
            # The removed protocol selector must not affect the installed template.
            process_env["AGENTS_PERSONA_PROTOCOL"] = protocol_env
        return subprocess.run(command, cwd=checkout, env=process_env, text=True,
                              encoding="utf-8", errors="replace", capture_output=True, timeout=15)

    return run, codex_home, templates


@pytest.mark.parametrize("protocol_env", [None, "1", "invalid"], ids=["unset", "stale-v1", "invalid"])
def test_installer_hook_installs_core_template(installer_hook, protocol_env):
    run, codex_home, templates = installer_hook
    result = run(protocol_env)
    assert result.returncode == 0, result.stdout + result.stderr
    target = codex_home / "AGENTS.md"
    assert (templates / "routing-protocol-core.md").read_bytes().strip() in target.read_bytes()
    import tomllib
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert Path(config["mcp_servers"]["Agents-Core"]["args"][0]).is_absolute()
    assert target.read_bytes().count(BEGIN) == 1
    assert str(target) in result.stdout and "configured" in result.stdout
    assert "fresh Codex session" in result.stdout
    import json
    hooks = json.loads((codex_home / "hooks.json").read_text())["hooks"]
    assert {"SessionStart", "UserPromptSubmit", "Interrupt", "PreToolUse"} <= hooks.keys()
    assert len(hooks["SessionStart"]) == 3  # readiness, persona restore and status
    assert "review/trust" in result.stdout
    assert not list(codex_home.glob("AGENTS.md.backup.*"))
    assert not list(codex_home.glob("config.toml.backup.*"))


def test_installer_hook_migrates_preserves_and_repeats_without_backup_growth(installer_hook):
    run, codex_home, templates = installer_hook
    codex_home.mkdir()
    target = codex_home / "AGENTS.md"
    original = b"# Personal rules\r\nKeep these bytes.\r\n"
    # A managed section written by the removed protocol 1 installer.
    old = (original + BEGIN + b"\nBefore answering ANY user query, call route_and_load().\n"
           + b"# <<< Agents-Core Routing Protocol (managed by init_repo) <<<\n")
    target.write_bytes(old)
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    updated = target.read_bytes()
    assert updated.startswith(original)
    assert (templates / "routing-protocol-core.md").read_bytes().strip() in updated
    assert b"Before answering ANY user query" not in updated
    assert updated.count(BEGIN) == 1
    backups = sorted(codex_home.glob("AGENTS.md.backup.*"))
    assert [path.read_bytes() for path in backups] == [old]
    mtime = target.stat().st_mtime_ns
    repeated = run()
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert "already current" in repeated.stdout
    assert target.read_bytes() == updated and target.stat().st_mtime_ns == mtime
    assert sorted(codex_home.glob("AGENTS.md.backup.*")) == backups


def test_installer_hook_respects_override_precedence(installer_hook):
    run, codex_home, templates = installer_hook
    codex_home.mkdir()
    normal, override = codex_home / "AGENTS.md", codex_home / "AGENTS.override.md"
    normal.write_bytes(b"Normal personal rules")
    override.write_bytes(b"Override personal rules")
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert normal.read_bytes() == b"Normal personal rules"
    assert override.read_bytes().startswith(b"Override personal rules\n")
    assert (templates / "routing-protocol-core.md").read_bytes().strip() in override.read_bytes()
    assert str(override) in result.stdout
    assert not list(codex_home.glob("AGENTS.md.backup.*"))


def test_installer_skip_mcp_guard_prevents_instruction_updates(installer_hook):
    run, codex_home, _ = installer_hook
    codex_home.mkdir()
    target = codex_home / "AGENTS.md"
    target.write_bytes(b"Personal rules")
    result = run(skip_mcp=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Skipping MCP configuration" in result.stdout
    assert not (codex_home / "config.toml").exists()
    assert "Checking Codex global instructions" not in result.stdout
    assert target.read_bytes() == b"Personal rules"
    assert not list(codex_home.glob("AGENTS.md.backup.*"))
    assert not list(codex_home.glob("config.toml.backup.*"))


@pytest.mark.parametrize("failure", ["missing_template", "invalid_markers"])
def test_installer_hook_reports_failures_without_rewriting(installer_hook, failure):
    run, codex_home, templates = installer_hook
    codex_home.mkdir()
    target = codex_home / "AGENTS.md"
    original = b"Personal rules"
    if failure == "missing_template":
        (templates / "routing-protocol-core.md").unlink()
    else:
        original += b"\n" + BEGIN
    target.write_bytes(original)
    result = run()
    output = result.stdout + result.stderr
    # Both full installers treat client setup failures as actionable warnings.
    assert "ERROR: Could not configure Codex instructions" in output
    assert "Failed to configure Codex instructions" in output
    assert "Codex global instructions configured:" not in output
    assert target.read_bytes() == original
    assert not list(codex_home.glob("AGENTS.md.backup.*"))
    assert not list(codex_home.glob("config.toml.backup.*"))


def test_installer_refuses_malformed_toml_and_does_not_claim_mcp_success(installer_hook):
    run, codex_home, _ = installer_hook
    codex_home.mkdir()
    config = codex_home / "config.toml"
    config.write_bytes(b"invalid = [")
    result = run()
    assert result.returncode == 1
    assert config.read_bytes() == b"invalid = ["
    assert "Could not configure Codex MCP" in result.stderr
    assert "MCP configured for:" not in result.stdout
    assert not list(codex_home.glob("config.toml.backup.*"))


@pytest.mark.parametrize("flag,missing", [
    ("SKIP_HOOKS", "all"), ("SKIP_READINESS", "readiness"), ("SKIP_THREAD_STATUS", "status"),
    ("SKIP_MERGE_GUARD", "guard")])
def test_normal_setup_respects_individual_hook_choices(installer_hook, flag, missing):
    import json
    run, codex_home, _ = installer_hook
    result = run(hook_flags={flag: "true"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert (codex_home / "config.toml").exists()
    target = codex_home / "hooks.json"
    if missing == "all":
        assert not target.exists()
    else:
        hooks = json.loads(target.read_text())["hooks"]
        assert ("Interrupt" not in hooks) == (missing == "status")
        assert ("PreToolUse" not in hooks) == (missing == "guard")
        assert len(hooks["SessionStart"]) == {"readiness": 1, "status": 2, "guard": 3}[missing]

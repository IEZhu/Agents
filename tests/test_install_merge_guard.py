"""The merge-protection guard's installation and removal, in temporary client profiles."""
import base64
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


def encoded(line):
    """A command as PowerShell takes it after -EncodedCommand."""
    return base64.b64encode(line.encode("utf-16-le")).decode("ascii")


def register(target, handler):
    """Add a hook that a user wrote; the document with it."""
    document = json.loads(target.read_text(encoding="utf-8"))
    document["hooks"]["Stop"] = [{"hooks": [{"type": "command", **handler}]}]
    target.write_text(json.dumps(document), encoding="utf-8")
    return document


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
    {"command": "powershell.exe -NoProfile -NonInteractive -EncodedCommand \u00e9", "args": []},
    # The arguments hold a line for a shell, with the apostrophe of the path escaped.
    {"command": "sh", "args": ["-c", "python3 {quoted}"]}, {"command": "bash", "args": ["-lc", "python3 {quoted}"]},
    {"command": "bash", "args": ["-c", "-o", "pipefail", "python3 {quoted}"]}, {"command": "nice", "args": ["-n", "5", "sh", "-c", "python3 {quoted}"]},
    {"command": "sh", "args": ["-c", "powershell -EncodedCommand AAAA"]}, {"command": "sh", "args": ["-c", "python3 'unclosed"]},
    {"command": "powershell.exe", "args": ["-NoProfile", "-Command", "&", "python3", "{doubled}"]},
    {"command": "pwsh", "args": ["-C", "& python3 {doubled}"]},
    # They hold an encoded command: it names the script, or nobody can read it.
    {"command": "powershell.exe", "args": ["-NoProfile", "-NonInteractive", "-EncodedCommand", "{encoded}"]},
    {"command": "pwsh", "args": ["-enc", "{encoded}"]}, {"command": "pwsh", "args": ["-e", "{encoded}"]}, {"command": "pwsh", "args": ["/EC", "{encoded}"]},
    {"command": "powershell.exe", "args": ["-EncodedCommand", "AAAA"]}, {"command": "powershell.exe", "args": ["-EncodedCommand", "\u00e9"]},
    {"command": "C:\\x\\pwsh.exe", "args": ["-e", "AAAA"]}, {"command": "powershell.exe", "args": ["-EncodedCommand"]},
    {"command": "cmd", "args": ["/c", "powershell -EncodedCommand AAAA"]},
    # cmd runs all that follows its /c as one line, whether the client or the line itself splits it.
    {"command": "cmd", "args": ["/c", "pwsh -enc {encoded}"]}, {"command": "cmd.exe", "args": ["/C", "powershell", "-e", "{encoded}"]},
    {"command": "C:\\Windows\\System32\\cmd.exe", "args": ["/d", "/s", "/k", "pwsh -ec {encoded}"]}, {"command": "cmd /c pwsh -enc {encoded}"},
    {"command": "cmd", "args": ["/c", "pwsh -Command \"& 'python3' {doubled}\""]}, {"command": "cmd", "args": ["/cpwsh", "-enc", "{encoded}"]},
    {"command": "pwsh -enc {encoded}"}, {"command": "powershell.exe -e {encoded}"}, {"command": "sh -c 'pwsh -enc {encoded}'"},
    # The path starts with a variable, whose value nobody looks up.
    {"command": "python3 ~/{rest}"}, {"command": "python3 ~name/{rest}"}, {"command": 'python3 "$HOME/{rest}"'}, {"command": 'python3 "${HOME}"/{rest}'},
    {"command": 'python3 "%USERPROFILE%\\{windows}"'}, {"command": "& python3 $env:USERPROFILE\\{windows}"}, {"command": "$CLAUDE_CONFIG_DIR/hooks/{name}"},
    {"command": "python3", "args": ["~/{rest}"]}, {"command": "sh", "args": ["-c", "python3 $HOME/{rest}"]},
    {"command": "& python3 $Env:USERPROFILE\\{windows}"}, {"command": "pwsh", "args": ["-c", "python3 ${ENV:USERPROFILE}/{rest}"]},
])
def test_uninstall_keeps_a_script_that_another_hook_may_run(machine, handler):
    ctx, paths = machine
    target, script = paths["claude"]
    doubled = "'" + str(script).replace("'", "''") + "'"
    places = {"{script}": str(script), "{quoted}": shlex.quote(str(script)), "{doubled}": doubled, "{encoded}": encoded(f"& 'python3' {doubled}")}
    rest = script.relative_to(ctx.home).as_posix()
    places |= {"{rest}": rest, "{windows}": rest.replace("/", "\\"), "{name}": script.name}

    def fill(text):
        for place, value in places.items():
            text = text.replace(place, value)
        return text

    document = register(target, {key: fill(value) if key == "command" else list(map(fill, value)) for key, value in handler.items()})
    installer.install("claude")
    assert {item.target for item in remove(ctx) if item.action == "keep"} == {str(target), str(script)}
    assert script.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == document


@pytest.mark.parametrize("handler", [
    {"command": "python3", "args": ["/home/O'Neil/other.py", "it's"]}, {"command": "bash", "args": ["-e", "/home/O'Neil/other.sh"]},
    {"command": "git", "args": ["-C", "/home/O'Neil", "status"]},
    # A -c of a program that is no shell. Its text need not be a line that anybody can split.
    {"command": "git", "args": ["-c", "user.name=O'Neil", "status"]}, {"command": "tar", "args": ["-czf", "/home/O'Neil/out.tgz", "."]},
    {"command": "grep", "args": ["-c", "don't", "/tmp/log"]}, {"command": "cmd", "args": ["/c", "pwsh -enc " + encoded("& 'python3' 'other.py'")]},
    {"command": "python3 ~/.claude/hooks/other.py && echo $HOME/.claude/hooks"}, {"command": "echo ~ $HOME %PATH% $1/"},
    {"command": "sh", "args": ["-c", "python3 '/home/other.py' --flag"]},
    {"command": "powershell.exe", "args": ["-NoProfile", "-NonInteractive", "-EncodedCommand", encoded("& 'python3' '/home/O''Neil/other.py'")]},
])
def test_uninstall_removes_a_script_that_the_arguments_of_another_hook_do_not_name(machine, handler):
    ctx, paths = machine
    target, script = paths["claude"]
    document = register(target, handler)
    installer.install("claude")
    assert "keep" not in {item.action for item in remove(ctx)}
    assert not script.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == document


@pytest.mark.parametrize("handler", [
    {"command": "powershell.exe", "args": ["-EncodedCommand", "{encoded}"]}, {"command": "pwsh -enc {encoded}"},
    {"command": "cmd", "args": ["/c", "pwsh -e {encoded}"]}, {"command": "cmd /C pwsh -ec {encoded}"},
    {"command": "python3 %USERPROFILE%\\{rest}"}, {"command": "python3 $Env:USERPROFILE\\{rest}"}, {"command": "python3", "args": ["$HOME/{rest}"]},
])
@pytest.mark.parametrize("machine", ["win32"], indirect=True)
def test_another_hook_may_spell_a_windows_path_in_another_way(machine, handler):
    """Windows takes either case and either slash, wherever the path stands."""
    ctx, paths = machine
    target, script = paths["claude"]
    spelled = str(script).replace("\\", "/").upper()
    places = {"{encoded}": encoded("& 'python3' '" + spelled.replace("'", "''") + "'"),
              "{rest}": script.relative_to(ctx.home).as_posix().upper()}

    def fill(text):
        for place, value in places.items():
            text = text.replace(place, value)
        return text

    register(target, {key: fill(value) if key == "command" else list(map(fill, value)) for key, value in handler.items()})
    installer.install("claude")
    remove(ctx)
    assert script.exists()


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

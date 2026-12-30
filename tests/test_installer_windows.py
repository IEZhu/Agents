"""Exercise the choice of Python and the existing-venv gate through native cmd.exe and real Python venvs.

Run on Windows with Python 3.11 to 3.14 and AGENTS_TEST_PYTHON310 set to a Python 3.10
executable. The activation sentinel ends cmd.exe before dependency installation,
model downloads, or client configuration; the installer itself is unmodified. The one case
that recreates the environment ends in pip, because the checkout has no requirements.txt.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="requires native cmd.exe")

# Answers as the py launcher, python or python3 of a computer that has the versions in %FAKE_PY%,
# %FAKE_PYTHON% or %FAKE_PYTHON3%: the installer's own probe runs, in this test's interpreter.
FAKE_COMMAND = """
import collections, os, runpy, sys
command, *arguments = sys.argv[1:]
versions = os.environ.get("FAKE_" + command.upper(), "").split()
if command == "py":
    wanted = arguments.pop(0)
    with open(os.environ["TEST_EVENTS"], "a") as events:
        installs = any(f"PYLAUNCHER_{name}_INSTALL" in os.environ for name in ("ALLOW", "ALWAYS"))
        events.write(f"py {wanted}{' may install' * installs}\\n")
    versions = [version for version in versions if wanted in ("-3", "-" + version)]
if not versions:
    sys.exit("No suitable Python runtime found")
info = collections.namedtuple("info", "major minor micro releaselevel serial")
sys.version_info = info(*map(int, versions[0].split(".")), 0, "final", 0)
sys.argv = arguments
runpy.run_path(arguments[0])
"""
# In a venv's site-packages: its Python says that it is version 3.15.
SAY_315 = """
import collections, sys
info = collections.namedtuple("info", "major minor micro releaselevel serial")
sys.version_info = info(3, 15, 0, "final", 0)
"""

@pytest.fixture
def run_windows_installer(tmp_path):
    """Run a copied installer in a disposable checkout whose path contains spaces."""
    root = tmp_path / "checkout with spaces"
    helpers = root / "scripts" / "_helpers"
    helpers.mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/init_repo.bat", root / "scripts/init_repo.bat")
    # Markdown byte checks disable autocrlf in CI; .gitattributes must still
    # provide a native CRLF batch file instead of changing what cmd.exe parses.
    batch = (root / "scripts/init_repo.bat").read_bytes()
    assert b"\n" not in batch.replace(b"\r\n", b""), "Batch checkout must use CRLF; check .gitattributes"
    shutil.copyfile(ROOT / "scripts/_helpers/check_version.py", helpers / "check_version.py")
    events = root / "events.txt"
    profile = tmp_path / "profile"
    profile.mkdir()
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
           "USERPROFILE": str(profile), "APPDATA": str(profile / "AppData"),
           "LOCALAPPDATA": str(profile / "LocalAppData"), "TEST_EVENTS": str(events),
           "PIP_NO_INDEX": "1",
           "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(key, None)

    def run(venv_kind, reply, extra_env=(), first_on_path=None, recreated=False, installs=None, **commands):
        """Prepare a real supported, old, too new, or broken venv and answer its reuse prompt.

        ``commands`` (py, python, python3) replace every Python on PATH by the versions they name;
        python="real" is this test's interpreter. ``extra_env`` and ``first_on_path`` change the
        environment of the installer alone. ``installs``: whether it comes to the packages, by default
        when it made the environment again.
        """
        if commands:
            fakes = tmp_path / "fake commands"
            fakes.mkdir()
            (fakes / "fake.py").write_text(FAKE_COMMAND, encoding="utf-8")
            for name in ("py", "python", "python3"):
                if commands.get(name) == "real":
                    continue
                (fakes / f"{name}.cmd").write_bytes(
                    f'@"{sys.executable}" "{fakes / "fake.py"}" {name} %*\r\n'.encode())
                env[f"FAKE_{name.upper()}"] = commands.get(name, "")
            system = Path(os.environ["SYSTEMROOT"]) / "System32"
            real = [Path(sys.executable).parent] if "real" in commands.values() else []
            env["PATH"] = os.pathsep.join(map(str, (fakes, *real, system, system / "WindowsPowerShell/v1.0")))
        python = sys.executable
        if venv_kind == "unsupported":
            python = os.environ.get("AGENTS_TEST_PYTHON310")
            if not python:
                if os.environ.get("CI"):
                    pytest.fail("Windows CI must provide AGENTS_TEST_PYTHON310")
                pytest.skip("set AGENTS_TEST_PYTHON310 to a Python 3.10 executable")
        venv = root / ".venv"
        subprocess.run([python, "-m", "venv", "--without-pip", str(venv)],
                       check=True, capture_output=True, text=True, env=env, timeout=60)
        venv_python = venv / "Scripts/python.exe"
        config = venv / "pyvenv.cfg"
        if venv_kind == "unverifiable":
            # The native venv launcher cannot find its base interpreter.
            config.write_text(f"home = {tmp_path / 'missing base python'}\n", encoding="utf-8")
        if venv_kind == "too-new":
            (venv / "Lib/site-packages/sitecustomize.py").write_text(SAY_315, encoding="utf-8")
        probe = subprocess.run(
            [str(venv_python), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        if venv_kind == "unverifiable":
            assert probe.returncode != 0 and not probe.stdout.strip(), probe
        else:
            assert probe.returncode == 0, probe.stderr
            version = tuple(map(int, probe.stdout.strip().split(".")))
            expected = {"unsupported": (3, 10), "too-new": (3, 15)}.get(venv_kind, sys.version_info[:2])
            assert version == expected

        activation = venv / "Scripts/activate.bat"
        activation.write_bytes(
            b'@echo off\r\n'
            b'if not "%SKIP_ENV%"=="true" exit 78\r\n'
            b'if not "%SKIP_INDEX%"=="true" exit 78\r\n'
            b'if not "%SKIP_MCP%"=="true" exit 78\r\n'
            b'echo activated>>"%TEST_EVENTS%"\r\nexit 77\r\n'
        )
        if venv_kind == "incomplete":
            activation.unlink()
        if venv_kind == "unfinished":
            (venv / "packages-pending").touch()

        def files():
            return [path.read_bytes() if path.exists() else None for path in (config, activation)]

        before = files()
        env.update(extra_env)
        if first_on_path:
            env["PATH"] = str(first_on_path) + os.pathsep + env["PATH"]
        limit = 240 if recreated else 45  # A new environment gets pip.
        try:
            result = subprocess.run(
                [os.environ["COMSPEC"], "/d", "/c",
                 r"scripts\init_repo.bat --skip-env --skip-index --skip-mcp"],
                cwd=root, input=reply, text=True, encoding="utf-8", errors="replace",
                capture_output=True, env=env, timeout=limit,
            )
        except subprocess.TimeoutExpired as exc:
            def captured(value):
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="replace")
                return (value or "")[-12000:]

            pytest.fail(f"Installer timed out after {exc.timeout}s.\n"
                        f"stdout:\n{captured(exc.stdout)}\nstderr:\n{captured(exc.stderr)}")
        # Only an accepted recreation may change the existing environment.
        assert [now == then for now, then in zip(files(), before)] == [not recreated] * 2, result.stdout + result.stderr
        if venv_kind == "supported" or not commands:
            assert "Found suitable Python" in result.stdout, result.stdout + result.stderr
            assert "Reinstall? [y/N]:" in result.stdout, result.stdout + result.stderr
        if venv_kind == "supported":
            expected_version = probe.stdout.strip()
            assert f"Virtual environment exists ({expected_version})" in result.stdout, result.stdout + result.stderr
        installs = recreated if installs is None else installs
        assert ("Installing Dependencies" in result.stdout) is installs, result.stdout + result.stderr
        return result, events.read_text().splitlines() if events.exists() else []

    run.root = root
    return run

@pytest.mark.parametrize("reply", ["N\n", "\n"], ids=["explicit-no", "default-no"])
@pytest.mark.parametrize("venv_kind", ["unsupported", "too-new", "unverifiable"])
def test_windows_declining_recreation_rejects_invalid_venv(run_windows_installer, venv_kind, reply):
    """A declined rebuild rejects Python 3.10, 3.15 or an unreadable version before activation."""
    result, events = run_windows_installer(venv_kind, reply)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Existing virtual environment requires Python 3.11 to 3.14" in result.stdout
    assert "choose to recreate it" in result.stdout
    if venv_kind == "unverifiable":
        assert "Could not verify existing virtual environment Python version" in result.stdout
        assert "Virtual environment exists (unknown)" in result.stdout
    else:
        version = "3.10" if venv_kind == "unsupported" else "3.15"
        assert f"Virtual environment exists ({version})" in result.stdout
        assert f"Its Python {version} is not 3.11 to 3.14" in result.stdout
    assert "Activating virtual environment" not in result.stdout
    assert events == []

@pytest.mark.parametrize("reply", ["N\n", "\n"], ids=["explicit-no", "default-no"])
def test_windows_declining_recreation_reaches_activation_for_supported_venv(run_windows_installer, reply):
    """A supported venv reaches activation after either explicit or default refusal."""
    result, events = run_windows_installer("supported", reply)
    assert result.returncode == 77, result.stdout + result.stderr
    assert "Using existing virtual environment" in result.stdout
    assert events == ["activated"]

def test_windows_finishes_the_packages_of_an_environment_that_it_keeps(run_windows_installer):
    """The default answer keeps the environment; one whose pip failed needs its packages all the same."""
    result, events = run_windows_installer("unfinished", "\n")
    assert result.returncode == 77 and events == ["activated"], result.stdout + result.stderr
    assert "An earlier setup did not finish its packages" in result.stdout

def test_windows_does_not_keep_an_environment_that_an_interrupted_setup_left(run_windows_installer):
    """venv writes the activation last; without it the environment has no working pip either."""
    result, events = run_windows_installer("incomplete", "\n")
    assert result.returncode == 1 and events == [], result.stdout + result.stderr
    assert "is incomplete" in result.stdout and "choose to recreate it" in result.stdout
    # Said before the question too, whose default answer ends the setup.
    assert "It is incomplete" in result.stdout.split("Reinstall? [y/N]:")[0]

def test_windows_takes_the_newest_supported_python(run_windows_installer):
    """`py -3` alone would take 3.15, for which onnxruntime publishes no build, and stop in pip."""
    result, events = run_windows_installer("supported", "N\n", py="3.15 3.13 3.12", python="3.15")
    assert "Found suitable Python: py -3.13 (3.13)" in result.stdout, result.stdout + result.stderr
    assert events == ["py -3.14", "py -3.13", "activated"]

def test_windows_does_not_let_the_launcher_install_a_python(run_windows_installer):
    """With these variables `py -3.14` downloads 3.14 although a 3.13 is there."""
    result, events = run_windows_installer(
        "supported", "N\n", {"PYLAUNCHER_ALLOW_INSTALL": "1", "PYLAUNCHER_ALWAYS_INSTALL": "1"}, py="3.13")
    assert events == ["py -3.14", "py -3.13", "activated"], result.stdout + result.stderr

@pytest.mark.parametrize("environment", [".venv", ".venvs/py311-0123456789ab"])
def test_windows_takes_no_activated_environment_of_its_own(run_windows_installer, environment):
    """Setup may have to remove it; auto-update keeps the active one in .venvs, behind a junction."""
    active = run_windows_installer.root / environment
    scripts = active / "Scripts"
    if environment != ".venv":
        scripts.mkdir(parents=True)
        (scripts / "python.cmd").write_bytes(b"@echo ok 3.12\r\n")
    result, events = run_windows_installer(
        "supported", "N\n", {"VIRTUAL_ENV": str(active)}, scripts, python="3.13")
    assert "Found suitable Python: python (3.13)" in result.stdout, result.stdout + result.stderr
    assert events[-1] == "activated"

@pytest.mark.parametrize("commands,reason", [
    ({"py": "3.15"}, "py -3 is Python 3.15, not 3.11 to 3.14"),
    ({"python": "3.10"}, "python is Python 3.10, not 3.11 to 3.14"),
    ({"py": ""}, "none was found that runs"),
], ids=["too-new", "too-old", "none"])
def test_windows_without_a_usable_python_says_why_and_what_to_install(run_windows_installer, commands, reason):
    """An environment whose own Python is too new does not help either."""
    result, events = run_windows_installer("too-new", "", **commands)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"No usable Python: {reason}" in result.stdout
    assert "winget install --id Python.Python.3.14 --exact" in result.stdout
    assert "Reinstall?" not in result.stdout and "FATAL" not in result.stdout
    assert events == ["py -3.14", "py -3.13", "py -3.12", "py -3.11", "py -3"]

def test_windows_keeps_a_working_environment_when_no_other_python_fits(run_windows_installer):
    """A rerun that keeps the environment needs no other Python."""
    result, events = run_windows_installer("supported", "N\n", py="3.15")
    assert result.returncode == 77, result.stdout + result.stderr
    assert "No other usable Python: py -3 is Python 3.15, not 3.11 to 3.14" in result.stdout
    assert events[-1] == "activated"

def test_windows_keeps_the_environment_until_there_is_a_python_for_the_next(run_windows_installer):
    """Recreation would first remove the only Python that could create the next environment."""
    result, events = run_windows_installer("supported", "y\n", py="3.15")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "it holds the only usable Python" in result.stdout
    assert "winget install --id Python.Python.3.14 --exact" in result.stdout
    assert "Removing existing venv" not in result.stdout and "activated" not in events

def test_windows_recreates_an_activated_environment_with_the_next_python(run_windows_installer):
    """The environment runs Python 3.15 and hides a supported one that is later on PATH."""
    active = run_windows_installer.root / ".venv"
    result, events = run_windows_installer(
        "too-new", "y\n", {"VIRTUAL_ENV": str(active)}, active / "Scripts", recreated=True, python="real")
    assert "Creating fresh virtual environment using python..." in result.stdout, result.stdout + result.stderr
    assert "Activated:" in result.stdout and "Failed to install requirements" in result.stdout
    assert (active / "packages-pending").exists()  # so the next setup finishes them
    assert "activated" not in events

def test_windows_stops_when_the_environment_cannot_be_made(run_windows_installer, tmp_path):
    """venv had copied its python.exe and failed later: setup went on and ended well with an environment
    that the next setup refused as incomplete."""
    modules = tmp_path / "failing venv"
    modules.mkdir()
    (modules / "venv.py").write_text(
        "import pathlib, shutil, sys\n"
        "scripts = pathlib.Path(sys.argv[1]) / 'Scripts'\n"
        "scripts.mkdir(parents=True)\n"
        "shutil.copy(sys.executable, scripts / 'python.exe')\n"
        "sys.exit(3)\n", encoding="utf-8")
    result, events = run_windows_installer("supported", "y\n", extra_env={"PYTHONPATH": str(modules)},
                                           recreated=True, installs=False)
    assert result.returncode == 3 and events == [], result.stdout + result.stderr
    assert "Failed to create the virtual environment" in result.stdout

def test_windows_removes_nothing_when_it_cannot_check_the_python(run_windows_installer, tmp_path):
    """Exit code 3 alone means "the same environment"; here the check itself ends with another one."""
    (tmp_path / "sitecustomize.py").write_text(
        "import os, sys\nif '-c' in sys.orig_argv:\n    os._exit(9)\n", encoding="utf-8")
    result, events = run_windows_installer("supported", "y\n", {"PYTHONPATH": str(tmp_path)}, python="real")
    assert result.returncode == 9, result.stdout + result.stderr
    assert "nothing was removed" in result.stdout and "only usable Python" not in result.stdout
    assert "activated" not in events

def test_windows_names_a_path_that_it_cannot_read(tmp_path):
    """Delayed expansion drops an exclamation mark, so no Python would find the installer's helper."""
    scripts = tmp_path / "wow!" / "scripts"
    (scripts / "_helpers").mkdir(parents=True)
    for name in ("init_repo.bat", "_helpers/check_version.py"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", r"scripts\init_repo.bat --skip-env"],
                            cwd=scripts.parent, input="", text=True, encoding="utf-8", errors="replace",
                            capture_output=True, timeout=45)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "has an exclamation mark" in result.stdout and "No usable Python" not in result.stdout

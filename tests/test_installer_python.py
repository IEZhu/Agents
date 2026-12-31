"""How setup chooses Python: a usable one of the system's, else a private download (#200)."""
from collections import namedtuple
import hashlib
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tarfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
VersionInfo = namedtuple("VersionInfo", "major minor micro releaselevel serial")


@pytest.mark.parametrize("version,state", [((2, 7), "version"), ((3, 10), "version"), ((3, 11), "ok"),
                                           ((3, 14), "ok"), ((3, 15), "version")])
def test_windows_version_helper(version, state, monkeypatch, capsys):
    """It names an unsupported version too: init_repo.bat tells the user why that Python does not fit."""
    with monkeypatch.context() as patch:
        patch.setattr(sys, "version_info", VersionInfo(*version, 0, "final", 0))
        patch.setattr(sys, "argv", ["check_version.py", "3.11", "3.14"])
        runpy.run_path(str(ROOT / "scripts/_helpers/check_version.py"))
    assert capsys.readouterr().out == f"{state} {version[0]}.{version[1]}\n"


def test_windows_accepts_the_same_versions():
    """init_repo.bat cannot source python_bootstrap.sh, so it carries the range itself."""
    batch = (ROOT / "scripts/init_repo.bat").read_text(encoding="utf-8")
    helper = (ROOT / "scripts/_helpers/python_bootstrap.sh").read_text(encoding="utf-8")
    for name in ("PYTHON_MIN_VERSION", "PYTHON_MAX_VERSION"):
        unix = re.findall(rf'^{name}="(3\.\d+)"$', helper, re.MULTILINE)
        assert len(unix) == 1 and re.findall(rf'^set "{name}=(.*)"$', batch, re.MULTILINE) == unix


# Answers like a Python of version $VERSION, with the modules named in $WITHOUT missing: the
# installer's own probe runs, in this test's interpreter.
FAKE_PYTHON = f"""#!/bin/sh
[ "$1" = -c ] || {{ echo "unexpected-python $*" >> "$TEST_EVENTS"; exit 99; }}
exec "{sys.executable}" -c '
import collections, os, sys
parts = os.environ["@VERSION@"].split(".")
if not all(part.isdigit() for part in parts):
    print(os.environ["@VERSION@"])
    sys.exit("pip" in sys.argv[1])
info = collections.namedtuple("info", "major minor micro releaselevel serial")
sys.version_info = info(int(parts[0]), int(parts[1]), 0, "final", 0)
sys.modules["pip"] = sys
sys.modules.update(dict.fromkeys(os.environ.get("WITHOUT", "").split()))
sys.argv.pop(0)
exec(sys.argv[0])' "$2" "$3" "$4"
"""
needs_bash = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="requires bash on Unix")


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture
def tools(tmp_path):
    """A directory to use as the whole PATH: system commands without any Python and without curl."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for command in ("awk", "bash", "cat", "chmod", "cp", "cut", "dirname", "env", "git", "gzip", "id", "ln", "mkdir",
                    "mktemp", "rm", "sed", "sh", "sha256sum", "shasum", "sort", "tail", "tar", "uname", "xargs"):
        if found := shutil.which(command):
            (directory / command).symlink_to(found)
    return directory


def choosing_python(text):
    """The lines that install.sh and python_bootstrap.sh share."""
    start = text.index("# >>> choosing Python")
    return text[start:text.index("# <<< choosing Python <<<")]


def test_both_scripts_choose_python_with_the_same_lines():
    """install.sh runs before a clone exists, so it carries a copy instead of sourcing the helper."""
    helper = (ROOT / "scripts/_helpers/python_bootstrap.sh").read_text(encoding="utf-8")
    assert choosing_python((ROOT / "install.sh").read_text(encoding="utf-8")) == choosing_python(helper)


@pytest.fixture
def helper(tmp_path, tools):
    """Run a snippet with python_bootstrap.sh sourced and only ``tools`` on PATH."""
    def run(snippet, **environment):
        script = f'set -euo pipefail\n. "{ROOT}/scripts/_helpers/python_bootstrap.sh"\nROOT="{tmp_path}"\n{snippet}'
        return subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True, timeout=60,
                              cwd=tmp_path, env={"PATH": str(tools), "HOME": str(tmp_path), **environment})
    return run


FIND = 'if find_any_python "$ROOT"; then echo "found:$FOUND_PYTHON"; else echo "problem:$PYTHON_PROBLEM"; fi'


@needs_bash
@pytest.mark.parametrize("version,usable", [("3.9", False), ("3.10", False), ("3.11", True), ("3.14", True),
                                            ("3.15", False)])
def test_python_must_be_in_the_supported_range(helper, tools, version, usable):
    """3.15 is refused too: onnxruntime publishes no build for it, so pip would fail later."""
    executable(tools / "python3", FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    result = helper(FIND, VERSION=version)
    expected = "found:python3" if usable else f"problem:python3 is version {version}, not 3.11 to 3.14"
    assert result.stdout.strip() == expected, result.stderr


@needs_bash
@pytest.mark.parametrize("missing", ["ensurepip", "venv"])
def test_a_python_without_venv_support_is_named_with_its_package(helper, tools, missing):
    """Debian and Ubuntu move ensurepip into python3-venv; the message says so before anything is created."""
    executable(tools / "python3", FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    result = helper(FIND, VERSION="3.12", WITHOUT=missing)
    assert result.stdout.startswith("problem:python3 (3.12) cannot create virtual environments"), result.stderr
    if Path("/etc/debian_version").exists():
        assert "apt install python3-venv" in result.stdout


@needs_bash
def test_a_newer_command_is_taken_when_python3_is_too_old(helper, tools):
    executable(tools / "python3", FAKE_PYTHON.replace("@VERSION@", "OLD"))
    executable(tools / "python3.12", FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    assert helper(FIND, OLD="3.9", VERSION="3.12").stdout.strip() == "found:python3.12"


@needs_bash
def test_a_broken_command_is_skipped_and_named(helper, tools):
    executable(tools / "python3", "#!/bin/sh\necho 'pyenv: no version is set' >&2\nexit 127\n")
    assert helper(FIND).stdout.strip() == "problem:python3 does not run"
    assert "Python was not found" in helper(f'PATH=/nonexistent\n{FIND}').stdout


@needs_bash
def test_the_private_python_of_an_earlier_setup_is_found(helper, tools, tmp_path):
    executable(tools / "python3", FAKE_PYTHON.replace("@VERSION@", "OLD"))
    private = executable(tmp_path / ".tools/python/cpython-3.13.18-linux-x86_64-gnu/bin/python3",
                         FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    assert helper(FIND, OLD="3.9", VERSION="3.13").stdout.strip() == f"found:{private}"


@needs_bash
def test_an_active_environment_of_the_installation_makes_no_new_one(helper, tmp_path):
    """Setup may remove that environment before it creates the next, and its Python with it."""
    executable(tmp_path / ".venv/bin/python3", FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    assert helper(f'PATH="$ROOT/.venv/bin:$PATH"\n{FIND}', VERSION="3.13").stdout.strip() == "problem:Python was not found"


@needs_bash
@pytest.mark.parametrize("environment", [".venvs/py312-0123456789ab", "../elsewhere"])
@pytest.mark.parametrize("named", ["$ROOT", "$ROOT/", "$ROOT/link", "."])
def test_the_systems_python_is_found_behind_an_active_environment(helper, tools, tmp_path, tmp_path_factory, named,
                                                                  environment):
    """The environment has a command of each name, so the system's Python of the same version was not
    found, and setup downloaded one. Another way to write the directory's name let the environment through,
    and so did an environment that .venv links to outside the installation (CodeRabbit on #1208)."""
    if environment == "../elsewhere":
        environment = str(tmp_path_factory.mktemp("elsewhere"))
    for command in ("python3", "python3.12"):
        executable(tmp_path / environment / "bin" / command, FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    (tmp_path / ".venv").symlink_to(environment)
    (tmp_path / "link").symlink_to(tmp_path)
    executable(tools / "python3.12", FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    result = helper(f'PATH="$ROOT/.venv/bin:$PATH"\n{FIND}'.replace('find_any_python "$ROOT"', f'find_any_python "{named}"'),
                    VERSION="3.12")
    assert result.stdout.strip() == f"found:{tools}/python3.12", result.stderr


@needs_bash
@pytest.mark.parametrize("version,without,usable", [("3.10", "", False), ("3.11", "", True), ("3.14", "", True),
                                                    ("3.15", "", False), ("3.13", "pip", True),
                                                    ("3.13", "pip ensurepip", False)])
def test_an_environment_can_stay_when_its_python_is_supported_and_has_or_makes_pip(helper, tmp_path, version, without, usable):
    executable(tmp_path / "environment/bin/python", FAKE_PYTHON.replace("@VERSION@", "VERSION"))
    (tmp_path / "environment/bin/activate").touch()
    asked = 'venv_usable "$ROOT/environment" && echo yes || echo no'
    result = helper(asked, VERSION=version, WITHOUT=without)
    assert result.stdout.strip() == ("yes" if usable else "no"), result.stderr
    (tmp_path / "environment/bin/activate").unlink()  # venv stopped before it wrote this file, its last
    assert helper(asked, VERSION=version, WITHOUT=without).stdout.strip() == "no"


@pytest.fixture
def platform(tools):
    """uname answers with $SYSTEM and $MACHINE."""
    (tools / "uname").unlink()
    executable(tools / "uname", '#!/bin/sh\n[ "$1" = -s ] && echo "$SYSTEM" || echo "$MACHINE"\n')


@needs_bash
@pytest.mark.parametrize("system,machine", [("Darwin", "x86_64"), ("Linux", "riscv64"), ("FreeBSD", "amd64")])
def test_a_platform_without_onnxruntime_is_named(helper, platform, system, machine):
    """Another Python would not help there, so nothing advises to install one."""
    result = helper("platform_problem", SYSTEM=system, MACHINE=machine)
    assert result.stdout.startswith(f"{system} on {machine} is not supported: onnxruntime"), result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple's /usr/bin/python3")
def test_apples_placeholder_is_never_run_without_the_command_line_tools(helper, tools):
    """Running it would open a dialog; xcode-select says whether the tools are there."""
    executable(tools / "xcode-select", "#!/bin/sh\nexit 2\n")
    result = helper(f'PATH="$PATH:/usr/bin:/bin"\n{FIND}')
    assert result.stdout.strip() == "problem:python3 needs Apple's Command Line Tools, which are not installed"


# A uv that records how it was called and "installs" a Python that answers as version 3.13.
FAKE_UV = """#!/bin/sh
echo "$*" > "$TEST_EVENTS"
env | grep '^UV_' | sort >> "$TEST_EVENTS"
target="$UV_PYTHON_INSTALL_DIR/cpython-3.13.18-test/bin"
mkdir -p "$target" && cp "$FAKE_PRIVATE_PYTHON" "$target/python3"
"""


@pytest.fixture
def download(tmp_path, tools, helper):
    """install_private_python with a curl that copies a local archive, and the sum it must have."""
    payload = tmp_path / "payload"
    executable(payload / "uv-test/uv", FAKE_UV)
    archive = tmp_path / "uv.tar.gz"
    with tarfile.open(archive, "w:gz") as packed:
        packed.add(payload / "uv-test", "uv-test")
    executable(tools / "curl", '#!/bin/sh\necho "$*" > "$TEST_EVENTS.curl"\n'
                               'while [ "$1" != -o ]; do shift; done\ncp "$ARCHIVE" "$2"\n')
    for command in ("grep", "sort"):
        if not (tools / command).exists():
            (tools / command).symlink_to(shutil.which(command))
    fake = executable(tmp_path / "private-python", FAKE_PYTHON.replace("@VERSION@", "VERSION"))

    def run(expected=None, **environment):
        expected = expected or hashlib.sha256(archive.read_bytes()).hexdigest()
        snippet = (f'uv_archive() {{ echo "uv-test {expected}"; }}\n'
                   'if install_private_python "$ROOT"; then echo "found:$FOUND_PYTHON"; else echo failed; fi')
        return helper(snippet, ARCHIVE=str(archive), FAKE_PRIVATE_PYTHON=str(fake), VERSION="3.13",
                      TEST_EVENTS=str(tmp_path / "events"), **environment)
    return run


@needs_bash
def test_the_private_python_comes_from_the_checked_archive(download, tmp_path):
    """The caller's uv settings cannot point the download at another list of builds, which would
    bring its own checksums, or forbid it; uv itself does not stay."""
    result = download(UV_PYTHON_DOWNLOADS_JSON_URL="https://example.com/list.json", UV_PYTHON_DOWNLOADS="never",
                      UV_NO_MANAGED_PYTHON="1", UV_PYTHON_PREFERENCE="only-system")
    python = tmp_path / ".tools/python/cpython-3.13.18-test/bin/python3"
    assert result.stdout.strip() == f"found:{python}", result.stderr
    called, *settings = (tmp_path / "events").read_text().splitlines()
    assert called == "--no-config --no-cache python install --no-bin 3.13.18"
    assert settings == ["UV_PYTHON_DOWNLOADS=manual", f"UV_PYTHON_INSTALL_DIR={tmp_path}/.tools/python"]
    assert "https://github.com/astral-sh/uv/releases/download/" in (tmp_path / "events.curl").read_text()
    assert [path.name for path in (tmp_path / ".tools").iterdir()] == ["python"]


@needs_bash
def test_an_archive_with_another_sha256_is_deleted_before_anything_runs(download, tmp_path):
    result = download(expected="0" * 64)
    assert result.stdout.strip() == "failed"
    assert "expected " + "0" * 64 in result.stderr
    assert not (tmp_path / "events").exists(), "the unchecked uv ran"
    assert list((tmp_path / ".tools").iterdir()) == []


@needs_bash
def test_a_failed_download_says_so_and_removes_only_its_own_files(download, tools, tmp_path):
    """The other directory may belong to a setup that runs at the same time."""
    other = executable(tmp_path / ".tools/.download.a1B2c3/uv.tar.gz", "another setup's download\n")
    executable(tools / "curl", "#!/bin/sh\nexit 22\n")
    result = download()
    assert result.stdout.strip() == "failed" and "could not download https://" in result.stderr
    assert list((tmp_path / ".tools").iterdir()) == [other.parent]


@needs_bash
def test_an_interrupted_download_leaves_nothing(download, tools, tmp_path):
    executable(tools / "curl", '#!/bin/sh\nkill -TERM "$PPID"\nexit 0\n')
    result = download()
    assert result.stdout.strip() == "failed" and result.stderr == ""
    assert list((tmp_path / ".tools").iterdir()) == []


@needs_bash
def test_the_pins_are_complete(helper, platform):
    """A full SHA-256 for each platform that platform_problem lets through, and a Python in the range."""
    sums = set()
    for system, machine in (("Linux", "x86_64"), ("Linux", "aarch64"), ("Darwin", "arm64")):
        result = helper('echo "[$(platform_problem)]"; uv_archive', SYSTEM=system, MACHINE=machine)
        problem, archive = result.stdout.splitlines()
        name, checksum = archive.split()
        assert problem == "[]" and name.startswith("uv-") and len(checksum) == 64
        sums.add(checksum)
    assert len(sums) == 3
    versions = helper('echo "$PYTHON_MIN_VERSION $PRIVATE_PYTHON_VERSION $PYTHON_MAX_VERSION"').stdout.split()
    low, private, high = ([int(part) for part in version.split(".")] for version in versions)
    assert low <= private[:2] <= high


@needs_bash
def test_a_missing_curl_is_named(helper):
    assert "downloading a private Python needs: curl" in helper("private_python_problem").stdout


@pytest.fixture
def run_installer(tmp_path, tools):
    """Run the real Unix setup with fake interpreters; activation ends it."""
    if not shutil.which("bash") or sys.platform == "win32":
        pytest.skip("bash is required for the Unix installer")
    for script in ("scripts/init_repo.sh", "scripts/_helpers/python_bootstrap.sh"):
        (tmp_path / script).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / script, tmp_path / script)
    events = tmp_path / "events"
    executable(tools / "python3", FAKE_PYTHON.replace("@VERSION@", "SYSTEM_VERSION"))
    executable(tmp_path / ".venv/bin/python",
               FAKE_PYTHON.replace("@VERSION@", "VENV_VERSION"))
    executable(tools / "pip", '#!/bin/sh\necho pip >> "$TEST_EVENTS"\nexit 99\n')
    (tmp_path / ".venv/bin/activate").write_text('echo activated >> "$TEST_EVENTS"\nexit 77\n')

    def run(system_version, venv_version, *arguments, answers="N\n", **environment):
        """Return the output and the events; setup never gets past activation."""
        result = subprocess.run(
            [shutil.which("bash"), str(tmp_path / "scripts/init_repo.sh"), "--skip-env", "--skip-index", "--skip-mcp",
             *arguments], cwd=tmp_path, input=answers, text=True, capture_output=True, timeout=60,
            env={"PATH": str(tools), "SYSTEM_VERSION": system_version, "VENV_VERSION": venv_version,
                 "TEST_EVENTS": str(events), **environment},
        )
        return result, events.read_text().splitlines() if events.exists() else []

    return run


def test_unix_without_a_usable_python_or_a_download_says_what_to_install(run_installer):
    """No curl here, so nothing can be downloaded: a plain message instead of the FATAL report."""
    result, events = run_installer("3.10", "3.10", "--yes")
    assert result.returncode == 1
    assert "python3 is version 3.10, not 3.11 to 3.14" in result.stdout
    assert "Install Python 3.11 to 3.14 and rerun setup (downloading a private Python needs: curl)" in result.stdout
    assert "FATAL" not in result.stdout + result.stderr and events == []


@pytest.mark.parametrize("answers", ["n\n", ""], ids=["no", "end-of-input"])
def test_unix_asks_before_it_downloads_a_python(run_installer, tools, answers):
    """Without --yes nothing is downloaded on a refusal or without an answer."""
    executable(tools / "curl", '#!/bin/sh\necho curl >> "$TEST_EVENTS"\nexit 22\n')
    result, events = run_installer("3.10", "3.10", answers=answers)
    assert result.returncode == 1 and events == []
    assert "Install Python 3.11 to 3.14 and rerun setup" in result.stdout


def test_unix_reports_a_failed_download_without_the_issue_form(run_installer, tools, tmp_path):
    executable(tools / "curl", '#!/bin/sh\necho curl >> "$TEST_EVENTS"\nexit 22\n')
    result, events = run_installer("3.10", "3.10", "--yes")
    if "is not supported" in result.stdout:
        pytest.skip("no private Python for this platform")
    assert result.returncode == 1 and events == ["curl"]
    assert "The private Python was not installed" in result.stdout
    assert "FATAL" not in result.stdout + result.stderr


@pytest.mark.parametrize("venv_version", ["3.10", "3.15", "unknown", "", "invalid"])
def test_unix_rejects_reuse_of_unsupported_venv(run_installer, venv_version):
    """Declining recreation must not activate an old or unverifiable venv."""
    result, events = run_installer("3.11", venv_version)
    assert result.returncode == 1
    assert "3.11" in result.stdout
    if not venv_version.startswith("3."):
        assert "Could not verify existing virtual environment Python version" in result.stdout
    assert events == []


def test_unix_supported_venv_reaches_activation(run_installer):
    """A supported venv reaches activation, which stops this focused test early. pip3 is not asked for."""
    result, events = run_installer("3.11", "3.11")
    assert result.returncode == 77, result.stdout + result.stderr
    assert events == ["activated"]


def test_unix_replaces_an_environment_that_is_too_new(run_installer, tmp_path):
    """An older setup accepted Python 3.15 and stopped at onnxruntime; its .venv must not stop this one."""
    result, events = run_installer("3.13", "3.15", "--yes")
    assert events[0] == f"unexpected-python -m venv {tmp_path}/.venv", result.stdout + result.stderr
    assert not (tmp_path / ".venv").exists()


@pytest.mark.parametrize("arguments,answers", [(("--yes",), ""), ((), "y\n"), ((), "\n")], ids=["--yes", "yes", "default-no"])
def test_unix_never_keeps_an_environment_that_an_interrupted_setup_left(run_installer, tmp_path, arguments, answers):
    """`python -m venv` writes the activation last, after it installed pip, which takes seconds. A rerun with
    --yes used to keep such an environment and to stop at its activation, each time."""
    (tmp_path / ".venv/bin/activate").unlink()
    result, events = run_installer("3.13", "3.13", *arguments, answers=answers)
    assert "an earlier setup stopped while it was being made" in result.stdout, result.stderr
    if answers == "\n":
        assert result.returncode == 1 and events == [] and "choose to recreate it" in result.stdout + result.stderr
        assert "FATAL" not in result.stdout + result.stderr
    else:
        assert events[0] == f"unexpected-python -m venv {tmp_path}/.venv", result.stdout + result.stderr


def test_unix_keeps_a_working_environment_when_the_system_python_is_unusable(run_installer):
    """A rerun needs no other Python then, so it neither stops nor downloads one (no curl here)."""
    result, events = run_installer("3.15", "3.12", "--yes")
    assert result.returncode == 77, result.stdout + result.stderr
    assert events == ["activated"] and "python3 is version 3.15, not 3.11 to 3.14" in result.stdout


def test_unix_gives_the_only_usable_environment_the_pip_it_lacks(run_installer, tmp_path):
    """`uv venv` makes environments without pip. Setup needs no download (no curl here) to keep one."""
    executable(tmp_path / ".venv/bin/python", FAKE_PYTHON.replace("@VERSION@", "VENV_VERSION").replace(
        '[ "$1" = -c ]', '[ "$2" != ensurepip ] || { echo "$*" >> "$TEST_EVENTS"; exit 0; }\n[ "$1" = -c ]'))
    result, events = run_installer("3.15", "3.12", "--yes", WITHOUT="pip")
    assert result.returncode == 77, result.stdout + result.stderr
    assert events == ["-m ensurepip --default-pip", "activated"]


def test_unix_keeps_the_environment_until_there_is_a_python_for_the_next(run_installer, tmp_path):
    """Asked to recreate the only usable Python's environment, setup needs another Python first."""
    result, events = run_installer("3.15", "3.12", answers="y\n")
    assert result.returncode == 1 and events == []
    assert "downloading a private Python needs: curl" in result.stdout
    assert (tmp_path / ".venv/bin/python").exists()

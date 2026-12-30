"""init_repo.sh's virtual environment step with a .venv link (#181).

Auto-update makes ``.venv`` a link to an environment under ``.venvs``. The real step
of ``scripts/init_repo.sh`` runs here with stub helpers and a fake interpreter:
whatever happens to the link, the environment it points at survives.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not BASH, reason="requires bash on Unix")
ENVIRONMENT = "py313-0123456789ab"
FAKE_PYTHON = """#!/bin/sh
# -c prints the version; -m venv PATH makes a minimal environment there.
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
    mkdir -p "$3/bin" && cp "$0" "$3/bin/python" && : > "$3/pyvenv.cfg" && echo "fresh" > "$3/created"
    : > "$3/bin/activate"
    exit 0
fi
echo 3.13
"""


@pytest.mark.parametrize("script", ["scripts/init_repo.sh", "scripts/uninstall.sh"])
def test_the_scripts_start_under_an_exported_cdpath(script, tmp_path):
    """cd prints the directory it finds through CDPATH, so a script named by a relative path read its own
    folder twice and found none of its files."""
    result = subprocess.run([BASH, script, "--help"], cwd=ROOT, capture_output=True, text=True, timeout=60,
                            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CDPATH": "."})
    assert result.returncode == 0, result.stderr


def venv_step():
    source = (ROOT / "scripts/init_repo.sh").read_text(encoding="utf-8")
    start = source.index("SKIP_INSTALL=false\n")
    return source[start:source.index("# Activate venv", start)]


def run_step(root, *, assume_yes, answer=""):
    fake = root / "fake-python"
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    script = "\n".join([
        "set -e",
        "print_header() { :; }; print_step() { :; }; print_success() { :; }; print_warn() { :; }",
        "print_error() { echo \"$*\" >&2; }",
        "get_python_version() { echo 3.13; }",
        "version_gte() { return 0; }",
        'PYTHON_MIN_VERSION="3.11"; PYTHON_MAX_VERSION="3.14"',
        f'VENV_PATH="{root}/.venv"',
        f'SELECTED_PYTHON="{fake}"',
        f"ASSUME_YES={'true' if assume_yes else 'false'}",
        venv_step(),
        'echo "SKIP_INSTALL=$SKIP_INSTALL"',
    ])
    return subprocess.run([BASH, "-c", script], input=answer, capture_output=True, text=True, timeout=60)


@pytest.fixture
def root(tmp_path):
    """An installation whose .venv links to the active environment under .venvs."""
    environment = tmp_path / ".venvs" / ENVIRONMENT
    (environment / "bin").mkdir(parents=True)
    python = environment / "bin/python"
    python.write_text(FAKE_PYTHON)
    python.chmod(0o755)
    (environment / "pyvenv.cfg").write_text("version = 3.13.1\n")
    (environment / "bin/activate").touch()
    os.symlink(os.path.join(".venvs", ENVIRONMENT), tmp_path / ".venv", target_is_directory=True)
    return tmp_path


def test_a_working_link_is_reused_and_its_environment_refreshed(root):
    result = run_step(root, assume_yes=True)
    assert result.returncode == 0, result.stderr
    assert "SKIP_INSTALL=false" in result.stdout  # --yes refreshes the dependencies, in the active environment
    assert (root / ".venv").is_symlink() and os.readlink(root / ".venv") == os.path.join(".venvs", ENVIRONMENT)


def test_a_dangling_link_is_replaced_by_a_new_environment(root):
    os.unlink(root / ".venv")
    os.symlink(os.path.join(".venvs", "py313-gone00000000"), root / ".venv", target_is_directory=True)
    result = run_step(root, assume_yes=True)
    assert result.returncode == 0, result.stderr
    assert not (root / ".venv").is_symlink() and (root / ".venv/created").read_text() == "fresh\n"
    assert (root / ".venvs" / ENVIRONMENT / "pyvenv.cfg").exists()


def test_recreating_removes_only_the_link(root):
    result = run_step(root, assume_yes=False, answer="y\n")
    assert result.returncode == 0, result.stderr
    assert not (root / ".venv").is_symlink() and (root / ".venv/created").read_text() == "fresh\n"
    assert (root / ".venvs" / ENVIRONMENT / "pyvenv.cfg").read_text() == "version = 3.13.1\n"


def test_an_environment_without_pip_is_made_again(root):
    """`python -m venv` without ensurepip leaves such a .venv behind (#200): its Python runs, but pip is missing."""
    python = root / ".venvs" / ENVIRONMENT / "bin/python"
    python.write_text(FAKE_PYTHON.replace("echo 3.13", 'case "$2" in "import pip"|ensurepip) exit 1; esac\necho 3.13'))
    result = run_step(root, assume_yes=True)
    assert result.returncode == 0, result.stderr
    assert not (root / ".venv").is_symlink() and (root / ".venv/created").read_text() == "fresh\n"


def test_an_environment_that_can_install_pip_keeps_its_packages(root):
    """`uv venv` makes environments without pip; what was installed there stays."""
    python = root / ".venvs" / ENVIRONMENT / "bin/python"
    python.write_text(FAKE_PYTHON.replace("echo 3.13", f"""case "$2" in
    "import pip") exit 1 ;;
    ensurepip) echo "$*" > "{root}/ensured"; exit 0 ;;
esac
echo 3.13"""))
    result = run_step(root, assume_yes=True)
    assert result.returncode == 0, result.stderr
    assert (root / ".venv").is_symlink() and (root / "ensured").read_text() == "-m ensurepip --default-pip\n"


def test_a_new_environment_is_marked_until_its_packages_are_complete(root):
    """Setup can stop before pip starts. A rerun that keeps the environment, the default, then has to install
    the packages; it used to skip them and to end with a missing module."""
    assert run_step(root, assume_yes=False, answer="y\n").returncode == 0
    assert (root / ".venv/pip.log").exists()
    result = run_step(root, assume_yes=False, answer="\n")
    assert result.returncode == 0 and "SKIP_INSTALL=false" in result.stdout, result.stderr


# The environment's Python as pip: another pip on PATH must not be asked.
FAKE_PIP = """#!/bin/sh
[ "$1" = -c ] && { [ -z "$NO_PIP" ] || [ -e "{root}/ensured" ]; exit $?; }
[ "$1 $2" = "-m ensurepip" ] && { echo "$*" > "{root}/ensured"; exit 0; }
[ "$1 $2" = "-m pip" ] || exit 98
shift 2
echo "pip $*" >> "{root}/pip-calls"
echo "Collecting wheel-of-the-day"
echo "Looking in indexes: for $2"
[ -z "$PIP_FAILS_ON" ] && exit 0
case "$*" in *"$PIP_FAILS_ON"*) echo "$PIP_SAYS" >&2; exit 2 ;; esac
"""


def dependency_step():
    source = (ROOT / "scripts/init_repo.sh").read_text(encoding="utf-8")
    start = source.index("# Runs pip in the virtual environment")
    return source[start:source.index("# An earlier install pinned", start)]


@pytest.fixture(params=dict.fromkeys((BASH, "/bin/bash")))
def install_packages(root, request):
    """Runs the real dependency step with a fake pip, under the bash on PATH and under the system's:
    on macOS that is bash 3.2, whose ERR trap ignores a failed pipeline."""
    if not request.param or not os.path.exists(request.param):
        pytest.skip("no such bash here")
    systems = root / "bin/pip"
    systems.parent.mkdir()
    systems.write_text("#!/bin/sh\necho 'error: externally-managed-environment' >&2\nexit 1\n")
    systems.chmod(0o755)
    (root / ".venv/bin/python").write_text(FAKE_PIP.replace("{root}", str(root)))

    def run(fails_on="", says="", log=root / ".venv/pip.log", **environment):
        script = "\n".join([
            "set -e; set -o errtrace; set -o pipefail",
            "trap 'echo FATAL >&2; exit 9' ERR",
            "print_header() { :; }; print_step() { :; }; print_success() { echo \"$*\"; }",
            "print_error() { echo \"$*\" >&2; }",
            f'VENV_PATH="{root}/.venv"; PIP_LOG="{log}"; REPO_ROOT="{root}"; SKIP_INSTALL=false',
            dependency_step(),
            "echo went on",
        ])
        return subprocess.run([request.param, "-c", script], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": f"{systems.parent}:{os.environ['PATH']}",
                                   "PIP_FAILS_ON": fails_on, "PIP_SAYS": says, **environment})

    return run


@pytest.mark.parametrize("fails_on", ["--upgrade", "-r "])
def test_a_failed_pip_ends_setup_with_its_own_error(install_packages, root, fails_on):
    result = install_packages(fails_on, "ERROR: No matching distribution found for onnxruntime")
    assert result.returncode == 1 and "went on" not in result.stdout and "installed" not in result.stdout
    assert "ERROR: No matching distribution found for onnxruntime" in result.stderr
    assert "run the same command again; it continues" in result.stderr and "FATAL" not in result.stderr
    log = root / ".venv/pip.log"
    assert str(log) in result.stderr and "Collecting wheel-of-the-day" in log.read_text()


def test_an_environment_that_lost_its_pip_gets_it_back(install_packages, root):
    """An upgrade of pip that was interrupted leaves the environment without the command. The system's pip,
    the next one on PATH, then refused, or installed the packages outside the environment."""
    result = install_packages(NO_PIP="1")
    assert result.returncode == 0, result.stderr
    assert (root / "ensured").read_text() == "-m ensurepip --default-pip\n"
    assert (root / "pip-calls").read_text().splitlines() == [
        "pip install --upgrade pip", f"pip install -r {root}/requirements.txt"]


def test_a_pip_that_dies_without_an_error_line_shows_its_last_output(install_packages):
    result = install_packages("-r ", "Killed")
    assert result.returncode == 1 and "Killed" in result.stderr


def test_a_failed_pip_without_a_log_still_says_what_to_do(install_packages, root):
    """A full disk, one of the causes setup names, can leave no log to quote. Without it a run that
    keeps the environment skips the packages (the test at the end of this file), unless it has --yes."""
    result = install_packages("--upgrade", "ERROR: No space left on device", log=root / "gone/pip.log")
    assert result.returncode == 1 and "FATAL" not in result.stderr
    assert "ERROR: No space left on device" in result.stdout
    assert "a full disk is the cause" in result.stderr
    assert "run the same command again, with --yes if it had none" in result.stderr


def test_installed_packages_leave_no_log(install_packages, root):
    """The upgrade of pip shows every line; the requirements only their package lines."""
    result = install_packages()
    assert result.returncode == 0 and "went on" in result.stdout, result.stderr
    shown = [line for line in result.stdout.splitlines() if line.startswith("    ")]
    assert shown == ["    Collecting wheel-of-the-day", "    Looking in indexes: for --upgrade",
                     "    Collecting wheel-of-the-day"]
    assert result.stderr == "" and not (root / ".venv/pip.log").exists()


@pytest.mark.parametrize("unfinished, skipped", [(True, "false"), (False, "true")])
def test_keeping_an_environment_still_finishes_its_packages(root, unfinished, skipped):
    """The default answer keeps the environment; one whose pip failed needs its packages all the same."""
    if unfinished:
        (root / ".venv/pip.log").write_text("ERROR: no network\n")
    result = run_step(root, assume_yes=False, answer="\n")
    assert result.returncode == 0 and f"SKIP_INSTALL={skipped}" in result.stdout, result.stderr

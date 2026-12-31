"""Exercise install.sh and init_repo.sh's --yes helpers against disposable directories."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not BASH, reason="requires bash on Unix")


def hermetic_environment(**overrides) -> dict:
    """This process's environment without what steers the installers, git or Python in a test:
    an Agents-Core variable of the developer's (AGENTS_USER_FLOWS_DIR would point the real sync
    step at their library), GIT_* and PYTHON*. ``overrides`` come last."""
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("AGENTS_", "GIT_", "PYTHON")) and key not in {"VIRTUAL_ENV", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA"}}
    return {**environment, **overrides}


def git(*args, cwd=None):
    """git for fixtures, without the developer's or the system's configuration: nothing such as
    maintenance or an fsmonitor writes into a repository after the command returns. The C locale
    keeps git's messages untranslated, since a test matches them in English."""
    environment = hermetic_environment(LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    # Git 2.54 repacks in the background after a commit by default, under a clone that reads the objects.
    result = subprocess.run(["git", "-c", "maintenance.auto=false",
                             "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                            cwd=cwd, capture_output=True, text=True, env=environment)
    if result.returncode != 0:  # CalledProcessError's message would leave git's own words out (#666)
        pytest.fail(f"git {' '.join(args)} in {cwd} exited {result.returncode}:\n{result.stderr}")


@pytest.fixture
def upstream(tmp_path):
    """A local repo whose scripts/init_repo.sh only records its arguments."""
    repo = tmp_path / "upstream"
    (repo / "scripts").mkdir(parents=True)
    stub = repo / "scripts/init_repo.sh"
    stub.write_text('#!/usr/bin/env bash\necho "init:$*" > "$(dirname "$0")/../ran.txt"\n')
    stub.chmod(0o755)
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    return repo


def run_install(tmp_path, upstream, *args, extra_env=None, path=None):
    env = hermetic_environment(HOME=str(tmp_path / "home"), AGENTS_REPO_URL=str(upstream), AGENTS_ASSUME_YES="1",
                               GIT_CONFIG_NOSYSTEM="1")
    env.update(extra_env or {})
    if path is not None:
        env["PATH"] = path
    (tmp_path / "home").mkdir(exist_ok=True)
    # A new session has no controlling terminal: install.sh cannot prompt on /dev/tty, even when
    # the test runs in a developer's terminal and a test leaves AGENTS_ASSUME_YES out. The test's
    # own directory as cwd: a directory another test left the process in may be gone (#666).
    return subprocess.run([BASH, str(ROOT / "install.sh"), *args], env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, start_new_session=True, timeout=300, cwd=tmp_path)


def test_fresh_clone_runs_init_with_yes(tmp_path, upstream):
    result = run_install(tmp_path, upstream, "--skip-index")
    assert result.returncode == 0, result.stderr
    ran = tmp_path / "home/.agents-core/ran.txt"
    assert ran.read_text().strip() == "init:--yes --skip-index"


def test_agents_home_override(tmp_path, upstream):
    target = tmp_path / "custom"
    result = run_install(tmp_path, upstream, extra_env={"AGENTS_HOME": str(target)})
    assert result.returncode == 0, result.stderr
    assert (target / "ran.txt").exists()


def test_update_fast_forwards(tmp_path, upstream):
    assert run_install(tmp_path, upstream).returncode == 0
    (upstream / "new.txt").write_text("x")
    git("add", "-A", cwd=upstream)
    git("commit", "-q", "-m", "more", cwd=upstream)
    result = run_install(tmp_path, upstream)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "home/.agents-core/new.txt").exists()


def test_dirty_checkout_is_refused(tmp_path, upstream):
    assert run_install(tmp_path, upstream).returncode == 0
    (tmp_path / "home/.agents-core/scripts/init_repo.sh").write_text("dirty")
    result = run_install(tmp_path, upstream)
    assert result.returncode != 0
    assert "local changes" in result.stderr


def test_untracked_file_survives_update(tmp_path, upstream):
    assert run_install(tmp_path, upstream).returncode == 0
    checkout = tmp_path / "home/.agents-core"
    (checkout / "notes.txt").write_text("mine")
    (upstream / "new.txt").write_text("x")
    git("add", "-A", cwd=upstream)
    git("commit", "-q", "-m", "more", cwd=upstream)
    result = run_install(tmp_path, upstream)
    assert result.returncode == 0, result.stderr
    assert (checkout / "new.txt").exists()
    assert (checkout / "notes.txt").read_text() == "mine"


def test_non_checkout_directory_is_refused(tmp_path, upstream):
    target = tmp_path / "home/.agents-core"
    target.mkdir(parents=True)
    (target / "file").write_text("x")
    result = run_install(tmp_path, upstream)
    assert result.returncode != 0
    assert "not an Agents-Core checkout" in result.stderr


def test_unrelated_git_repo_is_refused_early(tmp_path, upstream):
    target = tmp_path / "home/.agents-core"
    target.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=target)
    result = run_install(tmp_path, upstream)
    assert result.returncode != 0
    assert "not an Agents-Core checkout" in result.stderr
    assert "Agents-Core installer" not in result.stdout


def test_inherited_git_dir_is_ignored(tmp_path, upstream):
    other = tmp_path / "other"
    other.mkdir()
    git("init", "-q", "-b", "main", cwd=other)
    result = run_install(tmp_path, upstream, extra_env={"GIT_DIR": str(other / ".git")})
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "home/.agents-core/ran.txt").exists()


def test_missing_git_fails_clearly(tmp_path, upstream):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = run_install(tmp_path, upstream, path=str(empty))
    assert result.returncode != 0
    assert "git is required" in result.stderr


@pytest.fixture
def binaries(tmp_path):
    """A directory to use as the whole PATH of install.sh: without git, Python and curl."""
    directory = tmp_path / "isolated-bin"
    directory.mkdir()
    for command in ("awk", "bash", "cat", "dirname", "gzip", "id", "tar", "uname"):
        (directory / command).symlink_to(shutil.which(command))
    return directory


def fake_df(directory, free_mb, mounts=("/",)):
    """df whose file system names contain a space; ``mounts``: every path below a mount is on it."""
    cases = "".join(f'    "{str(mount).rstrip("/")}"/*) mount="{mount}" ;;\n' for mount in mounts)
    (directory / "df").write_text(
        '#!/bin/sh\nfor path; do :; done\ncase "$path/" in\n' + cases + 'esac\n'
        'echo "Filesystem 1024-blocks Used Available Capacity Mounted on"\n'
        f'echo "map auto 99999999 1 {free_mb * 1024} 42% $mount"\n')
    (directory / "df").chmod(0o755)


def test_everything_missing_is_listed_at_once_before_the_clone(tmp_path, upstream, binaries):
    """One run names git, Python and the disk (#200); nothing is created."""
    fake_df(binaries, 5)
    result = run_install(tmp_path, upstream, path=str(binaries))
    assert result.returncode == 1 and result.stdout == ""
    problems = [line for line in result.stderr.splitlines() if line.startswith("  - ")]
    assert len(problems) == 3, result.stderr
    assert problems[0].startswith("  - git is required but was not found; to install it: ")
    assert problems[1].startswith("  - Python 3.11 to 3.14 is required: Python was not found; ")
    assert problems[2] == f"  - disk space: {tmp_path}/home/.agents-core needs about 2100 MB, and / has 5 MB free"
    assert "Nothing was downloaded or changed" in result.stderr
    assert not (tmp_path / "home/.agents-core").exists()


def test_an_unsupported_computer_is_named_even_with_a_usable_python(tmp_path, upstream, binaries):
    """On an Intel Mac, for one, pip would fail after the clone whatever Python is there."""
    (binaries / "uname").unlink()
    (binaries / "uname").write_text('#!/bin/sh\n[ "$1" = -s ] && echo Darwin || echo x86_64\n')
    (binaries / "uname").chmod(0o755)
    result = run_install(tmp_path, upstream, path=f"{binaries}{os.pathsep}{os.environ['PATH']}")
    assert result.returncode == 1 and "  - Darwin on x86_64 is not supported: onnxruntime" in result.stderr
    assert not (tmp_path / "home/.agents-core").exists()


@pytest.mark.parametrize("free_mb,arguments,expected", [
    (2100, [], []),
    (2099, [], ["needs about 2100 MB, and / has 2099 MB free"]),
    (1000, ["--skip-index"], []),
    (999, ["--skip-index"], ["needs about 1000 MB, and / has 999 MB free"]),
])
def test_the_disk_must_hold_the_installation_and_the_model(tmp_path, upstream, binaries, free_mb, arguments, expected):
    fake_df(binaries, free_mb)
    result = run_install(tmp_path, upstream, *arguments, path=str(binaries))
    found = [line for line in result.stderr.splitlines() if "disk space" in line]
    assert len(found) == len(expected) and all(part in line for part, line in zip(expected, found)), result.stderr


def test_a_model_cache_on_another_disk_is_counted_there(tmp_path, upstream, binaries):
    """Each disk needs only its own part, and a model that is already cached needs none."""
    cache = tmp_path / "other disk"
    cache.mkdir()
    fake_df(binaries, 1050, mounts=(cache, "/"))
    environment = {"FASTEMBED_CACHE_DIR": str(cache)}
    result = run_install(tmp_path, upstream, extra_env=environment, path=str(binaries))
    found = [line for line in result.stderr.splitlines() if "disk space" in line]
    assert len(found) == 1 and f"the embedding model in {cache} needs about 1100 MB" in found[0], result.stderr
    (cache / "local/microsoft--harrier-oss-v1-270m/0123").mkdir(parents=True)
    result = run_install(tmp_path, upstream, extra_env=environment, path=str(binaries))
    assert "disk space" not in result.stderr


def test_an_own_model_needs_no_room_for_a_download(tmp_path, upstream, binaries):
    """With AGENTS_MODEL_PATH the server reads that directory only and downloads no model."""
    fake_df(binaries, 1050)
    result = run_install(tmp_path, upstream, extra_env={"AGENTS_MODEL_PATH": "/models/own"}, path=str(binaries))
    assert "disk space" not in result.stderr
    result = run_install(tmp_path, upstream, extra_env={"AGENTS_MODEL_PATH": ""}, path=str(binaries))
    assert "needs about 2100 MB, and / has 1050 MB free" in result.stderr


def test_disks_whose_names_differ_after_a_space_are_two_disks(tmp_path, upstream, binaries):
    """Two external disks named "Work A" and "Work B" hold their own part each, not the sum."""
    disks = [tmp_path / "Work A", tmp_path / "Work B"]
    for disk in disks:
        disk.mkdir()
    fake_df(binaries, 1050, mounts=(*disks, "/"))
    result = run_install(tmp_path, upstream, path=str(binaries),
                         extra_env={"AGENTS_HOME": str(disks[0] / "core"), "FASTEMBED_CACHE_DIR": str(disks[1])})
    found = [line for line in result.stderr.splitlines() if "disk space" in line]
    assert len(found) == 1 and f"needs about 1100 MB, and {disks[1]} has 1050 MB free" in found[0], result.stderr


def test_an_update_asks_for_no_free_disk_space(tmp_path, upstream, binaries):
    assert run_install(tmp_path, upstream).returncode == 0
    fake_df(binaries, 5)
    result = run_install(tmp_path, upstream, path=f"{binaries}{os.pathsep}{os.environ['PATH']}")
    assert result.returncode == 0, result.stderr


def test_the_installer_says_which_python_it_will_use(tmp_path, upstream, binaries):
    for command in ("git", "rm", "mktemp"):
        (binaries / command).symlink_to(shutil.which(command))
    for command in ("curl", "sha256sum"):
        (binaries / command).write_text("#!/bin/sh\nexit 1\n")
        (binaries / command).chmod(0o755)
    (binaries / "python3").write_text("#!/bin/sh\necho version 3.9\n")
    (binaries / "python3").chmod(0o755)
    result = run_install(tmp_path, upstream, path=str(binaries))
    if "is not supported" in result.stderr:
        pytest.skip("no private Python for this platform")
    assert result.returncode == 0, result.stderr
    assert (f"  Python     : a private copy in {tmp_path}/home/.agents-core/.tools "
            "(python3 is version 3.9, not 3.11 to 3.14)") in result.stdout
    assert "  Python     : python3\n" in run_install(tmp_path, upstream, path=os.path.dirname(sys.executable) + os.pathsep
                                                    + os.environ["PATH"]).stdout


@pytest.mark.parametrize("kind", ["checkout", "unrelated"])
def test_nothing_in_the_chosen_directory_runs_before_the_user_agrees(tmp_path, upstream, binaries, kind):
    """AGENTS_HOME may name any directory. Its own Python is not even asked for its version."""
    for command in ("git", "ls"):
        (binaries / command).symlink_to(shutil.which(command))
    target = tmp_path / "home/.agents-core"
    if kind == "checkout":
        assert run_install(tmp_path, upstream).returncode == 0
    for python in (".venv/bin/python", ".tools/python/cpython-3.13.18-test/bin/python3"):
        (target / python).parent.mkdir(parents=True)
        (target / python).write_text(f'#!/bin/sh\necho "$0" >> "{tmp_path}/executed"\n')
        (target / python).chmod(0o755)
    env = hermetic_environment(HOME=str(tmp_path / "home"), AGENTS_REPO_URL=str(upstream), GIT_CONFIG_NOSYSTEM="1",
                               PATH=str(binaries))
    code, output = run_with_terminal([BASH, str(ROOT / "install.sh")], env, b"n\n", cwd=tmp_path)
    if "is not supported" in output:
        pytest.skip("no private Python for this platform")
    if kind == "checkout":
        assert code == 0 and "Aborted." in output, output
        assert f"the one already in {target}, or a private copy" in output
    else:
        assert code == 1 and "is not an Agents-Core checkout" in output, output
    assert not (tmp_path / "executed").exists()


TRANSCRIPT = 6000  # the terminal's last characters that a failure message carries

TERMINAL = r"""
import json, os, pty, select, sys, time
argv, typed, timeout = json.loads(sys.argv[1]), sys.argv[2].encode(), float(sys.argv[3])
pid, controller = pty.fork()
if pid == 0:  # the child: nothing but exec
    os.execv(argv[0], argv)
os.write(controller, typed)
output, deadline = b"", time.monotonic() + timeout
while time.monotonic() < deadline:
    if select.select([controller], [], [], 0.1)[0]:
        try:
            chunk = os.read(controller, 65536)
        except OSError:  # EIO: the child's side closed (Linux)
            chunk = b""
        output += chunk
        if not chunk:
            break
else:
    os.kill(pid, 9)
    timed_out = True
os.close(controller)
status = os.waitpid(pid, 0)[1]
print(json.dumps({"code": os.waitstatus_to_exitcode(status), "output": output.decode(errors="replace"),
                  "timed_out": "timed_out" in globals()}))
"""


def run_with_terminal(argv, env, typed: bytes, *, cwd, timeout=240):
    """Run ``argv`` in ``cwd`` as the leader of a new session whose controlling terminal is a
    pseudo-terminal, as a user's shell would: ``/dev/tty`` works, and ``typed`` waits in the
    terminal's input. A fresh, single-threaded Python forks it: forking this multi-threaded test
    process could deadlock. ``cwd`` has no default, so that no caller inherits the directory another
    test left this process in (#666); ``-I`` keeps a file a test left there from shadowing a module
    the wrapper imports."""
    result = subprocess.run([sys.executable, "-I", "-c", TERMINAL, json.dumps(argv), typed.decode(), str(timeout)],
                            env=env, capture_output=True, text=True, timeout=timeout + 30, start_new_session=True,
                            cwd=cwd)
    assert result.returncode == 0 and result.stdout, \
        f"the terminal wrapper exited {result.returncode}:\n{result.stderr[-TRANSCRIPT:]}"
    answer = json.loads(result.stdout)
    assert not answer["timed_out"], f"{argv} did not finish within {timeout} s:\n{answer['output'][-TRANSCRIPT:]}"
    return answer["code"], answer["output"]


def foreign_library_git(checkout):
    """A library repository without the Agents-Core marker; return its Git files' bytes."""
    library = checkout / "flows/.user"
    library.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=library)
    (library / "notes.md").write_text("mine")
    git("add", "-A", cwd=library)
    git("commit", "-q", "-m", "library", cwd=library)
    # The first installation now creates managed history. Remove its ownership
    # marker to model a foreign repository the following update must leave alone.
    git("config", "--unset", "agents-sync.managed", cwd=library)
    return lambda: {str(path.relative_to(library)): read_or_vanished(path)
                    for path in sorted((library / ".git").rglob("*")) if path.is_file()}


VANISHED = b"(vanished while it was read)"


def read_or_vanished(path):
    """A file's bytes, or VANISHED when something removed it after it was listed: a snapshot then
    names that file as rewritten instead of failing before any difference is shown (#666)."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return VANISHED


def test_a_snapshot_names_a_file_that_vanished_instead_of_failing(tmp_path):
    assert read_or_vanished(tmp_path / "gone") == VANISHED


def test_a_failing_fixture_git_shows_what_git_said(tmp_path):
    with pytest.raises(pytest.fail.Exception, match="is not a git command"):
        git("no-such-subcommand", cwd=tmp_path)


def test_fixture_git_runs_in_the_c_locale_whatever_the_caller_set(tmp_path, monkeypatch):
    """The test above matches git's English message; a machine without git's translations cannot
    show a translated one, so check the locale git() hands to git instead."""
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    passed = {}
    real_run = subprocess.run

    def recording_run(command, **kwargs):
        passed.update(kwargs["env"])
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    git("init", "-q", cwd=tmp_path)
    assert passed["LC_ALL"] == "C"


def changed_files(before: dict, after: dict) -> str:
    """Which files of a snapshot an update added, removed or rewrote, by name."""
    rewritten = sorted(name for name in before.keys() & after.keys() if before[name] != after[name])
    return (f"added {sorted(after.keys() - before.keys())}, removed {sorted(before.keys() - after.keys())}, "
            f"rewritten {rewritten}")


def test_changed_files_names_what_an_update_added_removed_and_rewrote():
    before = {"HEAD": b"ref", "index": b"one", "logs/HEAD": b"x"}
    after = {"HEAD": b"ref", "index": b"two", "ORIG_HEAD": b"y"}
    assert changed_files(before, after) == "added ['ORIG_HEAD'], removed ['logs/HEAD'], rewritten ['index']"


TOKEN = "ghp_OneLinerToken0123456789abcdef"
# Blanked so that the user's own never reach a test; AGENTS_ASSUME_YES stays, or install.sh would ask.
SYNC_VARIABLES = ("AGENTS_USER_SYNC_REPO", "AGENTS_USER_SYNC_REMOTE", "AGENTS_USER_SYNC_NAME",
                  "AGENTS_USER_SYNC_EMAIL", "AGENTS_USER_SYNC_LABEL", "AGENTS_GITHUB_TOKEN")


@pytest.fixture
def sync_upstream(tmp_path):
    """A repository whose init_repo.sh records its arguments and whether it got the GitHub token,
    then runs the real sync section of scripts/init_repo.sh with the real step (a copy of src)."""
    from tests.test_installer_sync import unix_section
    repo = tmp_path / "sync-upstream"
    shutil.copytree(ROOT / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "scripts").mkdir()
    stub = repo / "scripts/init_repo.sh"
    stub.write_text('#!/usr/bin/env bash\nhere="${0%/*}"\n'
                    'echo "init:$* token:${AGENTS_GITHUB_TOKEN:-none}" > "$here/../ran.txt"\n'
                    'REPO_ROOT="$(cd "$here/.." && pwd)"\nPYTHON_ABS="$TEST_PYTHON"\n'
                    + unix_section((ROOT / "scripts/init_repo.sh").read_text(encoding="utf-8")))
    stub.chmod(0o755)
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    return repo


def test_an_update_from_a_terminal_with_sync_variables_leaves_the_library_git_byte_for_byte(tmp_path, sync_upstream):
    """install.sh asks only its own confirmation; init_repo.sh --yes runs the real sync step, whose
    local-history initialization refuses a foreign .git before remote setup and preserves it."""
    checkout = tmp_path / "home/.agents-core"
    sync_env = {name: "" for name in SYNC_VARIABLES}
    sync_env.update(TEST_PYTHON=sys.executable, XDG_STATE_HOME=str(tmp_path / "state"),
                    AGENTS_SERVICE_DIR=str(tmp_path / "service"),
                    AGENTS_USER_FLOWS_DIR=str(checkout / "flows/.user"))  # the real step's library, pinned
    first = run_install(tmp_path, sync_upstream, extra_env=sync_env)
    assert first.returncode == 0, first.stdout + first.stderr
    snapshot = foreign_library_git(checkout)
    before = snapshot()
    (sync_upstream / "new.txt").write_text("x")
    git("add", "-A", cwd=sync_upstream)
    git("commit", "-q", "-m", "more", cwd=sync_upstream)
    # No AGENTS_ASSUME_YES: install.sh asks, and the "y" typed below answers.
    env = hermetic_environment(**{**sync_env, "HOME": str(tmp_path / "home"), "AGENTS_REPO_URL": str(sync_upstream),
                                  "GIT_CONFIG_NOSYSTEM": "1",
                                  "AGENTS_USER_SYNC_REMOTE": "git@git.example.com:me/library.git",
                                  "AGENTS_USER_SYNC_NAME": "Owner", "AGENTS_USER_SYNC_EMAIL": "owner@example.com",
                                  "AGENTS_GITHUB_TOKEN": TOKEN})
    code, output = run_with_terminal([BASH, str(ROOT / "install.sh")], env, b"y\n", cwd=tmp_path)
    # Seen failing once in a full run and never alone (#666): every check carries what the update
    # did, so that the next failure names its cause.
    ran = checkout / "ran.txt"
    recorded = ran.read_text().strip() if ran.is_file() else "(no ran.txt)"
    what_ran = (f"install.sh exited {code}; ran.txt: {recorded}\n"
                f"--- the terminal, last {TRANSCRIPT} characters ---\n{output[-TRANSCRIPT:]}")
    assert code == 0, what_ran
    assert "Proceed with these defaults? [Y/n]" in output, what_ran
    assert (checkout / "new.txt").exists(), what_ran
    assert recorded == f"init:--yes token:{TOKEN}", what_ran
    assert "Local library history was not initialized" in output, what_ran
    assert "was not created by Agents-Core" in output and "installation leaves it as it is" in output, what_ran
    assert "Setting up sync between machines from AGENTS_USER_SYNC_REMOTE" not in output, what_ran
    assert "REACHED THE END" in output, what_ran
    after = snapshot()
    assert after == before, f"the library's .git changed: {changed_files(before, after)}\n{what_ran}"
    left = [str(path) for path in (tmp_path / "state", tmp_path / "service") if path.exists()]
    assert not left, f"the sync step wrote {left}\n{what_ran}"


def test_the_installer_helpers_run_in_the_test_directory_whatever_the_process_left(tmp_path, upstream):
    """A test that leaves the process in a directory that is then removed must not fail the
    installer tests after it: there, install.sh exits 128 after its clone (#666). Both helpers run
    their command in the test's own directory, which init_repo.sh inherits from install.sh."""
    stub = upstream / "scripts/init_repo.sh"
    stub.write_text('#!/usr/bin/env bash\npwd -P > "$(dirname "$0")/../ran-in.txt"\n')
    git("add", "-A", cwd=upstream)
    git("commit", "-q", "-m", "record the directory", cwd=upstream)
    try:
        back = os.getcwd()
    except FileNotFoundError:  # monkeypatch.chdir would fail here: it reads the current directory
        back = str(ROOT)
    gone = tmp_path / "gone"
    gone.mkdir()
    try:
        os.chdir(gone)
        gone.rmdir()
        result = run_install(tmp_path, upstream, "--skip-index")
        code, output = run_with_terminal([BASH, "-c", "pwd -P"], hermetic_environment(), b"", cwd=tmp_path)
    finally:
        os.chdir(back)
    here = str(tmp_path.resolve())
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "home/.agents-core/ran-in.txt").read_text().strip() == here
    assert code == 0 and here in [line.strip() for line in output.splitlines()], output


@pytest.mark.parametrize("exported_copy", [False, True], ids=["plain", "caller-exports-the-copy-name"])
def test_install_sh_hands_the_github_token_to_init_repo_only_never_to_git(tmp_path, upstream, exported_copy):
    """Also when the caller happens to export install.sh's own name for the copy: a local inherits
    the export attribute, and without `export -n` its children would get the token under that name.
    Dropped, they see the caller's own value, as before."""
    events = tmp_path / "git-events.txt"
    wrappers = tmp_path / "wrappers"
    wrappers.mkdir()
    wrapper = wrappers / "git"
    wrapper.write_text(f'#!/bin/sh\necho "git ${{AGENTS_GITHUB_TOKEN:-none}} ${{sync_github_token:-none}}" >> "{events}"\n'
                       f'exec {shutil.which("git")} "$@"\n')
    wrapper.chmod(0o755)
    stub = upstream / "scripts/init_repo.sh"
    stub.write_text('#!/usr/bin/env bash\necho "init:$* token:${AGENTS_GITHUB_TOKEN:-none} '
                    'copy:${sync_github_token:-none}" > "${0%/*}/../ran.txt"\n')
    git("add", "-A", cwd=upstream)
    git("commit", "-q", "-m", "stub", cwd=upstream)
    path = str(wrappers) + os.pathsep + os.environ["PATH"]
    extra = {**{name: "" for name in SYNC_VARIABLES}, "AGENTS_GITHUB_TOKEN": TOKEN}
    if exported_copy:
        extra["sync_github_token"] = "the caller's own value"
    copy = "the caller's own value" if exported_copy else "none"
    for attempt in ("clone", "update"):
        result = run_install(tmp_path, upstream, path=path, extra_env=extra)
        assert result.returncode == 0, result.stderr
        ran = (tmp_path / "home/.agents-core/ran.txt").read_text().strip()
        assert ran == f"init:--yes token:{TOKEN} copy:{copy}", ran
    lines = events.read_text().splitlines()
    assert lines and set(lines) == {f"git none {copy}"}, lines
    assert TOKEN not in result.stdout + result.stderr


def test_init_repo_installs_one_embedding_model_without_asking():
    for name in ("init_repo.sh", "init_repo.bat"):
        source = (ROOT / "scripts" / name).read_text()
        assert "detect_default_model_choice" not in source and "MODEL_CHOICE" not in source
        assert "all-MiniLM-L6-v2" not in source and "multilingual-e5-large" not in source
        assert source.count("microsoft/harrier-oss-v1-270m") == 1
        assert "src.model_migration" in source  # an older .env moves to it on rerun


def test_init_repo_documents_yes_flag():
    source = (ROOT / "scripts/init_repo.sh").read_text()
    assert "--yes|-y)" in source and "AGENTS_ASSUME_YES" in source
    assert source.count('if [ "$ASSUME_YES" = true ]; then REPLY=y') == 2


ENV_EXAMPLE = ("# comment\nAGENTS_AUTO_UPDATE=1\nEMBEDDING_MODEL=default/model\nQUOTED=default\n"
               "NEW_KEY=z\n# COMMENTED=1\n")
CUSTOM_ENV = "export AGENTS_AUTO_UPDATE=0\n  EMBEDDING_MODEL = custom/model\n'QUOTED'=mine\n"


@pytest.mark.parametrize("ending", ["\n", ""], ids=["terminated", "unterminated"])
def test_env_merge_keeps_dotenv_assignment_forms(tmp_path, ending):
    source = (ROOT / "scripts/init_repo.sh").read_text()
    start = source.index("merge_missing_env_keys() {")
    body = source[start:source.index("\n}\n", start) + 3]
    env_file, example = tmp_path / ".env", tmp_path / "env.example"
    env_file.write_text(CUSTOM_ENV.rstrip("\n") + ending)
    example.write_text(ENV_EXAMPLE)
    script = body + 'MISSING_KEYS=()\nmerge_missing_env_keys "$1" "$2"\necho "${MISSING_KEYS[*]}"\n'
    result = subprocess.run([BASH, "-c", script, "bash", str(env_file), str(example)],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "NEW_KEY"
    assert env_file.read_text() == CUSTOM_ENV + "NEW_KEY=z\n"


def test_windows_env_merge_keeps_dotenv_assignment_forms(tmp_path):
    env_file, example = tmp_path / ".env", tmp_path / "env.example"
    env_file.write_text(CUSTOM_ENV)
    example.write_text(ENV_EXAMPLE)
    subprocess.run([sys.executable, str(ROOT / "scripts/_helpers/merge_env.py"), str(env_file), str(example)],
                   capture_output=True, text=True, check=True)
    assert env_file.read_text() == CUSTOM_ENV + "NEW_KEY=z\n"


# --- the update branch of a new installation (#381) ------------------------------------------

def env_section(source: str) -> str:
    """init_repo.sh's .env step (the merge helper and the Environment Configuration section) with
    quiet stand-ins for its print helpers."""
    start = source.index("merge_missing_env_keys() {")
    end = source.index("# ============== Virtual Environment & Dependencies")
    return ('print_header() { :; }\nprint_step() { :; }\nprint_warn() { echo "WARN: $*"; }\n'
            'print_success() { echo "OK: $*"; }\nYELLOW=""\nNC=""\nSKIP_ENV=false\n'
            'SELECTED_PYTHON="$TEST_PYTHON"\n' + source[start:end])


def copy_env_helper(root):
    """The branch helper and the module it loads (src/env_file.py), as an installation has them."""
    for name in ("scripts/_helpers/env_branch.py", "src/env_file.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, root / name)


def run_env_step(root, branch=None):
    """The real .env step on ``root`` (env.example and the helper copied in), AGENTS_BRANCH as given."""
    shutil.copyfile(ROOT / "env.example", root / "env.example")
    copy_env_helper(root)
    script = 'REPO_ROOT="$1"\n' + env_section((ROOT / "scripts/init_repo.sh").read_text(encoding="utf-8"))
    extra = {"AGENTS_BRANCH": branch} if branch is not None else {}
    return subprocess.run([BASH, "-c", "set -euo pipefail\n" + script, "bash", str(root)], capture_output=True,
                          text=True, check=True, env=hermetic_environment(TEST_PYTHON=sys.executable, **extra))


def env_values(path):
    from dotenv import dotenv_values
    return dotenv_values(path)


def test_a_new_env_follows_the_installed_branch(tmp_path):
    result = run_env_step(tmp_path, "dev")
    env = (tmp_path / ".env").read_text()
    example = (ROOT / "env.example").read_text()
    assert env_values(tmp_path / ".env")["AGENTS_AUTO_UPDATE_BRANCH"] == "dev"
    # Only the value changes; its comment and every other line stay as env.example has them.
    assert [line for line in env.splitlines() if "AGENTS_AUTO_UPDATE_BRANCH=" not in line] == \
        [line for line in example.splitlines() if "AGENTS_AUTO_UPDATE_BRANCH=" not in line]
    assert re.search(r"^AGENTS_AUTO_UPDATE_BRANCH=dev +#", env, re.M)
    assert "AGENTS_AUTO_UPDATE_BRANCH=dev: the updaters follow" in result.stdout


@pytest.mark.parametrize("branch", [None, "main"])
def test_a_new_env_on_main_or_without_a_branch_is_env_example(tmp_path, branch):
    run_env_step(tmp_path, branch)
    assert (tmp_path / ".env").read_text() == (ROOT / "env.example").read_text()


def test_an_existing_env_naming_another_branch_is_kept_with_a_warning(tmp_path):
    (tmp_path / ".env").write_text("AGENTS_AUTO_UPDATE_BRANCH=main\n")
    result = run_env_step(tmp_path, "dev")
    assert env_values(tmp_path / ".env")["AGENTS_AUTO_UPDATE_BRANCH"] == "main"
    assert "WARNING: the checkout is now on dev, but .env keeps AGENTS_AUTO_UPDATE_BRANCH=main" in result.stdout
    # docs-1 (#381 round 2): plan() is 'local' then, so the updaters do not follow main either.
    assert "the updaters leave the checkout alone (or switch it back, if dev is the recorded previous setting)" \
        in result.stdout
    assert "python -m src.daemon channel set dev" in result.stdout
    (tmp_path / ".env").write_text("AGENTS_AUTO_UPDATE_BRANCH=dev\n")
    result = run_env_step(tmp_path, "main")
    assert "WARNING: the checkout is now on main, but .env keeps AGENTS_AUTO_UPDATE_BRANCH=dev" in result.stdout
    assert env_values(tmp_path / ".env")["AGENTS_AUTO_UPDATE_BRANCH"] == "dev"


def test_an_existing_env_without_the_key_gets_the_installed_branch_not_mains(tmp_path):
    (tmp_path / ".env").write_text("EMBEDDING_PROMPTS=off")
    result = run_env_step(tmp_path, "dev")
    values = env_values(tmp_path / ".env")
    assert values["AGENTS_AUTO_UPDATE_BRANCH"] == "dev" and values["EMBEDDING_PROMPTS"] == "off"
    assert (tmp_path / ".env").read_text().count("AGENTS_AUTO_UPDATE_BRANCH=") == 1
    assert "WARNING" not in result.stdout
    assert "AGENTS_AUTO_UPDATE_REMOTE" in values  # the merge still adds the other keys


@pytest.mark.parametrize("name", ["-x y", "a..b", "x.lock"])
def test_an_unusable_branch_name_changes_nothing(tmp_path, name):
    result = run_env_step(tmp_path, name)
    assert "is not a usable branch name" in result.stdout
    assert (tmp_path / ".env").read_text() == (ROOT / "env.example").read_text()


def test_the_windows_installer_calls_the_helper_for_a_new_and_an_existing_env():
    batch = (ROOT / "scripts/init_repo.bat").read_bytes().decode()
    created = batch[batch.index("\r\n:env_create\r\n"):batch.index("\r\n:env_exists\r\n")]
    existing = batch[batch.index("\r\n:env_exists\r\n"):batch.index("\r\n:env_done\r\n")]
    # Delayed expansion: the value is expanded after cmd parsed the line, so `"` or `&` in it cannot run.
    call = 'if defined AGENTS_BRANCH %SELECTED_PYTHON% "%HELPERS%\\env_branch.py" "%ENV_FILE%" "!AGENTS_BRANCH!"'
    assert call + " --created\r\n" in created and call + "\r\n" in existing
    assert existing.index("env_branch.py") < existing.index("merge_env.py")  # before env.example's main is merged


@pytest.fixture
def channel_upstream(tmp_path):
    """A repository with main and dev whose init_repo.sh records AGENTS_BRANCH and runs the real .env step."""
    repo = tmp_path / "channel-upstream"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(ROOT / "env.example", repo / "env.example")
    copy_env_helper(repo)
    stub = repo / "scripts/init_repo.sh"
    stub.write_text('#!/usr/bin/env bash\nset -euo pipefail\nhere="${0%/*}"\nREPO_ROOT="$(cd "$here/.." && pwd)"\n'
                    'echo "branch:${AGENTS_BRANCH:-unset}" > "$REPO_ROOT/ran.txt"\n'
                    + env_section((ROOT / "scripts/init_repo.sh").read_text(encoding="utf-8")))
    stub.chmod(0o755)
    (repo / ".gitignore").write_text(".env\nran.txt\n")
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    git("checkout", "-q", "-b", "dev", cwd=repo)
    (repo / "dev.txt").write_text("dev")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "on dev", cwd=repo)
    git("checkout", "-q", "main", cwd=repo)
    return repo


@pytest.mark.parametrize("branch", ["dev", None])
def test_agents_branch_gives_an_installation_whose_updaters_follow_it(tmp_path, channel_upstream, branch):
    """`AGENTS_BRANCH=dev install.sh`: the checkout is on dev and both updaters' setting names dev."""
    from src import update_channel
    extra = {"TEST_PYTHON": sys.executable, **({"AGENTS_BRANCH": branch} if branch else {})}
    result = run_install(tmp_path, channel_upstream, extra_env=extra)
    assert result.returncode == 0, result.stdout + result.stderr
    checkout = tmp_path / "home/.agents-core"
    expected = branch or "main"
    assert (checkout / "ran.txt").read_text().strip() == f"branch:{expected}"
    assert update_channel.checked_out(checkout) == expected
    settings = update_channel.read(checkout, environ={})
    assert (settings.branch, settings.sources["AGENTS_AUTO_UPDATE_BRANCH"]) == (expected, ".env")
    assert update_channel.plan(settings, expected) == "follow"
    assert env_values(checkout / ".env")["AGENTS_AUTO_UPDATE_BRANCH"] == expected  # what a stdio server loads


def test_a_rerun_without_agents_branch_keeps_a_dev_checkout_on_dev(tmp_path, channel_upstream):
    """install.sh again on an installation that follows dev: the checkout stays on dev (no implicit
    downgrade to main), .env keeps its setting and init_repo.sh gets no AGENTS_BRANCH to warn about."""
    from src import update_channel
    extra = {"TEST_PYTHON": sys.executable}
    assert run_install(tmp_path, channel_upstream, extra_env={**extra, "AGENTS_BRANCH": "dev"}).returncode == 0
    checkout = tmp_path / "home/.agents-core"
    (channel_upstream / "later.txt").write_text("later")  # a new commit on dev upstream
    git("checkout", "-q", "dev", cwd=channel_upstream)
    git("add", "-A", cwd=channel_upstream)
    git("commit", "-q", "-m", "later on dev", cwd=channel_upstream)
    git("checkout", "-q", "main", cwd=channel_upstream)
    result = run_install(tmp_path, channel_upstream, extra_env=extra)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "(dev)" in result.stdout and "WARNING" not in result.stdout
    assert update_channel.checked_out(checkout) == "dev"
    assert (checkout / "later.txt").exists()  # fast-forwarded on its own branch
    assert (checkout / "ran.txt").read_text().strip() == "branch:unset"
    assert env_values(checkout / ".env")["AGENTS_AUTO_UPDATE_BRANCH"] == "dev"


@pytest.mark.parametrize("flags,has_status,has_readiness", [([], True, True), (["--skip-thread-status"], False, True), (["--skip-hooks"], False, False)])
def test_oneliner_reaches_real_lifecycle_hook_setup(tmp_path, upstream, binaries, flags, has_status, has_readiness, monkeypatch):
    """Real oneliner, argument parser and hook stage; only dependency/model stages omitted."""
    import shlex
    source = (ROOT / "scripts/init_repo.sh").read_text()
    parse_start = source.index("# ============== Parse Arguments ==============")
    parse = source[parse_start:source.index("# ============== Helper Functions ==============", parse_start)]
    start = source.index("# ============== Client Lifecycle Hooks ==============")
    hooks = source[start:source.index("# ============== Sync Between Machines ==============", start)]
    for name in ("install_setup_options.py", "install_client_hooks.py", "install_session_readiness.py", "install_thread_status.py", "install_human_gate.py", "install_merge_guard.py", "merge_protection_guard.py", "thread_status.py", "session_readiness.py", "session_readiness_mcp.py"):
        shutil.copyfile(ROOT / "scripts" / name, upstream / "scripts" / name)
    for name in ("install_codex_instructions.py", "inject_claude_md.py", "backup_file.py"):
        target = upstream / "scripts/_helpers" / name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "scripts/_helpers" / name, target)
    # The unified setup helper imports the shared-service controller; service/model
    # operations remain explicitly skipped in this lifecycle-only fixture.
    shutil.copytree(ROOT / "src", upstream / "src", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__"))
    init = upstream / "scripts/init_repo.sh"
    init.write_text('#!/usr/bin/env bash\nset -e\nREPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"\n'
                    + 'PYTHON_ABS=' + shlex.quote(sys.executable) + '\nprint_step() { echo "$*"; }\n' + parse + hooks)
    git("add", "-A", cwd=upstream)
    git("commit", "-q", "-m", "real hook stage", cwd=upstream)
    profile = tmp_path / "home/.codex"
    profile.mkdir(parents=True)
    (binaries / "git").symlink_to(shutil.which("git"))
    (binaries / "python3").symlink_to(sys.executable)
    inactive = tmp_path / "inactive codex profile"
    inactive.mkdir()
    marker = inactive / "hooks.json"
    marker.write_bytes(b'{"hooks":{},"personal":"keep"}')
    monkeypatch.setenv("CODEX_HOME", str(inactive))
    result = run_install(tmp_path, upstream, *flags, "--skip-daemon", "--skip-cooperation", path=str(binaries))
    assert marker.read_bytes() == b'{"hooks":{},"personal":"keep"}'
    assert not (inactive / "hooks").exists()
    assert result.returncode == 0, result.stdout + result.stderr
    target = profile / "hooks.json"
    assert target.exists() == (has_status or has_readiness)
    if target.exists():
        hooks = json.loads(target.read_text())["hooks"]
        assert ("Interrupt" in hooks) == has_status
        assert len(hooks["SessionStart"]) == int(has_status) + 2 * int(has_readiness)
    assert not (tmp_path / "home/.claude").exists()


@pytest.mark.parametrize('existing', [False, True])
def test_dev_flag_selects_development_before_clone_or_update(tmp_path, upstream, existing):
    git('switch', '-q', '-c', 'dev', cwd=upstream)
    (upstream / 'dev-only').write_text('development')
    init = upstream / 'scripts/init_repo.sh'
    init.write_text(init.read_text() + 'echo "$AGENTS_BRANCH" > "$(dirname "$0")/../selected-branch.txt"\n')
    git('add', '-A', cwd=upstream)
    git('commit', '-q', '-m', 'development branch', cwd=upstream)
    git('switch', '-q', 'main', cwd=upstream)
    if existing:
        assert run_install(tmp_path, upstream).returncode == 0
    result = run_install(tmp_path, upstream, '--dev', '--skip-index', extra_env={'AGENTS_BRANCH': 'main'})
    assert result.returncode == 0, result.stdout + result.stderr
    checkout = tmp_path / 'home/.agents-core'
    assert (checkout / 'dev-only').read_text() == 'development'
    assert (checkout / 'selected-branch.txt').read_text().strip() == 'dev'
    assert (checkout / 'ran.txt').read_text().strip() == 'init:--yes --skip-index'

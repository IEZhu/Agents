from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src import self_update
from src.daemon.state import write_json, read_json
from src.daemon.update import (NotInstalled, WrongSource, offline_update, recover, require_installation_source,
                               require_service)
from src.daemon.update import prepare_reindex as real_prepare_reindex
from src.daemon.bootstrap import assert_service_safe
from src.file_lock import file_lock
from src import executables
from src.model_migration import DEFAULT_MODEL, GENERATION


# By absolute path: an update gives the test process the service's PATH, which on Windows has no git.
GIT = shutil.which("git")


def git(root, *args):
    return subprocess.run([GIT, "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


class FakeController:
    def __init__(self, root, directory):
        self.directory = directory
        # Where the controller looks up a tool without a recorded path: the test host's PATH.
        self.config = {"installation": str(root), "git": GIT, "model": "test",
                       "model_cache": "/unused", "model_artifact": "test", "model_path": "/unused",
                       "path": os.environ["PATH"], "autostart": True, "python": sys.executable,
                       "model_generation": GENERATION}
        self.running = True
        self.fail_ready = 0
        self.fail_drain = False
        self.probes = 0
        self.stops = 0
        self.builds = 0
        self.staged_with = []  # the interpreter each prepared reindex was given (None: the service's)

    def status(self): return {"state": "ready" if self.running else "stopped"}
    def _stop(self):
        if self.fail_drain:
            self.fail_drain = False
            raise TimeoutError("drain")
        self.running = False
        self.stops += 1
    def _start(self, probation=None):
        assert probation
        # Probation must acquire a normal reader lease without deadlocking.
        with file_lock(Path(self.config["installation"]) / "data/.sessions.lock", shared=True, blocking=False): pass
        assert_service_safe(self.directory, probation=probation)
        self.running = True
        self.probes += 1
    def wait_ready(self):
        if self.fail_ready:
            self.fail_ready -= 1
            raise RuntimeError("candidate warmup failed")
        return {"state": "ready", "pid": 123,
                "agents_core_commit": git(Path(self.config["installation"]), "rev-parse", "HEAD")}
    def write_plist(self): pass


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path / "install"; root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    (root / ".gitignore").write_text("data/\n")
    (root / "README.md").write_text("old")
    git(root, "add", "."); git(root, "commit", "-m", "old")
    old = git(root, "rev-parse", "HEAD")
    (root / "README.md").write_text("new")
    git(root, "commit", "-am", "new")
    target = git(root, "rev-parse", "HEAD")
    remote = tmp_path / "remote.git"
    subprocess.run([GIT, "clone", "--bare", str(root), str(remote)], check=True, capture_output=True)
    git(root, "reset", "--hard", old)
    git(root, "remote", "add", "origin", str(remote))
    data = root / "data"; data.mkdir()
    (data / "skills_store.npz").write_text("old-index")
    directory = tmp_path / "state"; directory.mkdir()
    controller = FakeController(root, directory)
    write_json(directory / "service.json", controller.config)
    for name, filename in [("STATE_FILE", ".last_update.json"), ("CHECK_STAMP", ".last_update_check"),
                           ("PREPARED_MARKER", ".prepared_update.json"), ("STAGING_ROOT", ".prepared")]:
        monkeypatch.setattr(self_update, name, str(data / filename))
    from src.daemon import update

    def prepare_reindex(current, staging_dir, python=None):
        controller.staged_with.append(python)
        assert controller.running  # the service keeps serving while the update is built
        with pytest.raises(BlockingIOError):  # under the updater lease: no stdio server prepares meanwhile
            with file_lock(root / "data/.update.lock", blocking=False): pass
        # The reindex child inherits that lease; on Windows it runs in a job that ends with this process.
        assert self_update._subprocess_lock_fds() or os.name == "nt"
        # Without the control lock: stop, restart and disable work during a long build.
        with file_lock(controller.directory / "control.lock", blocking=False): pass
        staged = Path(staging_dir) / "data"; staged.mkdir(parents=True, exist_ok=True)
        (staged / "skills_store.npz").write_text("new-index")
        (staged / "skills_store.json").write_text(json.dumps({"save_version": "new", "metadatas": []}))
        for name in (".skills_hash", ".implants_hash"): (staged / name).write_text("new")
        controller.builds += 1
        return True
    monkeypatch.setattr(update, "prepare_reindex", prepare_reindex)
    # The update channel comes from the installation's .env, not the developer's shell (#381).
    from src import update_channel
    for key in update_channel.KEYS:
        monkeypatch.delenv(key, raising=False)
    # Changes to os.environ made by the controller should not escape this test.
    for key in ("AGENTS_AUTO_UPDATE", "EMBEDDING_MODEL", "FASTEMBED_CACHE_DIR", "AGENTS_MODEL_ARTIFACT", "AGENTS_MODEL_PATH", "PATH"):
        monkeypatch.setenv(key, __import__('os').environ.get(key, ""))
    return controller, root, old, target


def test_update_probes_after_writer_lease_released(installation):
    controller, root, old, target = installation
    result = offline_update(controller)
    assert result["state"] == "UPDATED"
    assert git(root, "rev-parse", "HEAD") == target
    assert controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()


def test_pinned_runtime_source_refuses_before_build_or_stop(installation, tmp_path):
    controller, root, old, _ = installation
    source = str(tmp_path / "pinned-source")
    controller.config["runtime_root"] = source
    write_json(controller.directory / "service.json", controller.config)
    with pytest.raises(RuntimeError, match="explicit owner-controlled runtime migration"):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.stops == controller.builds == 0
    assert read_json(controller.directory / "service.json")["runtime_root"] == source
    assert not (controller.directory / "maintenance.json").exists()


def test_runtime_source_changed_during_build_refuses_before_stop(installation, monkeypatch, tmp_path):
    from src.daemon import update
    controller, root, old, _ = installation
    build = update.prepare_reindex

    def build_and_pin(current, staging_dir):
        result = build(current, staging_dir)
        write_json(controller.directory / "service.json", {**controller.config, "runtime_root": str(tmp_path)})
        return result
    monkeypatch.setattr(update, "prepare_reindex", build_and_pin)
    with pytest.raises(RuntimeError, match="runtime_root"):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == old and controller.stops == 0
    assert controller.running and controller.builds == 1


def test_ready_service_with_the_wrong_commit_rolls_back(installation):
    controller, root, old, _ = installation
    # An old launcher can start successfully while still executing its pinned source.
    controller.wait_ready = lambda: {"state": "ready", "pid": 123, "agents_core_commit": old}
    result = offline_update(controller)
    assert result["state"] == "rolled_back" and result["health"]["commit_verified"]
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.running and controller.stops == controller.probes == 2
    assert not (controller.directory / "maintenance.json").exists()


def test_candidate_without_commit_identity_rolls_back_to_legacy_health(installation):
    controller, root, old, _ = installation
    controller.wait_ready = lambda: {"state": "ready", "pid": 123}
    result = offline_update(controller)
    assert result["state"] == "rolled_back"
    assert result["health"]["commit_verified"] is False
    assert result["health"]["commit_verification"] == "legacy health has no agents_core_commit"
    assert git(root, "rev-parse", "HEAD") == old and controller.running


def test_candidate_with_unknown_identity_is_not_a_legacy_rollback(installation):
    controller, root, old, _ = installation
    controller.wait_ready = lambda: {"state": "ready", "agents_core_commit": None}
    with pytest.raises(RuntimeError, match="source commit unknown"):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == old
    assert not controller.running
    assert (controller.directory / "transaction.json").exists()
    assert (controller.directory / "maintenance.json").exists()


def test_runtime_root_equal_to_installation_can_update(installation):
    controller, root, _, target = installation
    controller.config["runtime_root"] = str(root)
    write_json(controller.directory / "service.json", controller.config)
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and result["health"]["agents_core_commit"] == target


def test_update_is_built_while_serving_and_the_stop_only_activates_it(installation):
    controller, root, old, target = installation
    assert offline_update(controller)["state"] == "UPDATED"
    assert controller.builds == 1 and controller.stops == 1
    assert (root / "data/skills_store.npz").read_text() == "new-index"
    assert (root / "data/.skills_hash").read_text() == "new"
    assert not (root / "data/.prepared_update.json").exists()
    assert not (root / "data/.prepared").exists()


def test_nothing_to_apply_leaves_the_service_running(installation):
    controller, root, old, target = installation
    git(root, "merge", "--ff-only", target)
    assert offline_update(controller)["state"] == "UP_TO_DATE"
    assert controller.running and controller.stops == 0 and controller.probes == 0


def test_failed_preparation_leaves_the_service_running(installation, monkeypatch):
    from src.daemon import update
    controller, root, old, target = installation
    monkeypatch.setattr(update, "prepare_reindex", lambda current, staging_dir: False)
    assert offline_update(controller)["state"] == "PREPARE_REINDEX_FAILED"
    assert controller.running and controller.stops == 0
    assert git(root, "rev-parse", "HEAD") == old
    assert not (root / "data/.prepared_update.json").exists()
    assert not (controller.directory / "maintenance.json").exists()


def test_busy_after_preparation_defers_and_the_next_run_activates_it(installation):
    controller, root, old, target = installation
    busy = {"state": "deferred", "reason": "service is busy"}
    checks = iter([None, busy])
    assert offline_update(controller, expected_target=target, precheck=lambda: next(checks)) == busy
    assert controller.running and controller.stops == 0 and controller.builds == 1
    assert git(root, "rev-parse", "HEAD") == old

    assert offline_update(controller, expected_target=target, precheck=lambda: None)["state"] == "UPDATED"
    assert controller.builds == 1  # the deferred run's build is activated, not rebuilt
    assert git(root, "rev-parse", "HEAD") == target
    assert (root / "data/skills_store.npz").read_text() == "new-index"


def test_moved_target_is_refused_before_the_service_stops(installation):
    from src.daemon.update import TargetMoved
    controller, root, old, target = installation
    with pytest.raises(TargetMoved):
        offline_update(controller, expected_target=old)
    assert controller.running and controller.stops == 0 and controller.builds == 0
    assert git(root, "rev-parse", "HEAD") == old
    assert not (root / "data/.prepared_update.json").exists()


def test_failed_activation_restores_code_and_indexes_and_restarts(installation, monkeypatch):
    controller, root, old, target = installation

    def torn_move(staging_dir, repo_root, stores):
        (Path(repo_root) / "data/skills_store.npz").write_text("torn")
        raise OSError("disk full")
    monkeypatch.setattr(self_update, "_activate_staged_stores", torn_move)

    assert offline_update(controller)["state"] == "ACTIVATE_MOVE_FAILED"
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.running and controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()


def test_failed_merge_keeps_the_old_code_and_restarts(installation, monkeypatch):
    controller, root, old, target = installation
    run_git = self_update._run_git

    def refuse_merge(args, cwd, timeout):
        if args[0] == "merge":
            return subprocess.CompletedProcess(args, 1, "", "merge refused")
        return run_git(args, cwd, timeout)
    monkeypatch.setattr(self_update, "_run_git", refuse_merge)

    assert offline_update(controller)["state"] == "ACTIVATE_MERGE_FAILED"
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.running and controller.probes == 1
    assert not (root / "data/.prepared_update.json").exists()
    assert not (controller.directory / "transaction.json").exists()


def test_activation_that_cannot_restore_the_tree_is_rolled_back(installation, monkeypatch):
    controller, root, old, target = installation

    def stuck(repo_root, branch=None, *, git_timeout=None, embedding_model=None, policy=None, by=None):
        git(root, "merge", "--ff-only", target)
        (root / "data/skills_store.npz").write_text("torn")
        return self_update.ActivationStatus.ACTIVATE_ROLLBACK_FAILED
    monkeypatch.setattr(self_update, "activate_prepared_update", stuck)

    with pytest.raises(RuntimeError, match="rollback failed"):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.running and controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()


def test_build_replaced_after_its_check_is_refused_without_applying(installation):
    from src.daemon.update import TargetMoved
    controller, root, old, target = installation
    checks = []

    def precheck():
        checks.append(1)
        if len(checks) == 2:  # after the build: a process that ignores the shared service drops it
            (root / "data/.prepared_update.json").unlink()

    with pytest.raises(TargetMoved):
        offline_update(controller, expected_target=target, precheck=precheck)
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.stops == 1 and controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()
    assert not (controller.directory / "maintenance.json").exists()


def test_tree_changed_after_the_build_restarts_without_applying(installation):
    controller, root, old, target = installation
    checks = []

    def precheck():
        checks.append(1)
        if len(checks) == 2:  # after the build passed the activation gates
            (root / "README.md").write_text("local edit")

    assert offline_update(controller, expected_target=target, precheck=precheck)["state"] == "INVALID_DIRTY"
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.probes == 1
    assert not (root / "data/.prepared_update.json").exists()


def test_build_that_activation_would_refuse_fails_before_the_stop(installation, monkeypatch):
    controller, root, old, target = installation
    monkeypatch.setattr(self_update, "_validate_prepared",
                        lambda *args: (self_update.ActivationStatus.INVALID_CROSS_DEVICE, False))

    assert offline_update(controller)["state"] == "INVALID_CROSS_DEVICE"
    assert controller.running and controller.stops == 0 and controller.builds == 1
    assert not (root / "data/.prepared_update.json").exists()
    assert not (root / "data/.prepared").exists()


def test_embedding_settings_changed_during_the_build_discard_it_without_a_restart(installation, monkeypatch):
    from src.daemon import update
    controller, root, old, target = installation
    build = update.prepare_reindex

    def build_while_env_changes(current, staging_dir):
        built = build(current, staging_dir)
        (root / ".env").write_text("EMBEDDING_PROMPTS=off\n")  # the restarted service would re-embed
        return built
    monkeypatch.setattr(update, "prepare_reindex", build_while_env_changes)
    monkeypatch.delenv("EMBEDDING_PROMPTS", raising=False)

    assert offline_update(controller)["state"] == "INVALID_EMBEDDING_INPUTS"
    assert controller.running and controller.stops == 0
    assert not (root / "data/.prepared_update.json").exists() and not (root / "data/.prepared").exists()

    monkeypatch.setattr(update, "prepare_reindex", build)  # the next run builds with the new settings
    assert offline_update(controller)["state"] == "UPDATED"
    assert controller.builds == 2 and git(root, "rev-parse", "HEAD") == target


def test_embedding_settings_changed_before_activation_keep_the_old_code(installation, monkeypatch):
    from src.daemon.update import TargetMoved
    controller, root, old, target = installation
    monkeypatch.delenv("EMBEDDING_PROMPTS", raising=False)
    checks = []

    def precheck():
        checks.append(1)
        if len(checks) == 2:  # after the build recorded its settings, before the stop
            (root / ".env").write_text("EMBEDDING_PROMPTS=off\n")

    with pytest.raises(TargetMoved, match="embedding settings"):
        offline_update(controller, expected_target=target, precheck=precheck)
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.running and controller.stops == 1 and controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()

    assert offline_update(controller, expected_target=target, precheck=lambda: None)["state"] == "UPDATED"
    assert controller.builds == 2  # the next run builds for the new settings


def test_target_commit_cannot_redirect_the_build_record_into_the_live_env(installation):
    controller, root, old, target = installation
    (root / ".env").write_text("SECRET=keep\n")
    work = root.parent / "work"  # the target plants a symlink where a build record could be written
    subprocess.run([GIT, "clone", "--quiet", str(root.parent / "remote.git"), str(work)], check=True)
    git(work, "config", "user.email", "test@example.invalid")
    git(work, "config", "user.name", "Test")
    for name in (".embedding-inputs", "prepared-build.json"):
        (work / name).symlink_to("../../../.env")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "symlinks")
    git(work, "push", "-q", "origin", "HEAD:main")

    assert offline_update(controller)["state"] == "UPDATED"
    assert (root / ".env").read_text() == "SECRET=keep\n"
    assert (controller.directory / "prepared-build.json").is_file()


@pytest.mark.parametrize("line, rebuilt", [("EMBEDDING_PROMPTS=off", True), ("LANGFUSE_HOST=https://elsewhere", False)])
def test_deferred_build_is_reused_only_under_the_same_embedding_settings(installation, monkeypatch, line, rebuilt):
    controller, root, old, target = installation
    monkeypatch.delenv("EMBEDDING_PROMPTS", raising=False)
    busy = {"state": "deferred", "reason": "service is busy"}
    checks = iter([None, busy])
    assert offline_update(controller, expected_target=target, precheck=lambda: next(checks)) == busy

    (root / ".env").write_text(line + "\n")
    assert offline_update(controller, expected_target=target, precheck=lambda: None)["state"] == "UPDATED"
    assert controller.builds == (2 if rebuilt else 1)


def test_service_reconfigured_during_the_build_defers_without_a_restart(installation, monkeypatch):
    from src.daemon import update
    controller, root, old, target = installation
    build = update.prepare_reindex

    def build_while_reconfigured(current, staging_dir):
        write_json(controller.directory / "service.json", {**controller.config, "model": "chosen-meanwhile"})
        return build(current, staging_dir)
    monkeypatch.setattr(update, "prepare_reindex", build_while_reconfigured)

    result = offline_update(controller, expected_target=target, precheck=lambda: None)
    assert result == {"state": "deferred", "reason": "service configuration changed during the build"}
    assert controller.running and controller.stops == 0
    assert git(root, "rev-parse", "HEAD") == old


def test_service_uninstalled_during_the_build_is_left_alone(installation, monkeypatch):
    from src.daemon import update
    controller, root, old, target = installation
    build = update.prepare_reindex

    def build_while_uninstalled(current, staging_dir):
        (controller.directory / "service.json").unlink()
        return build(current, staging_dir)
    monkeypatch.setattr(update, "prepare_reindex", build_while_uninstalled)

    with pytest.raises(RuntimeError, match="not installed"):
        offline_update(controller)
    assert controller.stops == 0 and git(root, "rev-parse", "HEAD") == old


def test_update_in_a_directory_without_a_service_is_refused_not_a_key_error(installation):
    """#592: the command said `KeyError: 'installation'`; a directory nobody installed is named instead."""
    controller, root, old, target = installation
    (controller.directory / "service.json").unlink()
    controller.config = {}  # as `Controller` finds the state directory of a checkout that is not installed
    with pytest.raises(NotInstalled, match="not installed") as refused:
        offline_update(controller)
    assert str(controller.directory) in str(refused.value) and "--state" in str(refused.value)
    assert controller.stops == controller.builds == 0 and git(root, "rev-parse", "HEAD") == old


@pytest.mark.parametrize("config", [{}, None, {"port": 8765}, {"installation": ""}])
def test_a_configuration_that_names_no_installation_is_no_service(tmp_path, config):
    with pytest.raises(NotInstalled, match="has no service.json that names an installation") as refused:
        require_service(SimpleNamespace(config=config, directory=tmp_path), "recover")
    assert str(tmp_path) in str(refused.value) and "python -m src.daemon recover" in str(refused.value)
    assert "adding --state <dir> when the service was installed with one" in str(refused.value)


def test_a_configuration_that_names_an_installation_is_a_service(tmp_path):
    assert require_service(SimpleNamespace(config={"installation": str(tmp_path)}, directory=tmp_path)) is None


@pytest.mark.parametrize("explicit_state", [True, False])
@pytest.mark.parametrize("command", ["update", "recover"])
def test_update_and_recover_without_a_service_refuse_and_create_nothing(tmp_path, monkeypatch, capsys,
                                                                        command, explicit_state):
    """#592: a checkout that is not the installation got `KeyError: 'installation'` and a state directory.

    The command now says which directory has no service and what to run, exits 1 and creates nothing:
    no run lease, no lock, whether the directory came from ``--state`` or from the checkout (here
    ``AGENTS_SERVICE_DIR``, which `state_dir` honors first).
    """
    from src.daemon import control, update

    def transaction(controller):
        raise AssertionError("a directory without a service has no transaction to run")
    monkeypatch.setattr(update, "offline_update", transaction)
    monkeypatch.setattr(update, "recover", transaction)
    state = tmp_path / "nobody-installed-here"
    if not explicit_state:
        monkeypatch.setenv("AGENTS_SERVICE_DIR", str(state))
    assert control.main(["--state", str(state), command] if explicit_state else [command]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["state"] == "not_installed"
    assert str(state.resolve() if not explicit_state else state) in refused["error"]
    assert f"python -m src.daemon {command}" in refused["error"] and "--state" in refused["error"]
    assert "interrupted update" not in refused["error"]  # nothing is left in the directory
    assert not state.exists()


@pytest.mark.parametrize("left", [("transaction.json",), ("maintenance.json",), ("transaction.json", "maintenance.json")])
@pytest.mark.parametrize("command", ["update", "recover"])
def test_the_refusal_names_the_journal_an_interrupted_update_left(tmp_path, capsys, command, left):
    """#592: `uninstall` after an interrupted update leaves the journal and no service.json. `recover` cleared a
    before-mutation journal there; it now refuses, and says what is left and what to do instead of only refusing."""
    from src.daemon import control
    state = tmp_path / "state"
    state.mkdir()
    for name in left:
        (state / name).write_text(json.dumps({"phase": "draining", "was_running": False}))
    assert control.main(["--state", str(state), command]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["state"] == "not_installed"
    assert f"It also holds {' and '.join(left)}, left by an interrupted update" in refused["error"]
    assert "install the service again, then run `python -m src.daemon recover`" in refused["error"]
    assert sorted(path.name for path in state.iterdir()) == sorted(left)  # nothing was cleared, nothing created


@pytest.mark.parametrize("command", ["update", "recover"])
def test_update_and_recover_run_only_from_the_installations_own_tree(installation, monkeypatch, capsys, command):
    """#592: a checkout that is not the installation, pointed at the installed service with --state, updated
    the installation and left the update in its own data/, where the installation's `channel show` finds none."""
    from src import runtime_paths
    from src.daemon import control
    controller, root, old, target = installation
    monkeypatch.setattr(control, "Controller", lambda directory=None: controller)
    argv = ["--state", str(controller.directory), command]
    assert control.main(argv) == 1  # from the checkout these tests run in, which is not the installation
    refused = json.loads(capsys.readouterr().out)
    assert refused["state"] == "refused"
    assert str(runtime_paths.runtime_root()) in refused["error"] and str(root) in refused["error"]
    assert f"python -m src.daemon {command}" in refused["error"]
    assert f"--state {controller.directory}" in refused["error"]
    assert git(root, "rev-parse", "HEAD") == old and controller.builds == controller.stops == 0
    assert not (controller.directory / "schedules").exists()  # no lease was taken either
    # the same service, run from its own tree
    monkeypatch.setattr(runtime_paths, "_RUNTIME_ROOT", root.resolve())
    assert control.main(argv) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["state"] == ("UPDATED" if command == "update" else "no_transaction")
    assert git(root, "rev-parse", "HEAD") == (target if command == "update" else old)


def test_a_service_installed_elsewhere_after_the_check_is_not_updated_from_this_tree(installation, monkeypatch,
                                                                                    capsys, tmp_path):
    """#592 review: `main()` checks the tree before the lease, and the update rereads service.json under the
    control lock. A service installed in another tree in between is refused there, before anything is built."""
    from contextlib import contextmanager
    from src import runtime_paths
    from src.daemon import control
    from src.schedules import lease as run_lease
    controller, root, old, target = installation
    monkeypatch.setattr(control, "Controller", lambda directory=None: controller)
    monkeypatch.setattr(runtime_paths, "_RUNTIME_ROOT", root.resolve())  # the check before the lease passes
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    hold = run_lease.hold

    @contextmanager
    def reinstalled_meanwhile(*args, **kwargs):
        write_json(controller.directory / "service.json", {**controller.config, "installation": str(elsewhere)})
        with hold(*args, **kwargs) as held:
            yield held

    monkeypatch.setattr(run_lease, "hold", reinstalled_meanwhile)
    assert control.main(["--state", str(controller.directory), "update"]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["state"] == "refused" and f"installed in {elsewhere}" in refused["error"]
    assert git(root, "rev-parse", "HEAD") == old and controller.builds == controller.stops == 0
    assert list(elsewhere.iterdir()) == []


def test_a_service_reinstalled_elsewhere_after_the_check_is_not_recovered_from_this_tree(installation, monkeypatch,
                                                                                         capsys, tmp_path):
    """#592 review of the promotion: `recover` acted on the configuration the check before the lease read, so a
    service installed in another tree in between was recovered with the installation path of the old one."""
    from contextlib import contextmanager
    from src import runtime_paths
    from src.daemon import control
    from src.schedules import lease as run_lease
    controller, root, old, target = installation
    monkeypatch.setattr(control, "Controller", lambda directory=None: controller)
    monkeypatch.setattr(runtime_paths, "_RUNTIME_ROOT", root.resolve())  # the check before the lease passes
    journal = {"phase": "draining", "was_running": False}
    write_json(controller.directory / "transaction.json", journal)
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    hold = run_lease.hold

    @contextmanager
    def reinstalled_meanwhile(*args, **kwargs):
        write_json(controller.directory / "service.json", {**controller.config, "installation": str(elsewhere)})
        with hold(*args, **kwargs) as held:
            yield held

    monkeypatch.setattr(run_lease, "hold", reinstalled_meanwhile)
    assert control.main(["--state", str(controller.directory), "recover"]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["state"] == "refused" and f"installed in {elsewhere}" in refused["error"]
    assert read_json(controller.directory / "transaction.json") == journal  # the journal was not cleared
    assert git(root, "rev-parse", "HEAD") == old and controller.stops == 0
    assert list(elsewhere.iterdir()) == []


def test_recover_returns_a_precheck_refusal_instead_of_acting_on_the_journal(installation):
    """Review of the fix: `_offline_update` returns a refusal its precheck hands back instead of raising,
    and `recover` took the same precheck, so it has to propagate one too."""
    controller, root, old, target = installation
    journal = {"phase": "draining", "was_running": False}
    write_json(controller.directory / "transaction.json", journal)
    refusal = {"state": "deferred", "reason": "service is busy"}
    assert recover(controller, precheck=lambda: refusal) == refusal
    assert read_json(controller.directory / "transaction.json") == journal  # nothing was cleared


def test_recover_configures_the_executables_of_the_service_it_rereads(installation, monkeypatch):
    """Review of the fix: `rollback` and `restore_files` call `executables.path("git")`, so the
    configuration has to follow the service.json that recover rereads, as `load_service` does."""
    from src.daemon import update
    controller, root, old, target = installation
    fresh = {**controller.config, "model": "the-reread-service"}
    write_json(controller.directory / "service.json", fresh)
    controller.config = {**controller.config, "model": "the-pre-lease-snapshot"}
    write_json(controller.directory / "transaction.json", {"phase": "draining", "was_running": False})
    configured = []
    monkeypatch.setattr(update.executables, "configure", configured.append)
    assert recover(controller)["state"] == "recovered_before_mutation"
    assert configured == [fresh]


def test_the_installations_own_tree_is_accepted_however_it_is_spelled(tmp_path):
    from src import runtime_paths
    running = runtime_paths.runtime_root()
    for spelled in (running, running / "src" / ".."):
        assert require_installation_source(SimpleNamespace(config={"installation": str(spelled)},
                                                           directory=tmp_path)) is None


@pytest.mark.parametrize("other", ["a directory", "a path that is not there"])
def test_another_tree_is_refused_naming_both_and_the_command(tmp_path, other):
    installed = tmp_path if other == "a directory" else tmp_path / "gone"
    with pytest.raises(WrongSource, match="installed in") as refused:
        require_installation_source(SimpleNamespace(config={"installation": str(installed)},
                                                    directory=tmp_path / "state"), "recover")
    assert str(installed) in str(refused.value) and "python -m src.daemon recover" in str(refused.value)


def test_build_for_an_older_target_is_rebuilt_for_the_new_one(installation):
    controller, root, old, target = installation
    busy = {"state": "deferred", "reason": "service is busy"}
    checks = iter([None, busy])
    assert offline_update(controller, expected_target=target, precheck=lambda: next(checks)) == busy

    work = root.parent / "work"  # the branch moves on before the next run
    subprocess.run([GIT, "clone", "--quiet", str(root.parent / "remote.git"), str(work)], check=True)
    git(work, "config", "user.email", "test@example.invalid")
    git(work, "config", "user.name", "Test")
    (work / "README.md").write_text("newer")
    git(work, "commit", "-qam", "newer")
    git(work, "push", "-q", "origin", "HEAD:main")
    newer = git(work, "rev-parse", "HEAD")

    assert offline_update(controller, expected_target=newer)["state"] == "UPDATED"
    assert controller.builds == 2
    assert git(root, "rev-parse", "HEAD") == newer


def test_recover_after_an_interrupted_activation_restores_and_drops_the_build(installation, monkeypatch):
    from src.daemon import update
    controller, root, old, target = installation

    def die(staging_dir, repo_root, stores):
        (Path(repo_root) / "data/skills_store.npz").write_text("torn")
        raise KeyboardInterrupt  # the controller dies while it moves the stores
    monkeypatch.setattr(self_update, "_activate_staged_stores", die)
    rollback = update.rollback
    monkeypatch.setattr(update, "rollback", lambda *args: None)
    with pytest.raises(KeyboardInterrupt):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == target
    monkeypatch.setattr(update, "rollback", rollback)

    assert recover(controller)["state"] == "rolled_back"
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert not (root / "data/.prepared_update.json").exists()
    assert not (root / "data/.prepared").exists()
    assert not (controller.directory / "transaction.json").exists()


def test_prepare_reindex_uses_the_service_interpreter_model_and_live_stores(tmp_path, monkeypatch):
    from src.daemon import update
    controller = FakeController(tmp_path, tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data/skills_store.npz").write_text("live-index")
    (tmp_path / "data/.skills_hash").write_text("live-hash")
    # The worktree has no .env; the service reads the installation's under its own settings.
    (tmp_path / ".env").write_text("EMBEDDING_PROMPTS=off\nEMBEDDING_MODEL=from-env\n")
    monkeypatch.delenv("EMBEDDING_PROMPTS", raising=False)
    from src.engine import config
    monkeypatch.setattr(config, "AUTO_UPDATE_REINDEX_TIMEOUT", 4321)
    calls = []

    def run(args, cwd, timeout, *, env=None):
        # Unchanged sources keep the copied store: the reindex compares content hashes.
        assert (Path(cwd) / "data/.skills_hash").read_text() == "live-hash"
        calls.append((args, cwd, env, timeout))
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(self_update, "_run_command", run)

    assert update.prepare_reindex(controller, str(tmp_path / "stage")) is True
    args, cwd, env, timeout = calls[0]
    assert args == [controller.config["python"], "-m", "src.reindex"] and cwd == str(tmp_path / "stage")
    assert timeout == 4321  # AGENTS_AUTO_UPDATE_REINDEX_TIMEOUT
    # The reindex runs with system directories, never the installer's PATH (#244).
    assert (env["EMBEDDING_MODEL"], env["AGENTS_MODEL_PATH"], env["PATH"], env["AGENTS_AUTO_UPDATE"]) == \
        ("test", "/unused", executables.service_path(), "0")
    assert env["EMBEDDING_PROMPTS"] == "off"
    assert (tmp_path / "stage/data/skills_store.npz").read_text() == "live-index"
    assert not (tmp_path / "stage/data/implants_store.npz").exists()

    monkeypatch.setattr(self_update, "_run_command",
                        lambda args, cwd, timeout, *, env=None: subprocess.CompletedProcess(args, 1, "", "no model"))
    with pytest.raises(RuntimeError, match="no model"):
        update.prepare_reindex(controller, str(tmp_path / "stage"))


def test_prepare_reindex_refuses_a_redirected_data_directory(tmp_path):
    from src.daemon import update
    controller = FakeController(tmp_path, tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data/skills_store.npz").write_text("live-index")
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    (tmp_path / "stage").mkdir()
    (tmp_path / "stage/data").symlink_to(elsewhere)  # a target commit may carry a `data` symlink
    with pytest.raises(RuntimeError, match="redirected"):
        update.prepare_reindex(controller, str(tmp_path / "stage"))
    assert not any(elsewhere.iterdir())


def test_failed_ready_restores_code_and_indexes(installation):
    controller, root, old, target = installation
    controller.fail_ready = 1
    assert offline_update(controller)["state"] == "rolled_back"
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.probes == 2


def test_failed_rollback_is_not_retried_and_keeps_recovery_barriers(installation, monkeypatch):
    from src.daemon import update
    controller, _, _, _ = installation
    controller.fail_ready = 1
    failure = RuntimeError("Code rollback failed; maintenance retained")
    attempts = []

    def fail_restore(*args):
        attempts.append(1)
        raise failure

    monkeypatch.setattr(update, "restore_files", fail_restore)
    with pytest.raises(RuntimeError) as caught:
        offline_update(controller)

    assert caught.value is failure
    assert len(attempts) == 1
    assert (controller.directory / "transaction.json").exists()
    assert (controller.directory / "maintenance.json").exists()
    assert not controller.running


@pytest.mark.parametrize("failure_kind", ["wrong_commit", "warmup", "interrupt"])
def test_failed_restored_probation_stops_service_and_retains_recovery(installation, monkeypatch, failure_kind):
    from src.daemon import update
    controller, root, old, target = installation
    controller.fail_ready = 1
    wait_ready = controller.wait_ready
    failure = KeyboardInterrupt("restored warmup interrupted") if failure_kind == "interrupt" else RuntimeError("restored warmup failed")
    restores = []
    restore_files = update.restore_files

    def restore_once(*args):
        restores.append(1)
        return restore_files(*args)

    def restored_ready():
        if controller.probes == 1:
            return wait_ready()
        if failure_kind == "wrong_commit":
            return {"state": "ready", "agents_core_commit": target}
        raise failure

    monkeypatch.setattr(update, "restore_files", restore_once)
    controller.wait_ready = restored_ready
    with pytest.raises(KeyboardInterrupt if failure_kind == "interrupt" else RuntimeError) as caught:
        offline_update(controller)

    if failure_kind != "wrong_commit":
        assert caught.value is failure
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert restores == [1]
    assert not controller.running and controller.probes == 2 and controller.stops == 3
    journal = read_json(controller.directory / "transaction.json")
    assert journal["old_sha"] == old and journal["target_sha"] == target and journal["phase"] == "probation"
    assert (controller.directory / "maintenance.json").exists()
    # Startup consumes the single-use nonce before health verification.
    assert not (controller.directory / "probation.json").exists()
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)


def test_failed_restored_probation_preserves_primary_error_when_stop_fails(installation):
    controller, root, old, _ = installation
    controller.fail_ready = 1
    wait_ready, stop = controller.wait_ready, controller._stop
    failure = RuntimeError("restored health verification failed")
    stop_attempts = []

    def restored_ready():
        if controller.probes == 1:
            return wait_ready()
        raise failure

    def fail_restored_stop():
        stop_attempts.append(controller.probes)
        if controller.probes == 2:
            raise TimeoutError("restored drain timed out")
        stop()

    controller.wait_ready, controller._stop = restored_ready, fail_restored_stop
    with pytest.raises(RuntimeError) as caught:
        offline_update(controller)

    assert caught.value is failure
    assert any("TimeoutError" in note and "recovery barriers retained" in note for note in failure.__notes__)
    assert stop_attempts == [0, 1, 2] and controller.probes == 2
    assert controller.running  # Failed stopping cannot establish process quiescence.
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert (controller.directory / "transaction.json").exists()
    assert (controller.directory / "maintenance.json").exists()
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)


def test_failed_rollback_recovery_retains_barriers_until_verified(installation):
    controller, root, old, _ = installation
    wait_ready = controller.wait_ready
    controller.wait_ready = lambda: {"state": "ready", "agents_core_commit": None}
    with pytest.raises(RuntimeError, match="source commit unknown"):
        offline_update(controller)
    with pytest.raises(RuntimeError, match="source commit unknown"):
        recover(controller)

    assert not controller.running and controller.probes == 3 and controller.stops == 5
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert read_json(controller.directory / "transaction.json")["old_sha"] == old
    assert (controller.directory / "maintenance.json").exists()
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)

    controller.wait_ready = wait_ready
    result = recover(controller)
    assert result["state"] == "rolled_back" and result["health"]["commit_verified"]
    assert controller.running and controller.probes == 4 and controller.stops == 6
    assert not any((controller.directory / name).exists()
                   for name in ("transaction.json", "maintenance.json", "probation.json"))


@pytest.mark.parametrize("failure_kind", ["wrong_commit", "unknown_commit", "warmup", "interrupt"])
def test_failed_recovery_before_mutation_stops_unverified_runtime(installation, failure_kind):
    controller, root, old, target = installation
    wait_ready = controller.wait_ready
    failure = KeyboardInterrupt("recovery interrupted") if failure_kind == "interrupt" else RuntimeError("recovery warmup failed")
    write_json(controller.directory / "transaction.json",
               {"was_running": True, "phase": "draining", "runtime_sha": old})
    write_json(controller.directory / "maintenance.json", {"operation": "update"})

    def failed_ready():
        if failure_kind in ("wrong_commit", "unknown_commit"):
            return {"state": "ready", "agents_core_commit": target if failure_kind == "wrong_commit" else None}
        raise failure

    controller.wait_ready = failed_ready
    with pytest.raises(KeyboardInterrupt if failure_kind == "interrupt" else RuntimeError) as caught:
        recover(controller)

    if failure_kind in ("warmup", "interrupt"):
        assert caught.value is failure
    assert not controller.running and controller.stops == 2 and controller.probes == 1
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert read_json(controller.directory / "transaction.json")["runtime_sha"] == old
    assert (controller.directory / "maintenance.json").exists()
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)

    controller.wait_ready = wait_ready
    assert recover(controller)["state"] == "recovered_before_mutation"
    assert controller.running and controller.stops == 3 and controller.probes == 2
    assert not any((controller.directory / name).exists()
                   for name in ("transaction.json", "maintenance.json", "probation.json"))


def test_recovery_before_mutation_accepts_legacy_health(installation):
    controller, _, old, _ = installation
    write_json(controller.directory / "transaction.json",
               {"was_running": True, "phase": "draining", "runtime_sha": old})
    write_json(controller.directory / "maintenance.json", {"operation": "update"})
    controller.wait_ready = lambda: {"state": "ready"}
    assert recover(controller)["state"] == "recovered_before_mutation"
    assert controller.running and controller.stops == 1 and controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()
    assert not (controller.directory / "maintenance.json").exists()


def test_failed_pre_mutation_restoration_stops_unverified_runtime(installation):
    controller, root, old, _ = installation
    wait_ready = controller.wait_ready
    controller.wait_ready = lambda: {"state": "ready", "agents_core_commit": None}
    # A normal stdio reader makes activation's writer lease fail after the stop.
    with file_lock(root / "data/.sessions.lock", shared=True):
        with pytest.raises(RuntimeError, match="source commit unknown"):
            offline_update(controller)

    assert not controller.running and controller.stops == 2 and controller.probes == 1
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    journal = read_json(controller.directory / "transaction.json")
    assert journal["runtime_sha"] == old and "old_sha" not in journal
    assert (controller.directory / "maintenance.json").exists()
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)

    controller.wait_ready = wait_ready
    assert recover(controller)["state"] == "recovered_before_mutation"
    assert controller.running and not (controller.directory / "maintenance.json").exists()


def test_stdio_reader_defers_update_and_restores_runtime(installation):
    controller, root, old, target = installation
    with file_lock(root / "data/.sessions.lock", shared=True):
        with pytest.raises(BlockingIOError): offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.stops == 1
    assert not (controller.directory / "maintenance.json").exists()
    assert (root / "data/.prepared_update.json").exists()  # the build waits for the next run


def test_drain_timeout_preserves_runtime_and_tree(installation):
    controller, root, old, target = installation
    controller.fail_drain = True
    with pytest.raises(TimeoutError): offline_update(controller)
    assert controller.running
    assert git(root, "rev-parse", "HEAD") == old
    assert not (controller.directory / "transaction.json").exists()


def test_recovery_before_mutation_and_fail_closed_journal(installation):
    controller, root, old, target = installation
    write_json(controller.directory / "transaction.json", {"was_running": True, "phase": "draining"})
    with pytest.raises(RuntimeError): assert_service_safe(controller.directory)
    assert recover(controller)["state"] == "recovered_before_mutation"
    assert controller.running


MARKERS = ("transaction.json", "maintenance.json", "probation.json")


def test_cleanup_removes_the_journal_last(installation, monkeypatch):
    """Review of #1077: cleanup removed transaction.json first, so a controller that died before the other
    markers were gone left maintenance.json without the journal recover reads. Until the journal goes, recover
    finds what to finish or undo, and the work map keeps refusing done."""
    from src.daemon import update
    controller, *_ = installation
    journal = {"phase": "committed", "was_running": True}
    write_json(controller.directory / "transaction.json", journal)
    for name in ("maintenance.json", "probation.json"):
        write_json(controller.directory / name, {})
    unlink = Path.unlink

    def die_at_the_barrier(path, missing_ok=False):
        if path.name == "maintenance.json":
            raise KeyboardInterrupt  # the controller dies part-way through its cleanup
        return unlink(path, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", die_at_the_barrier)
    with pytest.raises(KeyboardInterrupt):
        update.cleanup(controller)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert read_json(controller.directory / "transaction.json") == journal
    assert (controller.directory / "maintenance.json").exists()


def test_an_update_interrupted_at_its_barrier_leaves_the_journal_for_recover(installation, monkeypatch):
    """Review of #1077: the update wrote maintenance.json before its journal, so a controller that died between
    the two left a barrier that recover answered with no_transaction. The journal goes first: recover finds it
    however early the controller died, and verifies the service it restarts."""
    from src.daemon import update
    controller, root, old, _ = installation
    write = update.write_json

    def die_at_the_barrier(path, value):
        if Path(path).name == "maintenance.json":
            raise KeyboardInterrupt  # the controller dies before its second marker
        return write(path, value)
    monkeypatch.setattr(update, "write_json", die_at_the_barrier)
    with pytest.raises(KeyboardInterrupt):
        offline_update(controller)
    monkeypatch.setattr(update, "write_json", write)
    assert (controller.directory / "transaction.json").exists()
    assert read_json(controller.directory / "transaction.json")["phase"] == "draining"
    assert recover(controller)["state"] == "recovered_before_mutation"
    assert controller.running and controller.probes == 1 and git(root, "rev-parse", "HEAD") == old
    assert not any((controller.directory / name).exists() for name in MARKERS)


@pytest.mark.parametrize("journal", [None, {}], ids=["no journal", "an empty journal"])
@pytest.mark.parametrize("left", [["maintenance.json"], ["probation.json", "maintenance.json"]])
def test_recover_removes_markers_left_without_a_journal(installation, journal, left):
    """Review of #1077: an earlier version removed transaction.json first and wrote it second, so a controller
    that died in between left maintenance.json alone; recover answered no_transaction and kept it, and every
    start, update and work-map done stayed refused, naming the recover that changed nothing. Without a journal
    nothing is left to finish or undo, so recover removes the markers and touches nothing else."""
    controller, root, old, _ = installation
    for name in left:
        write_json(controller.directory / name, {"operation": "update"})
    if journal is not None:
        write_json(controller.directory / "transaction.json", journal)
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)
    removed = left + ([] if journal is None else ["transaction.json"])
    assert recover(controller) == {"state": "recovered_without_journal", "removed": removed}
    assert not any((controller.directory / name).exists() for name in MARKERS)
    assert_service_safe(controller.directory)  # the service may start again
    assert controller.running and controller.stops == controller.probes == 0
    assert git(root, "rev-parse", "HEAD") == old
    assert recover(controller) == {"state": "no_transaction"}


def test_done_waits_for_the_update_to_commit_and_for_recover_to_remove_a_barrier(installation, tmp_path,
                                                                                 monkeypatch):
    """The work map refuses done while a failed probation or recover could still put back a version that cannot
    read it (#808): through the new version's probation until the update commits, and while a barrier is left
    without its journal, until recover removes it."""
    from src.workmap.store import WorkmapError, WorkmapStore
    controller, *_ = installation
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(controller.directory))  # as bootstrap.serve sets it
    (tmp_path / "workspace").mkdir()
    maps = WorkmapStore(tmp_path / "workspace")
    maps.apply("task", [{"op": "add_node", "id": "merged", "title": "Merged by hand"}])
    done = [{"op": "update_node", "id": "merged", "status": "done", "reason": "Merged", "ref": "a44964b1"}]
    refused = []
    wait_ready = controller.wait_ready

    def ready():  # the new version serves its probation, and a failure would still roll it back
        with pytest.raises(WorkmapError) as raised:
            maps.apply("task", done)
        refused.append(raised.value.code)
        return wait_ready()
    controller.wait_ready = ready
    assert offline_update(controller)["state"] == "UPDATED" and refused == ["update_in_progress"]
    write_json(controller.directory / "maintenance.json", {"operation": "update"})  # left behind
    with pytest.raises(WorkmapError) as raised:
        maps.apply("task", done)
    assert raised.value.code == "update_in_progress"
    assert recover(controller)["state"] == "recovered_without_journal"
    maps.apply("task", done)
    assert maps.load("task").nodes["merged"]["status"] == "done"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
@pytest.mark.parametrize("name", ["maintenance.json", "transaction.json"])
def test_recover_removes_a_dangling_link_in_place_of_a_barrier(installation, tmp_path, monkeypatch, name):
    """Review of #1077: the work map and stdio servers refuse on a link in a barrier's place even when it dangles
    (os.path.lexists), while recover looked with exists(), answered no_transaction and kept the link."""
    from src.workmap.store import WorkmapError, WorkmapStore
    controller, root, old, _ = installation
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(controller.directory))  # as bootstrap.serve sets it
    (tmp_path / "workspace").mkdir()
    maps = WorkmapStore(tmp_path / "workspace")
    maps.apply("task", [{"op": "add_node", "id": "merged", "title": "Merged by hand"}])
    done = [{"op": "update_node", "id": "merged", "status": "done", "reason": "Merged", "ref": "a44964b1"}]
    (controller.directory / name).symlink_to(tmp_path / "gone.json")
    with pytest.raises(WorkmapError) as raised:
        maps.apply("task", done)
    assert raised.value.code == "update_in_progress"
    assert recover(controller) == {"state": "recovered_without_journal", "removed": [name]}
    assert not os.path.lexists(controller.directory / name)
    maps.apply("task", done)
    assert controller.running and controller.stops == controller.probes == 0
    assert recover(controller) == {"state": "no_transaction"}


def fail_the_first_barrier_removal(monkeypatch, directory, error):
    """Make the first removal of maintenance.json raise *error*; return the journal phases seen at that moment."""
    unlink, phases = Path.unlink, []

    def unlink_once(path, missing_ok=False):
        if path.name == "maintenance.json" and not phases:
            phases.append(read_json(directory / "transaction.json")["phase"])
            raise error
        return unlink(path, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", unlink_once)
    return phases


@pytest.mark.parametrize("failure", ["error", "crash"])
@pytest.mark.parametrize("was_running", [True, False], ids=["running", "stopped"])
def test_an_update_interrupted_in_its_cleanup_after_the_commit_is_kept_and_recover_finishes_it(installation,
                                                                                                monkeypatch, failure,
                                                                                                was_running):
    """Review of #1077: with the journal removed last, an error or a killed controller inside the cleanup after the
    journal said committed left it behind, and the update's own error handler, then recover, rolled the verified
    update back. The cleanup runs outside the rollback now, the journal names the verified commit, and recover
    finishes a committed journal: it verifies the service at that commit, which the update leaves running even when
    it found it stopped, and removes the files."""
    from src.daemon import update
    controller, root, old, target = installation
    if not was_running:  # as the update reads it; the build itself asserts a serving service
        monkeypatch.setattr(controller, "status", lambda: {"state": "stopped"})
    phases = fail_the_first_barrier_removal(monkeypatch, controller.directory,
                                            KeyboardInterrupt() if failure == "crash" else PermissionError("in use"))
    rollback = update.rollback
    if failure == "crash":
        monkeypatch.setattr(update, "rollback", lambda *args: None)  # a killed controller runs no handler
    with pytest.raises(KeyboardInterrupt if failure == "crash" else PermissionError):
        offline_update(controller)
    monkeypatch.setattr(update, "rollback", rollback)
    assert phases == ["committed"]
    assert git(root, "rev-parse", "HEAD") == target and controller.running
    journal = read_json(controller.directory / "transaction.json")
    assert (controller.directory / "maintenance.json").exists()

    result = recover(controller)
    assert git(root, "rev-parse", "HEAD") == target  # recover keeps the verified update
    assert (root / "data/skills_store.npz").read_text() == "new-index"
    assert result["state"] == "recovered_committed"
    assert result["health"]["agents_core_commit"] == target and result["health"]["commit_verified"]
    assert controller.running and controller.probes == 2 and controller.stops == 2
    assert not any((controller.directory / name).exists() for name in MARKERS)
    assert_service_safe(controller.directory)
    assert (journal["phase"], journal["committed_sha"], journal["old_sha"], journal["was_running"]) == \
        ("committed", target, old, was_running)


@pytest.mark.parametrize("identity", [True, False], ids=["commit", "legacy health"])
def test_a_failed_cleanup_after_a_refused_activation_keeps_the_local_edit(installation, monkeypatch, identity):
    """Review of #1077: an activation that refuses a dirty tree still commits the unchanged runtime, and a failure in
    that commit's cleanup rolled it back with git reset --hard, which destroyed the uncommitted edit. recover
    finishes it and, as the update did for its unchanged code, accepts a health that names no commit."""
    controller, root, old, target = installation
    checks = []

    def precheck():
        checks.append(1)
        if len(checks) == 2:  # after the build passed the activation gates
            (root / "README.md").write_text("local edit")
    phases = fail_the_first_barrier_removal(monkeypatch, controller.directory, PermissionError("in use"))
    with pytest.raises(PermissionError):
        offline_update(controller, expected_target=target, precheck=precheck)
    assert phases == ["committed"]
    assert (root / "README.md").read_text() == "local edit" and git(root, "rev-parse", "HEAD") == old
    assert read_json(controller.directory / "transaction.json")["committed_sha"] == old
    if not identity:  # a runtime from before commit health
        controller.wait_ready = lambda: {"state": "ready", "pid": 123}

    result = recover(controller)
    assert (root / "README.md").read_text() == "local edit" and git(root, "rev-parse", "HEAD") == old
    assert result["state"] == "recovered_committed" and result["health"]["commit_verified"] is identity
    assert result["health"].get("agents_core_commit") == (old if identity else None)
    assert not any((controller.directory / name).exists() for name in MARKERS)


@pytest.mark.parametrize("failure", ["warmup", "no identity"])
def test_a_committed_journal_stays_committed_when_the_probation_of_recover_fails(installation, monkeypatch,
                                                                                 failure):
    """A recover whose probation fails stops the service and keeps the journal committed, so the next recover
    finishes the update instead of rolling it back. A service that names no commit fails it, as it would have failed
    the update's own probation: a candidate without identity never counts as the applied update."""
    controller, root, old, target = installation
    fail_the_first_barrier_removal(monkeypatch, controller.directory, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        offline_update(controller)
    wait_ready = controller.wait_ready
    if failure == "warmup":
        controller.fail_ready = 1
    else:
        controller.wait_ready = lambda: {"state": "ready", "pid": 123}
    with pytest.raises(RuntimeError, match="warmup" if failure == "warmup" else "source commit unknown"):
        recover(controller)
    controller.wait_ready = wait_ready
    assert not controller.running
    assert read_json(controller.directory / "transaction.json")["phase"] == "committed"
    with pytest.raises(RuntimeError, match="maintenance"):
        assert_service_safe(controller.directory)

    assert recover(controller)["state"] == "recovered_committed"
    assert git(root, "rev-parse", "HEAD") == target and controller.running
    assert not any((controller.directory / name).exists() for name in MARKERS)


def test_an_update_whose_committed_write_fails_is_left_to_recover(installation, monkeypatch):
    """The rollback handler does not cover the committed write either: one that raised may have landed, so only the
    journal on disk says which way recover goes, and the tree allows both. One that did not land leaves the journal
    at probation, which recover rolls back."""
    from src.daemon import update
    controller, root, old, target = installation
    write = update.write_json

    def refuse_the_commit(path, value):
        if Path(path).name == "transaction.json" and value.get("phase") == "committed":
            raise OSError("disk full")
        return write(path, value)
    monkeypatch.setattr(update, "write_json", refuse_the_commit)
    with pytest.raises(OSError, match="disk full"):
        offline_update(controller)
    monkeypatch.setattr(update, "write_json", write)
    assert git(root, "rev-parse", "HEAD") == target and controller.running  # the controller undid nothing
    assert read_json(controller.directory / "transaction.json")["phase"] == "probation"
    assert recover(controller)["state"] == "rolled_back"
    assert git(root, "rev-parse", "HEAD") == old
    assert not any((controller.directory / name).exists() for name in MARKERS)


def test_a_missing_manifest_fails_closed_before_build_or_stop(installation):
    """A requirements change whose revisions have no pyproject.toml cannot be verified."""
    controller, root, old, target = installation
    git(root, "reset", "--hard", target)
    (root / "requirements.txt").write_text("new-package==1\n")
    git(root, "add", "."); git(root, "commit", "-m", "dependencies")
    git(root, "push", "origin", "main")
    git(root, "reset", "--hard", old)
    with pytest.raises(RuntimeError, match="pyproject.toml must exist in both revisions"):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.stops == 0 and controller.builds == 0


def publish_pyproject_update(root, target, before, after):
    """Put a manifest on the installed base and publish an exact target change."""
    git(root, "reset", "--hard", target)
    (root / "pyproject.toml").write_text(before)
    git(root, "add", "pyproject.toml")
    git(root, "commit", "-qm", "installed manifest")
    base = git(root, "rev-parse", "HEAD")
    (root / "pyproject.toml").write_text(after)
    git(root, "commit", "-qam", "target manifest")
    changed = git(root, "rev-parse", "HEAD")
    git(root, "push", "origin", "main")
    git(root, "reset", "--hard", base)
    return base, changed


def test_metadata_and_new_extra_can_activate_without_environment_maintenance(installation):
    from tests.test_daemon_update_dependencies import MANIFEST
    controller, root, _, target = installation
    after = MANIFEST.replace('version = "1.0"', 'version = "2.0"')
    after += 'thread-status = ["claude-agent-sdk==0.2.168"]\n'
    after += '\n[tool.setuptools.package-data]\n"src.context_compaction" = ["cursor_ui.js"]\n'
    _, changed = publish_pyproject_update(root, target, MANIFEST, after)
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and result["health"]["agents_core_commit"] == changed
    assert git(root, "rev-parse", "HEAD") == changed and controller.stops == 1


def test_an_environment_change_for_a_service_outside_venv_refuses_before_build_or_stop(installation):
    """The service's interpreter must be the installation's .venv: only that one can be switched (#181)."""
    from tests.test_daemon_update_dependencies import MANIFEST
    controller, root, _, target = installation
    git(root, "reset", "--hard", target)
    (root / "requirements.txt").write_text("mcp==1.28.1\n")
    git(root, "add", "requirements.txt"); git(root, "commit", "-qm", "requirements")
    git(root, "push", "-q", "origin", "main")
    base, _ = publish_pyproject_update(root, git(root, "rev-parse", "HEAD"), MANIFEST,
                                       MANIFEST.replace("httpx>=0.28,<0.29", "httpx>=1"))
    with pytest.raises(RuntimeError, match="not the installation's interpreter"):
        offline_update(controller)
    assert git(root, "rev-parse", "HEAD") == base and controller.stops == controller.builds == 0


@pytest.fixture
def model_switch(installation, monkeypatch):
    """An installation whose service.json predates the current model generation."""
    from src.daemon import control, update
    controller, root, old, target = installation
    controller.config = {key: value for key, value in controller.config.items() if key != "model_generation"}
    write_json(controller.directory / "service.json", controller.config)
    downloads = []

    def switched(config):
        assert controller.running  # the download happens before the service stops
        with pytest.raises(BlockingIOError):  # and under the control lock
            with file_lock(controller.directory / "control.lock", blocking=False): pass
        downloads.append(config["model"])
        return {**config, "model": DEFAULT_MODEL, "model_generation": GENERATION,
                "model_artifact": "export@rev", "model_path": "/cache/local/copy"}

    rebuilt = []

    def reindex(current):
        assert not current.running
        with pytest.raises(BlockingIOError):  # the leases stay held while the stores rebuild
            with file_lock(root / "data/.sessions.lock", shared=True, blocking=False): pass
        assert read_json(current.directory / "service.json")["model"] == DEFAULT_MODEL
        rebuilt.append(current.config["model"])
        (root / "data/skills_store.npz").write_text("default-model-index")

    monkeypatch.setattr(control, "switched_model_config", switched)
    monkeypatch.setattr(update, "reindex", reindex)
    return controller, root, old, target, downloads, rebuilt


def test_update_switches_the_service_to_the_default_model_once(model_switch):
    controller, root, old, target, downloads, rebuilt = model_switch
    result = offline_update(controller)

    assert result["state"] == "UPDATED" and result["model"] == DEFAULT_MODEL and result["model_from"] == "test"
    assert git(root, "rev-parse", "HEAD") == target
    config = read_json(controller.directory / "service.json")
    assert (config["model"], config["model_path"], config["model_generation"]) == (DEFAULT_MODEL, "/cache/local/copy", GENERATION)
    assert config["autostart"] is True and config["installation"] == str(root)
    assert rebuilt == [DEFAULT_MODEL]
    assert (root / "data/skills_store.npz").read_text() == "default-model-index"
    assert controller.probes == 1
    assert not (controller.directory / "transaction.json").exists()

    # A later update keeps the model, including one the operator chose after the switch.
    assert offline_update(controller)["state"] == "UP_TO_DATE"
    assert downloads == ["test"] and rebuilt == [DEFAULT_MODEL]


def test_up_to_date_installation_still_switches_its_model(model_switch):
    controller, root, old, target, downloads, rebuilt = model_switch
    git(root, "merge", "--ff-only", target)

    result = offline_update(controller)

    assert result["state"] == "UP_TO_DATE" and result["model"] == DEFAULT_MODEL
    assert read_json(controller.directory / "service.json")["model"] == DEFAULT_MODEL
    assert controller.probes == 1


@pytest.mark.parametrize("failure", ["probation", "reindex"])
def test_failed_model_switch_restores_model_code_and_indexes(model_switch, monkeypatch, failure):
    from src.daemon import update
    controller, root, old, target, downloads, rebuilt = model_switch
    if failure == "probation":
        controller.fail_ready = 1
        assert offline_update(controller)["state"] == "rolled_back"
    else:
        def broken(current):
            (root / "data/skills_store.npz").write_text("torn")
            raise RuntimeError("reindex failed")
        monkeypatch.setattr(update, "reindex", broken)
        with pytest.raises(RuntimeError, match="reindex failed"):
            offline_update(controller)

    config = read_json(controller.directory / "service.json")
    assert config["model"] == "test" and "model_generation" not in config
    assert controller.config["model"] == "test"
    assert git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert controller.running
    assert not (controller.directory / "transaction.json").exists()


def test_recover_restores_an_interrupted_model_switch(model_switch, monkeypatch):
    from src.daemon import update
    controller, root, old, target, downloads, rebuilt = model_switch
    git(root, "merge", "--ff-only", target)

    def crash(current):
        raise KeyboardInterrupt  # the controller dies; rollback is left to recover
    monkeypatch.setattr(update, "reindex", crash)
    rollback = update.rollback
    monkeypatch.setattr(update, "rollback", lambda *args: None)
    with pytest.raises(KeyboardInterrupt):
        offline_update(controller)
    assert read_json(controller.directory / "service.json")["model"] == DEFAULT_MODEL
    monkeypatch.setattr(update, "rollback", rollback)

    controller.config = read_json(controller.directory / "service.json")
    assert recover(controller)["state"] == "rolled_back"
    assert read_json(controller.directory / "service.json")["model"] == "test"
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert not (controller.directory / "transaction.json").exists()


def test_failed_file_update_leaves_the_model_switch_pending(model_switch, monkeypatch):
    from src.daemon import update
    controller, root, old, target, downloads, rebuilt = model_switch
    monkeypatch.setattr(update, "prepare_reindex", lambda current, staging_dir: False)

    assert offline_update(controller)["state"] == "PREPARE_REINDEX_FAILED"

    config = read_json(controller.directory / "service.json")
    assert config["model"] == "test" and "model_generation" not in config
    assert rebuilt == []
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.stops == 0


def test_failed_activation_leaves_the_model_switch_pending(model_switch, monkeypatch):
    controller, root, old, target, downloads, rebuilt = model_switch

    def failed_move(staging_dir, repo_root, stores):
        raise OSError("disk full")
    monkeypatch.setattr(self_update, "_activate_staged_stores", failed_move)

    assert offline_update(controller)["state"] == "ACTIVATE_MOVE_FAILED"
    assert read_json(controller.directory / "service.json")["model"] == "test"
    assert rebuilt == []
    assert git(root, "rev-parse", "HEAD") == old
    assert controller.running and controller.probes == 1


def test_update_refuses_a_service_uninstalled_meanwhile(model_switch):
    controller, root, old, target, downloads, rebuilt = model_switch
    (controller.directory / "service.json").unlink()
    with pytest.raises(RuntimeError, match="not installed"):
        offline_update(controller)
    assert downloads == [] and git(root, "rev-parse", "HEAD") == old


# --- Update channel: switching branches inside the transaction (#381) -------

def _channel(root):
    from tests.test_update_channel import push_dev
    return push_dev(root)


def _upstream(root, branch):
    return (git(root, "config", f"branch.{branch}.remote"), git(root, "config", f"branch.{branch}.merge"))


def test_a_switch_whose_activation_failed_reports_no_branch_change(installation, monkeypatch):
    """CodeRabbit on #394: the result named a switch that a failed activation had undone."""
    from src import update_channel
    controller, root, old, target = installation
    _channel(root)
    update_channel.set_branch(root, "dev")
    run_git = self_update._run_git

    def refuse_checkout(args, cwd, timeout):
        if args[0] == "checkout" and "-B" in args:
            return subprocess.CompletedProcess(args, 1, "", "checkout refused")
        return run_git(args, cwd, timeout)
    monkeypatch.setattr(self_update, "_run_git", refuse_checkout)

    result = offline_update(controller)
    assert result["state"] == "ACTIVATE_MERGE_FAILED"
    assert "branch" not in result and "branch_from" not in result
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "HEAD") == old


def test_channel_set_dev_switches_the_next_update_to_dev(installation):
    from src import update_channel
    controller, root, old, target = installation
    tip = _channel(root)
    update_channel.set_branch(root, "dev")
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and result["branch"] == "dev" and result["branch_from"] == "main"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "dev" and git(root, "rev-parse", "HEAD") == tip
    assert _upstream(root, "dev") == ("origin", "refs/heads/dev")
    # Built while serving, then one stop for activation and probation.
    assert controller.builds == 1 and controller.stops == 1 and controller.probes == 1
    assert (root / "data/skills_store.npz").read_text() == "new-index"
    assert git(root, "rev-parse", "main") == old  # the previous branch stays where it was
    assert update_channel.show(root, network=False)["checked_out"] == "dev"
    assert not (controller.directory / "transaction.json").exists()
    assert offline_update(controller)["state"] == "UP_TO_DATE"


def test_failed_probation_after_a_switch_returns_to_main_with_the_previous_stores(installation):
    from src import update_channel
    controller, root, old, target = installation
    _channel(root)
    update_channel.set_branch(root, "dev")
    controller.fail_ready = 1
    result = offline_update(controller)
    assert result["state"] == "rolled_back"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "HEAD") == old
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert subprocess.run([GIT, "-C", str(root), "rev-parse", "--verify", "--quiet", "refs/heads/dev"],
                          capture_output=True).returncode == 1  # the switch created it; the rollback removed it
    assert not (controller.directory / "transaction.json").exists() and controller.running


def test_a_downgrade_is_refused_until_it_is_confirmed(installation):
    from src import update_channel
    controller, root, old, target = installation
    tip = _channel(root)
    update_channel.set_branch(root, "dev")
    assert offline_update(controller)["state"] == "UPDATED"
    stops = controller.stops
    # A hand-edited setting back to main, previous dev: HEAD (dev) has a commit origin/main lacks.
    env = root / ".env"
    env.write_text(env.read_text().replace("AGENTS_AUTO_UPDATE_BRANCH=dev", "AGENTS_AUTO_UPDATE_BRANCH=main")
                   .replace("AGENTS_AUTO_UPDATE_PREVIOUS_BRANCH=main", "AGENTS_AUTO_UPDATE_PREVIOUS_BRANCH=dev"))
    assert offline_update(controller)["state"] == "SKIPPED_DOWNGRADE"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "dev" and controller.stops == stops
    update_channel.set_branch(root, "main", allow_downgrade=True)
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and result["branch"] == "main"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "HEAD") == target
    assert _upstream(root, "main") == ("origin", "refs/heads/main")
    assert git(root, "rev-parse", "dev") == tip


def test_a_third_branch_is_left_alone(installation):
    from src import update_channel
    controller, root, old, target = installation
    _channel(root)
    update_channel.set_branch(root, "dev")
    git(root, "checkout", "--quiet", "-b", "experiment")
    assert offline_update(controller)["state"] == "SKIPPED_WRONG_BRANCH"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "experiment" and controller.stops == 0


def test_an_exported_branch_overrides_env_for_one_command(installation, monkeypatch):
    from src import update_channel
    controller, root, old, target = installation
    _channel(root)
    update_channel.set_branch(root, "dev")
    monkeypatch.setenv("AGENTS_AUTO_UPDATE_BRANCH", "main")
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and "branch" not in result
    assert "overrides .env (dev)" in result["note"]
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "HEAD") == target


# --- Review round 1 (#381) ---------------------------------------------------

def test_an_exported_main_never_moves_a_dev_installation_after_a_release(installation, monkeypatch):
    """txn-1: on dev with .env dev / previous main, an exported main (a release that contains HEAD)
    leaves the checkout on dev and says that the environment overrode .env."""
    from src import update_channel
    from tests.test_update_channel import release
    controller, root, old, target = installation
    tip = _channel(root)
    release(root)
    git(root, "checkout", "--quiet", "-B", "dev", tip)
    (root / ".env").write_text("AGENTS_AUTO_UPDATE_BRANCH=dev\nAGENTS_AUTO_UPDATE_PREVIOUS_BRANCH=main\n")
    monkeypatch.setenv("AGENTS_AUTO_UPDATE_BRANCH", "main")
    result = offline_update(controller)
    assert result["state"] == "SKIPPED_WRONG_BRANCH" and "overrides .env (dev)" in result["note"]
    assert git(root, "symbolic-ref", "--short", "HEAD") == "dev" and git(root, "rev-parse", "HEAD") == tip
    assert controller.stops == 0 and update_channel.read(root, environ={}).branch == "dev"


def test_main_after_a_release_switches_to_dev_without_a_confirmation(installation):
    """txn-2: a release merge commit on main does not make main -> dev a downgrade."""
    from src import update_channel
    from tests.test_update_channel import release
    controller, root, old, target = installation
    tip = _channel(root)
    merge = release(root)
    git(root, "merge", "--quiet", "--ff-only", merge)
    assert update_channel.set_branch(root, "dev")["downgrade"] is False
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and result["branch"] == "dev"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "dev" and git(root, "rev-parse", "HEAD") == tip


def test_a_channel_saved_during_the_build_defers_the_activation(installation, monkeypatch):
    """txn-3: the owner saves main again while the main -> dev switch builds: nothing switches."""
    from src import update_channel
    from src.daemon import update
    controller, root, old, target = installation
    _channel(root)
    update_channel.set_branch(root, "dev")
    real = update.prepare

    def prepare_then_save(*args, **kwargs):
        status = real(*args, **kwargs)
        update_channel.set_branch(root, "main")  # the page or `channel set`, under the channel lock only
        return status
    monkeypatch.setattr(update, "prepare", prepare_then_save)
    result = offline_update(controller)
    assert result == {"state": "deferred", "reason": "update channel changed during the build"}
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "HEAD") == old
    assert controller.stops == 0
    # fixes-1: the refused switch build goes; an up-to-date channel would never run this again.
    assert self_update._read_prepared_marker() is None and not any((root / "data/.prepared").glob("*"))
    monkeypatch.setattr(update, "prepare", real)
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and "branch" not in result
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "HEAD") == target


def test_failed_probation_restores_the_target_branchs_upstream(installation):
    """txn-5: the switch rewrote branch.dev.remote/merge; the controller's rollback restores them."""
    from src import update_channel
    controller, root, old, target = installation
    _channel(root)
    git(root, "branch", "dev", old)
    git(root, "config", "branch.dev.remote", "upstream-x")
    git(root, "config", "branch.dev.merge", "refs/heads/foo")
    update_channel.set_branch(root, "dev")
    controller.fail_ready = 1
    assert offline_update(controller)["state"] == "rolled_back"
    assert git(root, "symbolic-ref", "--short", "HEAD") == "main" and git(root, "rev-parse", "dev") == old
    assert _upstream(root, "dev") == ("upstream-x", "refs/heads/foo")


# --- Dependencies: the target's Python environment (#181) ----------------------

# As in tests/test_environments.py: Windows refuses delivery into the setup directory;
# the linked_installation tests run there too.
posix_delivery = pytest.mark.skipif(os.name == "nt", reason="Windows refuses delivery into the setup directory")


@pytest.fixture
def venv_installation(installation, tmp_path, monkeypatch):
    """A service on the installation's setup ``.venv`` with both manifests; fake venv/pip builds."""
    from src import environments
    from tests.test_environments import PROJECT, FakeBuilder, make_environment
    controller, root, old, target = installation
    base = tmp_path / "base/bin/python3"
    base.parent.mkdir(parents=True)
    base.write_text("base interpreter")
    make_environment(root / ".venv", record=False, packages=("mcp",), base=base)
    git(root, "reset", "--hard", target)
    (root / "pyproject.toml").write_text(PROJECT)
    (root / "requirements.txt").write_text("mcp==1.28.1\n")
    git(root, "add", "pyproject.toml", "requirements.txt"); git(root, "commit", "-qm", "manifests")
    git(root, "push", "-q", "origin", "main")
    controller.config["python"] = environments.python_path(root / ".venv")
    write_json(controller.directory / "service.json", controller.config)

    builder, real = FakeBuilder(), self_update._run_command

    def run(args, cwd, timeout, *, env=None):
        # The base interpreter's version probe and venv, and pip of a new environment.
        if args[0] == str(base) or list(args[1:3]) == ["-m", "pip"]:
            assert controller.running  # the environment is built while the service serves
            return builder(args, cwd=cwd, timeout=timeout, env=env)
        return real(args, cwd, timeout, env=env)
    monkeypatch.setattr(self_update, "_run_command", run)
    return SimpleNamespace(controller=controller, root=root, base=git(root, "rev-parse", "HEAD"),
                           builder=builder, staged_with=controller.staged_with)


def publish_requirements(root, base, content):
    """Publish a requirements.txt change on top of *base* and leave the installation at *base*."""
    (root / "requirements.txt").write_text(content)
    git(root, "commit", "-qam", "requirements")
    changed = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "main")
    git(root, "reset", "--hard", base)
    return changed


@posix_delivery
def test_a_dependency_update_builds_while_serving_and_switches_venv_in_maintenance(venv_installation, monkeypatch):
    from src import environments
    env = venv_installation
    controller, root = env.controller, env.root
    target = publish_requirements(root, env.base, "mcp==2\n")
    seen = []
    start = controller._start

    def probation(probation=None):
        # The restarted service finds .venv on the new environment, and the journal names the old one.
        journal = read_json(controller.directory / "transaction.json")
        seen.append((environments.state(str(root)), journal["environment"]))
        start(probation)
    monkeypatch.setattr(controller, "_start", probation)

    result = offline_update(controller)
    assert result["state"] == "UPDATED" and git(root, "rev-parse", "HEAD") == target
    (state, planned), = seen
    assert state == {"kind": "link", "name": planned["to"]} and planned["previous"]["kind"] == "directory"
    assert env.staged_with == [environments.python_path(root / ".venvs" / planned["to"])]
    assert controller.stops == 1 and not (controller.directory / "transaction.json").exists()
    assert (root / ".venvs" / planned["previous"]["legacy"] / "pyvenv.cfg").exists()


@posix_delivery
def test_a_failed_probation_restores_the_environment_with_the_code_and_stores(venv_installation):
    from src import environments
    env = venv_installation
    controller, root = env.controller, env.root
    publish_requirements(root, env.base, "mcp==2\n")
    controller.fail_ready = 1
    result = offline_update(controller)
    assert result["state"] == "rolled_back" and git(root, "rev-parse", "HEAD") == env.base
    assert environments.state(str(root)) == {"kind": "directory"} and (root / ".venv/pyvenv.cfg").exists()
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert not (controller.directory / "transaction.json").exists()


@posix_delivery
def test_recover_restores_the_environment_of_an_interrupted_update(venv_installation, monkeypatch):
    from src.daemon import update
    from src import environments
    env = venv_installation
    controller, root = env.controller, env.root
    publish_requirements(root, env.base, "mcp==2\n")
    probation, rollback = update.probation, update.rollback

    def failed(*args, **kwargs):
        raise RuntimeError("candidate warmup failed")

    def dies(*args):
        raise KeyboardInterrupt  # the controller dies before its own rollback
    monkeypatch.setattr(update, "probation", failed)
    monkeypatch.setattr(update, "rollback", dies)
    with pytest.raises(KeyboardInterrupt):
        offline_update(controller)
    assert environments.state(str(root))["kind"] == "link"
    assert read_json(controller.directory / "transaction.json")["environment"]["previous"]["kind"] == "directory"
    monkeypatch.setattr(update, "probation", probation)
    monkeypatch.setattr(update, "rollback", rollback)
    assert recover(controller)["state"] == "rolled_back"
    assert environments.state(str(root)) == {"kind": "directory"} and git(root, "rev-parse", "HEAD") == env.base


@posix_delivery
def test_a_failed_environment_build_leaves_the_service_serving(venv_installation):
    env = venv_installation
    controller, root = env.controller, env.root
    publish_requirements(root, env.base, "mcp==2\n")
    env.builder.fail = "pip"
    result = offline_update(controller)
    assert result["state"] == "PREPARE_ENVIRONMENT_FAILED" and "ResolutionImpossible" in result["reason"]
    assert controller.running and controller.stops == 0 and git(root, "rev-parse", "HEAD") == env.base
    assert list((root / ".venvs").iterdir()) == []


ACTIVE = "py313-" + "d" * 12


@pytest.fixture
def linked_installation(venv_installation):
    """The same service after its first switch: ``.venv`` links into ``.venvs``, by a junction on Windows,
    the only layout Windows delivers into."""
    from src import environments
    root = venv_installation.root
    shutil.copytree(root / ".venv", root / ".venvs" / ACTIVE)
    environments.switch(str(root), environments.plan(str(root), ACTIVE, now=0))
    return venv_installation


def test_a_dependency_update_repoints_a_linked_venv(linked_installation):
    """Runs on Windows too: the build, the activation and the journal of a junction switch."""
    from src import environments
    env = linked_installation
    controller, root = env.controller, env.root
    target = publish_requirements(root, env.base, "mcp==2\n")
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and git(root, "rev-parse", "HEAD") == target
    current = environments.state(str(root))
    assert current["kind"] == "link" and current["name"] != ACTIVE
    assert env.staged_with == [environments.python_path(root / ".venvs" / current["name"])]
    assert controller.stops == 1 and not (controller.directory / "transaction.json").exists()


def test_a_failed_probation_repoints_a_linked_venv_back(linked_installation):
    from src import environments
    env = linked_installation
    controller, root = env.controller, env.root
    publish_requirements(root, env.base, "mcp==2\n")
    controller.fail_ready = 1
    result = offline_update(controller)
    assert result["state"] == "rolled_back" and git(root, "rev-parse", "HEAD") == env.base
    assert environments.state(str(root)) == {"kind": "link", "name": ACTIVE}
    assert not (controller.directory / "transaction.json").exists()


def test_the_service_reindex_runs_the_interpreter_it_is_given(installation, monkeypatch, tmp_path):
    controller, root, _, _ = installation
    commands = []

    def run(args, cwd, timeout, *, env=None):
        commands.append((args, cwd))
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(self_update, "_run_command", run)
    assert real_prepare_reindex(controller, str(tmp_path / "staged"), python="/x/python")
    assert real_prepare_reindex(controller, str(tmp_path / "staged"))
    assert commands == [(["/x/python", "-m", "src.reindex"], str(tmp_path / "staged")),
                        ([controller.config["python"], "-m", "src.reindex"], str(tmp_path / "staged"))]


@posix_delivery
def test_a_failed_environment_switch_restores_code_stores_and_venv(venv_installation, monkeypatch):
    from src import environments
    env = venv_installation
    controller, root = env.controller, env.root
    publish_requirements(root, env.base, "mcp==2\n")

    def interrupted(installation, planned):
        os.rename(os.path.join(installation, ".venv"),
                  os.path.join(installation, ".venvs", planned["previous"]["legacy"]))
        raise OSError("no space for the link")
    monkeypatch.setattr(environments, "switch", interrupted)
    result = offline_update(controller)
    assert result["state"] == "ACTIVATE_ENVIRONMENT_FAILED" and git(root, "rev-parse", "HEAD") == env.base
    assert environments.state(str(root)) == {"kind": "directory"}
    assert (root / "data/skills_store.npz").read_text() == "old-index"
    assert not (controller.directory / "transaction.json").exists() and controller.running


def test_a_comment_only_requirements_change_updates_without_an_environment(venv_installation):
    """#364: a comment in requirements.txt changes no package; the update applies on the setup .venv."""
    from src import environments
    env = venv_installation
    controller, root = env.controller, env.root
    target = publish_requirements(root, env.base, "# the MCP server\nmcp==1.28.1   # pinned\n\n")
    result = offline_update(controller)
    assert result["state"] == "UPDATED" and git(root, "rev-parse", "HEAD") == target
    assert env.builder.builds == [] and env.staged_with == [None]
    assert environments.state(str(root)) == {"kind": "directory"}


def test_malformed_toml_is_refused_with_its_reason(venv_installation):
    env = venv_installation
    controller, root = env.controller, env.root
    (root / "pyproject.toml").write_text("not valid TOML !\n")
    git(root, "commit", "-qam", "broken manifest")
    git(root, "push", "-q", "origin", "main")
    git(root, "reset", "--hard", env.base)
    with pytest.raises(RuntimeError, match="cannot verify environment compatibility"):
        offline_update(controller)
    assert controller.running and controller.stops == 0 and env.builder.calls == []


def test_a_bridge_package_change_is_refused_before_build_or_stop(venv_installation):
    env = venv_installation
    controller, root = env.controller, env.root
    (root / "bridge").mkdir()
    (root / "bridge/package.json").write_text("{}\n")
    git(root, "add", "bridge/package.json"); git(root, "commit", "-qm", "bridge")
    git(root, "push", "-q", "origin", "main")
    git(root, "reset", "--hard", env.base)
    with pytest.raises(RuntimeError, match="bridge"):
        offline_update(controller)
    assert controller.running and controller.stops == 0 and env.builder.calls == []


# --- channel show after a service update (#440) ------------------------------------------------

# What a scheduled run of the service left in its state directory, and what an updater records in the
# installation (`self_update._write_state`): the same activation, as the issue observed it.
SERVICE_RUN = {"time": "2026-10-15T17:49:40+00:00", "head": "d503b39", "target": "b76968b", "state": "UPDATED"}
# Runs that do not report the update `activation()` records: a later check, another target, another start,
# or no commits at all.
OTHER_RUNS = [{**SERVICE_RUN, "state": "up_to_date"}, {**SERVICE_RUN, "target": "e5f6a7b"},
              {**SERVICE_RUN, "head": "a1b2c3d"}, {"state": "UPDATED"}]


def activation(by=None, old="d503b39", new="b76968b"):
    record = {"status": "ACTIVATED", "old_sha": old, "new_sha": new, "ts": "2026-10-15T17:49:26+0000"}
    return record if by is None else {**record, "by": by}


def last_update(installation, *, service=None, recorded=None, state=True):
    """``channel show``'s last updates after the service's scheduled run left *service* and an updater *recorded*."""
    from src import update_channel
    controller, root, *_ = installation
    if service is not None:
        (controller.directory / "auto-update.json").write_text(json.dumps(service))
    if recorded is not None:
        (root / "data" / ".last_update.json").write_text(json.dumps(recorded))
    shown = update_channel.show(root, state_dir=controller.directory if state else None, network=False)
    return shown["last_update"]


def test_show_lists_the_services_own_activation_once_as_the_services(installation):
    """The scheduled run's `UPDATED` and the transaction's `ACTIVATED` are one update, not a service one and a stdio one."""
    assert last_update(installation, service=SERVICE_RUN, recorded=activation("service")) == {
        "service": SERVICE_RUN, "stdio": None}


def test_show_lists_a_stdio_servers_activation_as_stdio_and_identifiable(installation):
    assert last_update(installation, recorded=activation("stdio")) == {
        "service": None, "stdio": activation("stdio")}


def test_show_lists_the_service_and_a_later_stdio_activation_each_once(installation):
    later = activation("stdio", old="b76968b", new="c0ffee1")
    assert last_update(installation, service=SERVICE_RUN, recorded=later) == {"service": SERVICE_RUN, "stdio": later}


def test_show_does_not_overrule_a_recorded_stdio_writer_with_a_run(installation):
    assert last_update(installation, service=SERVICE_RUN, recorded=activation("stdio")) == {
        "service": SERVICE_RUN, "stdio": activation("stdio")}


def test_show_keeps_a_manual_service_update_visible_under_activation(installation):
    """A manual `update` writes no scheduled-run result; its record is all `channel show` has of it."""
    assert last_update(installation, recorded=activation("service")) == {
        "service": None, "stdio": None, "activation": activation("service")}


def test_show_keeps_the_services_activation_visible_after_a_run_that_found_nothing_to_do(installation):
    later = {"time": "2026-10-15T18:04:40+00:00", "state": "up_to_date", "head": "b76968b"}
    assert last_update(installation, service=later, recorded=activation("service")) == {
        "service": later, "stdio": None, "activation": activation("service")}


def test_show_without_the_service_lists_its_activation_under_activation_not_stdio(installation):
    assert last_update(installation, recorded=activation("service"), state=False) == {
        "stdio": None, "activation": activation("service")}


@pytest.mark.parametrize("run", OTHER_RUNS)
def test_a_run_for_another_update_does_not_report_the_services_activation(installation, run):
    assert last_update(installation, service=run, recorded=activation("service")) == {
        "service": run, "stdio": None, "activation": activation("service")}


def test_show_keeps_a_record_from_before_the_writer_was_recorded_under_stdio(installation):
    """Nothing says who wrote it: it stays where it was listed, until the next activation names its writer."""
    assert last_update(installation, recorded=activation()) == {"service": None, "stdio": activation()}


def test_show_lists_a_record_from_before_the_writer_was_recorded_once_when_the_run_reports_it(installation):
    """The update that brings `by` is activated by the code before it: its record names no writer, and the
    scheduled run reports the same two commits. A stdio server never updates an installation a service serves."""
    assert last_update(installation, service=SERVICE_RUN, recorded=activation()) == {
        "service": SERVICE_RUN, "stdio": None}


@pytest.mark.parametrize("run", OTHER_RUNS)
def test_a_run_for_another_update_leaves_a_record_without_a_writer_under_stdio(installation, run):
    assert last_update(installation, service=run, recorded=activation()) == {"service": run, "stdio": activation()}


def test_a_record_without_commits_is_never_reported_by_a_run(installation):
    record = {"status": "ACTIVATED", "ts": "2026-10-15T17:49:26+0000"}
    assert last_update(installation, service={"state": "UPDATED"}, recorded=record) == {
        "service": {"state": "UPDATED"}, "stdio": record}


def test_a_manual_service_update_is_listed_as_the_services_and_not_as_a_stdio_update(installation):
    """End to end: the transaction's own record names the service, and `channel show` lists it under
    `activation`, not `stdio`."""
    from src import update_channel
    controller, root, old, target = installation
    assert offline_update(controller)["state"] == "UPDATED"
    recorded = json.loads((root / "data" / ".last_update.json").read_text())
    assert (recorded["by"], recorded["old_sha"], recorded["new_sha"]) == ("service", old, target)
    assert update_channel.show(root, state_dir=controller.directory, network=False)["last_update"] == {
        "service": None, "stdio": None, "activation": recorded}

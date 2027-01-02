"""Keep the test suite away from the live install's derived data (issue #68).

The checkout this suite runs from is usually also the live install: the shared
daemon and stdio servers read ``data/skills_store.*``, ``data/implants_store.*``
and their hash files from here. Two things used to let tests rewrite them:

* ``src.engine.enrichment`` builds ``SkillRetriever()``/``ImplantRetriever()`` on
  first use (``get_skill_retriever()``), and they reindex into ``DATA_DIR``
  whenever the stored hash does not match. pytest does not load ``.env``, so ``EMBEDDING_MODEL`` fell back to
  MiniLM, the hash never matched, and the live stores were rebuilt under the
  wrong model.
* ``src.self_update`` derives ``STATE_FILE``/``CHECK_STAMP``/``LOCK_FILE`` from
  ``INSTALL_DATA_DIR`` at import time, so tests that do not redirect them write
  the live ``data/.last_update.json``.

This runs at module level because pytest imports ``conftest.py`` before it
collects test modules, and the retrievers bind their paths when first built. It
patches ``src.engine.config`` attributes instead of adding an environment hook:
an env var would be inherited by the staged-update ``src.reindex`` subprocess
(``src/self_update.py``) and redirect its stores out of the worktree.
"""
import atexit
import os
import shutil
import sys
import tempfile
import time

from dotenv import dotenv_values

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIVE_DATA_DIR = os.path.join(_REPO_ROOT, "data")

# Stores and their hash files: copying them lets the retrievers see a matching
# hash and skip re-embedding. On a host without the same fastembed snapshot the
# fingerprint differs and they re-embed, but only into the temporary copy.
_SEEDED_FILES = (
    "skills_store.npz",
    "skills_store.json",
    ".skills_hash",
    "implants_store.npz",
    "implants_store.json",
    ".implants_hash",
)

# Read by src/client_paths.py, which the installers, instruction updates and
# daemon migration/audit all use to locate client configuration files.
CLIENT_CONFIG_OVERRIDES = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "AGENTS_CURSOR_MCP_CONFIG",
    "AGENTS_CLAUDE_DESKTOP_CONFIG",
    "AGENTS_ANTIGRAVITY_MCP_CONFIG",
    # Read by src/claude_plugin.py: the Claude Code plugins root (#367).
    "CLAUDE_CODE_PLUGIN_CACHE_DIR",
)


# The local autodev runner, src/schedules, supports macOS alone (#210 brings the other platforms).
# Three of its modules read POSIX-only signals when they are imported (client_stub, socket_service
# and supervise), so on Windows the test files that import one of them, directly, through another
# runner module or through another test module's fixtures, cannot even be collected. These are those files; test_ci_shard.py derives the set
# from the imports, and every other runner test runs on Windows too.
_POSIX_ONLY_IMPORTERS = frozenset({
    "test_autodev_ui.py", "test_flow_execution.py", "test_human_decides.py",
    "test_schedules_automatic.py", "test_schedules_broker.py", "test_schedules_broker_sequence.py",
    "test_schedules_candidates.py", "test_schedules_codex.py", "test_schedules_heavy.py",
    "test_schedules_integrity.py", "test_schedules_repos_sequence.py",
    "test_schedules_preconditions.py", "test_schedules_probes.py", "test_schedules_report.py",
    "test_schedules_repos.py", "test_schedules_run_state.py", "test_schedules_runner.py",
    "test_schedules_sequence.py", "test_schedules_socket.py", "test_schedules_stages.py",
    "test_schedules_supervise.py", "test_schedules_tick.py", "test_schedules_workers.py",
    "test_schedules_workers_sequence.py",
})
# These runner files launch workers the way macOS does, through its session sandbox and process
# tools, so elsewhere they are skipped, visibly, rather than failed.
_MACOS_RUNNER_TESTS = frozenset({
    "test_schedules_automatic.py", "test_schedules_codex.py", "test_schedules_heavy.py",
    "test_schedules_report.py", "test_schedules_runner.py", "test_schedules_workers.py",
    "test_schedules_workers_sequence.py",
})


def pytest_ignore_collect(collection_path, config):
    # The enabled v1 backend/capture/spool contract is POSIX-only. Keep its
    # native fixtures out of Windows collection; test_optional_inference_disabled
    # still checks the portable disabled/import boundary on every platform.
    name = collection_path.name
    if os.name != "posix" and (name.startswith("test_local_inference_") or name in _POSIX_ONLY_IMPORTERS):
        return True
    return None


def pytest_collection_modifyitems(config, items):
    if sys.platform == "darwin":
        return
    skip = pytest.mark.skip(reason="the autodev runner's worker launches assume macOS, its only platform (#210)")
    for item in items:
        if item.path.name in _MACOS_RUNNER_TESTS:
            item.add_marker(skip)


def _pin_embedding_model() -> None:
    """Use the install's model so the copied stores' hashes can match."""
    if os.environ.get("EMBEDDING_MODEL"):
        return
    model = dotenv_values(os.path.join(_REPO_ROOT, ".env")).get("EMBEDDING_MODEL")
    if model:
        os.environ["EMBEDDING_MODEL"] = model


def _isolated_data_dir() -> str:
    """A temporary ``data`` directory seeded with copies of the live stores."""
    root = tempfile.mkdtemp(prefix="agents-tests-")
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    data = os.path.join(root, "data")  # Tests assert the directory is named "data".
    os.mkdir(data)
    for name in _SEEDED_FILES:
        source = os.path.join(_LIVE_DATA_DIR, name)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(data, name))
    return data


_pin_embedding_model()
TEST_DATA_DIR = _isolated_data_dir()
# The router prefers this variable over config.DATA_DIR; a value inherited from
# a stdio/daemon environment would point it at live router state.
os.environ["AGENTS_ROUTER_DATA_DIR"] = os.path.join(TEST_DATA_DIR, "router")
# Claude Code exports its project to the servers and hooks it starts. Inherited,
# it would outrank the cwd that client-root tests control and aim memory and
# flows at the live project.
os.environ.pop("CLAUDE_PROJECT_DIR", None)

# Some tests import onnxruntime themselves, past the engine's own switch, and the import starts its
# telemetry (#1123).
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# The service's private state (`src.daemon.state.state_dir`): the daemon's files, the autodev
# schedule's configuration, run records and run lease. Without this, a test that reads or writes
# state would use the live installation's directory under ~/Library/Application Support. The
# `service_state_dir` fixture gives every test its own empty directory on top of this one.
os.environ["AGENTS_SERVICE_DIR"] = tempfile.mkdtemp(prefix="agents-tests-service-")
atexit.register(shutil.rmtree, os.environ["AGENTS_SERVICE_DIR"], ignore_errors=True)
# These select client configuration files and outrank the temporary home that
# installer and migration tests pass in. Inherited from a shell or a Claude Code
# session, they would make those tests rewrite the user's real client config.
for _name in CLIENT_CONFIG_OVERRIDES:
    os.environ.pop(_name, None)
# Windows: the Claude desktop app's configuration is %APPDATA%\Claude\claude_desktop_config.json
# or its MSIX copy under %LOCALAPPDATA%\Packages, which src/client_paths.py prefers (#270). Both
# outrank the temporary home that tests pass in, so a test that isolates only the home would
# otherwise reach the user's real files. A test that needs its own APPDATA or LOCALAPPDATA sets it.
if os.name == "nt":
    for _name in ("APPDATA", "LOCALAPPDATA"):
        os.environ[_name] = tempfile.mkdtemp(prefix=f"agents-tests-{_name.lower()}-")
        atexit.register(shutil.rmtree, os.environ[_name], ignore_errors=True)

from src.engine import config as _config  # noqa: E402  (must follow the env pins)

# Same override as evals/runners/persona_server.py. DATA_DIR is otherwise a
# PEP 562 alias; setting it explicitly keeps both names in step.
_config.DATA_DIR = _config.INSTALL_DATA_DIR = TEST_DATA_DIR
_config.AUTO_UPDATE_STAGING_DIR = os.path.join(TEST_DATA_DIR, ".prepared")


@pytest.fixture(autouse=True)
def fallback_journal(tmp_path_factory, monkeypatch):
    """A turn without a project goes to the installation's fallback journal (#292): never the live one."""
    from src.memory import fallback
    root = tmp_path_factory.mktemp("fallback-journal")
    monkeypatch.setattr(fallback, "ROOT_OVERRIDE", root)
    return root


@pytest.fixture(autouse=True)
def no_real_notifications(monkeypatch):
    """The autodev runner's macOS notification (`src.schedules.report.notify`) runs ``osascript``
    through the context's ``notify_runner``; a test must pass a fake one. Left at the default
    (``subprocess.run``) on macOS, it would show the owner a real notification, so it fails the test."""
    import subprocess
    import sys
    if os.name == "nt":  # the runner needs POSIX signals (client_stub) and never notifies on Windows
        return
    try:
        from src import mac_notification
        from src.schedules import report
    except ImportError:  # a platform the runner does not load on: nothing can notify
        return
    real = report.notify

    def guarded(title, message, *, runner=subprocess.run, platform=sys.platform, **options):
        if runner is subprocess.run and platform == "darwin":
            raise AssertionError("a test would run the real osascript: pass a fake notify_runner")
        return real(title, message, runner=runner, platform=platform, **options)

    monkeypatch.setattr(report, "notify", guarded)
    monkeypatch.setattr(mac_notification, "notify", guarded)  # the timers of a test's own service


@pytest.fixture(autouse=True)
def service_state_dir(tmp_path_factory, monkeypatch):
    """Every test gets its own empty service state directory in ``AGENTS_SERVICE_DIR``.

    A test that needs the default location removes the variable itself (``monkeypatch.delenv``).
    """
    directory = tmp_path_factory.mktemp("service-state")
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(directory))
    return directory


@pytest.fixture
def persona_components(tmp_path, monkeypatch):
    """A minimal installation tree for flow personas: two agents and one of each component.

    Removing a file from the returned root simulates a component deleted later.
    """
    from src.engine import rules
    from src.utils import prompt_loader

    root = tmp_path / "components"
    for agent in ("code_reviewer", "software_engineer"):
        path = root / "agents" / agent / "system_prompt.mdc"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nidentity: {{name: {agent}, role: Role}}\n---\nBody\n", encoding="utf-8")
    for relative, text in (("skills/skill-a.mdc", "---\ndescription: A\n---\nA\n"),
                           ("implants/implant-b.mdc", "---\ndescription: B\n---\nB\n"),
                           ("rules/rule-truth.mdc",
                            "---\nname: truth\ndescription: T\ncategory: honesty\npriority: 1\n---\nT\n"),
                           # No bundle is issued without the laws, nor with another text under the name of one.
                           *((f"rules/rule-{name}.mdc",
                              f"---\nname: {name}\npriority: {priority}\nsha256: '{rules.text_checksum('', body)}'\n"
                              f"---\n{body}\n") for name, priority, body in (("human-decides", 0, "A human decides"),
                                                                            ("laiws", 0, "Five laws")))):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")
    monkeypatch.setattr(prompt_loader, "REPO_ROOT", str(root))
    for variable, folder in (("AGENTS_DIR", "agents"), ("SKILLS_DIR", "skills"), ("IMPLANTS_DIR", "implants")):
        monkeypatch.setattr(prompt_loader, variable, str(root / folder))
    monkeypatch.setattr(rules, "RULES_DIR", str(root / "rules"))
    monkeypatch.setattr(rules, "RULES_ENABLED", True)
    return root


@pytest.fixture(autouse=True)
def patient_git():
    """Library sync stops a local git command after 10 seconds, so that the service stays responsive. With
    a suite on every CPU of a Windows runner, a plain ``git read-tree`` took longer in ten tests of one run,
    and none of them is about the limit. The tests that are (test_user_sync_gitcmd.py) set their own.

    A patch of its own, since tests undo monkeypatch's midway. A test that sets the limit needs its own too:
    ``monkeypatch`` is torn down after this fixture and would leave the raised limit to the tests that follow."""
    with pytest.MonkeyPatch.context() as patch:
        if os.name == "nt":  # nowhere else did a command take that long
            from src.user_sync import gitcmd
            patch.setattr(gitcmd, "LOCAL_TIMEOUT", 120)
        yield


@pytest.fixture(autouse=True)
def scheduled_sync_calls(monkeypatch):
    """Tests never reach the OS scheduler (#168) through the daemon.

    ``src.daemon.control.stop_scheduled_sync`` removes this installation's scheduled sync run
    with launchctl, systemctl or crontab; ``install`` and the daemon's sync task call it. Here it
    only records the installation of each call (None for the default) and reports ``none``.
    """
    from src.daemon import control  # standard library only, on every platform

    calls = []

    def record(installation=None):
        calls.append(installation)
        return "none"
    monkeypatch.setattr(control, "stop_scheduled_sync", record)
    return calls


@pytest.fixture
def pending_stdin_read():
    """Windows: this process's stdin is a stdio MCP server's, with the read that waits for a message.

    Node clients (the Claude desktop app, Claude Code) hand a server a synchronous named-pipe
    client end, and the server's reader blocks in ReadFile on it. A child that inherits that
    handle blocks at startup until the read returns: git for Windows queries its standard
    handles there. Yields the seconds a subprocess call may take before it counts as blocked.
    """
    if os.name != "nt":
        pytest.skip("the inherited-handle block is specific to Windows")
    import ctypes
    import ctypes.wintypes as wt
    import threading
    import uuid
    import _winapi

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.SetStdHandle.argtypes = [wt.DWORD, wt.HANDLE]
    kernel32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    std_input = wt.DWORD(_winapi.STD_INPUT_HANDLE & 0xFFFFFFFF)
    outbound, write_attributes = 0x2, 0x100  # PIPE_ACCESS_OUTBOUND, FILE_WRITE_ATTRIBUTES, as libuv opens it
    name = rf"\\.\pipe\agents-core-test-{uuid.uuid4().hex}"
    server = _winapi.CreateNamedPipe(name, outbound | _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE,
                                     0, 1, 65536, 65536, 0, _winapi.NULL)
    client = _winapi.CreateFile(name, _winapi.GENERIC_READ | write_attributes, 0, _winapi.NULL,
                                _winapi.OPEN_EXISTING, 0, _winapi.NULL)
    previous = _winapi.GetStdHandle(_winapi.STD_INPUT_HANDLE)
    assert kernel32.SetStdHandle(std_input, client)
    started = threading.Event()

    def read():
        buffer, count = ctypes.create_string_buffer(1), wt.DWORD()
        started.set()
        kernel32.ReadFile(client, buffer, 1, ctypes.byref(count), None)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    started.wait()
    time.sleep(0.2)  # ReadFile is pending once the thread is inside it
    try:
        yield 2.0
    finally:
        kernel32.SetStdHandle(std_input, previous)
        _winapi.WriteFile(server, b"x")  # the message that ends the read
        reader.join(5)
        _winapi.CloseHandle(client)
        _winapi.CloseHandle(server)


@pytest.fixture(autouse=True)
def service_platform(monkeypatch):
    """The daemon's tests see launchd on every platform, as they did before the Windows backend
    (#195), and never reach Task Scheduler: a test of ``src.daemon.service.TaskScheduler`` sets
    ``service.PLATFORM`` to ``win32`` and passes its own runner. Returns the service module.
    """
    from src.daemon import service

    def refuse(argv, **_):
        raise AssertionError(f"a test reached the OS scheduler: {argv}")
    monkeypatch.setattr(service, "PLATFORM", "darwin")
    monkeypatch.setattr(service, "RUNNER", refuse)
    return service


@pytest.fixture(autouse=True)
def tool_paths(monkeypatch):
    """A test that configures a service's tools (`src.executables.configure`) leaves no pins behind,
    and one that enters the service's environment gives back what it drops (Git Bash's ``MSYSTEM``,
    ``GIT_*``, ``DEVELOPER_DIR``)."""
    from src import executables
    for name in [name for name in os.environ if executables._left_out_of_service(name)]:
        monkeypatch.setenv(name, os.environ[name])
    yield executables
    executables.reset()


@pytest.fixture(autouse=True)
def no_server_restart(monkeypatch):
    """A test never restarts the test process as the updated server.

    ``self_update._reexec_updated_server`` execs ``sys.argv`` again, which here is pytest: on
    POSIX it would replace the session, and on Windows, which serves the restarted server from
    a child, every child would run the session again. A test that expects a restart replaces
    ``_exec_server`` or ``_reexec_updated_server`` itself.
    """
    from src import self_update

    def refuse(executable, argv):
        # Not AssertionError: activation turns any Exception into the SystemExit a test may expect.
        pytest.fail(f"a test restarted the test process: {argv}")
    monkeypatch.setattr(self_update, "_exec_server", refuse)


@pytest.fixture(autouse=True)
def user_rule_store(tmp_path, monkeypatch):
    """URL rule tests never read or mutate the owner's real subscriptions."""
    directory = tmp_path / "user-rules"
    monkeypatch.setenv("AGENTS_USER_RULES_DIR", str(directory))
    return directory


@pytest.fixture(autouse=True)
def no_real_instruction_files(monkeypatch):
    """A first activation's drift check (#433) never reads the user's real instruction files.

    Without a context it checks the session's own files: ``~/.claude/CLAUDE.md``,
    ``~/.codex/AGENTS.md`` and the stdio workspace's, which would add host-dependent
    ``warnings`` to responses. A test that passes its own context still runs the check.
    """
    from src import client_instructions
    check = client_instructions.drift_warnings
    monkeypatch.setattr(client_instructions, "drift_warnings",
                        lambda context=None: [] if context is None else check(context))


@pytest.fixture(autouse=True)
def server_clock(monkeypatch):
    """Every test reads one fixed server date, 2026-12-07 in UTC+01:00 (#869).

    A persona answer states today's date and a worker contract hashes the date of its
    preparation. On the real clock a test that activates or prepares twice and compares the two
    would fail in the run that crosses midnight, and one that names the date would depend on the
    host's time zone. The date is a past one, so no run can meet it on the real clock and pass
    without this fixture. Returns a function that moves the clock to a moment carrying its UTC
    offset; ``test_clock.py`` overrides this fixture and reads the real clock.
    """
    from datetime import datetime, timedelta, timezone

    from src.engine import clock

    def move(moment):
        monkeypatch.setattr(clock, "now", lambda: moment)
    move(datetime(2026, 12, 7, 9, 30, tzinfo=timezone(timedelta(hours=1))))
    return move


@pytest.fixture(autouse=True)
def no_background_card_build(monkeypatch):
    """A cold route never starts the background embedding of the agent catalog cards (#734).

    ``SemanticRouter.agent_cards_ready`` starts it on the first cache miss once the embedding
    model is loaded, and any earlier test in the process may have loaded it: the thread would
    then embed every card for tens of seconds while later tests run. The cards stay unbuilt, so
    the cold ranking uses keyword hits; a test of the build calls ``build_agent_cards`` itself.
    Like ``dense_custom_models``, this looks the module up instead of importing it.
    """
    module = sys.modules.get("src.engine.router")
    if module is not None:
        monkeypatch.setattr(module.SemanticRouter, "_start_card_build", lambda self: None)


@pytest.fixture(autouse=True)
def dense_custom_models():
    """One test's custom-model registration never reaches the next test's catalog.

    ``TextEmbedding._custom_models`` is a class attribute, so every registration is
    process-global. ``src.engine.embedder._get_model()`` calls ``register_custom``
    before it tries to load the model, so any test that reaches the embedder leaves
    the configured model in the catalog even when the offline load then fails. A
    later test that asserts the catalog's exact size saw one model too many, which
    is why ``test_catalog_preserves_all_dense_model_variants`` failed in a full run
    and passed in every smaller selection.

    Looking the module up in ``sys.modules`` leaves it unimported for the tests that
    never touch it, so this costs nothing outside the embedding tests.
    """
    def registry():
        module = sys.modules.get("src.engine.onnx_embedding")
        return None if module is None else module.TextEmbedding._custom_models

    before = registry()
    snapshot = None if before is None else list(before)
    yield
    current = registry()
    if current is not None:
        current[:] = snapshot if snapshot is not None else []

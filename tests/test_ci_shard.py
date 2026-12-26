"""Shards cover the full collection exactly once and never silently misconfigure."""
import ast
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
import yaml

from tests import ci_shard

ROOT = Path(__file__).resolve().parents[1]


def collection(environment, items, monkeypatch):
    monkeypatch.setattr(ci_shard.os, "environ", environment)
    discarded = []
    config = SimpleNamespace(stash={}, hook=SimpleNamespace(
        pytest_deselected=lambda *, items: discarded.extend(items)))
    ci_shard.pytest_configure(config)
    selected = list(items)
    ci_shard.pytest_collection_modifyitems(config, selected)
    return selected, discarded


def test_all_shards_cover_every_item_once_independent_of_collection_order(monkeypatch):
    items = [SimpleNamespace(nodeid=f"tests/test_sync.py::test_cycle[{number}]") for number in range(110)]
    seen = []
    for index in range(4):
        environment = {"AGENTS_TEST_SHARD_COUNT": "4", "AGENTS_TEST_SHARD_INDEX": str(index)}
        selected, discarded = collection(environment, items, monkeypatch)
        reversed_selected, _ = collection(environment, reversed(items), monkeypatch)
        assert {item.nodeid for item in selected} == {item.nodeid for item in reversed_selected}
        assert selected and discarded
        assert len(selected) + len(discarded) == len(items)
        assert not {item.nodeid for item in selected} & {item.nodeid for item in discarded}
        seen.extend(item.nodeid for item in selected)
    assert sorted(seen) == sorted(item.nodeid for item in items)


@pytest.mark.parametrize("environment", [{}, {"AGENTS_TEST_SHARD_COUNT": "1", "AGENTS_TEST_SHARD_INDEX": "0"}])
def test_default_and_single_shard_preserve_the_full_suite(environment, monkeypatch):
    items = [SimpleNamespace(nodeid="tests/test_sync.py::test_one")]
    selected, discarded = collection(environment, items, monkeypatch)
    assert selected == items and discarded == []


@pytest.mark.parametrize("count,index", [(None, "0"), ("4", None), ("", "0"), ("x", "0"),
    ("4", "x"), ("0", "0"), ("-1", "0"), ("4", "-1"), ("4", "4")])
def test_invalid_configuration_fails_before_collection(count, index, monkeypatch):
    environment = {name: value for name, value in (
        ("AGENTS_TEST_SHARD_COUNT", count), ("AGENTS_TEST_SHARD_INDEX", index)) if value is not None}
    with pytest.raises(pytest.UsageError):
        collection(environment, [], monkeypatch)


FULL_SUITE = ROOT / ".github" / "workflows" / "full-suite.yml"
SUITE = "python -B tests/run_shards.py tests/ "


def _workflow(path=FULL_SUITE):
    # BaseLoader keeps GitHub's `on` key instead of turning it into True.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _suite():
    """The Full suite's only job, its matrix entries by system, and the step that runs the suite."""
    jobs = _workflow()["jobs"]
    assert list(jobs) == ["tests"]  # one job per system is the point: a second one is a second runner
    job = jobs["tests"]
    systems = {entry["os"]: entry for entry in job["strategy"]["matrix"]["include"]}
    return job, systems, next(step for step in job["steps"] if step.get("run", "").startswith(SUITE))


def _index(job, text):
    """The position of the first step whose script holds this text."""
    return next(index for index, step in enumerate(job["steps"]) if text in step.get("run", ""))


def _runs_a_check(step):
    """A step that runs tests or a program under test, and not one that prepares the runner."""
    run = step.get("run", "")
    return any(name in run for name in ("-m pytest", "tests/run_shards.py", "node --test", "uninstall.", "probe.py"))


def test_every_pull_request_starts_one_runner_per_system_for_the_whole_directory():
    # The Full suite workflow (#410) is the only run of the whole tests/ directory. A filter on its
    # pull_request trigger would leave some pull request without any run on macOS and Windows.
    triggers = _workflow()["on"]
    assert triggers["pull_request"] == "" and "workflow_dispatch" in triggers
    assert triggers["push"] == {"branches": ["dev", "main"]}
    job, systems, suite = _suite()
    matrix = job["strategy"]["matrix"]
    assert set(matrix) == {"include"} and job["runs-on"] == "${{ matrix.os }}"
    assert [entry["os"] for entry in matrix["include"]] == ["ubuntu-latest", "macos-latest", "windows-latest"]
    assert job["strategy"]["fail-fast"] == "false"  # one system's failure must not cancel the others
    assert " -m " not in suite["run"] and " -k " not in suite["run"]  # the default selection
    assert suite["env"]["AGENTS_TEST_SHARD_COUNT"] == "${{ matrix.processes }}"
    assert suite["env"]["AGENTS_TEST_SHARD_MINUTES"] == "${{ matrix.suite_minutes }}"
    assert all(int(entry["processes"]) > 1 for entry in systems.values())


def test_no_other_workflow_starts_a_macos_or_windows_runner():
    # Hosted macOS runners are the scarce ones, five at once for the whole organization.
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        if path == FULL_SUITE:
            continue
        for name, job in _workflow(path)["jobs"].items():
            runner = yaml.safe_dump([job.get("runs-on"), job.get("strategy")]).lower()
            assert "macos" not in runner and "windows" not in runner, f"{path.name}: {name}"


def test_a_failed_check_never_hides_the_ones_after_it():
    job, systems, suite = _suite()
    first = next(index for index, step in enumerate(job["steps"]) if _runs_a_check(step))
    for step in job["steps"][first + 1:]:
        # Without the condition GitHub skips a step once an earlier one has failed.
        assert step["if"].startswith("${{ !cancelled()"), step.get("name", step.get("uses"))
    assert suite["if"] == "${{ !cancelled() }}"  # on every system
    # A check that hangs ends by its own limit, so the later ones still run: a job that its limit
    # cancels says nothing. The launcher stops the suite and names what it was in.
    assert job["timeout-minutes"] == "${{ matrix.job_minutes }}"
    names = {"ubuntu-latest": "Linux", "macos-latest": "macOS", "windows-latest": "Windows"}
    for system, entry in systems.items():
        def minutes(value):
            return int(entry[name.group(1)] if (name := re.fullmatch(r"\$\{\{ matrix\.(\w+) \}\}", value)) else value)
        spent = 0
        for step in job["steps"]:
            if not _runs_a_check(step) and "timeout-minutes" not in step:
                continue  # setup without a limit, which the half hour below is for
            limit = minutes(step["timeout-minutes"])
            if "tests/run_shards.py" in step["run"]:  # a launcher that hangs itself ends too, but never first
                assert limit - minutes(step["env"]["AGENTS_TEST_SHARD_MINUTES"]) >= 10, step["name"]
            elif _runs_a_check(step):
                assert limit <= 15, step["name"]
            only, excluded = (re.search(rf"runner\.os {sign} '(\w+)'", step.get("if", "")) for sign in ("==", "!="))
            if not (only and only.group(1) != names[system]) and not (excluded and excluded.group(1) == names[system]):
                spent += limit
        # Every check can use its whole limit and the last one still runs, after half an hour of setup.
        assert int(entry["job_minutes"]) - spent >= 30, f"{system}: {spent} minutes of checks"


def test_any_failure_fails_the_job_but_one_in_a_file_known_to_fail_on_windows():
    # Until #855 the listed files are left out of the suite on Windows and run in a step whose failure
    # is a warning. A failure under job-level continue-on-error would still show a red check.
    job, systems, suite = _suite()
    listed = "tests/windows_known_failures.txt"
    assert {name: system["known_failures"] for name, system in systems.items() if "known_failures" in system} == {
        "windows-latest": listed}
    assert suite["env"]["AGENTS_TEST_LEAVE_OUT"] == "${{ matrix.known_failures }}"
    assert "continue-on-error" not in job
    [known] = [step for step in job["steps"] if "continue-on-error" in step]
    assert known["env"]["AGENTS_TEST_ONLY"] == "${{ matrix.known_failures }}"
    assert "runner.os == 'Windows'" in known["if"] and "tests/ " not in known["run"]
    warning = job["steps"][job["steps"].index(known) + 1]
    assert f"steps.{known['id']}.outcome == 'failure'" in warning["if"]
    # Whole: a YAML value ends at " #", which cut this command at the issue number once.
    assert re.search(rf'^echo "::warning .*{listed}.*#855.*"$', warning["run"].strip())


def test_each_environment_is_complete_when_its_checks_run():
    # What has to work without the server's dependencies would pass anyway once they are installed,
    # whatever it imports, and what an installation lacks would hide in the packages of the extras.
    job, _, suite = _suite()
    python311 = next(index for index, step in enumerate(job["steps"])
                     if step.get("with", {}).get("python-version") == "3.11")
    steps = {"steps": job["steps"][python311:]}  # the ones before it use other interpreters
    pytest_alone = _index(steps, "pip install -c requirements.txt pytest")
    pyyaml, requirements = _index(steps, "requirements.txt pyyaml"), _index(steps, "-r requirements.txt")
    extras = _index(steps, ".[evals,signing-tests]")
    for file in ("tests/test_uninstall.py", "scripts/uninstall.sh", "scripts/uninstall.ps1", "tests/test_installer_windows.py"):
        assert pytest_alone < _index(steps, file) < pyyaml, file
    assert pyyaml < requirements < extras < steps["steps"].index(suite)
    assert "--collect-only" in steps["steps"][requirements]["run"]
    # Library sync keeps private material back until it is approved, and it may have PyYAML alone.
    linux, others = steps["steps"][pyyaml], steps["steps"][pyyaml + 1]
    assert "runner.os == 'Linux'" in linux["if"] and "runner.os != 'Linux'" in others["if"]
    assert "--collect-only" not in linux["run"] and "--collect-only" in others["run"]
    for step in (linux, others):
        assert {"tests/test_library_history.py", "tests/test_user_sync*.py", "tests/test_executables.py"} <= set(step["run"].split())
    # model-signing imports OpenSSL without declaring it, and its tests skipped for two months.
    assert "pyOpenSSL" in steps["steps"][extras]["run"]
    # The project goes again after its extras: an installation does not have it.
    assert "pip uninstall -y agents-private" in steps["steps"][extras]["run"]
    # Tests skip without the signing reference or Node, and a skip reads as green.
    there = _index(steps, 'python -c "import model_signing"')
    assert "node --version" in steps["steps"][there]["run"] and extras < there < steps["steps"].index(suite)


@pytest.mark.parametrize("system, needed", [
    ("Windows", ["python-version: 3.14", "tests/test_install_instructions.py", "tests/test_backup_file.py"]),
    ("Windows", ["python-version: 3.13", "tests/test_workspace_auto.py", "tests/test_python_stdio_bridge.py"]),
    ("Windows", ["python-version: 3.13", "tests/test_history.py", "tests/test_memory_acceptance.py"]),
    ("Windows", ["python-version: 3.11", "tests/test_installer_windows.py", "AGENTS_TEST_PYTHON310"]),
    ("Windows", ["python-version: 3.11", "scripts\\dev\\peer_check_probe.py", "Start-Process"]),
    ("Linux", ["python-version: 3.11", "pytest tests/", "-m slow"]),
    ("macOS", ["python-version: 3.11", "tests/test_startup_handshake.py", "-m slow"]),
    ("Windows", ["python-version: 3.11", "tests/test_startup_handshake.py", "-m slow"]),
    *((system, ["node-version: 22", "node --test", "bridge/test.mjs", "tests/compaction.test.js"])
      for system in ("Linux", "macOS", "Windows")),
])
def test_no_check_beside_the_suite_is_lost(system, needed):
    # What the suite cannot run stands here by name: a deleted step leaves every other rule of this
    # file satisfied, and the reader of the green result would not know.
    job, _, _ = _suite()
    versions = {}
    for step in job["steps"]:
        condition = step.get("if", "")
        if re.search(rf"runner\.os == '(?!{system}')", condition) or f"runner.os != '{system}'" in condition:
            continue
        for tool in ("python-version", "node-version"):
            if tool in step.get("with", {}):
                versions[tool] = f"{tool}: {step['with'][tool]}"
        text = " ".join([*versions.values(), step.get("run", ""), *step.get("env", {})])
        if all(part in text for part in needed):
            return
    pytest.fail(f"no step on {system} has {needed}")


def test_the_suite_sets_every_switch_that_opts_a_test_in():
    # A test behind an unset switch skips, and a skip reads as green: the switches the test files read
    # must all reach the run that is the only one on macOS and Windows, with a value that turns them on.
    read = re.compile(r"""(?:environ(?:\.get\(|\[)|getenv\()\s*["'](AGENTS_TEST_[A-Z0-9_]+)["']""")
    switches = {name for path in (ROOT / "tests").glob("test_*.py")
                for name in read.findall(path.read_text(encoding="utf-8"))}
    assert {"AGENTS_TEST_REAL_SCHEDULER", "AGENTS_TEST_PYTHON310"} <= switches
    job, _, suite = _suite()
    [python310] = [step for step in job["steps"] if step.get("with", {}).get("python-version") == "3.10"]
    path = f"${{{{ steps.{python310['id']}.outputs.python-path }}}}"
    given = {**job["env"], **suite["env"]}
    assert {name: given.get(name) for name in switches} == {
        name: path if name == "AGENTS_TEST_PYTHON310" else "1" for name in switches}
    assert all(step["env"]["AGENTS_TEST_PYTHON310"] == path
               for step in job["steps"] if "tests/test_installer_windows.py" in step.get("run", ""))


def test_the_platform_scoped_test_files_exist():
    # conftest.py scopes the autodev runner's tests by platform by file name: a renamed file would
    # silently fall out of that scope and fail on Linux or Windows, or keep a stale name here.
    from tests import conftest

    names = {path.name for path in Path(__file__).resolve().parent.glob("test_*.py")}
    assert conftest._POSIX_ONLY_IMPORTERS <= names and conftest._MACOS_RUNNER_TESTS <= names


def _runner_imports(path):
    """The runner and test modules a file imports when it loads, and whether it then reads a POSIX-only signal.

    Test modules count because a test file that imports another one's fixtures loads that module's imports too.
    """
    imports, posix_only = set(), False
    pending = list(ast.parse(path.read_text(encoding="utf-8")).body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue  # a body runs later, not on import
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = "src.schedules" + (f".{module}" if module else "")
            if module == "src.schedules":
                imports.update(f"src.schedules.{alias.name}" for alias in node.names)
            elif module.startswith(("src.schedules.", "tests.")):
                imports.add(module)
            elif module == "tests":
                imports.update(f"tests.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names if alias.name.startswith(("src.schedules.", "tests.")))
        elif isinstance(node, ast.Attribute) and node.attr in _POSIX_ONLY_SIGNALS:
            posix_only = True
        pending.extend(ast.iter_child_nodes(node))
    return imports, posix_only


_POSIX_ONLY_SIGNALS = {"SIGHUP", "SIGKILL", "SIGCHLD", "SIGUSR1", "SIGUSR2", "SIGALRM", "SIGQUIT", "SIGPIPE"}


def test_windows_leaves_out_exactly_the_files_that_import_the_runners_posix_only_modules():
    # A runner module that reads a POSIX-only signal when it is imported cannot be imported on
    # Windows, and neither can a test file that reaches it through the imports that run on load,
    # directly or through another test module whose fixtures it imports.
    # conftest.py leaves exactly those files out of Windows collection: one more would hide portable
    # tests from the Windows run, one fewer would stop a Windows shard at collection (#852).
    from tests import conftest

    root = Path(__file__).resolve().parents[1]
    graph, posix_only = {}, set()
    for path in (root / "src" / "schedules").glob("*.py"):
        name = "src.schedules" if path.stem == "__init__" else f"src.schedules.{path.stem}"
        graph[name], reads_signal = _runner_imports(path)
        if reads_signal:
            posix_only.add(name)
    assert posix_only, "no runner module reads a POSIX-only signal on import any more: drop the filter"
    for path in (root / "tests").glob("*.py"):
        graph[f"tests.{path.stem}"], _ = _runner_imports(path)

    def reached(modules):
        seen, pending = set(), list(modules)
        while pending:
            module = pending.pop()
            if module in graph and module not in seen:
                seen.add(module)
                pending.extend(graph[module])
        return seen

    expected = {path.name for path in (root / "tests").glob("test_*.py")
                if reached(_runner_imports(path)[0]) & posix_only}
    assert conftest._POSIX_ONLY_IMPORTERS == expected


def test_macos_selects_the_command_line_tools():
    # #854 needs their git, which the autodev runner's stage sandbox allows.
    job, _, suite = _suite()
    select = next(step for step in job["steps"] if "xcode-select -s" in step.get("run", ""))
    assert "runner.os == 'macOS'" in select["if"] and "/Library/Developer/CommandLineTools" in select["run"]
    assert job["steps"].index(select) < job["steps"].index(suite)


def test_the_model_is_restored_or_downloaded_before_the_suite_runs_offline():
    job, _, suite = _suite()
    steps = job["steps"]
    restore = next(step for step in steps if step.get("uses", "").startswith("actions/cache/restore@"))
    # The key names the file that pins the model's export revision (#852).
    assert "src/engine/embedding_prompts.py" in restore["with"]["key"] and "runner.os" in restore["with"]["key"]
    download = next(step for step in steps if "embed_query" in step.get("run", ""))
    assert f"steps.{restore['id']}.outputs.cache-hit != 'true'" in download["if"]
    # Offline is the job's default, so only the download turns it off; and it stops before the job does.
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        assert job["env"][name] == "1" and download["env"][name] == "0" and name not in suite["env"]
    assert int(download["timeout-minutes"]) <= 20
    # actions/cache saves at the end of a job that succeeded; a failed test must not cost the next run
    # another download.
    save = next(step for step in steps if step.get("uses", "").startswith("actions/cache/save@"))
    assert save["with"] == {"path": restore["with"]["path"],
                            "key": f"${{{{ steps.{restore['id']}.outputs.cache-primary-key }}}}"}
    assert f"steps.{download['id']}.outcome == 'success'" in save["if"]
    assert steps.index(restore) < steps.index(download) < steps.index(save) < steps.index(suite)

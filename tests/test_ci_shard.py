"""Shards cover the full collection exactly once and never silently misconfigure."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests import ci_shard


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


def _platforms(job):
    """Each platform's shard count, kept indexes and time limits in the Full suite's tests matrix.

    The matrix crosses every platform with indexes 0 to 5, excludes the indexes a platform with fewer
    jobs does not run, and its include entries add each platform's count and limits to its jobs.
    """
    matrix = job["strategy"]["matrix"]
    excluded = {(entry["os"], entry["shard"]) for entry in matrix.get("exclude", [])}
    return {entry["os"]: {"count": int(entry["shards"]),
                          "shards": [shard for shard in matrix["shard"] if (entry["os"], shard) not in excluded],
                          "suite": int(entry["suite_minutes"]), "job": int(entry["job_minutes"])}
            for entry in matrix["include"]}


def test_the_full_suite_workflow_runs_every_shard_of_the_whole_directory_on_three_platforms():
    # The Full suite workflow (#410) is the only run of the whole tests/ directory: each platform
    # gets one job per index, and every job selects the regular suite, as `pytest tests/` does.
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github" / "workflows" / "full-suite.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    triggers = workflow["on"]
    assert triggers["pull_request"]["branches"] == ["dev", "main"]
    assert triggers["push"]["branches"] == ["dev", "main"] and "workflow_dispatch" in triggers
    # No path filter: every pull request into dev or main gets the whole suite.
    for event in ("pull_request", "push"):
        assert not {"paths", "paths-ignore"} & set(triggers[event]), event
    job = workflow["jobs"]["tests"]
    matrix = job["strategy"]["matrix"]
    assert matrix["os"] == ["ubuntu-latest", "macos-latest", "windows-latest"]
    assert job["env"]["AGENTS_TEST_SHARD_COUNT"] == "${{ matrix.shards }}"
    assert job["env"]["AGENTS_TEST_SHARD_INDEX"] == "${{ matrix.shard }}"
    platforms = _platforms(job)
    assert set(platforms) == set(matrix["os"])  # an include entry for another platform would add a job
    for name, platform in platforms.items():
        # Each platform runs every index of its own count, and no other.
        assert platform["shards"] == [str(index) for index in range(platform["count"])], name
    # Hosted macOS runners are scarce, so macOS runs the suite in fewer, longer jobs.
    assert platforms["macos-latest"]["count"] < platforms["ubuntu-latest"]["count"] == platforms["windows-latest"]["count"]
    run = next(step["run"] for step in job["steps"] if "pytest" in step.get("run", ""))
    assert run.split()[:7] == ["python", "-B", "-m", "pytest", "tests/", "-p", "tests.ci_shard"]
    assert " -m " not in run.split("pytest", 1)[1] and " -k " not in run  # the default selection
    slow = workflow["jobs"]["slow"]["steps"][-1]["run"]
    assert "tests/" in slow and slow.rstrip().endswith("-m slow")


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


def test_windows_is_informational_and_macos_selects_the_command_line_tools():
    # Until #855 the Windows jobs report without failing the workflow; #854 needs the Command Line Tools' git.
    root = Path(__file__).resolve().parents[1]
    job = yaml.load((root / ".github" / "workflows" / "full-suite.yml").read_text(encoding="utf-8"),
                    Loader=yaml.BaseLoader)["jobs"]["tests"]
    # A job that fails under job-level continue-on-error keeps the workflow green but still shows a
    # failed check on the pull request, so only the test step may fail on Windows.
    assert "continue-on-error" not in job
    run = next(step for step in job["steps"] if "pytest" in step.get("run", ""))
    assert run["continue-on-error"] == "${{ matrix.os == 'windows-latest' }}"
    flag = job["steps"][job["steps"].index(run) + 1]
    assert flag["if"] == f"runner.os == 'Windows' && steps.{run['id']}.outcome == 'failure'"
    assert "::warning" in flag["run"] and "GITHUB_STEP_SUMMARY" in flag["run"]
    # A job cancelled by its own timeout shows as cancelled whatever continue-on-error says, so the
    # test step stops first (#852).
    # The job's own setup (checkout, installs, a model download on a cache miss) runs before the
    # test step's clock starts, so each platform's job keeps at least 20 minutes beyond it.
    assert job["timeout-minutes"] == "${{ matrix.job_minutes }}"
    assert run["timeout-minutes"] == "${{ matrix.suite_minutes }}"
    for name, platform in _platforms(job).items():
        assert platform["job"] - platform["suite"] >= 20, name
    select = next(step for step in job["steps"] if "xcode-select -s" in step.get("run", ""))
    assert select["if"] == "runner.os == 'macOS'" and "/Library/Developer/CommandLineTools" in select["run"]


def test_the_model_is_prepared_once_per_platform_under_the_key_every_job_restores():
    # On a cold key, six shards per platform would each download the model; the model job downloads
    # it once for each platform with six jobs, and every key names the file that pins its export
    # revision (#852). macOS's two jobs download it themselves rather than wait for one more scarce
    # macOS runner before either can start.
    root = Path(__file__).resolve().parents[1]
    jobs = yaml.load((root / ".github" / "workflows" / "full-suite.yml").read_text(encoding="utf-8"),
                     Loader=yaml.BaseLoader)["jobs"]
    platforms = _platforms(jobs["tests"])
    assert jobs["model"]["strategy"]["matrix"]["os"] == [
        name for name in jobs["tests"]["strategy"]["matrix"]["os"] if platforms[name]["count"] == 6]
    assert "macos-latest" not in jobs["model"]["strategy"]["matrix"]["os"]
    assert jobs["tests"]["needs"] == "model" and jobs["slow"]["needs"] == "model"
    assert jobs["model"]["continue-on-error"] == "true"  # an optimization, not a check of its own
    # Each job can still download the model itself, so one platform's failed preparation must not
    # skip the other platforms' jobs.
    assert "!cancelled()" in jobs["tests"]["if"] and "!cancelled()" in jobs["slow"]["if"]
    # Every download, the model job's and each job's fallback, stops before its job does, so a hung
    # download fails its job rather than cancelling the run.
    for job in jobs.values():
        limits = ([platform["job"] for platform in platforms.values()] if job is jobs["tests"]
                  else [int(job["timeout-minutes"])])
        for step in job["steps"]:
            if "embed_query" in step.get("run", ""):
                for limit in limits:
                    assert int(step["timeout-minutes"]) < limit, step["name"]
                    if any("pytest" in later.get("run", "") for later in job["steps"]):
                        # A job that tests after a fallback download keeps 20 minutes for its tests.
                        assert limit - int(step["timeout-minutes"]) >= 20, step["name"]
    keys = {step["with"]["key"] for job in jobs.values() for step in job["steps"]
            if step.get("uses", "").startswith("actions/cache@")}
    assert len(keys) == 1 and "src/engine/embedding_prompts.py" in keys.pop()

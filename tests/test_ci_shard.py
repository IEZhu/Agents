"""Shards cover the full collection exactly once and never silently misconfigure."""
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


def test_the_full_suite_workflow_runs_every_shard_of_the_whole_directory_on_three_platforms():
    # The Full suite workflow (#410) is the only run of the whole tests/ directory: each platform
    # gets one job per index, and every job selects the regular suite, as `pytest tests/` does.
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github" / "workflows" / "full-suite.yml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
    triggers = workflow["on"]
    assert triggers["pull_request"]["branches"] == ["dev", "main"]
    assert triggers["push"]["branches"] == ["dev", "main"] and "workflow_dispatch" in triggers
    job = workflow["jobs"]["tests"]
    matrix = job["strategy"]["matrix"]
    assert matrix["os"] == ["ubuntu-latest", "macos-latest", "windows-latest"]
    count = int(job["env"]["AGENTS_TEST_SHARD_COUNT"])
    assert matrix["shard"] == [str(index) for index in range(count)]
    assert job["env"]["AGENTS_TEST_SHARD_INDEX"] == "${{ matrix.shard }}"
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
    assert conftest._SCHEDULER_IMPORTERS <= names and conftest._MACOS_RUNNER_TESTS <= names


def test_windows_is_informational_and_macos_selects_the_command_line_tools():
    # Until #855 the Windows jobs report without failing the workflow; #854 needs the Command Line Tools' git.
    root = Path(__file__).resolve().parents[1]
    job = yaml.load((root / ".github" / "workflows" / "full-suite.yml").read_text(encoding="utf-8"),
                    Loader=yaml.BaseLoader)["jobs"]["tests"]
    assert job["continue-on-error"] == "${{ matrix.os == 'windows-latest' }}"
    select = next(step for step in job["steps"] if "xcode-select -s" in step.get("run", ""))
    assert select["if"] == "runner.os == 'macOS'" and "/Library/Developer/CommandLineTools" in select["run"]

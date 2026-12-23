"""Local checks to run before a push, for two finding forms that review bots raised (#891).

A bot finding costs a fix, a push and another review round. The baseline of the four weeks before
this module (docs/records/bot-finding-classes-2026-12-23.md) holds 530 inline bot findings on 96
merged pull requests. Most of them need a reader. Each function here decides one form of a
repeated class from the tree alone and returns one line per finding, like the checks in
``scripts/check_docs.py``:

- ``check_test_wiring``: a test file that the workflows do not run the way their own lists say,
  raised on three pull requests. It automates the manual grep that AGENTS.md ("Make changes")
  asks for after adding a test.
- ``check_link_labels``: a Markdown link whose visible text is a repository path that is not the
  file the link leads to, which is what a move leaves behind when only the destination is
  updated. It was raised once, and is the one decidable form of the widest class, "another place
  still says what the change replaced".

Run both in a couple of seconds, without the embedding model::

    LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_prepush_checks.py -q

Both read text and execute nothing. The wiring check reads which test files a step's script names;
it does not prove that the step runs them (``tests/test_content_checks_workflow.py`` does that for
the content checks, by executing the step). The label check reads inline links only.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIRECTORY = Path(".github/workflows")

# ----------------------------------------------------------------------------------------------
# Workflow wiring of test files
# ----------------------------------------------------------------------------------------------

# Test files a workflow's `paths:` filter matches while none of its steps names them, as of this
# module's first commit: the workflow starts for a change to the file and does not run it (the
# full suite still does). The comparison is exact in both directions. A new gap fails until a step
# of that workflow names the file, or it is recorded here by a session that may not edit
# workflows; an entry whose gap is closed fails until it is removed, so the list only describes
# the tree.
KNOWN_TRIGGER_ONLY: dict[str, tuple[str, ...]] = {
    "shared-runtime.yml": (
        "tests/test_cooperation_admin.py",
        "tests/test_cooperation_identity.py",
        "tests/test_cooperation_policy.py",
        "tests/test_cooperation_quota.py",
        "tests/test_cooperation_retention_daemon.py",
        "tests/test_subagent.py",
        "tests/test_subagent_tiers.py",
        "tests/test_subagent_tiers_mcp.py",
        "tests/test_workmap_context.py",
        "tests/test_workmap_ui.py",
    ),
    "workspace-bindings.yml": (
        "tests/test_daemon_audit.py",
        "tests/test_daemon_autoupdate.py",
        "tests/test_daemon_baseline.py",
        "tests/test_daemon_control.py",
        "tests/test_daemon_diagnostics.py",
        "tests/test_daemon_migration_guards.py",
        "tests/test_daemon_peer.py",
        "tests/test_daemon_profiles.py",
        "tests/test_daemon_rotation.py",
        "tests/test_daemon_service.py",
        "tests/test_daemon_state.py",
        "tests/test_daemon_update.py",
        "tests/test_daemon_update_dependencies.py",
        "tests/test_daemon_user_sync.py",
        "tests/test_user_sync.py",
        "tests/test_user_sync_history.py",
    ),
}

# The triggers whose `paths:` list decides whether a change starts the workflow.
FILTERED_EVENTS = ("pull_request", "pull_request_target", "push")
# pytest options whose value is left out of the run: a path, a glob or a node ID.
EXCLUDING_OPTIONS = ("--deselect", "--ignore", "--ignore-glob")
# Options of pytest and of the interpreter whose next word is a value, never a path to collect.
VALUE_OPTIONS = ("--basetemp", "--confcutdir", "--rootdir", "-W", "-c", "-k", "-m", "-o", "-p")
_GLOB_CHARACTERS = frozenset("*?[")
_PYTEST = re.compile(r"(?<![\w.-])pytest(?![\w-])")
# Where one shell command ends and the next begins.
_COMMAND_BREAK = re.compile(r"&&|\|\||[;|&\n]")
_UNSUPPORTED_FILTER_SYNTAX = re.compile(r"[?+\[\]{}!\\]")


def filter_pattern(pattern: str) -> re.Pattern[str]:
    """A `paths:` filter pattern as a regular expression over a repository path.

    `*` stays inside one path segment, `**` crosses segments and `**/` also matches no directory
    at all, as GitHub documents them. Any other special character raises ``ValueError``: this
    repository's filters use none, and a guess about one would silently change what the check
    believes a workflow starts for.
    """
    if _UNSUPPORTED_FILTER_SYNTAX.search(pattern):
        raise ValueError(f"unsupported filter syntax: {pattern}")
    parts: list[str] = []
    position = 0
    while position < len(pattern):
        if pattern.startswith("**/", position):
            parts.append("(?:.*/)?")
            position += 3
        elif pattern.startswith("**", position):
            parts.append(".*")
            position += 2
        elif pattern[position] == "*":
            parts.append("[^/]*")
            position += 1
        else:
            parts.append(re.escape(pattern[position]))
            position += 1
    return re.compile("".join(parts))


def filter_matches(patterns: Sequence[str], path: str) -> bool:
    """Whether a `paths:` list starts the workflow for a change to ``path``.

    A pattern that starts with `!` excludes what it matches, and the last matching pattern decides.
    """
    matched = False
    for pattern in patterns:
        excluding = pattern.startswith("!")
        if filter_pattern(pattern[1:] if excluding else pattern).fullmatch(path):
            matched = not excluding
    return matched


def read_workflow(path: Path) -> Mapping:
    """A workflow file as the mapping it holds."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document if isinstance(document, Mapping) else {}


def workflow_filters(document: Mapping) -> dict[str, list[str]]:
    """The `paths:` list of each trigger that has one.

    `paths-ignore`, and a `paths` value that is not a list, raise ``ValueError`` for the same
    reason as unknown pattern syntax: no workflow here writes either, and reading one as "no
    filter" would hide what the workflow skips.
    """
    # PyYAML follows YAML 1.1, where the bare key `on` is the boolean true.
    triggers = document.get("on", document.get(True))
    filters: dict[str, list[str]] = {}
    for event in (FILTERED_EVENTS if isinstance(triggers, Mapping) else ()):
        settings = triggers.get(event)
        if not isinstance(settings, Mapping):
            continue
        if "paths-ignore" in settings:
            raise ValueError(f"unsupported filter key: {event}.paths-ignore")
        if "paths" in settings:
            if not isinstance(settings["paths"], list):
                raise ValueError(f"unsupported filter value: {event}.paths is not a list")
            filters[event] = [str(pattern) for pattern in settings["paths"]]
    return filters


def workflow_scripts(document: Mapping) -> list[str]:
    """The script of every `run:` step of every job."""
    scripts: list[str] = []
    jobs = document.get("jobs")
    for job in (jobs.values() if isinstance(jobs, Mapping) else ()):
        steps = job.get("steps") if isinstance(job, Mapping) else None
        for step in (steps if isinstance(steps, list) else ()):
            if isinstance(step, Mapping) and isinstance(step.get("run"), str):
                scripts.append(step["run"])
    return scripts


def _matching(value: str, test_files: Sequence[str]) -> set[str]:
    """The test files that a path, a glob or the tests directory stands for."""
    path = value.strip("'\"()").removeprefix("./")
    if path.rstrip("/") == "tests":
        return set(test_files)
    return {name for name in test_files if fnmatch.fnmatchcase(name, path)}


def named_test_files(script: str, test_files: Sequence[str]) -> set[str]:
    """The test files a step's script hands to pytest: by path, by shell glob or as the directory.

    The script is read one command at a time, and only a command that invokes pytest counts. A
    comment line names nothing. Within a command, what ``--ignore``, ``--ignore-glob`` or a
    whole-file ``--deselect`` leaves out is taken from what the other words name, the word after
    an option that takes a value is not a path, and a quoted glob names nothing, because the
    shell hands it to pytest unexpanded. A node ID (``tests/test_x.py::test_name``) counts as
    its file.
    """
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    named: set[str] = set()
    for command in _COMMAND_BREAK.split("\n".join(lines).replace("\\\n", " ")):
        words = command.split()
        if not any(_PYTEST.search(word) for word in words):
            continue
        collected: set[str] = set()
        excluded: set[str] = set()
        position = 0
        while position < len(words):
            word = words[position]
            position += 1
            option, joined, value = word.partition("=")
            if option in EXCLUDING_OPTIONS:
                if not joined and position < len(words):
                    value = words[position]
                    position += 1
                if "::" not in value:
                    excluded |= _matching(value, test_files)
            elif word in VALUE_OPTIONS:
                position += 1
            elif not (word[:1] in ("'", '"') and _GLOB_CHARACTERS.intersection(word)):
                collected |= _matching(word.split("::", 1)[0], test_files)
        named |= collected - excluded
    return named


def check_test_wiring(root: Path, known_trigger_only: Mapping[str, Iterable[str]]) -> list[str]:
    """One line per test file that the workflows do not run the way their own lists say.

    Three rules, each a finding a review bot raised in the baseline:

    - every ``tests/test_*.py`` file is named by a pytest step of at least one workflow;
    - a workflow whose `paths:` filter starts it for a test file names that file in a step, or
      the gap is recorded in ``known_trigger_only`` (and a recorded gap still exists);
    - a workflow with a `paths:` filter is started by each test file its steps name.
    """
    test_files = sorted(path.relative_to(root).as_posix() for path in (root / "tests").glob("test_*.py"))
    errors: list[str] = []
    named_anywhere: set[str] = set()
    workflows: set[str] = set()
    for workflow in sorted((root / WORKFLOW_DIRECTORY).glob("*.y*ml")):
        label = (WORKFLOW_DIRECTORY / workflow.name).as_posix()
        workflows.add(workflow.name)
        document = read_workflow(workflow)
        named: set[str] = set()
        for script in workflow_scripts(document):
            named |= named_test_files(script, test_files)
        named_anywhere |= named
        try:
            starting = {event: {name for name in test_files if filter_matches(patterns, name)}
                        for event, patterns in workflow_filters(document).items()}
        except ValueError as error:
            errors.append(f"{label}: {error}; extend the reader in tests/test_prepush_checks.py")
            continue
        trigger_only = set().union(*starting.values()) - named
        recorded = set(known_trigger_only.get(workflow.name, ()))
        errors.extend(f"{label}: its paths filter starts it for {name}, which none of its steps names; "
                      "add the file to a pytest step that runs on every platform the test needs"
                      for name in sorted(trigger_only - recorded))
        errors.extend(f"{label}: {name} is recorded as started for but not run, and that is no longer so; "
                      "remove it from KNOWN_TRIGGER_ONLY in tests/test_prepush_checks.py"
                      for name in sorted(recorded - trigger_only))
        errors.extend(f"{label}: a step names {name}, but its {event} paths filter does not start it for that file"
                      for event, started in sorted(starting.items()) for name in sorted(named - started))
    errors.extend(f"{(WORKFLOW_DIRECTORY / name).as_posix()}: recorded in KNOWN_TRIGGER_ONLY in "
                  "tests/test_prepush_checks.py, but there is no such workflow; remove the entry"
                  for name in sorted(set(known_trigger_only) - workflows))
    errors.extend(f"{name}: no workflow step names it, so CI never runs it"
                  for name in test_files if name not in named_anywhere)
    return errors


# ----------------------------------------------------------------------------------------------
# Link labels that name a path
# ----------------------------------------------------------------------------------------------

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_INLINE_LINK = re.compile(r"(?<!!)\[([^\[\]]+)\]\(\s*<?([^()\s<>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_CODE_SPAN = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)")
_LINE_REFERENCE = re.compile(r":\d+(?:-\d+)?$")
_PATH_WITH_DIRECTORY = re.compile(r"[\w.@-]+(?:/[\w.@-]+)+\.[A-Za-z][A-Za-z0-9]*")
# A bare file name counts as a path only with an extension this repository's files use, so that a
# product name with a dot in it ("Node.js") is not read as one.
_BARE_FILE_NAME = re.compile(r"[\w.@-]+\.(?:md|mdc|py|sh|json|ya?ml|toml|txt|mjs|html|css|bat|ps1)")
# What to do about a reported label: the check cannot know which of the two the author meant.
LABEL_ADVICE = "spell the destination's path, or add words to a label that is not meant to name it"


def tracked_markdown(root: Path) -> list[Path]:
    """The tracked Markdown files that are on disk, the set ``scripts/check_docs.py`` checks.

    A file that git still lists after it was moved away without staging is left out: the label
    that still spells its old path is the finding, and a path that cannot be read would end the
    check before reporting it. Outside a git checkout the call raises.
    """
    listing = subprocess.check_output(["git", "ls-files", "-z", "--", "*.md"], cwd=root,
                                      stderr=subprocess.DEVNULL)
    return [path for name in listing.decode("utf-8").split("\0") if name and (path := root / name).is_file()]


def prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """The numbered lines of a Markdown text that are outside its fenced code blocks.

    A fence closes on a line of its own character that is at least as long and holds nothing
    else, so a longer fence can show a shorter one. A line that only opens with an inline code
    span of three backticks is prose.
    """
    opened: tuple[str, int] | None = None
    for number, line in enumerate(text.splitlines(), 1):
        marker = _FENCE.match(line)
        if opened is None:
            if marker and not (marker.group(1)[0] == "`" and "`" in marker.group(2)):
                opened = (marker.group(1)[0], len(marker.group(1)))
            else:
                yield number, line
        elif (marker and marker.group(1)[0] == opened[0] and len(marker.group(1)) >= opened[1]
              and not marker.group(2).strip()):
            opened = None


def path_label(text: str) -> str | None:
    """The repository path a link label spells, or None when the label is ordinary text.

    Backticks around the label and a trailing line reference (``:12`` or ``:12-20``) are dropped.
    """
    label = _LINE_REFERENCE.sub("", text.strip().strip("`").strip()).removeprefix("./")
    if _PATH_WITH_DIRECTORY.fullmatch(label) or _BARE_FILE_NAME.fullmatch(label):
        return label
    return None


def _inline_links(line: str) -> list[tuple[str, str]]:
    """The (label, destination) pairs of a line's inline links, without the ones shown as code."""
    spans = [match.span() for match in _CODE_SPAN.finditer(line)]
    links = []
    for match in _INLINE_LINK.finditer(line):
        if not any(start < match.start() and match.end() < end for start, end in spans):
            links.append((match.group(1), match.group(2)))
    return links


def check_link_labels(root: Path, documents: Iterable[Path]) -> list[str]:
    """One line per inline link whose label spells a repository path other than its destination.

    The label may be the destination's path from the repository root, any trailing part of it
    (``pr-review.md`` for ``flows/pr-review.md``) or the path from the document's own directory.
    External links, links with ordinary text, fenced examples and links shown as inline code are
    not read; whether the destination exists is what ``scripts/check_docs.py`` checks. A label
    that is a path on purpose and leads elsewhere (a file name that links to the guide about it)
    is reported too, and ``LABEL_ADVICE`` in the line says what to do.
    """
    root = root.resolve()
    errors: list[str] = []
    for document in documents:
        for number, line in prose_lines(document.read_text(encoding="utf-8")):
            for text, destination in _inline_links(line):
                label = path_label(text)
                url = urlsplit(destination)
                if label is None or url.scheme or url.netloc or not url.path:
                    continue
                raw = unquote(url.path)
                target = (root / raw.lstrip("/") if raw.startswith("/") else document.parent / raw).resolve()
                if not target.is_relative_to(root):
                    continue
                relative = target.relative_to(root).as_posix()
                if (relative == label or relative.endswith("/" + label)
                        or (document.parent / label).resolve() == target):
                    continue
                errors.append(f"{document.resolve().relative_to(root).as_posix()}:{number}: the link label "
                              f"`{label}` names another path than its destination {relative}; {LABEL_ADVICE}")
    return errors


# ----------------------------------------------------------------------------------------------
# The current tree passes
# ----------------------------------------------------------------------------------------------

def test_the_workflows_run_every_test_file_the_way_their_lists_say():
    assert check_test_wiring(ROOT, KNOWN_TRIGGER_ONLY) == []


def tracked_markdown_or_skip(root: Path) -> list[Path]:
    """The tracked Markdown of a checkout; a tree without git or its history skips the test."""
    try:
        return tracked_markdown(root)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")


def test_every_path_shaped_link_label_names_its_destination():
    documents = tracked_markdown_or_skip(ROOT)
    assert documents, "git lists no tracked Markdown, so the check would pass on anything"
    assert check_link_labels(ROOT, documents) == []


# ----------------------------------------------------------------------------------------------
# Fixtures that reproduce each finding class
# ----------------------------------------------------------------------------------------------

def _tree(tmp_path: Path, workflows: Mapping[str, str], tests: Sequence[str]) -> Path:
    (tmp_path / WORKFLOW_DIRECTORY).mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    for name, text in workflows.items():
        (tmp_path / WORKFLOW_DIRECTORY / name).write_text(text, encoding="utf-8")
    for name in tests:
        (tmp_path / "tests" / name).write_text("def test_it():\n    pass\n", encoding="utf-8")
    return tmp_path


FULL_SUITE = """on:
  pull_request:
jobs:
  tests:
    steps:
      - run: python -B -m pytest tests/ -p tests.ci_shard -q
"""

FOCUSED = """on:
  pull_request:
    paths:
      - src/queue/**
      - tests/test_queue*.py
  push:
    branches: [main]
    paths:
      - src/queue/**
      - tests/test_queue*.py
jobs:
  queue:
    steps:
      - uses: actions/checkout@v7
      - name: Queue tests
        run: >-
          python -B -m pytest tests/test_queue_store.py
          tests/test_queue_tools.py -q -p no:cacheprovider
"""


def test_a_test_file_that_no_workflow_step_names_is_reported(tmp_path):
    """The finding on #748 and #850: new tests that no workflow command collects."""
    root = _tree(tmp_path, {"focused.yml": FOCUSED},
                 ["test_queue_store.py", "test_queue_tools.py", "test_installer.py"])
    assert check_test_wiring(root, {}) == ["tests/test_installer.py: no workflow step names it, so CI never runs it"]
    (root / WORKFLOW_DIRECTORY / "full.yml").write_text(FULL_SUITE, encoding="utf-8")
    assert check_test_wiring(root, {}) == []


def test_a_step_that_omits_a_file_its_workflow_starts_for_is_reported(tmp_path):
    """The finding on #935: the focused step names the family's files and leaves one out."""
    root = _tree(tmp_path, {"focused.yml": FOCUSED, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py", "test_queue_integrity.py"])
    errors = check_test_wiring(root, {})
    assert len(errors) == 1
    assert errors[0].startswith(".github/workflows/focused.yml: its paths filter starts it for "
                                "tests/test_queue_integrity.py, which none of its steps names")
    assert check_test_wiring(root, {"focused.yml": ["tests/test_queue_integrity.py"]}) == []


def test_a_recorded_gap_that_is_closed_must_leave_the_record(tmp_path):
    root = _tree(tmp_path, {"focused.yml": FOCUSED, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py"])
    errors = check_test_wiring(root, {"focused.yml": ["tests/test_queue_tools.py"], "gone.yml": ["tests/test_x.py"]})
    assert errors == [
        ".github/workflows/focused.yml: tests/test_queue_tools.py is recorded as started for but not "
        "run, and that is no longer so; remove it from KNOWN_TRIGGER_ONLY in tests/test_prepush_checks.py",
        ".github/workflows/gone.yml: recorded in KNOWN_TRIGGER_ONLY in tests/test_prepush_checks.py, "
        "but there is no such workflow; remove the entry"]


def test_a_step_whose_file_does_not_start_its_workflow_is_reported(tmp_path):
    """The trigger half of #748: the workflow runs the file but does not start for a change to it."""
    workflow = FOCUSED.replace("tests/test_queue_tools.py -q", "tests/test_queue_tools.py tests/test_planner.py -q")
    root = _tree(tmp_path, {"focused.yml": workflow, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py", "test_planner.py"])
    assert check_test_wiring(root, {}) == [
        ".github/workflows/focused.yml: a step names tests/test_planner.py, but its pull_request paths filter "
        "does not start it for that file",
        ".github/workflows/focused.yml: a step names tests/test_planner.py, but its push paths filter "
        "does not start it for that file"]


def test_only_a_path_handed_to_pytest_counts_as_named():
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    assert named_test_files("python -m pytest tests/test_a.py::test_one './tests/test_b.py' -q", tests) == {
        "tests/test_a.py", "tests/test_b.py"}
    assert named_test_files("pytest tests/test_[ab].py", tests) == {"tests/test_a.py", "tests/test_b.py"}
    assert named_test_files("python -B -m pytest tests -p tests.ci_shard", tests) == set(tests)
    assert named_test_files("pytest tests/test_a.py \\\n  tests/test_b.py; (pytest tests/test_c.py)",
                            tests) == set(tests)
    # A comment and a command that does not invoke pytest name nothing.
    assert named_test_files("# pytest tests/test_a.py\npytest tests/test_b.py", tests) == {"tests/test_b.py"}
    assert named_test_files("git diff --stat -- tests/test_a.py", tests) == set()
    assert named_test_files("pip install pytest && ls tests/test_a.py\ncat tests/test_b.py", tests) == set()
    assert named_test_files("pip install pytest-asyncio tests/test_a.py", tests) == set()
    assert named_test_files("lint-pytest tests/test_a.py", tests) == set()


def test_what_a_command_excludes_or_only_passes_as_a_value_is_not_named():
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    # A node ID leaves the rest of its file in the run; a whole file, a glob and a directory do not.
    assert named_test_files("pytest tests/ --deselect tests/test_b.py::test_one", tests) == set(tests)
    assert named_test_files("pytest tests/test_*.py --ignore-glob 'tests/test_[bc].py'", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest tests/test_*.py --ignore-glob='tests/test_[bc].py'", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest tests/test_a.py --ignore tests", tests) == set()
    # The shell hands a quoted glob to pytest as it is, and pytest finds no such file.
    assert named_test_files("pytest 'tests/test_[ab].py' \"tests/test_*.py\"", tests) == set()
    # The options are spelled out here: a loop over the module's own tuples would not miss a dropped one.
    for option in ("--basetemp", "--confcutdir", "--rootdir", "-W", "-c", "-k", "-m", "-o", "-p"):
        assert named_test_files(f"pytest {option} tests tests/test_a.py", tests) == {"tests/test_a.py"}, option
    for option in ("--deselect", "--ignore", "--ignore-glob"):
        for command in (f"pytest tests/ {option} tests/test_c.py", f"pytest {option}=tests/test_c.py tests/"):
            assert named_test_files(command, tests) == {"tests/test_a.py", "tests/test_b.py"}, command


def test_a_paths_filter_is_read_the_way_github_documents_it():
    assert filter_matches(["tests/test_queue*.py"], "tests/test_queue_store.py")
    assert not filter_matches(["tests/*.py"], "tests/fixtures/test_queue.py")
    assert filter_matches(["tests/**"], "tests/fixtures/test_queue.py")
    assert filter_matches(["docs/**/*.md"], "docs/guide.md") and filter_matches(["docs/**/*.md"], "docs/a/b.md")
    assert not filter_matches(["tests/test_queue.py"], "tests/test_queue.pyc")
    assert not filter_matches(["tests/**", "!tests/test_slow.py"], "tests/test_slow.py")
    assert filter_matches(["!tests/test_slow.py", "tests/**"], "tests/test_slow.py")


def test_filter_syntax_the_reader_does_not_know_is_reported_not_guessed(tmp_path):
    workflow = FOCUSED.replace("tests/test_queue*.py", "tests/test_queue_[a-z]+.py")
    root = _tree(tmp_path, {"focused.yml": workflow, "full.yml": FULL_SUITE}, ["test_queue_store.py"])
    errors = check_test_wiring(root, {})
    assert errors == [".github/workflows/focused.yml: unsupported filter syntax: tests/test_queue_[a-z]+.py; "
                      "extend the reader in tests/test_prepush_checks.py"]
    (root / WORKFLOW_DIRECTORY / "focused.yml").write_text(
        FOCUSED.replace("    branches: [main]\n", "    paths-ignore: [docs/**]\n"), encoding="utf-8")
    assert check_test_wiring(root, {}) == [".github/workflows/focused.yml: unsupported filter key: "
                                           "push.paths-ignore; extend the reader in tests/test_prepush_checks.py"]
    (root / WORKFLOW_DIRECTORY / "focused.yml").write_text(
        "on:\n  push:\n    paths: tests/**\njobs: {}\n", encoding="utf-8")
    assert check_test_wiring(root, {}) == [
        ".github/workflows/focused.yml: unsupported filter value: push.paths is not a list; "
        "extend the reader in tests/test_prepush_checks.py"]


def test_a_workflow_is_read_under_either_extension_trigger_and_spelling_of_on(tmp_path):
    workflow = ('"on":\n  pull_request_target:\n    paths: [tests/test_queue*.py]\n'
                "jobs:\n  queue:\n    steps:\n      - run: python -m pytest tests/test_queue_store.py -q\n")
    root = _tree(tmp_path, {"focused.yaml": workflow, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py"])
    assert check_test_wiring(root, {}) == [
        ".github/workflows/focused.yaml: its paths filter starts it for tests/test_queue_tools.py, which none of "
        "its steps names; add the file to a pytest step that runs on every platform the test needs"]


def test_only_the_lines_outside_fenced_blocks_are_prose():
    text = ("before\n```python\ninside\n``` not a closing line\nstill inside\n```\nbetween\n"
            "~~~~\n~~~\ninside the longer fence\n~~~~~\nafter\n``` `span` and prose\n")
    assert list(prose_lines(text)) == [(1, "before"), (7, "between"), (12, "after"), (13, "``` `span` and prose")]


def _mismatch(location: str, label: str, destination: str) -> str:
    return f"{location}: the link label `{label}` names another path than its destination {destination}; {LABEL_ADVICE}"


def test_a_link_label_left_behind_by_a_move_is_reported(tmp_path):
    """The finding on #762: the destination moved to docs/records/, the visible path did not."""
    flow = tmp_path / "flows" / "refresh.md"
    flow.parent.mkdir()
    (tmp_path / "docs" / "records").mkdir(parents=True)
    (tmp_path / "docs" / "records" / "audit-2026-11-07.md").write_text("# Audit\n", encoding="utf-8")
    flow.write_text("Record the result in\n[`docs/audit-2026-11-07.md`](../docs/records/audit-2026-11-07.md).\n",
                    encoding="utf-8")
    assert check_link_labels(tmp_path, [flow]) == [
        _mismatch("flows/refresh.md:2", "docs/audit-2026-11-07.md", "docs/records/audit-2026-11-07.md")]
    flow.write_text("[`docs/records/audit-2026-11-07.md`](../docs/records/audit-2026-11-07.md)\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [flow]) == []


def test_labels_that_spell_the_destination_in_any_accepted_form_pass(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "[flows/pr-review.md](../flows/pr-review.md#autodev-mode) from the root,\n"
        "[./flows/pr-review.md](../flows/pr-review.md) from the root with a leading dot,\n"
        "[pr-review.md](../flows/pr-review.md) by its trailing part,\n"
        "[`src/engine/config.py:571`](../src/engine/config.py) with a line,\n"
        "[../flows/pr-review.md](../flows/pr-review.md) from this directory,\n"
        "[./records/audit.md](records/audit.md \"The audit\") with a title,\n"
        "[docs/guide.md](gu%69de.md) percent-encoded,\n"
        "[the review flow](../flows/pr-review.md) and [Node.js](runtime.md) as ordinary text.\n",
        encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == []


def test_links_the_check_does_not_read_are_left_alone(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "[docs/old.md](https://example.invalid/docs/new.md) and [docs/old.md](//example.invalid/new.md) elsewhere,\n"
        "[docs/old.md](mailto:docs@example.invalid) by mail,\n"
        "[docs/old.md](#section) inside this document, [docs/old.md](../../outside/new.md) outside the tree,\n"
        "`[docs/old.md](new.md)` shown as code, and an image ![docs/figure.md](figure.png).\n"
        "```markdown\n[docs/old.md](new.md)\n```\n"
        "~~~\n[docs/old.md](new.md)\n```\n[docs/old.md](new.md)\n~~~\n"
        "````markdown\n```\n[docs/old.md](new.md)\n```\n[docs/old.md](new.md)\n````\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == []


def test_a_mismatch_is_reported_in_every_form_a_link_is_written_in(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "[docs/old.md](new.md \"The new one\") with a title,\n"
        "[docs/old.md](<new.md>) in angle brackets,\n"
        "[./docs/old.md](new.md) with a leading dot,\n"
        "~~~\nfenced\n~~~\n"
        "[docs/old.md](new.md) after a closed fence,\n"
        "```` ``` ```` is an inline code span, and [docs/old.md](new.md) follows it.\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [
        _mismatch(f"docs/guide.md:{number}", "docs/old.md", "docs/new.md") for number in (1, 2, 3, 7, 8)]


def test_each_mismatched_label_on_a_line_is_reported_with_its_line(tmp_path):
    document = tmp_path / "README.md"
    document.write_text("# Title\n\nSee [docs/a.md](docs/b.md), [`tests/README.md`](docs/tests.md) "
                        "and [setup.py](/scripts/install.py).\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [
        _mismatch("README.md:3", "docs/a.md", "docs/b.md"),
        _mismatch("README.md:3", "tests/README.md", "docs/tests.md"),
        _mismatch("README.md:3", "setup.py", "scripts/install.py")]
    guide = tmp_path / "docs" / "guide.md"
    guide.parent.mkdir()
    guide.write_text("[`src/store.py:12-20`](../src/cache.py) cites a line, and\n"
                     "[docs/a.md](/docs/b.md) starts at the repository root.\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [guide]) == [
        _mismatch("docs/guide.md:1", "src/store.py", "src/cache.py"),
        _mismatch("docs/guide.md:2", "docs/a.md", "docs/b.md")]


def test_a_document_git_lists_but_the_tree_no_longer_holds_is_left_out(tmp_path, monkeypatch):
    """A tracked file moved away without staging: the label that still names it is what gets reported."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "kept.md").write_text("[docs/moved.md](records/moved.md)\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: b"docs/kept.md\0docs/moved.md\0")
    documents = tracked_markdown(tmp_path)
    assert documents == [tmp_path / "docs" / "kept.md"]
    assert check_link_labels(tmp_path, documents) == [
        _mismatch("docs/kept.md:1", "docs/moved.md", "docs/records/moved.md")]


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError(128, ["git", "ls-files"]),
                                     FileNotFoundError("git")], ids=["no-repository", "no-git"])
def test_a_tree_git_cannot_list_skips_the_label_check_instead_of_failing(tmp_path, monkeypatch, failure):
    def refuse(*args, **kwargs):
        raise failure

    monkeypatch.setattr(subprocess, "check_output", refuse)
    with pytest.raises(pytest.skip.Exception, match="not a git checkout"):
        tracked_markdown_or_skip(tmp_path)

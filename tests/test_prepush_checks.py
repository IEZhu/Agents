"""Local checks for two finding classes that review bots repeated, to run before a push (#891).

A bot finding costs a fix, a push and another review round. The baseline of the four weeks before
this module (docs/records/bot-finding-classes-2026-12-23.md) holds 530 inline bot findings on 96
merged pull requests. Most of them need a reader. Two classes can be decided from the tree alone,
and each is a function here that returns one line per finding, like the checks in
``scripts/check_docs.py``:

- ``check_test_wiring``: a test file that the workflows do not run the way their own lists say.
  It automates the manual grep that AGENTS.md ("Make changes") asks for after adding a test.
- ``check_link_labels``: a Markdown link whose visible text is a repository path that is not the
  file the link leads to, which is what a move leaves behind when only the destination is updated.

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
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit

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
# pytest options whose value is a path that is left out, not collected.
EXCLUDING_OPTIONS = ("--deselect", "--ignore", "--ignore-glob")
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

    `paths-ignore` raises ``ValueError`` for the same reason as unknown pattern syntax: no
    workflow here uses it, and reading it as "no filter" would hide what the workflow skips.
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
        if isinstance(settings.get("paths"), list):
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


def named_test_files(script: str, test_files: Sequence[str]) -> set[str]:
    """The test files a step's script hands to pytest: by path, by shell glob or as the directory.

    The script is read one command at a time, and only a command that invokes pytest counts.
    Neither a comment line nor the path after an excluding option does. A node ID
    (``tests/test_x.py::test_name``) counts as its file.
    """
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    named: set[str] = set()
    for command in _COMMAND_BREAK.split("\n".join(lines).replace("\\\n", " ")):
        words = command.split()
        if not any(_PYTEST.search(word) for word in words):
            continue
        excluded_next = False
        for word in words:
            if excluded_next:
                excluded_next = False
                continue
            if word in EXCLUDING_OPTIONS:
                excluded_next = True
                continue
            candidate = word.strip("'\"()").removeprefix("./").split("::", 1)[0]
            if candidate in ("tests", "tests/"):
                named.update(test_files)
            elif candidate.startswith("tests/"):
                named.update(name for name in test_files if fnmatch.fnmatchcase(name, candidate))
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

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_LINK = re.compile(r"(?<!!)\[([^\[\]]+)\]\(\s*<?([^()\s<>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_CODE_SPAN = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)")
_LINE_REFERENCE = re.compile(r":\d+(?:-\d+)?$")
_PATH_WITH_DIRECTORY = re.compile(r"[\w.@-]+(?:/[\w.@-]+)+\.[A-Za-z][A-Za-z0-9]*")
# A bare file name counts as a path only with an extension this repository's files use, so that a
# product name with a dot in it ("Node.js") is not read as one.
_BARE_FILE_NAME = re.compile(r"[\w.@-]+\.(?:md|mdc|py|sh|json|ya?ml|toml|txt|mjs|html|css|bat|ps1)")


def tracked_markdown(root: Path) -> list[Path]:
    """The tracked Markdown files, the set ``scripts/check_docs.py`` checks by default."""
    listing = subprocess.check_output(["git", "ls-files", "-z", "--", "*.md"], cwd=root)
    return [root / name for name in listing.decode("utf-8").split("\0") if name]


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
    not read; whether the destination exists is what ``scripts/check_docs.py`` checks.
    """
    root = root.resolve()
    errors: list[str] = []
    for document in documents:
        fence = None
        for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), 1):
            marker = _FENCE.match(line)
            if marker:
                if fence is None:
                    fence = marker.group(1)[0]
                elif marker.group(1)[0] == fence:
                    fence = None
                continue
            if fence is not None:
                continue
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
                errors.append(f"{document.resolve().relative_to(root).as_posix()}:{number}: "
                              f"the link label `{label}` names another path than its destination {relative}")
    return errors


# ----------------------------------------------------------------------------------------------
# The current tree passes
# ----------------------------------------------------------------------------------------------

def test_the_workflows_run_every_test_file_the_way_their_lists_say():
    assert check_test_wiring(ROOT, KNOWN_TRIGGER_ONLY) == []


def test_every_path_shaped_link_label_names_its_destination():
    documents = tracked_markdown(ROOT)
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
    # A comment, an excluded path and a command that does not invoke pytest name nothing.
    assert named_test_files("# pytest tests/test_a.py\npytest tests/test_b.py", tests) == {"tests/test_b.py"}
    assert named_test_files("pytest tests/test_a.py --deselect tests/test_b.py::test_one "
                            "--ignore=tests/test_c.py", tests) == {"tests/test_a.py"}
    assert named_test_files("git diff --stat -- tests/test_a.py", tests) == set()
    assert named_test_files("pip install pytest && ls tests/test_a.py\ncat tests/test_b.py", tests) == set()
    assert named_test_files("pip install pytest-asyncio tests/test_a.py", tests) == set()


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


def test_a_link_label_left_behind_by_a_move_is_reported(tmp_path):
    """The finding on #762: the destination moved to docs/records/, the visible path did not."""
    flow = tmp_path / "flows" / "refresh.md"
    flow.parent.mkdir()
    (tmp_path / "docs" / "records").mkdir(parents=True)
    (tmp_path / "docs" / "records" / "audit-2026-11-07.md").write_text("# Audit\n", encoding="utf-8")
    flow.write_text("Record the result in\n[`docs/audit-2026-11-07.md`](../docs/records/audit-2026-11-07.md).\n",
                    encoding="utf-8")
    assert check_link_labels(tmp_path, [flow]) == [
        "flows/refresh.md:2: the link label `docs/audit-2026-11-07.md` names another path than its destination "
        "docs/records/audit-2026-11-07.md"]
    flow.write_text("[`docs/records/audit-2026-11-07.md`](../docs/records/audit-2026-11-07.md)\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [flow]) == []


def test_labels_that_spell_the_destination_in_any_accepted_form_pass(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "[flows/pr-review.md](../flows/pr-review.md#autodev-mode) from the root,\n"
        "[pr-review.md](../flows/pr-review.md) by its trailing part,\n"
        "[`src/engine/config.py:571`](../src/engine/config.py) with a line,\n"
        "[../flows/pr-review.md](../flows/pr-review.md) from this directory,\n"
        "[./records/audit.md](records/audit.md \"The audit\") with a title,\n"
        "[the review flow](../flows/pr-review.md) and [Node.js](runtime.md) as ordinary text,\n"
        "[docs/old.md](https://example.invalid/docs/new.md) outside the repository,\n"
        "`[docs/old.md](new.md)` shown as code, and an image ![docs/figure.md](figure.png).\n"
        "```markdown\n[docs/old.md](new.md)\n```\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == []


def test_each_mismatched_label_on_a_line_is_reported_with_its_line(tmp_path):
    document = tmp_path / "README.md"
    document.write_text("# Title\n\nSee [docs/a.md](docs/b.md), [`tests/README.md`](docs/tests.md) "
                        "and [setup.py](/scripts/install.py).\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [
        "README.md:3: the link label `docs/a.md` names another path than its destination docs/b.md",
        "README.md:3: the link label `tests/README.md` names another path than its destination docs/tests.md",
        "README.md:3: the link label `setup.py` names another path than its destination scripts/install.py"]
    guide = tmp_path / "docs" / "guide.md"
    guide.parent.mkdir()
    guide.write_text("[`src/store.py:12-20`](../src/cache.py) cites a line, and\n"
                     "[docs/a.md](/docs/b.md) starts at the repository root.\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [guide]) == [
        "docs/guide.md:1: the link label `src/store.py` names another path than its destination src/cache.py",
        "docs/guide.md:2: the link label `docs/a.md` names another path than its destination docs/b.md"]

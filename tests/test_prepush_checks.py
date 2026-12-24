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
import os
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

# Filter patterns that start a workflow for test files of which its steps name only some; the
# full suite runs the rest. Patterns are recorded, not files: a new test file in a family that
# is already partly run changes nothing here, while an exact list of files would turn the
# integration branch red whenever two pull requests that are each green merge one after the
# other. A pattern that is not recorded has every file it matches named by a step, and a new
# file it matches fails until a step names it or, where the workflow may not be edited, until
# the pattern is recorded here. A recorded pattern fails once that no longer describes its
# workflow, so the record only describes the tree.
KNOWN_PARTLY_RUN: dict[str, tuple[str, ...]] = {
    "shared-runtime.yml": (
        "tests/test_cooperation*.py",
        "tests/test_subagent*.py",
        "tests/test_workmap_*.py",
    ),
    "workspace-bindings.yml": (
        "tests/test_daemon*.py",
        "tests/test_user_sync.py",
        "tests/test_user_sync_history.py",
    ),
}
WIRING_ADVICE = ("name the file in a pytest step that runs on every platform the test needs, or, where the "
                 "workflow may not be edited, record the pattern in KNOWN_PARTLY_RUN in tests/test_prepush_checks.py")
RECORD_ADVICE = "remove it from KNOWN_PARTLY_RUN in tests/test_prepush_checks.py"

# The triggers whose `paths:` list decides whether a change starts the workflow.
FILTERED_EVENTS = ("pull_request", "pull_request_target", "push")
# pytest options whose value is left out of the run: a path, a glob or a node ID.
EXCLUDING_OPTIONS = ("--deselect", "--ignore", "--ignore-glob")
# pytest options whose next word is a value, never a path to collect. One missing here lets its
# value count as a path, which matters only where that value spells a test file.
VALUE_OPTIONS = ("--basetemp", "--capture", "--color", "--confcutdir", "--config-file", "--durations",
                 "--durations-min", "--import-mode", "--junit-prefix", "--junit-xml", "--junitprefix", "--junitxml",
                 "--log-auto-indent", "--log-cli-date-format", "--log-cli-format", "--log-cli-level",
                 "--log-date-format", "--log-disable", "--log-file", "--log-file-date-format", "--log-file-format",
                 "--log-file-level", "--log-file-mode", "--log-format", "--log-level", "--maxfail",
                 "--override-ini", "--pythonwarnings", "--report-chars", "--rootdir", "--tb", "-W", "-c", "-k",
                 "-m", "-n", "-o", "-p", "-r")
# Interpreter options whose next word is a value, so `python -W error -m pytest` still runs pytest.
# Python ends its own options at `-c`, so an interpreter that reaches it runs no module.
PYTHON_VALUE_OPTIONS = ("-W", "-X")


def _program_pattern(names: str) -> re.Pattern[str]:
    """A program by name, after a directory in either separator and with or without `.exe`.

    A Windows runner spells `.venv\\Scripts\\pytest.exe` for what Linux spells `.venv/bin/pytest`.
    """
    return re.compile(rf"(?:\S*[/\\])?(?:{names})(?:\.exe)?")


# Programs that take the word pytest as an argument without running it: printing or installing it.
_NOT_RUNNING_PYTEST = _program_pattern(r"echo|printf|pip[\d.]*")
_GLOB_CHARACTERS = frozenset("*?[")
_PYTEST_PROGRAM = _program_pattern("pytest")
_PYTHON_PROGRAM = _program_pattern(r"python[\d.]*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Where one shell command ends and the next begins, when unquoted.
_COMMAND_BREAKS = frozenset(";&|")
# What separates the words of a quoted argument, where the word pytest may still stand.
_INNER_BREAK = re.compile(r"[\s;&|]+")
# After these, or at the start of a line, an unquoted `#` begins a comment.
_WORD_BOUNDARY = frozenset(" \t;&|()")
_UNSUPPORTED_FILTER_SYNTAX = re.compile(r"[?+\[\]{}!\\]")


def filter_pattern(pattern: str) -> re.Pattern[str]:
    """A `paths:` filter pattern as a regular expression over a repository path.

    `*` stays inside one path segment, `**` crosses segments and `**/` also matches no directory
    at all, as GitHub documents them; consecutive `**` fragments become one. Any other special
    character raises ``ValueError``: this repository's filters use none, and a guess about one
    would silently change what the check believes a workflow starts for.
    """
    if _UNSUPPORTED_FILTER_SYNTAX.search(pattern):
        raise ValueError(f"unsupported filter syntax: {pattern}")
    parts: list[str] = []
    position = 0
    while position < len(pattern):
        if pattern.startswith("**", position):
            crosses = pattern.startswith("**/", position)
            part = "(?:.*/)?" if crosses else ".*"
            position += 3 if crosses else 2
            # Consecutive fragments match what one does; each kept would be another unbounded
            # quantifier for `fullmatch` to backtrack through.
            if parts and parts[-1] in ("(?:.*/)?", ".*"):
                parts[-1] = part if parts[-1] == part else ".*"
            else:
                parts.append(part)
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


def shell_units(line: str) -> Iterator[tuple[str, bool]]:
    """A script line in the units the shell quotes by, each with whether it stands unquoted.

    A unit is one character, or a backslash with the character it escapes: any character outside
    quotes, the next one inside double quotes, none inside single quotes. Quote characters, what
    they enclose and escaped characters are not unquoted. Quotes are tracked within the line only,
    which is all a pytest command here needs; the comment and command readers share this one.
    """
    quote = None
    position = 0
    while position < len(line):
        character = line[position]
        if character == "\\" and quote != "'":
            unit, unquoted = line[position:position + 2], False
        else:
            unit, unquoted = character, quote is None and character not in "'\""
            if quote is None and character in "'\"":
                quote = character
            elif character == quote:
                quote = None
        yield unit, unquoted
        position += len(unit)


def without_comment(line: str) -> str:
    """A script line without its shell comment: from an unquoted, unescaped `#` that begins a word."""
    at_word_start = True
    position = 0
    for unit, unquoted in shell_units(line):
        if unit == "#" and unquoted and at_word_start:
            return line[:position]
        at_word_start = unquoted and unit in _WORD_BOUNDARY
        position += len(unit)
    return line


def line_commands(line: str) -> list[list[str]]:
    """The words of each command of one script line.

    A command ends at an unquoted `;`, `&` or `|` (`&&` and `||` included), a word at an unquoted
    blank, so a quoted argument stays one word whatever it holds. The words keep their quotes:
    ``named_test_files`` reads a quoted glob as naming nothing.
    """
    commands: list[list[str]] = [[]]
    word: str | None = None
    for unit, unquoted in shell_units(line):
        if unquoted and (unit.isspace() or unit in _COMMAND_BREAKS):
            if word is not None:
                commands[-1].append(word)
                word = None
            if unit in _COMMAND_BREAKS:
                commands.append([])
        else:
            word = (word or "") + unit
    if word is not None:
        commands[-1].append(word)
    return [words for words in commands if words]


def ends_inside_quote(line: str) -> bool:
    """Whether a script line ends with a quote still open, under the reader's line-local quoting.

    The reader takes backslashes and single and double quotes as POSIX does, within one line. A
    runner's shell can quote otherwise: in PowerShell a backslash escapes nothing, and in bash's
    `$'...'` an escaped `\\'` stays inside the string while this reader takes it for the closing
    quote. Then the open part may hold commands that run.
    """
    quote = None
    for unit, _ in shell_units(line):
        if quote is None and unit in ("'", '"'):
            quote = unit
        elif unit == quote:
            quote = None
    return quote is not None


def script_lines(script: str) -> list[str]:
    """A step's script as lines, its shell comments dropped and its continued lines joined."""
    return "\n".join(without_comment(line) for line in script.splitlines()).replace("\\\n", " ").split("\n")


def script_commands(script: str) -> list[list[str]]:
    """The words of each command of a step's script, its shell comments dropped."""
    return [words for line in script_lines(script) for words in line_commands(line)]


def _program_position(words: Sequence[str]) -> int:
    """The index of the program a command's words start.

    Stepped over are an opening parenthesis, leading `NAME=value` assignments, `env`, `uvx` and
    `uv run`, the prefixes ``tests/test_content_checks_workflow.py`` accepts too.
    """
    index = 0
    while index < len(words):
        word = words[index].lstrip("(")
        if not word or _ASSIGNMENT.match(word) or word in ("env", "uvx"):
            index += 1
        elif word == "uv" and words[index + 1:index + 2] == ["run"]:
            index += 2
        else:
            break
    return index


def _program(words: Sequence[str], index: int) -> str:
    """The program at ``index``, without an opening parenthesis or quotes."""
    return words[index].lstrip("(").strip("'\"") if index < len(words) else ""


def _python_module(words: Sequence[str], index: int) -> list[str] | None:
    """The module that the Python interpreter at ``index`` runs with `-m`, and its arguments.

    None when it runs no module: its options end at a script, at `-c` or with no `-m` at all.
    """
    index += 1
    while index < len(words) and words[index] != "-m":
        if not words[index].startswith("-") or words[index] == "-c":
            return None
        index += 2 if words[index] in PYTHON_VALUE_OPTIONS else 1
    return list(words[index + 1:]) or None


def pytest_arguments(words: Sequence[str]) -> list[str] | None:
    """pytest's own arguments when a command's words invoke it, otherwise None.

    The program in command position decides: `pytest` or a path ending in it, or a Python
    interpreter whose `-m` names pytest. `echo pytest` and `pip install pytest` run another
    program, so the words after them name nothing.
    """
    index = _program_position(words)
    program = _program(words, index)
    if _PYTEST_PROGRAM.fullmatch(program):
        return list(words[index + 1:])
    if _PYTHON_PROGRAM.fullmatch(program):
        module = _python_module(words, index)
        if module and module[0] == "pytest":
            return module[1:]
    return None


def pytest_commands(script: str) -> list[list[str]]:
    """pytest's arguments in each command of a step's script that invokes it; comments are dropped."""
    return [arguments for words in script_commands(script) if (arguments := pytest_arguments(words)) is not None]


def unread_pytest_commands(script: str) -> list[str]:
    """The commands of a step's script that hold the word pytest and whose program the reader cannot follow.

    A wrapped invocation such as `timeout 600 python -m pytest` would otherwise read as no pytest
    and take its workflow out of the filter rules without a word, so it is reported instead.
    Known not to run pytest, and left out: printing or installing it (`echo`, `printf`, `pip` and
    `python -m pip`, by any path or version, and `uv pip`). A Python running another module may
    run pytest itself (`python -m coverage run -m pytest`), so it is reported. The word counts
    inside a quoted argument too, where `python -c 'import pytest; pytest.main()'` may run it. A
    line's last command whose quote stays open gets no exemption: under another shell's quoting,
    `echo "C:\\dir\\"; pytest tests/x.py` in PowerShell, the open part is a command that runs. So
    the first line of a string that a quote carries onto the next one is reported too when it holds
    the word pytest; the line it continues on is read as unquoted, since quotes are tracked within
    a line.
    """
    unread = []
    for line in script_lines(script):
        commands = line_commands(line)
        open_quote = ends_inside_quote(line)
        for position, words in enumerate(commands):
            if pytest_arguments(words) is not None or not _holds_pytest(words):
                continue
            if not _prints_or_installs(words) or (open_quote and position == len(commands) - 1):
                unread.append(" ".join(words))
    return unread


def _holds_pytest(words: Sequence[str]) -> bool:
    """Whether the word pytest stands in a command's words, a quoted argument's words included."""
    return any(_PYTEST_PROGRAM.fullmatch(part.strip("'\"()")) for word in words for part in _INNER_BREAK.split(word))


def _prints_or_installs(words: Sequence[str]) -> bool:
    """Whether a command prints or installs what follows: `echo`, `printf`, `pip`, `uv pip`, `python -m pip`."""
    index = _program_position(words)
    program = _program(words, index)
    if _NOT_RUNNING_PYTEST.fullmatch(program) or (program == "uv" and words[index + 1:index + 2] == ["pip"]):
        return True
    module = _python_module(words, index) if _PYTHON_PROGRAM.fullmatch(program) else None
    return bool(module and _NOT_RUNNING_PYTEST.fullmatch(module[0]))


def _path_of(word: str) -> str:
    """A command word as the path it spells: without quotes, parentheses, a node ID or a leading ./."""
    return word.strip("'\"()").split("::", 1)[0].removeprefix("./")


def _files(path: str, test_files: Sequence[str]) -> set[str]:
    """The test files a path stands for: itself, what its glob matches, or the whole tests directory."""
    if path.rstrip("/") == "tests":
        return set(test_files)
    return {name for name in test_files if fnmatch.fnmatchcase(name, path)}


def named_test_files(script: str, test_files: Sequence[str]) -> set[str]:
    """The test files a step's script hands to pytest: by path, by shell glob or as the directory.

    The script is read one command at a time, and only a command that invokes pytest counts. A
    node ID (``tests/test_x.py::test_name``) counts as its file, the word after an option that
    takes a value is not a path, and a quoted glob names nothing, because the shell hands it to
    pytest unexpanded. What a command leaves out follows pytest: ``--ignore`` and
    ``--ignore-glob`` take a file out of a directory that pytest walks and leave a file that the
    command names itself, while a whole-file ``--deselect`` takes it out either way.
    """
    named: set[str] = set()
    for words in pytest_commands(script):
        explicit: set[str] = set()
        walked: set[str] = set()
        ignored: set[str] = set()
        deselected: set[str] = set()
        position = 0
        while position < len(words):
            word = words[position]
            position += 1
            option, joined, value = word.partition("=")
            if option in EXCLUDING_OPTIONS:
                if not joined and position < len(words):
                    value = words[position]
                    position += 1
                if option != "--deselect":
                    ignored |= _files(_path_of(value), test_files)
                elif "::" not in value:
                    deselected |= _files(_path_of(value), test_files)
            elif word in VALUE_OPTIONS:
                position += 1
            else:
                path = _path_of(word)
                if word[:1] in ("'", '"') and _GLOB_CHARACTERS.intersection(path):
                    continue
                (walked if path.rstrip("/") == "tests" else explicit).update(_files(path, test_files))
        named |= (explicit | (walked - ignored)) - deselected
    return named


def check_test_wiring(root: Path, known_partly_run: Mapping[str, Iterable[str]]) -> list[str]:
    """One line per place where the workflows do not run the test files the way their own lists say.

    Three rules, each a form of a finding that a review bot raised in the baseline:

    - every ``tests/test_*.py`` file is named by a pytest step of at least one workflow;
    - a `paths:` pattern that starts a workflow for test files has all of them named by that
      workflow's steps, or is recorded in ``known_partly_run`` (and a recorded pattern still
      describes its workflow);
    - a workflow with a `paths:` filter is started by each test file its steps name.

    The last two read only a workflow that invokes pytest: a lint job filtered on ``**.py``
    starts for every test file and is not meant to run one. A command that holds the word pytest
    and whose program the reader cannot follow is reported rather than guessed, and its workflow
    is not read further.
    """
    test_files = sorted(path.relative_to(root).as_posix() for path in (root / "tests").glob("test_*.py"))
    errors: list[str] = []
    named_anywhere: set[str] = set()
    workflows: set[str] = set()
    for workflow in sorted((root / WORKFLOW_DIRECTORY).glob("*.y*ml")):
        label = (WORKFLOW_DIRECTORY / workflow.name).as_posix()
        workflows.add(workflow.name)
        document = read_workflow(workflow)
        scripts = workflow_scripts(document)
        named: set[str] = set()
        for script in scripts:
            named |= named_test_files(script, test_files)
        named_anywhere |= named
        unread = [command for script in scripts for command in unread_pytest_commands(script)]
        if unread:
            errors.extend(f"{label}: cannot tell whether `{command}` runs pytest; extend the reader in "
                          "tests/test_prepush_checks.py" for command in unread)
            continue
        starting: dict[str, set[str]] = {}
        unnamed: dict[str, set[str]] = {}
        if any(pytest_commands(script) for script in scripts):
            try:
                for event, patterns in workflow_filters(document).items():
                    starting[event] = {name for name in test_files if filter_matches(patterns, name)}
                    for pattern in patterns:
                        if not pattern.startswith("!"):
                            matched = {name for name in starting[event] if filter_pattern(pattern).fullmatch(name)}
                            unnamed.setdefault(pattern, set()).update(matched - named)
            except ValueError as error:
                errors.append(f"{label}: {error}; extend the reader in tests/test_prepush_checks.py")
                continue
        recorded = set(known_partly_run.get(workflow.name, ()))
        errors.extend(f"{label}: its paths filter `{pattern}` starts it for {', '.join(sorted(files))}, which none "
                      f"of its steps names; {WIRING_ADVICE}"
                      for pattern, files in sorted(unnamed.items()) if files and pattern not in recorded)
        errors.extend(f"{label}: `{pattern}` is recorded as partly run, and that is no longer so; {RECORD_ADVICE}"
                      for pattern in sorted(recorded) if not unnamed.get(pattern))
        errors.extend(f"{label}: a step names {name}, but its {event} paths filter does not start it for that file"
                      for event, started in sorted(starting.items()) for name in sorted(named - started))
    errors.extend(f"{(WORKFLOW_DIRECTORY / name).as_posix()}: recorded in KNOWN_PARTLY_RUN in "
                  "tests/test_prepush_checks.py, but there is no such workflow; remove the entry"
                  for name in sorted(set(known_partly_run) - workflows))
    errors.extend(f"{name}: no workflow step names it, so CI never runs it"
                  for name in test_files if name not in named_anywhere)
    return errors


# ----------------------------------------------------------------------------------------------
# Link labels that name a path
# ----------------------------------------------------------------------------------------------

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
# A fence may open on the line of a list item's marker; it never closes on one.
_FENCE_OPENING = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(`{3,}|~{3,})(.*)$")
_INLINE_LINK = re.compile(r"(?<!!)\[([^\[\]]+)\]\(\s*<?([^()\s<>]+)>?(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^()]*\)))?\s*\)")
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
    check before reporting it. The call ignores the caller's ``GIT_*`` variables, which could
    point it at another repository, and raises where git cannot list the tree.
    """
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    listing = subprocess.check_output(["git", "ls-files", "-z", "--", "*.md"], cwd=root, env=environment,
                                      stderr=subprocess.PIPE)
    return [path for name in listing.decode("utf-8").split("\0") if name and (path := root / name).is_file()]


def prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """The numbered lines of a Markdown text that are outside its fenced code blocks.

    A fence may open after a list item's marker. It closes on a line of its own character that
    is at least as long and holds nothing else, so a longer fence can show a shorter one. A line
    that only opens with an inline code span of three backticks is prose.
    """
    opened: tuple[str, int] | None = None
    for number, line in enumerate(text.splitlines(), 1):
        marker = (_FENCE_OPENING if opened is None else _FENCE).match(line)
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


def _escaped(line: str, position: int) -> bool:
    """Whether a backslash escapes the character at ``position``: an odd number of them before it."""
    before = line[:position]
    return (len(before) - len(before.rstrip("\\"))) % 2 == 1


def _inline_links(line: str) -> list[tuple[str, str]]:
    """The (label, destination) pairs of a line's inline links.

    Left out are the ones shown as code and the ones whose opening bracket is escaped, which
    Markdown renders as literal text.
    """
    spans = [match.span() for match in _CODE_SPAN.finditer(line)]
    links = []
    for match in _INLINE_LINK.finditer(line):
        if _escaped(line, match.start()):
            continue
        if not any(start < match.start() and match.end() < end for start, end in spans):
            links.append((match.group(1), match.group(2)))
    return links


def _comment_opening(text: str) -> int | None:
    """Where the first HTML comment in a stretch of prose opens: a `<!--` neither escaped nor code."""
    spans = [match.span() for match in _CODE_SPAN.finditer(text)]
    position = text.find("<!--")
    while position >= 0:
        if not _escaped(text, position) and not any(start <= position < end for start, end in spans):
            return position
        position = text.find("<!--", position + 1)
    return None


def _closes_in_paragraph(numbered: Sequence[tuple[int, str]], index: int, offset: int) -> bool:
    """Whether a `-->` follows ``offset`` of the line at ``index`` before its paragraph ends.

    A paragraph ends at a blank line and at a fenced block, which leaves a gap in the numbers.
    """
    number, line = numbered[index]
    if "-->" in line[offset:]:
        return True
    for later, text in numbered[index + 1:]:
        if later != number + 1 or not text.strip():
            return False
        if "-->" in text:
            return True
        number = later
    return False


def without_html_comments(lines: Iterable[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """The numbered prose lines with the text of each HTML comment replaced by a blank.

    A comment runs from `<!--` to the next `-->`, and `<!-->` is a whole one, as CommonMark has
    it. One that starts a line may run across blank lines, as an HTML block does; one after other
    text on its line is a comment only when a `-->` closes it inside its paragraph, and is text
    otherwise, as Markdown renders it. An opening that is escaped or shown as inline code is text;
    inside a comment, backticks mean nothing. The blank keeps a link from forming across a
    removed comment.
    """
    numbered = list(lines)
    inside = False
    for index, (number, line) in enumerate(numbered):
        kept: list[str] = []
        position = 0
        while True:
            if inside:
                end = line.find("-->", position)
                if end < 0:
                    break
                inside, position = False, end + 3
            else:
                found = _comment_opening(line[position:])
                if found is None:
                    kept.append(line[position:])
                    break
                start = position + found
                if line[:start].strip() and not _closes_in_paragraph(numbered, index, start + 2):
                    kept.append(line[position:start + 4])
                    position = start + 4
                    continue
                kept.append(line[position:start] + " ")
                inside, position = True, start + 2
        yield number, "".join(kept)


def check_link_labels(root: Path, documents: Iterable[Path]) -> list[str]:
    """One line per inline link whose label spells a repository path other than its destination.

    The label may be the destination's path from the repository root, any trailing part of it
    (``pr-review.md`` for ``flows/pr-review.md``) or the path from the document's own directory.
    External links, links with ordinary text, fenced examples, links inside HTML comments and links
    shown as inline code are not read; whether the destination exists is what
    ``scripts/check_docs.py`` checks. A label
    that is a path on purpose and leads elsewhere (a file name that links to the guide about it)
    is reported too, and ``LABEL_ADVICE`` in the line says what to do.
    """
    root = root.resolve()
    errors: list[str] = []
    for document in documents:
        for number, line in without_html_comments(prose_lines(document.read_text(encoding="utf-8"))):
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
    assert check_test_wiring(ROOT, KNOWN_PARTLY_RUN) == []


def tracked_markdown_or_skip(root: Path) -> list[Path]:
    """The tracked Markdown of a checkout.

    A tree without a ``.git`` entry, such as an unpacked archive, skips the test. A checkout that
    git cannot list fails it: a skip there would read as a pass of a check that never ran.
    """
    if not (root / ".git").exists():
        pytest.skip("not a git checkout")
    try:
        return tracked_markdown(root)
    except (OSError, subprocess.CalledProcessError) as error:
        detail = (getattr(error, "stderr", None) or b"").decode("utf-8", "replace").strip()
        pytest.fail(f"git cannot list the Markdown of this checkout: {error} {detail}".rstrip())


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
    assert check_test_wiring(root, {}) == [
        ".github/workflows/focused.yml: its paths filter `tests/test_queue*.py` starts it for "
        "tests/test_queue_integrity.py, which none of its steps names; name the file in a pytest step that runs "
        "on every platform the test needs, or, where the workflow may not be edited, record the pattern in "
        "KNOWN_PARTLY_RUN in tests/test_prepush_checks.py"]
    assert check_test_wiring(root, {"focused.yml": ["tests/test_queue*.py"]}) == []


def test_a_new_file_in_a_family_that_is_recorded_as_partly_run_changes_nothing(tmp_path):
    """Two pull requests that each add a file to such a family stay green together, in either order."""
    root = _tree(tmp_path, {"focused.yml": FOCUSED, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py", "test_queue_integrity.py"])
    record = {"focused.yml": ["tests/test_queue*.py"]}
    for later in ("test_queue_leases.py", "test_queue_windows.py"):
        (root / "tests" / later).write_text("def test_it():\n    pass\n", encoding="utf-8")
        assert check_test_wiring(root, record) == []


def test_a_record_that_no_longer_describes_its_workflow_must_go(tmp_path):
    root = _tree(tmp_path, {"focused.yml": FOCUSED, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py"])
    stale = ".github/workflows/{}: `{}` is recorded as partly run, and that is no longer so; " + RECORD_ADVICE
    # Every file the pattern matches is named by a step; the pattern is in no filter; the workflow is gone.
    assert check_test_wiring(root, {"focused.yml": ["tests/test_queue*.py", "tests/test_gone*.py"],
                                    "gone.yml": ["tests/test_x.py"]}) == [
        stale.format("focused.yml", "tests/test_gone*.py"), stale.format("focused.yml", "tests/test_queue*.py"),
        ".github/workflows/gone.yml: recorded in KNOWN_PARTLY_RUN in tests/test_prepush_checks.py, "
        "but there is no such workflow; remove the entry"]
    assert RECORD_ADVICE == "remove it from KNOWN_PARTLY_RUN in tests/test_prepush_checks.py"
    # A workflow that stopped invoking pytest runs none of the files it is recorded for.
    (root / WORKFLOW_DIRECTORY / "focused.yml").write_text(FOCUSED.replace("python -B -m pytest", "ls"),
                                                         encoding="utf-8")
    assert check_test_wiring(root, {"focused.yml": ["tests/test_queue*.py"]}) == [
        stale.format("focused.yml", "tests/test_queue*.py")]


def test_a_workflow_that_invokes_no_pytest_is_not_asked_about_its_filters(tmp_path):
    lint = ("on:\n  pull_request:\n    paths: ['**.py']\njobs:\n  lint:\n    steps:\n"
            "      - run: |\n          # pytest runs in the full suite\n          ruff check .\n")
    scan = "on:\n  push:\n    paths-ignore: [docs/**]\njobs:\n  scan:\n    steps:\n      - run: echo scan\n"
    root = _tree(tmp_path, {"lint.yml": lint, "scan.yml": scan, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py"])
    assert check_test_wiring(root, {}) == []
    # The same filter on a workflow that does run pytest is read, and its files have to be named.
    (root / WORKFLOW_DIRECTORY / "lint.yml").write_text(
        lint.replace("ruff check .", "python -m pytest tests/test_queue_store.py"), encoding="utf-8")
    errors = check_test_wiring(root, {})
    assert len(errors) == 1 and errors[0].startswith(
        ".github/workflows/lint.yml: its paths filter `**.py` starts it for tests/test_queue_tools.py, which")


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
    # A parametrized node ID is quoted for its brackets and still names its file.
    assert named_test_files("pytest \"tests/test_a.py::test_one[case-1]\" -q", tests) == {"tests/test_a.py"}
    # A comment and a command that does not invoke pytest name nothing.
    assert named_test_files("# pytest tests/test_a.py\npytest tests/test_b.py", tests) == {"tests/test_b.py"}
    assert named_test_files("git diff --stat -- tests/test_a.py", tests) == set()
    assert named_test_files("pip install pytest && ls tests/test_a.py\ncat tests/test_b.py", tests) == set()
    assert named_test_files("pip install pytest-asyncio tests/test_a.py", tests) == set()
    assert named_test_files("lint-pytest tests/test_a.py", tests) == set()


def test_only_a_command_whose_program_is_pytest_names_files():
    """The program in command position decides, not the word pytest anywhere in the command."""
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    for command in ("echo pytest tests/test_b.py", "pip install pytest tests/test_b.py",
                    "python -m pip install pytest tests/test_b.py", "python -c pytest tests/test_b.py",
                    "python tests/test_b.py -m pytest", "uv pip install pytest tests/test_b.py",
                    "python -c pass -m pytest tests/test_b.py", "python -c -m pytest tests/test_b.py"):
        assert named_test_files(command, tests) == set(), command
    for command in ("LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_b.py -q",
                    "env A=1 B=2 uv run pytest tests/test_b.py", "uvx pytest tests/test_b.py",
                    "python3.11 -W error -X dev -B -m pytest tests/test_b.py", "( pytest tests/test_b.py )",
                    "'pytest' tests/test_b.py",
                    # A Windows runner spells the program with backslashes and `.exe`.
                    "pytest.exe tests/test_b.py", ".venv\\Scripts\\pytest.exe tests/test_b.py",
                    ".venv\\Scripts\\python.exe -m pytest tests/test_b.py",
                    "C:/Python311/python3.11.exe -m pytest tests/test_b.py"):
        assert named_test_files(command, tests) == {"tests/test_b.py"}, command


def test_a_pytest_the_reader_cannot_follow_is_reported_not_read_as_none():
    """A wrapped step would otherwise take its workflow out of the filter rules without a word."""
    for command in ("timeout 600 python -B -m pytest tests/test_a.py", "coverage run -m pytest tests/test_a.py",
                    "xvfb-run -a .venv/bin/pytest tests/test_a.py", "python -c 'import pytest'",
                    "python -m coverage run -m pytest tests/test_a.py", "python -m cProfile -m pytest tests/test_a.py"):
        assert unread_pytest_commands(command) == [command], command
    for command in ("python -m pytest tests/test_a.py", "echo pytest", "printf pytest", "pip install pytest",
                    "pip3 install -U pytest", "uv pip install pytest", "python -m pip install pytest",
                    "python3 -W error -m pip install pytest pytest-asyncio", "# timeout 600 pytest",
                    "pip install pytest-asyncio", "ls tests/test_pytest.py", ".venv/bin/pip install pytest",
                    "pip3.11 install pytest", "/usr/bin/echo pytest", ".venv\\Scripts\\pip.exe install pytest",
                    ".venv\\Scripts\\pytest.exe tests/test_a.py", 'echo "run; pytest tests/test_a.py"'):
        assert unread_pytest_commands(command) == [], command
    # The word pytest inside a quoted argument still counts: that code may run it.
    for command in ("python -c 'import pytest; pytest.main([\"tests/test_a.py\"])'", 'sh -c "pytest tests/test_a.py"'):
        assert unread_pytest_commands(command) == [command], command
    # A quote the reader sees left open may be closed under the runner's shell, where what follows
    # runs: PowerShell escapes nothing with a backslash, and in bash's `$'...'` quoting `\'` is an
    # escaped quote that the reader takes for a closing one.
    for command in ('echo "C:\\dir\\"; pytest tests/test_b.py', "echo $'a\\'b'; pytest tests/test_b.py",
                    "pip install 'x; pytest tests/test_b.py"):
        assert unread_pytest_commands(command) == [command], command
    assert unread_pytest_commands("echo 'x'; pytest tests/a.py\necho \"y; pytest\"") == []
    # Only the command the open quote runs into loses its exemption, and a quote holds the other kind.
    assert unread_pytest_commands('echo "pytest"; echo "x; pytest tests/a.py') == ['echo "x; pytest tests/a.py']
    assert unread_pytest_commands("echo \"it's pytest\"") == []
    # An escaped quote opens none.
    assert unread_pytest_commands("echo it\\'s pytest") == []
    # The first line of a string that a quote carries onto the next is reported when it holds pytest.
    assert unread_pytest_commands('echo "Run pytest\nlater"') == ['echo "Run pytest']
    assert unread_pytest_commands("echo start\ntime pytest tests/a.py # x\nexec pytest") == [
        "time pytest tests/a.py", "exec pytest"]


def test_a_workflow_with_a_wrapped_pytest_step_is_reported(tmp_path):
    workflow = FOCUSED.replace("python -B -m pytest", "timeout 600 python -B -m pytest")
    root = _tree(tmp_path, {"focused.yml": workflow, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py", "test_queue_integrity.py"])
    assert check_test_wiring(root, {"focused.yml": ["tests/test_queue*.py"]}) == [
        ".github/workflows/focused.yml: cannot tell whether `timeout 600 python -B -m pytest "
        "tests/test_queue_store.py tests/test_queue_tools.py -q -p no:cacheprovider` runs pytest; extend the reader "
        "in tests/test_prepush_checks.py"]


def test_a_shell_comment_hands_nothing_after_it_to_pytest():
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    for command in ("python -m pytest tests/test_a.py # tests/test_b.py",
                    "python -m pytest tests/test_a.py #tests/test_b.py && pytest tests/test_c.py",
                    "pytest tests/test_a.py # a comment ends the line \\\n  tests/test_b.py",
                    # Each operator, a tab and the start of a line begin a word, so the `#` after them
                    # begins a comment; a backslash inside single quotes escapes nothing.
                    "pytest tests/test_a.py;# x && pytest tests/test_b.py",
                    "pytest tests/test_a.py&# x; pytest tests/test_b.py",
                    "pytest tests/test_a.py|# x; pytest tests/test_b.py",
                    "(pytest tests/test_a.py)# x; pytest tests/test_b.py",
                    "pytest tests/test_a.py\t# tests/test_b.py",
                    "pytest -k 'a\\' tests/test_a.py # tests/test_b.py",
                    "pytest tests/test_a.py \\\n# tests/test_b.py",
                    "(# x; pytest tests/test_b.py\npytest tests/test_a.py)"):
        assert named_test_files(command, tests) == {"tests/test_a.py"}, command
    # A `#` inside quotes, escaped, or inside a word begins no comment.
    assert named_test_files('pytest -k "x #y" tests/test_a.py', tests) == {"tests/test_a.py"}
    assert named_test_files("pytest -k 'x #y' tests/test_a.py", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest -k x \\#y tests/test_a.py", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest -k x\\ #y tests/test_a.py", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest -k x#y tests/test_a.py", tests) == {"tests/test_a.py"}
    assert without_comment("pytest -k \"a \\\" #b\" tests/test_a.py # c") == "pytest -k \"a \\\" #b\" tests/test_a.py "


def test_a_quoted_argument_stays_one_word_whatever_it_holds():
    """Commands and words split only outside quotes, so a quoted value names no file and ends no command."""
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    for command in ('pytest -o "cache_dir=x tests/test_b.py" tests/test_a.py',
                    "pytest -k 'a or tests/test_b.py' tests/test_a.py",
                    'pytest -k "a;b" tests/test_a.py', "pytest -k 'a && b || c | d & e' tests/test_a.py",
                    'echo "run; pytest tests/test_b.py" && pytest tests/test_a.py',
                    "echo 'x | pytest tests/test_b.py'; pytest tests/test_a.py",
                    'pytest -k "a \\" ; tests/test_b.py" tests/test_a.py'):
        assert named_test_files(command, tests) == {"tests/test_a.py"}, command
    # An escaped separator outside quotes ends no command either, and an unquoted one does.
    assert named_test_files("pytest -k a\\;b tests/test_a.py", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest tests/test_a.py;pytest tests/test_b.py|pytest tests/test_c.py", tests) == set(tests)
    assert script_commands('echo "a; b" && pytest -k "x y" tests/test_a.py') == [
        ["echo", '"a; b"'], ["pytest", "-k", '"x y"', "tests/test_a.py"]]


def test_what_a_command_leaves_out_follows_pytest():
    """Checked against pytest 9.2.0: --ignore applies to a directory it walks, --deselect to any file."""
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    rest = {"tests/test_a.py", "tests/test_b.py"}
    # The options are spelled out here: a loop over the module's own tuples would not miss a dropped one.
    for option in ("--deselect", "--ignore", "--ignore-glob"):
        for command in (f"pytest tests/ {option} tests/test_c.py", f"pytest {option}=tests/test_c.py tests/"):
            assert named_test_files(command, tests) == rest, command
    assert named_test_files("pytest tests/ --ignore-glob 'tests/test_[c].py'", tests) == rest
    # A file the command names itself runs whatever --ignore says; a whole-file --deselect removes it.
    assert named_test_files("pytest tests/test_a.py tests/test_c.py --ignore tests/test_c.py", tests) == {
        "tests/test_a.py", "tests/test_c.py"}
    assert named_test_files("pytest tests/test_*.py --ignore-glob='tests/test_[bc].py'", tests) == set(tests)
    assert named_test_files("pytest tests/test_a.py --ignore tests", tests) == {"tests/test_a.py"}
    assert named_test_files("pytest tests/test_a.py tests/test_c.py --deselect tests/test_c.py", tests) == {
        "tests/test_a.py"}
    # A node ID leaves the rest of its file in the run.
    assert named_test_files("pytest tests/ --deselect tests/test_b.py::test_one", tests) == set(tests)
    # What one command leaves out, another command of the same script may still run.
    assert named_test_files("pytest tests/test_c.py\npytest tests/ --ignore tests/test_c.py", tests) == set(tests)
    assert named_test_files("pytest tests/test_c.py\npytest tests/ --deselect tests/test_c.py", tests) == set(tests)


def test_a_quoted_glob_and_the_value_of_an_option_name_nothing():
    tests = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    # The shell hands a quoted glob to pytest as it is, and pytest finds no such file.
    assert named_test_files("pytest 'tests/test_[ab].py' \"tests/test_*.py\" 'tests/test_?.py'", tests) == set()
    for option in ("--basetemp", "--capture", "--color", "--confcutdir", "--config-file", "--durations",
                   "--durations-min", "--import-mode", "--junit-prefix", "--junit-xml", "--junitprefix", "--junitxml",
                   "--log-auto-indent", "--log-cli-date-format", "--log-cli-format", "--log-cli-level",
                   "--log-date-format", "--log-disable", "--log-file", "--log-file-date-format", "--log-file-format",
                   "--log-file-level", "--log-file-mode", "--log-format", "--log-level", "--maxfail",
                   "--override-ini", "--pythonwarnings", "--report-chars", "--rootdir", "--tb", "-W", "-c", "-k",
                   "-m", "-n", "-o", "-p", "-r"):
        assert named_test_files(f"pytest {option} tests tests/test_a.py", tests) == {"tests/test_a.py"}, option
        assert named_test_files(f"pytest {option} tests/test_b.py tests/test_a.py", tests) == {
            "tests/test_a.py"}, option


def test_a_paths_filter_is_read_the_way_github_documents_it():
    assert filter_matches(["tests/test_queue*.py"], "tests/test_queue_store.py")
    assert not filter_matches(["tests/*.py"], "tests/fixtures/test_queue.py")
    assert filter_matches(["tests/**"], "tests/fixtures/test_queue.py")
    assert filter_matches(["docs/**/*.md"], "docs/guide.md") and filter_matches(["docs/**/*.md"], "docs/a/b.md")
    assert not filter_matches(["tests/test_queue.py"], "tests/test_queue.pyc")
    assert not filter_matches(["tests/**", "!tests/test_slow.py"], "tests/test_slow.py")
    assert filter_matches(["!tests/test_slow.py", "tests/**"], "tests/test_slow.py")


def test_consecutive_double_stars_become_one_quantifier():
    """Each `**` kept would be another unbounded quantifier for fullmatch to backtrack through."""
    assert filter_pattern("**/**/a.py").pattern == r"(?:.*/)?a\.py"
    assert filter_pattern("docs/**/**").pattern == filter_pattern("docs/******").pattern == "docs/.*"
    assert filter_pattern("**/" * 40 + "x").pattern == "(?:.*/)?x"
    assert filter_pattern("a/**/b/**").pattern == "a/(?:.*/)?b/.*"
    assert filter_pattern("docs/****/x").pattern == filter_pattern("docs/**/**x").pattern == "docs/.*x"
    for path in ("a.py", "x/a.py", "x/y/a.py"):
        assert filter_matches(["**/**/a.py"], path), path
    assert not filter_matches(["**/**/a.py"], "x/ba.py")


def test_a_file_that_a_negated_pattern_takes_out_is_no_gap(tmp_path):
    workflow = FOCUSED.replace("      - tests/test_queue*.py\n",
                               "      - tests/test_queue*.py\n      - '!tests/test_queue_slow.py'\n")
    root = _tree(tmp_path, {"focused.yml": workflow, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py", "test_queue_slow.py"])
    assert check_test_wiring(root, {}) == []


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
    for value in (" tests/**", ""):
        (root / WORKFLOW_DIRECTORY / "focused.yml").write_text(
            FOCUSED.replace("    branches: [main]\n", "").replace(
                "    paths:\n      - src/queue/**\n      - tests/test_queue*.py\njobs:", f"    paths:{value}\njobs:"),
            encoding="utf-8")
        assert check_test_wiring(root, {}) == [
            ".github/workflows/focused.yml: unsupported filter value: push.paths is not a list; "
            "extend the reader in tests/test_prepush_checks.py"], repr(value)


def test_a_workflow_is_read_under_either_extension_trigger_and_spelling_of_on(tmp_path):
    workflow = ('"on":\n  pull_request_target:\n    paths: [tests/test_queue*.py]\n'
                "jobs:\n  queue:\n    steps:\n      - run: python -m pytest tests/test_queue_store.py -q\n")
    root = _tree(tmp_path, {"focused.yaml": workflow, "full.yml": FULL_SUITE},
                 ["test_queue_store.py", "test_queue_tools.py"])
    assert check_test_wiring(root, {}) == [
        ".github/workflows/focused.yaml: its paths filter `tests/test_queue*.py` starts it for "
        f"tests/test_queue_tools.py, which none of its steps names; {WIRING_ADVICE}"]


def test_only_the_lines_outside_fenced_blocks_are_prose():
    text = ("before\n```python\ninside\n``` not a closing line\nstill inside\n```\nbetween\n"
            "~~~~\n~~~\ninside the longer fence\n~~~~~\nafter\n``` `span` and prose\n")
    assert list(prose_lines(text)) == [(1, "before"), (7, "between"), (12, "after"), (13, "``` `span` and prose")]
    # A fence that opens on a list item's line, an indented one, and a closing line with trailing spaces.
    listed = "- ```python\n  inside the item\n  ```\nafter the item\n1. ~~~\n   inside\n   ~~~\nlast\n"
    assert list(prose_lines(listed)) == [(4, "after the item"), (8, "last")]
    indented = "   ```\n   inside\n   ```  \nafter\n"
    assert list(prose_lines(indented)) == [(4, "after")]
    # Inside a fence, a list item that shows a fence marker is content and closes nothing.
    assert list(prose_lines("```\n- ```\nstill inside\n```\nafter\n")) == [(5, "after")]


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
        "[./records/audit.md](records/audit.md 'The audit') and [records/audit.md](records/audit.md (The audit)),\n"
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
        "An escaped bracket is literal text: \\[docs/old.md](new.md) and \\\\\\[docs/old.md](new.md).\n"
        "```markdown\n[docs/old.md](new.md)\n```\n"
        "~~~\n[docs/old.md](new.md)\n```\n[docs/old.md](new.md)\n~~~\n"
        "````markdown\n```\n[docs/old.md](new.md)\n```\n[docs/old.md](new.md)\n````\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == []


def test_a_link_inside_an_html_comment_is_not_read(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "<!-- [docs/old.md](new.md) --> a comment on one line,\n"
        "text <!-- [docs/old.md](new.md 'Title') --> inside a paragraph,\n"
        "<!--\n[docs/old.md](new.md)\n`-->` ends it even in backticks: [docs/a.md](new.md)\n"
        "<!-- opens [docs/old.md](new.md)\nand closes --> on another line,\n"
        "<!-- one --> text <!-- [docs/old.md](new.md) --> two on a line,\n"
        "[docs/old.md]<!-- -->(new.md) forms no link across a comment.\n\n"
        "text <!-- one\ntwo [docs/old.md](new.md)\nthree --> closes two lines later.\n\n"  # 11-14
        "  <!-- an indented opening starts its line\n\n[docs/old.md](new.md)\n\n-->\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [_mismatch("docs/guide.md:5", "docs/a.md", "docs/new.md")]


def test_only_a_real_html_comment_hides_a_link(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "<!-- a comment --> [docs/old.md](new.md) after it,\n"
        "the marker `<!--` shown as code opens none: [docs/old.md](new.md),\n"
        "an escaped one \\<!-- opens none: [docs/old.md](new.md),\n"
        "<!--> is a whole comment: [docs/old.md](new.md),\n"
        "```\n<!--\n```\na comment opened in a fence is code: [docs/old.md](new.md)\n"
        "-->\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [
        _mismatch(f"docs/guide.md:{number}", "docs/old.md", "docs/new.md") for number in (1, 2, 3, 4, 8)]


def test_an_opening_after_text_is_a_comment_only_when_its_paragraph_closes_it(tmp_path):
    """Markdown renders a `<!--` after other text, with no `-->` in its paragraph, as text."""
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "The marker <!-- opens no comment here.\n\nSee [docs/old.md](new.md).\n\n"  # 1-4
        "text <!-- opens\n\n[docs/old.md](new.md) between\n\nlater -->\n\n"  # 5-10
        "[docs/old.md](new.md \"<!--\") with one in its title, and [docs/old.md](new.md) after it.\n\n"  # 11-12
        "text <!-- [docs/b.md](new.md)\nstill the paragraph --> [docs/old.md](new.md)\n\n"  # 13-15
        "text <!-- before a fence\n```\n-->\n```\n[docs/old.md](new.md) after it.\n\n"  # 16-21
        "<!-- a comment that starts its line\n\n[docs/c.md](new.md)\n\nruns across blank lines -->\n\n"  # 22-27
        "text <!-- [docs/d.md](new.md) --> closes on its line: [docs/old.md](new.md)\n\n"  # 28-29
        "text <!-- before a fence\n```\ncode\n```\n[docs/old.md](new.md) and then -->\n\n"  # 30-35
        "text [docs/<!--old.md](new.md) has one in its label, which is then no path.\n\n"  # 36-37
        "a --> b <!-- c\n\n[docs/old.md](new.md) after a close that came before the opening\n\nd -->\n\n"  # 38-43
        "text <!-- x\n   \n[docs/old.md](new.md) after a line of blanks -->\n\n"  # 44-47
        "See [docs/old.md<!-->](new.md), where the whole comment leaves the label a path.\n",  # 48
        encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [
        _mismatch(f"docs/guide.md:{number}", "docs/old.md", "docs/new.md")
        for number in (3, 7, 11, 11, 14, 20, 28, 34, 40, 46, 48)]


def test_a_mismatch_is_reported_in_every_form_a_link_is_written_in(tmp_path):
    document = tmp_path / "docs" / "guide.md"
    document.parent.mkdir()
    document.write_text(
        "[docs/old.md](new.md \"The new one\") with a title,\n"
        "[docs/old.md](<new.md>) in angle brackets,\n"
        "[./docs/old.md](new.md) with a leading dot,\n"
        "~~~\nfenced\n~~~\n"
        "[docs/old.md](new.md) after a closed fence,\n"
        "```` ``` ```` is an inline code span, and [docs/old.md](new.md) follows it.\n"
        "[docs/old.md](new.md 'The new one') with a single-quoted title,\n"
        "[docs/old.md](new.md (The new one)) with a title in parentheses,\n"
        "an escaped backslash leaves the bracket open: \\\\[docs/old.md](new.md).\n", encoding="utf-8")
    assert check_link_labels(tmp_path, [document]) == [
        _mismatch(f"docs/guide.md:{number}", "docs/old.md", "docs/new.md") for number in (1, 2, 3, 7, 8, 9, 10, 11)]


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


def test_the_listing_does_not_follow_the_callers_git_variables(tmp_path, monkeypatch):
    seen = {}

    def listing(command, **options):
        seen.update(options["env"])
        return b""

    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setattr(subprocess, "check_output", listing)
    assert tracked_markdown(tmp_path) == []
    assert "PATH" in seen and not [name for name in seen if name.upper().startswith("GIT_")]


def _outcome(root: Path) -> str:
    """How the listing of a root ends, spelled out: pytest reports a skip that escapes a test as skipped."""
    try:
        tracked_markdown_or_skip(root)
    except pytest.skip.Exception as skipped:
        return f"skipped: {skipped}"
    except pytest.fail.Exception as failed:
        return f"failed: {failed}"
    return "listed"


def test_a_tree_without_a_repository_skips_the_label_check(tmp_path):
    assert _outcome(tmp_path) == "skipped: not a git checkout"


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError(128, ["git", "ls-files"], stderr=b"fatal: bad"),
                                     FileNotFoundError("git")], ids=["git-refuses", "no-git"])
def test_a_checkout_git_cannot_list_fails_the_label_check_instead_of_skipping(tmp_path, monkeypatch, failure):
    """A skip here would read as a pass of a check that never ran."""
    def refuse(*args, **kwargs):
        raise failure

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(subprocess, "check_output", refuse)
    assert _outcome(tmp_path).startswith("failed: git cannot list the Markdown of this checkout")

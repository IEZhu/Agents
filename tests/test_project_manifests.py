"""The two manifests that decide what a fresh installation gets and what CI checks.

`requirements.txt` is the only thing `python -m venv` plus `pip install -r` puts in
an installation's environment, so a runtime dependency that reaches only
`pyproject.toml` is absent wherever the package itself was not installed. The
workflow triggers decide which changes are tested at all, so an installer whose
change starts no workflow that runs the installers' tests ships without any run
of them. The Full suite is that workflow: every pull request starts it, and it
runs `tests/` whole through the launcher `tests/run_shards.py`. A path filter on
it would bring back the rule below, that a `paths:` list names each file.

The second invariant used to answer that by reimplementing two parsers that
belong to someone else -- GitHub's path-filter globs and enough of a shell and of
pytest's command line to tell an invocation from a mention -- and three review
rounds each found another gap in the emulation, the fix for one round becoming
the subject of the next (#555). Neither parser is here any more.

A `pull_request` trigger that filters nothing is cover for every path. A `paths:`
entry has to name the file verbatim, and an exclusion after that entry cancels
it, because GitHub reads the list in order and takes the last pattern that
matches. No glob is interpreted, so no glob can be interpreted
wrongly; a file covered only by a glob, or named before an exclusion, fails
with the remedy in the message, which is to name it after the line that would
cancel it -- what a reader of the workflow wants anyway. A `run` command is
executed instead of parsed, and what the shell does with it is read where the
recorder cannot see it: a command the step's own shell cannot fail on is no
evidence, and a relative argument is replayed from the directory the step ran
in. The executing part is the harness `tests/test_content_checks_workflow.py`
built for #632: the script goes
to `bash -e` in a throwaway tree of this repository's tracked path names, with
every program that could be pytest replaced by a shim that records its argv and
exits 0. What that shim recorded then goes to the real pytest in a tree of the
same shape, where the files in question are the only ones holding a test, and
"does this command run the file" is answered by pytest running it or not.

So `echo pytest x.py` records nothing because `echo` is not the shim; `--ignore
x.py` is pytest's own exclusion rather than a value this file forgot to drop;
`--collect-only` collects and runs nothing because that is what pytest does with
it; and a glob is expanded by the shell against real names. What is left to get
wrong is not a table of options or a translation of a glob syntax, because
neither exists here: the two external contracts are read by the two programs
that own them.

The cost is the point of the trade and worth naming: each distinct step is
executed once under the shims and each distinct pytest argv once under the real
pytest, so this module starts subprocesses where it used to split strings. It
pays for the steps that could reach the file under test, not for every step in
the repository that mentions pytest, and only on the CI leg that executes --
measured, the two together were +22.6 s on each of three matrix legs.

An argv pytest refuses and a step a run never reaches are reported as
measurements that could not be made, never as a file that does not run; a
candidate set where every answer is one of those is an unusable runner rather
than a bypass, and skips. A step the recording harness refuses to execute is
the other answer and fails, because it is a verdict about the step: a
maintainer who adds an ordinary program to a step used to turn this guard into
a silent skip on a green pull request.

Handing a recorded argv to a real program needs bounds of its own, and at first
it had none: the argv went to `python -m pytest` with no `env` and no bound on
what a path argument could name, so a workflow's own text decided what the
inner pytest deleted (`--basetemp` is removed recursively before it is
recreated), where it wrote (`--junitxml`), what configuration it read (`-c`,
`--rootdir`, `-o`) and what it imported (`-p`), while the session's own
`PYTEST_ADDOPTS` could decide the verdict. The inner run gets a built
environment now, with pytest's plugin autoloading off so that an installed
plugin cannot decide a verdict either; every path argument has to resolve
inside the stub tree, and an argv carrying one of those options is a
measurement this guard does not make.

None of that is a security boundary, and the recording harness this module
borrows is not one either. What the shims, the pruned `PATH` and these option
refusals do is keep a confused workflow from doing real work and leave what it
started readable; `PATH` governs a bare command name, and the shapes that walk
past it are listed in one place, in the docstring of
`tests/test_content_checks_workflow.py`. That is why the half of this module
that executes anything runs on CI, where the step's own code already runs, and
off CI only for whoever sets `CONTENT_GUARD_EXECUTE`.

Where the stubs stop is stated too: they share the path and nothing else,
holding one test called `test_executed` and no marks, so an argv that selects
with `-k` or `-m` asks about the real file's names and markers and is
unmeasurable here. A path reaches pytest as itself; anything inside the file
does not.
"""

from collections import namedtuple
from fnmatch import fnmatch
from functools import lru_cache
from importlib.metadata import distributions
from pathlib import Path
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import warnings

import pytest
import yaml

from tests.run_shards import listed_files
from tests.test_content_checks_workflow import (  # the #632 harness, not a second one
    EXECUTES_STEPS,
    could_run_pytest,
    effective_shell,
    pytest_arguments,
    recorded_argv,
    recorded_step,
    refused_invocations,
    run_default,
    selects_the_file,
    skip_reasons,
    step_environment,
    tracked_names,
    workflow_paths,
    write_tree,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = workflow_paths(ROOT / ".github/workflows")
INSTALLERS = sorted((ROOT / "scripts").glob("install_*.py"))
INSTALLER_TESTS = sorted((ROOT / "tests").glob("test_install_*.py"))
NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
# What makes a `paths:` entry a pattern rather than a literal spelling. Not a
# translation of GitHub's glob syntax -- this module interprets none -- only the
# question of whether there is any syntax in the entry to interpret, which is
# what decides between reading an exclusion and reporting that it is unread.
# The set is GitHub's own and read from its filter pattern cheat sheet rather
# than recalled: `+` is there, "Matches one or more of the preceding character",
# and the sheet says the special characters hold "in path, branch, tag, and
# workflow name filters" -- so `!scripts/install_x.py+` cancels
# `scripts/install_x.py` at GitHub while this read it as a literal that cannot
# match and kept the credit (CodeRabbit on PR 662).
GLOB = re.compile(r"[*?+\[\]]")
# The files this module asks about. Every inner pytest run writes a recording
# test into all of them at once, so one run answers for all and the answers are
# cached by the argv alone.
RECORDED_FILES = frozenset(
    [f"tests/{Path(__file__).name}"] + [f"tests/{path.name}" for path in INSTALLER_TESTS])
RECORD = "executed-files"
RECORDING_TEST = (
    "# Written by tests/test_project_manifests.py. Records that pytest executed a\n"
    "# test in this file, which is the only question that module asks of pytest.\n"
    "def test_executed():\n"
    "    with open({log}, 'a', encoding='utf-8') as log:\n"
    "        log.write({name} + '\\n')\n"
)
# pytest's own exit codes that answer the question this module puts to it: tests
# ran and passed, tests ran and failed, or nothing was collected -- in each case
# the log says what executed. Anything else is a run that did not answer: a
# usage error (4 today), an interruption, an internal error, a signal. Reading
# the list of answers rather than asserting the number of one refusal is what
# keeps a pytest release from redefining this guard's verdict.
ANSWERING_EXIT_CODES = frozenset({0, 1, 5})
# Options whose value selects part of what a file holds, rather than naming the
# file. The stub shares only the path with the file it stands for -- one test
# called `test_executed`, no marks -- so pytest's answer about a selection is an
# answer about the stub, and it was measured wrong in both directions. Neither
# is read as a verdict now; both are the measurement this guard cannot make.
SELECTING_OPTIONS = frozenset({"-k", "-m"})
# Options that reach outside the tree the inner run is given, whatever its path
# arguments say, so an argv carrying one is not handed to pytest at all. Read in
# the pinned pytest's own source rather than recalled: a given `--basetemp` that
# exists is removed recursively before it is recreated
# (`_pytest/tmpdir.py`, `TempPathFactory.getbasetemp`), `--junitxml` writes its
# report wherever it is told, `-c` and `--rootdir` move the configuration a run
# reads, and `-o` sets any ini option, `addopts` included. The trigger is
# ordinary: a workflow step that records `--basetemp=<dir>`, or a `--junitxml`
# a maintainer types.
# `--override-ini` is `-o` spelt long -- `-o, --override-ini OVERRIDE_INI` in
# the installed pytest's own help, not recalled -- and was absent, so an argv
# carrying it went to the real inner pytest with `cache_dir` or `addopts` set
# from a workflow's text (Copilot on PR 662). Both spellings of one option
# belong to one refusal.
# `--pyargs` is here because it changes where a positional value is looked up:
# pytest searches `sys.path` for a module of that name and keeps the value as a
# path only where it finds none (`_pytest/main.py`,
# `resolve_collection_argument` with `search_pypath`). So `outside_the_stub_tree`
# reads a name such as `pytest` as an in-tree path, finds nothing to refuse, and
# the inner interpreter imports the installed package instead. The containment
# check is about paths, so an option that decides a value somewhere other than
# the tree bounds nothing.
UNBOUNDED_OPTIONS = frozenset({
    "--basetemp", "--junitxml", "--rootdir", "-c", "-o", "--override-ini",
    "--pyargs",
})
# The short ones among them, derived rather than listed again, so the two
# cannot fall out of step: what the scan below has to answer for is whichever
# of the options above is one letter long.
GLUED_SHORT_OPTIONS = frozenset(
    option for option in UNBOUNDED_OPTIONS if len(option) == 2)
# pytest's own short-option grammar: the options that take a value, and the
# ones that are flags. Read from the installed pytest's parser rather than
# recalled, and `test_the_short_option_grammar_is_the_installed_pytest_own`
# re-derives both and fails when a release changes either -- so the scan is
# pytest's grammar and not a guess about it.
VALUE_TAKING_SHORT_OPTIONS = frozenset({"-W", "-c", "-k", "-m", "-o", "-p", "-r"})
FLAG_SHORT_OPTIONS = frozenset({"-V", "-h", "-l", "-q", "-s", "-v", "-x"})

# What the candidate split cuts on, beside whitespace: the characters a shell
# uses to join commands and to redirect them. A redirection written without a
# space, `pytest tests/x.py>/dev/null`, is one whitespace token whose first
# half is the path, and dropping that token reported a wired workflow as having
# no runner at all (Copilot on PR 662). Cutting the separators finds the path
# without keeping every step that writes an `&&`, which a blanket "keep any
# token holding a metacharacter" rule would have done.
SHELL_SEPARATORS = re.compile(r"[\s;&|<>()]+")
# `-p` is the sixth and the one with a measurable exception. `-p NAME` imports a
# module as a plugin, which is arbitrary code; `-p no:NAME` only blocks one and
# imports nothing (`_pytest/config/__init__.py`, `consider_pluginarg`). The
# committed steps of this repository write `-p no:cacheprovider` and nothing
# else, and refusing that spelling would turn the guards over
# `tests/test_project_manifests.py`, `tests/test_install_review_config.py` and
# `tests/test_install_setup_options.py` into permanent skips -- which is the
# failure the paragraph above is about, bought to close a hole that spelling
# does not open.
BLOCKS_A_PLUGIN = "no:"
# What the inner pytest keeps of this process's environment, which on a POSIX
# host is nothing: `sys.executable` finds its own interpreter and site-packages
# without help, and `PYTEST_ADDOPTS` alone was enough to decide every verdict
# this module gives -- measured, `--collect-only` in it turned "this file runs"
# into "this file does not run". Windows needs these to start a process and to
# seed its random generator at all.
KEPT_FROM_THE_HOST = ("SystemRoot", "SYSTEMROOT", "COMSPEC", "PATHEXT")
PYTEST_TIMEOUT = 120
# The modes that make pytest parse a file and run none of its tests, each one
# measured on every run by the pytest that is installed rather than listed here
# from a reading of its help. Six were lost when the two parsers were deleted:
# `--setuponly`, `--setupplan`, `--funcargs`, `--fixtures-per-test`, `-h` and
# `-V`, four of them added deliberately for pytest's de-hyphenated aliases.
# `-k` and `-m` are not modes: they select, and `SELECTING_OPTIONS` has them.
NON_RUNNING_MODES = (
    "--collect-only", "--collectonly", "--co",
    "--setup-only", "--setuponly", "--setup-plan", "--setupplan",
    "--fixtures", "--funcargs", "--fixtures-per-test",
    "--markers", "--help", "-h", "--version", "-V",
)
# `files` is what really executed, `problem` why pytest could not be asked.
Executed = namedtuple("Executed", "files problem")
# `hosts` the workflows that really run the file; `problems` the steps and
# commands this guard could not measure, which is a third answer and not a no;
# `measured` how many of them pytest did answer, because a candidate set that
# answered nothing at all is an unusable runner rather than a bypass; and
# `refusals` the steps the recording harness will not execute, which is a
# verdict about the step and fails rather than skipping.
Invocation = namedtuple("Invocation", "hosts problems measured refusals")
SCRATCH = []


class UnmeasuredCandidate(UserWarning):
    """A candidate step or argv this guard could not measure, on a passing run.

    A problem that another workflow's positive answer made irrelevant to the
    assertion is still a workflow this guard cannot see into, and it was being
    discarded in silence: a workflow here committed an argv pytest refused on
    every run and nothing ever printed it. pytest collects these in its warnings
    summary, so the gap is visible without failing a repository that is wired
    correctly.
    """


def normalise(name: str) -> str:
    # PEP 503: the name pip resolves, so PyYAML and pyyaml are one dependency.
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_names(text: str) -> set[str]:
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        match = NAME.match(line)
        if match:
            names.add(normalise(match.group(1)))
    return names


def load(path: Path):
    # BaseLoader keeps GitHub's `on` key instead of turning it into the boolean True.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def trigger_filters(document) -> list[list[str]]:
    """Each event's `paths` list, in the order GitHub reads it.

    In order, and one list per event, because both decide the answer below: a
    `paths` list is read from the top and the last pattern that matches a file
    wins, and an event whose list covers the file starts a run whatever another
    event's list says.

    `paths` only: `paths-ignore` suppresses a run, so a workflow that ignores an
    installer's path would otherwise satisfy the assertion that names it.
    """
    triggers = document.get("on") or {}
    filters = []
    if isinstance(triggers, dict):
        for event in triggers.values():
            if isinstance(event, dict) and isinstance(event.get("paths"), list):
                filters.append([entry for entry in event["paths"]
                                if isinstance(entry, str)])
    return filters


def trigger_paths(document) -> set[str]:
    """Every `paths` entry of every event, with the order dropped."""
    return {entry for entries in trigger_filters(document) for entry in entries}


def starts_a_run(entries: list[str], path: str) -> bool | None:
    """Whether this event's own `paths` list really starts a run for `path`.

    Naming the path verbatim is still what counts, and the list is read in
    GitHub's order: the last entry that matches decides, so `["x.py", "!x.py"]`
    starts no run for `x.py` at all and the first occurrence was cover for
    nothing. Reading the list as a set is the one thing an ordered rule with a
    negation cannot be.

    Three answers, because two of them were one. An exclusion of a literal
    spelling is read where it stands: the path's own negation cancels it, and
    any other literal cannot match it and leaves the credit alone -- neither
    needs a glob syntax to settle. An exclusion holding a glob after a credited
    entry is `None`, this reader saying it cannot tell: `!scripts/**` really
    does cancel `scripts/install_x.py` at GitHub while `!docs/**` does not, and
    whether one matches is a question about GitHub's syntax that this module
    interprets nowhere. Reading every exclusion as a cancellation reported a
    correctly wired workflow as triggering nothing (Copilot on PR 662).

    The remedy for an unread list is the one a glob already gets: name the file
    again after the exclusion, where its order says what it means, and a later
    verbatim entry settles the list for this reader as well.
    """
    credited, unmeasured = False, False
    for entry in entries:
        if entry == path:
            credited, unmeasured = True, False
        elif entry == f"!{path}":
            credited, unmeasured = False, False
        elif entry.startswith("!") and GLOB.search(entry) and credited:
            unmeasured = True
    return None if unmeasured else credited


def every_pull_request_starts_it(document) -> bool:
    """Whether this workflow's `pull_request` trigger filters nothing at all.

    Such a run is cover for every path, with no list to read. A filter of any
    kind, `branches` and `types` as much as `paths`, leaves pull requests the
    workflow does not start for, and then only a `paths:` entry below is cover.
    """
    triggers = document.get("on") or {}
    if not isinstance(triggers, dict):
        return "pull_request" in ([triggers] if isinstance(triggers, str) else triggers)
    return "pull_request" in triggers and not triggers["pull_request"]


def triggered_by(path: str, documents: dict) -> list[str]:
    """The workflows a change to `path` starts: unfiltered, or by a verbatim entry.

    Verbatim, because the glob syntax of a `paths:` filter is GitHub's and a
    translation of it here has to agree with GitHub about every spelling: `**/`
    matching zero directories, `*` stopping at a slash, a character class, a
    negation. The translation that stood here got the first one wrong (#555),
    and the next review round would have found the one after it.

    So no entry is interpreted. A glob is not cover and a file covered only by
    one fails the assertions below, where the message says to name it beside the
    glob. An entry that begins with `!` is an exclusion, and `starts_a_run`
    reads it where it stands: a path credited to its own earlier entry while a
    later line cancelled it was cover for a run GitHub never starts.

    A list `starts_a_run` cannot read is not a trigger here and not evidence
    that nothing triggers either; `unmeasured_triggers` below is what names
    those, so an assertion that finds no trigger can say which lists it could
    not read instead of reporting that nothing names the file.
    """
    return [name for name, document in documents.items()
            if every_pull_request_starts_it(document)
            or any(starts_a_run(entries, path) is True
                   for entries in trigger_filters(document))]


def unmeasured_triggers(path: str, documents: dict) -> list[str]:
    """The workflows whose `paths:` list this reader cannot read for `path`.

    A list with a glob exclusion after the entry: neither cover nor proof that
    the path is excluded, because whether that glob matches is GitHub's answer
    to give. Reported rather than decided, and named in the failure.
    """
    return [name for name, document in documents.items()
            if any(starts_a_run(entries, path) is None
                   for entries in trigger_filters(document))]


def pytest_candidates(document) -> list[tuple]:
    """Every `(job name, job, step)` whose script mentions pytest or its launcher.

    A mention narrows which steps are worth executing and decides nothing: `echo
    pytest x.py` mentions it and runs nothing, and reading a mention as a run was
    the second gap of #555. The narrowing is the other module's
    `could_run_pytest`, which says why it drops nothing.
    """
    found = []
    for job_name, job in (document.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if (isinstance(step, dict) and isinstance(step.get("run"), str)
                    and could_run_pytest(step["run"])):
                found.append((job_name, job, step))
    return found


def mentions_the_file(script: str, path: str) -> bool:
    """True when some token of this script could reach this path.

    What it decides is which steps are worth executing, and nothing else: a
    step that cannot be read as naming the file cannot hand it to pytest under
    any of the eight bypasses #632 recorded, because all eight hide the command
    and none hides the path. So the reading is generous on purpose -- a glob, a
    directory, a `./` spelling, a quoted token and the bare basename all count,
    and so does a name inside a here-document, since catching that is what the
    recorder is for. A candidate wrongly dropped would be a bypass; a candidate
    wrongly kept is only a second of someone's time.

    A token holding a `$` keeps the candidate, and this reader does not try to
    say what it expands to. `pytest "$TARGET"` with `TARGET` in the step's
    `env` hands pytest the file, and no literal token here equals the path, so
    dropping the step reported that no workflow runs the file at all (Copilot
    on PR 662). A false negative is the one answer this module must not give,
    so the step is kept, executed, and what the recorder saw decides; on the
    leg that executes nothing it is reported unmeasured. Never dropped.

    Reading the value instead was tried and withdrawn. Putting the step's `env`
    in resolved `$NAME` and `${NAME}` and dropped the candidate when the value
    named another file -- which bought a smaller candidate set and three
    findings in one review round: an unquoted value holding two paths was
    checked as one path and dropped the step, the failure-context reader got no
    environment and missed a `|| true`, and the replay cannot reproduce an
    environment the real run had anyway. The rule this module keeps everywhere
    else applies here too: where the reading cannot be sure, it does not
    resolve, it keeps and measures.

    The cost that bought is measured and currently zero: no committed pytest
    line under `.github/workflows` holds a `$` at all, on this branch or on
    `origin/dev`, while `$` appears 74 times elsewhere in those files. A future
    step written as `pytest "$TARGET"` becomes a candidate and is executed or
    reported unmeasured, which is the generous direction.
    """
    name = Path(path).name
    for token in SHELL_SEPARATORS.split(script):
        token = token.strip("'\"")
        if not token:
            continue
        if "$" in token:
            return True               # a value only the step's own shell has
        cleaned = token[2:] if token.startswith("./") else token
        if cleaned in (path, name, ".", "./"):
            return True
        if any(character in cleaned for character in "*?[") and (
                fnmatch(path, cleaned) or fnmatch(name, cleaned)):
            return True
        directory = cleaned.rstrip("/")
        if directory and path.startswith(f"{directory}/"):
            return True
    return False


@lru_cache(maxsize=1)
def stub_tree() -> tuple:
    """A tree of this repository's tracked path names, kept for the session.

    Built once: the names are what a glob expands against and what pytest finds
    at the end of a path argument, and all of them are empty but the recording
    stubs written per run. The repository's own `pyproject.toml` is copied over
    the empty one, because its `[tool.pytest.ini_options]` decides what a run
    collects on the runner too. `tests/conftest.py` is deliberately left empty:
    importing the real one would run this repository's fixtures inside a
    measurement of someone else's command.
    """
    holder = tempfile.TemporaryDirectory(prefix="manifest-guard-")
    SCRATCH.append(holder)                 # removed when the interpreter exits
    tree = Path(holder.name)
    problem = write_tree(tree)
    if problem:
        return None, problem              # no work tree, so no tree of its names
    (tree / "pyproject.toml").write_text(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8"), encoding="utf-8")
    return tree, None


def short_option_in(token: str) -> tuple[str, str] | None:
    """The first value-taking short option this token carries, and what follows it.

    pytest's grammar in one place, for both readers below. The spellings
    arrived one review round at a time and each round taught the readers one
    more prefix comparison: the separate word `-k install`, the value glued to
    its option `-c/dev/null`, the `=` form `-k=install`, and then the cluster
    `-qk install`, which argparse reads as `-q -k install` -- measured on the
    installed pytest 9.1.1, where `-qk test_alpha` and `-q -k test_alpha`
    deselect the same test. A prefix comparison is not that grammar and could
    not answer the fourth spelling, so it is gone: a token of short options is
    read left to right, a flag is one option and the scan goes on, and the
    first option that takes a value ends it, because the rest of that token is
    its value and otherwise the next word is.

    Reading the grammar rather than the prefix is also what keeps
    `-pno:cacheprovider`, which every committed step writes, from being read as
    an `-o`: the scan stops at `-p`, whose value the rest is. A character the
    installed pytest knows as neither a flag nor a value-taking option ends the
    scan with no answer, because it cannot be told from a value.

    A long option, a path and a bare `-` carry none.
    """
    if not token.startswith("-") or token.startswith("--") or token == "-":
        return None
    for index, character in enumerate(token[1:], start=1):
        option = f"-{character}"
        if option in VALUE_TAKING_SHORT_OPTIONS:
            return option, token[index + 1:]
        if option not in FLAG_SHORT_OPTIONS:
            return None
    return None


def selects_a_subset(arguments) -> list[str]:
    """The selecting options in this argv, in every spelling pytest reads.

    `-k install`, `-kinstall`, `-k=install` and `-qk install` are one option to
    pytest, so they are one refusal here; `short_option_in` above is where that
    is decided. An argv that selects a subset is not handed to the replay at
    all: what the real file's names and markers would have matched is a
    question the stub cannot answer, and the generated case would pass whatever
    the real selection dropped (Copilot and CodeRabbit on PR 662).
    """
    found = set()
    for argument in arguments:
        read = short_option_in(argument)
        if read and read[0] in SELECTING_OPTIONS:
            found.add(read[0])
    return sorted(found)


def pytest_configuring_names(environment) -> list[str]:
    """The names in this step's environment that pytest itself reads.

    Read by prefix rather than by a list, because the question is whether the
    replay can stand in for the real run and any of them answers no. `inner_
    environment` is built rather than inherited, deliberately and for the same
    reasons the step executor builds its own, so a value the real pytest would
    have read is one this guard cannot reproduce: `PYTEST_ADDOPTS` alone can
    turn a run into a collection, and the recorded argv looks the same either
    way.

    No committed workflow sets one -- zero on this branch and on `origin/dev`,
    against 18 `env:` blocks in those same files -- so this refuses nothing
    that exists today.
    """
    return sorted(name for name in environment if name.startswith("PYTEST_"))


# Both assignment operators a shell has for a variable, not one of them:
# measured under bash, `PYTEST_ADDOPTS+=--collect-only` and its `export` form
# set the variable exactly as `=` does, and requiring the `=` to follow the
# name let the appending spelling past the refusal (CodeRabbit on PR 662).
PYTEST_ASSIGNMENT = re.compile(r"^(PYTEST_[A-Za-z0-9_]*)\+?=")


def pytest_configuring_assignments(script: str) -> list[str]:
    """The `PYTEST_*` names this script sets itself, which the `env:` mapping has not.

    The same refusal as `pytest_configuring_names`, by the other route pytest
    reads the setting from. `PYTEST_ADDOPTS=--collect-only pytest x.py`, its
    `env PYTEST_ADDOPTS=--collect-only pytest x.py` spelling and an `export`
    before the run all record a bare argv, because `pytest_arguments` steps
    over those prefixes on purpose; the replay then launches pytest without the
    setting and credits a step whose real run only collected (Copilot on PR
    662). Refusing one route and not the other is not a refusal.

    Read from the script's text, because that is where the assignment is
    written and no mapping holds it. Measured: no committed workflow writes
    one, on this branch or on `origin/dev`.
    """
    found = set()
    for token in SHELL_SEPARATORS.split(script):
        match = PYTEST_ASSIGNMENT.match(token.strip("'\""))
        if match:
            found.add(match.group(1))
    return sorted(found)


def unbounded_options(arguments) -> list[str]:
    """The options in this argv that let a run reach outside the tree it is given.

    A written option is matched whole, which answers the long spellings and the
    separate short word; every other spelling of a short one is
    `short_option_in`, so `-c/dev/null`, `-ocache_dir=/tmp` and a cluster are
    one reading and not three comparisons. A long option that merely begins
    with the same letters, such as `--pdb` or `--capture`, is not one of them.

    `-p` is the one whose value decides the answer -- `no:NAME` blocks a plugin
    and anything else imports a module -- so it is asked for that value, glued
    to it or in the next word.
    """
    found = []
    for index, argument in enumerate(arguments):
        option = argument.partition("=")[0]
        if option in UNBOUNDED_OPTIONS:
            found.append(option)
            continue
        read = short_option_in(argument)
        if read is None:
            continue
        short, glued = read
        if short == "-p":
            value = glued or (
                arguments[index + 1] if index + 1 < len(arguments) else "")
            if not value.startswith(BLOCKS_A_PLUGIN):
                found.append("-p")
        elif short in GLUED_SHORT_OPTIONS:
            found.append(short)
    return sorted(set(found))


def outside_the_stub_tree(arguments, tree, directory=None) -> list[str]:
    """Every argument of this argv that spells a path the stub tree does not hold.

    A path is what an inner run can reach, and the argv is a workflow's own
    text: an argument pytest collects is a path, the value of an option written
    with `=` can be one, and a node id's path is the part before `::`. The
    answer comes from the resolved path rather than from the spelling, so an
    absolute path, a `..` that climbs out and a symlink are one question; a
    value that is no path at all, such as the `short` of `--tb=short`, names
    something inside the tree and is left alone.

    A relative path is resolved from the directory the step ran in, which is
    where the shell resolved it, while staying inside the tree is still asked
    of the tree's own root: the step's directory moves where a path starts, not
    how far out of the tree it may reach.
    """
    root = tree.resolve()
    base = root if directory is None else (root / directory).resolve()
    found = []
    for argument in arguments:
        spelled = argument.partition("=")[2] if argument.startswith("-") else argument
        spelled = spelled.partition("::")[0]
        if not spelled:
            continue
        if not (base / spelled).resolve().is_relative_to(root):
            found.append(argument)
    return sorted(set(found))


def inner_environment(tree) -> dict:
    """The environment the inner pytest gets: built, not inherited.

    The step executor already builds one, for the same reason and against the
    same risk, and this one is built the same way: nothing of the session's own
    environment on a POSIX host, with the temporary directory inside the tree
    so that what the run writes for itself is written there too.

    `PYTEST_DISABLE_PLUGIN_AUTOLOAD` is here for measurement integrity rather
    than for safety. pytest registers every installed `pytest11` entry point
    unless this says otherwise, and measured in the interpreter this repository
    installs, the inner run was registering `pytest-asyncio` and `anyio`
    because they happen to be installed beside it. A plugin can change what a
    run collects, what it reports and what it exits, so the same workflow would
    get a different verdict on a runner with a different set installed. Nothing
    the guard itself needs comes from a plugin -- the stub holds one plain test
    and the argv is a workflow's own -- so nothing is named back in; anything
    that ever is belongs here explicitly, where a reader can see it.
    """
    temporary = tree / ".tmp"
    temporary.mkdir(exist_ok=True)
    environment = {
        "PATH": os.defpath,
        "HOME": str(tree),
        "TMPDIR": str(temporary),
        "TMP": str(temporary),
        "TEMP": str(temporary),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    environment.update({name: os.environ[name] for name in KEPT_FROM_THE_HOST
                        if name in os.environ})
    return environment


@lru_cache(maxsize=None)
def executed_files(arguments, stubs, directory=None) -> Executed:
    """Which of these files the real pytest executes a test in, given this argv.

    pytest is the one asked. Each file is written with a single test that records
    having run, the arguments go to `python -m pytest` unchanged, and what comes
    back is a fact about pytest 9.1.1 rather than a model of it: `--ignore` and
    `--deselect` exclude, `-k` and `-m` select, `--collect-only` and its
    relatives collect and execute nothing, and an option that consumes its value
    consumes it, with no table of such options anywhere here.

    What pytest is handed is bounded, because the argv is a workflow's own text
    and pytest is a real program: an argv carrying one of `UNBOUNDED_OPTIONS`
    or `-p` with a module to import is not run at all, every path it spells has
    to resolve inside the stub tree, and the environment is built rather than
    inherited. Each of those was a way for a recorded line to act on the
    machine running this suite while the guard reported a pass -- measured, an
    absolute `--junitxml` wrote its report outside the tree and the file still
    counted as run -- and each of them is now the third answer rather than a
    subprocess.

    What pytest is not asked is a selection. `-k` and `-m` choose by test name
    and by marker, which are properties of the real file's contents, and the
    stub holds one test called `test_executed` and no marks -- so the answer
    would be about the stub. It is reported as unmeasured instead, which is the
    stub-fidelity limit of this module stated in one place: a path reaches
    pytest as itself, and everything inside the file is a name this tree does
    not have.

    A run that did not answer is a measurement this guard could not make and is
    reported as that: an argument naming a path no checkout holds, an option
    from a plugin this interpreter lacks, or a node id whose class an empty stub
    does not hold, over which pytest refuses the whole command. Reading any of
    those as a file that did not run would turn "could not ask" into "no", which
    is the distinction #632 insisted on. Which exit codes answer is the list
    above, not the one number a usage error happens to carry in this release.

    `directory` is the step's `working-directory`, because a relative argument
    means what the shell made of it: a step running `pytest x.py` in `tests`
    records `x.py`, which from the tree's root is a path no checkout holds --
    pytest answered the usage error, this guard reported a measurement it could
    not make, and the workflow ran the file perfectly well. The replay stands
    where the step stood. A directory that is not one inside the tree is the
    third answer rather than a run from somewhere else; that is this reader's
    own bound and not a claim about where the step executor may be sent.
    """
    selecting = selects_a_subset(arguments)
    if selecting:
        return Executed(frozenset(), (
            "`" + " ".join(arguments) + "` selects a subset with "
            + ", ".join(f"`{option}`" for option in selecting)
            + ", which is a question about the real file's test names and markers; "
            "this guard's stub shares only its path, so what ran is unknown"))
    unbounded = unbounded_options(arguments)
    if unbounded:
        return Executed(frozenset(), (
            "`" + " ".join(arguments) + "` carries "
            + ", ".join(f"`{option}`" for option in unbounded)
            + ", which lets a run delete, write, configure or import outside the "
            "tree it is given, so this guard does not hand it to pytest"))
    tree, problem = stub_tree()
    if problem:
        return Executed(frozenset(), problem)
    working = tree if directory is None else tree / directory
    if not (working.resolve().is_relative_to(tree.resolve()) and working.is_dir()):
        return Executed(frozenset(), (
            f"`working-directory: {directory}` is not a directory inside the tree "
            "this guard gives pytest, so the recorded argv is not replayed"))
    outside = outside_the_stub_tree(arguments, tree, directory)
    if outside:
        return Executed(frozenset(), (
            "`" + " ".join(arguments) + "` names "
            + ", ".join(f"`{argument}`" for argument in outside)
            + ", which is not a path inside the tree this guard gives pytest, so "
            "it does not hand it to pytest"))
    log = tree / RECORD
    log.unlink(missing_ok=True)
    for name in stubs:
        stub = tree / name
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text(
            RECORDING_TEST.format(log=repr(str(log)), name=repr(name)), encoding="utf-8")
    try:
        finished = subprocess.run(
            [sys.executable, "-m", "pytest", *arguments],
            cwd=working, env=inner_environment(tree),
            capture_output=True, text=True, timeout=PYTEST_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # The bound raised out of this reader, which turned a contended runner
        # into a traceback from the guard rather than into the answer it
        # already has for a question pytest never answered.
        return Executed(frozenset(), (
            "pytest did not finish `" + " ".join(arguments) + "` in "
            f"{PYTEST_TIMEOUT}s, so what it would have run is unknown"))
    finally:
        for name in stubs:
            if name in tracked_names()[0]:
                (tree / name).write_text("", encoding="utf-8")
            else:
                (tree / name).unlink()
    executed = log.read_text(encoding="utf-8").split() if log.exists() else []
    if finished.returncode not in ANSWERING_EXIT_CODES and not executed:
        output = (finished.stdout + finished.stderr).strip().splitlines()
        return Executed(frozenset(), (
            "pytest refused `" + " ".join(arguments) + "` and exited "
            f"{finished.returncode}, so what it would have run is unknown: "
            + (output[-1] if output else "no output")))
    return Executed(frozenset(executed), None)


def could_select_the_file(path: str, test_file: str, literal: bool = False) -> bool:
    """`selects_the_file`, and a token whose value only the step's own shell has.

    The same answer `mentions_the_file` gives on the other side of the reading.
    A `$` token is kept there rather than resolved, so it has to be kept here
    too, or `pytest "$TARGET" || true` is refused by neither half: the selector
    does not match, nothing is refused, and the recorder then sees the expanded
    path and confirms the file ran (CodeRabbit on PR 662). What the shell hands
    pytest is not known here, so what it could select is not known either.

    A recorded argument is the opposite case and keeps the ordinary reading: the
    shell has already had that token, so a `$` left in it is a character of the
    path and not an expansion this reader is guessing at.
    """
    if not literal and "$" in path:
        return True
    return selects_the_file(path, test_file, literal)


def not_credited_here(script: str, path: str) -> list[str]:
    """This script's pytest runs of `path` that the shared rule will not credit.

    The rule is the other module's, read in one place for both guards: a run is
    credited only where it is a plain unconditional command whose failure the
    step cannot avoid. A backgrounded one hands its failure to a job the step no
    longer waits for; an element of a pipeline loses its exit status to whatever
    the shell keeps; and either side of a `||` or an `&&` list leaves the shell
    deciding both whether the command starts and whose failure the list
    reports. A content check in any of those positions cannot redden the step,
    whatever the recorder saw it start.

    The other module read the first two from the start and this consumer did
    not: `pytest x.py | cat` reached the recorder, the inner pytest confirmed
    the file ran, and the workflow was credited with a run whose failure nobody
    would ever see. The `||` was read by neither, because the split dropped it,
    so `pytest x.py || true` counted as a wired check in both. It is read from
    the script's text because the shell's plumbing is not in the argv the shim
    was handed.

    One such command is enough, even where the script also writes one whose
    failure the step does carry. This used to answer with an empty list there
    and leave the recorder deciding alone, which is a coincidence rather than a
    measurement: a `pytest x.py &` before an `exit 0` and a bare `pytest x.py`
    after it record the same line, so the recorded run was credited to the
    command that never ran. The reader is the other module's
    `refused_invocations`, where that is stated at length.

    An empty list still means the recorder decides alone, for the one case
    where it has to: no written command names the path at all, which is every
    one of the eight bypasses #632 recorded, where only executing the step
    finds the command.

    Which arguments count as being about the path is this guard's own answer
    and not the other module's: what it replays is handed to a real pytest,
    which collects a directory, and to a shell, which resolves a `$`.
    `could_select_the_file` is that reading, and without it `pytest tests ||
    true` and `pytest "$TARGET" || true` were refused by neither guard -- the
    filename matcher saw neither the directory nor the token, so this returned
    nothing, and the recorder then confirmed the file ran.
    """
    return refused_invocations(script, path, selects=could_select_the_file)


def invocation(path: str, documents: dict) -> Invocation:
    """The workflows that really hand `path` to pytest, and what went unmeasured.

    Two stages, each run by the program that owns the contract it reads: the step
    is executed under the recording shims, which is the only way a mention, a
    here-document, an `exit 0` or a stub the step writes itself can be told from
    an invocation; then each recorded argv is handed to the real pytest, which is
    the only thing that knows which of its arguments select a file. The reading
    left between them is which recorded program was started, by the same
    `pytest_arguments` the #632 guard uses on the same log lines, and what the
    step's own shell would do with its failure, which `not_credited_here`
    reads from the script because the argv does not carry it.
    """
    hosts, problems, refusals, measured = [], [], [], 0
    for name, document in documents.items():
        for job_name, job, step in pytest_candidates(document):
            # The narrowing: a step that names no spelling of this path is not
            # executed, which is where this module's cost used to come from. A
            # token holding a `$` keeps the step rather than dropping it, and
            # the reading asks nothing of the environment -- the same question
            # the failure-context reader below is asked, with the same answer.
            environment = step_environment(document, job, step)
            if not mentions_the_file(step["run"], path):
                continue
            skipped = skip_reasons(document, job_name, step)
            if skipped:
                problems.append(
                    f"{name} ({job_name}): a run may not reach this step -- "
                    + ", ".join(skipped))
                continue
            shell = effective_shell(document, job, step)[0]
            directory = run_default(document, job, step, "working-directory")[0]
            refused = not_credited_here(step["run"], path)
            if refused:
                # An answer, not a measurement nobody made: the step writes the
                # run in a position this reader will not credit, so it is no
                # cover whatever the recorder then sees.
                measured += 1
                problems.append(
                    f"{name} ({job_name}): " + ", ".join(refused)
                    + f", so a run of {path} there is no evidence that "
                    "anything checks it; write the run as a command of its "
                    "own, where the step fails with it")
                continue
            configured = sorted(set(pytest_configuring_names(environment))
                                | set(pytest_configuring_assignments(step["run"])))
            if configured:
                # A verdict about the step, not a runner that could not answer:
                # the replay builds its own environment and cannot be given the
                # step's, so a name pytest reads there changes the real run and
                # not the measured one. `PYTEST_ADDOPTS: --collect-only` records
                # the bare target argv and would be credited as a run of the
                # file that the workflow never performed (Copilot on PR 662).
                refusals.append(
                    f"{name} ({job_name}): the step sets "
                    + ", ".join(f"`{named}`" for named in configured)
                    + ", which pytest reads and this guard's replay cannot be "
                    "given, so what the real run did is not what would be "
                    "measured here")
                continue
            run = recorded_step(
                step["run"],
                shell,
                tuple(sorted(environment.items())),
                directory,
            )
            if run.problem:
                where = f"{name} ({job_name}): {run.problem}"
                (refusals if run.refused else problems).append(where)
                continue
            ran, answered, unmeasured = False, 0, []
            for command in run.commands:
                # The recorded line holds one shell-quoted word per argument, so
                # the argv pytest is handed below is the argv the step's own
                # program was handed -- not a space-joined line re-split here.
                argv = recorded_argv(command)
                arguments = None if argv is None else pytest_arguments(argv)
                if arguments is None:
                    continue               # pip, or an interpreter running something else
                answer = executed_files(
                    tuple(arguments), RECORDED_FILES | frozenset({path}), directory)
                if answer.problem:
                    unmeasured.append(f"{name} ({job_name}): {answer.problem}")
                    continue
                answered += 1
                if path in answer.files:
                    ran = True
                    break
            if ran:
                hosts.append(name)
                break
            # A step that was executed and recorded no pytest at all is a
            # measurement -- it ran nothing -- and so is one whose argv pytest
            # answered. A step whose every recorded argv pytest refused is not.
            if answered or not unmeasured:
                measured += 1
            problems.extend(unmeasured)
    return Invocation(hosts, problems, measured, refusals)


def require_a_host(path: str, run: Invocation) -> None:
    """Pass, skip or fail on what the candidate steps answered about this path.

    The same four answers the #632 harness makes: a step that was executed and
    whose argv pytest did answer, with the file not among what ran, is the
    failure this module exists for; a step the recording harness will not
    execute is a verdict about the step and fails too, because a workflow edit
    that reaches outside what the harness bounds has to break the build rather
    than quietly stop measuring; and a candidate set where every answer was a
    problem is a measurement that was not made, where an unusable runner -- no
    bash, a `noexec` temp filesystem, a shim the kernel refuses, a 120 s timeout
    on a contended runner, an argv pytest rejects or one this guard does not
    hand it -- must not read as a bypass.

    The refusal is read before the positive answer, because it is the one
    answer no other workflow can supply. It is a verdict about a step, not a
    measurement nobody made, so another workflow hosting the same file does not
    settle it: a `pytest <file>` candidate beside a `/usr/bin/pytest <file>` one
    filled `hosts`, the refusal was demoted to a warning on a green run, and the
    step that reaches outside what the harness bounds stopped breaking the build
    (Copilot on PR 662). Only a problem is the host's to answer instead, and
    only a problem is warned about -- which is also the order the harness's own
    `require_a_recorded_run` reads these in.
    """
    if run.refusals:
        pytest.fail(
            f"a step that names {path} is one this guard will not execute, so "
            "whether a run really hands the file to pytest was never measured: "
            + "; ".join(run.refusals))
    if run.hosts:
        if run.problems:
            warnings.warn(
                f"{len(run.problems)} candidate(s) for {path} could not be "
                "measured; another workflow answered instead: "
                + "; ".join(run.problems),
                UnmeasuredCandidate, stacklevel=2)
        return
    if run.problems and not run.measured:
        pytest.skip(
            f"this guard could not measure whether a workflow runs {path}: "
            + "; ".join(run.problems))
    pytest.fail(
        f"no workflow's run command handed {path} to pytest when executed. "
        + ("; ".join(run.problems) if run.problems else "No step names it at all."))


def invoked_by(path: str, documents: dict) -> list[str]:
    """The workflows whose own pytest invocations really run `path`."""
    return invocation(path, documents).hosts


def step(command):
    """A one-step workflow document that runs this script."""
    return {"jobs": {"tests": {"steps": [{"run": command}]}}}


DOCUMENTS = {path.name: load(path) for path in WORKFLOWS}
NAME_IT = ("a `paths:` glob is not cover: the entry has to name the file, "
           "beside the glob if the glob is wanted too")


def test_the_manifests_and_workflows_are_found():
    assert DOCUMENTS and INSTALLERS and INSTALLER_TESTS


def test_every_core_dependency_is_installable_from_requirements():
    """A core dependency missing here is missing from every installation's venv."""
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core = {normalise(NAME.match(entry).group(1))
            for entry in declared["project"]["dependencies"]}
    installed = requirement_names((ROOT / "requirements.txt").read_text(encoding="utf-8"))
    missing = sorted(core - installed)
    assert not missing, (
        "pyproject.toml lists these as runtime dependencies while requirements.txt, "
        f"the only manifest an installation installs, omits them: {missing}")
    # The reverse is deliberate: requirements.txt also carries pytest and
    # pytest-asyncio, which the package declares under its extras instead.


def require_a_trigger(path: str, documents: dict | None = None) -> None:
    """Fail unless a change to this path starts one of these workflows.

    A list this reader could not read is named in the failure rather than read
    as a no: it is not cover, and it is not evidence that nothing names the
    file either, so the message says which lists to go and look at. The
    documents are an argument for the same reason every other reader here takes
    them, so a constructed list can be asked what a committed one is asked.
    """
    documents = DOCUMENTS if documents is None else documents
    if triggered_by(path, documents):
        return
    unread = unmeasured_triggers(path, documents)
    pytest.fail(
        f"no workflow here starts for every pull request, and no `paths:` names "
        f"{path}; {NAME_IT}"
        + (f". These lists hold an exclusion this guard does not read, so they "
           f"are neither cover nor proof that nothing names it: {unread}"
           if unread else ""))


def workflows_naming(*paths: str) -> dict:
    """The workflows with a pytest step that could reach one of these files.

    Reading narrows here and proves nothing: whether the step runs the file is
    what `test_every_installer_test_is_run_by_a_workflow` executes it for. The
    narrowing keeps a workflow that every pull request starts but that tests
    something else, such as the vulnerability scan, from passing for cover.
    """
    return {name: document for name, document in DOCUMENTS.items()
            if any(mentions_the_file(step["run"], path)
                   for _, _, step in pytest_candidates(document) for path in paths)}


def test_this_guard_is_itself_a_workflow_trigger():
    """A change to it has to start something; reading that needs no execution."""
    wanted = f"tests/{Path(__file__).name}"
    require_a_trigger(wanted, workflows_naming(wanted))


@EXECUTES_STEPS
def test_this_guard_is_itself_run_by_the_workflow_its_change_triggers():
    """A guard no workflow runs is a guard that holds only on the author's machine.

    One workflow has to do both. Asserted separately, a `paths:` entry in one
    workflow and a pytest command in another satisfied the pair while no run
    ever both started on a change to this file and executed it (#555, item 5),
    so what is asserted is the intersection.
    """
    wanted = f"tests/{Path(__file__).name}"
    run = invocation(wanted, DOCUMENTS)
    require_a_host(wanted, run)
    both = sorted(set(triggered_by(wanted, DOCUMENTS)) & set(run.hosts))
    assert both, (
        f"the workflows a change to {wanted} starts and the workflows that run it "
        f"are disjoint: triggered by {sorted(triggered_by(wanted, DOCUMENTS))}, run "
        f"by {sorted(run.hosts)}, so no single run both starts on a change to it "
        "and executes it")


@pytest.mark.parametrize("installer", INSTALLERS, ids=lambda path: path.name)
def test_every_installer_script_is_a_workflow_trigger(installer):
    """An installer whose change starts none of these can change without its tests running."""
    tests = workflows_naming(*(f"tests/{test.name}" for test in INSTALLER_TESTS))
    require_a_trigger(f"scripts/{installer.name}", tests)


@pytest.mark.parametrize("test", INSTALLER_TESTS, ids=lambda path: path.name)
@EXECUTES_STEPS
def test_every_installer_test_is_run_by_a_workflow(test):
    """A test file no workflow invokes proves nothing about the installer it covers."""
    wanted = f"tests/{test.name}"
    require_a_host(wanted, invocation(wanted, DOCUMENTS))


def test_an_ignored_path_is_not_a_trigger():
    """`paths-ignore` suppresses a run, so naming an installer there is not cover."""
    ignoring = {"on": {"pull_request": {"paths-ignore": ["scripts/install_x.py"]}}}
    triggering = {"on": {"pull_request": {"paths": ["scripts/install_x.py"]}}}
    assert trigger_paths(ignoring) == set()
    assert trigger_paths(triggering) == {"scripts/install_x.py"}


def test_the_suite_leaves_none_of_these_files_out_on_windows():
    """What a launcher's step leaves out is in its environment, where no replay sees it.

    The Full suite's Windows job runs `tests/` without the files that this list
    names, whose failures are only a warning there. The recorded argv is the same
    on every system, so a file of this module on that list would still be
    credited while nothing on Windows could fail on it.
    """
    left_out = set(listed_files("tests/windows_known_failures.txt"))
    assert left_out.isdisjoint(RECORDED_FILES), sorted(left_out & RECORDED_FILES)


def test_only_a_pull_request_trigger_without_a_filter_covers_every_path():
    """The Full suite names no path, and that is cover only while it filters nothing."""
    wanted = "scripts/install_x.py"
    for triggers in ("pull_request", ["push", "pull_request"], {"pull_request": ""},
                     {"pull_request": {}, "push": {"branches": ["dev"]}}):
        assert triggered_by(wanted, {"w.yml": {"on": triggers}}) == ["w.yml"], triggers
    for triggers in ("push", ["push"], {"push": ""}, {"workflow_dispatch": ""},
                     {"pull_request": {"branches": ["dev", "main"]}},
                     {"pull_request": {"types": ["closed"]}},
                     {"pull_request": {"paths": ["src/**"]}},
                     {"pull_request": {"paths-ignore": ["docs/**"]}}):
        assert triggered_by(wanted, {"w.yml": {"on": triggers}}) == [], triggers


@EXECUTES_STEPS
def test_a_path_entry_is_not_a_run_command():
    """A test named under `paths:` is one that starts the job, not one it runs."""
    wanted = "tests/test_install_setup_options.py"
    neighbour = "tests/test_installer_profiles.py"
    documents = {
        "listed-only.yml": {
            "on": {"pull_request": {"paths": [wanted]}},
            "jobs": {"tests": {"steps": [{"run": f"pytest {neighbour}"}]}}},
        "invoking.yml": {
            "jobs": {"tests": {"steps": [{"uses": "actions/checkout@v7"},
                                         {"run": f"pytest {wanted} -q"}]}}}}
    assert invoked_by(wanted, documents) == ["invoking.yml"]
    assert triggered_by(wanted, documents) == ["listed-only.yml"]


MATCHING_GLOBS = (
    "scripts/install_*.py",
    "scripts/*",
    "scripts/**",
    "**/install_x.py",
)


def test_a_glob_under_paths_is_not_cover_for_a_file_it_matches():
    """#555, first gap: no `paths:` glob is interpreted, so none can be misread.

    The four entries below all cover `scripts/install_x.py` as GitHub reads
    them, and a translation of that syntax had to agree with GitHub about each.
    The literal rule gives them one answer instead -- a glob is not cover, name
    the file -- and the answer no longer depends on the spelling, which is what
    the gap was: `**/` matches zero directories at GitHub and the translation
    kept its slash mandatory, so a root-level file was rejected while
    `scripts/install_*.py` was accepted.
    """
    for entry in MATCHING_GLOBS:
        documents = {"w.yml": {"on": {"push": {"paths": [entry]}}}}
        assert triggered_by("scripts/install_x.py", documents) == [], entry
    # The bullet's own case, whose answer the literal rule does not change: it
    # is no longer an answer about `**/` at all.
    documents = {"w.yml": {"on": {"push": {"paths": ["**/install_x.py"]}}}}
    assert triggered_by("install_x.py", documents) == []
    # Named verbatim, it is cover, or the rule above would hold vacuously.
    documents = {"w.yml": {"on": {"push": {"paths": ["scripts/install_x.py"]}}}}
    assert triggered_by("scripts/install_x.py", documents) == ["w.yml"]
    assert "glob_regex" not in globals(), "a glob translation is back in this module"


def test_an_exclusion_after_the_entry_cancels_it():
    """A `paths:` list is read in order, and this read it as a set.

    GitHub takes the last pattern that matches a file, so `["x.py", "!x.py"]`
    starts no run for `x.py`: the entry is there and covers nothing. Crediting
    the first occurrence made the exclusion invisible, which is the one
    direction that matters -- an installer whose tests nothing runs, reported as
    triggered.

    An exclusion holding a glob is a third answer, and used to be this one:
    whether `!scripts/**` cancels the path is a question about GitHub's glob
    syntax, which is interpreted nowhere here, and `!docs/**` after the same
    entry cancels nothing at all -- so reading either as a cancellation
    reported a workflow that really does trigger as triggering nothing. Those
    lists are unread now, which is neither cover nor a no. An exclusion of some
    other *literal* spelling needs no syntax to settle and leaves the credit
    where it is.

    The remedy for an unread list is the one a glob already gets, name the file
    after the exclusion, and the case below is that remedy working.
    """
    wanted = "scripts/install_x.py"
    # The path's own negation, which cancels it at GitHub and here.
    documents = {"w.yml": {"on": {"push": {"paths": [wanted, f"!{wanted}"]}}}}
    assert starts_a_run([wanted, f"!{wanted}"], wanted) is False
    assert triggered_by(wanted, documents) == []
    assert unmeasured_triggers(wanted, documents) == []
    # A glob exclusion after the entry: unread, and named as unread.
    for entries in ([wanted, "!scripts/**"], [wanted, "!**"], [wanted, "!docs/**"]):
        documents = {"w.yml": {"on": {"push": {"paths": entries}}}}
        assert starts_a_run(entries, wanted) is None, entries
        assert triggered_by(wanted, documents) == [], entries
        assert unmeasured_triggers(wanted, documents) == ["w.yml"], entries
        with pytest.raises(pytest.fail.Exception, match="does not read"):
            require_a_trigger(wanted, documents)
    # A literal exclusion of some other path cannot match this one, so the
    # entry still covers it and nothing is unread.
    for entries in ([wanted, "!docs/index.md"], [wanted, "!scripts/other.py"]):
        documents = {"w.yml": {"on": {"push": {"paths": entries}}}}
        assert starts_a_run(entries, wanted) is True, entries
        assert triggered_by(wanted, documents) == ["w.yml"], entries
    # Order is what decides it, in both directions: named after the exclusion
    # the entry is cover again, and that is what a maintainer is told to write.
    for entries in ([f"!{wanted}", wanted], ["!scripts/**", wanted]):
        documents = {"w.yml": {"on": {"push": {"paths": entries}}}}
        assert triggered_by(wanted, documents) == ["w.yml"], entries
    # One event's list cancelling the path says nothing about another's: a run
    # of the event that still covers it is a run.
    documents = {"w.yml": {"on": {
        "push": {"paths": [wanted, f"!{wanted}"]},
        "pull_request": {"paths": [wanted]}}}}
    assert triggered_by(wanted, documents) == ["w.yml"]


def test_every_operator_github_gives_a_meaning_is_syntax_this_reader_leaves_unread():
    """An exclusion's `+` was read as a literal, so a cancelled entry kept its credit.

    The operators belong to GitHub and the set is read from its filter pattern
    cheat sheet rather than recalled: `+` "Matches one or more of the preceding
    character", and the sheet says the special characters hold "in path, branch,
    tag, and workflow name filters". So `!scripts/install_x.py+` matches
    `scripts/install_x.py` there and cancels the entry above it, while this
    module recognised only `*?[]`, read the exclusion as a literal spelling that
    cannot match this path, and reported trigger coverage for a workflow that
    starts no run (CodeRabbit on PR 662).

    Unread rather than cancelled, because whether that pattern matches is still
    GitHub's answer to give -- the same third answer every other exclusion
    holding uninterpreted syntax gets, with the same remedy.
    """
    wanted = "scripts/install_x.py"
    entries = [wanted, f"!{wanted}+"]
    documents = {"w.yml": {"on": {"push": {"paths": entries}}}}
    assert starts_a_run(entries, wanted) is None, entries
    assert triggered_by(wanted, documents) == [], entries
    assert unmeasured_triggers(wanted, documents) == ["w.yml"], entries
    with pytest.raises(pytest.fail.Exception, match="does not read"):
        require_a_trigger(wanted, documents)
    # The remedy, and what says the operator is read rather than the list
    # refused: the file named after the exclusion is cover again.
    restored = [*entries, wanted]
    documents = {"w.yml": {"on": {"push": {"paths": restored}}}}
    assert starts_a_run(restored, wanted) is True, restored
    assert triggered_by(wanted, documents) == ["w.yml"], restored
    assert unmeasured_triggers(wanted, documents) == [], restored


@EXECUTES_STEPS
def test_a_mention_of_pytest_is_not_a_run_because_the_step_is_executed():
    """#555, second gap: only an invocation reaches the recorder, a word does not.

    `echo pytest <file>` names both and runs neither, and a reader that took any
    token called pytest for the command answered that the file ran. Executing
    the step answers it instead: `echo` is not the recording shim, so nothing is
    recorded, and the same holds for a command the shell never reaches.
    """
    wanted = "tests/test_install_setup_options.py"
    assert invoked_by(wanted, {"w.yml": step(f"echo pytest {wanted}")}) == []
    assert invoked_by(wanted, {"w.yml": step(f"exit 0\npytest {wanted}")}) == []
    assert invoked_by(wanted, {"w.yml": step(f"pytest {wanted}")}) == ["w.yml"]


@EXECUTES_STEPS
def test_an_option_s_value_is_not_read_as_a_test_path():
    """#555, third gap: pytest decides what its arguments select, not this file.

    `--ignore <file>` consumes the file as the option's value, and a reader that
    dropped the option but kept the value credited the file pytest was told to
    exclude. The arguments now go to the real pytest, so the only list of
    value-taking options involved is pytest's own.
    """
    wanted = "tests/test_install_setup_options.py"
    neighbour = "tests/test_installer_profiles.py"
    assert invoked_by(wanted, {"w.yml": step(f"pytest --ignore {wanted} {neighbour}")}) == []
    assert invoked_by(wanted, {"w.yml": step(f"pytest -p no:cacheprovider {wanted}")}) == ["w.yml"]


@EXECUTES_STEPS
def test_a_real_invocation_counts_however_it_is_spelt():
    """The guard has to pass the commands this repository really writes.

    A guard of this kind fails by blocking correct work as readily as by missing
    a bypass, so each form below is one a workflow here commits or `tests/README.md`
    prescribes, and each is executed rather than recognised: the shell expands the
    glob against real names, the launcher's arguments are the ones its pytest
    processes get, `python -B -m pytest` reaches pytest through the interpreter,
    a leading assignment is the documented form, and a `;` ends the command
    before it without touching the one after it.

    The `&&` spelling of that last case was asserted to count and does not any
    more: the conservative rule refuses either side of an `&&` list, so a
    step that writes `make deps && pytest x` is named and told to write the run
    as a command of its own. That is the cost of the rule, and the control for
    it is that no committed workflow here writes one.

    `pytest -k install <file>` used to be here, asserted to count. It is neither
    refused nor counted now: the stub cannot answer a selection, so the case
    moved to `test_an_argv_that_selects_a_subset_is_a_measurement_this_guard_cannot_make`
    below, where it is unmeasured rather than decided.
    """
    wanted = "tests/test_install_setup_options.py"
    for command in (
        "pytest tests/test_install_*.py",
        "python -B tests/run_shards.py tests/ -q -p no:cacheprovider -rfEs",
        f"python -B -m pytest {wanted} -q -p no:cacheprovider",
        f"LANGFUSE_TRACING_ENABLED=false pytest {wanted}",
        f"ls tests > /dev/null; pytest {wanted}",
    ):
        assert invoked_by(wanted, {"w.yml": step(command)}) == ["w.yml"], command


@EXECUTES_STEPS
def test_a_command_that_only_collects_is_not_a_run():
    """Collection is not execution, and pytest is what says which is which.

    The set of modes that collect or describe instead of running used to live
    here, measured once against pytest 9.1.1 and then fixed in the file while
    pytest went on evolving. Each mode below is measured on every run now, by the
    pytest that is installed, so a spelling it drops or adds shows up as this
    test rather than as a guard that quietly believes a file ran.
    """
    wanted = "tests/test_install_setup_options.py"
    for mode in NON_RUNNING_MODES:
        assert invoked_by(wanted, {"w.yml": step(f"pytest {mode} {wanted}")}) == [], mode
    # An option that shows more while still running is a run, and so is the file
    # beside a whole-file `--deselect` of another one.
    assert invoked_by(wanted, {"w.yml": step(f"pytest --setup-show {wanted}")}) == ["w.yml"]
    assert invoked_by(wanted, {"w.yml": step(f"pytest --deselect {wanted} {wanted}")}) == []


@EXECUTES_STEPS
def test_a_measurement_this_guard_cannot_make_is_not_a_no():
    """A step that was never executed, and an argv pytest refused, say so.

    Both are the distinction #632 insisted on: "could not ask" and "ran
    nothing" must not be allowed to look alike, because the first one silently
    passing as the second is how a guard stops guarding. They are not the same
    answer as each other either. An absolute interpreter path is a step the
    recording harness refuses, which is a verdict about the step and fails; an
    option no installed plugin provides is pytest refusing the command, which
    nobody can do anything about from here and reads as unmeasured.
    """
    wanted = "tests/test_install_setup_options.py"
    absolute = invocation(wanted, {"w.yml": step(f"/usr/bin/pytest {wanted}")})
    assert absolute.hosts == []
    assert absolute.problems == []
    assert absolute.refusals and "was not executed" in absolute.refusals[0]
    refused = invocation(wanted, {"w.yml": step(f"pytest --no-such-option {wanted}")})
    assert refused.hosts == []
    assert refused.refusals == []
    assert refused.problems and "pytest refused" in refused.problems[0]


@EXECUTES_STEPS
def test_a_candidate_set_whose_every_answer_is_a_problem_is_unmeasured():
    """An unusable runner reads as unmeasured rather than as a bypass.

    Both documents below are candidates that name the file and neither can be
    measured: the first hands pytest an option no installed plugin provides, so
    pytest refuses the whole command, and the second carries `--junitxml`, which
    writes wherever it is told and is therefore an argv this guard does not hand
    to pytest at all. The guard used to fail on exactly this, which is what a
    runner without bash, with a `noexec` temp filesystem or with a contended
    120 s timeout looks like.
    """
    wanted = "tests/test_install_setup_options.py"
    run = invocation(wanted, {
        "refused.yml": step(f"pytest --no-such-option {wanted}"),
        "unbounded.yml": step(f"pytest --junitxml=report.xml {wanted}"),
    })
    assert run.hosts == []
    assert run.measured == 0, "neither of these could be measured"
    assert len(run.problems) == 2, run.problems
    with pytest.raises(pytest.skip.Exception, match="could not measure"):
        require_a_host(wanted, run)
    # And the bypass it must still catch: a step that really was executed and
    # really ran nothing fails, because that measurement was made.
    ran_nothing = invocation(wanted, {"w.yml": step(f"echo pytest {wanted}")})
    assert ran_nothing.measured >= 1 and ran_nothing.hosts == []
    with pytest.raises(pytest.fail.Exception, match="handed"):
        require_a_host(wanted, ran_nothing)


@EXECUTES_STEPS
def test_a_run_the_shared_rule_will_not_credit_is_not_a_host():
    """A pipe and the background were evidence here and refused in the other module.

    `pytest x.py | cat` really runs pytest, so the recorder sees it and the
    inner pytest reports the file as run -- and under `bash -e {0}`, which is
    the template a step with no `shell:` key gets, the left side of a pipe
    loses its exit status, so a failing check there cannot redden the step. A
    trailing `&` is the same answer: the step no longer waits for the job. Both
    were credited as a workflow that runs the file, which is a run nobody would
    ever see fail.

    `pytest x.py || true` was read by neither module, because the split dropped
    the `||` and left a command that looks bare: measured under `bash -e`, the
    alternative answers the left side's failure and the script carries on, so
    the check cannot fail the step either. The round after that found a `||`
    over a whole pipeline and both sides of both list operators, which is why
    the rule is now one refusal rather than a list of positions.

    The reading is the other module's and comes from the script's text, because
    what the shell did with the command is not in the argv the shim recorded.
    """
    wanted = "tests/test_install_setup_options.py"
    for command in (f"pytest {wanted} | cat", f"pytest {wanted} &",
                    f"pytest {wanted} || true",
                    f"pytest {wanted} && echo done",
                    f"true || pytest {wanted}",
                    # The `||` applies to the pipeline, not to `cat`, so the
                    # pytest command is refused under either shell template.
                    f"pytest {wanted} | cat || true",
                    # The selector a real pytest accepts and a filename matcher
                    # does not: the replay reports the file as run, and the
                    # step hands the failure to `true`, so this was refused by
                    # neither guard.
                    "pytest tests || true",
                    "pytest . || true",
                    # And the mixed script, where this used to leave the
                    # recorder deciding alone: the foreground line is never
                    # reached and the log holds the backgrounded one.
                    f"pytest {wanted} &\nexit 0\npytest {wanted}"):
        run = invocation(wanted, {"w.yml": step(command)})
        assert run.hosts == [], command
        assert run.measured == 1, (command, run.problems)
        assert any("no evidence that anything checks it" in problem
                   for problem in run.problems), (command, run.problems)
        with pytest.raises(pytest.fail.Exception, match="handed"):
            require_a_host(wanted, run)
    # `shell: bash` is expanded with `-eo pipefail`, so the pipeline really does
    # carry the failure there -- and buys no credit any more, because the
    # operator that decides the step's status can sit after the pipeline, where
    # no reading of the shell's options finds it.
    with_pipefail = {"jobs": {"tests": {"steps": [
        {"run": f"pytest {wanted} | cat", "shell": "bash"}]}}}
    assert invocation(wanted, {"w.yml": with_pipefail}).hosts == []
    # And the control, or the cases above pass by refusing everything: a
    # command of its own is a host, including one the text cannot see at all,
    # where the recorder is the only answer.
    assert invoked_by(wanted, {"w.yml": step(f"pytest {wanted}; echo done")}) == [
        "w.yml"]
    hidden = f'eval "pytest {wanted}"'
    assert not_credited_here(hidden, wanted) == [], (
        "a command this reader cannot see must leave the recorder deciding")
    # A directory selector is a selector here and not in the other module,
    # which is the one reading the two guards do not share.
    assert not_credited_here("pytest tests || true", wanted) == [
        "`pytest tests` is one side of a `||` list, so whether it starts and "
        "whose failure the step reports are the shell's"]
    assert refused_invocations("pytest tests || true", wanted) == [], (
        "the filename reading is what this module credits, and a bare "
        "directory is not a name for the file")
    # And a directory that does not hold the file is not a selector for it.
    assert not_credited_here("pytest scripts || true", wanted) == []


@EXECUTES_STEPS
def test_a_candidate_step_a_run_never_reaches_is_not_a_host():
    """The same condition on this half, which answered with the workflow's name.

    `pytest_candidates` reads no `if:`, so a lone `if: ${{ false }}` step was
    executed and credited; the reader the other module has always used for the
    calendar case now runs over these candidates too.
    """
    wanted = "tests/test_install_setup_options.py"
    gated = {"jobs": {"tests": {"steps": [
        {"run": f"pytest {wanted}", "if": "${{ false }}"}]}}}
    run = invocation(wanted, {"gated.yml": gated})
    assert run.hosts == []
    assert run.measured == 0
    assert any("may not reach this step" in problem for problem in run.problems), (
        run.problems)
    assert invoked_by(wanted, {"open.yml": step(f"pytest {wanted}")}) == ["open.yml"]


@EXECUTES_STEPS
def test_an_argv_that_selects_a_subset_is_a_measurement_this_guard_cannot_make():
    """`-k` and `-m` ask about the real file's test names and markers.

    The stub shares only the path with the file it stands for: it holds one test
    called `test_executed` and no marks. So a selection answers about the stub,
    and it was measured answering wrongly in both directions -- a module-level
    `slow` mark on `tests/test_install_review_config.py` makes the committed
    command really collect 86 tests and run none under this repository's
    `addopts`, while the unmarked stub ran and the guard passed; and `-k
    detection` on that command really runs 4 tests while the guard reported the
    file as not run. Both are now the third answer, which is the one this module
    already has for a question it cannot put to pytest.
    """
    wanted = "tests/test_install_setup_options.py"
    for command in (
        f"pytest -k install {wanted}",
        f"pytest -m 'not slow' {wanted}",
        f"pytest {wanted} -k detection",
        f"pytest {wanted} -m slow -q",
    ):
        run = invocation(wanted, {"w.yml": step(command)})
        assert run.hosts == [], command
        assert run.measured == 0, command
        assert any("selects a subset" in problem for problem in run.problems), (
            command, run.problems)
    # The same command without the selector is measured, or the cases above say
    # nothing about selection.
    assert invoked_by(wanted, {"w.yml": step(f"pytest {wanted}")}) == ["w.yml"]


@EXECUTES_STEPS
def test_the_inner_pytest_does_not_inherit_this_session_s_environment(monkeypatch):
    """The environment alone can decide what the inner run collects.

    The recorded argv went to `python -m pytest` with no `env` argument, so the
    inner run inherited whatever started the suite. `PYTEST_ADDOPTS` is enough
    on its own: measured at the head of this branch, `--collect-only` in it
    turned every answer from "this file runs" into "this file does not run",
    which is the verdict this module exists to give and the one direction that
    reads as a bypass. The inner pytest gets a built environment now, the way
    the step executor already builds one.
    """
    wanted = f"tests/{Path(__file__).name}"
    stubs = RECORDED_FILES | frozenset({wanted})
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    answer = executed_files((wanted, "-q", "--tb=line"), stubs)
    assert answer.problem is None, answer.problem
    assert wanted in answer.files, (
        "the session's own PYTEST_ADDOPTS decided what the inner pytest ran: "
        f"{sorted(answer.files)}")


@EXECUTES_STEPS
def test_the_inner_pytest_loads_no_plugin_this_interpreter_happens_to_have():
    """The verdict has to be the same in every environment that runs this guard.

    pytest loads every installed `pytest11` entry point unless it is told not
    to, and the built environment did not tell it: measured in this
    interpreter, the inner run registered `pytest-asyncio` and `anyio` because
    they are installed beside it, and either of them can change what a run
    collects, what it reports and what it exits. A runner that installs a
    different set would then give this guard a different answer about the same
    workflow, which is a measurement nobody can reproduce. So autoloading is
    off and whatever the guard needs is named explicitly -- nothing today: the
    stub holds one plain test and the inner argv is a workflow's own.

    `--version --version` is how this is asked, because it prints the plugins a
    run really registered rather than the ones a reader of the environment
    expects.
    """
    installed = sorted({
        distribution.metadata["Name"]
        for distribution in distributions()
        for entry in distribution.entry_points if entry.group == "pytest11"
    })
    if not installed:
        pytest.skip("this interpreter has no pytest plugin installed to exclude")
    tree, problem = stub_tree()
    if problem:
        pytest.skip(problem)
    finished = subprocess.run(
        [sys.executable, "-m", "pytest", "--version", "--version"],
        cwd=tree, env=inner_environment(tree),
        capture_output=True, text=True, timeout=PYTEST_TIMEOUT,
    )
    printed = finished.stdout + finished.stderr
    joined = [name for name in installed if name in printed]
    assert joined == [], (
        f"the inner pytest registered {joined}, which this interpreter happens "
        "to have installed, so an installed plugin can decide this guard's "
        f"verdict: {printed.strip()}")
    assert inner_environment(tree).get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") == "1", (
        "the run above loaded no plugin for some other reason than being told "
        "not to, so this case would survive the variable being dropped")


@EXECUTES_STEPS
def test_an_argv_that_reaches_outside_the_stub_tree_is_never_handed_to_pytest(tmp_path):
    """A recorded argv is a workflow's text, and it went to a real program unfiltered.

    The only refusal was a `-k` or `-m` selection; everything else ran, with no
    bound on what a path argument could name. pytest removes a given
    `--basetemp` recursively before recreating it, writes `--junitxml` wherever
    it is told, reads its configuration from `-c` and `--rootdir`, sets any ini
    option from `-o` or its long spelling `--override-ini`, and imports a
    module named by `-p`. Measured at the head of this branch: `--junitxml`
    wrote a report outside the stub tree and the guard reported the file as
    run, and `--override-ini` was handed over while `-o` was refused. Such an argv is a measurement this guard
    does not make, which is the answer it already has for a question it cannot
    put to pytest.
    """
    wanted = f"tests/{Path(__file__).name}"
    stubs = RECORDED_FILES | frozenset({wanted})
    report = tmp_path / "escaped-junit.xml"
    for arguments in (
        (f"--junitxml={report}", wanted),
        (f"--basetemp={tmp_path / 'basetemp'}", wanted),
        ("--rootdir=/", wanted),
        ("-c", "/dev/null", wanted),
        ("-o", "addopts=--collect-only", wanted),
        # `-o` spelt long, in both forms pytest takes it, because one spelling
        # of an option refused and the other handed over is no refusal.
        ("--override-ini=addopts=--collect-only", wanted),
        ("--override-ini", "cache_dir=/tmp/guard-cache", wanted),
        ("-p", "tests.ci_shard", wanted),
        ("-pno_such_plugin", wanted),
        ("--ignore=../..", wanted),
        ("/etc", wanted),
        (wanted, "../.."),
    ):
        answer = executed_files(arguments, stubs)
        assert answer.files == frozenset(), arguments
        assert answer.problem, arguments
    assert not report.exists(), f"the inner pytest wrote {report}, outside the stub tree"
    # The spelling every committed step writes stays measurable, or this refuses
    # the repository's own wiring: `-p no:NAME` blocks a plugin and imports nothing.
    measured = executed_files((wanted, "-q", "-p", "no:cacheprovider"), stubs)
    assert measured.problem is None, measured.problem
    assert wanted in measured.files, sorted(measured.files)


@EXECUTES_STEPS
def test_a_recorded_argument_is_replayed_from_the_working_directory_it_was_made_in():
    """A relative path means what the shell made of it, and this replayed it elsewhere.

    The step executor already runs a step in its `working-directory`, so a step
    running `pytest test_install_setup_options.py` in `tests` records exactly
    that argument. Handing it to pytest in the tree's root makes it a path no
    checkout holds: pytest answers with its usage error, this guard reports a
    measurement it could not make, and the workflow runs the file perfectly
    well. The replay stands where the step stood.
    """
    wanted = "tests/test_install_setup_options.py"
    document = {"jobs": {"tests": {"steps": [
        {"run": f"pytest {Path(wanted).name}", "working-directory": "tests"}]}}}
    run = invocation(wanted, {"w.yml": document})
    assert run.hosts == ["w.yml"], (run.hosts, run.problems, run.refusals)
    # The same argument without the directory is the path that is not there,
    # or the case above is not about the directory at all.
    bare = invocation(wanted, {"w.yml": step(f"pytest {Path(wanted).name}")})
    assert bare.hosts == [], bare.hosts
    # And the replay's own bound: a directory that is not one inside the tree is
    # the third answer rather than a run from somewhere else. This is the
    # reader's bound and says nothing about where the step executor may be sent.
    for elsewhere in ("../..", "no/such/directory"):
        answer = executed_files((Path(wanted).name,), RECORDED_FILES, elsewhere)
        assert answer.files == frozenset(), elsewhere
        assert answer.problem and "working-directory" in answer.problem, elsewhere


@EXECUTES_STEPS
def test_a_step_this_guard_will_not_execute_fails_instead_of_skipping():
    """The skip that a maintainer's ordinary edit used to buy.

    A program the recording harness does not cover stops the script with status
    127, which arrives here as a problem, and a candidate set of nothing but
    problems skips -- so adding `grep` to a step left the assertion silent and
    the pull request green. A step the harness refuses is a verdict about the
    step and fails now; a runner that could not answer still skips.
    """
    wanted = "tests/test_install_setup_options.py"
    run = invocation(wanted, {"w.yml": step(
        f"grep -q pytest {wanted}\npytest {wanted}\n")})
    assert run.hosts == [], run.hosts
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as outcome:
        require_a_host(wanted, run)
    assert isinstance(outcome.value, pytest.fail.Exception), (
        f"a step this guard will not execute has to fail rather than skip: "
        f"{outcome.value}")


@EXECUTES_STEPS
def test_a_step_that_names_another_file_is_never_executed():
    """The cost scaled with the repository instead of with the guard.

    Every step whose script merely mentions pytest was a candidate, anywhere
    under `.github/workflows`: 26 steps and 22 inner pytest runs to answer about
    one path, so each new pytest step anywhere added a bash run and up to one
    pytest run to all three legs for ever. A step that names some other file
    cannot hand this one to pytest under any of the eight bypasses -- all eight
    hide the command, not the path -- so it is not executed at all.

    The reading that narrows is deliberately generous, because a candidate
    wrongly dropped is a bypass: a glob, a directory, a `./` spelling and the
    bare basename all count, and the file named inside a here-document counts
    too, since that is one of the forms the recorder exists to catch.
    """
    wanted = "tests/test_install_setup_options.py"
    elsewhere = {"w.yml": step("/usr/bin/pytest tests/test_other_thing.py")}
    run = invocation(wanted, elsewhere)
    assert (run.hosts, run.problems, run.measured) == ([], [], 0), (
        "a step naming another file was executed anyway")
    naming = {"w.yml": step(f"/usr/bin/pytest {wanted}")}
    assert invocation(wanted, naming).refusals, (
        "the same step naming this file has to reach the harness, or the case "
        "above is about nothing")
    for command in (
        f"pytest {wanted}",
        "pytest tests/test_install_*.py",
        f"pytest ./{wanted}",
        "pytest tests/",
        f"cat <<'PLAN'\n{wanted}\nPLAN\npytest {wanted}",
        f'pytest "{wanted}"',
    ):
        assert mentions_the_file(command, wanted), command
    assert not mentions_the_file("pytest tests/test_flows.py", wanted)
    assert not mentions_the_file("pytest tests/test_install_x.py", wanted)


@EXECUTES_STEPS
def test_a_step_whose_env_configures_pytest_is_refused_not_credited():
    """The replay cannot be handed the environment the real run read (PR 662).

    `inner_environment` is built, not inherited, so a step setting
    `PYTEST_ADDOPTS: --collect-only` records the bare target argv and the
    replay then executes what the workflow only collected. Crediting that is a
    false credit of exactly the kind this module exists to catch, so the step
    is refused with the name that caused it.
    """
    wanted = "tests/test_install_setup_options.py"
    document = {"jobs": {"tests": {"steps": [
        {"run": f"pytest {wanted}", "env": {"PYTEST_ADDOPTS": "--collect-only"}}]}}}
    run = invocation(wanted, {"w.yml": document})
    assert run.hosts == [], run.hosts
    assert run.refusals and "PYTEST_ADDOPTS" in run.refusals[0], run.refusals
    with pytest.raises(pytest.fail.Exception, match="will not execute"):
        require_a_host(wanted, run)
    # The reader itself answers by prefix, and says nothing about a name pytest
    # does not read.
    assert pytest_configuring_names({"PYTEST_PLUGINS": "x", "HOME": "/tmp"}) == [
        "PYTEST_PLUGINS"]
    assert pytest_configuring_names({"PYTHONPATH": "src", "CI": "true"}) == []
    # Without such a name the same step is credited as before.
    plain = {"jobs": {"tests": {"steps": [{"run": f"pytest {wanted}"}]}}}
    assert invocation(wanted, {"w.yml": plain}).hosts == ["w.yml"]


def test_a_short_option_glued_to_its_value_is_refused_like_the_separate_word():
    """pytest reads `-c/dev/null`; a whole-token comparison did not (PR 662).

    `-c` points pytest at a configuration file and `-o` sets one of its values,
    which is why both are refused: either can send a run outside the tree this
    guard hands it. Written as separate words they were caught, and glued to
    their value they went through to the real inner pytest, which is the form
    pytest itself accepts.
    """
    for glued, option in (("-c/dev/null", "-c"), ("-ocache_dir=/tmp", "-o"),
                          ("-oaddopts=--collect-only", "-o")):
        assert unbounded_options([glued]) == [option], glued
    # The separate spellings still answer, and so do the long ones.
    assert unbounded_options(["-c", "/dev/null"]) == ["-c"]
    assert unbounded_options(["--override-ini=cache_dir=/tmp"]) == ["--override-ini"]
    # A long option beginning with the same letter is not one of them, and
    # neither is an ordinary path argument.
    for innocent in ("--capture=no", "--color=yes", "tests/test_flows.py", "-q"):
        assert unbounded_options([innocent]) == [], innocent
    # `-p no:cacheprovider`, which every committed step writes, is still fine
    # in both spellings.
    assert unbounded_options(["-p", "no:cacheprovider"]) == []
    assert unbounded_options(["-pno:cacheprovider"]) == []


@EXECUTES_STEPS
def test_a_positional_only_the_shell_knows_is_kept_and_measured():
    """The narrowing's false negative, answered by keeping rather than reading.

    `pytest "$TARGET"` with `TARGET` in the step's `env` hands pytest the file,
    and no literal token equals the path, so the step was dropped and the guard
    reported that no workflow runs the file (Copilot on PR 662). A false
    negative is the one answer this module must not give.

    Reading the value was the first answer and it was withdrawn: resolving
    `$NAME` cost three findings in one round, because an unquoted value holding
    two paths is not one path, because the failure-context reader got no
    environment, and because the replay cannot reproduce an environment the
    real run had. Keeping the candidate is the half that fixed the defect, and
    it needs none of that machinery.
    """
    wanted = "tests/test_install_setup_options.py"
    document = {"jobs": {"tests": {"steps": [
        {"run": 'pytest "$TARGET"', "env": {"TARGET": wanted}}]}}}
    run = invocation(wanted, {"w.yml": document})
    assert run.hosts == ["w.yml"], (run.hosts, run.problems, run.refusals)
    # Every shape a `$` can begin keeps the candidate, and the reader is not
    # asked which of them it could have resolved: a plain name, a modifier, a
    # `${{ }}` expression this module passes through as text, a command
    # substitution, and a name no `env` sets anywhere.
    for unreadable in ('pytest "$TARGET"', "pytest ${TARGET}",
                       'pytest "${TARGET:-/etc}"', 'pytest "${{ matrix.target }}"',
                       'pytest "$(cat plan.txt)"'):
        assert mentions_the_file(unreadable, wanted), unreadable
    # Keeping is still a narrowing: a literal naming another file is dropped,
    # which is what holds this module's cost down.
    assert not mentions_the_file("pytest tests/test_flows.py", wanted)
    assert mentions_the_file(f"pytest {wanted}", wanted)
    # Kept means executed, and then the recorder answers rather than this
    # reader. An unset positional expands to an empty argument, which really
    # does collect the tree the step stands in, so it is a run of the file; a
    # value that would land outside the tree is the other answer, reported with
    # its reason rather than dropped.
    assert invocation(wanted, {"w.yml": step('pytest "$TARGET"')}).hosts == ["w.yml"]
    outside = invocation(wanted, {"w.yml": step('pytest "${TARGET:-/etc}"')})
    assert outside.hosts == [], outside.hosts
    assert outside.problems and "not a path inside the tree" in outside.problems[0], (
        outside.problems)
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as outcome:
        require_a_host(wanted, outside)
    assert "No step names it at all" not in str(outcome.value), (
        "a candidate this reader cannot resolve was dropped instead of "
        f"reported: {outcome.value}")


@EXECUTES_STEPS
def test_a_target_with_attached_redirection_is_still_a_candidate():
    """A false negative the narrowing's own split made, found on the next head.

    `pytest tests/x.py>/dev/null` is one whitespace token, so no token equalled
    the path and the step was dropped: a correctly wired workflow reported as
    having no runner (Copilot on PR 662). The split cuts the shell's own
    separators now, which finds the path in the token the shell would have
    taken apart.
    """
    wanted = "tests/test_install_setup_options.py"
    for attached in (f"pytest {wanted}>/dev/null",
                     f"pytest {wanted}>out.txt 2>&1",
                     f"(pytest {wanted})",
                     f"pytest {wanted}|tee out.txt"):
        assert mentions_the_file(attached, wanted), attached
    # The redirected run is a run, and the recorder says so.
    assert invocation(
        wanted, {"w.yml": step(f"pytest {wanted}>/dev/null")}).hosts == ["w.yml"]
    # Cutting separators is not keeping every step that writes one: a script
    # whose operators join other commands is still dropped, which is where this
    # module's cost is held down.
    assert not mentions_the_file("make lint && make test", wanted)
    assert not mentions_the_file("pytest tests/test_flows.py | tee out.txt", wanted)


@EXECUTES_STEPS
def test_an_appending_pytest_assignment_is_refused_like_a_plain_one():
    """The other assignment operator, which the first pattern let past.

    `export PYTEST_ADDOPTS+=--collect-only` sets the variable under bash just
    as `=` does -- measured -- while the pattern required the `=` to follow the
    name, so the appending spelling passed the configuration check and the
    replay credited a step whose real run only collected (CodeRabbit on PR
    662). A shell has these two operators for a variable and no third, so this
    is the whole class and not one more spelling.
    """
    wanted = "tests/test_install_setup_options.py"
    for appending in (f"PYTEST_ADDOPTS+=--collect-only pytest {wanted}",
                      f"export PYTEST_ADDOPTS+=--collect-only\npytest {wanted}",
                      f"env PYTEST_ADDOPTS+=--collect-only pytest {wanted}"):
        assert pytest_configuring_assignments(appending) == ["PYTEST_ADDOPTS"], (
            appending)
        run = invocation(wanted, {"w.yml": step(appending)})
        assert run.hosts == [], (appending, run.hosts)
        assert run.refusals and "PYTEST_ADDOPTS" in run.refusals[0], run.refusals
    # A name that only looks like one, and a `+` without the assignment, are
    # not assignments.
    assert pytest_configuring_assignments("PYTEST_ADDOPTS") == []
    assert pytest_configuring_assignments("PYTHONPATH+=. pytest x.py") == []


@EXECUTES_STEPS
def test_a_command_local_pytest_assignment_is_refused_like_the_env_block():
    """The other route pytest reads a setting from, left open by the first half.

    The `env:` mapping was refused and the assignment the command writes itself
    was not, although `pytest_arguments` steps over that prefix on purpose: the
    argv recorded for `PYTEST_ADDOPTS=--collect-only pytest x.py` is bare, the
    replay launches pytest without the setting, and a step that only collected
    was credited with a run (Copilot on PR 662).
    """
    wanted = "tests/test_install_setup_options.py"
    for script in (f"PYTEST_ADDOPTS=--collect-only pytest {wanted}",
                   f"env PYTEST_ADDOPTS=--collect-only pytest {wanted}",
                   f"export PYTEST_ADDOPTS=--collect-only\npytest {wanted}"):
        assert pytest_configuring_assignments(script) == ["PYTEST_ADDOPTS"], script
        run = invocation(wanted, {"w.yml": step(script)})
        assert run.hosts == [], (script, run.hosts)
        assert run.refusals and "PYTEST_ADDOPTS" in run.refusals[0], run.refusals
    # A run that sets nothing is untouched, and neither reader invents a name.
    assert pytest_configuring_assignments(f"pytest {wanted}") == []
    assert pytest_configuring_assignments("PYTHONPATH=. pytest x.py") == []
    assert invocation(wanted, {"w.yml": step(f"pytest {wanted}")}).hosts == ["w.yml"]


def test_the_short_option_grammar_is_the_installed_pytest_own():
    """The two sets are derived from pytest, not recalled, so a release cannot slip.

    `short_option_in` reads a cluster against them, so a pytest that adds a
    short option or changes one from a flag to a value-taking one would make
    the scan wrong in silence. This re-derives both from the installed
    pytest's own parser and fails instead.
    """
    from _pytest.config import get_config
    taking, flags = set(), set()
    for action in get_config([])._parser.optparser._actions:
        for spelling in action.option_strings:
            if len(spelling) == 2 and spelling[0] == "-" and spelling[1] != "-":
                (flags if action.nargs == 0 else taking).add(spelling)
    assert taking == set(VALUE_TAKING_SHORT_OPTIONS), sorted(taking)
    assert flags == set(FLAG_SHORT_OPTIONS), sorted(flags)
    # And the sets the readers watch are inside the grammar: an option watched
    # but unknown to pytest would never be found by the scan.
    assert set(SELECTING_OPTIONS) <= taking
    assert set(GLUED_SHORT_OPTIONS) <= taking


def test_a_selector_inside_a_cluster_of_short_options_is_read():
    """The fourth spelling, and the one the prefix comparisons could not answer.

    pytest reads `-qk test_executed` as `-q -k test_executed` -- measured on
    the installed pytest, where the cluster and the separate words deselect the
    same test -- while a reader comparing the token's first two characters saw
    only `-q` and reported no selection. The argv then went to the replay,
    which collected the stub and credited a workflow whose real run matched no
    test in the real file (CodeRabbit on PR 662).
    """
    assert selects_a_subset(["-qk", "test_executed"]) == ["-k"]
    assert selects_a_subset(["-xvsk", "test_executed"]) == ["-k"]
    assert selects_a_subset(["-qm", "slow"]) == ["-m"]
    # The scan stops at the first option that takes a value, so a letter after
    # one of those is its value and not an option: `-Wk` is `-W k`.
    assert selects_a_subset(["-Wk"]) == []
    assert short_option_in("-Wk") == ("-W", "k")
    # A flag-only cluster carries nothing, and neither does a path or a long
    # option that starts with the same letters.
    for innocent in ("-qvx", "--keep-going", "--markers", "tests/test_flows.py", "-"):
        assert selects_a_subset([innocent]) == [], innocent
    # The committed spelling every step writes must stay readable as a `-p`,
    # or the `o` in `no:cacheprovider` would be read as an `-o`.
    assert short_option_in("-pno:cacheprovider") == ("-p", "no:cacheprovider")
    assert unbounded_options(["-pno:cacheprovider"]) == []
    assert unbounded_options(["-qp", "no:cacheprovider"]) == []
    # A cluster that reaches outside the tree is still refused.
    assert unbounded_options(["-qc/dev/null"]) == ["-c"]


@EXECUTES_STEPS
def test_a_clustered_selector_leaves_the_step_unmeasured():
    """The end of that path, asserted where the credit would have been given."""
    wanted = "tests/test_install_setup_options.py"
    run = invocation(wanted, {"w.yml": step(f"pytest -qk test_executed {wanted}")})
    assert run.hosts == [], (run.hosts, run.problems)
    assert run.problems and "selects a subset with `-k`" in run.problems[0], (
        run.problems)
    # And the same command without the selector is a host, so the refusal is
    # the selector's and not the cluster's.
    assert invocation(wanted, {"w.yml": step(f"pytest -q {wanted}")}).hosts == [
        "w.yml"]


def test_a_selecting_option_glued_to_its_value_is_read_like_the_separate_word():
    """The other half of the glued-spelling refusal, left open by the first.

    `-c` and `-o` were read in both spellings and `-k` and `-m` in one, so
    `pytest -kinstall tests/test_install_setup_options.py` recorded an argv
    this reader called a whole run; the replay then collected the stub, where
    the generated case passes whatever the real `-k` would have dropped
    (Copilot on PR 662).
    """
    for spelling in (["-k", "install"], ["-kinstall"], ["-k=install"],
                     ["-m", "slow"], ["-mslow"]):
        assert selects_a_subset(spelling) == [spelling[0][:2]], spelling
    # A long option that starts with the same letters is not one of them, and
    # neither is an ordinary argument.
    for innocent in ("--keep-going", "--markers", "tests/test_flows.py", "-q"):
        assert selects_a_subset([innocent]) == [], innocent


@EXECUTES_STEPS
def test_an_unquoted_target_that_expands_to_two_files_is_measured():
    """Why the candidate is kept rather than resolved, in the case that decided it.

    Reading `$TARGET` as one path was the first answer to the false negative
    above, and an unquoted value holding two paths is not one path: the value
    `tests/test_flows.py tests/test_install_setup_options.py` equals neither
    file and selects neither, so the step would have been dropped and the file
    reported as run by nothing (CodeRabbit on PR 662). Keeping the candidate
    asks the value nothing, and the recorder then reads the argv the shell
    really built -- two arguments, one of them the file.
    """
    wanted = "tests/test_install_setup_options.py"
    both = f"tests/test_flows.py {wanted}"
    document = {"jobs": {"tests": {"steps": [
        {"run": "pytest $TARGET", "env": {"TARGET": both}}]}}}
    run = invocation(wanted, {"w.yml": document})
    assert run.hosts == ["w.yml"], (run.hosts, run.problems, run.refusals)
    # The value as one path is what the withdrawn reading compared, and it is
    # neither of the two files it holds.
    assert not selects_the_file(both, wanted)
    assert not selects_the_file(both, "tests/test_flows.py")


@EXECUTES_STEPS
def test_a_masked_run_whose_target_only_the_shell_knows_is_refused():
    """The other side of keeping the candidate, refused by neither reader.

    `mentions_the_file` keeps `pytest "$TARGET" || true` so the recorder can
    measure it, and the failure-context reader then matched `$TARGET` against
    the path, found nothing and returned no refusal at all. The shim recorded
    the expanded path, the replay collected the file, and the step was credited
    with a run whose failure `|| true` throws away (CodeRabbit on PR 662).

    Both halves now read the token the same way: a value the step's own shell
    supplies could select anything this guard would replay, so the command
    reaches the refusal set exactly as the directory selector does.
    """
    wanted = "tests/test_install_setup_options.py"
    masked = 'pytest "$TARGET" || true'
    assert not_credited_here(masked, wanted) == [
        '`pytest "$TARGET"` is one side of a `||` list, so whether it starts '
        "and whose failure the step reports are the shell's"]
    hidden = {"jobs": {"tests": {"steps": [
        {"run": masked, "env": {"TARGET": wanted}}]}}}
    run = invocation(wanted, {"w.yml": hidden})
    assert run.hosts == [], (run.hosts, run.problems)
    assert run.problems and "no evidence" in run.problems[0], run.problems
    # And the plain command is still a host, or this would have taken the false
    # negative's fix back out with it.
    plain = {"jobs": {"tests": {"steps": [
        {"run": 'pytest "$TARGET"', "env": {"TARGET": wanted}}]}}}
    assert invocation(wanted, {"w.yml": plain}).hosts == ["w.yml"]
    # A recorded argument is read as it is written: the shell has had it, so a
    # `$` in it is part of the path and selects nothing.
    assert not could_select_the_file("$TARGET", wanted, True)
    assert could_select_the_file("$TARGET", wanted)


@EXECUTES_STEPS
def test_a_candidate_this_guard_cannot_measure_is_reported_even_on_success():
    """A real "could not measure" was being discarded whenever anything else said yes.

    A workflow here committed a node-id argv that pytest refused with its
    usage exit code on every run, and the problem was returned while another
    workflow supplied the positive answer, so the suite went green and the gap
    was never printed once. A workflow this guard permanently cannot measure is
    worth seeing, so an unresolved problem is warned about even when the
    assertion passes.
    """
    wanted = "tests/test_install_setup_options.py"
    run = invocation(wanted, {
        "refused.yml": step(f"pytest --no-such-option {wanted}"),
        "answering.yml": step(f"pytest {wanted}"),
    })
    assert run.hosts == ["answering.yml"]
    assert run.problems and "no-such-option" in run.problems[0], run.problems
    with pytest.warns(UnmeasuredCandidate, match="no-such-option"):
        require_a_host(wanted, run)
    # Nothing to report is nothing to warn about.
    import warnings as _warnings
    with _warnings.catch_warnings():
        _warnings.simplefilter("error", UnmeasuredCandidate)
        require_a_host(wanted, invocation(wanted, {"only.yml": step(f"pytest {wanted}")}))


@EXECUTES_STEPS
def test_a_refused_step_is_not_hidden_by_another_workflow_that_hosts_the_file():
    """The verdict above was demoted to a warning whenever anything else said yes.

    A refusal is a verdict about a step -- it names a program, a path or a
    redirection the harness does not cover -- and no other workflow can answer
    it, which is exactly what the warning above is for a problem. Reading
    `hosts` first made them one: a `/usr/bin/pytest <file>` candidate beside an
    ordinary `pytest <file>` one filled `hosts`, the refused step became an
    `UnmeasuredCandidate` on a green run, and the workflow edit that reaches
    outside what the harness bounds stopped breaking the build (Copilot on
    PR 662).

    Both orders, because the answer cannot depend on which workflow the
    documents happen to name first.
    """
    wanted = "tests/test_install_setup_options.py"
    refused = step(f"/usr/bin/pytest {wanted}")
    hosting = step(f"pytest {wanted}")
    for documents in ({"refused.yml": refused, "hosting.yml": hosting},
                      {"hosting.yml": hosting, "refused.yml": refused}):
        run = invocation(wanted, documents)
        assert run.hosts == ["hosting.yml"], (run.hosts, run.problems, run.refusals)
        assert run.refusals, (
            "the refused step has to reach the harness, or this case is about "
            "nothing")
        with pytest.raises(pytest.fail.Exception, match="will not execute"):
            require_a_host(wanted, run)


def test_the_pytest_contract_this_guard_reads_is_pinned_to_a_range():
    """Every verdict here is pytest's, so pytest's version is part of the guard.

    This module asks the installed pytest which of its arguments select a file
    and reads its exit code, and `requirements.txt` asked for `pytest>=7.0.0`,
    which is nine spellings and an exit code taken on trust from whatever a
    runner resolves on the day. A release that renamed `--collectonly` or moved
    the usage exit code would fail a repository that is wired correctly, and the
    failure would be a dependency bump wearing this guard's message.

    So the range has an upper bound, and the installed pytest is inside it --
    the second half matters, because a pin nothing satisfies pins nothing.
    """
    lines = [line.strip()
             for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
             if re.match(r"^pytest\s*[<>=!]", line.strip())]
    assert len(lines) == 1, f"one pytest requirement, not {lines}"
    [requirement] = lines
    assert ">=" in requirement and "<" in requirement, (
        f"`{requirement}` has no upper bound, so the behaviour this module "
        "measures is whatever the next release decides")
    floor = re.search(r">=\s*([\d.]+)", requirement).group(1)
    ceiling = re.search(r"<\s*([\d.]+)", requirement).group(1)
    installed = tuple(int(part) for part in pytest.__version__.split(".")[:2])
    assert _version(floor) <= installed < _version(ceiling), (
        f"pytest {pytest.__version__} is outside `{requirement}`, so the "
        "measurements below were taken against a version this repository does "
        "not install")


def _version(text: str) -> tuple:
    parts = tuple(int(part) for part in text.split(".")[:2])
    return parts if len(parts) == 2 else (parts[0], 0)


@EXECUTES_STEPS
def test_an_exit_code_this_guard_does_not_model_is_unmeasured_without_naming_a_number():
    """And the other half of the same dependency: the exit code was read as a 4.

    Which it is today -- pytest's usage error -- and the guard asserted that
    number. What it needs to know is narrower and does not move: whether the run
    answered the question. Nothing collected is an answer, the file simply did
    not run; an interruption, an internal error, a usage error or a signal are
    not, whatever number carries them.
    """
    refused = executed_files(("--no-such-option", "tests/t.py"), frozenset({"tests/t.py"}))
    assert refused.files == frozenset()
    assert refused.problem and "pytest refused" in refused.problem, refused.problem
    assert "exited" in refused.problem, (
        f"the problem has to name what pytest did: {refused.problem}")
    wanted = "tests/test_install_setup_options.py"
    collected_nothing = executed_files(
        ("-p", "no:cacheprovider", "--deselect", wanted, wanted), RECORDED_FILES)
    assert collected_nothing.problem is None, (
        "nothing collected is an answer, not a measurement that failed")
    assert wanted not in collected_nothing.files


@EXECUTES_STEPS
def test_a_run_that_outlasts_the_timeout_is_a_problem_and_not_a_traceback(monkeypatch):
    """The bound on the inner run raised out of the reader instead of answering.

    `subprocess.run(..., timeout=)` raises `TimeoutExpired` when the bound is
    reached and nothing here caught it, so a contended runner did not report a
    measurement it could not make -- it reported a traceback from the guard
    itself, on a repository whose wiring may be perfect. A timeout is the same
    answer as an argv pytest refused: nobody asked pytest anything, so the
    verdict is unknown rather than no.
    """
    monkeypatch.setitem(globals(), "PYTEST_TIMEOUT", 0)
    wanted = "tests/test_install_setup_options.py"
    answer = executed_files(("-q", "--for-the-timeout-case", wanted), RECORDED_FILES)
    assert answer.files == frozenset()
    assert answer.problem and "did not finish" in answer.problem, answer.problem
    assert "0s" in answer.problem, (
        f"the problem has to name the bound that was reached: {answer.problem}")


def test_both_extensions_github_accepts_are_read(tmp_path):
    """A `.yaml` workflow was invisible to every assertion in this module.

    GitHub runs both spellings. Renaming the workflow these assertions rested on
    to `.yaml` gave 3 failed and made it invisible to every trigger and run
    assertion here, which is item 4 of #555 and was untouched. The other module
    already globs both; this one globbed `*.yml` alone, and the two now share
    one reader so they cannot drift apart again.
    """
    (tmp_path / "a.yml").write_text("", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("", encoding="utf-8")
    (tmp_path / "c.yml.bak").write_text("", encoding="utf-8")
    assert [path.name for path in workflow_paths(tmp_path)] == ["a.yml", "b.yaml"]
    assert WORKFLOWS == workflow_paths(ROOT / ".github/workflows")


@EXECUTES_STEPS
def test_every_collect_only_spelling_is_one_pytest_still_knows():
    """The loop above passes for two different reasons, and only one is the point.

    A mode pytest no longer knows is a usage error, and a usage error is `hosts
    == []` -- the same answer as a mode that collects without running. So the
    assertion that the file does not run would survive pytest renaming every one
    of these, which is the vacuity this pins: each mode has to be one pytest
    answered, `measured == 1`, and an option it does not know has to be the
    third answer instead.

    Six spellings were also dropped when the two parsers were deleted:
    `--setuponly`, `--setupplan`, `--funcargs`, `--fixtures-per-test`, `-h` and
    `-V`. Four of them were added deliberately for pytest's de-hyphenated
    aliases, and each costs one cached inner run.
    """
    wanted = "tests/test_install_setup_options.py"
    for mode in NON_RUNNING_MODES:
        run = invocation(wanted, {"w.yml": step(f"pytest {mode} {wanted}")})
        assert run.hosts == [], mode
        assert run.measured == 1, (mode, run.problems)
    bogus = invocation(wanted, {"w.yml": step(f"pytest --collect-onlyy {wanted}")})
    assert (bogus.hosts, bogus.measured) == ([], 0), (
        "an option pytest does not know has to be unmeasured, or every mode "
        "above could be a typo and this loop would not notice")
    assert bogus.problems

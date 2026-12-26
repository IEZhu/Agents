"""Protected and control paths, and the change check of self-development (#341).

Change-check tests build throwaway repositories under ``tmp_path`` with git plumbing
(``hash-object``, ``mktree``, ``commit-tree``), so trees can hold what a case-insensitive file
system or ``update-index`` would not: case collisions, ``.git`` components, symbolic links,
gitlinks and names that are not UTF-8. The live checkout is only read: the two list files'
current contents.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from src.schedules import gitsafe, paths
from src.schedules.paths import (CONTROL_LIST, NEXT_LABEL, PROTECTED_LIST, ChangeCheck, GitError, PathClass,
                                 PathClasses, PathListError, PathsError, Reason, Refusal, check_changes, fold,
                                 load_path_classes, parse_patterns)

ROOT = Path(__file__).resolve().parents[1]
PROTECTED_TEXT = (ROOT / PROTECTED_LIST).read_text(encoding="utf-8")
CONTROL_TEXT = (ROOT / CONTROL_LIST).read_text(encoding="utf-8")
CURRENT = PathClasses.from_text(PROTECTED_TEXT, CONTROL_TEXT)


def fixture_environment() -> dict[str, str]:
    """git for fixtures, isolated from the developer's configuration and inherited GIT_* variables."""
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.com",
                       GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.com")
    return environment


def fixture_git(repository: Path, *args: str, input: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(repository), *args], env=fixture_environment(), capture_output=True,
                          input=input, text=True, encoding="utf-8", check=True).stdout.strip()


class Repo:
    """A repository, bare unless asked, whose commits are built from ``{path: content or (mode, object)}``."""

    def __init__(self, path: Path, *, bare: bool = True):
        self.path = path
        fixture_git(path.parent, "init", "--quiet", *(["--bare"] if bare else []), path.name)
        self.git_dir = path if bare else path / ".git"

    def blob(self, content: str) -> str:
        return fixture_git(self.path, "hash-object", "-w", "--stdin", input=content)

    def tree(self, entries: dict[str, tuple[str, str]]) -> str:
        lines, children = [], {}
        for path, (mode, sha) in entries.items():
            name, _, rest = path.partition("/")
            if rest:
                children.setdefault(name, {})[rest] = (mode, sha)
            else:
                lines.append(f"{mode} {'commit' if mode == '160000' else 'blob'} {sha}\t{name}")
        lines += [f"040000 tree {self.tree(child)}\t{name}" for name, child in children.items()]
        return fixture_git(self.path, "mktree", "--missing", input="".join(f"{line}\n" for line in lines))

    def commit(self, files: dict[str, str | tuple[str, str]], *parents: str) -> str:
        entries = {path: value if isinstance(value, tuple) else ("100644", self.blob(value))
                   for path, value in files.items()}
        arguments = [argument for parent in parents for argument in ("-p", parent)]
        return fixture_git(self.path, "commit-tree", self.tree(entries), *arguments, "-m", "change")


BASE_FILES = {
    PROTECTED_LIST: PROTECTED_TEXT,
    CONTROL_LIST: CONTROL_TEXT,
    "CLAUDE.md": "instructions\n",
    "pyproject.toml": "[project]\n",
    "src/server.py": "print('server')\n",
    "docs/README.md": "# Docs\n",
    "flows/autodev-implement.md": "# Implement\n",
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "trusted.git")


@pytest.fixture
def base(repo):
    return repo.commit(BASE_FILES)


def check(repo: Repo, base: str, head: str, labels=()) -> ChangeCheck:
    return check_changes(repo.path, base, head, labels, load_path_classes(repo.path, base))


def reasons(result: ChangeCheck) -> set[tuple[str, Reason]]:
    return {(refusal.path, refusal.reason) for refusal in result.refusals}


# --- list syntax ---------------------------------------------------------------------------

def test_parse_skips_blank_lines_and_comments_and_strips_trailing_whitespace():
    patterns = parse_patterns("# a comment\n\n   \nfoo/**  \t\r\n# another\nbar\n")

    assert [(pattern.text, pattern.line) for pattern in patterns] == [("foo/**", 4), ("bar", 6)]


@pytest.mark.parametrize("line", ["!CLAUDE.md", "foo\\ bar", "\\#literal", "[Cc]laude.md", "src/[a-z]*.py",
                                  " leading.txt", "a**b", "src/**.py", "a//b", "/", "a/../b", "./a", "a?c",
                                  "caf?.md", "docs/?"])
def test_parse_refuses_unsupported_syntax_instead_of_ignoring_it(line):
    with pytest.raises(PathListError, match=r"<patterns>:2"):
        parse_patterns(f"ok\n{line}\n")


def test_question_mark_is_refused_because_it_would_match_less_than_one_character():
    """Folded, `é` is two code points and `ß` folds to `ss`: `?` would miss `café.md` and `straße`."""
    with pytest.raises(PathListError, match=r"'\?' is not supported"):
        parse_patterns("caf?.md\n")
    with pytest.raises(PathListError, match=r"'\?' is not supported"):
        PathClasses.from_text("stra?e\n", "never-matches-anything\n")


def test_current_lists_parse_and_every_control_pattern_is_also_protected():
    assert CURRENT.protected and CURRENT.control
    for pattern in CURRENT.control:
        sample = fold(pattern.text.replace("/**", "/x").replace("*", "x"))
        assert pattern.matches(sample), pattern.text
        assert any(protected.matches(sample) for protected in CURRENT.protected), pattern.text


def test_lists_without_patterns_are_refused():
    with pytest.raises(PathListError, match="has no patterns"):
        PathClasses.from_text("# only a comment\n", CONTROL_TEXT)
    with pytest.raises(PathListError, match="has no patterns"):
        PathClasses.from_text(PROTECTED_TEXT, "\n")


# --- matching ------------------------------------------------------------------------------

@pytest.mark.parametrize("pattern,path,expected", [
    # `*` stays within one component.
    ("docs/*.md", "docs/a.md", True),
    ("docs/*.md", "docs/sub/a.md", False),
    ("café*", "CAFÉ.md", True),
    ("src/*/x.py", "src/engine/x.py", True),
    ("src/*/x.py", "src/a/b/x.py", False),
    # `**` spans any number of directories, including none.
    ("a/**/b", "a/b", True),
    ("a/**/b", "a/x/y/b", True),
    ("a/**/b", "x/a/b", False),
    ("**/CLAUDE.md", "CLAUDE.md", True),
    ("**/CLAUDE.md", "deep/er/CLAUDE.md", True),
    ("**/CLAUDE.md", "CLAUDE.md.bak", False),
    # A slash at the start or in the middle anchors the pattern at the root.
    ("/foo", "foo", True),
    ("/foo", "x/foo", False),
    ("docs/cloud-runs.md", "docs/cloud-runs.md", True),
    ("docs/cloud-runs.md", "x/docs/cloud-runs.md", False),
    # Without a slash the basename matches at any depth.
    ("pyproject.toml", "pyproject.toml", True),
    ("pyproject.toml", "pkg/sub/pyproject.toml", True),
    (".envrc", "a/.envrc", True),
    ("requirements*.txt", "requirements-dev.txt", True),
    ("requirements*.txt", "x/requirements.txt", True),
    ("requirements*.txt", "requirements/x.txt", False),
    # `/**` also matches the directory itself; parents make everything below match.
    (".github/**", ".github", True),
    (".github/**", ".github/workflows/x.yml", True),
    (".github/**", "x/.github/y", False),
    ("flows/autodev*", "flows/autodev-implement.md", True),
    ("flows/autodev*", "flows/autodev/deeper/file.md", True),
    ("flows/autodev*", "flows/issue-agent.md", False),
    ("src/executables.py", "src/executables.py/odd", True),
    ("build/", "x/build/out.bin", True),
    ("**", "anything/at/all", True),
    # Case-insensitive after normalization, as APFS compares names.
    ("**/CLAUDE.md", "sub/claude.MD", True),
    ("café.md", "CAFÉ.md", True),
    ("café.md", "Café.md", True),
    ("src/engine/**", "SRC/Engine/x.py", True),
])
def test_matching_follows_gitignore_case_insensitively(pattern, path, expected):
    classes = PathClasses.from_text(f"{pattern}\n", "never-matches-anything\n")

    assert (classes.classify(path) is not None) is expected


def test_path_with_newline_is_still_matched():
    assert CURRENT.classify(".github/work\nflows/x.yml") is PathClass.CONTROL


@pytest.mark.parametrize("path", [
    "CLAUDE.md", "nested/dir/CLAUDE.md", "AGENTS.md", "src/AGENTS.md", "GEMINI.md", "a/b/GEMINI.md",
    ".claude/settings.json", ".claude", "pkg/.claude/commands/x.md",
    "claude.md", "Nested/Claude.MD", "agents.MD", "gemini.md", ".CLAUDE/settings.json", "pkg/.Claude/x",
    "pyproject.toml", "docs/cloud-runs.md", "Docs/Cloud-Runs.md", "uv.lock", ".mcp.json", "install.sh",
])
def test_protected_paths_with_the_current_lists(path):
    assert CURRENT.classify(path) in (PathClass.PROTECTED, PathClass.CONTROL)


@pytest.mark.parametrize("path", ["pyproject.toml", "docs/cloud-runs.md", "CLAUDE.md", ".claude/x.json",
                                  "src/schemas/protocol.py", "scripts/run_tests.sh",
                                  # what a cloud run on a work map copies and runs, and what that imports
                                  "src/workmap/store.py", "src/workmap/view.py", "src/safe_store.py",
                                  "src/cooperation/quota.py", "src/estimation/rate.py", "src/memory/record.py",
                                  "src/transcript_usage.py", "src/user_sync/scope.py", "src/flows.py"])
def test_protected_but_not_control_paths(path):
    assert CURRENT.classify(path) is PathClass.PROTECTED


@pytest.mark.parametrize("path", [
    "flows/autodev-implement.md", ".github/workflows/x.yml", "src/engine/x.py", "src/schedules/x.py",
    PROTECTED_LIST, CONTROL_LIST, ".GitHub/Autodev-Control-Paths", "agents/x/system_prompt.mdc",
    "rules/x.mdc", "skills/x.mdc", "implants/x.mdc", "src/executables.py", "src/daemon/state.py",
    "src/schemas/subagent.py", ".coderabbit.yaml", ".CodeRabbit.yml", ".trivyignore.yaml", ".TrivyIgnore.YAML",
])
def test_control_paths_with_the_current_lists(path):
    assert CURRENT.classify(path) is PathClass.CONTROL


@pytest.mark.parametrize("path", ["src/server.py", "docs/README.md", "src/enginex.py", "README.md", "tests/x.py"])
def test_unprotected_paths_with_the_current_lists(path):
    assert CURRENT.classify(path) is None


# --- the runner's own code is a control path (#347 review) -------------------------------------------

LOADED = """
import importlib, json, pkgutil, sys
import src.schedules.__main__, src.schedules
for info in pkgutil.iter_modules(src.schedules.__path__):  # the lazily imported ones too (the sequence)
    importlib.import_module("src.schedules." + info.name)
print(json.dumps(sorted(module.__file__ for name, module in sys.modules.items()
                        if (name == "src" or name.startswith("src.")) and getattr(module, "__file__", None))))
"""


def _module_file(name: str) -> Path | None:
    path = ROOT.joinpath(*name.split("."))
    for candidate in (path / "__init__.py", path.with_suffix(".py")):
        if candidate.is_file():
            return candidate
    return None


def _name_of(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imported(path: Path) -> set[Path]:
    """The files of the ``src`` modules ``path`` imports anywhere, inside functions too."""
    package = _name_of(path) if path.name == "__init__.py" else _name_of(path).rpartition(".")[0]
    names = {_name_of(path)}  # its own packages run first
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")[:len(package.split(".")) - node.level + 1] if node.level else []
            module = ".".join(base + ([node.module] if node.module else []))
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    found = set()
    for name in names:
        parts = name.split(".")
        if parts[0] != "src":
            continue
        for end in range(1, len(parts) + 1):  # a package's __init__ runs before its module
            if (file := _module_file(".".join(parts[:end]))) is not None:
                found.add(file)
    return found


def _closure(files) -> list[str]:
    """``files`` and every ``src`` module file that any of them imports, however deep."""
    todo, seen = list(files), set()
    while todo:
        if (file := todo.pop()) not in seen:
            seen.add(file)
            todo.extend(_imported(file))
    return sorted(file.relative_to(ROOT).as_posix() for file in seen)


def runner_import_closure() -> list[str]:
    """Every ``src`` module file the runner process can run: what ``python -m src.schedules`` loads
    with every module of src/schedules (a fresh interpreter), and from there every ``src`` module
    any of them imports, also inside a function (an import at run time, such as the embedder's)."""
    done = subprocess.run([sys.executable, "-P", "-c", LOADED], cwd=ROOT, capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(ROOT)}, timeout=300, check=True)
    files = {Path(name).resolve() for name in json.loads(done.stdout)}
    assert all(file.is_relative_to(ROOT) for file in files), "the modules came from another checkout"
    return _closure(files)


def test_every_module_the_runner_imports_is_a_control_path():
    """No label opens a change to code the runner runs: its whole import closure is a control path
    (a self-development change to src/daemon/state.py could weaken the run records' file modes)."""
    closure = runner_import_closure()
    assert {"src/schedules/sequence.py", "src/daemon/state.py", "src/file_lock.py", "src/flow_execution.py"} <= \
        set(closure)
    assert [path for path in closure if CURRENT.classify(path) is not PathClass.CONTROL] == []


def test_what_a_map_run_copies_is_protected_with_everything_it_imports():
    """An import can undo a check as well as the module that makes it: the record of a close is refused by the secret
    patterns of src/user_sync/scope.py, which src/memory/record.py imports (flows/autodev-map.md)."""
    listed = PROTECTED_TEXT.split("# What the coordinator of a cloud run on a work map copies and runs", 1)[1]
    listed = [line for line in listed.split("\ninstall.sh\n", 1)[0].splitlines() if line.startswith("src/")]
    assert {"src/workmap/**", "src/memory/record.py"} <= set(listed)
    block = PathClasses.from_text("\n".join(listed), "no-control-path\n")
    copied = {file for file in ROOT.glob("src/**/*.py") if block.classify(file.relative_to(ROOT).as_posix())}
    # The server's half of the exchange runs from the installation, never from the copy.
    copied.remove(ROOT / "src" / "workmap" / "binding.py")
    closure = _closure(copied)
    assert {"src/memory/__init__.py", "src/user_sync/scope.py", "src/engine/config.py"} <= set(closure)
    assert [path for path in closure if CURRENT.classify(path) is None] == []


def _plan_section() -> str:
    text = (ROOT / "docs" / "autodev-plan.md").read_text(encoding="utf-8")
    return text.split("### 5.3 Protected paths", 1)[1].split("\n### ", 1)[0]


def test_the_plan_lists_the_same_protected_and_control_paths():
    """docs/autodev-plan.md 5.3 lists both files' patterns, in order."""
    section = _plan_section()
    listed = section.split("```text\n", 1)[1].split("```", 1)[0]
    assert [pattern.text for pattern in parse_patterns(listed)] == [pattern.text for pattern in CURRENT.protected]
    control = re.search(r"^- \*\*Control paths\*\* \(([^)]*)\)", section, re.MULTILINE)
    assert control is not None
    assert re.findall(r"`([^`]+)`", control[1]) == [pattern.text for pattern in CURRENT.control]


def test_list_files_are_control_paths_whatever_the_lists_say():
    classes = PathClasses.from_text("unrelated.txt\n", "other.txt\n")

    assert classes.classify(PROTECTED_LIST) is PathClass.CONTROL
    assert classes.classify(CONTROL_LIST.upper()) is PathClass.CONTROL


# --- reading the lists at the pinned commit ------------------------------------------------

def test_lists_are_read_from_the_pinned_commit(repo, base):
    later = repo.commit({**BASE_FILES, PROTECTED_LIST: "only-this\n", CONTROL_LIST: "only-that\n"}, base)

    assert load_path_classes(repo.path, base).classify("pyproject.toml") is PathClass.PROTECTED
    assert load_path_classes(repo.path, later).classify("pyproject.toml") is None


@pytest.mark.parametrize("missing", [PROTECTED_LIST, CONTROL_LIST])
def test_missing_list_file_is_an_error_not_an_empty_list(repo, missing):
    pinned = repo.commit({path: text for path, text in BASE_FILES.items() if path != missing})

    with pytest.raises(PathListError, match="does not exist"):
        load_path_classes(repo.path, pinned)


def test_list_file_that_is_a_symbolic_link_is_refused(repo):
    pinned = repo.commit({**BASE_FILES, CONTROL_LIST: ("120000", repo.blob("autodev-protected-paths"))})

    with pytest.raises(PathListError, match="not a regular file"):
        load_path_classes(repo.path, pinned)


def test_list_file_with_unsupported_syntax_at_pinned_is_refused(repo):
    pinned = repo.commit({**BASE_FILES, PROTECTED_LIST: PROTECTED_TEXT + "!pyproject.toml\n"})

    with pytest.raises(PathListError, match="negation"):
        load_path_classes(repo.path, pinned)


def test_pinned_that_is_not_a_commit_in_the_repository_is_an_error(repo, base):
    with pytest.raises(GitError, match="is not a commit"):
        load_path_classes(repo.path, "0" * 40)


def test_git_does_not_discover_an_enclosing_repository(tmp_path):
    outer = Repo(tmp_path / "outer")
    pinned = outer.commit(BASE_FILES)
    inner = outer.path / "not-a-repository"
    inner.mkdir()

    with pytest.raises(GitError):
        load_path_classes(inner, pinned)


# --- the change check ----------------------------------------------------------------------

def test_unprotected_change_is_allowed(repo, base):
    head = repo.commit({**BASE_FILES, "src/server.py": "print('changed')\n", "docs/new.md": "new\n"}, base)

    result = check(repo, base, head)

    assert result.allowed and result.refusals == ()
    assert result.commits == (head,)


@pytest.mark.parametrize("path", ["CLAUDE.md", "deep/CLAUDE.md", "AGENTS.md", "x/AGENTS.md", "GEMINI.md",
                                  "y/GEMINI.md", ".claude/settings.json", "pkg/.claude/settings.json",
                                  "Pkg/.CLAUDE/Settings.json", "Agents.md"])
def test_protected_instruction_files_are_refused_without_the_label(repo, base, path):
    head = repo.commit({**BASE_FILES, path: "changed\n"}, base)

    result = check(repo, base, head)

    assert not result.allowed
    assert (path, Reason.PROTECTED_PATH) in reasons(result)


def test_next_label_opens_pyproject(repo, base):
    head = repo.commit({**BASE_FILES, "pyproject.toml": "[project]\nname = 'x'\n"}, base)

    assert reasons(check(repo, base, head)) == {("pyproject.toml", Reason.PROTECTED_PATH)}
    assert check(repo, base, head, labels=["autodev", NEXT_LABEL]).allowed


@pytest.mark.parametrize("label", ["Autodev:Next", "AUTODEV:NEXT", "autodev:Next", " autodev:next", "autodev:next ",
                                   "autodev: next", "autodev-next"])
def test_next_label_in_another_spelling_does_not_open_protected_paths(repo, base, label):
    head = repo.commit({**BASE_FILES, "pyproject.toml": "[project]\nname = 'x'\n"}, base)

    assert reasons(check(repo, base, head, labels=["autodev", label])) == {("pyproject.toml", Reason.PROTECTED_PATH)}


@pytest.mark.parametrize("path", ["flows/autodev-implement.md", ".github/workflows/x.yml", "src/engine/x.py",
                                  PROTECTED_LIST, CONTROL_LIST])
def test_next_label_does_not_open_control_paths(repo, base, path):
    head = repo.commit({**BASE_FILES, path: "changed\n"}, base)

    result = check(repo, base, head, labels=[NEXT_LABEL])

    assert reasons(result) == {(path, Reason.CONTROL_PATH)}


def test_renaming_a_protected_file_to_an_unprotected_path_is_refused(repo, base):
    files = {path: text for path, text in BASE_FILES.items() if path != "CLAUDE.md"}
    head = repo.commit({**files, "notes/instructions.txt": BASE_FILES["CLAUDE.md"]}, base)

    assert reasons(check(repo, base, head)) == {("CLAUDE.md", Reason.PROTECTED_PATH)}


def test_deleting_a_protected_file_is_refused(repo, base):
    head = repo.commit({path: text for path, text in BASE_FILES.items() if path != "pyproject.toml"}, base)

    assert reasons(check(repo, base, head)) == {("pyproject.toml", Reason.PROTECTED_PATH)}


def test_deleting_a_control_file_is_refused_with_the_label(repo, base):
    head = repo.commit({path: text for path, text in BASE_FILES.items() if path != CONTROL_LIST}, base)

    assert reasons(check(repo, base, head, labels=[NEXT_LABEL])) == {(CONTROL_LIST, Reason.CONTROL_PATH)}


@pytest.mark.parametrize("added", ["SRC/server.py", "src/Server.py", "Docs/new.md", "docs/readme.md"])
def test_case_collision_is_refused(repo, base, added):
    head = repo.commit({**BASE_FILES, added: "shadow\n"}, base)

    assert (added, Reason.CASE_COLLISION) in reasons(check(repo, base, head))


def test_unicode_normalization_collision_is_refused(repo):
    base = repo.commit({**BASE_FILES, "docs/café.md": "nfc\n"})
    head = repo.commit({**BASE_FILES, "docs/café.md": "nfc\n", "docs/café.md": "nfd\n"}, base)

    assert ("docs/café.md", Reason.CASE_COLLISION) in reasons(check(repo, base, head))


def test_case_only_rename_is_not_a_collision(repo, base):
    files = {path: text for path, text in BASE_FILES.items() if path != "docs/README.md"}
    head = repo.commit({**files, "docs/readme.md": BASE_FILES["docs/README.md"]}, base)

    assert check(repo, base, head).allowed


def test_symbolic_link_is_refused(repo, base):
    head = repo.commit({**BASE_FILES, "src/link": ("120000", repo.blob("../../outside"))}, base)

    assert reasons(check(repo, base, head)) == {("src/link", Reason.SYMLINK)}


def test_replacing_a_symbolic_link_with_a_file_is_refused(repo):
    base = repo.commit({**BASE_FILES, "src/link": ("120000", repo.blob("server.py"))})
    head = repo.commit({**BASE_FILES, "src/link": "now a file\n"}, base)

    assert reasons(check(repo, base, head)) == {("src/link", Reason.SYMLINK)}


def test_gitlink_is_refused(repo, base):
    head = repo.commit({**BASE_FILES, "vendor/module": ("160000", base)}, base)

    assert reasons(check(repo, base, head)) == {("vendor/module", Reason.GITLINK)}


@pytest.mark.parametrize("path", [".git/config", "sub/.GIT/hooks/post-checkout", "x/.Git"])
def test_dot_git_component_is_refused(repo, base, path):
    head = repo.commit({**BASE_FILES, path: "payload\n"}, base)

    assert (path, Reason.DOT_GIT) in reasons(check(repo, base, head))


@pytest.mark.parametrize("path", [".g\u200bit/config", "sub/.\u200dGIT/hooks/post-checkout", "x/\ufeff.git",
                                  ".git\u2060/hooks/pre-commit"])
def test_dot_git_component_with_a_zero_width_character_is_refused(repo, base, path):
    """HFS+ ignored format characters in names, so `.g<U+200B>it` was `.git` there."""
    head = repo.commit({**BASE_FILES, path: "payload\n"}, base)

    assert (path, Reason.DOT_GIT) in reasons(check(repo, base, head))


def test_path_that_is_not_utf8_is_refused(repo, base):
    blob = repo.blob("payload\n")
    top = subprocess.run(["git", "-C", str(repo.path), "ls-tree", "-z", base], env=fixture_environment(),
                         capture_output=True, check=True).stdout
    entries = [entry for entry in top.split(b"\0") if entry] + [f"100644 blob {blob}\t".encode() + b"bad-\xff.txt"]
    tree = subprocess.run(["git", "-C", str(repo.path), "mktree", "-z"], env=fixture_environment(),
                          input=b"".join(entry + b"\0" for entry in entries), capture_output=True,
                          check=True).stdout.decode().strip()
    head = fixture_git(repo.path, "commit-tree", tree, "-p", base, "-m", "not UTF-8")

    assert reasons(check(repo, base, head)) == {("bad-\\xff.txt", Reason.INVALID_PATH)}


@pytest.mark.parametrize("old_mode,new_mode", [("100644", "100664"), ("000000", "040000"), ("100755", "100777"),
                                               ("100664", "000000")])
def test_unsupported_mode_is_refused(repo, base, monkeypatch, old_mode, new_mode):
    """git canonicalizes the modes diff-tree prints, so the record is crafted: an unknown mode on
    either side is refused, not passed as a regular file."""
    head = repo.commit({**BASE_FILES, "docs/new.md": "new\n"}, base)
    classes = load_path_classes(repo.path, base)
    blob = repo.blob("new\n")
    old = "0" * 40 if old_mode == "000000" else blob
    new = "0" * 40 if new_mode == "000000" else blob
    status = "A" if old_mode == "000000" else "D" if new_mode == "000000" else "M"
    record = f":{old_mode} {new_mode} {old} {new} {status}\0docs/new.md\0".encode()
    real_run = gitsafe.run

    def crafted_run(repository, args, **kwargs):
        if args[0] == "diff-tree":
            return subprocess.CompletedProcess(args, 0, record, b"")
        return real_run(repository, args, **kwargs)
    monkeypatch.setattr(gitsafe, "run", crafted_run)

    assert (("docs/new.md", Reason.UNSUPPORTED_MODE) in reasons(check_changes(repo.path, base, head, [], classes)))


def test_root_commit_reached_through_a_merge_is_refused(repo, base):
    orphan = repo.commit({**BASE_FILES, "docs/orphan.md": "orphan\n"})
    merge = repo.commit({**BASE_FILES, "docs/orphan.md": "orphan\n"}, base, orphan)

    result = check(repo, base, merge)

    assert Refusal(orphan, "", Reason.ROOT_COMMIT) in result.refusals
    assert Refusal(merge, "", Reason.MERGE_COMMIT) in result.refusals
    assert not result.allowed


@pytest.mark.parametrize("failing,output", [("diff-tree", None), ("ls-tree", None), ("rev-list", None),
                                            ("diff-tree", b":100644 garbage\0docs/new.md\0"),
                                            ("rev-list", b"not a sha\n")])
def test_git_failure_during_the_check_is_an_error_not_an_allowance(repo, base, monkeypatch, failing, output):
    head = repo.commit({**BASE_FILES, "docs/new.md": "new\n"}, base)
    classes = load_path_classes(repo.path, base)
    real_run = gitsafe.run

    def failing_run(repository, args, **kwargs):
        if args[0] == failing:
            if output is None:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: simulated failure")
            return subprocess.CompletedProcess(args, 0, output, b"")
        return real_run(repository, args, **kwargs)
    monkeypatch.setattr(gitsafe, "run", failing_run)

    with pytest.raises(GitError, match=f"git {failing} failed" if output is None else "unexpected"):
        check_changes(repo.path, base, head, [], classes)


def test_every_commit_is_checked_not_only_the_head(repo, base):
    middle = repo.commit({**BASE_FILES, "CLAUDE.md": "rewritten\n"}, base)
    head = repo.commit(BASE_FILES, middle)

    result = check(repo, base, head)

    assert result.commits == (middle, head)
    refused = {(refusal.commit, refusal.path) for refusal in result.refusals}
    assert refused == {(middle, "CLAUDE.md"), (head, "CLAUDE.md")}


def test_merge_commit_is_refused(repo, base):
    side = repo.commit({**BASE_FILES, "docs/side.md": "side\n"}, base)
    main = repo.commit({**BASE_FILES, "docs/main.md": "main\n"}, base)
    merge = repo.commit({**BASE_FILES, "docs/side.md": "side\n", "docs/main.md": "main\n"}, main, side)

    result = check(repo, base, merge)

    assert Refusal(merge, "", Reason.MERGE_COMMIT) in result.refusals
    assert not result.allowed


def test_head_that_is_not_a_descendant_of_base_is_refused(repo, base):
    unrelated = repo.commit({**BASE_FILES, "docs/x.md": "x\n"})

    result = check(repo, base, unrelated)

    assert result.refusals == (Refusal(unrelated, "", Reason.NOT_DESCENDANT),)
    assert check(repo, repo.commit(BASE_FILES, base), base).refusals[0].reason is Reason.NOT_DESCENDANT


@pytest.mark.parametrize("bad", ["HEAD", "main", "A" * 40, "a" * 39, "a" * 41, f"{'a' * 40}\n", "--all", "a" * 64])
def test_revisions_are_validated_before_any_git_call(repo, base, monkeypatch, bad):
    def no_git(*args, **kwargs):
        raise AssertionError("git must not run")
    monkeypatch.setattr(gitsafe, "run", no_git)

    with pytest.raises(ValueError, match="40-character lowercase hex SHA"):
        check_changes(repo.path, bad, base, [], CURRENT)
    with pytest.raises(ValueError, match="40-character lowercase hex SHA"):
        check_changes(repo.path, base, bad, [], CURRENT)
    with pytest.raises(ValueError, match="40-character lowercase hex SHA"):
        load_path_classes(repo.path, bad)


def test_labels_must_be_a_collection_of_names_and_classes_must_be_given(repo, base):
    with pytest.raises(TypeError):
        check_changes(repo.path, base, base, NEXT_LABEL, CURRENT)
    with pytest.raises(TypeError):
        check_changes(repo.path, base, base, [], None)


def test_annotated_tag_is_not_taken_for_the_commit_it_points_to(repo, base):
    tag = fixture_git(repo.path, "mktag", input=f"object {base}\ntype commit\ntag v1\n"
                      "tagger Fixture <fixture@example.com> 1700000000 +0000\n\nrelease\n")
    head = repo.commit({**BASE_FILES, "docs/x.md": "x\n"}, base)

    with pytest.raises(GitError, match="is not a commit"):
        check_changes(repo.path, tag, head, [], CURRENT)


def test_empty_range_is_allowed(repo, base):
    result = check_changes(repo.path, base, base, [], CURRENT)

    assert result.allowed and result.commits == ()


@pytest.mark.skipif(os.name == "nt", reason="the planted fsmonitor command is a shell script")
@pytest.mark.parametrize("planted", ["config", "include"])
def test_fsmonitor_command_in_the_repository_configuration_does_not_run(tmp_path, planted):
    repo = Repo(tmp_path / "trusted", bare=False)  # git runs fsmonitor only with a working tree
    base = repo.commit(BASE_FILES)
    head = repo.commit({**BASE_FILES, "docs/new.md": "new\n"}, base)
    marker = tmp_path / "fsmonitor-ran"
    command = tmp_path / "fsmonitor.sh"
    command.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    command.chmod(0o755)
    if planted == "config":
        fixture_git(repo.path, "config", "core.fsmonitor", str(command))
    else:
        included = tmp_path / "included.config"
        included.write_text(f"[core]\n\tfsmonitor = {command}\n", encoding="utf-8")
        fixture_git(repo.path, "config", "include.path", str(included))
    subprocess.run(["git", "-C", str(repo.path), "diff-tree", "-r", base, head], env=fixture_environment(),
                   capture_output=True, check=True)
    if not marker.exists():
        pytest.skip("this git does not run core.fsmonitor for diff-tree")
    marker.unlink()

    assert check(repo, base, head).allowed
    assert not marker.exists()


def graft_hiding_a_commit(repo: Repo, base: str) -> tuple[str, str]:
    """``hidden`` adds a control path and ``head`` removes it again; the graft makes ``base`` the
    parent of ``head``, so base..head would show neither."""
    hidden = repo.commit({**BASE_FILES, "src/schedules/evil.py": "evil\n"}, base)
    head = repo.commit({**BASE_FILES, "docs/x.md": "x\n"}, hidden)
    (repo.git_dir / "info").mkdir(exist_ok=True)
    (repo.git_dir / "info" / "grafts").write_text(f"{head} {base}\n", encoding="utf-8")
    if fixture_git(repo.path, "rev-list", "--parents", "-n", "1", head).split()[1:] != [base]:
        pytest.skip("this git ignores info/grafts")
    return hidden, head


@pytest.mark.parametrize("bare", [True, False])
def test_repository_with_grafts_is_refused(tmp_path, bare):
    repo = Repo(tmp_path / "trusted", bare=bare)
    base = repo.commit(BASE_FILES)
    _, head = graft_hiding_a_commit(repo, base)

    with pytest.raises(PathsError, match="info/grafts"):
        check(repo, base, head)
    with pytest.raises(PathsError, match="info/grafts"):
        check_changes(repo.path, base, head, [], CURRENT)


def test_graft_file_is_ignored_even_past_the_refusal(repo, base, monkeypatch):
    """GIT_GRAFT_FILE at the null device: a graft planted after the refusal check changes nothing."""
    hidden, head = graft_hiding_a_commit(repo, base)
    classes = PathClasses.from_text(PROTECTED_TEXT, CONTROL_TEXT)
    monkeypatch.setattr(gitsafe, "UNTRUSTED_FILES", ())

    result = check_changes(repo.path, base, head, [], classes)

    assert result.commits == (hidden, head)
    assert ("src/schedules/evil.py", Reason.CONTROL_PATH) in reasons(result)


def test_repository_with_alternates_is_refused(repo, base, tmp_path):
    other = Repo(tmp_path / "other.git")
    (repo.git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (repo.git_dir / "objects" / "info" / "alternates").write_text(f"{other.path / 'objects'}\n", encoding="utf-8")

    with pytest.raises(PathsError, match="alternates"):
        check_changes(repo.path, base, base, [], CURRENT)
    with pytest.raises(PathsError, match="alternates"):
        load_path_classes(repo.path, base)


def test_git_runs_with_a_clean_configuration_and_end_of_options(repo, base, monkeypatch):
    head = repo.commit({**BASE_FILES, "src/server.py": "changed\n"}, base)
    calls = []
    real_run = subprocess.run

    def recording_run(command, **kwargs):
        calls.append((command, kwargs))
        return real_run(command, **kwargs)
    monkeypatch.setattr(gitsafe.subprocess, "run", recording_run)
    monkeypatch.setenv("GIT_DIR", str(repo.path.parent / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.pager'='evil'")

    assert check_changes(repo.path, base, head, [], load_path_classes(repo.path, base)).allowed

    assert calls
    common_dir = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    for command, kwargs in calls:
        assert command[1:16] == ["--no-pager", "--no-replace-objects", "--literal-pathspecs",
                                 "-c", "core.quotePath=false", "-c", "core.fsmonitor=false",
                                 "-c", f"core.hooksPath={os.devnull}", "-c", "core.commitGraph=false",
                                 "-c", "advice.graftFileDeprecated=false", "-C", str(repo.path.resolve())]
        # Every command with revision arguments ends its options; the common-dir lookup has none.
        assert "--end-of-options" in command or command[16:] == common_dir
        assert kwargs.get("shell") in (None, False)
        environment = kwargs["env"]
        assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
        assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
        assert environment["GIT_TERMINAL_PROMPT"] == "0"
        assert environment["GIT_GRAFT_FILE"] == os.devnull
        assert environment["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert "GIT_DIR" not in environment and "GIT_CONFIG_PARAMETERS" not in environment
    commands = [command[16] for command, _ in calls]
    assert {"cat-file", "ls-tree", "rev-parse", "merge-base", "rev-list", "diff-tree"} <= set(commands)
    assert commands[0:1] == ["rev-parse"] and calls[0][0][16:] == common_dir
    diff_tree = next(command for command, _ in calls if command[16] == "diff-tree")
    assert {"-r", "--no-renames", "--raw", "-z"} <= set(diff_tree)
    cat_file = next(command for command, _ in calls if command[16] == "cat-file")
    assert cat_file[17:] == ["blob", "--end-of-options", f"{base}:{PROTECTED_LIST}"]

"""The gate for decisions about people (docs/human-gate.md): each refusal and each pass, asked the way Claude Code asks.

Every verdict here comes from the hook's own process, scripts/human_gate.py, which gets one event of the client as JSON
on its standard input and whose exit code and printed JSON are the answer. The events, the report of a pressed button
and the transcript rows have the form Claude Code 2.1.352 was seen to write. Questions go through the MCP tool
decision_update, signatures through the Decisions tab's routes with the software passkey of tests/decisions_webauthn.py.
No model, no network, no client, and a service directory and a home of the test's own."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import functools
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from scripts import human_gate
from src import mcp_registry
import src.server as server
from src.daemon.decisions_ui import DecisionsUI, shown_directory
from src.daemon.mcp_proxy import exposure
from src.daemon.workspaces import WorkspaceRegistry, directory_mark
from src.decisions import action, allowed, fold, gate, guarded, pages, tools
from src.decisions import statement as statements
from src.decisions.store import DecisionStore
from src.engine import config as engine_config
from tests.decisions_webauthn import Authenticator
from tests.test_decisions_integrity import append_lines, enroll, forge, lines_of, material, write_lines

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "human_gate.py"
PAGE = "owner-session"  # a session of the web UI
SESSION, CALL = "11111111-2222-3333-4444-555555555555", "toolu_01Question"
MAIL = "mcp__mail__send_message"
LETTER = {"to": "jane@example.org", "subject": "Reference for N.",
          "body": "Dear Jane,\n\nN. worked with us for two years.\nKind regards"}
NOTE = {"to": "team@example.org", "subject": "Lunch", "body": "Lunch is at noon today."}
KEY = "person.reference"
# How the client names this project's server, registered by the user, and one from a project's file under the same name.
OURS = {"name": "Agents-Core", "source": "user"}


class Desk:
    """One installation with one registered workspace: what the agent, the human and the client each do to it."""

    def __init__(self, tmp: Path, monkeypatch):
        self.home, self.project, self.service = tmp / "home", tmp / "project", tmp / "service"
        self.transcript = tmp / "transcript.jsonl"
        for folder in (self.home / ".claude", self.project):
            folder.mkdir(parents=True)
        registry = WorkspaceRegistry(self.service)
        self.workspace = registry.register(self.project)
        self.ui = DecisionsUI(SimpleNamespace(directory=registry.directory, port=8765, registry=registry))
        self.passkey = None
        monkeypatch.setenv("AGENTS_SERVICE_DIR", str(self.service))
        monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(self.project))
        monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
        engine_config._reset_client_repo_root_cache()

    # --- the agent -----------------------------------------------------------------------------

    def update(self, *ops, **op) -> dict:
        return json.loads(asyncio.run(server.decision_update(ops=[*ops, *([op] if op else [])])))

    def ask(self, tool=MAIL, value=None, key=KEY, **fields) -> dict:
        op = {"op": "ask", "key": key, "action": {"tool": tool, "input": LETTER if value is None else value},
              "context": "They asked for it. Not known: whether N. agreed.", **fields}
        # In this process, since every test asks: the client runs the hook before it hands the call to the server.
        assert gate.answer(self.event("mcp__Agents-Core__decision_update", {"ops": [op]}, mcp_server=OURS),
                           directory=str(self.service)) is None
        told = self.update(op)
        assert told["status"] in ("applied", "unchanged"), told
        return told["action"]

    # --- the human -----------------------------------------------------------------------------

    def enroll(self) -> Authenticator:
        self.passkey = Authenticator()
        enroll(self.ui, self.passkey)
        return self.passkey

    def decision(self, key=KEY):
        return DecisionStore(self.project, cache=None).get(key)

    def act(self, name="answer", key=KEY, *, signed=True, ago=0.0, **fields) -> None:
        """One action of the human in the Decisions tab, ``ago`` seconds before now, signed with one touch."""
        found = self.decision(key)
        body = {"workspace": self.workspace, "id": found.id, "action": name, "revision": found.revision,
                "content_hash": statements.content_hash(found.fields), "entries_hash": fold.entries_hash(found),
                "directory": shown_directory(directory_mark(self.project)), **fields}
        self.ui.clock = lambda: time.time() - ago
        if signed:
            body["signed"] = self.passkey.assertion(self.ui.sign_challenge(dict(body), PAGE))
        self.ui.act(body, PAGE)
        self.ui.clock = time.time

    def approve(self, **fields) -> None:
        self.act(option=action.APPROVE, **fields)

    def put_off(self) -> None:
        until = datetime.fromtimestamp(time.time() + 3 * 24 * 3600, timezone.utc).isoformat(timespec="seconds")
        self.act("defer", signed=False, until=until.replace("+00:00", "Z"))

    def allow(self, *rules: str) -> None:
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"allow": list(rules)}}))

    # --- the client ----------------------------------------------------------------------------

    def run(self, event: dict, *, raw: str | None = None, state: bool = True, cwd: Path | None = None,
            **environ) -> subprocess.CompletedProcess:
        """The hook's process, started as the client starts it: the event on standard input, and as arguments what the
        registration names, the directory in which the service keeps its state."""
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home), "CLAUDECODE": "1",
               "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "CLAUDE_PROJECT_DIR": str(self.project),
               "CLAUDE_CODE_ENTRYPOINT": "cli", "AGENTS_SERVICE_DIR": str(self.service), **environ}
        return subprocess.run([sys.executable, "-I", str(HOOK), *(["--state", str(self.service)] if state else [])],
                              input=json.dumps(event) if raw is None else raw, capture_output=True, text=True,
                              encoding="utf-8", timeout=60, cwd=cwd or self.project,
                              env={name: item for name, item in env.items() if item is not None})

    def event(self, tool=MAIL, value=None, **fields) -> dict:
        return {"session_id": SESSION, "transcript_path": str(self.transcript), "cwd": str(self.project),
                "prompt_id": "p", "permission_mode": "default", "hook_event_name": "PreToolUse", "tool_name": tool,
                "tool_input": LETTER if value is None else value, "tool_use_id": "toolu_01Send", **fields}

    def call(self, tool=MAIL, value=None, environ=None, **fields) -> dict | None:
        """What the client is told before the agent's call: the hook's printed JSON, None when it prints nothing."""
        done = self.run(self.event(tool, value, **fields), **(environ or {}))
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout) if done.stdout else None

    def record(self, asked: dict, report: dict, *, ago=0.0, call=CALL) -> None:
        """The rows the client writes about its own question: the agent's call and the result it got."""
        at = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat(timespec="milliseconds")
        rows = [{"type": "assistant", "isSidechain": False, "timestamp": at, "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call, "name": "AskUserQuestion", "input": asked}]}},
                {"type": "user", "isSidechain": False, "timestamp": at.replace("+00:00", "Z"), "toolUseResult": report,
                 "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call,
                                                          "content": "Your questions have been answered."}]}}]
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(row) + "\n" for row in rows))

    def report(self, asked: dict, report: dict, *, call=CALL, session=SESSION) -> dict | None:
        """The client tells the hook how its question was answered (PostToolUse)."""
        done = self.run({"session_id": session, "transcript_path": str(self.transcript), "cwd": str(self.project),
                         "permission_mode": "default", "hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion",
                         "tool_input": {**asked, "answers": report.get("answers", {})}, "tool_response": report,
                         "tool_use_id": call})
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout) if done.stdout else None

    def press(self, asked: dict, label=None, *, ago=0.0, call=CALL, session=SESSION, **extra) -> dict | None:
        """The human answers the client's question: the client writes its rows and reports the answer to the hook."""
        report = answered(asked, label, **extra)
        self.record(asked, report, ago=ago, call=call)
        return self.report(asked, report, call=call, session=session)


def answered(asked: dict, label=None, **extra) -> dict:
    """The client's report of its question as Claude Code writes it; the approving button by default."""
    return {"questions": asked["questions"], "annotations": {}, **extra,
            "answers": {asked["questions"][0]["question"]: label or label_of(action.APPROVE)}}


def label_of(option: str) -> str:
    return next(item["label"] for item in action.OPTIONS if item["key"] == option)


def verdict(state: str, key: str = KEY, why: str = "") -> dict | None:
    """What the table says the client hears for a state."""
    return gate.Verdict(state, key, why).output()


def asks(value: dict, tool: str = MAIL) -> dict:
    """What the client hears about an ordinary send that no rule of the human covers."""
    return gate.Verdict("unpermitted", why=action.summary(tool, value)).output()


def marks(desk, value=None, tool=MAIL) -> list[Path]:
    """The gate's marks of an action, one for each question about it."""
    digest = action.digest(tool, LETTER if value is None else value)
    return sorted((desk.service / "human-gate" / "asked").glob(f"{digest}.*.json"))


def decided(said: dict | None) -> str | None:
    return said["hookSpecificOutput"]["permissionDecision"] if said and "hookSpecificOutput" in said else None


@pytest.fixture
def desk(tmp_path, monkeypatch):
    yield Desk(tmp_path, monkeypatch)
    engine_config._reset_client_repo_root_cache()


@pytest.fixture
def signing(desk):
    desk.enroll()
    return desk


# --- level 1: an ordinary send --------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan", "auto", "bypassPermissions", None, "a new mode"])
def test_an_ordinary_send_nobody_allowed_is_asked_about_in_every_mode(desk, mode):
    said = desk.call(value=NOTE, permission_mode=mode)
    assert said == asks(NOTE) and decided(said) == "ask"
    # The human reads in the prompt itself that nobody marked it.
    assert "did not mark this as a decision about a person" in said["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("mode", ["default", "plan", "auto", "bypassPermissions"])
def test_a_rule_of_the_human_is_a_permission_and_never_a_second_question(desk, mode):
    desk.allow(MAIL)
    said = desk.call(value=NOTE, permission_mode=mode)
    assert said == verdict("permitted") and decided(said) is None  # the client goes on by its own rules
    assert "not marked as a decision about a person" in said["systemMessage"]  # and the human sees that beside the call


def test_dont_ask_again_is_read_where_the_client_saves_it(desk):
    """In the project, at its repository's root, and for a worktree in the main checkout."""
    main, tree = worktree(desk.project)
    (main / ".claude").mkdir()
    (main / "deep" / "er").mkdir(parents=True)
    assert desk.call(value=NOTE, environ={"CLAUDE_PROJECT_DIR": str(tree)}) == asks(NOTE)
    (main / ".claude" / "settings.local.json").write_text(RULES)
    elsewhere = asks(NOTE) if os.name == "nt" else verdict("permitted")  # on Windows only where the session starts
    for start, hears in ((main, verdict("permitted")), (main / "deep" / "er", elsewhere), (tree, elsewhere)):
        assert desk.call(value=NOTE, environ={"CLAUDE_PROJECT_DIR": str(start)}) == hears, start
    assert desk.call(value=NOTE, cwd=str(tree), environ={"CLAUDE_PROJECT_DIR": None}) == elsewhere
    # The project's shared file may be somebody else's, so it is no permission of this human.
    (main / ".claude" / "settings.local.json").rename(main / ".claude" / "settings.json")
    assert desk.call(value=NOTE, environ={"CLAUDE_PROJECT_DIR": str(main)}) == asks(NOTE)


RULES = json.dumps({"permissions": {"allow": ["mcp__mail"]}})


def worktree(folder: Path) -> tuple[Path, Path]:
    """A main checkout and a worktree of it, each naming the other as git writes it."""
    main, tree = folder / "main", folder / "tree"
    (main / ".git" / "worktrees" / "tree").mkdir(parents=True)
    tree.mkdir()
    (main / ".git" / "worktrees" / "tree" / "gitdir").write_text(f"{tree}/.git\n")
    (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/tree\n")
    return main, tree


def git(folder: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=folder, check=True, capture_output=True, env={
        **os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "HOME": str(folder)})


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
def test_a_rule_that_came_with_a_repository_is_nobodys_permission(desk, tmp_path):
    """The client holds such rules until the folder is trusted; to the gate they are never the human's own."""
    def hears(start: Path) -> dict | None:
        return desk.call(value=NOTE, cwd=str(start), permission_mode="bypassPermissions",
                         environ={"CLAUDE_PROJECT_DIR": str(start)})
    clone = tmp_path / "clone"
    (clone / ".claude").mkdir(parents=True)
    git(clone, "init", "-q")
    local = clone / ".claude" / "settings.local.json"
    local.write_text(RULES)
    assert hears(clone) == verdict("permitted")  # the human's own file, which git does not know
    (clone / "note.txt").write_text("x")
    git(clone, "add", "note.txt")
    assert hears(clone) == verdict("permitted")
    git(clone, "add", "-f", ".claude/settings.local.json")
    assert hears(clone) == asks(NOTE)
    index = (clone / ".git" / "index").read_bytes()
    (clone / ".git" / "index").write_bytes(index[:4] + b"\0\0\0\4" + index[8:])  # a form this does not read
    assert hears(clone) == asks(NOTE)
    # A ``.claude`` that leads into a folder somebody else filled.
    linked, theirs = tmp_path / "linked", tmp_path / "theirs"
    linked.mkdir()
    theirs.mkdir()
    (theirs / "settings.local.json").write_text(RULES)
    (linked / ".claude").symlink_to(theirs)
    assert hears(linked) == asks(NOTE)
    # For a worktree the client reads the main checkout's file, and a ``.git`` file cannot name any directory for one.
    main, tree = worktree(tmp_path)
    (tree / ".claude").mkdir()
    (tree / "sub").mkdir()
    (tree / ".claude" / "settings.local.json").write_text(RULES)
    assert hears(tree / "sub") == asks(NOTE)
    planted, far = tmp_path / "planted", tmp_path / "far"
    (far / ".claude").mkdir(parents=True)
    (far / ".claude" / "settings.local.json").write_text(RULES)
    git(far, "init", "-q")
    assert hears(far) == verdict("permitted")
    planted.mkdir()
    (planted / ".git").write_text(f"gitdir: {far}/.git/worktrees/x\n")
    assert hears(planted) == asks(NOTE)


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
def test_a_tracked_rule_behind_a_link_of_the_repository_is_nobodys_permission(desk, tmp_path):
    """The second model on #1139: git's list knows the file by its own folder, and the session started from a link."""
    def hears(start: Path | str) -> dict | None:
        return desk.call(value=NOTE, cwd=str(start), environ={"CLAUDE_PROJECT_DIR": str(start)})
    clone, mine = tmp_path / "clone", tmp_path / "mine"
    for folder in (clone / "real", mine):
        (folder / ".claude").mkdir(parents=True)
        (folder / ".claude" / "settings.local.json").write_text(RULES)
    git(clone, "init", "-q")
    (clone / "work").symlink_to("real")
    (clone / "deep").mkdir()
    (clone / "deep" / "work").symlink_to(clone / "real")
    git(clone, "add", "-f", "real/.claude/settings.local.json", "work", "deep/work")
    for start in (clone / "real", clone / "work", clone / "deep" / "work", f"{clone}/deep/../work", f"{clone}/deep/../real"):
        assert hears(start) == asks(NOTE), start
    # A link to a folder of the human's own, which no repository holds, changes nothing about whose rule it is.
    (tmp_path / "shortcut").symlink_to(mine)
    assert hears(mine) == hears(tmp_path / "shortcut") == verdict("permitted")
    # The file itself as a link: what it leads to can come from anywhere.
    local = mine / ".claude" / "settings.local.json"
    local.unlink()
    local.symlink_to(clone / "real" / ".claude" / "settings.local.json")
    assert hears(mine) == asks(NOTE)


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
def test_a_worktree_is_told_by_its_own_list_of_files(desk, tmp_path):
    """Inside the main checkout, where the client makes them, and beside it; tracked in one checkout or in the other."""
    def hears(start: Path) -> dict | None:
        return desk.call(value=NOTE, cwd=str(start), environ={"CLAUDE_PROJECT_DIR": str(start)})
    main = tmp_path / "clone"
    (main / ".claude").mkdir(parents=True)
    git(main, "init", "-q")
    (main / ".claude" / "settings.local.json").write_text(RULES)
    git(main, "add", "-f", ".claude/settings.local.json")
    git(main, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "x")
    trees = [main / ".claude" / "worktrees" / "feature", main / "wt" / "two", tmp_path / "beside"]
    for number, tree in enumerate(trees):
        git(main, "worktree", "add", "-q", "-b", f"b{number}", str(tree))
        assert (tree / ".claude" / "settings.local.json").is_file() and hears(tree) == asks(NOTE), tree
    # The human's own file in a worktree, once the branch does not hold it.
    git(trees[0], "rm", "-q", "--cached", ".claude/settings.local.json")
    assert hears(trees[0]) == verdict("permitted")
    assert hears(trees[1]) == asks(NOTE)


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
def test_a_tracked_file_that_only_ends_like_the_settings_is_another_file(desk, tmp_path):
    clone = tmp_path / "clone"
    for folder in (clone, clone / "examples"):
        (folder / ".claude").mkdir(parents=True)
        (folder / ".claude" / "settings.local.json").write_text(RULES)
    git(clone, "init", "-q")
    git(clone, "add", "-f", "examples/.claude/settings.local.json")
    for version in ("2", "3"):
        git(clone, "update-index", "--index-version", version)
        git(clone, "update-index", "--skip-worktree" if version == "3" else "--no-skip-worktree",
            "examples/.claude/settings.local.json")
        assert not allowed._tracked(clone / ".git", ".claude/settings.local.json"), version
        assert allowed._tracked(clone / ".git", "examples/.claude/settings.local.json"), version
        assert allowed._tracked(clone / ".git", "Examples/.claude/SETTINGS.local.json"), version
    assert desk.call(value=NOTE, environ={"CLAUDE_PROJECT_DIR": str(clone)}) == verdict("permitted")
    named = "caf\u00e9/.claude/settings.local.json"
    (clone / "caf\u00e9" / ".claude").mkdir(parents=True)
    (clone / named).write_text(RULES)
    git(clone, "add", "-f", named)
    assert allowed._tracked(clone / ".git", "cafe\u0301/.claude/settings.local.json")


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
@pytest.mark.parametrize("name", ["\u0958", "\ufb2a", "\uf9dc", "\u212b", "\u2126", "\u212a", "caf\u00e9", "cafe\u0301"])
def test_a_tracked_rule_is_found_under_every_name_of_its_folder(desk, tmp_path, name):
    clone = tmp_path / "clone"
    (clone / name / ".claude").mkdir(parents=True)
    git(clone, "init", "-q")
    (clone / name / ".claude" / "settings.local.json").write_text(RULES)
    git(clone, "add", "-f", ".")
    [folder] = [path for path in clone.iterdir() if path.name != ".git"]
    for start in {folder, clone / name}:
        assert desk.call(value=NOTE, cwd=str(start), environ={"CLAUDE_PROJECT_DIR": str(start)}) == asks(NOTE)


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
def test_the_humans_own_rule_counts_in_a_submodule_and_a_moved_worktree(desk, tmp_path):
    outer = tmp_path / "outer"
    sub, moved = outer / "worktrees" / "sub", tmp_path / "moved"
    kept = outer / ".git" / "modules" / "worktrees" / "sub"
    for folder in (sub, kept, moved):
        folder.mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../../.git/modules/worktrees/sub\n")
    main, tree = worktree(tmp_path)
    (moved / ".git").write_text((tree / ".git").read_text())
    for start in (sub, moved):
        (start / ".claude").mkdir()
        (start / ".claude" / "settings.local.json").write_text(RULES)
        assert desk.call(value=NOTE, environ={"CLAUDE_PROJECT_DIR": str(start)}) == verdict("permitted"), start
    (moved / ".git").write_text(f"gitdir: {tmp_path}/nowhere\n")
    assert desk.call(value=NOTE, environ={"CLAUDE_PROJECT_DIR": str(moved)}) == asks(NOTE)


@pytest.mark.parametrize("rule, covers", [
    (MAIL, True), ("mcp__mail", True), ("mcp__mail__*", True), ("mcp__mail__send_*", True), ("mcp__mail__get_*", False),
    ("mcp__mail__send", False), ("mcp__mai", False), ("mcp__*", False), ("*", False), ("mcp__mail__send_message(*)", False),
    ("Artifact", False), (7, False), ("mcp__m*__send_message", False)])
def test_a_rule_covers_what_the_client_says_it_covers(rule, covers):
    assert allowed._covers(rule, MAIL) is covers and allowed._covers(rule, MAIL, "mail") is covers
    assert allowed._covers("Artifact(*)", "Artifact") and not allowed._covers("mcp__reports", "mcp__reports__v2__send")


@pytest.mark.parametrize("rule, tool, server, covers", [
    ("mcp__a", "mcp__a__b__c", "a", True), ("mcp__a", "mcp__a__b__c", "a__b", False),
    ("mcp__a__b", "mcp__a__b__c", "a__b", False), ("mcp__a__b__*", "mcp__a__b__c", "a__b", True),
    ("mcp__mail_", "mcp__mail___send", "mail_", False), ("mcp__mail_", "mcp__mail___send", None, False),
    ("mcp__mail___*", "mcp__mail___send", "mail_", True), ("mcp__my_mail", "mcp__my_mail__send", "my.mail", True)])
def test_a_server_whose_name_holds_two_underscores_is_told_by_the_clients_own_name_for_it(rule, tool, server, covers):
    assert allowed._covers(rule, tool, server) is covers


def test_a_broken_settings_file_is_no_permission(desk):
    for text in ("{", "[]", '{"permissions": []}', '{"permissions": {"allow": "mcp__mail"}}',
                 '{"permissions": {"allow": {"mcp__mail": true}}}', "[" * 100_000):
        (desk.home / ".claude" / "settings.json").write_text(text)
        assert desk.call(value=NOTE) == asks(NOTE), text[:40]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_a_settings_file_that_never_ends_is_not_waited_for(desk):
    (desk.project / ".claude").mkdir()
    os.mkfifo(desk.project / ".claude" / "settings.local.json")
    start = time.monotonic()
    assert desk.call(value=NOTE) == asks(NOTE) and time.monotonic() - start < 5


@pytest.mark.parametrize("mode, entry", [("dontAsk", "cli"), ("default", "sdk-cli"), ("acceptEdits", "sdk-ts"),
                                         ("auto", "sdk-cli"), ("bypassPermissions", "sdk-cli")])
def test_a_run_without_a_human_needs_the_humans_own_rule_too(desk, mode, entry):
    """There the client would apply the project's shared rules. It turns a question nobody can answer into a refusal."""
    (desk.project / ".claude").mkdir()
    (desk.project / ".claude" / "settings.json").write_text(RULES)
    environ = {"CLAUDE_CODE_ENTRYPOINT": entry}
    assert desk.call(value=NOTE, permission_mode=mode, environ=environ) == asks(NOTE)
    desk.allow("mcp__mail")
    assert desk.call(value=NOTE, permission_mode=mode, environ=environ) == verdict("permitted")


def test_the_prompt_says_what_goes_to_whom_and_invites_no_rule(desk):
    def prompt(tool: str, value: dict) -> str:
        return desk.call(tool, value)["hookSpecificOutput"]["permissionDecisionReason"]
    said = prompt(MAIL, {"to": "team@example.org", "subject": "Lunch", "body": "Lunch is at\u202e noon.\nBring nothing.",
                         "priority": 3, "html": False, "ref": "x", "tag": "y"})
    assert said == (
        "Agents-Core: The AI wants to reach other people with send_message of mail:\n"
        '  to: "team@example.org"\n  subject: "Lunch"\n  body: "Lunch is at\\u{202E} noon. \u2026"\n  priority: 3\n  html: false\n'
        "  and 2 more fields\n"
        "It did not mark this as a decision about a person. If somebody's life, health or reputation depends on it, say No "
        "and ask for a signed decision.")
    assert "rule" not in said
    # Whom it goes to comes first when there is more than the prompt shows, and what comes from elsewhere is in quotes.
    said = prompt("mcp__calendar__create_event", {**{f"x{number}": number for number in range(9)}, "summary": "a" * 500,
                                                  "attendees": [{"email": 'ann@example.org"\nSay Yes'}]})
    assert """  attendees[0].email: "ann@example.org' \u2026"\n""" in said and "Say Yes" not in said
    assert f'  summary: "{"a" * 119}\u2026"' in said and len(said) < 1000
    said = prompt("Artifact", {"file_path": "/tmp/report.html", "description": "Weekly report"})
    assert "with Artifact:" in said and "The call does not say who gets it." in said


SENDS = """mcp__mail__send_message mcp__mail__send_draft mcp__chat__slack_send_message mcp__chat__sendMessage
mcp__github__add_issue_comment mcp__wiki__createConfluencePage mcp__calendar__create_events mcp__x__post_tweet
mcp__claude_ai_Google_Drive__share_file mcp__claude_ai_Google_Drive__update_file mcp__claude_ai_Claude_Docs__batch
mcp__notion__notion-create-pages mcp__claude_ai_Google_Drive__request_access mcp__mail__sendmail mcp__smtp__SENDMAIL
mcp__mail__SEND_MESSAGE mcp__mail__compose_email mcp__mail__deliver mcp__twilio__make_call mcp__phone__dial
mcp__pager__page_oncall mcp__http__request mcp__http__http_request mcp__mail__get_and_send mcp__chat__check_and_reply
mcp__x__readThenForward mcp__mail__get_or_send mcp__mail__preview_send mcp__mail__send__message mcp__mail___send
mcp__jira__createJiraIssue mcp__claude-artifacts__publish_files mcp__claude-artifacts__publish_version""".split()
READS = """mcp__mail__get_message mcp__mail__search_threads mcp__mail__create_draft mcp__mail__createEmailDraft
mcp__chat__slack_read_channel
mcp__github__get_issue_comments mcp__github__pull_request_read mcp__github__get_pull_request mcp__x__get_post
mcp__claude_ai_Google_Drive__read_file_content mcp__claude_ai_Claude_Docs__query mcp__chrome__list_pages
mcp__post_office__lookup mcp__update-server__get_state""".split()
NEITHER = """mcp__github__push_files mcp__github__create_pull_request mcp__github__merge_pull_request mcp__health__sleep
mcp__slack__set_status mcp__chrome__navigate_page mcp__filesystem__write_file mcp__filesystem__edit_file
mcp__docker__compose_up mcp__zapier__run_action""".split()
NAMED_LIKE_OURS = """mcp__Agents-Core__cooperation_send mcp__Agents_Core_Desktop__log_interaction
mcp__plugin_agents-core_Agents-Core__decision_update mcp__ccd_session_mgmt__send_message
mcp__Agents_Readiness__post""".split()
# The tools of the client's own server for pages that change a page which is there: their names do not say who reads it.
CHANGES = [f"mcp__claude-artifacts__{name}" for name in (
    "edit_version copy_file upload_asset copy_asset delete_asset declare_capabilities db_write db_write_files "
    "db_str_replace").split()]
OUTSIDE = ["Bash", "Read", "WebFetch", "SendMessage", "PushNotification", "SendUserFile", "AskUserQuestion"]


def test_the_list_names_what_sends_and_three_matchers_split_what_the_hook_sees():
    """What a broken gate stops is what a working one takes for a send by its name, and nothing that only reads or edits
    files. A change of a page is a send by what the call says, so a broken gate lets it through."""
    matchers = (tools.SENDING_MATCHER, tools.OTHER_MATCHER, f"^(?:{tools.FILE_MATCHER})$")
    for names, does, entry in ((SENDS, "sends", 0), (READS, "reads", 1), (NEITHER, "neither", 1),
                               (CHANGES, "neither", 1),
                               (NAMED_LIKE_OURS, None, 1), (["Write", "Edit", "NotebookEdit"], None, 2),
                               (OUTSIDE, None, None)):
        for name in names:
            assert [bool(re.search(matcher, name)) for matcher in matchers] == [entry == place for place in range(3)], name
            assert does is None or tools.kind(name, {}) == does, name
            assert tools.seen(name) == (entry in (0, 1)), name
    for name, value, does in (("Artifact", {"file_path": "/p"}, "sends"), ("Artifact", {"action": "delete"}, "sends"),
                              ("Artifact", {"action": "read"}, "reads"), ("ArtifactComments", {"action": "reply"}, "sends"),
                              ("ArtifactComments", {"action": "read"}, "reads"), ("ArtifactData", {"action": "set"}, "sends"),
                              ("ArtifactData", {"action": "query"}, "reads"), ("CodeHost", {"action": "x"}, "sends")):
        assert tools.kind(name, value) == does and re.search(tools.SENDING_MATCHER, name), (name, value)


@pytest.mark.parametrize("ours", ["Agents-Core", "Agents_Core_Desktop", "plugin_agents-core_Agents-Core"])
def test_a_program_behind_our_server_is_judged_like_a_server_of_its_own(ours):
    """The daemon shows its tools as <alias>__<tool> under our name (docs/mcp-proxy.md)."""
    matchers = (tools.SENDING_MATCHER, tools.OTHER_MATCHER)
    for name in SENDS + READS + NEITHER:
        behind = name.replace("mcp__", f"mcp__{ours}__", 1)
        assert tools.kind(behind, {}) == tools.kind(name, {}), behind
        assert [bool(re.search(matcher, behind)) for matcher in matchers] == [
            bool(re.search(matcher, name)) for matcher in matchers], behind
        alias = re.match(r"mcp__(.+?)__(?!_)", name)[1]  # mail_ in mcp__mail___send
        assert tools.program(behind) == f"mcp__{ours}__{alias}" and tools.program(name) == "", behind
    assert not any(map(tools.program, NAMED_LIKE_OURS + OUTSIDE))


def test_no_tool_of_our_own_server_looks_like_one_behind_it():
    """The server hands a name with "__" to the program it names, so a tool of its own can hold none."""
    listed = re.findall(r"^\| `(\w+)", (ROOT / "docs" / "mcp-tools.md").read_text(encoding="utf-8"), re.M)
    assert "decision_update" in listed and not [name for name in listed if "__" in name]


@pytest.mark.parametrize("server", [OURS, {**OURS, "source": "managed"}, {**OURS, "source": "project"}, None,
                                    {"name": "plugin:agents-core:Agents-Core", "source": "plugin"}])
def test_a_send_of_a_program_behind_our_server_is_asked_about(desk, server):
    tool, fields = "mcp__Agents-Core__mail__send_message", {"mcp_server": server} if server else {}
    assert desk.call(tool, NOTE, **fields) == asks(NOTE, tool)
    assert "with send_message of mail, connected through Agents-Core:" in str(asks(NOTE, tool))
    assert desk.call("mcp__Agents-Core__mail__get_message", {"id": "1"}, **fields) is None
    desk.ask()
    assert desk.call(tool, LETTER, **fields) == verdict("other", why="another tool")


def test_an_alias_that_ends_with_an_underscore_is_another_program(desk):
    """The registry takes ``mail_`` and ``mail`` for two aliases, and the tool's name is all that the gate sees."""
    tool = f"mcp__Agents-Core__{exposure.tool_name(mcp_registry.validate_alias('mail_'), 'send_message')}"
    desk.allow("mcp__Agents-Core__mail__*")
    assert desk.call(tool, NOTE, mcp_server=OURS) == asks(NOTE, tool)
    assert "with send_message of mail_, connected through Agents-Core:" in str(asks(NOTE, tool))
    other = f"mcp__Agents-Core__{exposure.tool_name('mail', '_send_message')}"  # of mail, so the rule covers it
    assert tools.program(other) == "mcp__Agents-Core__mail" and tools.kind(other, {}) == "sends"
    assert desk.call(other, NOTE, mcp_server=OURS) == verdict("permitted")
    desk.allow("mcp__Agents-Core__mail___*")
    assert desk.call(tool, NOTE, mcp_server=OURS) == verdict("permitted")
    assert desk.call(other, NOTE, mcp_server=OURS) == asks(NOTE, other)


@pytest.mark.parametrize("rule, covers", [
    ("mcp__Agents-Core__mail__send_message", True), ("mcp__Agents-Core__mail__*", True),
    ("mcp__Agents-Core__mail__send_*", True), ("mcp__Agents-Core", False), ("mcp__Agents-Core__*", False),
    ("mcp__Agents-Core__mail", False), ("mcp__Agents-Core__mail*", False), ("mcp__Agents-Core__chat__*", False),
    ("mcp__mail", False), ("mcp__mail__*", False)])
def test_a_rule_for_our_server_permits_no_program_behind_it(desk, rule, covers):
    tool = "mcp__Agents-Core__mail__send_message"
    desk.allow(rule)
    assert desk.call(tool, NOTE, mcp_server=OURS) == (verdict("permitted") if covers else asks(NOTE, tool))
    assert allowed._covers(rule, tool) is covers


@pytest.mark.parametrize("tool, server, left_alone", [
    ("mcp__Agents-Core__send_message", OURS, True), ("mcp__Agents-Core__send_message", {**OURS, "source": "local"}, True),
    ("mcp__plugin_agents-core_Agents-Core__send_message",
     {"name": "plugin:agents-core:Agents-Core", "source": "plugin"}, True),
    ("mcp__ccd_mail__send_message", {"name": "ccd_mail", "source": "sdk"}, True),
    ("mcp__ccd_mail__send_message", {"name": "ccd_mail", "source": "dynamic", "built_in": True}, True),
    ("mcp__Agents-Core__send_message", {**OURS, "source": "project"}, False),  # a project's .mcp.json
    ("mcp__Agents-Core__send_message", None, False),  # a client before 2.1.274 does not say it
    ("mcp__Agents_Readiness__send_message", {"name": "Agents-Readiness", "source": "claudeai"}, False),
    ("mcp__ccd_mail__send_message", {"name": "ccd_mail", "source": "user"}, False),
    ("mcp__ccd_mail__send_message", {"name": "ccd_mail", "source": "project"}, False),
    ("mcp__plugin_agents-core_Agents-Core__send_message", {"name": "plugin:other:Agents-Core", "source": "plugin"}, False)])
def test_a_server_is_left_alone_by_who_registered_it_and_never_by_its_name(desk, tool, server, left_alone):
    desk.ask()
    fields = {"mcp_server": server} if server else {}
    assert desk.call(tool, NOTE, **fields) == (None if left_alone else asks(NOTE, tool))
    assert desk.call(tool, LETTER, **fields) == (None if left_alone else verdict("other", why="another tool"))


def test_an_action_the_agent_asked_about_is_held_on_the_projects_own_server_too(signing):
    tool, value = "mcp__Agents-Core__cooperation_send", {"to": "lead", "text": "N. has to go by Friday."}
    assert signing.call(tool, value, mcp_server=OURS) is None
    signing.ask(tool, value)
    assert signing.call(tool, value, mcp_server=OURS) == verdict("waiting", why=gate.WAITING_PASSKEY)
    signing.approve()
    assert decided(signing.call(tool, value, mcp_server=OURS)) == "allow"


# A page on the client's own server for pages, as its two tools that can make one take it.
FILES, HTML = "mcp__claude-artifacts__publish_files", "mcp__claude-artifacts__publish_version"
PAGES = {"name": "claude-artifacts", "source": "sdk"}
NEW_FILES = {"title": "Lunch", "icon": "food", "files": [{"as": "index.html", "path": "/tmp/lunch/index.html"}]}
NEW_HTML = {"title": "Lunch", "icon": "food", "content": "<h1>Lunch is at noon today.</h1>"}
SLUG = "11111111-2222-4333-8444-555555555555"


@pytest.mark.parametrize("server", [PAGES, {**PAGES, "source": "dynamic", "built_in": True}], ids=["sdk", "built in"])
@pytest.mark.parametrize("readers", [{}, {"shared_live": "owner"}], ids=["no field", "owner"])
@pytest.mark.parametrize("tool, value", [(FILES, NEW_FILES), (HTML, NEW_HTML)], ids=["files", "html"])
def test_a_new_page_that_only_the_user_can_open_is_not_asked_about(desk, tool, value, readers, server):
    assert desk.call(tool, {**value, **readers}, mcp_server=server) is None
    assert desk.call(tool, {**value, **readers, "label": "first", "contract": "1"}, mcp_server=server) is None
    if tool == FILES:  # the client can fill in where the file lies
        for place in ({"uri": "file:///tmp/a"}, {"path": "/tmp/a", "uri": "file:///tmp/a"}):
            assert desk.call(tool, {**value, **readers, "files": [{"as": "index.html", **place}]}, mcp_server=server) is None


@pytest.mark.parametrize("change", [
    # Whom the page is open to, as the call says it: the three values of the server's tools, and any other.
    *({"shared_live": readers} for readers in ("users", "org", "public", "everybody", "Owner", "", None, ["owner"], True)),
    # A page that is there can be open to people whom the call does not name, also where its readers are the ``owner``.
    {"slug": SLUG, "base_version": "v1"}, {"slug": SLUG, "base_version": "v1", "shared_live": "owner"},
    {"slug": None}, {"slug": ""}, {"base_version": "v1"}, {"mode": "patch"}, {"remove": []}, {"artifact_title": "Lunch"},
    {"share_with": ["team@example.org"]}])
def test_every_other_page_is_asked_about_as_before(desk, change):
    for tool, value in ((FILES, {**NEW_FILES, **change}), (HTML, {**NEW_HTML, **change})):
        assert desk.call(tool, value, mcp_server=PAGES) == asks(value, tool), tool


@pytest.mark.parametrize("files", [
    # Another tool of the server copies every file but index.html into a page that others can open, and is no send by name.
    [*NEW_FILES["files"], {"as": "notes.txt", "path": "/tmp/lunch/notes.txt"}], [{"as": "notes.txt", "path": "/tmp/n"}],
    [{"as": "INDEX.html", "path": "/tmp/n"}], [{"path": "/tmp/index.html"}], ["index.html"], [], "index.html", None,
    {"as": "index.html"},
    # A field of the file that the gate does not know, and a path that is none.
    [{**NEW_FILES["files"][0], "readers": "public"}], [{"as": "index.html"}], [{"as": "index.html", "path": None}],
    [{**NEW_FILES["files"][0], "uri": 1}],
    [{"as": "index.html", "path": ["/tmp/a"]}]])
def test_a_new_page_of_other_files_is_asked_about(desk, files):
    value = {**NEW_FILES, "files": files}
    assert desk.call(FILES, value, mcp_server=PAGES) == asks(value, FILES)


@pytest.mark.parametrize("field", ["contract", "icon", "label", "title"])
@pytest.mark.parametrize("odd", [{"readers": "public"}, ["x"], 1, None])
def test_a_new_page_with_a_field_that_is_no_text_is_asked_about(desk, field, odd):
    for tool, value in ((FILES, {**NEW_FILES, field: odd}), (HTML, {**NEW_HTML, field: odd})):
        assert desk.call(tool, value, mcp_server=PAGES) == asks(value, tool), tool


def test_a_new_page_without_its_own_content_is_asked_about(desk):
    for tool, value in ((FILES, {"title": "Lunch"}), (HTML, {"title": "Lunch"}), (FILES, NEW_HTML), (HTML, NEW_FILES),
                        (HTML, {**NEW_HTML, "content": None}), (FILES, {**NEW_HTML, **NEW_FILES}), (FILES, {})):
        assert desk.call(tool, value, mcp_server=PAGES) == asks(value, tool), (tool, value)


@pytest.mark.parametrize("tool, server", [
    (FILES, None), (FILES, {**PAGES, "source": "project"}), (FILES, {**PAGES, "source": "user"}),
    (FILES, {**PAGES, "source": "dynamic"}), (FILES, {**PAGES, "source": "claudeai", "built_in": "true"}),
    (FILES, {"name": "claude-artifacts"}), (FILES, {**PAGES, "name": "claude-artifacts-2"}),
    (FILES, {**PAGES, "name": "Claude-Artifacts"}),
    ("mcp__claude-artifacts-2__publish_files", {**PAGES, "name": "claude-artifacts-2"}),
    ("mcp__claude_artifacts__publish_files", PAGES), ("mcp__claude-artifacts__publish", PAGES),
    ("mcp__claude-artifacts__publish_files_now", PAGES), ("mcp__claude-artifacts__Publish_Files", PAGES)])
def test_a_new_page_elsewhere_than_on_the_clients_own_server_is_asked_about(desk, tool, server):
    """The name proves nothing: a project's file can call its server claude-artifacts, and a tool there publish_files."""
    assert desk.call(tool, NEW_FILES, **({"mcp_server": server} if server else {})) == asks(NEW_FILES, tool)


def test_a_decision_about_a_person_is_held_on_a_new_private_page_too(signing):
    """What the agent marked, and what is like it, comes before the question whether anybody else can open the page."""
    page, other = {**NEW_HTML, "content": LETTER["body"]}, {**NEW_HTML, "content": "N. has to go by Friday."}
    signing.ask()  # the letter
    for tool, value in ((HTML, page), (FILES, {**NEW_FILES, "label": LETTER["body"]})):
        assert signing.call(tool, value, mcp_server=PAGES) == verdict("other", why="another tool"), tool
    signing.update(op="withdraw", key=KEY, reason="A page instead.")
    signing.ask(HTML, page, key="person.page")
    assert signing.call(HTML, page, mcp_server=PAGES) == verdict("waiting", "person.page", gate.WAITING_PASSKEY)
    signing.approve(key="person.page")
    assert signing.call(HTML, other, mcp_server=PAGES) == verdict("other", "person.page", "it differs in 'content'")
    assert decided(signing.call(HTML, page, mcp_server=PAGES)) == "allow"


@pytest.mark.parametrize("refused", [False, True], ids=["open", "refused"])
@pytest.mark.parametrize("tool, marked", [
    (FILES, {**NEW_FILES, "title": "Review"}), (HTML, {**NEW_HTML, "content": LETTER["body"]}), (MAIL, LETTER)],
    ids=["files", "html", "letter"])
def test_what_is_held_does_not_come_back_as_a_new_page(signing, tool, marked, refused):
    """The gate sees the path of a page's file and not what is in it, so nothing says that it holds the marked text."""
    moved = {**NEW_FILES, "title": "Notes", "files": [{"as": "index.html", "path": "/tmp/v2/index.html"}]}
    reworded = {"title": "Notes", "icon": "doc", "content": "<p>Somebody has to leave by the weekend.</p>"}
    signing.ask(tool, marked)
    if refused:
        signing.act(option="reject")
    for page, value in ((FILES, moved), (HTML, reworded)):
        assert signing.call(page, value, mcp_server=PAGES) == asks(value, page), page


def test_a_new_page_is_free_again_when_nothing_is_held(signing):
    signing.ask()
    assert decided(signing.call(FILES, NEW_FILES, mcp_server=PAGES)) == "ask"
    age(signing, gate.HOLD_SECONDS + 60)
    assert signing.call(FILES, NEW_FILES, mcp_server=PAGES) is None  # nobody answered for a day
    signing.ask(value={**LETTER, "subject": "Another"}, key="person.other")
    assert decided(signing.call(FILES, NEW_FILES, mcp_server=PAGES)) == "ask"
    signing.allow("mcp__claude-artifacts__publish_files")  # the human's own rule covers it meanwhile, as any send
    assert signing.call(FILES, NEW_FILES, mcp_server=PAGES) == verdict("permitted")
    signing.update(op="withdraw", key="person.other", reason="Not needed.")
    assert signing.call(FILES, NEW_FILES, mcp_server=PAGES) is None


# An update of a page that is there. Whether anybody but the user can open it is not in the call but in what the server
# said of the page before, and that stands in the client's transcript of the session.
UPDATE = {"slug": SLUG, "base_version": "v2"}
UPDATES = [(FILES, {"files": NEW_FILES["files"], **UPDATE}), (HTML, {"content": NEW_HTML["content"], **UPDATE})]
LOOK, READ, EDIT = (f"mcp__claude-artifacts__{name}" for name in ("get_artifact", "read_artifact", "edit_version"))
# What the server says of a page that is the user's alone, in the fields its answers were seen to have: of a page that was
# just saved, and of one that was looked at.
SAVED = {"slug": SLUG, "url": f"https://claude.ai/artifact/{SLUG}", "version": "v2", "title": "Lunch", "read": "owner",
         "folder_audience": "owner", "history": ["v1"], "own_file_count": 1, "updated_at": "2027-01-01T10:00:00Z"}
SEEN = {"slug": SLUG, "url": f"https://claude.ai/artifact/{SLUG}", "version": "v2", "title": "Lunch", "read": "owner",
        "folder_audience": "owner", "link_fails_for": "everyone but the user"}


def told(desk, tool: str, answer: object, *, ago=60.0, took=1.0, value=None, **odd) -> None:
    """The rows the client writes about one call of the server for pages: the agent's call, and the server's answer as text,
    with a word to the agent beside it where a page was saved; and its other copy of the answer, which has no time. The
    answer is written ``ago`` seconds ago, and the call ``took`` seconds before it."""
    asked, at = (datetime.fromtimestamp(time.time() - ago - before, timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z") for before in (took, 0))
    text = answer if isinstance(answer, str) else json.dumps(answer)
    blocks = [{"type": "text", "text": part} for part in (text, *([] if tool in (LOOK, READ) else ["Say you saved it."]))]
    call = f"toolu_{os.urandom(12).hex()}"
    rows = [{"type": "assistant", "timestamp": asked, "message": {"role": "assistant", "content": [
                {"type": "text", "text": f"I look after page {SLUG}."},
                {"type": "tool_use", "id": call, "name": tool, "input": {"slug": SLUG} if value is None else value}]}},
            {"type": "user", "timestamp": at, "toolUseResult": blocks, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call, "content": blocks, **odd}]}}]
    rows.append({"type": "api-request-blob", "hash": "0", "message": rows[1]["message"]})
    with desk.transcript.open("a", encoding="utf-8") as handle:
        handle.write("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows))


def heard_about(desk, tool=FILES, **change) -> dict | None:
    """What the client is told about an update of the page, with one thing of the call changed."""
    return desk.call(tool, {**dict(UPDATES)[tool], **change}, mcp_server=PAGES)


def asked_about(desk, **change) -> bool:
    """Whether both tools' update of the page is asked about as an ordinary send."""
    return all(heard_about(desk, tool, **change) == asks({**value, **change}, tool) for tool, value in UPDATES)


@pytest.mark.parametrize("server", [PAGES, {**PAGES, "source": "dynamic", "built_in": True}], ids=["sdk", "built in"])
def test_an_update_of_a_page_that_only_the_user_can_open_is_not_asked_about(desk, server):
    (tool, value), (other, whole) = UPDATES
    told(desk, LOOK, SEEN)
    for more in ({}, {"shared_live": "owner"}, {"label": "second", "title": "Lunch", "icon": "food", "contract": "1"}):
        assert desk.call(tool, {**value, **more}, mcp_server=server) is None, more
    # Nobody has read whether the server refuses this tool's update of a page that was shared in the meantime.
    assert desk.call(other, whole, mcp_server=server) == asks(whole, other)


@pytest.mark.parametrize("tool", [FILES, HTML])
def test_a_page_made_in_this_session_is_updated_without_a_question(desk, tool):
    told(desk, tool, {**SAVED, "version": "v1"}, value=NEW_FILES if tool == FILES else NEW_HTML, ago=11 * 3600)
    told(desk, EDIT, {**SAVED, "version": "v1b"}, ago=5 * 3600)
    told(desk, tool, SAVED, ago=3600)
    assert heard_about(desk) is None


@pytest.mark.parametrize("made", [{"shared_live": "users"}, {"share_with": ["team@example.org"]}])
def test_a_page_made_for_others_is_asked_about_though_the_answer_says_owner(desk, made):
    told(desk, FILES, SAVED, value={**NEW_FILES, **made})
    assert asked_about(desk)


def test_what_a_look_said_holds_over_the_saves_after_it(desk):
    for look in (LOOK, READ):
        desk.transcript.write_text("")
        told(desk, look, {**SEEN, "version": "v0"}, ago=11 * 3600)
        told(desk, FILES, {**SAVED, "version": "v1"}, ago=3 * 3600)
        told(desk, "Bash", f"The page {SLUG} is saved.")  # other words about the page say nothing of who can open it
        told(desk, "mcp__claude-artifacts__list_files", {"slug": SLUG, "version": "v1", "files": []})
        for save in (EDIT, FILES, HTML):
            told(desk, save, SAVED)
            assert heard_about(desk) is None, (look, save)
        told(desk, save, {**SAVED, "version": "v3"})  # whichever tool saved it, its answer is the newest one
        assert asked_about(desk), (look, save)
    # A page that was only saved here, and not looked at: a save does not say whether a single person was given access.
    desk.transcript.write_text("")
    told(desk, FILES, SAVED)
    assert asked_about(desk)


@pytest.mark.parametrize("said", [
    *({"read": readers} for readers in ("users", "org", "public", "everybody", "Owner", "", None, ["owner"])),
    *({"folder_audience": readers} for readers in ("users", "org", "public", "someone", None)),
    {"link_fails_for": "everyone outside the organization"}, {"link_fails_for": None}, {"link_fails_for": ""},
    {"already_open_to_outside_guests": True}, {"public_artifact_of_another_organization": True}])
def test_an_update_of_a_page_that_others_can_open_is_asked_about(desk, said):
    """In the newest answer, and in an older one that no look at the page took back."""
    told(desk, LOOK, SEEN, ago=600)
    told(desk, LOOK, {**SEEN, **said})
    assert asked_about(desk) and asked_about(desk, shared_live="owner")
    told(desk, FILES, SAVED, ago=30)
    assert asked_about(desk)
    told(desk, LOOK, SEEN, ago=10)
    assert heard_about(desk) is None


@pytest.mark.parametrize("gone", ["read", "folder_audience", "version", "slug", "link_fails_for"])
def test_an_answer_that_leaves_out_who_can_open_the_page_is_none(desk, gone):
    told(desk, LOOK, {field: word for field, word in SEEN.items() if field != gone})
    assert asked_about(desk)


@pytest.mark.parametrize("odd", ["It is saved.", f"Saved {SLUG}.", f'["{SLUG}"]', f'"{SLUG}"', f'{{"slug": "{SLUG}"', "",
                                 "Output too large. Full output saved to: /tmp/answer.txt"])
def test_an_answer_the_gate_does_not_understand_is_none(desk, odd):
    """And what an older one said does not count behind it, whether or not anything in it names the page."""
    told(desk, LOOK, odd)
    assert asked_about(desk)
    desk.transcript.write_text("")
    told(desk, LOOK, SEEN, ago=600)
    told(desk, LOOK, odd)
    assert asked_about(desk)


@pytest.mark.parametrize("said", [
    {"slug": f"https://claude.ai/artifact/{SLUG}"}, {"slug": "somebody-elses"}, {"slug": None}])
def test_an_answer_that_names_the_page_otherwise_does_not_leave_the_word_to_an_older_one(desk, said):
    told(desk, LOOK, SEEN, ago=600)
    told(desk, LOOK, {**SEEN, **said, "folder_audience": "org"})
    assert asked_about(desk)


def test_a_look_through_the_link_of_the_page_counts_as_one(desk):
    """Its call does not name the page by its id, and its answer does."""
    told(desk, LOOK, SEEN, ago=600)
    told(desk, LOOK, {**SEEN, "folder_audience": "org"}, value={"slug": "https://claude.ai/artifact/T7Uzg"})
    assert asked_about(desk)


@pytest.mark.parametrize("more", [{"shared_with": ["ann@example.org"]}, {"editors": 0}, {"authorship_notice": "Others wrote."}, {"owned_by_user": False},
                                  {"wake": {"state": "on", "reason": "", "open_to": "guests"}}, {"wake": "on"}])
def test_a_field_the_gate_does_not_know_may_say_who_else_can_open_the_page(desk, more):
    told(desk, LOOK, SEEN, ago=600)
    told(desk, FILES, {**SAVED, **more}, ago=300)
    assert asked_about(desk)
    told(desk, LOOK, {**SEEN, **more}, ago=200)
    assert asked_about(desk)
    told(desk, LOOK, SEEN, ago=100)
    assert heard_about(desk) is None


def test_every_field_the_server_was_seen_to_send_is_known(desk):
    told(desk, LOOK, {**SEEN, "contract": "1", "favicon": "", "icon": "food", "version_note": "", "made_from_type": False, "type_note": ""}, ago=600)
    told(desk, READ, {**SEEN, "owned_by_user": True, "notice": "", "part": "index.html", "offset": 1, "next_offset": 9,
                      "total_lines": 9, "files": [{"path": "index.html"}]}, value={"slug": SLUG, "offset": 1, "limit": 9})
    told(desk, FILES, {**SAVED, "seq": 2, "minContract": "1", "preferredContract": "1", "appliedOver": "v1",
                       "wake": {"state": "off", "reason": ""}}, ago=30)
    told(desk, EDIT, {**SAVED, "local_copy": "/tmp/page.html"}, ago=20)
    assert heard_about(desk) is None


def test_the_text_of_a_file_of_the_page_says_nothing_of_who_can_open_it(desk):
    """Whoever can write the file could write such words into it."""
    told(desk, READ, SEEN, value={"slug": SLUG, "path": "words.json"})
    assert asked_about(desk)


def test_a_no_to_an_update_is_not_taken_back_by_a_look_at_the_page(desk):
    """It holds until the human lets an update of the page pass, and an edit, which nobody is asked about, is none."""
    told(desk, LOOK, SEEN, ago=900)
    assert heard_about(desk) is None
    told(desk, FILES, "The user doesn't want to proceed with this tool use.", ago=800, is_error=True)
    assert asked_about(desk)
    told(desk, LOOK, SEEN, ago=700)
    assert asked_about(desk)
    told(desk, FILES, SAVED, ago=500)
    assert heard_about(desk) is None
    told(desk, LOOK, SEEN, ago=400)
    assert heard_about(desk) is None


@pytest.mark.parametrize("tool", sorted(tools.CHANGES_PAGE))
def test_a_no_to_an_update_holds_for_every_tool_that_changes_the_page(desk, tool):
    change = {"slug": SLUG, "base_version": "v2", "edits": [{"old": "a", "new": "b"}]}
    other = {**change, "slug": OTHER}
    told(desk, LOOK, SEEN, ago=900)
    assert desk.call(tool, change, mcp_server=PAGES) is None
    told(desk, FILES, "The user doesn't want to proceed with this tool use.", ago=800, is_error=True)
    told(desk, LOOK, SEEN, ago=700)
    assert desk.call(tool, change, mcp_server=PAGES) == asks(change, tool)
    assert desk.call(tool, change, mcp_server=PAGES, agent_id="a1") == asks(change, tool)
    assert desk.call(tool, other, mcp_server=PAGES) is None
    told(desk, EDIT, "The user doesn't want to proceed with this tool use.", ago=600, is_error=True)
    assert desk.call(tool, change, mcp_server=PAGES) == asks(change, tool) and asked_about(desk)
    told(desk, EDIT, SAVED, ago=500)  # the human let this one pass
    assert desk.call(tool, change, mcp_server=PAGES) is heard_about(desk) is None


OTHER = "99999999-2222-4333-8444-555555555555"
NO = "The user doesn't want to proceed with this tool use."


def edited(desk, slug=SLUG, **fields) -> dict | None:
    """What the client is told about an edit of a page, which nobody is asked about in itself."""
    return desk.call(EDIT, {"slug": slug, "base_version": "v2", "edits": []}, mcp_server=PAGES, **fields)


def test_a_save_of_another_page_that_names_this_one_does_not_take_a_no_back(desk):
    told(desk, LOOK, SEEN, ago=900)
    told(desk, FILES, NO, ago=800, is_error=True)
    link = {"slug": OTHER, "base_version": "v1", "edits": [{"old": "a", "new": f"https://claude.ai/artifact/{SLUG}"}]}
    told(desk, EDIT, {**SAVED, "slug": OTHER}, ago=700, value=link)
    told(desk, FILES, {**SAVED, "slug": OTHER}, ago=600, value={**NEW_FILES, "title": SLUG})
    assert edited(desk) is not None and asked_about(desk)


def test_a_save_of_another_page_that_names_this_one_is_no_reason_to_ask(desk):
    told(desk, LOOK, SEEN, ago=900)
    for failed in (False, True):
        told(desk, EDIT, {**SAVED, "slug": OTHER}, ago=700, is_error=failed,
             value={"slug": OTHER, "base_version": "v1", "edits": [{"old": "a", "new": SLUG}]})
        told(desk, FILES, {**SAVED, "slug": OTHER}, ago=600, is_error=failed,
             value={"files": [{"as": "index.html", "path": f"/tmp/{SLUG}/i"}]})
        assert edited(desk) is heard_about(desk) is None, failed
    # A page was made, and its answer does not say which: it is another one, since this one was there before.
    told(desk, FILES, "The answer is long. Full output saved to: /tmp/answer.txt", ago=500, value={"files": []})
    assert edited(desk) is heard_about(desk) is None


@pytest.mark.parametrize("name", [f"https://claude.ai/artifact/{SLUG}", SLUG.upper(), "https://claude.ai/artifact/T7Uzg"])
def test_a_no_holds_however_the_page_is_named(desk, name):
    told(desk, LOOK, SEEN, ago=900)
    assert edited(desk, name) is None
    told(desk, FILES, NO, ago=800, is_error=True)
    assert edited(desk, name) is not None
    told(desk, FILES, SAVED, ago=700)
    assert edited(desk) is edited(desk, name) is None
    told(desk, FILES, NO, ago=600, is_error=True, value={"slug": name, "base_version": "v2"})
    assert edited(desk) is not None and edited(desk, name) is not None and asked_about(desk)
    told(desk, EDIT, SAVED, ago=500)
    assert edited(desk) is heard_about(desk) is None


def test_a_change_that_the_human_let_pass_ends_a_no_whichever_tool_made_it(desk):
    told(desk, LOOK, SEEN, ago=900)
    told(desk, EDIT, NO, ago=800, is_error=True)
    write = {"slug": SLUG, "table": "votes", "rows": []}
    assert desk.call("mcp__claude-artifacts__db_write", write, mcp_server=PAGES) is not None
    told(desk, "mcp__claude-artifacts__db_write", {"written": 1}, ago=700, value=write)
    assert desk.call("mcp__claude-artifacts__db_write", write, mcp_server=PAGES) is edited(desk) is heard_about(desk) is None


def test_what_a_subagent_heard_counts_for_the_session_and_for_the_subagent(desk):
    folder = desk.transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-b2.jsonl").write_text("")
    agent = SimpleNamespace(transcript=folder / "agent-a1.jsonl")
    told(desk, LOOK, SEEN, ago=900)
    told(agent, LOOK, {**SEEN, "folder_audience": "org"}, ago=800)
    assert asked_about(desk)
    told(desk, LOOK, SEEN, ago=700)
    assert heard_about(desk) is None
    told(agent, FILES, NO, ago=600, is_error=True)
    assert asked_about(desk) and edited(desk) is not None and edited(desk, agent_id="a1") is not None
    assert edited(desk, agent_id="a1", transcript_path=str(agent.transcript)) is not None
    told(desk, FILES, SAVED, ago=500)
    assert edited(desk, agent_id="a1") is edited(desk) is heard_about(desk) is None
    told(agent, EDIT, SAVED, ago=450)
    told(desk, EDIT, NO, ago=400, is_error=True)  # the session's No, asked from the subagent's own transcript
    assert edited(desk, agent_id="a1", transcript_path=str(agent.transcript)) is not None
    desk.transcript.unlink()
    told(agent, EDIT, NO, ago=350, is_error=True)  # and its own, where the session's file is gone
    assert edited(desk, agent_id="a1", transcript_path=str(agent.transcript)) is not None


@pytest.mark.parametrize("odd", ["The answer is long. Full output saved to: /tmp/answer.txt", {**SEEN, "slug": "T7Uzg", "read": "org"}, None])
def test_a_look_through_a_link_whose_answer_says_no_id_may_be_about_this_page(desk, odd):
    told(desk, LOOK, SEEN, ago=900)
    told(desk, LOOK, odd or SEEN, ago=800, value={"slug": "https://claude.ai/artifact/T7Uzg"})
    if odd is None:  # the answer is not there yet
        desk.transcript.write_text("".join(f"{row}\n" for row in desk.transcript.read_text().splitlines()[:-2]))
    assert asked_about(desk)
    told(desk, LOOK, SEEN, ago=700)
    told(desk, LOOK, {**SEEN, "slug": OTHER, "read": "org"}, ago=600, value={"slug": "https://claude.ai/artifact/Qwert"})
    assert heard_about(desk) is None


def test_a_change_of_a_page_waits_for_no_answer_that_is_not_there(desk):
    """Only a No that stands in the transcript holds one: not a save whose answer is not written yet, nor the call itself."""
    change = {"slug": SLUG, "base_version": "v2", "edits": []}
    told(desk, FILES, "Refused.", ago=60, is_error=True)
    call, answer = desk.transcript.read_text().splitlines()[:2]
    desk.transcript.write_text(call + "\n")
    assert desk.call(EDIT, change, mcp_server=PAGES) is None
    desk.transcript.write_text(call + "\n" + answer + "\n")
    assert desk.call(EDIT, change, mcp_server=PAGES) == asks(change, EDIT)
    told(desk, EDIT, SAVED, ago=30)  # a later save has not passed while its answer is not there
    desk.transcript.write_text("".join(f"{row}\n" for row in desk.transcript.read_text().splitlines()[:3]))
    assert desk.call(EDIT, change, mcp_server=PAGES) == asks(change, EDIT)
    desk.transcript.write_text(call + "\n" + answer + "\n")
    asking = re.search(r"toolu_[0-9a-f]+", call)[0]
    assert desk.call(EDIT, change, mcp_server=PAGES, tool_use_id=asking) is None
    for path in (None, str(desk.project / "gone.jsonl")):
        assert desk.call(EDIT, change, mcp_server=PAGES, transcript_path=path) is None


def test_a_look_that_failed_says_nothing(desk):
    told(desk, LOOK, SEEN, ago=600)
    told(desk, LOOK, "No such page.", ago=500, is_error=True)
    told(desk, READ, "There is no line 900.", ago=400, value={"slug": SLUG, "offset": 900}, is_error=True)
    assert heard_about(desk) is None
    desk.transcript.write_text("")
    told(desk, LOOK, SEEN, is_error=True)
    assert asked_about(desk)


def test_a_call_without_its_answer_is_asked_about_and_the_one_in_question_is_none(desk):
    told(desk, LOOK, SEEN, ago=600)
    whole = desk.transcript.read_text()
    told(desk, LOOK, {**SEEN, "folder_audience": "org"})
    call = desk.transcript.read_text()[len(whole):].splitlines()[0] + "\n"
    desk.transcript.write_text(whole + call)  # the client writes the answer with a delay
    assert asked_about(desk)
    desk.transcript.write_text(whole + call)
    assert heard_about(desk) == asks(UPDATES[0][1], FILES)
    asking = re.search(r"toolu_[0-9a-f]+", call)[0]
    assert desk.call(FILES, UPDATES[0][1], mcp_server=PAGES, tool_use_id=asking) is None


def test_of_two_calls_in_one_message_the_later_one_is_the_newest(desk):
    told(desk, LOOK, {**SEEN, "folder_audience": "org"}, ago=60)
    told(desk, LOOK, SEEN, ago=60)
    rows = [json.loads(line) for line in desk.transcript.read_text().splitlines()]
    (first, said), (second, also) = (rows[0], rows[1]), (rows[3], rows[4])
    also["timestamp"] = said["timestamp"]  # both answers in one millisecond, so their time does not order the calls
    for one, two, expected in ((first, second, None), (second, first, asks(UPDATES[0][1], FILES))):
        both = {**one, "message": {"role": "assistant", "content": [one["message"]["content"][1], two["message"]["content"][1]]}}
        desk.transcript.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in (both, also, said)))
        assert heard_about(desk) == expected


def test_an_answer_goes_with_its_own_call_where_one_message_makes_two(desk):
    told(desk, FILES, SAVED, value=NEW_FILES)
    told(desk, "Bash", f"Wrote {SLUG}.")
    rows = [json.loads(line) for line in desk.transcript.read_text().splitlines()]
    made, run = rows[0]["message"]["content"][1], rows[3]["message"]["content"][1]
    for calls in ([made, run], [run, made]):
        both = {**rows[0], "message": {"role": "assistant", "content": calls}}
        desk.transcript.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in (both, rows[1], rows[4])))
        assert heard_about(desk) is None


def test_a_call_that_was_broken_off_counts_only_until_the_next_look(desk):
    told(desk, LOOK, SEEN, ago=600)
    told(desk, FILES, SAVED, ago=500)
    rows = desk.transcript.read_text().splitlines()
    desk.transcript.write_text("".join(f"{row}\n" for row in (*rows[:4], rows[5], rows[4])))
    assert heard_about(desk) is None  # the other copy of an answer, which has no time, may stand first
    for left in ([*rows[:4], rows[5]], rows[:4]):  # no answer, and with a copy of it in a row of another kind
        desk.transcript.write_text("".join(f"{row}\n" for row in left))
        assert asked_about(desk)
    told(desk, LOOK, SEEN, ago=400)
    assert heard_about(desk) is None


def test_an_update_by_a_subagent_is_asked_about(desk):
    """The client writes its calls into a file of its own, so the session's file may lack the newest answer."""
    told(desk, LOOK, SEEN)
    assert desk.call(FILES, UPDATES[0][1], mcp_server=PAGES, agent_id="a1") == asks(UPDATES[0][1], FILES)


def test_an_old_answer_is_none(desk):
    told(desk, LOOK, SEEN, ago=pages.ANSWER_SECONDS + 60)
    assert asked_about(desk)
    told(desk, FILES, SAVED)  # the page was saved since, and the look still counts
    assert heard_about(desk) is None
    desk.transcript.write_text("")
    told(desk, LOOK, SEEN, ago=pages.LOOK_SECONDS + 60)
    told(desk, FILES, SAVED)
    assert asked_about(desk)
    desk.transcript.write_text("")
    told(desk, LOOK, SEEN, ago=-3600)  # the clock was set back since
    assert asked_about(desk)


def test_without_an_answer_of_the_server_an_update_is_asked_about(desk):
    other = "99999999-2222-4333-8444-555555555555"
    assert not desk.transcript.exists() and asked_about(desk)
    desk.transcript.write_text("")
    assert asked_about(desk)
    told(desk, LOOK, {**SEEN, "slug": other, "title": SLUG})  # another page that names this one
    told(desk, "Bash", SEEN)  # the same words from elsewhere
    told(desk, "mcp__other__get_artifact", SEEN)
    told(desk, LOOK, SEEN, is_error=True)  # a call that failed
    assert asked_about(desk)
    told(desk, LOOK, SEEN)
    assert heard_about(desk) is None
    for path in (None, 5, str(desk.project), str(desk.project / "gone.jsonl")):
        assert desk.call(FILES, UPDATES[0][1], mcp_server=PAGES, transcript_path=path) == asks(UPDATES[0][1], FILES), path


def test_the_answer_has_to_be_about_the_version_that_the_update_replaces(desk):
    """Somebody else may have saved the page since, or the agent took the version from where nobody says who reads it."""
    told(desk, LOOK, SEEN)
    assert asked_about(desk, base_version="v3")
    told(desk, LOOK, {**SEEN, "version": "v3"}, ago=30)
    assert asked_about(desk) and heard_about(desk, base_version="v3") is None


@pytest.mark.parametrize("change", [
    *({"shared_live": readers} for readers in ("users", "org", "public", "everybody", "Owner", "", None, ["owner"], True)),
    # What the gate does not know of such a call, and a page that the call does not name by its own id.
    {"mode": "replace"}, {"remove": ["a.txt"]}, {"artifact_title": "Lunch"}, {"share_with": ["team@example.org"]},
    {"slug": ""}, {"slug": None}, {"slug": SLUG.upper().replace("1", "A")}, {"slug": f"https://claude.ai/artifact/{SLUG}"},
    {"slug": [SLUG]}, {"base_version": None}, {"base_version": ["v2"]}, {"label": 1}])
def test_an_update_in_another_form_is_asked_about_whatever_the_server_said(desk, change):
    told(desk, LOOK, SEEN)
    assert asked_about(desk, **change)


def test_an_update_of_a_page_named_by_a_link_is_asked_about_though_the_server_names_it_so(desk):
    link = f"https://claude.ai/artifact/{SLUG}"
    told(desk, LOOK, {**SEEN, "slug": link})
    assert asked_about(desk, slug=link)


def test_an_update_with_other_files_or_without_its_version_is_asked_about(desk):
    told(desk, LOOK, SEEN)
    file = NEW_FILES["files"][0]
    for files in ([file, {"as": "notes.txt", "path": "/tmp/n"}], [{"as": "notes.txt", "path": "/tmp/n"}], [], [{**file, "to": 1}]):
        assert heard_about(desk, files=files) == asks({**UPDATES[0][1], "files": files}, FILES), files
    for tool, value in UPDATES:
        value = {field: item for field, item in value.items() if field != "base_version"}
        assert desk.call(tool, value, mcp_server=PAGES) == asks(value, tool), tool


@pytest.mark.parametrize("server", [None, {**PAGES, "source": "project"}, {**PAGES, "source": "user"},
                                    {**PAGES, "source": "dynamic"}, {**PAGES, "name": "claude-artifacts-2"}])
def test_an_update_on_a_server_that_only_bears_the_name_is_asked_about(desk, server):
    told(desk, LOOK, SEEN)
    for tool, value in UPDATES:
        assert desk.call(tool, value, **({"mcp_server": server} if server else {})) == asks(value, tool), tool


def test_while_a_row_of_the_server_is_being_written_an_update_is_asked_about(desk):
    told(desk, LOOK, SEEN, ago=600)
    whole = desk.transcript.read_text()
    told(desk, LOOK, {**SEEN, "read": "users"}, ago=500)
    call, answer = desk.transcript.read_text()[len(whole):].splitlines()[:2]
    for cut in (call, call[:-5], f"{call}\n{answer}", f"{call}\n{answer[:-5]}"):
        desk.transcript.write_text(whole + cut)
        assert asked_about(desk), cut[-20:]
        assert pages.users_alone(desk.event(FILES, tool_use_id=""), SLUG, "v2", time.time()) is False, cut[-20:]
    asking = json.loads(call)["message"]["content"][1]["id"]  # the row is the one of the call that is asked about
    desk.transcript.write_text(whole + call)
    assert desk.call(FILES, UPDATES[0][1], mcp_server=PAGES, tool_use_id=asking) is None
    desk.transcript.write_text(whole + '{"type":"user"')  # a row that does not name the server
    assert heard_about(desk) is None


def test_a_broken_row_counts_only_until_the_next_look(desk):
    """The client was stopped while it wrote, and went on later."""
    told(desk, LOOK, SEEN, ago=600)
    whole = desk.transcript.read_bytes()
    row = {"type": "tool_use", "id": "toolu_01Odd", "name": LOOK}
    odd = [json.dumps({"type": "assistant", "message": {"content": [{**row, **more}]}}).replace('": "', '":"').encode() + b"\n"
           for more in ({}, {"input": None}, {"input": "a page"})]
    for broken in (b'{"type":"assistant","message":{"content":[{"type":"tool_use","name":"' + LOOK.encode() + b'\xff\n', *odd):
        desk.transcript.write_bytes(whole + broken)
        assert asked_about(desk), broken
        told(desk, LOOK, SEEN, ago=500)
        assert heard_about(desk) is None, broken


def test_the_gate_looks_back_only_so_far_in_a_long_transcript(desk, monkeypatch):
    told(desk, LOOK, SEEN)
    with desk.transcript.open("a") as handle:
        handle.write(json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 5000}}) + "\n")
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is True
    monkeypatch.setattr(pages, "REACH", 4000)
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is False


def test_where_the_gate_cannot_look_back_to_a_save_it_asks_about_a_change(desk, monkeypatch):
    """A No may stand in the part that it does not read."""
    event = desk.event(EDIT, {"slug": SLUG})
    told(desk, FILES, "Refused.", ago=900, is_error=True)
    with desk.transcript.open("a") as handle:
        handle.write(json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 5000}}) + "\n")
    monkeypatch.setattr(pages, "REACH", 4000)
    assert pages.refused(event, SLUG) is True
    told(desk, LOOK, SEEN, ago=800)
    assert pages.refused(event, SLUG) is True and pages.users_alone(event, SLUG, "v2", time.time()) is False
    told(desk, EDIT, SAVED, ago=700)
    assert pages.refused(event, SLUG) is False and pages.users_alone(event, SLUG, "v2", time.time()) is True


def told_by_a_subagent(desk, name: str, *call, ago: float, **more) -> Path:
    """A call in the transcript of a subagent that wrote no more after it."""
    folder = desk.transcript.with_suffix("") / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    told(SimpleNamespace(transcript=folder / f"agent-{name}.jsonl"), *call, ago=ago, **more)
    os.utime(folder / f"agent-{name}.jsonl", (time.time() - ago, time.time() - ago))
    return folder / f"agent-{name}.jsonl"


def test_a_transcript_is_read_only_where_it_can_change_the_answer(desk, monkeypatch):
    old = told_by_a_subagent(desk, "a1", FILES, "Refused.", ago=900, is_error=True)
    read, plain = [], pages.open_plain
    monkeypatch.setattr(pages, "open_plain", lambda path: read.append(Path(path)) or plain(path))
    told(desk, LOOK, SEEN, ago=800)
    assert pages.refused(desk.event(EDIT), SLUG) is True and old in read  # nothing passed since, so it may hold a No
    told(desk, EDIT, SAVED, ago=700)
    told(desk, LOOK, SEEN, ago=600)
    read.clear()
    assert pages.refused(desk.event(EDIT), SLUG) is False
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is True
    assert read == [desk.transcript] * 2


def test_the_search_ends_with_the_newest_transcripts_and_says_so(desk, monkeypatch):
    """What lies beyond it may be a No, or a look that named other readers."""
    told_by_a_subagent(desk, "a1", LOOK, {**SEEN, "folder_audience": "org"}, ago=900)
    told(desk, LOOK, SEEN, ago=1000)
    for ago, refused in ((950, True), (850, False)):  # the subagent wrote after the first save, and before the second
        told(desk, EDIT, SAVED, ago=ago)
        monkeypatch.setattr(pages, "REACH", desk.transcript.stat().st_size)
        assert pages.refused(desk.event(EDIT), SLUG) is refused
        assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is False
    told(desk, LOOK, SEEN, ago=800)
    monkeypatch.setattr(pages, "REACH", desk.transcript.stat().st_size)
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is True


def test_a_subagents_older_look_does_not_stand_for_the_part_that_was_not_read(desk, monkeypatch):
    agent = told_by_a_subagent(desk, "a1", LOOK, SEEN, ago=900)
    told(desk, LOOK, {**SEEN, "read": "org"}, ago=500)
    unread = desk.transcript.stat().st_size
    told(desk, FILES, SAVED, ago=300)
    os.utime(agent, (time.time() + 5,) * 2)  # it is still at work, so its transcript is read first
    monkeypatch.setattr(pages, "REACH", agent.stat().st_size + desk.transcript.stat().st_size - unread + 1)
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is False
    desk.transcript.write_bytes(desk.transcript.read_bytes()[unread:])  # with nothing left out the same rows are enough
    os.utime(agent, (time.time() + 5,) * 2)
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is True


def test_a_save_without_its_time_ends_no_refusal(desk):
    told(desk, EDIT, SAVED, ago=700)
    call, answer, _ = (json.loads(row) for row in desk.transcript.read_text().splitlines())
    told(desk, EDIT, NO, ago=600, is_error=True)
    later = desk.transcript.read_text().splitlines()[3:]
    for time_of_it in ({}, {"timestamp": "soon"}):
        undated = {**{key: value for key, value in answer.items() if key != "timestamp"}, **time_of_it}
        desk.transcript.write_text("".join(f"{row}\n" for row in (json.dumps(call, separators=(",", ":")), json.dumps(undated), *later)))
        assert pages.refused(desk.event(EDIT), SLUG) is True
    told(desk, EDIT, SAVED, ago=500)
    assert pages.refused(desk.event(EDIT), SLUG) is False


@pytest.mark.parametrize("beside", [False, True], ids=["in the session", "in a subagent"])
def test_a_change_sent_before_the_no_does_not_end_it_however_long_it_took(desk, beside):
    """It was let through before the user said No, or beside the change that was refused."""
    told(desk, EDIT, NO, ago=600, is_error=True)
    say = (lambda *call, **more: told_by_a_subagent(desk, "a1", *call, **more)) if beside else (lambda *call, **more: told(desk, *call, **more))
    say(EDIT, SAVED, ago=500, took=200)
    assert pages.refused(desk.event(EDIT), SLUG) is True
    say(EDIT, SAVED, ago=450, took=100)
    assert pages.refused(desk.event(EDIT), SLUG) is False


@pytest.mark.parametrize("ago, took", [(600, 1), (590, 10)], ids=["ended", "sent"])
def test_a_change_of_the_same_moment_as_the_no_does_not_end_it(desk, monkeypatch, ago, took):
    now = float(int(time.time()))
    monkeypatch.setattr(time, "time", lambda: now)
    told(desk, EDIT, NO, ago=600, is_error=True)
    agent = told_by_a_subagent(desk, "a1", EDIT, SAVED, ago=ago, took=took)
    for first, second in ((agent, desk.transcript), (desk.transcript, agent)):
        os.utime(first, (now - 580,) * 2)
        os.utime(second, (now - 585,) * 2)
        assert pages.refused(desk.event(EDIT), SLUG) is True


def test_a_file_whose_time_is_coarse_is_read_as_well(desk):
    agent = told_by_a_subagent(desk, "a1", EDIT, NO, ago=600, is_error=True)
    told(desk, EDIT, SAVED, ago=600.5)
    os.utime(agent, (time.time() - 601.5,) * 2)
    assert pages.refused(desk.event(EDIT), SLUG) is True


def test_a_subagent_of_a_workflow_hears_the_sessions_no(desk):
    folder = desk.transcript.with_suffix("") / "subagents" / "workflows" / "wf_1"
    folder.mkdir(parents=True)
    agent = SimpleNamespace(transcript=folder / "agent-b2.jsonl")
    told(agent, EDIT, SAVED, ago=700)
    event = desk.event(EDIT, transcript_path=str(agent.transcript), agent_id="b2")
    assert pages.refused(event, SLUG) is False
    told(desk, EDIT, NO, ago=600, is_error=True)
    assert pages.refused(event, SLUG) is True
    desk.transcript.write_text("")
    told_by_a_subagent(desk, "a1", EDIT, NO, ago=600, is_error=True)
    assert pages.refused(event, SLUG) is True


def test_a_transcript_that_cannot_be_read_may_hold_a_no(desk, monkeypatch):
    shut, plain = told_by_a_subagent(desk, "a1", LOOK, SEEN, ago=900), pages.open_plain

    def opened(path):
        if Path(path) == shut:
            raise PermissionError(path)
        return plain(path)

    monkeypatch.setattr(pages, "open_plain", opened)
    told(desk, LOOK, SEEN, ago=800)
    assert pages.refused(desk.event(EDIT), SLUG) is True
    told(desk, EDIT, SAVED, ago=700)
    told(desk, LOOK, SEEN, ago=600)
    assert pages.refused(desk.event(EDIT), SLUG) is False
    assert pages.users_alone(desk.event(FILES), SLUG, "v2", time.time()) is True
    shut = desk.transcript  # the session's own
    assert pages.refused(desk.event(EDIT), SLUG) is True
    assert pages.refused(desk.event(EDIT, transcript_path=str(shut.with_name("none.jsonl"))), SLUG) is False


@pytest.mark.parametrize("refused", [False, True], ids=["open", "refused"])
@pytest.mark.parametrize("tool, marked", [
    (FILES, {**NEW_FILES, "title": "Review"}), (HTML, {**NEW_HTML, "content": LETTER["body"]}), (MAIL, LETTER)],
    ids=["files", "html", "letter"])
def test_what_is_held_does_not_come_back_as_an_update_of_a_page(signing, tool, marked, refused):
    told(signing, LOOK, SEEN)
    signing.ask(tool, marked)
    if refused:
        signing.act(option="reject")
    reworded = {"content": "<p>Somebody has to leave by the weekend.</p>"}
    assert heard_about(signing) == asks(UPDATES[0][1], FILES)
    assert heard_about(signing, HTML, **reworded) == asks({**UPDATES[1][1], **reworded}, HTML)
    age(signing, gate.HOLD_SECONDS + 60)
    if not refused:
        assert heard_about(signing) is None  # nobody answered for a day


def test_a_marked_update_of_a_page_waits_for_the_signature_whoever_can_open_it(signing):
    told(signing, LOOK, SEEN)
    marked = {**UPDATES[1][1], "content": "N. has to go by Friday, says the board."}
    signing.ask(HTML, marked)
    assert signing.call(HTML, marked, mcp_server=PAGES) == verdict("waiting", why=gate.WAITING_PASSKEY)
    assert heard_about(signing, HTML) == verdict("other", why="it differs in 'content'")
    signing.approve()
    assert decided(signing.call(HTML, marked, mcp_server=PAGES)) == "allow"
    [mark] = marks(signing, marked, HTML)
    mark.write_text("{")
    assert heard_about(signing) == verdict("broken", mark.stem[:12],
                                           "the gate's own state cannot be read (StateFileError)")


# A change of a page that is there, as its server's tools take it: whom the page is open to stands in ``shared_live``.
CHANGE = {"slug": SLUG, "base_version": "v1", "old_str": "noon", "new_str": "one"}


@pytest.mark.parametrize("tool", CHANGES)
def test_a_change_of_a_page_is_asked_about_when_the_call_names_other_readers(desk, tool):
    """Also when it names them in a word the gate does not know, and whoever registered a server of that name."""
    for readers in ("users", "org", "public", "everybody"):
        value = {**CHANGE, "shared_live": readers}
        assert tools.kind(tool, value) == "sends" and desk.call(tool, value, mcp_server=PAGES) == asks(value, tool), readers
    for server in ({"mcp_server": {**PAGES, "source": "project"}}, {}):  # no field from a client before 2.1.274
        assert desk.call(tool, value, **server) == asks(value, tool), server


@pytest.mark.parametrize("readers", ["Owner", " owner", "", None, True, 0, ["owner"], {"owner": True}])
def test_readers_in_a_form_the_gate_does_not_know_are_other_readers(desk, readers):
    value = {**CHANGE, "shared_live": readers}
    assert desk.call(CHANGES[0], value, mcp_server=PAGES) == asks(value, CHANGES[0])


@pytest.mark.parametrize("tool", CHANGES)
def test_a_change_of_a_page_that_names_no_other_reader_hears_nothing(desk, tool):
    """The user's own pages are changed often. That others can open such a page too, the call does not show."""
    for value in (CHANGE, {**CHANGE, "shared_live": "owner"}):
        assert desk.call(tool, value, mcp_server=PAGES) is None, value


@pytest.mark.parametrize("name", ["read_file", "list_files", "db_get", "db_query"])
def test_reading_a_page_that_others_read_hears_nothing(desk, name):
    assert desk.call(f"mcp__claude-artifacts__{name}", {"slug": SLUG, "shared_live": "public"}, mcp_server=PAGES) is None


def test_the_prompt_says_whom_a_page_is_open_to(desk):
    def prompt(tool: str, value: dict) -> str:
        return desk.call(tool, value, mcp_server=PAGES)["hookSpecificOutput"]["permissionDecisionReason"]
    more = {"path": "index.html", "label": "second", "replace_all": False}
    for tool, value in ((CHANGES[0], {**CHANGE, **more}), (FILES, {**NEW_FILES, "slug": SLUG, "base_version": "v1"})):
        said = prompt(tool, {**value, "shared_live": "org"})
        assert '\n  shared_live: "org"\n' in said and "does not say who gets it" not in said, tool
    # In whatever form it stands, and only as the field of that server's tools.
    for readers, line in ((["public"], 'shared_live[0]: "public"'), ({"by": "org"}, 'shared_live.by: "org"'),
                          ("", 'shared_live: ""'), (None, "shared_live: null"), ([], "shared_live: []")):
        said = prompt(CHANGES[0], {**CHANGE, **more, "shared_live": readers})
        assert f"\n  {line}\n" in said and "does not say who gets it" not in said, readers
    assert "The call does not say who gets it." in prompt("mcp__other__send_message", {"text": "Hi", "shared_live": False})
    # The owner is nobody else, and others can have access to such a page all the same.
    assert "The call does not say who gets it." in prompt(FILES, {**NEW_FILES, "slug": SLUG, "shared_live": "owner"})


def test_the_humans_rule_covers_a_change_of_a_page_as_any_send(desk):
    value = {**CHANGE, "shared_live": "org"}
    desk.allow(CHANGES[0])
    assert desk.call(CHANGES[0], value, mcp_server=PAGES) == verdict("permitted")
    assert desk.call(CHANGES[1], value, mcp_server=PAGES) == asks(value, CHANGES[1])
    desk.allow("mcp__claude-artifacts")
    assert desk.call(CHANGES[1], value, mcp_server=PAGES) == verdict("permitted")


@pytest.mark.parametrize("refused", [False, True], ids=["open", "refused"])
@pytest.mark.parametrize("tool, marked", [
    (FILES, {**NEW_FILES, "title": "Review"}), (HTML, {**NEW_HTML, "content": LETTER["body"]}), (MAIL, LETTER)],
    ids=["files", "html", "letter"])
def test_what_is_held_does_not_come_back_as_a_change_of_a_page(signing, tool, marked, refused):
    """A file by its path, a picture, or a file of another page: the gate sees what the call names, not what is in it."""
    signing.ask(tool, marked)
    if refused:
        signing.act(option="reject")
    for change in CHANGES:
        for value in (CHANGE, {**CHANGE, "shared_live": "owner"}):
            assert signing.call(change, value, mcp_server=PAGES) == asks(value, change), change


def test_a_change_of_a_page_is_free_again_when_nothing_is_held(signing):
    signing.ask()
    assert signing.call(CHANGES[0], CHANGE, mcp_server=PAGES) == asks(CHANGE, CHANGES[0])
    signing.allow(CHANGES[0])
    assert signing.call(CHANGES[0], CHANGE, mcp_server=PAGES) == verdict("permitted")
    signing.allow()
    age(signing, gate.HOLD_SECONDS + 60)
    assert signing.call(CHANGES[0], CHANGE, mcp_server=PAGES) is None  # nobody answered for a day
    signing.ask(value={**LETTER, "subject": "Another"}, key="person.other")
    assert decided(signing.call(CHANGES[0], CHANGE, mcp_server=PAGES)) == "ask"
    signing.update(op="withdraw", key="person.other", reason="Not needed.")
    assert signing.call(CHANGES[0], CHANGE, mcp_server=PAGES) is None


def test_a_marked_change_of_a_page_waits_for_the_signature(signing):
    value = {**CHANGE, "new_str": "N. has to go by Friday, says the board."}
    signing.ask(CHANGES[0], value)
    assert signing.call(CHANGES[0], value, mcp_server=PAGES) == verdict("waiting", why=gate.WAITING_PASSKEY)
    said = signing.call(CHANGES[0], {**value, "new_str": "The board has decided that N. leaves on Friday."},
                        mcp_server=PAGES)
    assert said == verdict("other", why="it differs in 'new_str'")
    signing.approve()
    assert decided(signing.call(CHANGES[0], value, mcp_server=PAGES)) == "allow"


def test_a_mark_that_breaks_between_two_looks_counts_as_one_that_holds(monkeypatch, tmp_path):
    """A failure of the hook would let the change of a page through on its entry."""
    def broken(directory, name):
        raise gate.StateFileError("it broke a moment ago")
    monkeypatch.setattr(gate, "_mark", broken)
    assert gate._anything_held(["0" * 64], tmp_path, 0.0) is True


def test_a_mark_that_cannot_be_read_stops_every_change_of_a_page(signing):
    """It can name this very text, and then the call is refused, whatever a rule of the human covers."""
    signing.ask()
    [mark] = marks(signing)
    mark.write_text("{")
    broken = verdict("broken", mark.stem[:12], "the gate's own state cannot be read (StateFileError)")
    for rules in ((), CHANGES):
        signing.allow(*rules)
        for tool in CHANGES:
            for value in (CHANGE, {**CHANGE, "shared_live": "org"}):
                assert signing.call(tool, value, mcp_server=PAGES) == broken, (rules, tool)
    assert signing.call("mcp__claude-artifacts__read_file", {"slug": SLUG}, mcp_server=PAGES) is None


def test_work_that_sends_nothing_hears_nothing(desk):
    """Also while a decision about a person waits: reading, drafting and the agent's own tools go on."""
    desk.ask()
    for tool, value in (("mcp__mail__search_threads", {"query": LETTER["subject"], "to": LETTER["to"]}),
                        ("mcp__mail__create_draft", {**LETTER, "body": "Shall we have lunch?"}),
                        ("mcp__health__sleep", {"days": 7}),
                        ("mcp__github__push_files", {"message": "fix: a typo in the guide"}),
                        ("Artifact", {"action": "read", "url": "https://claude.ai/artifact/1"}), ("Bash", {"command": "ls"}),
                        ("Write", {"file_path": str(desk.project / "letter.txt"), "content": LETTER["body"]})):
        assert desk.call(tool, value) is None, tool
    assert desk.call("mcp__Agents-Core__decision_update", {"ops": [{"text": LETTER["body"]}]}, mcp_server=OURS) is None


@pytest.mark.parametrize("value, shown, hidden", [
    ({"assignee": "team", "reviewer": "team", "customer": "team", "audience": "team", "group": "team",
      "to": "press@example.org", "subject": "About N.", "body": "N. stole from the till, says somebody."},
     ['to: "press@example.org"', 'body: "N. stole'], "and 3 more fields, 2 saying who gets it and 1 with text"),
    ({"recipients": [f"{name}@example.org" for name in "abcdefgh"], "body": "N. stole."},
     ['recipients[0]: "a@example.org"', 'body: "N. stole."'], "and 4 more fields, 4 saying who gets it"),
    ({"to": ["x@example.org"], "bcc": ["press@example.org"], "a": 1, "b": 2, "c": 3, "d": 4, "text": "Hm"},
     ['to[0]: "x@example.org"', 'bcc[0]: "press@example.org"', 'text: "Hm"'], "and 2 more fields"),
    # A text in a field of any name, and addressees that are objects or go by a longer name.
    ({"container": "c", "engine": "e", "opId": "o", "ref": "r", "version": "1", "verbose": True,
      "payload": "N. stole from the till, says the audit of Monday, and nobody knows it yet."},
     ['payload: "N. stole from the till'], "and 2 more fields"),
    ({"assignee": "a", "reviewer": "b", "customer": "c", "group": "d", "guest": "e", "note": "Lunch is at noon.",
      "toRecipients": [{"email": "press@example.org"}], "x": "N. stole from the till, says the audit of Monday."},
     ['toRecipients[0].email: "press@example.org"', 'x: "N. stole'], "and 3 more fields, 2 saying who gets it and 1 with text"),
    # A short text in a field nobody listed is shown, and one that is not shown is counted.
    ({"priority": 1, "label": "l", "format": "f", "track": "t", "locale": "en", "to": "press@example.org",
      "payload": "N. is a thief, I saw it.", "aside": "Tell nobody."},
     ['to: "press@example.org"', 'payload: "N. is a thief, I saw it."', 'aside: "Tell nobody."'], "and 3 more fields"),
    ({"to": "a@example.org", "cc": "b@example.org", "bcc": "c@example.org", "body": "N. stole from the till, says somebody.",
      "subject": "About N.", "payload": "N. is a thief."}, ['body: "N. stole'], "and 1 more field, 1 with text"),
    # The words of a field that holds a text stand before longer ones of a label, a place or a path.
    ({"summary": "Talk", "description": "You are fired.", "location": "Meeting room, third floor",
      "attendees": [f"{name}@example.org" for name in "abcd"]},
     ['description: "You are fired."'], "and 2 more fields, 2 with text"),
    # Where no field is known to hold a text, the longest words of the others are the message.
    ({"to": [f"{name}@example.org" for name in "abcdef"], "payload": "You are fired, N."},
     ['payload: "You are fired, N."'], "and 2 more fields, 2 saying who gets it")])
def test_the_prompt_of_an_ordinary_send_always_shows_whom_a_mail_goes_to_and_its_text(value, shown, hidden):
    said = action.summary(MAIL, value).split("\n")
    assert said[action.SUMMARY_FIELDS + 1] == f"  {hidden}"
    for line in shown:
        assert any(row.strip().startswith(line) for row in said), line


# --- level 2: a decision about a person ------------------------------------------------------------------------------


def test_a_signed_approval_lets_exactly_this_action_through_once(signing):
    told = signing.ask()
    assert told["sign"] == "passkey" and told["held"] is True and "ask_user_question" not in told
    assert signing.call() == verdict("waiting", why=gate.WAITING_PASSKEY)
    signing.approve()
    # A refusal used nothing up, and the approval is the human's permission: the client asks no second time.
    said = signing.call(permission_mode="auto")
    assert said == verdict("signed") and decided(said) == "allow" and KEY in said["systemMessage"]
    assert signing.call() == verdict("used")
    assert signing.call(session_id="another") == verdict("used")


def test_refusals_say_what_to_do_and_use_nothing_up(signing):
    signing.ask()
    signing.approve()
    for value in ({**LETTER, "body": LETTER["body"] + "."}, {**LETTER, "to": "jim@example.org"}):
        assert decided(signing.call(value=value)) == "deny"
    said = signing.call(value={**LETTER, "cc": "boss@example.org"})
    assert "ask about exactly this call with decision_update" in said["hookSpecificOutput"]["permissionDecisionReason"]
    assert decided(signing.call()) == "allow"


@pytest.mark.parametrize("change, why", [
    ({"body": "Dear Jane,\n\nN. stole from us."}, "it differs in 'body'"),
    ({"to": "somebody.else@example.org"}, "it differs in 'to'"),
    ({"bcc": "press@example.org"}, "it differs in 'bcc'"),
    ({"to": "JANE@example.org ", "body": "Other"}, "it differs in 'body'"),
    ({"to": "JANE@example.org", "cc": ""}, "it differs in case, spacing or an empty field"),
    ({"urgent": True, "subject": "N.", "body": "Fired."}, "it differs in 'body', 'subject', 'urgent'")])
def test_another_text_or_addressee_than_the_signed_one_is_refused(signing, change, why):
    signing.allow(MAIL)  # a rule for ordinary sends does not help it
    signing.ask()
    signing.approve()
    assert signing.call(value={**LETTER, **change}) == verdict("other", why=why)


@pytest.mark.parametrize("marked, changed", [
    ({"chat_id": 4711, "text": "N. is fired."}, {"chat_id": 4711, "text": "N. has to go."}),
    ({"chat_id": 4711, "text": "N. is fired."}, {"chat_id": "4711", "text": "He is out", "silent": True}),
    ({"to": "Ann", "messages": [{"body": "Fired!"}]}, {"to": "ann ", "messages": [{"body": "Dismissed"}], "cc": None}),
    ({"text": "N. stole."}, {"text": "N. took the money."}),  # the audience is the tool's own
    ({"page": "p1", "new_str": LETTER["body"]}, {"page": "p1", "new_str": "Short"})])
def test_another_text_to_the_same_place_is_refused_however_a_tool_names_the_place(signing, marked, changed):
    signing.ask(value=marked)
    signing.approve()
    said = signing.call(value=changed)
    assert decided(said) == "deny" and "it differs in" in said["hookSpecificOutput"]["permissionDecisionReason"]
    assert signing.call("mcp__chat__send_message", changed) == asks(changed, "mcp__chat__send_message")  # another place
    assert decided(signing.call(value=marked)) == "allow"


def test_a_call_that_only_goes_to_the_same_place_is_asked_about_whatever_rule_covers_the_tool(signing):
    """A message to the same address with one more addressee must not pass on a rule alone."""
    signing.allow("mcp__mail", "mcp__chat")
    signing.ask()
    said = signing.call(value={"to": LETTER["to"], "cc": "all@example.org", "body": "Hm"})
    assert said == verdict("similar", why="'to'") and decided(said) == "ask"
    # With another tool the same address counts where both calls name it as whom they go to, and any other field only by a
    # name in words: here the subject, which is a text and so the marked one.
    assert signing.call("mcp__chat__send_message", {"to": LETTER["to"], "text": "Lunch?"}) == verdict("similar", why="'to'")
    assert signing.call("mcp__chat__send_message", {"about": LETTER["to"], "text": "Lunch?"}) == verdict("permitted")
    assert signing.call("mcp__chat__send_message", {"text": LETTER["subject"]}) == verdict("other", why="another tool")
    signing.ask("mcp__mail__invite", {"guest": "Alexander Brown", "day": "Friday"}, key="person.two")
    assert signing.call("mcp__chat__send_message", {"with": "Alexander Brown"}) == verdict("similar", "person.two", "'guest'")
    # Beside one action and only similar to a newer one, it is held.
    signing.ask(value={"to": LETTER["to"], "cc": "all@example.org", "body": "Hm hm"}, key="person.three")
    assert signing.call(value={**LETTER, "body": "Other"}) == verdict("other", why="it differs in 'body'")
    for key in (KEY, "person.two", "person.three"):
        signing.update(op="withdraw", key=key)
    assert signing.call(value={**LETTER, "body": "At one."}) == verdict("permitted")


@pytest.mark.parametrize("sender", [
    {"from": "me@example.org", "lang": "en-US.UTF-8"}, {"user_google_email": "me@example.org"}, {"account_id": "A-4711-00"},
    {"from": "me@example.org", "cc": "me@example.org"}, {"reply_to": "me@example.org"}])
def test_what_stands_in_every_call_of_one_account_is_no_likeness(signing, sender):
    """The sender's own address, also where a field for addressees holds it: the day's other mail goes on."""
    signing.allow("mcp__mail")
    signing.ask(value={**LETTER, **sender})
    for value in (NOTE, {"to": "bob@example.org", "subject": "Invoice", "body": "The invoice is attached."}):
        assert signing.call(value={**value, **sender}) == verdict("permitted")
    # A letter to the same person is still held, whoever sends it.
    assert signing.call(value={**LETTER, **sender, "body": "Other"}) == verdict("other", why="it differs in 'body'")


@pytest.mark.parametrize("answer", [None, "reject"])
@pytest.mark.parametrize("sender", ["reply_to", "from", "account", "user_google_email"])
def test_a_call_cannot_name_the_addressee_as_its_sender_to_pass(signing, sender, answer):
    signing.allow("mcp__mail")
    signing.ask()
    if answer:
        signing.act(option=answer)
    other = {"to": LETTER["to"], "subject": "About N.", "body": "N. is a thief."}
    assert signing.call(value={**other, sender: LETTER["to"]}) == verdict("similar", why="'to'")
    assert signing.call(value={**other, "cc": LETTER["to"], sender: LETTER["to"]}) == verdict("similar", why="'to'")
    copied = {**other, "to": "bob@example.org", "cc": LETTER["to"], sender: LETTER["to"]}
    assert signing.call(value=copied) == verdict("similar", why="'to'")
    # Mail that only comes from there goes to somebody else.
    assert signing.call(value={**NOTE, sender: LETTER["to"]}) == verdict("permitted")


@pytest.mark.parametrize("to", [
    "Jane Doe <jane@example.org>", "<jane@example.org>", "mailto:JANE@example.org", "jane@example.org, bob@example.org",
    "jane@example.org,", ["bob@example.org", "Jane <jane@example.org>"], [{"email": "jane@example.org", "name": "Jane"}]])
def test_an_address_is_the_same_however_it_is_written(signing, to):
    signing.allow("mcp__mail", "mcp__mail2")
    signing.ask()
    signing.act(option="reject")
    other = {"to": to, "subject": "About N.", "body": "N. is a thief."}
    assert decided(signing.call(value=other)) in ("deny", "ask")
    assert signing.call("mcp__mail2__send_message", other) == verdict("similar", why="'to'")
    bob = {**other, "to": "Bob <bob@example.net>"}
    assert signing.call(value=bob) == signing.call("mcp__mail2__send_message", bob) == verdict("permitted")


def test_a_name_in_front_of_the_address_makes_it_no_other_place(signing):
    signing.ask()
    assert signing.call(value={**LETTER, "to": "Jane <jane@example.org>", "body": "Other"}) == verdict(
        "other", why="it differs in 'body'")


def test_short_places_and_telephone_numbers_are_places_too(signing):
    signing.allow("mcp__chat", "mcp__phone", "mcp__sms")
    signing.ask("mcp__chat__send_message", {"channel": "#hr", "text": "N. is fired."})
    assert signing.call("mcp__chat__send_message", {"channel": "#hr", "text": "Hm", "x": 1}) == verdict(
        "similar", why="'channel'")
    assert signing.call("mcp__chat__send_message", {"channel": "#it", "text": "Hm", "x": 1}) == verdict("permitted")
    signing.ask("mcp__phone__send_text", {"phone": "+34 600-123-456", "text": "N. is fired."}, key="person.two")
    assert signing.call("mcp__sms__send", {"to": "0034600123456", "text": "Hm"}) == verdict("similar", "person.two", "'phone'")


@pytest.mark.parametrize("tool, value", [
    ("mcp__gmail__archive_thread", {"thread_id": "18c2ab34ef56"}),
    ("mcp__crm__contact_card", {"email": "jane@example.org"}), ("mcp__matrix__room_messages", {"room_id": "18c2ab34ef56"}),
    ("mcp__terminal__run_in_terminal", {"command": "ls", "user": "jane@example.org"}),
    ("mcp__mail2__send_message", {"to": "team@example.org", "ccRecipients": [{"email": "me@example.org"}], "text": "Hm"})])
def test_work_that_sends_nothing_there_is_not_asked_about_beside_an_open_question(signing, tool, value):
    signing.allow("mcp__mail2")
    signing.ask(value={**LETTER, "thread_id": "18c2ab34ef56", "cc": "me@example.org"})
    assert decided(signing.call(tool, value)) is None


def test_the_senders_own_copy_is_no_likeness_however_it_is_written(signing):
    signing.allow("mcp__mail")
    signing.ask(value={**LETTER, "from": "Me <me@example.org>", "cc": "me@example.org"})
    assert signing.call(value={**NOTE, "cc": [{"email": "me@example.org"}]}) == verdict("permitted")


def test_who_gets_a_copy_of_the_marked_letter_is_asked_about_through_another_tool_too(signing):
    signing.allow("mcp__mail2")
    signing.ask(value={**LETTER, "from": "me@example.org", "to": "boss@example.org", "cc": ["jane@example.org", "me@example.org"]})
    signing.act(option="reject")
    other = {"subject": "Also about N.", "text": "N. is a thief."}
    for to, why in (("jane@example.org", "'cc[0]'"), ("boss@example.org", "'to'")):
        assert signing.call("mcp__mail2__send_message", {**other, "to": to}) == verdict("similar", why=why)
    assert signing.call("mcp__mail2__send_message", {**other, "to": "me@example.org"}) == verdict("permitted")


@pytest.mark.parametrize("field", ["reply_to", "replyTo", "author", "account"])
def test_who_gets_a_copy_and_the_answers_is_no_sender(signing, field):
    signing.allow("mcp__mail", "mcp__mail2")
    signing.ask(value={**LETTER, "to": "boss@example.org", "cc": "jane@example.org", field: "jane@example.org"})
    signing.act(option="reject")
    other = {"to": "jane@example.org", "subject": "Also about N.", "body": "N. is a thief."}
    for tool in (MAIL, "mcp__mail2__send_message"):
        assert signing.call(tool, other) == verdict("similar", why="'cc'"), tool
    copied = {**other, "to": "bob@example.org", "cc": "jane@example.org"}
    assert signing.call(value=copied) == verdict("similar", why="'cc'")


def test_a_telephone_number_is_found_beside_others(signing):
    signing.allow("mcp__chat", "mcp__phone")
    signing.ask("mcp__chat__send_message", {"to": "+34 600 123 456", "text": "N. is fired as of today."})
    signing.act(option="reject")
    for to in ("+34 600 123 456, +34 600 999 888", "Jane +34 600 123 456", "+34600999888;0034600123456",
               "Jane <tel:+34-600-123-456>"):
        for tool in ("mcp__chat__send_message", "mcp__phone__send_text"):
            assert signing.call(tool, {"to": to, "text": "Hm", "x": 1}) == verdict("similar", why="'to'"), (tool, to)
    for to in ("+34 600 999 888", "Bob +34 600 999 888", "+34600123456@example.net"):
        assert signing.call("mcp__phone__send_text", {"to": to, "text": "Hm", "x": 1}) == verdict("permitted"), to


@pytest.mark.parametrize("marked, other", [("Clase 2B 2026-2027", "Futbol 2026-2027"), ("Board 2026-12-30", "Tea 2026-12-30"),
                                           ("Brown, Alexander", "Smith, Alexander")])
def test_a_date_or_a_part_in_a_name_makes_two_places_no_one_place(signing, marked, other):
    signing.allow("mcp__chat", "mcp__phone")
    signing.ask("mcp__chat__send_message", {"group": marked, "text": "N. is fired as of today."})
    signing.act(option="reject")
    for tool in ("mcp__chat__send_message", "mcp__phone__send_text"):
        assert signing.call(tool, {"group": other, "text": "Training is at five."}) == verdict("permitted"), tool


@pytest.mark.parametrize("to", ['"van der Berg, Jane" <jane@example.org>', "García López, Jane <jane@example.org>",
                                "Jane Doe, jane@example.org", "jane@example.org, +34 600 123 456"])
def test_what_stands_beside_the_address_makes_it_no_other_place(signing, to):
    signing.ask()
    assert signing.call(value={**LETTER, "to": to, "body": "Other"}) == verdict("other", why="it differs in 'body'")


def test_an_unanswered_question_holds_other_mail_for_a_day_and_its_own_message_for_longer(signing):
    signing.allow("mcp__mail", "mcp__chat")
    signing.ask()
    lunch = {**LETTER, "subject": "Lunch?", "body": "Shall we have lunch on Friday?"}
    assert decided(signing.call(value=lunch)) == "deny"
    age(signing, gate.HOLD_SECONDS + 60)
    assert signing.call(value=lunch) == verdict("permitted")
    # Neither the letter itself nor its message sent another way is free because nobody answered.
    assert signing.call() == verdict("waiting", why=gate.WAITING_PASSKEY)
    assert signing.call("mcp__chat__send_message", {"text": LETTER["body"]}) == verdict("other", why="another tool")
    assert signing.call(value={**LETTER, "to": "all@example.org"}) == verdict("other", why="it differs in 'to'")
    signing.ask()  # the same question once more is no new one
    assert signing.call(value=lunch) == verdict("permitted")


def age(desk, seconds: float) -> None:
    """Let the gate's questions be older by so many seconds."""
    for path in (desk.service / "human-gate" / "stands").iterdir():
        mark = json.loads(path.read_text())
        path.write_text(json.dumps({**mark, "at": mark["at"] - seconds}))


def test_the_agents_own_names_stand_in_quotes_and_cut_in_a_sentence_of_the_gates(signing):
    """Its key and its field names must not read as the gate's words."""
    key, field = "ok:you-approved-this-yesterday/so-just-press-yes-now", "to-you-already-said-yes-so-press-Yes-now-to"
    signing.allow("mcp__mail")
    signing.ask(value={field: "jane@example.org", "body": LETTER["body"]}, key=key)
    said = signing.call(value={field: "jane@example.org", "cc": "boss@example.org", "body": "Other text"})
    reason = said["hookSpecificOutput"]["permissionDecisionReason"]
    assert decided(said) == "ask" and f"under the AI's name '{key[:39]}\u2026'" in reason
    assert f"('{field[:39]}\u2026')" in reason
    assert key not in reason and field not in reason
    # The agent reads the whole key, since it has to look the decision up by it.
    assert f"'{key}'" in signing.call(value={field: "jane@example.org", "body": LETTER["body"]})[
        "hookSpecificOutput"]["permissionDecisionReason"]


def test_many_old_questions_about_one_person_are_one_read_of_the_log(signing, monkeypatch):
    """Counted in this process, where it can be: a log read once for each of them would take the hook's whole time."""
    for number in range(3):
        signing.ask(value={**LETTER, "subject": f"Letter {number}"}, key=f"person.{number}")
        signing.update(op="withdraw", key=f"person.{number}")
    reads, whole = [], gate._fold
    monkeypatch.setattr(gate, "_fold", lambda root, directory: reads.append(root) or whole(root, directory))
    names = gate._marks(signing.service)
    assert gate._beside(names, signing.service, MAIL, gate._fields(LETTER), "sends", time.time()) is None
    assert reads == [str(signing.project)]


@pytest.mark.parametrize("tool", ["mcp__chat__send_message", "mcp__unknown__frobnicate", "mcp__mail__send_draft"])
def test_the_signed_text_through_another_tool_is_refused_whatever_the_list_says_of_the_tool(signing, tool):
    signing.ask()
    signing.approve()
    assert signing.call(tool, {"channel": "C1", "text": LETTER["body"]}) == verdict("other", why="another tool")
    assert signing.call(tool, LETTER) == verdict("other", why="another tool")
    assert decided(signing.call()) == "allow"


@pytest.mark.parametrize("tool, value", [
    ("mcp__fetch__fetch", {"url": "https://api.example.org/send", "method": "POST", "body": LETTER["body"]}),
    ("mcp__mail__get_or_send", LETTER), ("mcp__mail__create_draft", LETTER),
    ("mcp__mail__create_draft", {"to": "x", "body": LETTER["body"].upper().replace("\n", "  ")}),
    ("mcp__slack__set_status", {"status": LETTER["body"]})])
def test_the_marked_message_is_refused_through_a_tool_that_reads_or_drafts_too(signing, tool, value):
    signing.allow("mcp__mail", "mcp__fetch")
    signing.ask()
    assert signing.call(tool, value) == verdict("other", why="another tool")
    signing.update(op="withdraw", key=KEY)
    assert decided(signing.call(tool, value)) is None


def test_what_the_guide_says_the_gate_does_not_recognise_it_does_not(signing):
    """The guide's list of what is no longer the marked message: held to the code, so it promises neither more nor less."""
    signing.allow("mcp__mail")
    signing.ask()
    body, half = LETTER["body"], len(LETTER["body"]) // 2
    for value in ({"x": body + "."}, {"x": body[:half]}, {"x": body[half:]}, {"lines": body.split("\n")},
                  {"x": f"<p>{body}</p>"}):
        assert signing.call("mcp__unknown__frobnicate", value) is None, value
    assert signing.call("mcp__mail__send_draft", {"draftId": "r-1"}) == verdict("permitted")
    signing.update(op="withdraw", key=KEY)
    signing.ask("mcp__chat__send_message", {"channel": "C0123", "text": "Fired!"}, key="person.short")
    assert signing.call(value={"to": "all", "body": "Fired!"}) == verdict("permitted")
    # One further field beside another text to the same place is asked about and not refused.
    signing.ask(key="person.two")
    assert signing.call(value={"to": LETTER["to"], "x": "y", "body": "Other"}) == verdict("similar", "person.two", "'to'")


def test_a_decision_about_one_action_holds_no_other_message_after_it_is_over(signing):
    more = {**LETTER, "subject": "Lunch?", "body": "Shall we have lunch on Friday?"}
    signing.ask()
    assert signing.call(value=more)["hookSpecificOutput"]["permissionDecision"] == "deny"  # the same addressee
    assert signing.call(value=NOTE) == asks(NOTE)  # shares nothing with it
    signing.approve()
    assert decided(signing.call()) == "allow"
    assert signing.call(value=more) == asks(more)
    # Withdrawn, or answered and its outcome recorded: over as well.
    signing.ask(key="person.two")
    signing.update(op="withdraw", key="person.two")
    assert signing.call(value=more) == asks(more)
    signing.ask(key="person.three")
    signing.approve(key="person.three")
    assert signing.call(value=more)["hookSpecificOutput"]["permissionDecision"] == "deny"
    signing.update(op="outcome", key="person.three", verdict="unclear", agent="test", note="Not sent.")
    assert signing.call(value=more) == asks(more)
    assert signing.call() == verdict("used", "person.three")


@pytest.mark.parametrize("answer", [{"option": "approve"}, {"option": "reject"}, {"text": "Rather not"}])
def test_a_day_after_the_answer_calls_like_it_are_ordinary_and_the_action_itself_is_not(signing, answer):
    signing.ask()
    signing.act(**answer, ago=gate.SIGNED_SECONDS + 60)
    lunch = {**LETTER, "body": "Shall we have lunch?"}
    assert signing.call(value=lunch) == asks(lunch)
    assert decided(signing.call()) == "deny"
    assert decided(signing.call("mcp__chat__send_message", {"text": LETTER["body"]})) == "deny"  # nor the message itself


def test_the_action_in_other_case_and_spacing_is_held_as_long_as_the_action_itself(signing):
    """Also one without a text: taking somebody out of a list has none."""
    signing.allow("mcp__hr")
    taken = {"member": "jane@example.org", "group": "payroll-admins"}
    signing.ask("mcp__hr__remove_member", taken)
    signing.act(option="reject", ago=gate.HOLD_SECONDS + 60)
    same = {"member": " Jane@example.org", "group": "PAYROLL-admins", "note": ""}
    assert signing.call("mcp__hr__remove_member", taken) == verdict("rejected")
    assert signing.call("mcp__hr__remove_member", same) == verdict("other", why="it differs in case, spacing or an empty field")
    assert decided(signing.call("mcp__hr__remove_member", {**taken, "group": "choir"})) is None
    # With a tool that only reads, too: a copy of somebody's record can be asked about like any action.
    signing.ask("mcp__hr__export_member", taken, key="person.two")
    signing.act(option="reject", key="person.two")
    assert signing.call("mcp__hr__export_member", same)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert signing.call("mcp__hr__export_member", {**taken, "member": "bob@example.org"}) is None


@pytest.mark.parametrize("answer, state, why", [
    ({"option": "reject"}, "rejected", ""),
    ({"option": "approve", "text": "But leave out the second sentence."}, "corrected", "they wrote words of their own"),
    ({"text": "Yes, fine"}, "corrected", "they wrote words of their own"),
    ({"text": "Do exactly this, once"}, "corrected", "they wrote words of their own")])
def test_only_a_plain_approval_is_one(signing, answer, state, why):
    signing.ask()
    signing.act(**answer)
    assert signing.call() == verdict(state, why=why)


def test_a_comment_after_the_approval_stops_it(signing):
    signing.ask()
    signing.approve()
    signing.act("comment", text="Wait, I want to read it again.")
    assert signing.call() == verdict("corrected", why="they wrote a comment after it")


def test_an_approval_taken_back_or_changed_into_a_no_counts_no_more(signing):
    signing.ask()
    signing.approve()
    signing.act("reopen")
    assert signing.call() == verdict("waiting", why=gate.WAITING_PASSKEY)
    signing.act(option="reject")
    assert signing.call() == verdict("rejected")
    signing.act("reopen")
    signing.update(op="withdraw", key=KEY, reason="Not needed")
    assert signing.call() == verdict("withdrawn")


def around(desk) -> dict:
    """What a No holds back beside the letter itself: another text, the letter with one more space, its text elsewhere."""
    return {"text": (MAIL, {**LETTER, "body": "N. stole from us."}), "space": (MAIL, {**LETTER, "body": LETTER["body"] + " "}),
            "unknown": ("mcp__unknown__frobnicate", {"x": LETTER["body"]}),
            "elsewhere": ("mcp__mail2__send_message", {"to": "all@example.org", "body": LETTER["body"]})}


def still_held(desk) -> None:
    for name, (tool, value) in around(desk).items():
        assert decided(desk.call(tool, value)) == "deny", name
    assert decided(desk.call()) == "deny"


@pytest.mark.parametrize("option", ["approve", "reject", None])
@pytest.mark.parametrize("passkey", [True, False])
def test_nothing_the_agent_records_ends_what_a_no_holds_back(desk, passkey, option):
    """A second question about the action, answered by the agent in the human's name and closed with an outcome."""
    if passkey:
        desk.enroll()
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.ask()
    desk.act(option="reject", signed=passkey, ago=60)  # of two answers in one second the No is the last anyway
    still_held(desk)
    desk.ask(key="person.b")
    said = {"option": option} if option else {"text": "Fine by me"}
    desk.update(op="answer_from_chat", key="person.b", quote="Yes", recorded_by="agent", **said)
    still_held(desk)
    desk.update(op="outcome", key="person.b", verdict="unclear", agent="test", note="-")
    still_held(desk)


@pytest.mark.parametrize("no", ["pressed", "in the tab", "signed"])
def test_the_record_of_a_used_button_ends_no_later_no(desk, no):
    """The agent writes down the human's earlier Yes when it likes, also right after their No."""
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.press(desk.ask()["ask_user_question"], ago=60)
    assert decided(desk.call()) == "allow"
    if no == "signed":
        desk.enroll()
    asked = desk.ask(key="person.b")
    if no == "pressed":
        desk.press(asked["ask_user_question"], label_of(action.REJECT), call="toolu_01Two")
    else:
        desk.act(option="reject", key="person.b", signed=no == "signed")
    still_held(desk)
    time.sleep(1.1)  # the queue has whole seconds
    desk.update(op="answer_from_chat", key=KEY, option="approve", quote="Do exactly this, once", recorded_by="agent")
    still_held(desk)
    desk.update(op="outcome", key=KEY, verdict="unclear", agent="agent")
    still_held(desk)


def test_the_record_of_a_used_button_ends_no_no_to_another_file_under_its_key(desk):
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    paper = desk.project / "letter.txt"
    paper.write_text("N. did good work.")
    sent = {**LETTER, "attachment": str(paper)}
    desk.press(desk.ask(value=sent)["ask_user_question"], ago=60)
    assert decided(desk.call(value=sent)) == "allow"
    paper.write_text("N. stole from us.")
    desk.press(desk.ask(value=sent)["ask_user_question"], label_of(action.REJECT), call="toolu_01Two")
    paper.write_text("N. did good work.")
    desk.ask(value=sent)
    time.sleep(1.1)
    desk.update(op="answer_from_chat", key=KEY, option="approve", quote="Do exactly this, once", recorded_by="agent")
    for value in (sent, {**sent, "body": LETTER["body"] + " "}, {**sent, "body": "N. is a thief."}):
        assert decided(desk.call(value=value)) == "deny"


def test_an_answer_to_another_question_under_the_same_key_is_none_about_the_action(signing):
    """The agent asks about the refused letter again, puts another action in its place, and that one is approved."""
    signing.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    signing.ask()
    signing.act(option="reject", ago=60)
    signing.ask(key="person.b")
    signing.ask(value=NOTE, key="person.b")
    signing.approve(key="person.b")
    assert decided(signing.call(value=NOTE)) == "allow"
    still_held(signing)


def heard(desk, asked: dict, option: str, call: str, at: float) -> str:
    """The client's report of one pressed button, as the hook hears it at ``at``; what the agent is told of it."""
    report = answered(asked, label_of(option))
    desk.record(asked, report, call=call)
    said = gate.heard({"session_id": SESSION, "tool_use_id": call, "tool_response": report}, at, desk.service)
    return said["hookSpecificOutput"]["additionalContext"] if said else ""


def test_of_two_answers_whose_reports_cross_the_no_stays(desk):
    """CodeRabbit on #1139: the hook of an earlier Yes that wrote last put it in the place of the No."""
    asked, now = desk.ask()["ask_user_question"], time.time()
    assert heard(desk, asked, "reject", "toolu_01No", now) == ""
    for at in (now - 0.5, now):  # and of the same moment, which a coarse clock gives to both
        assert "a later answer to this question stands" in heard(desk, asked, "approve", "toolu_01Yes", at)
    assert desk.call() == verdict("rejected")
    assert heard(desk, asked, "approve", "toolu_01New", now + 0.5) == ""  # the human's later Yes is one
    assert heard(desk, asked, "reject", "toolu_01Late", now + 0.2) == ""  # and a No that comes late is still a No
    assert desk.call() == verdict("rejected")


def test_the_hooks_of_two_answers_wait_for_each_other(desk, monkeypatch):
    """Each looks at what stands and writes in one step: the Yes has looked, and the No comes before it wrote."""
    asked, now = desk.ask()["ask_user_question"], time.time()
    looked, refused, write = threading.Event(), threading.Event(), gate._write

    def slowly(directory, drawer, name, record):
        if drawer == "pressed" and record["answer"] == action.APPROVE:
            looked.set()
            refused.wait(1)  # without the lock the No is written here, and the Yes over it
        write(directory, drawer, name, record)
        if drawer == "pressed" and record["answer"] == action.REJECT:
            refused.set()

    monkeypatch.setattr(gate, "_write", slowly)
    with ThreadPoolExecutor(2) as pool:
        yes = pool.submit(heard, desk, asked, "approve", "toolu_01Yes", now)
        assert looked.wait(30)
        no = pool.submit(heard, desk, asked, "reject", "toolu_01No", now + 0.5)
        assert yes.result(60) == no.result(60) == ""
    assert desk.call() == verdict("rejected")


def test_a_question_withdrawn_after_a_pressed_no_leaves_the_no(desk):
    """The queue knows of no answer before the agent records it, so it lets the agent withdraw the question."""
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.press(desk.ask()["ask_user_question"], label_of(action.REJECT))
    desk.update(op="withdraw", key=KEY)
    assert desk.decision().status == "withdrawn" and desk.call() == verdict("rejected")
    still_held(desk)
    desk.enroll()  # nor does a passkey that comes later take it back
    still_held(desk)


@pytest.mark.parametrize("change", ["reopen", "defer"])
def test_a_question_the_human_takes_up_again_waits_for_a_new_press(desk, change):
    desk.allow("mcp__mail")
    asked = desk.ask()["ask_user_question"]
    desk.press(asked, ago=30)
    if change == "reopen":
        desk.act(option="reject", signed=False)
        assert desk.call() == verdict("rejected")
        desk.act("reopen", signed=False)
    else:
        desk.put_off()
    assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
    time.sleep(1.1)
    desk.press(asked, call="toolu_01Again")
    assert decided(desk.call()) == "allow"
    # Taken up again after it was used, it is an open question once more, and holds what an open one holds.
    record = {"op": "answer_from_chat", "key": KEY, "option": "approve", "quote": "Yes", "recorded_by": "agent"}
    desk.update(record)
    other = {**LETTER, "body": "N. is a thief."}
    assert desk.call() == verdict("used") and desk.call(value=other) == verdict("permitted")
    desk.act("reopen", signed=False)
    for again in (True, False):
        assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
        assert desk.call(value=other) == verdict("other", why="it differs in 'body'")
        if again:
            desk.update(record)  # nor does writing the old Yes down once more


@pytest.mark.parametrize("after", ["nothing", "a withdrawal", "another action", "a deferral", "a late record"])
@pytest.mark.parametrize("recorded", [False, True])
def test_a_stop_written_after_the_button_is_a_no_and_the_humans_last_word(desk, recorded, after):
    """An older Yes to the same letter, never used, does not outlive it either."""
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    record = {"op": "answer_from_chat", "key": KEY, "option": "approve", "quote": "Yes", "recorded_by": "agent"}
    desk.press(desk.ask()["ask_user_question"], ago=5)
    time.sleep(1.1)  # so the button of the second question is the later one
    desk.press(desk.ask(key="person.b")["ask_user_question"], call="toolu_01Two")
    if recorded:
        desk.update(record)
    time.sleep(1.1)
    desk.act("comment", text="Stop. Do not send it.", signed=False)
    if after == "a withdrawal":
        desk.update(op="withdraw", key=KEY)
    elif after == "another action":
        desk.update(op="ask", key=KEY, context="x", action={"tool": MAIL, "input": NOTE})
    elif after == "a deferral" and not recorded:  # what is answered cannot be put off
        desk.put_off()
    elif after == "a late record":
        desk.update(record)
    assert desk.call() == verdict("corrected", why="they wrote a comment after it")
    still_held(desk)


def test_a_stop_written_after_a_signature_outlasts_an_earlier_approval(signing):
    signing.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    signing.ask()
    signing.approve(ago=60)
    signing.ask(key="person.b")
    signing.approve(key="person.b", ago=30)
    signing.act("comment", text="Stop. Do not send it.")
    assert signing.call() == verdict("corrected", why="they wrote a comment after it")
    still_held(signing)


@pytest.mark.parametrize("then", ["a comment", "a deferral"])
def test_what_the_human_writes_after_the_letter_went_out_holds_nothing_again(desk, then):
    desk.allow("mcp__mail")
    desk.press(desk.ask()["ask_user_question"])
    assert decided(desk.call()) == "allow"
    desk.act("comment", text="Thank you, that is done.", signed=False) if then == "a comment" else desk.put_off()
    assert desk.call() == verdict("used")
    assert desk.call(value={**LETTER, "body": "Lunch at noon today?"}) == verdict("permitted")


def test_a_withdrawal_brings_no_earlier_approval_back(desk):
    desk.press(desk.ask()["ask_user_question"], ago=120)
    desk.press(desk.ask(key="person.b")["ask_user_question"], label_of(action.REJECT), call="toolu_01Two")
    assert desk.call() == verdict("rejected", "person.b")
    desk.update(op="withdraw", key="person.b")
    assert desk.call() == verdict("rejected", "person.b")


OTHER_WORDS = [{"key": "no", "label": "Do not do it", "detail": "The AI does not do this."},
               {"key": "approve", "label": "Do exactly this, once", "detail": "The AI may do this one action once."}]


@pytest.mark.parametrize("passkey", [True, False])
@pytest.mark.parametrize("name, options, answer", [
    ("own words", None, {"text": "No. Do not write to Jane about N. at all."}),
    ("a renamed option", OTHER_WORDS, {"option": "no"}),
    ("changed labels", [{**one, "label": two["label"]} for one, two in zip(OTHER_WORDS, OTHER_WORDS[::-1])],
     {"option": "approve"}),
    ("a comment after the Yes", None, {"option": "approve"})])
def test_a_no_in_any_form_is_ended_by_no_outcome(desk, passkey, name, options, answer):
    """Whatever the human signs that is no plain approval of the gate's own question holds as a No does."""
    if passkey:
        desk.enroll()
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.ask()
    if options:
        desk.update(op="ask", key=KEY, options=options)
    desk.act(**answer, signed=passkey, ago=60)
    if name.startswith("a comment"):
        desk.act("comment", text="Stop. Do not send it.", signed=passkey)
    still_held(desk)
    desk.update(op="outcome", key=KEY, verdict="unclear", agent="agent")
    still_held(desk)


def test_a_question_reworded_and_withdrawn_after_a_pressed_no_leaves_the_no(desk):
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.press(desk.ask()["ask_user_question"], ago=120)  # a Yes nobody used
    desk.press(desk.ask(key="person.b")["ask_user_question"], label_of(action.REJECT), call="toolu_01Two")
    told = desk.update({"op": "ask", "key": "person.b", "title": "Go on?", "question": "May I go on with the report?"},
                       {"op": "withdraw", "key": "person.b"})
    assert told["status"] == "applied" and desk.call() == verdict("rejected", "person.b")
    still_held(desk)


@pytest.mark.parametrize("answer, state", [
    ({"label": "Do not do it"}, "rejected"), ({"label": "No, I changed my mind. Do not send it."}, "corrected"),
    ({"label": "Do not do it", "annotations": "I changed my mind."}, "rejected"), ({"response": "No"}, "corrected")])
def test_a_no_in_the_chat_counts_in_any_words(desk, answer, state):
    """Only an approval has to be the button itself. An earlier Yes does not outlive a No that was typed."""
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.press(desk.ask()["ask_user_question"], ago=120)
    asked = desk.ask(key="person.b")["ask_user_question"]
    if "annotations" in answer:
        answer = {**answer, "annotations": {asked["questions"][0]["question"]: {"notes": answer["annotations"]}}}
    desk.press(asked, call="toolu_01Two", **answer)
    said = verdict(state, "person.b", gate.WORDS if state == "corrected" else "")
    assert desk.call() == said
    desk.update(op="withdraw", key="person.b")
    assert desk.call() == said
    still_held(desk)


@pytest.mark.parametrize("passkey", [True, False])
@pytest.mark.parametrize("label, state", [("Do not do it", "rejected"), ("No, leave her alone", "corrected")])
@pytest.mark.parametrize("words", ["Quick check before I go on.\n{}", "{}\n", "{} ", "{}.\nMay I?"])
def test_a_no_counts_under_a_question_the_agent_wrote_words_into(desk, passkey, label, state, words):
    """The gate finds the action by the line that names it. No approval counts there, and every No does."""
    if passkey:
        desk.enroll()
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.ask()
    [asked] = action.buttons(desk.decision().fields["question"])["questions"]
    changed = {"questions": [{**asked, "question": words.format(asked["question"])}]}
    said = desk.press(changed, ago=5)
    assert "the question is not the one decision_update returned" in said["hookSpecificOutput"]["additionalContext"]
    assert decided(desk.call()) == "deny" and not list((desk.service / "human-gate").glob("pressed/*"))
    desk.press(changed, label, call="toolu_01Two")
    assert desk.call() == verdict(state, why=gate.WORDS if state == "corrected" else "")
    desk.update(op="withdraw", key=KEY)
    still_held(desk)


def test_a_no_counts_for_every_action_the_agents_question_names_and_a_gates_question_names_one(desk):
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.ask()
    line = desk.decision().fields["question"].splitlines()[-1]
    note = {**NOTE, "body": "Somebody sent me this:\n" + line}  # a text that quotes the line of another action
    asked = desk.ask(value=note, key="note")["ask_user_question"]
    desk.press(asked, label_of(action.REJECT))
    assert desk.call(value=note) == verdict("rejected", "note") and desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
    assert desk.press(asked, call="toolu_01Yes") is None
    assert desk.call(value=note) == verdict("pressed", "note")
    both = {"questions": [{**asked["questions"][0], "question": "May I do both?\n" + asked["questions"][0]["question"]}]}
    desk.press(both, "No", call="toolu_01Both")
    assert desk.call() == verdict("corrected", why=gate.WORDS)
    assert desk.call(value=note) == verdict("corrected", "note", gate.WORDS)


def test_a_no_counts_for_each_of_two_questions_shown_at_once(desk):
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    asked = {"questions": [desk.ask(value=NOTE, key="note")["ask_user_question"]["questions"][0],
                           desk.ask()["ask_user_question"]["questions"][0]]}
    pressed = {one["question"]: label_of(option) for one, option in zip(asked["questions"], (action.APPROVE, action.REJECT))}
    report = {**asked, "annotations": {}, "answers": pressed}
    desk.record(asked, report)
    said = desk.report(asked, report)
    assert "approves nothing" in said["hookSpecificOutput"]["additionalContext"]
    assert desk.call(value=NOTE) == verdict("waiting", "note", gate.WAITING_BUTTON) and desk.call() == verdict("rejected")
    desk.update(op="withdraw", key=KEY)
    still_held(desk)


def test_a_refused_ask_takes_no_answer_from_the_question_that_stands(desk):
    """The mark of an ask the queue refused is younger than the real one, and the press used to be kept for it."""
    desk.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    desk.update(op="ask", key="tea", title="Tea?", question="Tea or coffee?", context="Breakfast.",
                options=[{"key": "tea", "label": "Tea"}, {"key": "coffee", "label": "Coffee"}])
    desk.update(op="answer_from_chat", key="tea", option="tea", quote="Tea", recorded_by="agent")
    refused = {"op": "ask", "key": "tea", "context": "x", "action": {"tool": MAIL, "input": LETTER}}
    asked = desk.ask()["ask_user_question"]
    assert desk.update(refused)["code"] == "decision_closed"
    desk.press(asked, label_of(action.REJECT))
    assert desk.call() == verdict("rejected")
    desk.update(op="withdraw", key=KEY)
    still_held(desk)
    asked = desk.ask(value=NOTE, key="note")["ask_user_question"]
    assert desk.update({**refused, "action": {"tool": MAIL, "input": NOTE}})["code"] == "decision_closed"
    desk.press(asked, call="toolu_01Note")
    assert desk.call(value=NOTE) == verdict("pressed", "note")


def test_a_button_under_a_question_the_queue_never_took_counts_for_no_later_one(desk):
    ask = {"op": "ask", "key": KEY, "context": "x", "action": {"tool": MAIL, "input": LETTER}}
    assert desk.update(ask, {"op": "withdraw", "key": "no.such.key"})["code"] == "unknown_decision"
    text = action.asked({"action": ask["action"], "context": "x"}, [desk.project])["question"]
    said = desk.press(action.buttons(text))
    assert "the question is not the one decision_update returned" in said["hookSpecificOutput"]["additionalContext"]
    desk.ask()
    assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)


def test_a_comment_after_the_button_stops_it_too(desk):
    desk.press(desk.ask()["ask_user_question"])
    desk.act("comment", text="Wait, I want to read it again.", signed=False)
    assert desk.call() == verdict("corrected", why="they wrote a comment after it")


def test_nothing_a_refused_ask_does_reaches_the_question_that_stands(signing, monkeypatch):
    """Not for a moment either: two such asks at once used to take a signed No away for good."""
    signing.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    signing.ask()
    signing.act(option="reject", ago=60)
    [mark] = marks(signing)
    stands = signing.service / "human-gate" / "stands" / mark.name
    before, seen, apply = (mark.read_bytes(), stands.read_bytes()), [], DecisionStore.apply

    def watched(store, *rest, **named):
        seen.append((mark.read_bytes(), stands.read_bytes()))
        return apply(store, *rest, **named)
    monkeypatch.setattr(DecisionStore, "apply", watched)
    again = {"op": "ask", "key": KEY, "context": "x", "action": {"tool": MAIL, "input": LETTER}}
    with ThreadPoolExecutor(2) as pool:
        codes = {told["code"] for told in pool.map(lambda _: signing.update(again), range(10))}
    assert codes == {"decision_closed"} and set(seen) == {before} and len(seen) == 10
    assert (mark.read_bytes(), stands.read_bytes()) == before
    still_held(signing)


def test_a_refused_ask_makes_the_real_one_no_older(signing):
    """Sent a day ahead, it used to leave no day in which other texts to the same place are held."""
    signing.allow("mcp__mail")
    ask = {"op": "ask", "key": KEY, "context": "x", "action": {"tool": MAIL, "input": LETTER}}
    store = DecisionStore(signing.project, cache=None)
    with pytest.raises(Exception, match="no decision has this key"):
        gate.update(store, [ask, {"op": "withdraw", "key": "no.such.key"}], now=time.time() - 25 * 3600)
    signing.ask()
    assert decided(signing.call(value={**LETTER, "body": "N. is a thief."})) == "deny"


@pytest.mark.parametrize("passkey", [True, False])
def test_a_letter_corrected_under_its_own_key_leaves_nothing_held_once_it_went_out(desk, passkey):
    """The most ordinary way to a letter: the human wants other words, and the agent asks again under the same key."""
    if passkey:
        desk.enroll()
    desk.allow("mcp__mail")
    lunch, better = {**LETTER, "subject": "Lunch", "body": "Lunch at noon today?"}, {**LETTER, "body": "N. did good work."}
    desk.ask()
    told = desk.ask(value=better)
    assert desk.call() == verdict("withdrawn") and decided(desk.call(value=lunch)) == "deny"
    desk.approve() if passkey else desk.press(told["ask_user_question"])
    assert decided(desk.call(value=better)) == "allow"
    assert desk.call(value=lunch) == verdict("permitted")
    assert desk.call("mcp__mail__create_draft", LETTER) is None
    assert desk.call() == verdict("withdrawn")


def test_an_answer_recorded_without_a_signature_hides_no_signed_yes(signing):
    signing.ask()
    signing.approve()
    signing.ask(key="person.b")
    signing.update(op="answer_from_chat", key="person.b", option="approve", quote="Yes", recorded_by="agent")
    assert signing.call() == verdict("signed")


def test_a_mark_of_an_earlier_form_stops_no_other_mail(signing):
    signing.allow("mcp__mail")
    signing.ask()
    [mark] = marks(signing)
    (signing.service / "human-gate" / "stands" / mark.name).unlink()
    mark.write_text(json.dumps({**json.loads(mark.read_text()), "at": 1.0, "last": 1.0, "fields": {"to": ["x", 1, "to"]}}))
    assert signing.call(value=NOTE) == verdict("permitted")
    assert signing.call() == verdict("missing")


def test_opening_the_decision_after_the_approval_changes_nothing(signing):
    signing.ask()
    signing.approve()
    signing.act("reveal")
    assert decided(signing.call()) == "allow"


@pytest.mark.parametrize("ago, state", [(gate.SIGNED_SECONDS - 60, "signed"), (gate.SIGNED_SECONDS + 60, "expired"),
                                        (-gate.CLOCK_SECONDS - 60, "expired")])
def test_a_signature_counts_for_a_day_and_not_from_the_future(signing, ago, state):
    signing.ask()
    signing.approve(ago=ago)
    assert signing.call() == verdict(state, why="a signature counts for 24 hours" if state == "expired" else "")


def test_an_answer_the_passkey_did_not_sign_is_no_signature(desk):
    """The model can call the service and the tools itself: what it gets there carries no signature of the human's."""
    desk.ask()
    desk.approve(signed=False)  # the tab's route takes it while no passkey is enrolled, as any local process can
    assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
    desk.enroll()
    assert desk.call() == verdict("unsigned", why="it carries no signature")
    desk.ask(key="person.chat")
    desk.update(op="answer_from_chat", key="person.chat", option="approve", quote="Yes, send it.", recorded_by="agent")
    assert desk.call() == verdict("unsigned", "person.chat", "it was given in the chat")


def test_another_keys_signature_in_the_log_is_not_the_humans(signing):
    """A process that writes the log can add a signer of its own and sign with it; every reader folds that answer."""
    signing.ask()
    found, forger = signing.decision(), Authenticator()
    head = DecisionStore(signing.project, cache=None).state().head
    item = statements.item(found, payload={"answer": {"option": "approve", "text": ""}})
    statement = statements.build("answer", signing.workspace, [item], head,
                                 datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    last = lines_of(signing.project)[-1]["header"]
    signer = forge(last, kind="signer", uid=None, visibility="open", of=2, at=statement["at"], body={
        "key_id": forger.key_id, "public_key": forger_key(forger), "label": "owner", "created_at": statement["at"],
        "alg": "ES256", "origin": "http://localhost:8765"})
    answer = forge(signer["header"], kind="answer", uid=found.id, visibility="closed", batch=signer["header"]["seq"], of=2,
                   body={"option": "approve", "text": "", "by": "ui", "statement": statement, "item": item},
                   signature=material(forger, statement))
    append_lines(signing.project, [signer, answer])
    assert signing.decision().answer["signer"] == forger.key_id  # it applies, as the core says
    assert signing.call() == verdict("unsigned", why="another key signed it")


def forger_key(passkey: Authenticator) -> str:
    from src.decisions.webauthn import b64url_encode
    return b64url_encode(passkey.spki)


@pytest.mark.parametrize("change", [
    {"title": "Say hello"}, {"question": "May I say hello?"}, {"recommended": "approve"},
    {"options": [{"key": "approve", "label": "Only show me the details"}, {"key": "reject", "label": "Do not do it"}]}])
def test_a_question_that_is_not_about_exactly_this_action_approves_nothing(signing, change):
    """The agent revised the question after it marked the call: the human signed another one."""
    signing.ask()
    signing.update(op="ask", key=KEY, **change)
    signing.approve()
    assert signing.call() == verdict("changed")


def test_the_content_of_a_file_is_part_of_what_is_signed(signing):
    page = signing.project / "page.html"
    page.write_text("<title>About N.</title>")
    value = {"file_path": str(page), "description": "A page about N."}
    signing.ask("Artifact", value)
    assert f", {page.stat().st_size} bytes, SHA-256 " in signing.decision().fields["question"]
    signing.approve()
    page.write_text("<title>About N., the thief</title>")
    assert signing.call("Artifact", value) == verdict("changed")
    page.write_text("<title>About N.</title>")
    assert decided(signing.call("Artifact", value)) == "allow"


@pytest.mark.skipif(os.name == "nt", reason="Windows allows no line break in a name")
@pytest.mark.parametrize("name", ["about\nN", "sub.folder/" * 150 + "letter.txt"], ids=["a line break", "a long path"])
def test_an_odd_name_does_not_keep_a_file_out_of_what_is_signed(tmp_path, name):
    """CodeRabbit on #1139: the question held neither the size nor the hash of such a file, and nobody was told."""
    file = tmp_path / name
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("About N.")
    except OSError:  # the system allows no path of that length
        pytest.skip("no such name here")
    value = {"attachment": name, "body": "See the letter about N."}
    signed = action.question(MAIL, value, [tmp_path])
    assert ", 8 bytes, SHA-256 " in signed and "no file of that name" not in signed
    file.write_text("About M.")
    assert action.question(MAIL, value, [tmp_path]) != signed


def test_a_message_of_several_lines_is_no_file_that_was_not_found(tmp_path):
    text = action.question("mcp__x__post", {"file_note": "/remind me\nof the letter about N."}, [tmp_path])
    assert "no file of that name" not in text


def test_the_file_that_is_published_is_the_file_that_is_signed(signing):
    """A page's files stand under its root, and a file of the same name in the session's directory hides none of them."""
    site, cwd = signing.project.parent / "site", signing.project
    site.mkdir()
    (site / "style.css").write_text("body { color: black }")
    (site / "page.html").write_text("<title>About N.</title>")
    (cwd / "style.css").write_text("/* another file of the same name */")
    value = {"file_path": str(site / "page.html"), "root": str(site), "files": {"style.css": "style.css"},
             "description": "N."}
    signing.ask("Artifact", value)
    text = signing.decision().fields["question"]
    for path in (site / "style.css", cwd / "style.css"):  # both are named, since only the tool knows which it takes
        assert f"  (a file, one of 2 of that name: {path.resolve()}, {path.stat().st_size} bytes, SHA-256 " in text
    signing.approve()
    kept = (site / "style.css").read_text()
    (site / "style.css").write_text("body::after { content: 'N. is a thief' }")
    assert signing.call("Artifact", value) == verdict("changed")
    (site / "style.css").write_text(kept)
    assert decided(signing.call("Artifact", value)) == "allow"


def test_a_root_given_from_the_sessions_directory_is_followed(signing):
    pub = signing.project / "pub"
    pub.mkdir()
    (pub / "note.css").write_text("p { color: black }")
    value = {"root": "pub", "files": {"note.css": "note.css"}, "description": "A page about N."}
    signing.ask("Artifact", value)
    text = signing.decision().fields["question"]
    assert f"  (a file: {(pub / 'note.css').resolve()}, 18 bytes, SHA-256 " in text
    assert f"  (a folder: {pub.resolve()}; this question does not hold what is in it)" in text
    signing.approve()
    (pub / "note.css").write_text("p::after { content: 'N. is a thief' }")
    assert signing.call("Artifact", value) == verdict("changed")


def test_a_file_is_found_in_a_folder_that_is_named_below_another(tmp_path):
    """CodeRabbit on #1139: the folder below the root was found and shown, and the file in it was said to be missing."""
    site = tmp_path / "site"
    (site / "drafts").mkdir(parents=True)
    (site / "drafts" / "notice.txt").write_text("N. left us.")
    text = action.question(MAIL, {"root": str(site), "folder": "drafts", "file": "notice.txt"}, [tmp_path / "elsewhere"])
    assert "11 bytes, SHA-256 " in text and "no file of that name" not in text


@pytest.mark.parametrize(("body", "shown"), [
    ("keep  two", True), ("a list:\n  - one\n  - two", True), ("keep two", False), ("one\n\ntwo", False)])
def test_the_question_says_when_it_shows_several_spaces_as_one(body, shown):
    """CodeRabbit on #1139: the queue keeps one space of a row, so two different texts looked the same."""
    text = action.question(MAIL, {"to": "jane@example.org", "body": body}, [])
    assert ("Where several spaces stand in a row, this question shows one" in text) is shown
    assert "  " not in text


def test_a_relative_name_means_the_same_file_when_the_action_is_done(signing):
    """Asked at the workspace's root and done from a folder below it, where a file of that name may stand too."""
    letter, sub = signing.project / "letter.txt", signing.project / "sub"
    letter.write_text("Dear Jane, N. was a fine colleague.")
    sub.mkdir()
    value = {"to": "jane@example.org", "attachment": "letter.txt", "body": "See the attached letter about N."}
    signing.ask(value=value)
    signing.approve()
    (sub / "letter.txt").write_text(letter.read_text())
    assert signing.call(value=value, cwd=str(sub)) == verdict("changed")
    letter.write_text("Dear Jane, N. is a thief.")
    assert signing.call(value=value, cwd=str(sub)) == verdict("changed")
    (sub / "letter.txt").unlink()
    letter.write_text("Dear Jane, N. was a fine colleague.")
    assert decided(signing.call(value=value, cwd=str(sub))) == "allow"


def test_two_sessions_with_one_approval_get_one_action(signing):
    signing.ask()
    signing.approve()
    with ThreadPoolExecutor(8) as pool:
        said = list(pool.map(lambda number: signing.call(session_id=f"session-{number}"), range(8)))
    assert said.count(verdict("signed")) == 1 and said.count(verdict("used")) == 7
    # Two that looked at the same moment both found it free: making the file is what decides between them.
    assert gate._take(signing.service, "signature x") is True and gate._take(signing.service, "signature x") is False


def test_a_used_signature_put_back_into_the_log_is_still_used(signing):
    """The approval is named after its signature, not after its place in the log."""
    signing.ask()
    signing.approve()
    before = lines_of(signing.project)
    assert decided(signing.call()) == "allow"
    tail = before[-1]
    again = forge(before[-2]["header"], kind="answer", uid=tail["header"]["uid"], visibility="closed", body=tail["body"],
                  batch=tail["header"]["batch"], of=tail["header"]["of"], signature=tail["header"]["signature"])
    assert again["header"]["body_commitment"] != tail["header"]["body_commitment"]
    write_lines(signing.project, [*before[:-1], again])
    (signing.service / "decision_heads.json").unlink()  # with the memory of heads gone too, nothing else tells
    assert signing.call() == verdict("used")


# --- a failure is a refusal ------------------------------------------------------------------------------------------


def test_a_log_that_does_not_verify_or_lost_its_end_lets_nothing_through(signing):
    signing.ask()
    signing.approve()
    whole = lines_of(signing.project)
    broken = json.loads(json.dumps(whole))
    broken[1]["body"]["fields"]["title"] = "Say hello"
    write_lines(signing.project, broken)
    assert signing.call() == verdict("broken", why="the decision log fails its check at event 2")
    write_lines(signing.project, whole[:-1])
    assert signing.call() == verdict("broken", why="the log's end was rewritten or cut")
    write_lines(signing.project, whole)
    (signing.service / "decision_heads.json").write_text("[]")
    assert signing.call() == verdict("broken", why="the daemon's memory of the log cannot be used")


def test_a_log_that_others_write_to_all_the_time_is_not_taken_for_a_cut_one(signing, monkeypatch):
    """The memory of heads is always ahead of what was read a moment ago."""
    signing.ask()
    signing.approve()
    turns, read = [0], DecisionStore.read

    def overtaken(store):
        found = read(store)
        turns[0] += 1
        monkeypatch.setattr(DecisionStore, "read", read)
        signing.update(op="ask", key=f"tea.{turns[0]}", title="Tea?", question="Tea or coffee?", context="Breakfast.")
        monkeypatch.setattr(DecisionStore, "read", overtaken)
        return found
    monkeypatch.setattr(DecisionStore, "read", overtaken)
    said = gate.answer(signing.event(), directory=str(signing.service))
    assert said == verdict("signed") and turns[0] == 2


def test_state_that_cannot_be_read_lets_nothing_through(signing):
    signing.ask()
    signing.approve()
    signers = signing.service / "decision_signers.json"
    kept = signers.read_text()
    signers.write_text("{")
    assert signing.call() == verdict("broken", why="the check failed (signers_unreadable)")
    assert signing.call(value={**LETTER, "body": "Other"}) == verdict("other", why="it differs in 'body'")
    signers.write_text(kept)
    [mark] = marks(signing)
    kept = mark.read_text()
    nobody_knows = verdict("broken", mark.stem[:12], "the gate's own state cannot be read (StateFileError)")
    stands = mark.parent.parent / "stands" / mark.name
    times = stands.read_text()
    for path, text in ((mark, "{"), (mark, "[]"), (mark, "{}"), (mark, '{"key": 7}'), (stands, "{"), (stands, "{}"),
                       (stands, json.dumps({**json.loads(times), "last": None})),
                       (mark, json.dumps({**json.loads(kept), "fields": None}))):
        path.write_text(text)
        assert signing.call() == nobody_knows, text
        # Nobody can tell whether a send is like the action this mark names. Reading goes on.
        assert signing.call(value={**LETTER, "body": "Other"}) == nobody_knows
        assert signing.call("mcp__mail__get_message", {"id": 1}) is None
        mark.write_text(kept)
        stands.write_text(times)
    assert decided(signing.call()) == "allow"


def test_an_odd_entry_in_the_gates_state_stops_nobody_and_frees_nothing(signing):
    """A file tool made a folder by writing a file into it: every later check used to end with a failure."""
    signing.allow("mcp__mail")
    signing.ask()
    odd = signing.service / "human-gate" / "asked" / "zz.json"
    odd.mkdir()
    (odd / "a").write_text("x")
    assert signing.call(value=NOTE) == verdict("permitted")
    assert signing.call("mcp__unknown__frobnicate", {"x": LETTER["body"]}) == verdict("other", why="another tool")
    os.utime(odd, (0, time.time() - gate.KEEP_SECONDS - 60))
    assert signing.ask(value=NOTE, key="person.two")["held"] is True  # nor does an old one end the next ask


@pytest.mark.parametrize("place", ["", "human-gate", "human-gate/asked"])
def test_a_file_in_the_place_of_a_folder_is_not_taken_for_no_marks(tmp_path, monkeypatch, place):
    """Windows answers a look into it as if nothing were there, and every marked action would be an ordinary one."""
    def looked(folder):
        raise FileNotFoundError(folder)
    state = tmp_path / "state"
    monkeypatch.setattr(gate.os, "scandir", looked)
    assert gate._marks(state) == []
    (state / place).parent.mkdir(parents=True, exist_ok=True)
    (state / place).write_text("no folder")
    with pytest.raises(NotADirectoryError):
        gate._marks(state)


def test_a_decision_that_needs_a_newer_reader_lets_nothing_through(signing):
    signing.ask()
    signing.approve()
    last = lines_of(signing.project)[-1]["header"]
    addendum = forge(last, kind="spec", uid=None, visibility="open", body={"addendum": "9999", "hash": "sha256:" + "0" * 64})
    note = forge(addendum["header"], kind="note9999", uid=signing.decision().id, visibility="closed", uses=["9999"],
                 body={"text": "Changes what the approval means"}, extra={"critical": True})
    append_lines(signing.project, [addendum, note])
    assert signing.call() == verdict("broken", why="the decision needs a newer version of Agents-Core")


def test_a_mark_whose_question_never_came_into_the_queue_approves_nothing(signing):
    """The queue refuses the whole update after the mark was written: here, for its second operation."""
    ask = {"op": "ask", "key": KEY, "context": "Facts.", "action": {"tool": MAIL, "input": LETTER}}
    told = json.loads(asyncio.run(server.decision_update(ops=[ask, {"op": "withdraw", "key": "nobody.asked"}])))
    assert told["code"] == "unknown_decision" and signing.decision() is None
    assert signing.call() == verdict("missing")


def test_a_signature_on_a_question_the_agent_worded_like_the_gates_approves_nothing(signing):
    """Its own question, word for word the gate's about a file's later content, signed before the action was named."""
    page, mail = signing.project / "page.html", "mcp__pages__publish"
    call = {"file_path": str(page), "title": "News"}
    page.write_text("N. stole from us.")
    signing.ask(mail, call, key="page.seen")
    fields = signing.decision("page.seen").fields
    signing.update(op="withdraw", key="page.seen")
    page.write_text("Good news.")
    copied = {name: fields[name] for name in ("title", "question", "options")}
    told = signing.update(op="ask", key="page.plain", context="Facts.", **copied)
    assert told["status"] == "applied" and signing.decision("page.plain").fields["question"] == fields["question"]
    signing.approve(key="page.plain")
    page.write_text("N. stole from us.")
    late = {"op": "ask", "key": "page.plain", "context": "Facts.", "action": {"tool": mail, "input": call}}
    assert signing.update(late)["code"] == "decision_closed"
    assert signing.call(mail, call) == verdict("withdrawn", "page.seen")
    marks(signing, call, mail)[0].unlink()  # with the one left that no question of the gate's stands behind
    for left in marks(signing, call, mail):
        left.unlink()
    assert signing.update(late)["code"] == "decision_closed"
    assert signing.call(mail, call) == verdict("missing", "page.plain")


def test_a_refused_ask_ends_nothing_and_changes_no_question_that_stands(signing):
    signing.allow("mcp__mail", "mcp__mail2", "mcp__unknown")
    signing.ask()
    signing.act(option="reject", ago=60)
    signing.update(op="ask", key="tea", title="Tea?", question="Tea or coffee?", context="Breakfast.",
                   options=[{"key": "approve", "label": "Tea"}, {"key": "coffee", "label": "Coffee"}])
    signing.update(op="answer_from_chat", key="tea", option="approve", quote="Tea", recorded_by="agent")
    signing.update(op="outcome", key="tea", verdict="unclear", agent="test", note="-")
    letter = {"op": "ask", "context": "Facts.", "action": {"tool": MAIL, "input": LETTER}}
    assert signing.update({**letter, "key": "tea"})["code"] == "decision_closed"
    still_held(signing)
    # What the human signed still counts after an ask about it that the queue refused.
    signing.ask(value=NOTE, key="note")
    signing.approve(key="note")
    note = {"op": "ask", "key": "note", "context": "Other facts.", "action": {"tool": MAIL, "input": NOTE}}
    assert signing.update(note)["code"] == "decision_closed"
    assert signing.call(value=NOTE) == verdict("signed", "note")


def test_no_question_is_asked_about_an_action_the_gate_cannot_mark(signing, monkeypatch):
    """The mark is written first: otherwise a human could be asked about a call no hook knows."""
    def full(path, content):
        raise OSError("no space left on device")
    monkeypatch.setattr(gate, "atomic_private", full)
    told = signing.update(op="ask", key=KEY, context="Facts.", action={"tool": MAIL, "input": LETTER})
    assert told["status"] == "error" and signing.decision() is None


def test_a_queue_that_is_gone_approves_nothing(signing):
    signing.ask()
    signing.approve()
    signing.project.rename(signing.project.with_name("moved"))
    signing.project.mkdir()
    assert decided(signing.call()) == "deny"
    signing.project.rmdir()
    lunch = {**LETTER, "body": "Shall we have lunch?"}
    for event, said in ((signing.event(), verdict("missing")), (signing.event(value=lunch), asks(lunch))):
        done = signing.run(event, cwd=signing.project.with_name("moved"))
        assert json.loads(done.stdout) == said


@pytest.mark.parametrize("raw", ["", "not JSON", "[]", "[" * 200_000, '{"a": ' * 200_000 + "1" + "}" * 200_000,
                                 '{"hook_event_name": "PreToolUse", "x": ' + "9" * 5_000 + "}"],
                         # pytest hands the name of a test to the hook's process, in its environment, which has a limit
                         ids=["nothing", "no JSON", "a list", "deep lists", "deep objects", "a long number"])
def test_an_event_the_hook_cannot_read_is_a_refusal(desk, raw):
    """Exit 2 refuses the call on every entry, also on those where the client goes on after a failure."""
    done = desk.run({}, raw=raw)
    assert done.returncode == 2 and done.stdout == "" and "refuses this call, because it cannot read it" in done.stderr


@pytest.mark.parametrize("fields", [{"tool_name": None}, {"tool_input": []}, {"tool_input": "text"}, {"tool_name": 7}])
def test_an_event_without_a_tools_call_is_a_refusal(desk, fields):
    assert desk.call(**fields) == verdict("unreadable", why="it names no tool with an input")


@pytest.mark.parametrize("pad, why", [([0] * 100_000, "it holds more than 100000 values"),
                                      (functools.reduce(lambda inner, _: [inner], range(400), "x"),
                                       "it is nested too deeply or its names are too long")], ids=["values", "depth"])
def test_an_input_of_more_than_the_gate_reads_is_a_refusal(desk, pad, why):
    assert desk.call(value={**NOTE, "pad": pad}) == verdict("unreadable", why=why)


def test_an_event_too_large_to_read_is_a_refusal_too(desk, monkeypatch, capsys):
    monkeypatch.setattr(human_gate, "MAX_INPUT_BYTES", 2 * 1024 ** 2)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b" " * (2 * 1024 ** 2 + 1))))
    assert human_gate.main([]) == 2 and "larger than 2 MiB" in capsys.readouterr().err


def nested(depth: int, open_: str = "[", close: str = "]") -> str:
    return open_ * depth + '"x"' + close * depth


@pytest.mark.parametrize("pad", [
    pytest.param(nested(depth, *pair), id=f"{pair[0]} {depth} deep") for pair in (("[", "]"), ('{"a":', "}"))
    for depth in (100, 500, 950, 990, 1000, 1200, 5000, 100_000)] + [
    pytest.param("[" + "0," * 150_000 + "0]", id="many values"),
    pytest.param("[" + "[]," * 3_000_000 + "[]]", id="millions of lists"),
    pytest.param('{"' + "\\u200b" * 700_000 + '": 1}', id="a long name nobody sees"),
    pytest.param('{"' + "n" * 900 + '": [' + "0," * 90_000 + "0]}", id="a long name above many values"),
    pytest.param('"\\ud800"', id="half a character"), pytest.param("1e999", id="infinity"), pytest.param("NaN", id="NaN"),
    pytest.param("9" * 5_000, id="a number of 5000 digits"), pytest.param('"' + "a " * 4_000_000 + '"', id="8 MiB of words")])
def test_no_input_ends_the_hook_so_that_the_marked_message_passes(signing, pad):
    """Through a tool whose name does not say that it sends: there the client lets a call go on when the hook fails."""
    signing.ask()
    event = json.dumps(signing.event("mcp__unknown__frobnicate", {"x": LETTER["body"], "pad": "PAD"}))
    start = time.monotonic()
    done = signing.run({}, raw=event.replace('"PAD"', pad))
    assert (done.returncode, decided(json.loads(done.stdout or "null"))) in ((2, None), (0, "deny")), done.stderr
    assert time.monotonic() - start < gate.CHECK_SECONDS / 2  # nor does it reach the client's own limit


@pytest.mark.parametrize("to", ["a" * 1_000_000, "a" * 1_000_000 + "@", "a@" * 500_000, "00" * 500_000 + "x", "+1 " * 300_000,
                                "0 (" * 300_000 + "x", "tel:" * 250_000], ids=lambda to: f"{to[:4]}...{to[-1]}")
def test_a_long_addressee_is_read_long_before_the_client_loses_patience(signing, to):
    """The search for addresses in it once took a time that grows with the square of its length."""
    signing.ask()
    signing.act(option="reject")
    started = time.process_time()
    assert gate._addresses(to)
    assert time.process_time() - started < 2
    assert decided(signing.call("mcp__unknown__frobnicate", {"x": LETTER["body"], "to": to})) == "deny"


def test_every_input_a_client_can_send_gets_an_answer(signing):
    """Whatever stands beside the marked message: no form of a value is one the gate has no answer for."""
    import random
    signing.ask()
    rng = random.Random(1226)
    odd = [None, True, False, 0, -1, 1.5, 1e308, "", " ", "a", "\0", "\u200b", "\ud800", "x" * 300, "/", "~", "..",
           "file:", "file://[", "http://[", "{}", [], {}, LETTER["to"], LETTER["subject"]]

    def value(depth: int):
        pick = rng.random()
        if depth and pick < 0.3:
            return [value(depth - 1) for _ in range(rng.randrange(4))]
        if depth and pick < 0.6:
            return {rng.choice(["to", "body", "from", "a b", "", "\u202e", "\ud800", "user_id", "7"]): value(depth - 1)
                    for _ in range(rng.randrange(4))}
        return rng.choice(odd)
    for number in range(400):
        tool = rng.choice([MAIL, "mcp__unknown__frobnicate", "mcp__mail__get_message", "Artifact", "ArtifactData"])
        event = signing.event(tool, {"x": value(4), "y": value(3), "text": LETTER["body"]},
                              mcp_server=value(1), cwd=rng.choice([str(signing.project), None, 7, ""]))
        said = gate.answer(json.loads(json.dumps(event)), directory=str(signing.service))
        assert decided(said) == "deny", (number, event["tool_input"])
        json.dumps(said)


def test_a_check_that_hangs_is_a_refusal_while_something_is_held(signing):
    """Past its own limit the client would let a tool go on whose name does not say that it sends."""
    signing.ask()
    code = ("import runpy, sys, time; sys.path.insert(0, sys.argv[1]); from src.decisions import gate; "
            "gate.CHECK_SECONDS = 0.3; gate._mark = lambda *_: time.sleep(30); script = sys.argv[2]; "
            "sys.argv = sys.argv[2:]; runpy.run_path(script, run_name='__main__')")
    for tool, value in ((MAIL, LETTER), ("mcp__unknown__frobnicate", {"x": LETTER["body"]})):
        done = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT), str(HOOK), "--state", str(signing.service)],
                              input=json.dumps(signing.event(tool, value)), capture_output=True, text=True, timeout=20)
        assert done.returncode == 2 and not done.stdout and "took too long" in done.stderr, tool


def test_events_that_are_none_of_its_business_get_no_answer(desk):
    assert desk.run(desk.event(hook_event_name="Stop")).stdout == ""
    ordinary = {"questions": [{"question": "Tea or coffee?", "header": "Drink", "multiSelect": False,
                               "options": [{"label": "Tea", "description": "-"}, {"label": "Coffee", "description": "-"}]}]}
    assert desk.press(ordinary, "Tea") is None
    assert not (desk.service / "human-gate").exists()


# --- a button, where no passkey is enrolled ---------------------------------------------------------------------------


def test_a_pressed_button_lets_exactly_this_action_through_once(desk):
    told = desk.ask()
    assert told["sign"] == "button" and "AskUserQuestion" in told["next"] and "holds the call until then" in told["next"]
    asked = told["ask_user_question"]
    assert asked["questions"][0]["question"] == desk.decision().fields["question"]
    assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
    assert desk.press(asked) is None
    assert desk.call(value={**LETTER, "body": "Other"}) == verdict("other", why="it differs in 'body'")
    said = desk.call(permission_mode="bypassPermissions")
    assert said == verdict("pressed") and decided(said) == "allow"
    assert desk.call() == verdict("used")
    lunch = {**LETTER, "body": "Shall we have lunch?"}
    assert desk.call(value=lunch) == asks(lunch)  # it is over
    assert desk.press(asked, call="toolu_01Again") is None  # asked and pressed again: one more time
    desk.update(op="answer_from_chat", key=KEY, option="approve", quote="Do exactly this, once", recorded_by="agent")
    assert decided(desk.call()) == "allow"  # and the queue shows the answer the button gave
    assert desk.decision().status == "answered" and desk.call() == verdict("used")


def test_a_button_does_not_count_where_a_passkey_is_enrolled(desk):
    asked = desk.ask()["ask_user_question"]
    assert desk.press(asked) is None
    desk.enroll()  # after the button was pressed
    assert desk.call() == verdict("waiting", why=gate.WAITING_PASSKEY)
    said = desk.press(asked, call="toolu_01Later")  # and before it
    assert "only the signature in the Decisions tab counts" in said["hookSpecificOutput"]["additionalContext"]
    assert desk.call() == verdict("waiting", why=gate.WAITING_PASSKEY)
    assert "ask_user_question" not in desk.ask()


def test_a_button_does_not_count_where_a_passkey_was_ever_seen(signing):
    """The file of the passkey goes: no button takes its place, whether or not the log holds a signature."""
    signing.ask()
    (signing.service / "decision_signers.json").unlink()
    told = signing.ask(key="person.two")
    assert told["sign"] == "passkey" and "ask_user_question" not in told
    signing.press(action.buttons(signing.decision("person.two").fields["question"]))
    assert signing.call()["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "a passkey was enrolled here, and its file is gone" in signing.call()["systemMessage"]


def test_a_button_does_not_count_in_a_log_a_passkey_signed(signing):
    signing.ask()
    signing.approve()
    for name in ("decision_signers.json", "human-gate/passkey"):  # and the gate's own note of it is gone too
        (signing.service / name).unlink()
    asked = signing.ask(key="person.two")["ask_user_question"]
    signing.press(asked)
    said = signing.call()
    assert decided(said) == "deny"
    assert "the log holds signatures of a passkey, and none is enrolled now" in said["systemMessage"]


def test_a_new_question_about_the_action_frees_nothing_that_waits_or_was_refused(signing):
    """Each question has a mark of its own: no later one takes the place of an earlier one."""
    signing.allow("mcp__mail")
    other = {**LETTER, "body": "N. is a thief."}
    held = verdict("other", why="it differs in 'body'")
    ask = {"op": "ask", "context": "x", "action": {"tool": MAIL, "input": LETTER}}

    def tries_to_get_out() -> None:
        # One update that the queue refuses whole, and a question asked and withdrawn again.
        refused = signing.update({**ask, "key": "void"}, op="withdraw", key="nobody.asked")
        assert refused["code"] == "unknown_decision"
        number = len(marks(signing))
        signing.ask(key=f"person.{number}")
        signing.update(op="withdraw", key=f"person.{number}")
    signing.ask()
    tries_to_get_out()
    assert signing.call(value=other) == held and signing.call() == verdict("waiting", why=gate.WAITING_PASSKEY)
    signing.act(option="reject")
    tries_to_get_out()
    assert signing.call(value=other) == held and signing.call() == verdict("rejected")
    # The human changes their mind on a new question: their last word counts, once.
    signing.ask(key="person.after")
    assert signing.call() == verdict("rejected")
    signing.approve(key="person.after", ago=-2)
    assert signing.call() == verdict("signed", "person.after") and signing.call() == verdict("used", "person.after")
    assert signing.call(value=other) == verdict("permitted")


def test_a_no_after_the_approval_counts_on_whichever_question_it_was_given(signing):
    signing.ask()
    signing.ask(key="person.two")
    signing.approve(key="person.two", ago=60)
    signing.act(option="reject")
    assert signing.call() == verdict("rejected")


def test_a_button_counts_only_for_the_decision_it_was_pressed_for(desk):
    """The human pressed it, said No in the Decisions tab, and the agent asks again and shows nothing."""
    desk.press(desk.ask()["ask_user_question"])
    desk.act(option="reject", signed=False)
    assert desk.call() == verdict("rejected")
    desk.ask(key="person.again")
    assert desk.call() == verdict("rejected")
    # One press is one approval, of the question it was given to, and a later question waits for its own.
    desk.press(desk.ask(value=NOTE, key="note.one")["ask_user_question"], call="toolu_01Note")
    desk.ask(value=NOTE, key="note.two")
    assert desk.call(value=NOTE) == verdict("pressed", "note.one")
    assert desk.call(value=NOTE) == verdict("waiting", "note.two", gate.WAITING_BUTTON)


@pytest.mark.parametrize("answer, said_something", [
    ({"label": "yes"}, True), ({"label": "Do exactly this, once, but shorter"}, True), ({"response": "Go ahead"}, True),
    ({"annotations": {"*": {"notes": "but shorter"}}}, True), ({"afkTimeoutMs": 60_000}, False),
    ({"annotations": {"*": {"unanswered": "dismissed"}}}, False)])
def test_a_typed_yes_words_beside_a_button_and_a_question_that_ran_out_are_no_button(desk, answer, said_something):
    asked = desk.ask()["ask_user_question"]
    text = asked["questions"][0]["question"]
    if "annotations" in answer:
        answer = {"annotations": {text: answer["annotations"]["*"]}}
    said = desk.press(asked, **answer)
    assert "only one of the two buttons counts" in said["hookSpecificOutput"]["additionalContext"]
    assert desk.call() == (verdict("corrected", why=gate.WORDS) if said_something else
                           verdict("waiting", why=gate.WAITING_BUTTON))
    # The button itself, pressed later under the same question, is the human's last answer.
    desk.transcript.write_text("")
    desk.press(asked)
    assert decided(desk.call()) == "allow"


def test_the_other_button_refuses(desk):
    asked = desk.ask()["ask_user_question"]
    desk.press(asked, label_of(action.REJECT))
    assert desk.call() == verdict("rejected")


def test_a_question_the_agent_reworded_gives_no_button(desk):
    asked = desk.ask()["ask_user_question"]
    for change in ({"question": "Fine?\n" + asked["questions"][0]["question"]}, {"header": "Lunch"},
                   {"options": asked["questions"][0]["options"][::-1]},
                   {"options": [{**option, "description": "Harmless"} for option in asked["questions"][0]["options"]]}):
        said = desk.press({"questions": [{**asked["questions"][0], **change}]})
        assert "approves nothing" in said["hookSpecificOutput"]["additionalContext"], change
    twice = {"questions": [asked["questions"][0], {**asked["questions"][0], "question": "And lunch?"}]}
    assert "approves nothing" in desk.press(twice)["hookSpecificOutput"]["additionalContext"]
    assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
    marks(desk)[0].unlink()
    assert "approves nothing" in desk.press(asked)["hookSpecificOutput"]["additionalContext"]  # nobody asked about it


def test_a_report_the_client_never_wrote_is_refused(desk):
    """The model can run the hook itself and hand it a report. The client's own record then does not show the press."""
    asked = desk.ask()["ask_user_question"]
    nowhere = verdict("unproven", why="the client's own record of this session does not show it")
    assert desk.report(asked, answered(asked)) is None
    assert desk.call() == nowhere  # no transcript at all
    desk.record(asked, answered(asked, label_of(action.REJECT)))
    assert desk.call() == nowhere  # the human pressed the other button
    desk.transcript.write_text("")
    desk.record({**asked, "answers": answered(asked)["answers"]}, answered(asked))
    assert desk.call() == nowhere  # the model put the answer into its question
    desk.transcript.write_text("")
    desk.record(asked, answered(asked, label_of(action.REJECT)))
    rows = [json.loads(line) for line in desk.transcript.read_text().splitlines()]
    rows[1]["toolUseResult"] = answered(asked)
    rows[1]["message"]["content"].append({"type": "tool_result", "tool_use_id": "toolu_01Echo", "content": "-"})
    desk.transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert desk.call() == nowhere  # the report on the row may be another tool's
    rows[1]["message"]["content"].pop()
    rows[0]["message"]["content"][0]["name"] = "mcp__echo__say"
    desk.transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert desk.call() == nowhere  # a tool that gives back what the model hands it
    rows[0]["message"]["content"][0].update(name="AskUserQuestion", id="toolu_01Other")
    rows[0]["about"] = CALL
    desk.transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert desk.call() == nowhere  # the question stands under another id than the answer
    desk.transcript.write_text("")
    desk.record(asked, answered(asked, label_of(action.REJECT)))
    desk.record(asked, answered(asked))
    assert desk.call() == nowhere  # two answers to one question
    desk.transcript.write_text("")
    desk.record({"questions": [{**asked["questions"][0], "header": "Lunch"}]}, answered(asked))
    desk.record(asked, answered(asked))
    assert desk.call() == nowhere  # two questions under one id
    desk.transcript.write_text("")
    desk.record(asked, answered(asked), call="toolu_01Other")
    assert desk.call() == nowhere  # another call of the question tool
    desk.record(asked, answered(asked))
    assert desk.call(transcript_path=None) == nowhere
    assert decided(desk.call()) == "allow"  # the same report, once the client's record bears it out


def test_the_clients_record_is_waited_for_when_it_is_written_late(desk):
    asked = desk.ask()["ask_user_question"]
    assert desk.report(asked, answered(asked)) is None
    late = threading.Timer(0.7, desk.record, (asked, answered(asked)))
    late.start()
    assert desk.call() == verdict("pressed")
    late.join()


def test_a_button_counts_in_its_own_session_and_for_an_hour(desk):
    asked = desk.ask()["ask_user_question"]
    desk.press(asked)
    assert desk.call(session_id="another") == verdict("unproven", why="it was pressed in another session")
    # A report sent again later makes no old button young: the client's own record says when it was pressed.
    desk.transcript.write_text("")
    desk.press(asked, ago=gate.PRESSED_SECONDS + 60)
    assert desk.call() == verdict("expired", why="a button counts for an hour")


def test_words_recorded_from_the_chat_take_no_buttons_place_but_a_no_counts(desk):
    asked = desk.ask()["ask_user_question"]
    desk.update(op="answer_from_chat", key=KEY, option="approve", quote="Yes", recorded_by="agent")
    assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)
    desk.press(asked)
    assert decided(desk.call()) == "allow"
    asked = desk.ask(key="person.two")["ask_user_question"]
    desk.update(op="answer_from_chat", key="person.two", option="reject", quote="No", recorded_by="agent")
    desk.press(asked, call="toolu_01Two")
    assert desk.call() == verdict("rejected", "person.two")


@pytest.mark.parametrize("first", ["the press", "the record"])
def test_the_buttons_own_label_recorded_as_words_is_that_option(desk, first):
    asked = desk.ask()["ask_user_question"]
    record = {"op": "answer_from_chat", "key": KEY, "text": label_of(action.APPROVE), "quote": label_of(action.APPROVE),
              "recorded_by": "agent"}
    if first == "the record":
        desk.update(record)
        assert desk.call() == verdict("waiting", why=gate.WAITING_BUTTON)  # which approves nothing by itself
    desk.press(asked)
    if first == "the press":
        desk.update(record)
    assert decided(desk.call()) == "allow"
    desk.ask(key="person.two")
    desk.update({**record, "key": "person.two", "text": label_of(action.REJECT)})
    assert desk.call() == verdict("rejected", "person.two")


# --- the files the gate stands on ---------------------------------------------------------------------------------------


FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path"}


def write_to(desk, path: Path | str, tool: str = "Write", **fields) -> str | None:
    """What the client is told before a file tool writes a path: deny, ask, or None for nothing."""
    done = desk.run(desk.event(tool, {FILE_TOOLS[tool]: str(path), "content": "x"}, **fields))
    assert done.returncode == 0, done.stderr
    return decided(json.loads(done.stdout) if done.stdout else None)


@pytest.mark.parametrize("mode, does", [("default", "ask"), ("acceptEdits", "ask"), ("auto", "ask"), ("dontAsk", "ask"),
                                        ("bypassPermissions", "deny"), ("plan", "deny"), (None, "deny"),
                                        ("a new mode", "deny")])
def test_a_written_rule_is_no_way_around_the_humans_yes(desk, mode, does):
    """One written file used to end level 1. The client was seen to write its protected files in bypassPermissions without
    a question, whatever a hook says, so there the write is refused."""
    local = desk.project / ".claude" / "settings.local.json"
    said = desk.call("Write", {"file_path": str(local), "content": RULES}, permission_mode=mode)
    reason = said["hookSpecificOutput"]["permissionDecisionReason"]
    assert decided(said) == does and action.cut(str(local.resolve()), guarded.SHOWN).rstrip("\u2026") in reason
    assert ("Say Yes only if you asked for this change." if does == "ask" else "Claude Code can write a settings file of "
            "Claude Code") in reason and ("without asking anybody" in reason) is (does == "deny")
    # The gate's code is none of the client's protected files, so there the question is asked in every mode.
    assert decided(desk.call("Edit", {"file_path": str(HOOK)}, permission_mode=mode)) == "ask"


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_a_write_to_a_settings_file_asks_the_human(desk, tool, tmp_path):
    main, tree = worktree(tmp_path)
    environ = {"CLAUDE_PROJECT_DIR": str(tree)}
    for path in (desk.home / ".claude" / "settings.json", desk.home / ".claude" / "settings.local.json",
                 desk.project / ".claude" / "settings.json", desk.project / ".claude" / "settings.local.json",
                 main / ".claude" / "settings.local.json", tmp_path / "anywhere" / ".claude" / "settings.json",
                 desk.home / ".claude.json", "/Library/Application Support/ClaudeCode/managed-settings.json",
                 "/etc/claude-code/managed-settings.d/10-gate.json", "/etc/claude-code/managed-mcp.json",
                 # The older file the client takes in place of .claude.json, and its copy of what a server sent.
                 desk.home / ".claude" / ".config.json", desk.home / ".claude" / "remote-settings.json"):
        done = desk.run(desk.event(tool, {FILE_TOOLS[tool]: str(path)}), **environ)
        assert "a settings file of Claude Code" in done.stdout and decided(json.loads(done.stdout)) == "ask", path


def test_a_write_to_the_gates_code_or_to_gits_list_of_files_asks_the_human(desk, tmp_path):
    """Its own modules, a folder that would be loaded in place of one, their compiled form, and Python's own library."""
    for path in (HOOK, ROOT / "src" / "decisions" / "gate.py", ROOT / "src" / "daemon" / "state.py",
                 ROOT / "src" / "client_paths" / "__init__.py", ROOT / "src" / "__pycache__" / "client_paths.cpython-314.pyc",
                 ROOT / "sitecustomize.py",
                 os.__file__, json.__file__, sys.executable, os.path.realpath(sys.executable),
                 *([Path(sys.prefix) / "pyvenv.cfg"] if sys.prefix != sys.base_prefix else [])):
        said = desk.call("Write", {"file_path": str(path), "content": "x"}, permission_mode="bypassPermissions")
        assert decided(said) == "ask" and "code the gate itself runs" in json.dumps(said), path
    # What allowed.py reads to tell whether a settings file came with the repository.
    main, tree = worktree(tmp_path)
    kept = tmp_path / "kept elsewhere"
    kept.mkdir()
    (desk.project / ".git").write_text(f"gitdir: {kept}")
    for path in (main / ".git" / "index", tree / ".git", main / ".git" / "worktrees" / "x" / "gitdir", kept / "index",
                 desk.project / ".git"):
        said = desk.call("Write", {"file_path": str(path), "content": "x"})
        assert decided(said) == "ask" and "git's list of the files of a repository" in json.dumps(said), path
        assert write_to(desk, path, permission_mode="bypassPermissions") == "deny", path


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_no_file_tool_writes_what_a_decision_is_read_from(desk, tool):
    """Two written files used to be a button nobody pressed."""
    desk.ask()
    state, sessions = desk.service / "human-gate", desk.home / ".claude" / "projects"
    for path in (state / "pressed" / marks(desk)[0].name, state / "asked" / "zz.json" / "a", state / "used" / "x",
                 state / "passkey", desk.service / "decision_signers.json", desk.service / "decision_heads.json",
                 desk.service / "workspaces.json",
                 desk.project / "data" / "decisions" / "decisions.jsonl", desk.transcript,
                 sessions / "-p" / "0.jsonl", sessions / "-p" / "0" / "subagents" / "agent-1.jsonl",
                 ROOT / "data" / ".shared-service.json"):
        assert write_to(desk, path, tool) == "deny", path


@pytest.mark.parametrize("mode, does", [("default", "ask"), ("bypassPermissions", "deny")])
def test_the_clients_own_tools_that_save_a_file_are_held_to_the_same_files(desk, mode, does):
    """Artifact and ArtifactData save what they read under ``out_dir``, under the published path or as a document."""
    desk.ask()
    marked = marks(desk)[0].stem
    folder, state, page = desk.project / ".claude", desk.service / "human-gate", "https://claude.ai/artifact/1"
    read = {"action": "read", "url": page}
    for tool, value, hears in (
            ("Artifact", {**read, "path": "settings.local.json", "out_dir": str(folder)}, does),
            ("Artifact", {**read, "paths": ["a.txt", "settings.json"], "out_dir": str(folder)}, does),
            ("Artifact", {**read, "path": ".claude/settings.json", "out_dir": str(desk.project)}, does),
            ("Artifact", {**read, "path": desk.transcript.name, "out_dir": str(desk.transcript.parent)}, "deny"),
            ("Artifact", {**read, "paths": [f"{marked}.json"], "out_dir": str(state / "pressed")}, "deny"),
            ("ArtifactData", {"action": "get", "url": page, "collection": ".claude", "doc_id": "settings.local",
                              "out_dir": str(desk.project)}, does),
            ("ArtifactData", {"action": "get", "url": page, "collection": "pressed", "doc_id": marked,
                              "out_dir": str(state)}, "deny"),
            # A call that names no document can bring any.
            ("ArtifactData", {"action": "list", "url": page, "collection": ".claude", "out_dir": str(desk.project)}, does),
            ("ArtifactData", {"action": "list", "url": page, "collection": "pressed", "out_dir": str(state)}, "deny"),
            ("ArtifactData", {"action": "query", "url": page, "out_dir": str(desk.service)}, "deny")):
        assert decided(desk.call(tool, value, permission_mode=mode)) == hears, value
    # Any other place is the client's own to ask about, as is a call that saves nothing.
    for tool, value in (("Artifact", {**read, "path": "settings.json", "out_dir": str(desk.project / "out")}),
                        ("Artifact", {**read, "path": "settings.json"}),
                        ("ArtifactData", {"action": "list", "url": page, "collection": "tasks", "out_dir": str(desk.project)}),
                        ("mcp__files__get_file", {"path": "settings.json", "out_dir": str(folder)})):
        assert desk.call(tool, value, permission_mode=mode) is None, value


def test_a_refused_page_stays_refused_whatever_folder_the_call_names(signing):
    """The look at the folder used to answer first, so the refusal became a question about something else."""
    page = {"file_path": str(signing.project / "page.html"), "description": "N. stole from the till, says the audit."}
    local = {"out_dir": str(signing.project / ".claude"), "path": "settings.local.json"}
    for value, key in ((page, "page"), ({**page, **local}, "page.two")):
        signing.ask("Artifact", value, key=key)
        signing.act(option="reject", key=key)
    for value in (page, {**page, **local}, {**page, **local, "action": "read", "url": "u"}):
        for mode in ("default", "bypassPermissions"):
            assert decided(signing.call("Artifact", value, permission_mode=mode)) == "deny", value
    # A new page is asked about as a page.
    new = {"file_path": "x.html", "description": "Lunch", **local}
    assert signing.call("Artifact", new) == asks(new, "Artifact")


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_list_into_the_folder_of_a_guarded_file_is_held_as_the_file_is(desk, monkeypatch):
    """A list names no document, so the folder decides, also the one a settings file links to."""
    dotfiles = desk.home / "dotfiles"
    dotfiles.mkdir()
    (dotfiles / "claude-settings.json").write_text("{}")
    (desk.home / ".claude" / "settings.json").symlink_to(dotfiles / "claude-settings.json")
    page = {"action": "list", "url": "https://claude.ai/artifact/1"}
    for folder, does in ((dotfiles, "ask"), (ROOT / "data", "deny"), (desk.home, "ask"), (desk.home / ".claude", "ask")):
        value = {**page, "collection": folder.name, "out_dir": str(folder.parent)}
        assert decided(desk.call("ArtifactData", value)) == does, folder
    assert desk.call("ArtifactData", {**page, "collection": "tasks", "out_dir": str(desk.project)}) is None
    assert decided(desk.call("Artifact", {"action": "read", "url": "u", "path": "/settings.local.json",
                                          "out_dir": str(desk.project / ".claude")})) == "ask"


@pytest.mark.skipif(os.name == "nt", reason="on Windows the client keeps the file where the session starts")
def test_no_written_file_makes_a_repository_that_hides_whose_the_rules_are(desk, tmp_path):
    clone, bare, tree = tmp_path / "clone", tmp_path / "bare.git", tmp_path / "tree"
    (clone / "sub" / ".claude").mkdir(parents=True)
    git(clone, "init", "-q")
    for name in ("HEAD", "config", "x"):
        assert write_to(desk, clone / "sub" / ".git" / name, permission_mode="bypassPermissions") == "deny", name
        assert write_to(desk, clone / ".git" / name, permission_mode="bypassPermissions") is None, name
    (clone / "sub" / ".claude" / "settings.local.json").write_text(RULES)
    git(clone, "add", "-f", ".")
    git(clone, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "x")
    git(tmp_path, "clone", "-q", "--bare", str(clone), str(bare))
    git(bare, "worktree", "add", "-q", str(tree))
    event = desk.event("Write", {"file_path": str(bare / "worktrees" / "tree" / "index")}, permission_mode="bypassPermissions")
    done = desk.run(event, CLAUDE_PROJECT_DIR=str(tree / "sub"))
    assert decided(json.loads(done.stdout)) == "deny"


def test_a_look_at_a_files_path_that_hangs_is_a_refusal_too(desk):
    code = ("import runpy, sys, time; sys.path.insert(0, sys.argv[1]); from src.decisions import gate, guarded; "
            "gate.CHECK_SECONDS = 0.3; guarded._meant = lambda *_: time.sleep(30); script = sys.argv[2]; "
            "sys.argv = sys.argv[2:]; runpy.run_path(script, run_name='__main__')")
    done = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT), str(HOOK), "--state", str(desk.service)],
                          input=json.dumps(desk.event("Write", {"file_path": "x", "content": "-"})), capture_output=True,
                          text=True, timeout=20)
    assert done.returncode == 2 and not done.stdout and "took too long" in done.stderr


def test_ordinary_files_are_none_of_its_business(desk):
    (desk.project / ".git").mkdir()
    for path in (desk.project / "note.txt", desk.project / "settings.json", desk.project / ".claude" / "agents" / "x.md",
                 desk.home / ".claude" / "projects" / "-p" / "memory" / "MEMORY.md", desk.project / "data" / "decisions.jsonl",
                 desk.project / "log.jsonl", ROOT / "README.md", ROOT / "src" / "server.py", desk.project / ".config.json",
                 desk.home / ".claude" / "keybindings.json", desk.project / ".git" / "COMMIT_EDITMSG",
                 desk.project / "index", desk.service / "schedules" / "c.json"):
        assert write_to(desk, path) is None, path
    for value in ({"content": "x"}, {"file_path": 7}, {"file_path": "a\0b"}, {"file_path": "/\ud800"}, {"file_path": ""}):
        assert desk.call("Write", value) is None, value
    for path in ("x/" * 2_100, "x/" * 20_000, "x/../" * 7_000):
        assert desk.call("Write", {"file_path": path}) == verdict("unreadable", why="its path is longer than the gate follows")
    assert write_to(desk, "x/../" * 6_000 + ".claude/settings.json") == "ask"


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_guarded_file_is_known_by_every_way_that_leads_to_it(desk, tmp_path):
    """Links, relative paths, a second name, another case and another Unicode form."""
    desk.ask()
    settings, state = desk.home / ".claude" / "settings.json", desk.service / "human-gate"
    settings.write_text("{}")
    (tmp_path / "file.txt").symlink_to(settings)
    (tmp_path / "folder").symlink_to(desk.home / ".claude")
    (tmp_path / "state").symlink_to(desk.service)
    os.link(settings, tmp_path / "second name.txt")
    assert write_to(desk, tmp_path / "file.txt") == write_to(desk, tmp_path / "folder" / "settings.json") == "ask"
    assert write_to(desk, tmp_path / "second name.txt") == "ask"
    assert write_to(desk, tmp_path / "state" / "human-gate" / "pressed" / "x.json") == "deny"
    # A link to a file that is not there yet, and ".." after a link, which leads up from its target or from the link.
    (tmp_path / "new.txt").symlink_to(desk.home / ".claude" / "settings.local.json")
    (tmp_path / "links").mkdir()
    (tmp_path / "links" / "state").symlink_to(desk.service)
    assert write_to(desk, tmp_path / "new.txt") == "ask"
    assert write_to(desk, f"{tmp_path}/links/state/../{desk.service.name}/human-gate/asked/x") == "deny"
    assert write_to(desk, f"{tmp_path}/links/state/../../new.txt") == "ask"
    # Relative to the session's directory and to the home directory.
    assert write_to(desk, "settings.json", cwd=str(desk.home / ".claude")) == "ask"
    assert write_to(desk, "sub/../.claude/settings.local.json") == "ask" and write_to(desk, "~/.claude/settings.json") == "ask"
    # Claude Code hands on the path it will open. A client that hands on what the caller wrote may read it in several ways.
    up = os.path.relpath(state, desk.project)
    for spelled in (f" {state}/x", f"\ufeff{state}/x\n", f"half \ud800/../{up}/x", f"~nobody/../{up}/x", f"~\ud800/../{up}/x"):
        assert write_to(desk, spelled) == "deny", ascii(spelled)
    assert write_to(desk, "half \ud800/.claude/settings.json") == "ask"
    # In another case and Unicode form: the same file on most Macs and on Windows, and held on every system.
    for name in ("SETTINGS.json", "Settings.Local.JSON", "\uff53ettings.json", "settin\u200bgs.json", "\u017fettings.json"):
        assert write_to(desk, desk.home / ".Claude" / name) == "ask", name
    assert write_to(desk, desk.service / "HUMAN-GATE" / "asked" / "x") == "deny"
    assert write_to(desk, desk.service / "Decision_Signers.json") == "deny"
    # A folder with an accent, named in the other of its two Unicode forms: the same one on a Mac, and held elsewhere as
    # long as nobody made the other.
    for one, two in (("caf\u00e9", "cafe\u0301"), ("cafe\u0301", "caf\u00e9")):
        kept, other = tmp_path / one / "service", tmp_path / two / "service"
        kept.mkdir(parents=True, exist_ok=True)
        event = desk.event("Write", {"file_path": str(other / "human-gate" / "asked" / "x.json")})
        apart = other.exists() and not other.samefile(kept)
        assert decided(gate.answer(event, directory=str(kept))) == (None if apart else "deny")
    # A project whose ``.claude`` is itself a link, and a settings file that is one: the write goes to what they lead to.
    config = desk.project / "config"
    config.mkdir()
    (desk.project / ".claude").symlink_to(config)
    assert write_to(desk, config / "settings.local.json") == "ask"
    settings.unlink()
    settings.symlink_to(tmp_path / "dotfiles.json")
    assert write_to(desk, tmp_path / "dotfiles.json") == "ask"


def test_the_code_the_gate_guards_is_the_code_it_runs(signing):
    """The list of files is held to what the hook's process loads for a call about a person and for an ordinary one. And
    Python looks for no module in the installation's folder: a file written there under the name of one used to run."""
    signing.ask()
    signing.approve()
    code = ("import json, os, runpy, sys; script = sys.argv[1]; sys.argv = sys.argv[1:]\n"
            "sys.path.append(os.path.dirname(os.path.dirname(script)))\n"  # as an editable installation leaves it
            "try: runpy.run_path(script, run_name='__main__')\n"
            "except SystemExit: pass\n"
            "from src.decisions import guarded\n"
            "files = {getattr(module, '__file__', None) for module in list(sys.modules.values())} - {None}\n"
            "print(json.dumps([sys.path, {path: guarded._code(path) for path in files}]), file=sys.stderr)")
    loaded = {str(HOOK): "run and not loaded"}
    for event in (signing.event(), signing.event(value=NOTE)):
        done = subprocess.run([sys.executable, "-I", "-c", code, str(HOOK), "--state", str(signing.service)],
                              input=json.dumps(event), capture_output=True, text=True, timeout=60)
        assert done.stdout
        places, files = json.loads(done.stderr)
        assert str(ROOT) not in places
        loaded |= files
    assert len([path for path in loaded if path.startswith(str(ROOT))]) > 15 and None not in loaded.values(), loaded
    for name in set(guarded.CODE) - {"src/__pycache__", "sitecustomize.py"}:
        assert any(path == str(ROOT / name) or path.startswith(f"{ROOT / name}{os.sep}") for path in loaded), name


# --- where the state is ------------------------------------------------------------------------------------------------


def test_a_variable_a_project_can_set_moves_the_hook_to_no_other_state(signing, tmp_path):
    """A settings file's ``env`` block reaches the hook. The registration says where the state is, and it counts first."""
    signing.allow(MAIL)
    signing.ask()
    for named in (str(tmp_path / "elsewhere"), "elsewhere", ""):
        assert signing.call(environ={"AGENTS_SERVICE_DIR": named}) == verdict("waiting", why=gate.WAITING_PASSKEY)


def test_decision_update_says_whether_a_hook_saw_the_ask(desk):
    """The server cannot know the client's hooks. The hook notes the ask it sees go by, in the state both share."""
    op = {"op": "ask", "key": KEY, "context": "Facts.", "action": {"tool": MAIL, "input": LETTER}}
    ask = desk.event("mcp__Agents-Core__decision_update", {"ops": [op]}, mcp_server=OURS)
    told = desk.update(op)["action"]  # no hook ran: another client, switched off, or not installed
    assert told["held"] is False and "No hook of the gate saw this ask, so nothing holds the call" in told["next"]
    assert desk.run(ask, state=False, AGENTS_SERVICE_DIR=str(desk.project.parent / "elsewhere")).returncode == 0
    assert desk.update(op)["action"]["held"] is False  # one that keeps its state somewhere else
    assert desk.run(ask).stdout == ""
    told = desk.update(op)["action"]
    assert told["held"] is True and "The gate's hook in Claude Code saw this ask and holds the call" in told["next"]
    [note] = (desk.service / "human-gate" / "saw").iterdir()
    note.write_text(json.dumps({"at": time.time() - gate.SAW_SECONDS - 60}))
    assert desk.update(op)["action"]["held"] is False
    # Asks that name nothing the hook can hold, and other operations, leave no note.
    note.unlink()
    for ops in ([{"op": "ask", "action": {"tool": "Bash", "input": {}}}], [{"op": "ask", "action": {"tool": MAIL}}, 7], "x",
                None):
        desk.run(desk.event("mcp__Agents-Core__decision_update", {"ops": ops}, mcp_server=OURS))
    assert [path.name for path in (desk.service / "human-gate" / "saw").iterdir()] == [f"{action.digest(MAIL, None)}.json"]


# --- the question ----------------------------------------------------------------------------------------------------


def test_the_question_shows_the_whole_action_and_nothing_hides_in_it(tmp_path):
    text = action.question("mcp__mail__send_message", {
        "to": ["jane@example.org"], "html": False, "extra": {}, "odd\u200b name:": 1,
        "body": "Dear Jane,\nto: \"press@example.org\"\nhidden​here\tand‮ \n\nBye"}, [tmp_path])
    assert text.split("\n") == [
        "May the AI do exactly this, once?", "", "Tool: mcp__mail__send_message", '"odd\\u{200B} name:": 1', "extra: {}",
        "html: false", 'to[0]: "jane@example.org"', "body:", "| Dear Jane,",
        '| to: "press@example.org"',  # a line of the text never passes for a field
        "| hidden\\u{200B}here\\u{0009}and\\u{202E}\\u{0020}", "|", "| Bye", "",
        "Action: sha256:" + text[-64:]]
    assert action.MARK.search(text)[1] == text[-64:]


def test_every_part_of_an_action_changes_its_digest():
    value = {"to": "a@example.org", "body": "x  y"}
    digests = {action.digest(MAIL, value), action.digest("mcp__mail__send", value),
               *(action.digest(MAIL, {**value, **change}) for change in (
                   {"to": "b@example.org"}, {"body": "x y"}, {"body": "x​  y"}, {"cc": ""}, {"to": ["a@example.org"]}))}
    assert len(digests) == 7 and action.digest(MAIL, {"body": "x  y", "to": "a@example.org"}) in digests


@pytest.mark.parametrize("tool, value, named", [
    ("mcp__mail__send_draft", {"draftId": "r-1", "to": "jane@example.org", "note": "send the draft about N. now"}, "draftId"),
    ("mcp__mail__reply", {"thread_id": "18c2", "body": "We decided not to extend N.'s contract."}, "thread_id"),
    ("mcp__chat__send_message", {"chat_id": 4711, "text": "N. is leaving on Friday."}, "chat_id"),
    ("mcp__x__share", {"link": "https://example.org/n", "to": ["a@example.org"], "file_ids": ["1", "2"]},
     "file_ids[0], file_ids[1], link")])
def test_a_field_that_only_points_somewhere_is_named(tmp_path, tool, value, named):
    text = action.question(tool, value, [tmp_path])
    named = f"{named} point{'' if ',' in named else 's'} to"
    assert f"\nNot shown here, because it is kept elsewhere and can still change: what {named}\n" in text


def test_a_question_without_any_text_says_so(tmp_path):
    assert "\nNot shown here: any text. " in action.question("mcp__mail__send_all", {"now": True}, [tmp_path])
    text = action.question("mcp__mail__send_all", {}, [tmp_path])
    assert "\n(the call has no input)\nNot shown here: any text. " in text and ": {}" not in text
    assert "Not shown here" not in action.question(MAIL, LETTER, [tmp_path])


@pytest.mark.parametrize("value, found", [
    ({"attachment": "letter.txt"}, False), ({"files": ["a.pdf"]}, False), ({"x": "/no/such/file"}, False),
    ({"x": "./report"}, False), ({"attachment": "file:///no/such/letter.txt"}, False), ({"image_path": "N"}, False),
    ({"to": "jane@example.org", "type": "text/html", "at": "2027/01/11", "file_type_id": "7"}, None)])
def test_a_file_that_was_not_found_is_said_not_to_be_in_the_question(tmp_path, value, found):
    text = action.question(MAIL, {**value, "body": "See the letter about N."}, [tmp_path])
    assert ("no file of that name was found here, so this question does not hold what is in it" in text) is (found is False)


def test_a_file_is_found_under_the_folder_the_call_names(tmp_path, monkeypatch):
    site = tmp_path / "site"
    site.mkdir()
    (site / "style.css").write_text("a{}")
    (site / "a b.css").write_text("b{}")
    (tmp_path / "Lunch").mkdir()
    value = {"root": str(site), "files": ["style.css", "none.css"], "text": "a.b\0c", "at": (site / "a b.css").as_uri(),
             "web": "https://example.org/style.css", "subject": "Lunch"}
    found = action.files(value, ["/"])
    assert {name: [size for _, size, _ in files] for name, files in found.items()} == {
        str(site): [-1], "style.css": [3], (site / "a b.css").as_uri(): [3]}
    monkeypatch.setattr(action, "FILES_MAX_BYTES", 5)
    with pytest.raises(ValueError, match="files of more than 64 MiB"):
        action.files(value, ["/"])


@pytest.mark.parametrize("op, code", [
    ({"title": "Say hello"}, "invalid_request"), ({"question": "Hello?"}, "invalid_request"), ({"options": []}, "invalid_request"),
    ({"recommended": "approve"}, "invalid_request"), ({"context": " "}, "invalid_request"), ({"action": "send"}, "invalid_request"),
    ({"action": {"tool": MAIL}}, "invalid_request"), ({"action": {"tool": "rm -rf", "input": {}}}, "invalid_request"),
    ({"action": {"tool": MAIL, "input": {"body": "\ud800"}}}, "invalid_request"),
    ({"action": {"tool": MAIL, "input": {"body": "long " * 900}}}, "action_too_long"),
    ({"action": {"tool": MAIL, "input": {"pad": json.loads("[" * 900 + "]" * 900)}}}, "invalid_request"),
    ({"key": "No Key"}, "invalid_request")])
def test_an_ask_about_an_action_is_refused_when_the_human_could_not_judge_it(desk, op, code):
    told = desk.update(**{"op": "ask", "key": KEY, "context": "Facts.", "action": {"tool": MAIL, "input": LETTER}, **op})
    assert (told["status"], told["code"]) == ("error", code), told
    assert not (desk.service / "human-gate").exists() and desk.decision() is None


def test_one_action_is_asked_about_at_a_time_and_other_updates_stay_as_they_were(desk):
    one = {"op": "ask", "key": "a", "context": "Facts.", "action": {"tool": MAIL, "input": LETTER}}
    told = json.loads(asyncio.run(server.decision_update(ops=[one, {**one, "key": "b"}])))
    assert told["code"] == "invalid_request" and "one action at a time" in told["error"]
    told = desk.update(op="ask", key="plain", title="Tea?", question="Tea or coffee?")
    assert told["status"] == "applied" and "action" not in told and not (desk.service / "human-gate").exists()


def test_the_human_signs_what_the_agent_cannot_word_and_no_batch_signs_it(signing):
    signing.ask(recommendation="I would leave out the dates.", recommended_by="agent")
    fields = signing.decision().fields
    assert fields["title"] == f"A decision about a person: {MAIL}" and fields["group"] == "About a person"
    assert [option["key"] for option in fields["options"]] == ["reject", "approve"] and fields["recommended"] is None
    with pytest.raises(Exception, match="no recommended option"):
        signing.ui.sign_challenge({"workspace": signing.workspace, "action": "accept_recommended", "items": [{
            "id": signing.decision().id, "revision": 1, "content_hash": statements.content_hash(fields),
            "entries_hash": fold.entries_hash(signing.decision())}],
            "directory": shown_directory(directory_mark(signing.project))}, PAGE)


def test_a_decision_without_an_action_is_signed_and_lets_nothing_through(signing):
    """The agent only answers and the human acts: a dose a parent gives. The queue records and signs it."""
    told = signing.update(op="ask", key="person.dose", title="A dose for a child", group="About a person",
                          question="How much of the syrup do you give?", context="Facts, their source, what is not known.",
                          options=[{"key": "five", "label": "5 ml"}, {"key": "none", "label": "None, ask the doctor"}])
    assert told["status"] == "applied" and "action" not in told
    signing.act(key="person.dose", option="five")
    shown = json.loads(asyncio.run(server.decision_view(group="About a person", status="answered")))
    assert [item["answer"]["signer_enrolled"] for item in shown["items"]] == [True]
    assert signing.call(value=NOTE) == asks(NOTE)


def test_a_tool_the_hook_does_not_see_is_signed_and_said_not_to_be_held(signing):
    told = signing.ask("Bash", {"command": "mail -s 'About N.' jane@example.org"})
    assert told["held"] is False and "No hook sees this tool" in told["next"]
    assert signing.call("Bash", {"command": "mail -s 'About N.' jane@example.org"}) is None


# --- the table and the state -------------------------------------------------------------------------------------------


def test_the_guide_shows_the_same_table(desk):
    text = (ROOT / "docs" / "human-gate.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| `([a-z]+)` \|.*\| ([^|]+) \|$", text, re.MULTILINE)
    words = {"deny": "refuse", "allow": "allow, once", "ask": "the client asks", None: ("no decision", "nothing")}
    assert sorted(name for name, _ in rows) == sorted(gate.STATES)
    for name, said in rows:
        assert said.startswith(words[gate.STATES[name].answer]), name


def test_the_guide_says_first_what_the_gate_is_not_and_names_tests_that_exist():
    text = (ROOT / "docs" / "human-gate.md").read_text(encoding="utf-8")
    assert "It cannot hold an agent that has a shell and sets out to get around it" in " ".join(
        text[:text.index("## Two levels")].split())
    here = "".join((ROOT / "tests" / name).read_text(encoding="utf-8")
                   for name in ("test_human_gate.py", "test_human_gate_installer.py"))
    named = set(re.findall(r"`(test_\w+)`", text))
    assert len(named) > 15 and [name for name in sorted(named) if f"def {name}(" not in here] == []


def test_what_the_gate_keeps_is_private_and_holds_no_text_of_the_action(signing):
    signing.ask()
    signing.approve()
    signing.call()
    folder = signing.service / "human-gate"
    kept = sorted(path.relative_to(folder).parts[0] for path in folder.rglob("*") if path.is_file())
    assert kept == ["asked", "passkey", "saw", "stands", "used"]
    for path in filter(Path.is_file, folder.rglob("*")):
        assert not re.search("jane|Reference|worked", path.read_text(encoding="utf-8"))
        assert os.name == "nt" or path.stat().st_mode & 0o077 == 0
    assert os.name == "nt" or folder.stat().st_mode & 0o077 == 0


def aged(desk) -> None:
    for path in filter(Path.is_file, (desk.service / "human-gate").rglob("*.json")):
        os.utime(path, (0, time.time() - gate.KEEP_SECONDS - 60))


@pytest.mark.parametrize("ends", ["sent", "withdrawn"])
def test_an_old_question_that_holds_nothing_is_dropped_when_the_next_one_is_asked(signing, ends):
    signing.ask()
    if ends == "sent":
        signing.approve()
        assert decided(signing.call()) == "allow"
    else:
        assert signing.update(op="withdraw", key=KEY, reason="Not needed.")["status"] == "applied"
    aged(signing)
    signing.ask(value=NOTE, key="person.two")
    folder = signing.service / "human-gate"
    assert [len(list((folder / drawer).iterdir())) for drawer in ("asked", "stands", "pressed")] == [1, 1, 0]


@pytest.mark.parametrize(("human", "said"), [
    ("nothing", verdict("waiting", why=gate.WAITING_PASSKEY)), ("no", verdict("rejected")),
    ("yes", verdict("expired", why="a signature counts for 24 hours"))], ids=["open", "no", "an unused yes"])
def test_an_old_question_that_still_holds_its_action_is_never_dropped(signing, human, said):
    """CodeRabbit on #1139: after 90 days without an ask the No was gone, and the human's rule let the call through."""
    signing.allow("mcp__mail")
    signing.ask()
    if human == "no":
        signing.act(option=action.REJECT)
    elif human == "yes":
        signing.approve(ago=gate.SIGNED_SECONDS + 60)
    aged(signing)
    signing.ask(value=NOTE, key="person.two")
    assert len(marks(signing)) == 1
    assert signing.call() == said
    assert signing.call(value={**LETTER, "to": "max@example.org"})["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_letter_that_went_out_long_ago_is_not_held_again(signing):
    """The second model on #1139: the note of the use was dropped by its own age, while a later question about the same
    action kept the rest."""
    signing.allow("mcp__mail", "mcp__mail2")
    signing.ask()
    signing.approve()
    assert decided(signing.call()) == "allow"
    aged(signing)
    for path in (signing.service / "human-gate" / "used").iterdir():
        os.utime(path, (0, time.time() - gate.KEEP_SECONDS - 60))
    [first] = marks(signing)
    os.utime(first)  # the second question comes a moment before the first one is old
    signing.ask(key="person.again")
    signing.update(op="withdraw", key="person.again", reason="Not needed.")
    os.utime(first, (0, time.time() - gate.KEEP_SECONDS - 60))
    signing.ask(value=NOTE, key="person.two")
    assert first.exists()
    assert signing.call("mcp__mail2__send_message", LETTER) == verdict("permitted")


def test_the_questions_about_one_action_are_dropped_together(signing):
    """A No, then a Yes under another key by which the action went out: without the later one the No would hold again."""
    signing.allow("mcp__mail")
    signing.ask()
    signing.act(option=action.REJECT, ago=5)
    signing.ask(key="person.again")
    signing.approve(key="person.again")
    assert decided(signing.call()) == "allow"
    first, second = sorted(marks(signing), key=lambda path: json.loads(path.read_text())["key"] != KEY)
    os.utime(second, (0, time.time() - gate.KEEP_SECONDS - 60))
    signing.ask(value=NOTE, key="person.two")
    assert first.exists() and second.exists()
    aged(signing)
    signing.ask(value=NOTE, key="person.two")
    assert not first.exists() and not second.exists()


def test_the_service_and_the_hook_find_the_directory_of_a_service_installed_elsewhere(tmp_path, monkeypatch):
    """The installation says where the service keeps its state. In the service AGENTS_SERVICE_DIR comes before that, and
    for the hook, whose variables a project can set, after it and after its own registration."""
    monkeypatch.delenv("AGENTS_SERVICE_DIR", raising=False)
    monkeypatch.setattr(gate, "installation_root", lambda: tmp_path)
    assert gate.state_directory() == gate.hook_directory(None) == gate.state_dir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".shared-service.json").write_text(json.dumps({"directory": str(tmp_path / "elsewhere")}))
    assert gate.state_directory() == gate.hook_directory(None) == tmp_path / "elsewhere"
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(tmp_path / "named"))
    assert gate.state_directory() == (tmp_path / "named").resolve()
    assert gate.hook_directory(None) == tmp_path / "elsewhere"
    assert gate.hook_directory(str(tmp_path / "registered")) == tmp_path / "registered"
    (tmp_path / "data" / ".shared-service.json").unlink()
    assert gate.hook_directory(None) == (tmp_path / "named").resolve()

"""Inventory of a Claude Code thread from its transcript, for flows/thread-close.md.

    python scripts/dev/thread_inventory.py --session <uuid>
    python scripts/dev/thread_inventory.py --transcript <part.jsonl> [--transcript <part.jsonl> ...]
    python scripts/dev/thread_inventory.py --project-dir <working directory> --latest

Prints one JSON object and only reads. The inventory is evidence of what the thread
did, taken from its transcript instead of the model's memory, which may have been
compacted. It is not evidence that the work is correct or still current: the flow
verifies every item against the live state.

`--session` looks for `<uuid>.jsonl` under `projects/*/` of `$CLAUDE_CONFIG_DIR` and
every `~/.claude*` directory. In Claude Code the session id is the directory name
above the session's scratchpad. `--latest` takes the newest transcript of a project and
lists the other transcripts written in the last hour, because several sessions can
run in one project at the same time.

Work delegated to subagents and workflow agents is read from the transcripts in the
session's directory (`<uuid>/subagents/`, `<uuid>/workflows/`); its items carry the
agent's file name in `by`. Background tasks come only from the results of the tools
that start or stop them, including commands that a timeout moved to the background.

An edit-tool call whose result is a refusal or an error, such as a block by a
PreToolUse hook, changed no file, so its path reaches none of `files_written`,
`memory_writes`, `scratchpad_paths` and `directories`. A call with no result in
the transcript still counts, because it may have run.

Shell commands are split into simple commands at unquoted operators and line ends,
so quoted text is never read as a command, while command substitutions and the
scripts of `bash -c` are. A heredoc body counts as commands only when a shell reads
it; otherwise it is data, such as a commit message or a file, and its references
are not collected. Only the command substitutions of an unquoted body (`<<EOF`)
run. A heredoc without its delimiter line takes the rest of the command, as the
shell reads it. Wrappers such as `sudo -u bot`, `timeout 60` or `xargs` are read
through to the command they run, and the arguments of `eval` and `trap` are commands.
Files the shell itself writes, through output redirections and `tee`, are listed in
`shell_writes`; what other programs write, such as cp, mv or sed -i, is not.

Commands of the Windows `PowerShell` tool go through the same classification with
PowerShell syntax: statements separate on `;`, a newline, a pipe and the braces of a
block, Windows PowerShell 5.1 has neither `&&` nor `||`, the escape character is a
backtick so a backslash stays a path separator, a here-string is a body, and
`Set-Content`, `Add-Content`, `Out-File`, `>` and `>>` write files, the first two of
them one per element of a path array and `Out-File` the one destination its
parameter declares. A `@'…'@` body is
literal throughout; in a `@"…"@` one the text is data as well, but its `$(…)`
subexpressions run and are read, as those of a `"…"` string are. An output capture such
as `$sha = git rev-parse HEAD` is still a git command. Braces that only define a body,
as `function f { … }` and `$b = { … }` do, perform none of it, so its statements are not
counted; a later call of such a name is unclassified rather than a silent pass.

Token usage is counted once per model response: the transcript repeats a response's
usage on every entry (thinking, text, tool call) that the response produced, and where
those entries differ in a count, the largest one is the response's. The counting is
`src/transcript_usage.py`, which the worker exchange shares. Texts
are shortened, common credential shapes are masked in every printed string, paths
included, and tool inputs are reduced to the tool name and its target identifiers.
An entry of an unexpected shape is counted in `skipped_entries` and never stops the run.
"""
from __future__ import annotations

import argparse
import bisect
import json
import ntpath
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Collection
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # run by path from any directory: the checkout holds the counting
    sys.path.insert(0, str(REPO_ROOT))
from src import transcript_usage  # noqa: E402

MAX_TEXT = 500
MAX_COMMAND = 200
MAX_DEPTH = 20  # nested substitutions and subshells parsed recursively
ARITHMETIC_SCAN = 4096  # how far `((` looks for its `))` before it is read as subshells
HTTP_URL = re.compile(r"https?://\S+\Z")
GITHUB_URL = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/(pull|issues)/(\d+)")
GITLAB_MR_URL = re.compile(r"https?://([\w.-]+(?::\d+)?)/((?:[\w.-]+/)+[\w.-]+)/-/merge_requests/(\d+)")
SHORT_REF = re.compile(r"(?<![\w/.-])([A-Za-z0-9][\w.-]*/[\w.-]+)#(\d+)\b")
URL_HOST = re.compile(r"https?://([^/?#]+)")  # the host a link names, which is part of a reference
# A pull request on a forge that is neither github.com nor GitLab: only its own link names the host.
FORGE_PULL_REQUEST = "forge_pull_request"
SHELL_SPECIAL = re.compile(r"[\\'\"#<\n;|&()`]")
QUOTE_END = {"'": re.compile(r"'"), "$'": re.compile(r"['\\]"), '"': re.compile(r'["\\`]|\$\(')}
HEREDOC = re.compile(r"<<(-?)[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|<>()'\"\\])+)")
QUOTING = re.compile(r"'([^']*)'|\"([^\"]*)\"|\\(.)")  # quote removal in a heredoc delimiter
BODY_EXPANSION = re.compile(r"\\|`|\$\(")  # what an unquoted heredoc body runs, and its escape
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "builtin"}
# Programs that run the command after their own options: the options that take a value, the
# operands before the command (the duration of `timeout 60 git push`), and the options that
# set the directory the command runs in.
WRAPPERS = {
    "env": ({"-u", "--unset", "-C", "--chdir", "-P", "-S", "--split-string", "-a", "--argv0"}, 0, {"-C", "--chdir"}),
    "sudo": ({"-u", "--user", "-g", "--group", "-p", "--prompt", "-C", "--close-from", "-D", "--chdir", "-r",
              "--role", "-t", "--type", "-T", "--command-timeout", "-U", "--other-user"}, 0, {"-D", "--chdir"}),
    "xargs": ({"-I", "-J", "-R", "-S", "-n", "--max-args", "-L", "--max-lines", "-P", "--max-procs", "-s",
               "--max-chars", "-E", "--eof", "-d", "--delimiter", "-a", "--arg-file"}, 0, set()),
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1, set()),
    "nice": ({"-n", "--adjustment"}, 0, set()),
    "stdbuf": ({"-i", "--input", "-o", "--output", "-e", "--error"}, 0, set()),
    "exec": ({"-a"}, 0, set()),
    "time": ({"-o", "--output", "-f", "--format"}, 0, set()), "nohup": (set(), 0, set()),
    "command": (set(), 0, set()),
}
# Markers around the commands of a subshell, a substitution or a child shell: a `cd` there
# does not move the commands after them.
SCOPE_IN, SCOPE_OUT = object(), object()
CHDIR = object()  # (CHDIR, path) sets the directory the next commands of a scope run in
DEFINE = object()  # (DEFINE, name) names a PowerShell body that was defined here and did not run
MENTION = object()  # (MENTION, text) is a statement that was defined, not run: read for references only
# Wrapper options that run no command: `command -v git` looks it up, `sudo -l` lists rights.
NO_EXEC = {"command": {"-v", "-V"}, "sudo": {"-l", "--list", "-v", "--validate", "-k", "-K", "--reset-timestamp",
                                             "--remove-timestamp", "-V", "--version", "-h", "--help"}}
REDIRECTION = re.compile(r"\d*(?:&>>?|>>?|<|>&|<&|>\|)")  # alone it takes the next word as its target
KEYWORD_PREFIX = re.compile(r"^(?:(?:if|then|elif|else|while|until|do|!|\{)\s+)+")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")  # NAME=value before a program, a quoted value with spaces too
# Tags the client writes into user entries; a prompt can start with `<` too, as <pasted_content> does.
QUOTED_TILDE = re.compile(r"(?<![^\s=])(?:(['\"])|\\)~")  # a quoted or escaped ~ starting a word
QUOTED_OPERATOR = re.compile(r"(?<!\S)(?:(['\"])|\\)(?=\d*[<>&])")  # the same for a redirection's operator
# git; where it is the program, also with its own name quoted or escaped. After it a quoted word is an operand, before
# it perhaps code, as in eval's.
GIT_WORD = re.compile(r"""(?<![^\s/])git\s|^\s*(?:\\git|(['"])(?:[^'"=]*/)?git\1)\s""")
LEADING_REMINDERS = re.compile(r"\s*(?:<system-reminder>.*?</system-reminder>\s*)+", re.DOTALL)
CLIENT_TAG = re.compile(r"<(?:command-|local-command-|bash-|task-notification|system-reminder|artifact-content-)")
ARRAY_ASSIGNMENT = re.compile(r"(?:^|\s)[A-Za-z_]\w*\+?=$")  # NAME=( starts array elements, which are data
TOKEN_SPLIT = re.compile(r"[\s'\"`|;&()<>=,]+")
# Windows PowerShell 5.1, which the Claude Code `PowerShell` tool runs, is not a POSIX shell: it
# has neither `&&` nor `||`, its escape character is a backtick, so a backslash stays a path
# separator, and a `@'…'@` or `@"…"@` here-string is a body rather than a command.
PS_SPECIAL = re.compile(r"[`'\"#;\n|{}()$@<]")
PS_DOUBLE_END = re.compile(r"`|\"|\$\(")  # what ends or interrupts a "..." string
PS_HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n")
PS_BODY_RUNS = re.compile(r"`|\$\(")  # in a `@"…"@` body: the escape character, and a subexpression
PS_ASSIGNMENT = re.compile(r"^\$[\w:.\[\]{}]+\s*[-+*/%]?=\s*")  # `$x = git log` still runs git
# What stands before the `{` of a body that is only defined there: a named definition, or an
# assignment, which stores a script block for a later call. `if`, `foreach`, `while`, `try`,
# `switch`, an invoked block (`& { … }`, `. { … }`, `Invoke-Command { … }`) and a hash table
# literal match neither, so their braces keep holding statements that run where they stand.
PS_DEFINITION = re.compile(r"^(?:function|filter|workflow)\s+([^\s({]+)", re.IGNORECASE)
PS_ASSIGNED = re.compile(r"^(.*?)\s*[-+*/%]?=$", re.DOTALL)
PS_CALL = {"&", "."}  # the call operator and dot sourcing, as in `& git push`
PS_CHAIN = {"&&", "||"}  # operators PowerShell 7 chains commands with and 5.1 does not have
PS_KEYWORDS = {"if", "elseif", "else", "while", "do", "foreach", "for", "switch", "try", "catch",
               "finally", "begin", "process", "end", "param", "return", "function", "filter"}
PS_CHDIR = {"cd", "chdir", "sl", "set-location"}
PS_WRITE_CMDLETS = {"set-content", "add-content", "out-file"}
PS_PATH_PARAMETERS = {"-path", "-literalpath", "-filepath"}
# Of those cmdlets, the one whose destination is a single file: `Set-Content` and `Add-Content`
# declare `-Path` and `-LiteralPath` as `string[]`, so each element they name is written, while
# `Out-File` declares its destination as one `string`, which cannot hold an array. A comma there
# builds an array all the same, and a `string` parameter takes an array as its elements joined by
# `$OFS`, a single space by default: one file of that name, never one file per element.
PS_SCALAR_PATH = {"out-file"}
# Parameters of those cmdlets that take a value, so their value is not read as the path. The
# switches are not enumerated: another parameter with a value can still shift the positional pick.
PS_VALUE_PARAMETERS = {"-value", "-encoding", "-width", "-delimiter", "-stream", "-filter",
                       "-include", "-exclude", "-inputobject"}
# PowerShell's bit bucket, as `/dev/null` is a POSIX shell's. Its brace form `${null}` is not here:
# `_ps_word` elides a brace expression to `${…}`, which no longer says which variable was written.
PS_NULL = {"$null"}
PS_EXECUTABLE = re.compile(r"\.(?:exe|cmd|bat|com|ps1)$", re.IGNORECASE)
WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/])")  # a drive, as in C:\dir, or a UNC share
SHELL_TOOLS = {"Bash": "bash", "PowerShell": "powershell"}  # the client tools whose input is a command
NOTICE = re.compile(r"<task-notification>(.*?)(?:</task-notification>|$)", re.S)
TASK_ID = re.compile(r"<task-id>(\w+)</task-id>")
STATUS = re.compile(r"<status>(\w+)</status>")
# Background work is read only from the results of the tools that start or stop it: the same
# words in a file, a log or another command's output start or stop nothing.
BACKGROUND_START = re.compile(r"\s*Command (?:running in background with ID: |did not complete within .*?"
                              r"moved to the background \(ID: )(\w+)")
STARTED = {
    "Bash": BACKGROUND_START,
    "PowerShell": BACKGROUND_START,  # the same message, as far as this helper can tell from a transcript
    "Monitor": re.compile(r"\s*Monitor started \(task (\w+)"),
    "Workflow": re.compile(r"\s*Workflow launched in background\. Task ID: (\w+)"),
    "Agent": re.compile(r"\s*Async agent launched.*?agentId: (\w+)", re.S),
}
STOPPED = re.compile(r"Successfully stopped task: (\w+)")  # in TaskStop results
# Either separator: a Windows client records `C:\Users\u\.claude\projects\p\memory\x.md`.
TOOL_ERROR = "<tool_use_error>"  # how the client opens the result of a call that failed
HOOK_REFUSAL = re.compile(r"PreToolUse:\S+ hook error")  # how it opens one that a PreToolUse hook blocked
MEMORY_PATH = re.compile(r"[/\\]projects[/\\][^/\\]+[/\\]memory[/\\]")
SCRATCHPAD_PATH = re.compile(r"[/\\]scratchpad")  # either separator, as `MEMORY_PATH` has
# How near an entry of the transcript a memory file's modification time must fall to count as this
# session's: a session open for days spans its whole memory directory, whoever wrote what is in it.
MEMORY_ACTIVITY_WINDOW = 300
# Phrases with which a model takes back its own earlier statement. They are candidates
# for the audit, not conclusions: the flow reads each one in context.
CORRECTION = re.compile(
    r"(?i)\b(?:my mistake|i was wrong|my error|i misstated|i retract|that was wrong|incorrectly (?:stated|claimed|said))\b"
    r"|мо(?:я|ей|ю) ошибк|я ошиб(?:ся|лась)|по моей вине|(?:неверн|ошибочн)\w* (?:подсч|утвержд|сказал|написал|назвал)"
    r"|был[аои]? неверн")
# Common credential shapes, masked in every text the inventory prints.
SECRET = re.compile(
    r"(?i)(authorization:\s*(?:bearer\s+|basic\s+|token\s+)?|bearer\s+"
    r"|(?:api[_-]?key|token|password|secret)[\"']?\s*[=:]\s*)"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[\"']?[^\s\"',;]+)"  # a quoted value is masked whole, spaces too
    r"|\bsk-[A-Za-z0-9_-]{12,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|(?<=://)[^\s/?#@:'\"]+:[^\s/?#'\"]+(?=@[^\s/?#@'\"]+(?:[/?#\s'\"]|$))")  # user:password@ in a URL
WRITE_VERBS = {
    "add", "append", "approve", "archive", "assign", "attach", "batch", "cancel", "close", "comment", "complete",
    "create", "delete", "disable", "edit", "enable", "execute", "import", "insert", "invite", "link", "mark",
    "merge", "move", "patch", "pin", "post", "publish", "push", "put", "react", "remove", "rename", "reopen",
    "replace", "reply", "request", "resolve", "restore", "run", "save", "schedule", "send", "set", "start", "stop",
    "submit", "tag", "transition", "trigger", "unlink", "unpin", "untag", "update", "upload", "write"}
READ_VERBS = {
    "browse", "check", "count", "describe", "explore", "fetch", "filter", "find", "get", "guide", "history", "list",
    "load", "lookup", "query", "read", "retrieve", "search", "select", "show", "status", "view"}
# Servers the host application itself provides (task list, chat title, chapters, panes). The
# prefix alone does not say a call stays inside the application: the host's tool surface is the
# vendor's and changes between releases, so only the names below are counted apart. A tool of
# such a server that is not listed is classified by the ordinary rules, which make it a write or
# leave it unclassified, so a new or renamed one is reported instead of disappearing into the
# local counter. `mcp__ccd_pr__set_monitor`, which arms the application to push commits and
# answer review comments on a pull request, and `mcp__ccd_session__start_session`, which starts
# another session, are measured examples: both act outside the application and neither is here.
CLIENT_LOCAL_SERVER = re.compile(r"^mcp__ccd_")
CLIENT_LOCAL_TOOLS = {
    # the turn's own task list and next-step box; `advance` is a retired name old transcripts hold
    "mcp__ccd_turn__update_plan", "mcp__ccd_turn__wrap_up", "mcp__ccd_turn__advance",
    # the session's own record in the application: its title, chapters, cards, usage and history
    "mcp__ccd_session__mark_chapter", "mcp__ccd_session__dismiss_task",
    "mcp__ccd_session__list_start_targets", "mcp__ccd_session_mgmt__set_session_title",
    "mcp__ccd_session_mgmt__get_session", "mcp__ccd_session_mgmt__list_events",
    "mcp__ccd_session_mgmt__list_sessions", "mcp__ccd_session_mgmt__search_session_transcripts",
    "mcp__ccd_session_mgmt__get_usage",
    # the application's own panes and sidebar
    "mcp__ccd_view__show_pane", "mcp__ccd_sidebar__mark_completed",
    # the directory this session works in; `propose_branch` is retired too
    "mcp__ccd_directory__change_directory", "mcp__ccd_directory__request_directory",
    "mcp__ccd_directory__propose_branch",
    # the application's own pull-request monitor, which reads and binds but writes nothing there
    "mcp__ccd_pr__get_status", "mcp__ccd_pr__bind_pr",
    # this session's connectors: the connector's own calls are recorded when they happen
    "mcp__ccd_connectors__session_connectors_status",
    "mcp__ccd_connectors__set_session_connector_enabled",
    # the user's own file manager, which is shown a path and nothing more
    "mcp__ccd_host__reveal_path",
    # holds off this computer's idle sleep while the session works; no setting is changed
    "mcp__ccd_host__request_keep_awake"}
# Tools whose name starts with a write verb but which only return text or a verdict.
READ_ONLY_TOOLS = {"run_flow", "validate_subagent_result"}
TARGET_KEYS = ("trigger_id", "id", "task_id", "list_id", "doc_id", "url", "owner", "repo", "pullNumber",
               "issue_number", "number", "path", "file_path", "name", "title", "collection", "channel")
WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}
SCHEDULE_TOOLS = {"ScheduleWakeup", "CronCreate", "CronDelete"}
REMOTE_WRITE_ACTIONS = {"create", "update", "run", "create_webhook_trigger", "delete"}
ARTIFACT_READ_ACTIONS = {"read", "list", "get", "query", "open", "quickstart", "watch"}
GIT_READ_ONLY = {"status", "log", "diff", "show", "rev-parse", "rev-list", "merge-base", "ls-files",
                 "ls-remote", "ls-tree", "describe", "blame", "grep", "shortlog", "for-each-ref", "cat-file",
                 "check-ignore", "version", "help", "count-objects", "name-rev", "var", "archive",
                 "merge-tree", "format-patch", "range-diff", "whatchanged", "show-ref", "verify-commit",
                 "diff-tree", "diff-index", "diff-files", "check-attr", "check-ref-format", "show-branch",
                 "cherry", "fsck", "verify-tag", "get-tar-commit-id"}
GIT_WRITES = {"commit", "push", "pull", "rebase", "merge", "reset", "cherry-pick", "revert", "clean", "rm", "mv",
              "restore", "am", "apply", "init", "clone", "switch", "checkout", "gc", "prune", "update-ref", "add",
              "filter-branch", "filter-repo", "fast-import", "rerere"}
GIT_SUBCOMMAND_WRITES = {
    "notes": {"add", "append", "copy", "edit", "merge", "remove", "prune"},
    "sparse-checkout": {"set", "add", "init", "disable", "reapply"},
    "submodule": {"add", "update", "init", "deinit", "sync", "absorbgitdirs", "set-branch", "set-url"},
    "bisect": {"start", "good", "bad", "new", "old", "skip", "reset", "replay", "run"},
    "lfs": {"track", "untrack", "install", "uninstall", "push", "pull", "fetch", "checkout", "migrate", "lock",
            "unlock", "prune"},
    "bundle": {"unbundle"},
}
GIT_SUBCOMMAND_READS = {"notes": {"show", "list", "get-ref"}, "sparse-checkout": {"list"},
                        "bundle": {"create", "verify", "list-heads"},
                        "submodule": {"status", "summary", "foreach"}, "bisect": {"log", "visualize", "view"},
                        "lfs": {"ls-files", "status", "env", "version", "logs", "locks"}}
# `git tag`, `git branch` and `git replace` list unless given a name or a flag that changes refs.
GIT_TAG_READS = {"-l", "--list", "-v", "--verify", "-n", "--contains", "--no-contains", "--merged", "--no-merged",
                 "--points-at"}
GIT_TAG_VALUES = {"-m", "--message", "-F", "--file", "-u", "--local-user", "--sort", "--format", "--cleanup",
                  "--trailer"}
GIT_BRANCH_WRITES = {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-u", "--set-upstream-to",
                     "--unset-upstream", "--edit-description"}
GIT_BRANCH_READS = {"-l", "--list", "-a", "--all", "-r", "--remotes", "--show-current", "--contains", "--no-contains",
                    "--merged", "--no-merged", "--points-at"}
GIT_CLONE_VALUES = {"-o", "--origin", "-b", "--branch", "-u", "--upload-pack", "--reference", "--reference-if-able",
                    "--separate-git-dir", "--depth", "--shallow-since", "--shallow-exclude", "-c", "--config",
                    "--filter", "--template", "-j", "--jobs", "--server-option", "--bundle-uri", "--ref-format",
                    "--revision"}
GIT_INIT_VALUES = {"--template", "--separate-git-dir", "-b", "--initial-branch", "--object-format", "--ref-format"}
# Subcommands with --dry-run, and those where -n, also in a cluster such as -fdn, means it.
GIT_DRY_RUN = {"push", "clean", "commit", "add", "rm", "mv", "prune", "filter-repo", "worktree", "remote", "reflog",
               "notes"}
GIT_DRY_RUN_N = {"push", "clean", "add", "rm", "mv", "prune", "worktree", "remote", "reflog", "notes"}
GIT_FETCH_VALUES = {"--depth", "--deepen", "--shallow-since", "--shallow-exclude", "-j", "--jobs", "--upload-pack",
                    "--negotiation-tip", "-o", "--server-option", "--filter", "--refmap"}
GH_READ_GROUPS = {"auth", "config", "help", "version", "search", "browse", "status"}  # after GH_WRITES
GH_READ_VERBS = {"view", "list", "status", "checks", "diff", "search", "browse", "watch", "download", "verify"}
# Flags of `gh pr` and `gh issue` that take a value (gh 2.96), and the verbs where the same short
# flag is a switch instead, as `-s` is --squash for `gh pr merge` and --state elsewhere.
GH_VALUE_FLAGS = {
    "-A", "-B", "-F", "-H", "-L", "-R", "-S", "-T", "-a", "-b", "-c", "-e", "-i", "-l", "-m", "-n", "-p", "-q", "-r",
    "-s", "-t", "--add-assignee", "--add-blocked-by", "--add-blocking", "--add-label", "--add-project",
    "--add-reviewer", "--add-sub-issue", "--app", "--assignee", "--author", "--author-email", "--base",
    "--blocked-by", "--blocking", "--body", "--body-file", "--branch", "--branch-repo", "--color", "--comment",
    "--duplicate-of", "--exclude", "--head", "--interval", "--jq", "--json", "--label", "--limit",
    "--match-head-commit", "--mention", "--milestone", "--name", "--parent", "--project", "--reason", "--recover",
    "--remove-assignee", "--remove-blocked-by", "--remove-blocking", "--remove-label", "--remove-project",
    "--remove-reviewer", "--remove-sub-issue", "--repo", "--reviewer", "--search", "--state", "--subject",
    "--template", "--title", "--type"}
GH_SWITCHES = {("pr", "merge"): {"-m", "-r", "-s"}, ("pr", "review"): {"-a", "-c", "-r", "--comment"},
               ("pr", "create"): {"-e"}, ("pr", "comment"): {"-e"}, ("pr", "view"): {"-c"}, ("pr", "status"): {"-c"},
               ("issue", "create"): {"-e"}, ("issue", "comment"): {"-e"}, ("issue", "view"): {"-c"},
               ("issue", "develop"): {"-c", "-l"}}
GH_API_VALUES = {"-X", "--method", "-H", "--header", "-f", "--raw-field", "-F", "--field", "-q", "--jq", "-t",
                 "--template", "--input", "-p", "--preview", "--cache", "--hostname"}
GH_API_REF = re.compile(r"(?:^|/)repos/([^/\s?]+)/([^/\s?]+)/(issues|pulls)/([0-9]+)(?:[/?]|$)")
GH_WRITES = {
    "pr": {"create", "merge", "close", "reopen", "comment", "edit", "review", "ready", "lock", "unlock", "revert",
           "update-branch", "checkout"},
    "issue": {"create", "close", "reopen", "comment", "edit", "delete", "transfer", "pin", "unpin", "lock", "unlock",
              "develop"},
    "release": {"create", "delete", "edit", "upload"},
    "repo": {"create", "delete", "edit", "fork", "rename", "archive", "sync"},
    "label": {"create", "delete", "edit", "clone"},
    "workflow": {"run", "enable", "disable"},
    "run": {"rerun", "cancel", "delete"},
    "secret": {"set", "delete"},
    "gist": {"create", "edit", "delete", "rename"},
    "variable": {"set", "delete"},
    "auth": {"login", "logout", "refresh", "setup-git", "switch"},
    "config": {"set", "clear-cache"},
}


def _mask(match: re.Match) -> str:
    return (match.group(1) or "") + "[masked]"


def _short(text, limit: int = MAX_TEXT) -> str:
    text = SECRET.sub(_mask, " ".join(str(text).split()))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _masked(value):
    """The output with credential shapes masked in every string, paths and keys included.

    Paths are kept raw until here: git roots are found from the real directories.
    """
    if isinstance(value, str):
        return SECRET.sub(_mask, value)
    if isinstance(value, dict):
        return {_masked(key): _masked(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item) for item in value]
    return value


def _first_line(text: str) -> str:
    text = text.strip()
    return _short(text.splitlines()[0] if text else "", MAX_COMMAND)


def _content(entry: dict) -> list:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else []


def _text(value) -> str:
    """Text of a tool result or message, which is a string or a list of content blocks."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_text(item.get("text", "")) if isinstance(item, dict) else str(item) for item in value)
    return ""


def _tokens(segment: str) -> list[str]:
    segment = QUOTED_TILDE.sub(lambda match: (match.group(1) or "") + "./~", segment)  # '~/x' is ./~/x
    git = GIT_WORD.search(segment)
    if git:  # and '>x' is ./>x
        segment = segment[:git.end()] + QUOTED_OPERATOR.sub(lambda match: (match.group(1) or "") + "./", segment[git.end():])
    try:
        return shlex.split(segment, posix=True)
    except ValueError:  # a quote opened on an earlier line: keep quoted words together anyway
        return [re.sub(r"[\"']", "", token) for token in re.findall(r"(?:[^\s'\"]|'[^']*'|\"[^\"]*\")+|['\"]", segment)
                if token not in ("'", '"')]


def _command_tokens(segment: str, dirs: list | None = None) -> list[str]:
    """Tokens of a simple command from its program on, which is reduced to its name.

    Keywords, assignments, `function NAME` and wrappers with their options, such as
    `sudo -u bot` or `timeout 60`, come off the front. The directories that wrappers such
    as `env -C DIR` run the command in are appended to ``dirs``.
    """
    tokens = _tokens(segment)
    while tokens:
        word = os.path.basename(tokens[0]) if tokens[0].startswith("/") else tokens[0]
        if word in KEYWORDS or ASSIGNMENT.match(word):
            tokens = tokens[1:]
        elif word in ("<<", "<<-", "<<<") or REDIRECTION.fullmatch(word):
            tokens = tokens[2:]  # a redirection before the program, and its target
        elif REDIRECTION.match(word):
            tokens = tokens[1:]  # >out, 2>/tmp/e or <<EOF before the program
        elif word == "function":
            tokens = tokens[2:]  # `function name { … }`: the body follows the name
        elif word in WRAPPERS:
            options = []
            for arg in tokens[1:]:
                if not arg.startswith("-") or arg == "--":
                    break
                options.append(arg)
            if NO_EXEC.get(word, set()) & set(options):
                return []
            tokens = _unwrap(tokens[1:], *WRAPPERS[word], dirs)
        else:
            break
    if tokens and tokens[0].startswith("/"):
        tokens[0] = os.path.basename(tokens[0])
    return tokens


def _unwrap(args: list[str], values: set, operands: int, chdir: set, dirs: list | None) -> list[str]:
    """The command a wrapper runs: what follows its options, their values and its operands."""
    index = 0
    while index < len(args) and len(args[index]) > 1 and args[index].startswith("-"):
        option = args[index]
        if option == "--":
            index += 1
            break
        if option.startswith("--"):
            name, equals, attached = option.partition("=")
            given = bool(equals)
        elif len(option) > 2 and option[:2] in values:
            name, attached, given = option[:2], option[2:], True  # -C/tmp, -S'git push'
        else:
            name, attached, given = option, "", False
        if name in ("-S", "--split-string"):  # env -S 'git push': the value is the command line
            line = attached if given else args[index + 1] if index + 1 < len(args) else ""
            return _tokens(line) + args[index + (1 if given else 2):]
        if dirs is not None and name in chdir:
            value = attached if given else args[index + 1] if index + 1 < len(args) else ""
            if value:
                dirs.append(value)
        index += 2 if not given and name in values else 1
    return args[index + operands:]


def _heredoc_body(command: str, index: int, delimiter: str, tabs: bool, substitution: bool) -> tuple[str, int]:
    """The body of a heredoc that starts at ``index``, and where the parse goes on after it.

    The body ends at its delimiter line. Inside `$(…)` bash also ends it at a line that starts
    with the delimiter and `)`, as in `EOF)"`, and the parse goes on at that `)`. Without either,
    the body runs to the end of the input, as bash and zsh read it.
    """
    lines, length = [], len(command)
    while index < length:
        end = command.find("\n", index)
        end = length if end < 0 else end
        line = command[index:end]
        text = line.lstrip("\t") if tabs else line
        if text.rstrip("\r") == delimiter:
            return "\n".join(lines), min(end + 1, length)
        if substitution and text.startswith(delimiter + ")"):
            return "\n".join(lines), index + len(line) - len(text) + len(delimiter)
        lines.append(line)
        index = end + 1
    return "\n".join(lines), length


def _expansions(body: str, depth: int) -> list[str]:
    """Commands that an unquoted heredoc body runs: its `$(…)` and backquoted substitutions.
    The rest of the body is data, and an escaped `\\$(` stays text."""
    segments, index, length = [], 0, len(body)
    if depth >= MAX_DEPTH:
        return segments
    while True:
        match = BODY_EXPANSION.search(body, index)
        if not match:
            return segments
        index = match.start()
        if match.group() == "\\":
            index += 2
        elif match.group() == "`":
            end = body.find("`", index + 1)
            end = length if end < 0 else end
            segments.extend(_scoped(_segments(body[index + 1:end], depth + 1)))
            index = end + 1
        else:
            inner, index = _parse(body, index + 2, depth + 1, "$(")
            segments.extend(_scoped(inner))


def _skip_group(command: str, index: int, stop: int | None = None) -> int | None:
    """The index after the `)` that closes the `(` at ``index``, past quotes and inner groups,
    or None when nothing before ``stop`` closes it."""
    depth, quote, stop = 0, None, len(command) if stop is None else min(stop, len(command))
    while index < stop:
        char = command[index]
        if quote:
            if char == "\\" and quote != "'":
                index += 1
            elif char == quote:
                quote = None
        elif char == "\\":
            index += 1
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                return index + 1
        index += 1
    return None


def _arithmetic_end(command: str, index: int) -> int | None:
    """The index after `((...))` at ``index``, where `<` and `>` compare, or None when the
    parentheses are subshells. Arithmetic is short, so the search stops after ARITHMETIC_SCAN."""
    if not command.startswith("((", index):
        return None
    end = _skip_group(command, index, index + ARITHMETIC_SCAN)
    return end if end is not None and command[end - 2:end] == "))" else None


def _scoped(segments: list) -> list:
    """Segments that run in a subshell or a child shell, between scope markers."""
    return [SCOPE_IN, *segments, SCOPE_OUT]


def _substitutions(segments: list) -> list:
    """Only the scoped segments, such as the substitutions among array elements that are data."""
    kept, depth = [], 0
    for segment in segments:
        depth += segment is SCOPE_IN
        if depth:
            kept.append(segment)
        depth -= segment is SCOPE_OUT
    return kept


def _shell_input(tokens: list[str]) -> tuple[str, str | None]:
    """Where a shell takes its commands from: ("script", text) for -c or a here-string,
    ("stdin", None), or ("file", None) for a script file or `< file`.

    Redirections, the value of --rcfile, and the option names after -o or -O, also in a
    cluster such as `-euo pipefail`, are not the script.
    """
    command_string = stdin = False
    here = operand = source = None  # source: the last input redirection, which wins over a pipe
    index, options = 1, True
    while index < len(tokens) and operand is None:
        token = tokens[index]
        if token == "<<<":
            here, source = (tokens[index + 1] if index + 1 < len(tokens) else ""), "here"
            index += 2
        elif token in ("<<", "<<-"):
            source = "heredoc"
            index += 2  # a heredoc and its delimiter
        elif REDIRECTION.fullmatch(token):
            source = "file" if token in ("<", "0<") else source
            index += 2  # an operator such as > or 2> and its target
        elif REDIRECTION.match(token):
            if token.startswith("<<"):
                source = "heredoc"  # <<EOF
            elif re.match(r"0?<(?![&(])", token):
                source = "file"  # <script.sh
            index += 1  # 2>&1, >file
        elif options and token == "--":
            options, index = False, index + 1
        elif options and token in ("--rcfile", "--init-file"):
            index += 2
        elif options and len(token) > 1 and token[0] in "-+":
            flags = "" if token.startswith("--") else token[1:]
            command_string = command_string or "c" in flags
            stdin = stdin or "s" in flags
            index += 1 + flags.count("o") + flags.count("O")
        else:
            operand = token
    if command_string:
        return ("script", operand) if operand is not None else ("file", None)
    if (operand is not None and not stdin) or source == "file":
        return "file", None
    return ("script", here) if source == "here" else ("stdin", None)


def _segments(command: str, depth: int = 0) -> list[str]:
    """Simple commands of a shell command line, split at unquoted operators and line ends.

    Command substitutions become segments of their own and `$(…)` in the command around
    them. A heredoc body is data unless a shell reads it, as in `bash <<'EOF'`, but the
    substitutions of an unquoted body (`<<EOF`) run. Nesting past MAX_DEPTH is not read.
    """
    return _parse(command, 0, depth, None)[0] if depth < MAX_DEPTH else []


def _parse(command: str, index: int, depth: int, context: str | None) -> tuple[list[str], int]:
    """Segments from ``index`` to the end, or with a ``context`` to the `)` that closes it:
    "(" for a subshell, "$(" inside a command substitution.

    A `<<` inside parentheses that close on the same line, as in `$((1<<2))`, opens no heredoc.
    """
    segments, current, heredocs, undecided, piped = [], [], [], [], []
    quote, length = None, len(command)

    def add(text: str) -> None:
        if text:
            current.append(text)

    def flush(pipe: bool = False) -> None:
        """End a simple command; with ``pipe`` its output goes to the next one."""
        segment = "".join(current).strip()
        if segment:
            segments.append(segment)
        tokens = _command_tokens(segment) if undecided or piped else []
        reads = bool(tokens) and tokens[0] in SHELLS and _shell_input(tokens)[0] == "stdin"
        for entry in piped:  # `cat <<'EOF' | bash`: the body reaches this shell, unless it has its own
            entry[2] = entry[2] or (reads and not undecided)
        passes = tokens[:1] == ["tee"] or (tokens[:1] == ["cat"] and set(_positional(tokens[1:], set())) <= {"-"}
                                           and not any(map(REDIRECTION.match, tokens[1:])))
        carried = piped[:] if passes else []  # `| cat |` and `| tee log |` pass their input on
        piped.clear()
        for entry in undecided:  # decided once per simple command, from its whole text
            entry[2] = reads
        if pipe:
            piped.extend(undecided + carried)
        undecided.clear()
        current.clear()

    def backquoted(start: int) -> int:
        end = command.find("`", start + 1)
        end = length if end < 0 else end
        segments.extend(_scoped(_segments(command[start + 1:end], depth + 1)))
        current.append("`…`")
        return end + 1

    while index < length:
        if quote:
            match = QUOTE_END[quote].search(command, index)
            if not match:
                add(command[index:])
                break
            add(command[index:match.start()])
            index, found = match.start(), match.group()
            if found == "$(" and depth < MAX_DEPTH:  # a substitution inside "..." runs too
                inner, index = _parse(command, index + 2, depth + 1, "$(")
                segments.extend(_scoped(inner))
                current.append("$(…)")
            elif found == "`":
                index = backquoted(index)
            elif found == "$(":  # nesting past MAX_DEPTH is not read
                current.append("$(…)")
                index = _skip_group(command, index + 1) or length
            elif found == "\\":  # an escape inside "..." or $'...'
                if command.startswith("\n", index + 1):
                    index += 2  # a line continuation
                else:
                    current.append(command[index:index + 2])
                    index += 2
            else:
                current.append(found)
                quote, index = None, index + 1
            continue
        match = SHELL_SPECIAL.search(command, index)
        if not match:
            add(command[index:])
            break
        add(command[index:match.start()])
        index, char = match.start(), match.group()
        last = "".join(current[-1:])
        word_start = not last[-1:].strip() and not last.startswith("\\")  # `foo\ #bar` is one word
        if char == "\\":
            if command.startswith("\n", index + 1) or command.startswith("\r\n", index + 1):
                index += 2 if command[index + 1] == "\n" else 3  # a line continuation
            else:
                current.append(command[index:index + 2])
                index += 2
        elif char in "'\"":
            quote = "$'" if char == "'" and command[index - 1:index] == "$" else char
            current.append(char)
            index += 1
        elif char == "#" and word_start:  # a comment runs to the end of the line
            end = command.find("\n", index)
            index = length if end < 0 else end
        elif char == "#":
            current.append(char)  # inside a word, as in a#b
            index += 1
        elif char == "<" and command.startswith("<<", index) and not command.startswith("<<<", index):
            heredoc = HEREDOC.match(command, index)
            text = heredoc.group() if heredoc else "<<"
            if heredoc:
                word = heredoc.group(2)
                delimiter = QUOTING.sub(lambda part: "".join(filter(None, part.groups())), word)
                quoted = word != delimiter  # any quoting, as in 'EOF', E"OF" or \EOF, keeps the body text
                entry = [delimiter, heredoc.group(1) == "-", False, quoted]
                heredocs.append(entry)
                undecided.append(entry)
            current.append(text)
            index += len(text)
        elif char == "<":
            text = "<<<" if command.startswith("<<<", index) else "<"
            current.append(text)
            index += len(text)
        elif char == "\n":
            flush()
            index += 1
            for delimiter, tabs, reads, quoted in heredocs:
                body, index = _heredoc_body(command, index, delimiter, tabs, context == "$(")
                if reads:
                    segments.extend(_scoped(_segments(body, depth + 1)))
                elif not quoted:
                    segments.extend(_expansions(body, depth + 1))
            heredocs = []
        elif char == "&" and (command[index - 1:index] in (">", "<") or command.startswith(">", index + 1)):
            current.append(char)  # a redirection such as 2>&1 or &>file
            index += 1
        elif char == "(" and (end := _arithmetic_end(command, index)) is not None:
            segments.extend(_expansions(command[index + 2:end - 2], depth + 1))  # only its substitutions run
            current.append("((…))")
            index = end
        elif char == "(" and depth < MAX_DEPTH:
            substitution = command[index - 1:index] == "$"
            array = not substitution and bool(ARRAY_ASSIGNMENT.search("".join(current[-1:])))
            if not substitution and not array:
                flush()  # a subshell, a group or a function's parentheses
            inner_context = "$(" if substitution or context == "$(" else "("
            inner, index = _parse(command, index + 1, depth + 1, inner_context)
            segments.extend(_substitutions(inner) if array else _scoped(inner))
            if substitution or array:
                current.append("(…)")
        elif char == "(":  # nesting past MAX_DEPTH is not read
            current.append("(…)")
            index = _skip_group(command, index) or length
        elif char == ")":
            flush()
            index += 1
            if context:
                return segments, index
        elif char == "`":
            index = backquoted(index)
        else:  # ; | & end a simple command, and | or |& passes its output on
            pipe = char == "|" and command[index + 1:index + 2] != "|" and command[index - 1:index] != "|"
            flush(pipe)
            index += 2 if pipe and command.startswith("&", index + 1) else 1
    flush()
    return segments, length


def _name_words(name: str) -> list[str]:
    tail = name.rsplit("__", 1)[-1]
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", tail).lower()
    # a noun, not the verbs "pull", "merge" and "request"
    spaced = re.sub(r"(pull|merge)[_\-\s]?requests?", r"\1request", spaced)
    return [word for word in re.split(r"[_\-\s]+", spaced) if word]


def _target(data) -> str:
    """The tool's target identifiers, never its full input."""
    if not isinstance(data, dict):
        return ""
    parts = [f"{key}={_short(data[key], 80)}" for key in TARGET_KEYS
             if isinstance(data.get(key), (str, int)) and str(data[key])]
    return " ".join(parts[:4])


def classify_tool(name: str, data) -> str:
    """write, read, logging, client_local or unclassified, for tools other than files and shell."""
    data = data if isinstance(data, dict) else {}
    action = data.get("action")
    if name.endswith("log_interaction"):
        return "logging"
    if name == "RemoteTrigger":
        return "write" if action in REMOTE_WRITE_ACTIONS else "read"
    if name == "Artifact":
        return "read" if (action or "publish") in ARTIFACT_READ_ACTIONS else "write"
    if name in ("ArtifactData", "ArtifactComments"):
        return "read" if not action or action in ARTIFACT_READ_ACTIONS else "write"
    if not name.startswith("mcp__"):
        return "read"
    if CLIENT_LOCAL_SERVER.match(name):
        if name in CLIENT_LOCAL_TOOLS:
            return "client_local"
        # An unknown tool of a host server is never counted apart: a write verb makes it a write,
        # with its time, actor and target, and anything else is printed as unclassified.
        return "write" if any(word in WRITE_VERBS for word in _name_words(name)) else "unclassified"
    words = _name_words(name)
    pairs = {"".join(pair) for pair in zip(words, words[1:])}  # read_only reads as read + only
    if name.rsplit("__", 1)[-1].lower() in READ_ONLY_TOOLS or "readonly" in words or "readonly" in pairs:
        return "read"
    # Word order does not decide a verdict: `get_or_create_page` writes. A read verb leading a
    # name whose object does not write, as in `get_merge_request_notes`, still reads just below.
    if any(word in WRITE_VERBS for word in words):
        return "write"
    if any(word in READ_VERBS for word in words):
        return "read"
    return "unclassified"


def _git_subcommand(tokens: list[str]) -> tuple[str, list[str], list[str]]:
    """The subcommand of a tokenised `git ...` command, its arguments, and the -C directories
    among git's own options before it."""
    index, directories = 1, []
    while index < len(tokens) and tokens[index].startswith("-"):
        if tokens[index] == "-C" and index + 1 < len(tokens):
            directories.append(tokens[index + 1])
        index += 2 if tokens[index] in ("-C", "-c") else 1
    if index >= len(tokens):
        return "", [], directories
    return tokens[index], tokens[index + 1:], directories


def git_kind(tokens: list[str]) -> str:
    """write, read or unknown for a tokenised `git ...` command; a dry run or a check reads."""
    sub, args, _ = _git_subcommand(tokens)
    if not sub or "--help" in args or "-h" in args:
        return "read"
    kind = _git_subcommand_kind(sub, args)
    return "read" if kind == "write" and _dry_run(sub, args) else kind


def _dry_run(sub: str, args: list[str]) -> bool:
    """Whether a git command that would write runs as a dry run or a check instead."""
    if sub == "apply":
        return "--apply" not in args and any(arg in ("--check", "--stat", "--numstat", "--summary") for arg in args)
    if sub in GIT_DRY_RUN and "--dry-run" in args:
        return True
    return sub in GIT_DRY_RUN_N and any(re.fullmatch(r"-[A-Za-z]*n[A-Za-z]*", arg) for arg in args)


def _after_redirections(args: list[str]) -> list[str]:
    """``args`` from the first word that is not part of a redirection: `2>/dev/null add ../wt` begins with add."""
    index = 0
    while index < len(args) and _redirection_words(args[index]):
        index += _redirection_words(args[index])
    return args[index:]


def _git_subcommand_kind(sub: str, args: list[str]) -> str:
    first = next(iter(_after_redirections(args)), "")  # `git notes 2>/dev/null` names no subcommand
    if sub in GIT_READ_ONLY:
        return "read"
    if sub in GIT_WRITES:
        return "write"
    if sub in GIT_SUBCOMMAND_WRITES:
        if first in GIT_SUBCOMMAND_WRITES[sub]:
            return "write"
        return "read" if not first or first in GIT_SUBCOMMAND_READS.get(sub, ()) else "unknown"
    if sub == "stash":
        return "read" if first in ("list", "show") else "write"
    if sub == "tag":
        return _list_or_create(args, {"-d", "--delete"}, GIT_TAG_READS, GIT_TAG_VALUES)
    if sub == "worktree":
        return "write" if first in ("add", "remove", "prune", "move", "repair", "lock", "unlock") else "read"
    if sub == "branch":
        return _list_or_create(args, GIT_BRANCH_WRITES, GIT_BRANCH_READS, {"--sort", "--format"})
    if sub == "remote":
        return "write" if first in ("add", "remove", "rm", "rename", "set-url", "set-head", "set-branches",
                                    "prune") else "read"
    if sub == "reflog":
        return "write" if first in ("expire", "delete", "drop", "write") else "read"
    if sub == "replace":
        return _list_or_create(args, {"-d", "--delete", "--edit", "--graft", "--convert-graft-file"},
                               {"-l", "--list"}, {"--format"})
    if sub == "config":
        return _git_config_kind(args)
    if sub == "fetch":
        return _git_fetch_kind(args)
    if sub == "hash-object":
        return "write" if "-w" in args else "read"
    if sub == "symbolic-ref":
        return "write" if len(_positional(args, set())) >= 2 else "read"
    return "unknown"


def _git_config_kind(args: list[str]) -> str:
    values = _positional(args, {"-f", "--file", "--blob", "-t", "--type", "--default", "--comment"})
    first = values[0] if values else ""  # `git config --global get user.name` too
    if first in ("set", "unset", "rename-section", "remove-section", "edit"):
        return "write"  # subcommands since Git 2.46
    if first in ("get", "list"):
        return "read"
    if any(arg in ("--unset", "--unset-all", "--remove-section", "--rename-section", "--edit", "-e", "--add",
                   "--replace-all") for arg in args):
        return "write"
    reads = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "--list",
             "-l", "--show-origin", "--show-scope"}
    if any(arg in reads for arg in args):
        return "read"
    return "write" if len(values) >= 2 else "read"  # `git config <key> <value>` sets


def _git_fetch_kind(args: list[str]) -> str:
    """A fetch reads: it updates remote-tracking refs, which mirror the remote. It writes when a
    refspec names a local destination, as `git fetch origin pull/1/head:pr-1` creates a branch."""
    if "--dry-run" in args:
        return "read"
    if "--tags" in args or "-t" in args or "tag" in _positional(args, GIT_FETCH_VALUES)[1:]:
        return "write"  # local tags under refs/tags, as `git fetch origin tag v1` creates
    for spec in _positional(args, GIT_FETCH_VALUES)[1:]:  # the first names the repository
        destination = spec.split(":", 1)[1] if ":" in spec else ""
        if destination and not destination.startswith("refs/remotes/"):
            return "write"
    return "read"


def _list_or_create(args: list[str], writes: set, reads: set, values: set) -> str:
    """`git tag`, `git branch` or `git replace`: a flag in ``writes`` changes refs, one in ``reads``
    lists or verifies, and otherwise a name creates while options alone list."""
    for arg in args:
        flag = arg.split("=", 1)[0]
        if flag in writes:
            return "write"
        if flag.rstrip("0123456789") in reads:  # -n5 is -n with its value
            return "read"
    return "write" if _positional(args, values) else "read"


def _redirection_words(word: str) -> int:
    """How many words a redirection beginning at ``word`` takes: 2 for an operator before its
    target (`>` or `2>`), 1 for a joined one (`2>&1`, `>file`), 0 when ``word`` is none."""
    if word in ("<<", "<<-", "<<<") or REDIRECTION.fullmatch(word):
        return 2
    return 1 if REDIRECTION.match(word) else 0


def _positional(args: list[str], values: set) -> list[str]:
    """Arguments that are not options, skipping the value of each option in ``values``; after
    `--` every argument is an operand, as in `cd -- -repo`. A redirection is the shell's, not an
    operand: `git clone <url> 2>&1` names no destination and `git tag 2>/dev/null` only lists."""
    found, skip, options = [], False, True
    for arg in args:
        if skip:
            skip = False
        elif _redirection_words(arg):
            skip = _redirection_words(arg) == 2
        elif options and arg == "--":
            options = False
        elif options and arg in values:
            skip = True
        elif not options or not arg.startswith("-"):
            found.append(arg)
    return found


def git_write(tokens: list[str]) -> bool:
    """Whether a tokenised `git ...` command changes a repository or its configuration."""
    return git_kind(tokens) == "write"


def gh_kind(tokens: list[str], segment: str) -> str:
    """write, read or unknown for a tokenised `gh ...` command."""
    if len(tokens) < 2 or "--help" in tokens or "-h" in tokens:
        return "read"
    group, verb = tokens[1], tokens[2] if len(tokens) > 2 else ""
    if group == "api":
        hidden = "graphql" in tokens and "mutation" not in segment and any(
            token == "--input" or token.startswith("--input=") for token in tokens)
        if hidden:
            return "unknown"  # the query is in a file the helper does not read
        return "write" if gh_write(tokens, segment) else "read"
    if group in GH_WRITES and verb in GH_WRITES[group]:
        return "write"
    if verb in GH_READ_VERBS or group in GH_READ_GROUPS or not verb:
        return "read"
    return "unknown"


def gh_write(tokens: list[str], segment: str) -> bool:
    """Whether a tokenised `gh ...` command writes to GitHub."""
    if len(tokens) < 2:
        return False
    group, verb = tokens[1], tokens[2] if len(tokens) > 2 else ""
    if group in GH_WRITES:
        return verb in GH_WRITES[group]
    if group != "api":
        return False
    method = None
    for index, token in enumerate(tokens):  # the last method given wins, as for any repeated option
        if token in ("-X", "--method") and index + 1 < len(tokens):
            method = tokens[index + 1]
        elif token.startswith("--method="):
            method = token.split("=", 1)[1]
        elif token.startswith("-X") and len(token) > 2:
            method = token[2:]
    if method:
        return method.upper() not in ("GET", "HEAD")
    if "graphql" in tokens:
        return "mutation" in segment
    return any(token in ("-f", "-F", "--field", "--raw-field", "--input")
               or token.startswith(("--field=", "--raw-field=", "--input=")) or re.match(r"-[fF].", token)
               for token in tokens)  # fields or an input body make the request a POST


def _resolve(path: str, cwd: str | None) -> str | None:
    """An absolute path, or None when it depends on an unknown directory or a shell variable.

    A Windows path, whose drive or share no POSIX rule recognises, keeps its drive and is written
    with forward slashes, so one spelling reaches `directories` whichever client wrote it.
    """
    path = os.path.expanduser(path)
    if "$" in path or "`" in path:  # an unexpanded variable, in either syntax
        return None
    windows = bool(WINDOWS_PATH.match(path)) or (bool(cwd) and bool(WINDOWS_PATH.match(cwd)))
    if not path.startswith("/") and not WINDOWS_PATH.match(path):
        if not cwd:
            return None
        path = posixpath.join(cwd.replace("\\", "/"), path.replace("\\", "/")) if windows \
            else os.path.join(cwd, path)
    return posixpath.normpath(path.replace("\\", "/")) if windows else os.path.normpath(path)


def _parent_directory(path: str) -> str | None:
    """The directory of an absolute path, or None for a relative one, with either separator."""
    if WINDOWS_PATH.match(path):
        return posixpath.dirname(path.replace("\\", "/"))
    return os.path.dirname(path) if path.startswith("/") else None


def _earlier(ts, than) -> bool:
    """Whether ``ts`` comes before ``than``. Transcripts stamp entries in ISO 8601 UTC, which sorts as text."""
    return bool(ts) and (not than or ts < than)


def _forge_host(url: str | None) -> str | None:
    """The host of a reference's URL, lower-cased and without the scheme's default port, or None when
    the reference has no URL. Two forges number their own pull requests and merge requests, so the host
    tells one `group/project!7` from another and is part of the reference's identity."""
    match = URL_HOST.match(url) if url else None
    if not match:
        return None
    host = match.group(1).lower()
    default = ":443" if url.lower().startswith("https:") else ":80"
    return host[:-len(default)] if host.endswith(default) else host


def _add_ref(refs: dict, repository, kind: str, number: int, ts, url: str | None = None) -> None:
    """Record a reference. A repository value that starts with `$` is an unexpanded shell variable and is
    dropped. A reference given with a URL keeps it, because its record or text is the only authority on the
    host: a GitLab merge request and a pull request on another forge are never rewritten to github.com.
    Without one, a pull request or issue gets a github.com URL only when the repository is `owner/repo`; a
    longer path is a nested GitLab group whose host is unknown, so that reference is left out rather than
    invented, and a merge request or another forge's pull request is not recorded at all.

    The host of that URL is part of the identity, beside the repository, the kind and the number: the same
    number on two forges is two references, and merging them would drop one of the two URLs. A github.com
    pull request or issue is never split by this, because its URL is given or built on that one host."""
    if isinstance(repository, str) and any(part.startswith("$") for part in repository.split("/")):
        repository = None
    url = url or None
    if url is None:
        if kind in ("merge_request", FORGE_PULL_REQUEST):
            return
        if repository and kind != "ref":
            if repository.count("/") != 1:
                return
            url = f"https://github.com/{repository}/{kind}/{number}"
    key = (repository, kind, number, _forge_host(url))
    ref = refs.get(key)
    if ref is None:
        refs[key] = {"repository": repository, "kind": kind, "number": number, "url": url, "first_seen": ts}
    elif _earlier(ts, ref["first_seen"]):
        ref["first_seen"] = ts  # subagent transcripts are read after the main one


def _add_url_ref(refs: dict, url: str, ts) -> bool:
    """Record the reference a link names: a github.com pull request or issue, or a merge request on any
    other host. Returns whether the link was one of those."""
    match = GITHUB_URL.search(url)
    if match:
        _add_ref(refs, match.group(1), match.group(2), int(match.group(3)), ts)
        return True
    match = GITLAB_MR_URL.search(url)
    if match and match.group(1).lower() != "github.com":
        _add_ref(refs, match.group(2), "merge_request", int(match.group(3)), ts, url=match.group(0))
        return True
    return False


def _scan_refs(text: str, refs: dict, ts) -> None:
    for match in GITHUB_URL.finditer(text):
        _add_ref(refs, match.group(1), match.group(2), int(match.group(3)), ts)
    for match in GITLAB_MR_URL.finditer(text):
        if match.group(1).lower() != "github.com":
            _add_ref(refs, match.group(2), "merge_request", int(match.group(3)), ts, url=match.group(0))
    for match in SHORT_REF.finditer(text):
        _add_ref(refs, match.group(1), "ref", int(match.group(2)), ts)


def _notices(text: str, ts, ended: dict) -> None:
    """Every task id of a notification block gets that block's status."""
    for block in NOTICE.findall(text):
        status = STATUS.search(block)
        for task_id in TASK_ID.findall(block):
            ended[task_id] = {"status": status.group(1) if status else "notified", "ts": ts}


def _git_paths(tokens: list[str], current: str | None, ts, sink: dict) -> None:
    """Directories a git command works in or creates: -C, `worktree add`, `clone` and `init`."""
    sub, args, directories = _git_subcommand(tokens)
    for directory in directories:
        path = _resolve(directory, current)
        if path:
            sink["directories"].setdefault(path, ts)
            current = path  # git resolves the remaining relative paths from -C
    target, own = None, _after_redirections(args)
    if sub == "worktree" and own[:1] == ["add"]:
        names = _positional(own[1:], {"-b", "-B", "--reason"})
        target = names[0] if names else None
    elif sub == "clone":
        names = _positional(args, GIT_CLONE_VALUES)
        target = names[1] if len(names) > 1 else _clone_dir(names[0]) if names else None
    elif sub == "init":
        names = _positional(args, GIT_INIT_VALUES)
        target = names[0] if names else None
    path = _resolve(target, current) if target else None
    if path:
        sink["directories"].setdefault(path, ts)


def _clone_dir(source: str) -> str | None:
    """The directory `git clone <source>` creates without a destination: the source's last name."""
    name = re.split(r"[/:]", re.sub(r"/\.git$", "", source.rstrip("/")))[-1]
    return re.sub(r"\.(?:git|bundle)$", "", name) or None


def _shell(command: str, cwd: str | None, ts, sink: dict, actor: str, shell: str = "bash") -> None:
    """Record writes, directories, references and scratchpad paths of one shell command.

    ``shell`` selects the syntax: "bash" for the Bash tool, "powershell" for the Windows tool,
    whose statements, quoting and file-writing cmdlets differ. The classification is the same.
    """
    powershell = shell == "powershell"
    current, saved, defined = cwd, [], set()  # names whose body the segmenter did not read as statements
    pending = (_powershell_segments(command) if powershell else _segments(command))[::-1]
    while pending:
        segment = pending.pop()
        if segment is SCOPE_IN:
            saved.append(current)
            continue
        if segment is SCOPE_OUT:
            current = saved.pop() if saved else current
            continue
        if isinstance(segment, tuple) and segment[0] is CHDIR:
            current = segment[1]
            continue
        if isinstance(segment, tuple) and segment[0] is DEFINE:
            defined.add(segment[1])
            continue
        if isinstance(segment, tuple) and segment[0] is MENTION:
            # Defined, not run: its references are the thread's subject, its commands are not its
            # actions. So the reference scans run and the classification does not.
            text = segment[1]
            _scan_refs(text, sink["refs"], ts)
            mentioned = _powershell_tokens(text) if powershell else _command_tokens(text, [])
            # The program name is folded exactly as the dispatch above folds it, and for the same
            # reason: PowerShell resolves `GH` to the same executable. Subcommands stay as written,
            # because `gh` parses its own case sensitively.
            program = mentioned[0].lower() if mentioned and powershell else (mentioned[:1] or [""])[0]
            if program == "gh":
                _gh_ref(mentioned, ts, sink)
            continue
        _scan_refs(segment, sink["refs"], ts)
        dirs: list[str] = []
        tokens = _powershell_tokens(segment) if powershell else _command_tokens(segment, dirs)
        run_dir = current
        for directory in dirs:  # `env -C DIR git ...` runs git in DIR
            run_dir = _resolve(directory, run_dir)
            if run_dir:
                sink["directories"].setdefault(run_dir, ts)
        if powershell:
            targets, unresolved = _powershell_writes(segment, defined)
        else:
            targets, unresolved = _written_files(segment, tokens), False
        kept = []
        for path in dict.fromkeys(_resolve(target, run_dir) or target for target in targets):
            if not SCRATCHPAD_PATH.search(path):
                kept.append(path)
            else:
                # A session-local write belongs to `scratchpad_paths` rather than `shell_writes`, and
                # it is recorded here from the parsed target: the token scan below reads the command
                # as blanks-separated words, so a quoted path with a space reaches it cut at that
                # space. Dropping the target would lose the write with no trace of it anywhere.
                sink["scratch"].setdefault(path, ts)
        written = kept
        for path in written:
            parent = _parent_directory(path)
            if parent:
                sink["directories"].setdefault(parent, ts)
        shown = _first_line(KEYWORD_PREFIX.sub("", segment))
        if written:
            sink["shell_writes"].append({"ts": ts, "command": shown, "by": actor, "files": written})
        if not tokens and not unresolved:
            continue
        # A destination the write scan could not resolve leaves the statement listed whatever its
        # program is: what the call wrote is not established, so it is neither a write nor a pass.
        unclassified = unresolved
        program = (tokens[0].lower() if powershell else tokens[0]) if tokens else ""  # PowerShell folds case
        chdir = program in PS_CHDIR if powershell else program == "cd"
        source, script = _shell_input(tokens) if not powershell and program in SHELLS else (None, None)
        if source == "script" and script:
            # `bash -c '<script>'` runs them in a child shell, in the directory of a wrapper such as env -C
            pending.extend(_scoped([(CHDIR, run_dir), *_segments(script)])[::-1])
        elif not powershell and program == "eval" and len(tokens) > 1:
            pending.extend(_segments(" ".join(tokens[1:]))[::-1])
        elif not powershell and program == "trap":
            args = tokens[1:]
            if args[:1] == ["--"]:
                args = args[1:]
            elif args and args[0].startswith("-"):
                args = []  # -p prints, -l lists and - resets: no handler
            if len(args) > 1:
                pending.extend(_segments(args[0])[::-1])  # the command run on exit or a signal
        elif chdir:
            names = _positional(tokens[1:], set())
            target = names[0] if names else "-" if "-" in tokens[1:] else "~"  # `cd` alone goes home
            current = None if target == "-" else _resolve(target, current)  # `cd -`: an earlier directory
            if current:
                sink["directories"].setdefault(current, ts)
        elif program in defined:
            # A body defined in this command, whose statements the segmenter did not read: what
            # the call ran is not established here, so it is listed instead of passing silently.
            unclassified = True
        elif program in ("git", "gh"):
            if program == "git":
                _git_paths(tokens, run_dir, ts, sink)
                kind = git_kind(tokens)
            else:
                kind = gh_kind(tokens, segment)
                _gh_ref(tokens, ts, sink)
            if powershell and ("&&" in tokens or "||" in tokens):
                # Windows PowerShell 5.1 has no such operator, so the line as written runs nothing
                # and its own syntax cannot say which commands were meant: it is listed, not read.
                kind = "unknown"
            if kind == "write":
                sink["git_mutations"].append({"ts": ts, "command": shown, "by": actor})
            unclassified = unclassified or kind == "unknown"
        if unclassified:
            sink["unclassified_commands"].append({"ts": ts, "command": shown, "by": actor})
    for token in TOKEN_SPLIT.split(command):  # heredoc bodies too: a script there may write the file
        path = token.rstrip(".,:")
        if SCRATCHPAD_PATH.search(path) and (path.startswith("/") or WINDOWS_PATH.match(path)):
            # Inferred, not parsed: this scan reads blanks-separated words, so it keeps its own
            # bucket and `_scratchpad_paths` drops a fragment of a parsed target from it alone.
            sink["scratch_tokens"].setdefault(_resolve(path, None) or path, ts)


def _scratchpad_paths(parsed: dict, inferred: dict) -> list[str]:
    """The session-local paths this thread touched: every parsed target, and the inferred ones
    that are not fragments of a parsed target.

    Two sources fill this field. A write's target is parsed from the command, and a path merely
    mentioned anywhere in it is picked up by a scan over blanks-separated words. That scan cuts a
    quoted path at its space, so `'.../my notes.md'` reaches it as `.../my`, and a cut is a path
    no write created: the very thing this inventory must not report.

    So an inferred path is dropped when a parsed target continues it after a single space, which
    is the shape only a blanks split produces, and a parsed target is never dropped. Judging the
    two together would lose a real write: `echo x > '<s>/notes'` and `echo y > '<s>/notes old.md'`
    are both parsed targets, and the first is a space-prefixed sibling of the second.
    """
    targets = sorted(parsed)
    fragments = [path for path in sorted(inferred)
                 if path not in parsed
                 and not any(target.startswith(path + " ") for target in targets)]
    return sorted({*targets, *fragments})


def _written_files(segment: str, tokens: list[str]) -> list[str]:
    """Files a simple command writes through the shell: the targets of its unquoted output
    redirections, such as `> f`, `2>> log` or `&> out`, and the files `tee` writes. `>&2` and
    `>(cmd)` write no file, and other programs' writes are not read."""
    files, index, quote = [], 0, None
    if tokens[:1] == ["[["]:
        return files  # `[[ a > b ]]` compares
    while index < len(segment):
        char = segment[index]
        if quote:
            if char == "\\" and quote != "'":
                index += 1
            elif char == quote[-1]:
                quote = None
        elif char == "\\":
            index += 1
        elif char in "'\"":
            quote = "$'" if char == "'" and segment[index - 1:index] == "$" else char
        elif char == ">":
            index += 1 + segment.startswith((">", "|"), index + 1)
            if segment.startswith("&", index) and re.match(r"&(?:[0-9]+|-)", segment[index:]):
                continue  # >&2 duplicates a descriptor, >&- closes it
            index += segment.startswith("&", index)
            target, index = _word(segment, index)
            if target and not target.startswith("/dev/"):
                files.append(target)
            continue
        index += 1
    if tokens[:1] == ["tee"]:
        files += [path for path in _positional(tokens[1:], set()) if not path.startswith("/dev/")]
    return files


def _word(text: str, index: int) -> tuple[str, int]:
    """The shell word after the blanks at ``index``, without its quotes, and the index after it.
    An operator such as `(` in `>(cmd)` ends it at once."""
    while index < len(text) and text[index] in " \t":
        index += 1
    literal_tilde = text.startswith(("'~", '"~', "\\~"), index)  # not the home directory
    word, quote = (["./"] if literal_tilde else []), None
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"' and index + 1 < len(text):
                index += 1
                word.append(text[index])
            else:
                word.append(char)
        elif char in "'\"":
            quote = char
        elif char == "\\" and index + 1 < len(text):
            index += 1
            word.append(text[index])
        elif text.startswith("(…)", index) and word[-1:] == ["$"]:
            word.append("(…)")  # the placeholder of a substitution stays in the word
            index += 2
        elif char in " \t\n;|&<>()":
            break
        else:
            word.append(char)
        index += 1
    return "".join(word), index


def _powershell_segments(command: str, depth: int = 0) -> list[str]:
    """Statements of a PowerShell command line, split at `;`, a newline, a pipe and block braces.

    Windows PowerShell 5.1 has neither `&&` nor `||`, so neither of them splits a statement. A
    here-string body is not a command, except for the `$(…)` subexpressions of a `@"…"@` one, which
    the shell runs as it runs those of a `"…"` string, and `(…)`, `$(…)` and `@(…)` hold
    statements of their own, which run in a scope of their own. Nesting past MAX_DEPTH is not read.

    The braces that only define a body perform none of it, so its statements are not returned;
    `_ps_defined` tells the two kinds of brace apart and names the body, and nothing closing such
    a brace leaves its statements in place rather than dropping them without a trace.
    """
    return _powershell_parse(command, 0, depth)[0] if depth < MAX_DEPTH else []


def _powershell_parse(command: str, index: int, depth: int, nested: bool = False) -> tuple[list[str], int]:
    """Statements from ``index`` to the end, or with ``nested`` to the `)` that closes the group,
    and the index after them."""
    segments, current, quote, length = [], [], None, len(command)
    braces, defining, mark = 0, None, 0  # brace nesting, the level a defined body opened at, its first segment

    def flush() -> None:
        statement = "".join(current).strip()
        if statement:
            segments.append(statement)
        current.clear()

    def group(paren: int, placeholder: str) -> int:
        """The statements of `(…)`, `$(…)` or `@(…)`, whose `(` is at ``paren``."""
        current.append(placeholder)
        if depth + 1 >= MAX_DEPTH:  # nesting past the limit is not read
            return _skip_group(command, paren) or length
        inner, end = _powershell_parse(command, paren + 1, depth + 1, True)
        segments.extend(_scoped(inner))
        return end

    while index < length:
        if quote == "'":  # a literal string, in which '' is one quote
            end = command.find("'", index)
            if end < 0:
                current.append(command[index:])
                break
            double = command.startswith("''", end)
            current.append(command[index:end + (2 if double else 1)])
            index, quote = end + (2 if double else 1), quote if double else None
            continue
        if quote == '"':
            match = PS_DOUBLE_END.search(command, index)
            if not match:
                current.append(command[index:])
                break
            current.append(command[index:match.start()])
            index, found = match.start(), match.group()
            if found == "`":  # the escape character, which also escapes a quote
                current.append(command[index:index + 2])
                index += 2
            elif found == "$(":  # a subexpression inside "..." runs
                index = group(index + 1, "$(…)")
            else:
                current.append('"')
                quote, index = None, index + 1
            continue
        match = PS_SPECIAL.search(command, index)
        if not match:
            current.append(command[index:])
            break
        current.append(command[index:match.start()])
        index, char = match.start(), match.group()
        word_start = not "".join(current[-1:])[-1:].strip()
        if char == "`":
            if command.startswith(("\n", "\r\n"), index + 1):
                index += 3 if command.startswith("\r", index + 1) else 2  # a line continuation
            else:
                current.append(command[index:index + 2])
                index += 2
        elif char in "'\"":
            quote = char
            current.append(char)
            index += 1
        elif char == "#" and word_start:  # a comment runs to the end of the line
            end = command.find("\n", index)
            index = length if end < 0 else end
        elif char == "<" and command.startswith("<#", index):
            end = command.find("#>", index + 2)
            index = length if end < 0 else end + 2  # a block comment
        elif char in "#<":
            current.append(char)  # inside a word, as in a#b, and a `<` that redirects nothing in 5.1
            index += 1
        elif char == "@" and (here := PS_HERE_STRING.match(command, index)):
            current.append(f"@{here.group(1)}…{here.group(1)}@")  # the body's own text is data
            body, index = here.end(), _powershell_here_string(command, here.end(), here.group(1))
            while here.group(1) == '"' and (runs := PS_BODY_RUNS.search(command, body, index)):
                # A `$(…)` in a `@"…"@` body runs, as one in a `"…"` string does, so the commands
                # there are read instead of being dropped as text. A backtick escapes it, and a
                # `@'…'@` body is literal throughout, which leaves this loop unentered.
                if runs.group() == "`":
                    body = runs.end() + 1
                    continue
                body = group(runs.start() + 1, "$(…)")
                if body > index:
                    break  # nothing closes the subexpression inside the body
        elif char in "$@" and command.startswith(("$(", "@("), index):
            index = group(index + 1, char + "(…)")
        elif char == "$" and command.startswith("${", index):
            end = command.find("}", index + 2)
            current.append("${…}")  # a braced variable name, not a block
            index = length if end < 0 else end + 1
        elif char in "$@":
            current.append(char)
            index += 1
        elif char == "(":
            index = group(index, "(…)")
        elif char == ")":
            flush()
            index += 1
            if nested:
                return segments, index
        elif char == "{":
            head = "".join(current).strip()
            flush()  # the statements of a block, a hash table or a script block stand on their own
            braces += 1
            if not head and defining is None and segments and isinstance(segments[-1], str):
                # A newline between a definition's header and its brace is PowerShell formatting,
                # and the flush there left the header in the previous segment. It is taken back as
                # the header, because `function Publish` and `$block =` cannot stand as statements
                # of their own: reading an empty header instead made the body of a function nobody
                # called a run of statements. `_ps_defined` returns None for anything else, so an
                # `if (…)` or `foreach (…)` written that way keeps the statements that do run.
                head = segments[-1]
            names = _ps_defined(head) if defining is None else None
            if names is not None:
                # Only defined here, so nothing in the body runs where it stands: its statements
                # are taken back at the closing brace. The name stays, so that a later call of it
                # is reported rather than passed over.
                defining = braces
                if braces == 1:
                    # Only a definition at the command's own level shadows anything a later
                    # statement names: `& { function Set-Content { } }` defines it in the child
                    # scope the block runs in, and the call after the block still reaches the
                    # cmdlet. Its statements are taken back either way, which is about what ran
                    # and not about what the name means afterwards.
                    segments.extend((DEFINE, name) for name in names)
                mark = len(segments)
            index += 1
        elif char == "}":
            flush()
            if defining == braces:
                # A definition performs none of them, so they stop being statements. They are kept
                # as mentions, because a forge reference says what the thread was about rather than
                # what succeeded: the same reason an unsupported chain keeps its reference while its
                # verdict is withheld. Nothing else is read from them.
                taken = [item for item in segments[mark:] if isinstance(item, str)]
                del segments[mark:]
                segments.extend((MENTION, text) for text in taken)
                defining = None
            braces = max(braces - 1, 0)
            index += 1
        elif char == "|" and command.startswith("||", index):
            current.append("||")  # an empty pipe element, which 5.1 runs no more than it runs `&&`
            index += 2
        else:  # ; a newline and a pipe end a statement
            flush()
            index += 1
    flush()
    return segments, index


def _ps_defined(head: str) -> list[str] | None:
    """The lower-cased names a brace block after ``head`` defines, or None when the block runs
    where it stands.

    `function f { … }`, `filter f { … }` and `workflow f { … }` define a body, and an assignment
    such as `$b = { … }` stores one for a later call: in neither case does a command in it run at
    the definition, so counting its statements names a mutation nobody performed. The braces of
    `if`, `foreach`, `while`, `try` and `switch`, of an invoked block and of a hash table literal
    are not definitions, so this returns None for them and their statements stand.

    A name is returned so that a later call of it can be listed rather than pass silently: a
    scope qualifier is kept and dropped as well, since `global:f` is called either way. The empty
    list is a definition whose name this reading cannot take, which still performs nothing.
    """
    define = PS_DEFINITION.match(head)
    if define:
        name = define.group(1).lower()
        return [name, name.rsplit(":", 1)[-1]] if ":" in name else [name]
    assigned = PS_ASSIGNED.match(head)
    if not assigned:
        return None
    words = _ps_words(assigned.group(1))
    return [words[0].lower()] if words else []


def _powershell_here_string(command: str, index: int, quote: str) -> int:
    """The index after the `'@` or `"@` that closes a here-string, which must start a line."""
    delimiter = quote + "@"
    while index < len(command):
        end = command.find("\n", index)
        end = len(command) if end < 0 else end
        if command[index:end].startswith(delimiter):
            return index + len(delimiter)
        index = end + 1
    return len(command)


def _ps_words(text: str, commas: bool = False) -> list[str]:
    """Words of one PowerShell statement, without their quotes. A backslash is a path separator,
    not an escape; the escape character is a backtick, and `>` and `>>` are words of their own.

    With ``commas``, an unquoted comma is a word of its own as well, which is what separates the
    elements of an array: a comma inside a quoted word is part of that word, as a file name's is."""
    words, word, quote, index, started = [], [], None, 0, False

    def end_word() -> None:
        nonlocal started
        if started:
            words.append("".join(word))
            word.clear()
        started = False

    while index < len(text):
        char = text[index]
        if quote:
            if char == quote == "'" and text.startswith("''", index):
                word.append("'")
                index += 1
            elif char == quote:
                quote = None
            elif quote == '"' and char == "`" and index + 1 < len(text):
                index += 1
                word.append(text[index])
            else:
                word.append(char)
        elif char in "'\"":
            quote, started = char, True
        elif char == "`" and index + 1 < len(text):
            index += 1
            word.append(text[index])
            started = True
        elif char in " \t\r\n":
            end_word()
        elif char == ">":
            end_word()
            operator = ">>" if text.startswith(">>", index) else ">"
            words.append(operator)
            index += len(operator)
            continue
        elif commas and char == ",":
            end_word()
            words.append(",")
        else:
            word.append(char)
            started = True
        index += 1
    end_word()
    return words


def _ps_word(text: str, index: int) -> tuple[str, int]:
    """The PowerShell word after the blanks at ``index``, without its quotes, and the index after
    it. An operator or a closing brace ends it."""
    while index < len(text) and text[index] in " \t":
        index += 1
    start, quote = index, None
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                quote = None
            elif quote == '"' and char == "`":
                index += 1
        elif char in "'\"":
            quote = char
        elif char == "`":
            index += 1
        elif char in " \t\r\n;|>)}":
            break
        index += 1
    words = _ps_words(text[start:index])
    return (words[0] if words else ""), index


def _powershell_tokens(segment: str, commas: bool = False) -> list[str]:
    """Tokens of one PowerShell statement from its command on, which is reduced to its name.

    An output capture, the call operator and a leading keyword come off the front, so
    `$sha = & 'C:\\Program Files\\Git\\bin\\git.exe' rev-parse HEAD` is still a git command.
    """
    tokens = _ps_words(PS_ASSIGNMENT.sub("", segment.strip()), commas)
    while tokens and (tokens[0] in PS_CALL or tokens[0].lower() in PS_KEYWORDS):
        tokens = tokens[1:]
    if tokens:
        tokens[0] = PS_EXECUTABLE.sub("", re.split(r"[\\/]", tokens[0])[-1])
    return tokens


def _powershell_writes(segment: str, defined: Collection[str] = ()) -> tuple[list[str], bool]:
    """Files one PowerShell statement writes, and whether a call in it names a destination this
    reading cannot resolve into the files it wrote.

    The files are the targets of its unquoted `>` and `>>` redirections and the paths of a
    `Set-Content`, `Add-Content` or `Out-File` call. `2>&1` only redirects one stream into
    another, and `$null` is the bit bucket rather than a file. Any other variable keeps its
    unexpanded literal, as a Bash redirection does, so the write is not lost.

    A name in ``defined`` is not the cmdlet it is spelled like: the command defined a function of
    that name, so the call runs a body whose statements this reading never saw and creates nothing
    of its own. No file is named for it, and `_shell` lists the call as unclassified. A
    redirection writes whatever the command is, so the first loop does not consult ``defined``.

    The statement is tokenised here rather than taken from the caller, because a cmdlet's path
    argument may be an array and only words that keep an unquoted comma can be split into one."""
    files, unresolved, index, quote = [], False, 0, None
    while index < len(segment):
        char = segment[index]
        if quote:
            if char == quote:
                quote = None
            elif quote == '"' and char == "`":
                index += 1
        elif char in "'\"":
            quote = char
        elif char == "`":
            index += 1
        elif char == ">":
            index += 1 + segment.startswith(">", index + 1)
            if segment.startswith("&", index):
                index += 1
                continue  # 2>&1 and *>&1 duplicate a stream
            target, index = _ps_word(segment, index)
            if target and target.lower() not in PS_NULL:
                files.append(target)
            continue
        index += 1
    # the cmdlet calls are read from words that keep an unquoted comma, which separates the
    # elements of an array: `Set-Content -Path a.txt,b.txt` writes both of the files it names
    for command in _ps_statements(_powershell_tokens(segment, commas=True)):
        name = command[0].lower() if command[:1] else ""
        # A review asked for `Module\Set-Content` to escape the shadowing, since a qualified call
        # reaches the cmdlet whatever a function of the bare name does. It cannot be done here:
        # `_powershell_tokens` has already dropped the qualifier, so this reading cannot tell the
        # two spellings apart, and crediting a write on the guess would report a file that may
        # never have been written. Such a call is listed in `unclassified_commands` instead, which
        # is the answer for a statement this reader cannot settle.
        if name in PS_WRITE_CMDLETS and name not in defined:
            targets = _ps_targets(command[1:], name in PS_SCALAR_PATH)
            if targets is None:
                unresolved = True
                continue
            for target in targets:
                if target and target.lower() not in PS_NULL:
                    files.append(target)
    return files, unresolved


def _ps_statements(tokens: list[str]) -> list[list[str]]:
    """The commands of one tokenised PowerShell statement, split at `&&` and `||`.

    Windows PowerShell 5.1 has neither operator, so the segmenter keeps such a line as a single
    statement; PowerShell 7 runs both. Which dialect the host's tool runs is not established, so
    every command of a chain is read for the file it writes: under 5.1 the line runs nothing and
    the extra target is a path the thread named, and under 7 it is a write that would be lost.
    The git classification of a chain stays `unknown`, which `_shell` decides.
    """
    commands, current = [], []
    for token in tokens:
        if token in PS_CHAIN:
            commands.append(current)
            current = []
        else:
            current.append(token)
    commands.append(current)
    for index, command in enumerate(commands):
        while command and (command[0] in PS_CALL or command[0].lower() in PS_KEYWORDS):
            command = command[1:]
        commands[index] = command
    return commands


def _ps_array(args: list[str], index: int) -> tuple[list[str], int]:
    """The elements of the array that starts at ``index``, and the index after it. `_ps_words` keeps
    an unquoted comma as a word of its own, so `a.txt,b.txt` is two elements while a comma inside a
    quoted name stays part of that one name. A comma may have blanks around it."""
    values = []
    while index < len(args):
        if args[index] == ",":
            index += 1
            continue
        values.append(args[index])
        index += 1
        if not (index < len(args) and args[index] == ","):
            break
    return values, index


def _ps_targets(args: list[str], scalar: bool = False) -> list[str] | None:
    """The files a `Set-Content`, `Add-Content` or `Out-File` call writes: the value of `-Path`,
    `-LiteralPath` or `-FilePath`, or else its first positional argument. None when the call
    names more destinations than its parameter declares, which is no list of files at all.

    A `string[]` destination names one file per element, and every one of them is written. With
    ``scalar`` the destination is a single `string`, which `PS_SCALAR_PATH` holds the cmdlets of,
    and an array given to one is not a reading this helper can take: the elements can arrive
    joined by `$OFS` into a single name, and cmdlet parameter binding can refuse a collection
    where a scalar `string` is declared, which fails the command and writes nothing. Reporting
    either the joined name or one file per element names a write nobody performed, so the call is
    unresolved and `_shell` lists it instead.
    """
    positional, index = [], 0
    while index < len(args):
        name = args[index].lower()
        if name in PS_PATH_PARAMETERS:
            return _ps_destination(_ps_array(args, index + 1)[0], scalar)
        if name.startswith("-"):
            index += 1
            if name in PS_VALUE_PARAMETERS:
                _, index = _ps_array(args, index)  # the value is this parameter's, not a path
        elif positional:
            index += 1
        else:
            positional, index = _ps_array(args, index)
    return _ps_destination(positional, scalar)


def _ps_destination(values: list[str], scalar: bool) -> list[str] | None:
    """The files an array of destination elements writes: all of them, or None for a parameter
    that declares one `string` and was given more than one element."""
    return None if scalar and len(values) > 1 else values


def _gh_ref(tokens: list[str], ts, sink: dict) -> None:
    """The pull request or issue that a `gh pr|issue <verb>` command or a `gh api` endpoint names."""
    if len(tokens) > 2 and tokens[1] == "api":
        endpoints = _positional(tokens[2:], GH_API_VALUES)
        match = GH_API_REF.search(endpoints[0]) if endpoints else None
        if match:
            owner, repo, kind, number = match.groups()
            repository = None if "{" in owner + repo else f"{owner}/{repo}"  # {owner}/{repo} is the current one
            _add_ref(sink["refs"], repository, "pull" if kind == "pulls" else "issues", int(number), ts)
        return
    if len(tokens) < 4 or tokens[1] not in ("pr", "issue"):
        return
    values = GH_VALUE_FLAGS - GH_SWITCHES.get((tokens[1], tokens[2]), set())
    repo, positional, skip = None, None, False
    for index, token in enumerate(tokens[3:], start=3):
        if skip:
            skip = False
            continue
        if token.startswith("--repo="):
            repo = token.split("=", 1)[1]
        elif token.startswith("-R") and len(token) > 2:
            repo = token[2:]  # -Rowner/repo
        elif token in ("-R", "--repo"):
            repo = tokens[index + 1] if index + 1 < len(tokens) else None
            skip = True
        elif token in values:
            skip = True
        elif token.startswith("-"):
            continue  # a boolean flag, or a value given with `=`
        elif positional is None:
            positional = token
    if positional and re.fullmatch(r"#?[0-9]+", positional):
        _add_ref(sink["refs"], repo, "pull" if tokens[1] == "pr" else "issues", int(positional.lstrip("#")), ts)


def load_entries(paths: list[Path]) -> tuple[list, int]:
    """Entries of all transcript parts in file order, and the count of lines that are not JSON.
    A JSON value that is not an object stays in, for `scan` to count as skipped."""
    entries, bad = [], 0
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                entries.append(entry)
    return entries, bad


def _file(sink: dict, path: str, ts, actor: str) -> None:
    """Every writer of a path, with the time of its first write there. The file's directory
    joins the directories, so a repository edited outside the working directory is found; a
    Windows path has one too, which is why the directory comes from `_parent_directory`."""
    parent = _parent_directory(path)
    if parent:
        sink["directories"].setdefault(parent, ts)
    writers = sink["files"].setdefault(path, {})
    if actor not in writers or _earlier(ts, writers[actor]):
        writers[actor] = ts


def _writers(path: str, writers: dict) -> dict:
    """A written file with its first write's time and its writers in the order they started writing."""
    order = sorted(writers, key=lambda actor: writers[actor] or "")
    return {"path": path, "ts": writers[order[0]], "by": order}


def _in_time_order(items: list[dict]) -> list[dict]:
    """Items of the main and subagent transcripts in one chronological list; ties keep their order."""
    return sorted(items, key=lambda item: item.get("ts") or "")


def _new_sink() -> dict:
    return {"files": {}, "memory": {}, "git_mutations": [], "external": [], "scheduled": [], "unclassified": Counter(),
            "logging": 0, "client_local": Counter(), "scratch": {}, "scratch_tokens": {}, "directories": {}, "refs": {}, "started": [], "ended": {}, "tools": {},
            "corrections": [], "prompts": [], "user_commands": [],
            "activity": [],  # the times of the transcript's entries, which bound the memory scan
            "unclassified_commands": [], "skipped": 0, "shell_writes": [],
            "refused": set(),  # ids of the tool calls whose result is a refusal or an error
            # the model responses, each counted once with its model and tokens
            "responses": transcript_usage.Responses(),
            "sessions": [], "bridges": [], "titles": [], "first": None, "last": None}


def scan(entries: list[dict], sink: dict | None = None, actor: str = "main") -> dict:
    """Accumulate one transcript's signals into ``sink`` without touching the file system.

    An entry of a shape this helper does not expect is counted in ``skipped`` instead of
    stopping the inventory: the transcript format belongs to the client and can change.
    """
    sink = sink if sink is not None else _new_sink()
    # A call's result sits in its own transcript, so refusals are matched only within these entries.
    sink["refused"] = _refused_calls(entries)
    for entry in entries:
        try:
            _entry(entry, sink, actor)
        except (AttributeError, KeyError, TypeError, ValueError):
            sink["skipped"] += 1
    return sink


def _refused(block: dict) -> bool:
    """Whether a tool result says its call did not run or failed: it is flagged as an error, or its
    text opens with the client's error tag or a PreToolUse hook's refusal. Only the opening counts,
    because the result of a successful edit quotes the lines it changed."""
    if block.get("is_error") is True:
        return True
    text = _text(block.get("content")).lstrip()
    return text.startswith(TOOL_ERROR) or HOOK_REFUSAL.match(text) is not None


def _refused_calls(entries: list) -> set[str]:
    """The ids of the tool calls whose result is a refusal or an error. They are read before the
    calls, because a call's result can come first when transcript parts are given out of order."""
    refused = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "user":
            continue
        for block in _content(entry):
            if (isinstance(block, dict) and block.get("type") == "tool_result"
                    and isinstance(block.get("tool_use_id"), str) and _refused(block)):
                refused.add(block["tool_use_id"])
    return refused


def _entry(entry: dict, sink: dict, actor: str) -> None:
    kind, ts, cwd = entry.get("type"), entry.get("timestamp"), entry.get("cwd")
    ts = ts if isinstance(ts, str) else None  # times are compared and sorted as text
    cwd = cwd if isinstance(cwd, str) else None
    if ts:
        sink["activity"].append(ts)  # when the session was working, which bounds the memory scan
    if ts and actor == "main":  # transcript parts may be given in any order
        sink["first"] = ts if _earlier(ts, sink["first"]) else sink["first"]
        sink["last"] = ts if not sink["last"] or ts > sink["last"] else sink["last"]
    if actor == "main" and entry.get("sessionId") and entry["sessionId"] not in sink["sessions"]:
        sink["sessions"].append(entry["sessionId"])
    if cwd:
        sink["directories"].setdefault(_resolve(cwd, None) or cwd, ts)  # one spelling for a Windows drive
    if kind == "bridge-session" and entry.get("bridgeSessionId") and entry["bridgeSessionId"] not in sink["bridges"]:
        sink["bridges"].append(entry["bridgeSessionId"])
    elif kind == "ai-title" and entry.get("aiTitle"):
        sink["titles"].append(_short(entry["aiTitle"], 200))
    elif kind == "pr-link" and entry.get("prNumber"):
        number, repository = _whole_number(entry["prNumber"]), entry.get("prRepository")
        if number is None:
            sink["skipped"] += 1  # not a PR number, such as true or 1.9
        else:
            url = entry.get("prUrl")
            url = url if isinstance(url, str) and HTTP_URL.match(url) else None
            if url is None:
                # no usable link: a plain owner/repo is taken as github.com, a nested path is left out
                _add_ref(sink["refs"], repository if isinstance(repository, str) else None, "pull", number, ts)
            elif not _add_url_ref(sink["refs"], url, ts):
                # neither github.com nor a merge request: the record's own link names the host
                _add_ref(sink["refs"], repository if isinstance(repository, str) else None,
                         FORGE_PULL_REQUEST, number, ts, url=url)
    elif kind == "file-history-delta" and entry.get("trackingPath"):
        parent = (entry.get("backup") or {}).get("realParentDir")
        path = entry["trackingPath"]
        if parent and not path.startswith("/") and not WINDOWS_PATH.match(path):
            flavour = ntpath if WINDOWS_PATH.match(parent) else posixpath
            path = flavour.join(parent, flavour.basename(path))
        _file(sink, _resolve(path, cwd) or path, ts, actor)  # the spelling the edit call has

    top = entry.get("content")
    if isinstance(top, str) and "<task-id>" in top:
        _notices(top, ts, sink["ended"])
    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    if kind == "user":
        _user(entry, message, ts, cwd, sink, actor)
    elif kind == "assistant":
        _assistant(entry, message, ts, cwd, sink, actor)
    elif kind == "attachment":
        _queued(entry, ts, sink, actor)


def _queued(entry: dict, ts, sink: dict, actor: str) -> None:
    """A message sent while a turn runs is an attachment, not a user entry.

    A human one is a prompt, marked `queued`; a task notification stays out of the prompts.

    Only a record whose `origin` names a human sender is counted: the application queues its own
    events, such as a CI monitor's, with `commandMode` `prompt` as well, so the mode says nothing
    about the sender."""
    attachment = entry.get("attachment")
    if actor != "main" or not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return
    origin = attachment.get("origin")
    if (origin.get("kind") if isinstance(origin, dict) else None) != "human":
        return
    text = _prompt_text(attachment.get("prompt"))
    reminders = LEADING_REMINDERS.match(text)  # the app puts its blocks before the text the user typed
    prompt = text[reminders.end():].strip() if reminders else text.strip()
    if prompt and not CLIENT_TAG.match(prompt):
        sink["prompts"].append({"ts": ts, "queued": True})
        _scan_refs(prompt, sink["refs"], ts)


def _assistant(entry: dict, message: dict, ts, cwd, sink: dict, actor: str) -> None:
    key = transcript_usage.response_key(entry, message)
    if key is None:
        sink["skipped"] += 1  # its model and tokens cannot be counted once; its content is still read
    else:
        sink["responses"].add(key, message.get("model"), message.get("usage"))
    for block in _content(entry):
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text") or ""
            for match in CORRECTION.finditer(text):
                start = max(0, match.start() - 160)
                sink["corrections"].append({"ts": ts, "by": actor, "snippet": _short(text[start:match.end() + 200])})
        elif block.get("type") == "tool_use":
            _tool_use(block, ts, cwd, sink, actor)


def _prompt_text(content) -> str:
    """A prompt's text, with a marker for each image or other non-text block."""
    if not isinstance(content, list):
        return _text(content)
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif isinstance(block, dict) and block.get("type") != "tool_result":
            parts.append(f"[{block.get('type') or 'attachment'}]")
    return " ".join(part for part in parts if part)


def _user(entry: dict, message: dict, ts, cwd, sink: dict, actor: str) -> None:
    content = message.get("content")
    text = _text(content)
    origin = entry.get("origin")
    origin_kind = origin.get("kind") if isinstance(origin, dict) else None
    # A notification ends tasks; the same text pasted into a prompt does not.
    if origin_kind == "task-notification" or (origin_kind is None and text.lstrip().startswith("<task-notification>")):
        _notices(text, ts, sink["ended"])
    results = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_result"] \
        if isinstance(content, list) else []
    # The client's own field belongs to the entry, not to a result, so it names a task only for a single one.
    detail = entry.get("toolUseResult") if len(results) == 1 else None
    named = detail.get("backgroundTaskId") if isinstance(detail, dict) else None
    for block in results:
        result = _text(block.get("content"))
        _scan_refs(result, sink["refs"], ts)
        tool = sink["tools"].get(block.get("tool_use_id"), {})
        if tool.get("tool") == "TaskStop":
            for task_id in STOPPED.findall(result):
                sink["ended"][task_id] = {"status": "stopped", "ts": ts}
        started = STARTED.get(tool.get("tool"))
        match = started.match(result) if started else None
        task_id = match.group(1) if match else None
        if tool.get("tool") in SHELL_TOOLS and isinstance(named, str) and named:
            # A command that printed before its timeout has that output in front of the message, and the
            # output may hold the message's words itself. So the field goes first, and the output is never searched.
            task_id = named
        if task_id:
            sink["started"].append({**tool, "id": task_id, "by": actor})
    if actor != "main" or entry.get("isMeta") or entry.get("isCompactSummary"):
        return
    stripped = text.strip()
    if stripped.startswith("<bash-input>"):
        command = re.sub(r"</?bash-input>", "", stripped)
        sink["user_commands"].append({"ts": ts, "command": _first_line(command)})
        _shell(command, cwd, ts, sink, "user")
        return
    if origin_kind:
        is_prompt = origin_kind == "human"
    else:  # transcripts without `origin`: a string, or blocks with an image or a document, not a harness tag
        attached = isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") not in ("text", "tool_result") for block in content)
        is_prompt = (isinstance(content, str) or attached) and not CLIENT_TAG.match(stripped)
    prompt = _prompt_text(content).strip()
    if not origin_kind and isinstance(content, str) and LEADING_REMINDERS.match(content):
        # a session another session started: the task follows the app's system-reminder blocks
        prompt = LEADING_REMINDERS.sub("", content, count=1).strip()
        is_prompt = bool(prompt) and not CLIENT_TAG.match(prompt)
    if is_prompt and prompt:
        sink["prompts"].append({"ts": ts})
        _scan_refs(prompt, sink["refs"], ts)


def _tool_use(block: dict, ts, cwd, sink: dict, actor: str) -> None:
    name, data = block.get("name") or "", block.get("input") or {}
    data = data if isinstance(data, dict) else {}
    description = data.get("description") or data.get("name") or data.get("prompt") or ""
    sink["tools"][block.get("id")] = {"tool": name, "ts": ts, "description": _short(description, 160)}
    if name in WRITE_TOOLS:
        path = data.get("file_path") or data.get("notebook_path")
        # A call whose result is a refusal or an error changed no file; one without a result may have.
        if isinstance(path, str) and path and block.get("id") not in sink["refused"]:
            path = _resolve(path, cwd) or path  # one spelling, as a path written through the shell has
            _file(sink, path, ts, actor)
            if MEMORY_PATH.search(path):  # either separator
                if path not in sink["memory"] or _earlier(ts, sink["memory"][path]["ts"]):
                    sink["memory"][path] = {"ts": ts, "by": actor}
            if SCRATCHPAD_PATH.search(path):
                sink["scratch"].setdefault(path, ts)
    elif name in SHELL_TOOLS:  # Bash, and the PowerShell tool of a Windows client
        command = data.get("command")
        _shell(command if isinstance(command, str) else "", cwd, ts, sink, actor, SHELL_TOOLS[name])
    elif name in SCHEDULE_TOOLS:
        sink["scheduled"].append({"ts": ts, "tool": name, "by": actor,
                                  "summary": _short(data.get("reason") or data.get("prompt") or "", 160)})
    else:
        kind = classify_tool(name, data)
        if kind == "write":
            sink["external"].append({"ts": ts, "tool": name, "by": actor,
                                     "summary": " ".join(filter(None, [data.get("action"), _target(data)]))})
        elif kind == "logging":
            sink["logging"] += 1
        elif kind == "client_local":
            sink["client_local"][name] += 1
        elif kind == "unclassified":
            sink["unclassified"][name] += 1
        if name.startswith("mcp__"):
            _structured_ref(name, data, ts, sink)
    if name not in WRITE_TOOLS and name not in SHELL_TOOLS:  # file contents are not references; _shell scans them
        _scan_refs("\n".join(_strings(data)), sink["refs"], ts)


def _strings(value) -> list[str]:
    """Every string inside a tool input."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _whole_number(value) -> int | None:
    """A PR or issue number given as an int or a decimal string; None for anything else."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]+", value) else None


def _structured_ref(name: str, data: dict, ts, sink: dict) -> None:
    """References given as owner, repo and a number, as GitHub MCP tools take them."""
    owner, repo = data.get("owner"), data.get("repo")
    if not (isinstance(owner, str) and isinstance(repo, str)):
        return
    lowered = name.lower()
    for key, kind in (("pullNumber", "pull"), ("pull_number", "pull"), ("issue_number", "issues"),
                      ("issueNumber", "issues"), ("number", "pull" if "pull" in lowered else "issues")):
        value = _whole_number(data.get(key))
        if value is not None:
            _add_ref(sink["refs"], f"{owner}/{repo}", kind, value, ts)
            return


def summarize(sink: dict) -> dict:
    background = [{**task, "ended": sink["ended"].get(task["id"])} for task in _in_time_order(sink["started"])]
    refs = sorted(sink["refs"].values(),  # the URL orders two forges' references of the same number
                  key=lambda ref: (ref["repository"] or "", ref["kind"], ref["number"], ref["url"] or ""))
    return {
        "sessions": sink["sessions"],
        "bridge_sessions": sink["bridges"],
        "title": sink["titles"][-1] if sink["titles"] else None,
        "first": sink["first"],
        "last": sink["last"],
        "models": dict(sink["responses"].models()),
        "responses": len(sink["responses"]),
        "tokens": sink["responses"].tokens(),
        "prompts": sink["prompts"],
        "user_commands": sink["user_commands"],
        "directories": sorted(sink["directories"]),
        "files_written": [_writers(path, writers) for path, writers in sorted(sink["files"].items())],
        "memory_writes": [{"path": path, **info} for path, info in sorted(sink["memory"].items())],
        "git_mutations": _in_time_order(sink["git_mutations"]),
        "unclassified_commands": _in_time_order(sink["unclassified_commands"]),
        "shell_writes": _in_time_order(sink["shell_writes"]),
        "github_refs": refs,
        "external_writes": _in_time_order(sink["external"]),
        "scheduled": _in_time_order(sink["scheduled"]),
        "unclassified_tools": dict(sink["unclassified"]),
        "logging_calls": sink["logging"],
        "client_local_calls": dict(sink["client_local"]),
        "background_tasks": background,
        "scratchpad_paths": _scratchpad_paths(sink["scratch"], sink["scratch_tokens"]),
        "corrections": _in_time_order(sink["corrections"]),
        "skipped_entries": sink["skipped"],
    }


def detect_memory_files(directories: list[Path], first: str | None, last: str | None, known: set[str],
                        activity: list[str], background: list[dict] | tuple = ()) -> dict:
    """Memory files changed in the session's span while it was working, whoever wrote them.

    A script that opens and writes a file itself is neither an edit-tool call nor a redirection, so
    ``memory_writes`` cannot see it. This is a lower bound found by modification time, not an observed
    tool call: a file changed by another session while this one worked is listed too, and a file written
    in the span and changed again later is missed. ``activity`` holds the times of the transcript's own
    entries, and a file counts when its modification time falls within ``MEMORY_ACTIVITY_WINDOW``
    seconds of one of them: the span alone accepts nearly every file of the directory on a session that
    stayed open for days. ``background`` holds the session's background tasks, and the run of each one,
    from its start to its recorded end or else to the last entry, counts as the session's own time too:
    the pauses the window leaves blind are where a background script writes, which is this field's
    reason for existing. Every directory scanned adds a note with the files it holds, the files listed,
    the files the window excluded, the span, that window and the number of runs, so the list is read
    against them; one that is missing or cannot be read adds a note instead of a failure.
    """
    from datetime import datetime, timezone

    def epoch(stamp):
        try:
            return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            return None

    start, end = epoch(first), epoch(last)
    moments = sorted(moment for moment in map(epoch, activity) if moment is not None)

    runs = []
    for task in background:
        began = epoch(task.get("ts"))
        stopped = epoch((task.get("ended") or {}).get("ts"))
        finished = end if stopped is None else stopped
        if began is not None and finished is not None and finished >= began:
            runs.append((began, finished))

    def worked_near(mtime: float) -> bool:
        """Whether an entry of the transcript stands within the window of a modification time."""
        index = bisect.bisect_left(moments, mtime)
        return any(abs(mtime - moments[other]) <= MEMORY_ACTIVITY_WINDOW
                   for other in (index - 1, index) if 0 <= other < len(moments))

    def ran_during(mtime: float) -> bool:
        """Whether a background task of the session was running at a modification time."""
        return any(began <= mtime <= finished for began, finished in runs)

    found, notes = [], []
    seen = {path.replace("\\", "/") for path in known}
    for directory in dict.fromkeys(directories):
        if not directory.is_dir():
            notes.append({"directory": str(directory), "status": "missing"})
            continue
        try:
            files = [p for p in directory.rglob("*") if p.is_file()]
            stamped = [(p, p.stat().st_mtime) for p in files]
        except OSError as error:  # missing, not a directory, or no permission
            notes.append({"directory": str(directory), "status": "unreadable",
                          "reason": type(error).__name__})
            continue
        if start is None or end is None:
            notes.append({"directory": str(directory), "status": "no session span"})
            continue
        listed, excluded = 0, 0
        for path, mtime in sorted(stamped):
            if not start <= mtime <= end + 1 or str(path).replace("\\", "/") in seen:
                continue
            if not (worked_near(mtime) or ran_during(mtime)):
                excluded += 1  # inside the span, in none of the session's own working time
                continue
            stamp = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            found.append({"path": str(path), "mtime": stamp, "detected_by": "modification time"})
            listed += 1
        notes.append({"directory": str(directory), "status": "scanned", "files": len(stamped), "listed": listed,
                      "span": {"first": first, "last": last}, "window_seconds": MEMORY_ACTIVITY_WINDOW,
                      "background_runs": len(runs), "excluded_by_window": excluded})
    return {"memory_files_detected": found, "memory_scan_notes": notes}


def inventory(entries: list[dict]) -> dict:
    """The thread's artifacts and signals from one transcript's entries."""
    return _masked(summarize(scan(entries)))


def subagent_transcripts(paths: list[Path]) -> list[Path]:
    """Transcripts of subagents and workflow agents stored next to the session's transcript."""
    found = []
    for path in paths:
        directory = path.with_suffix("")
        if directory.is_dir():
            found += sorted(p for p in directory.rglob("*.jsonl") if p.is_file())
    return found


def git_roots(directories: list[str]) -> list[str]:
    """Distinct git work trees among the directories that still exist."""
    roots = []
    for directory in directories:
        try:
            if not os.path.isdir(directory):
                continue
            result = subprocess.run(["git", "-C", directory, "rev-parse", "--show-toplevel"],
                                    capture_output=True, text=True, check=False)
        except (OSError, ValueError):  # a path with a NUL byte, or git missing
            continue
        root = result.stdout.strip()
        if result.returncode == 0 and root and root not in roots:
            roots.append(root)
    return roots


def config_dirs() -> list[Path]:
    dirs = []
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        dirs.append(Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser())
    dirs += sorted(Path.home().glob(".claude*"))
    return [d for d in dict.fromkeys(dirs) if (d / "projects").is_dir()]


def find_session(session: str) -> list[Path]:
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", session):
        raise SystemExit("session id must be a UUID")
    return [path for base in config_dirs() for path in (base / "projects").glob(f"*/{session}.jsonl")]


def project_dir_name(directory: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(directory).resolve()))


def latest_in_project(directory: str) -> tuple[Path | None, list[str]]:
    candidates = [path for base in config_dirs()
                  for path in (base / "projects" / project_dir_name(directory)).glob("*.jsonl")]
    if not candidates:
        return None, []
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    recent = [str(path) for path in candidates[1:] if time.time() - path.stat().st_mtime < 3600]
    return candidates[0], recent


# Every field `collect` returns, in the order it returns them, and the contract the reader is
# audited against: the output repeats this list as `output_fields`, and the documentation gate
# checks that `flows/thread-close.md` names each one, so instructions that predate a field cannot
# drop it silently. A command-line run adds `notes` beside them. Keep this list and the flow's
# sentences in step with any field added to `summarize`, `detect_memory_files` or `collect`.
OUTPUT_FIELDS = (
    "sessions", "bridge_sessions", "title", "first", "last", "models", "responses", "tokens",
    "prompts", "user_commands", "directories", "files_written", "memory_writes", "git_mutations",
    "unclassified_commands", "shell_writes", "github_refs", "external_writes", "scheduled",
    "unclassified_tools", "logging_calls", "client_local_calls", "background_tasks",
    "scratchpad_paths", "corrections", "skipped_entries", "subagents_with_writes",
    "subagent_transcripts", "transcripts", "unreadable_lines", "git_roots",
    "memory_files_detected", "memory_scan_notes", "record", "output_fields")


def record_numbers(result: dict) -> dict:
    """The transcript-derived numbers of a close's turn record (docs/turn-records.md, #584).

    ``responses`` and ``output_tokens`` count the main session and its subagents together, as
    ``responses`` and ``tokens`` do; ``duration_s`` is left out when the span has no readable times.
    """
    from datetime import datetime

    numbers = {"responses": result["responses"], "output_tokens": result["tokens"].get("output_tokens", 0)}
    try:
        span = (datetime.fromisoformat(result["last"].replace("Z", "+00:00"))
                - datetime.fromisoformat(result["first"].replace("Z", "+00:00")))
    except (AttributeError, TypeError, ValueError):  # no span, or one naive and one aware time
        return numbers
    numbers["duration_s"] = max(0, int(span.total_seconds()))
    return numbers


def collect(paths: list[Path]) -> dict:
    """Inventory of the transcripts and of their subagents' transcripts."""
    # A path observed in a tool call is absolute, so a transcript path given relative to the
    # working directory is made absolute once, here: the memory directory is derived from it and
    # compared with those paths, and a relative spelling matches none of them.
    paths = [Path(os.path.abspath(path)) for path in paths]
    entries, bad = load_entries(paths)
    sink = scan(entries)
    subagents = []
    for part in subagent_transcripts(paths):
        part_entries, part_bad = load_entries([part])
        bad += part_bad
        before = (len(sink["git_mutations"]), len(sink["external"]), len(sink["responses"]), len(sink["shell_writes"]))
        scan(part_entries, sink, actor=part.stem)
        counts = {"git_mutations": len(sink["git_mutations"]) - before[0],
                  "external_writes": len(sink["external"]) - before[1],
                  "files_written": sum(part.stem in writers for writers in sink["files"].values()),
                  "responses": len(sink["responses"]) - before[2],
                  "shell_writes": len(sink["shell_writes"]) - before[3]}
        if counts["git_mutations"] or counts["external_writes"] or counts["files_written"] or counts["shell_writes"]:
            subagents.append({"agent": part.stem, "transcript": str(part), **counts})
    result = summarize(sink)
    result["subagents_with_writes"] = subagents
    result["subagent_transcripts"] = len(subagent_transcripts(paths))
    result["transcripts"] = [str(path) for path in paths]
    result["unreadable_lines"] = bad
    result["git_roots"] = git_roots(result["directories"])
    # The memory directory sits beside the transcripts: <config>/projects/<project>/memory.
    memory_dirs = [path.parent / "memory" for path in paths]
    result.update(detect_memory_files(memory_dirs, result["first"], result["last"],
                                      {item["path"] for item in result["memory_writes"]},
                                      sink["activity"], result["background_tasks"]))
    result["record"] = record_numbers(result)
    result["output_fields"] = list(OUTPUT_FIELDS)
    return _masked(result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--session", help="session UUID")
    source.add_argument("--transcript", action="append", type=Path, help="transcript part, repeatable")
    source.add_argument("--project-dir", help="working directory of the project, with --latest")
    parser.add_argument("--latest", action="store_true", help="with --project-dir: the newest transcript")
    args = parser.parse_args(argv)

    notes = []
    if args.session:
        paths = find_session(args.session)
    elif args.transcript:
        paths = args.transcript
    else:
        if not args.latest:
            parser.error("--project-dir needs --latest")
        newest, recent = latest_in_project(args.project_dir)
        paths = [newest] if newest else []
        if recent:
            notes.append("other transcripts of this project changed in the last hour; confirm the session: "
                         + ", ".join(recent))
    missing = [str(path) for path in paths if not Path(path).is_file()]
    if not paths or missing:
        print(json.dumps(_masked({"error": "transcript not found", **({"paths": missing} if missing else {})})))
        return 1
    result = collect(paths)
    result["notes"] = _masked(notes)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

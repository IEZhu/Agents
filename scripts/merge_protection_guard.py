#!/usr/bin/env python3
"""PreToolUse guard: an agent never merges past a branch's required reviews and checks.

GitHub lets an administrator merge a pull request that lacks a required approval or
check, and an agent runs with its user's rights. `gh pr merge` prints the flag for it
in its own refusal, so an instruction against the bypass does not hold: on 2026-12-28
agents merged two pull requests of IEZhu/Agents that way although flows/pr-review.md
forbids it.

Refused:

* `gh pr merge --admin`;
* a pull request merge through the API (`gh api`, curl and similar clients, GraphQL
  mergePullRequest, an MCP merge_pull_request tool). The API has no argument for the
  bypass and gives no warning: an administrator's token just uses it. `gh pr merge`
  without --admin is the way to merge, since it refuses a pull request that is blocked;
* a change to the rules themselves: update or delete of a ruleset, any write to classic
  branch protection. Adding a ruleset passes, because it can only restrict more.

The command is read as shell text: quotes, heredocs, substitutions, variables assigned
in the same command, `bash -c`, eval, and shell scripts it runs. So a commit message, a
pull request body or a document that mentions these commands passes. Where the text does
not tell what runs (a script or a flag that a program computes, a limit of this file),
the names of a bypass anywhere in it are enough to refuse.

This stops a habit, not an attacker. Not seen: a gh alias, a make target, code of
another language that starts gh, a launcher that takes its command as one string
(parallel, tmux, su), the stdin of ssh, a click in a browser. GitHub's own rules stay
the boundary.

Standard library only, Python 3.9 or later: scripts/install_merge_guard.py copies this
one file into the client's hook folder.
"""
from __future__ import annotations

import itertools
import json
import math
import os
import re
import sys
import time

SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SHELL_FILES = {"", ".sh", ".bash", ".zsh", ".ksh", ".command"}
EVALUATORS = {"eval", "trap", "ssh"}
HTTP_CLIENTS = {"curl", "wget", "http", "https", "xh"}
PROGRAMS = {"gh"} | HTTP_CLIENTS | SHELLS
# Programs that never run what their arguments name: `shellcheck -s bash merge.sh`.
READERS = {"echo", "printf", "cat", "bat", "head", "tail", "less", "ls", "file", "stat", "wc", "diff",
           "grep", "egrep", "fgrep", "rg", "ag", "sed", "awk", "shellcheck", "shfmt", "git", "chmod",
           "cp", "mv", "rm", "touch", "which", "type", "man"}
PLACES = {"cd", "pushd", "for", "tee", "cp", "mv"}  # their words name a folder, the values of a loop or a file
KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time"}
WRAPPERS = {"env", "command", "exec", "sudo", "nohup", "timeout", "gtimeout", "nice", "caffeinate"}
DECLARES = {"export", "local", "declare", "typeset", "readonly"}
MAX_DEPTH = 5
MAX_PASSES = 5  # over the whole command, while the scripts it runs still tell something new
MAX_NESTED = 3  # variables whose value names the next one
MAX_LOOKUPS = 20  # programs or variables in one command, folders, files, versions of a file
MAX_FILE = 256_000
MAX_READ = 1_000_000  # characters of the texts read as commands, together
MAX_CHOICES = 32  # combinations of variable values for one command; beyond them one variable at a time
MAX_WORK = 300_000  # characters judged again for these combinations, in the whole text
MAX_VALUES = 50  # of one variable, the newest
MAX_WORDS = 10_000  # of one command, with the values put into it
MAX_FILLS = 20_000  # variables looked up, commands whose output a file or a pipe holds, 100 characters of either
MAX_SECONDS = 1.5  # for trying values; at twice that reading and judging end: past 5 the client runs the command
CLOCK_STEP = 10_000  # characters read between two looks at the clock

# Options of `gh pr merge` and `gh api` that take a value.
MERGE_VALUES = {"-A", "--author-email", "-b", "--body", "-F", "--body-file", "--match-head-commit",
                "-t", "--subject", "-R", "--repo"}
API_FIELDS = {"-f", "--raw-field", "-F", "--field"}
API_VALUES = API_FIELDS | {"-X", "--method", "-H", "--header", "-q", "--jq", "-t", "--template",
                           "--input", "--hostname", "--cache", "-p", "--preview"}
GO_FALSE = {"0", "f", "F", "false", "FALSE", "False"}

ASSIGNMENT = re.compile(r"(\w+)\+?=(.*)", re.DOTALL)
SUBSHELL_OUTPUT = re.compile(r"\s*(?:\||&?\d*>)")
REDIRECT = re.compile(r"<<<|<<-?|&>>?|>>|>\||[<>]&|<>|[<>]")
ORDINARY = re.compile(r"[^\s\\'\"`$#<>&|;()]+")
ANSI_QUOTED = re.compile(r"[^'\\]*(?:\\.[^'\\]*)*", re.DOTALL)  # the text of $'...'
# A `$` that stood in quotes is kept as this mark: its value is not split into words.
QUOTED = "\0"
ITEM = "\1"  # stands before each item in the value of an array
VARIABLE = re.compile(r"([$\0])(?:\{(\w+)(\[[@*]\])?\}|(\w+))")
CAT_HEREDOC = re.compile(r"[$\0]\(\s*cat\s*<<-?\s*(['\"]?)(\w+)\1\s*\n(.*?)\n\s*\2\s*\)", re.DOTALL)
CAT_FILE = re.compile(r"[$\0]\((?:cat\s|<)\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s()<>|]+))\s*\)")
AT_FILE = re.compile(r"[\w=-]*@(?!-$)(.+)")  # query=@file, whose name may have spaces
METHOD = re.compile(r"(?:-[a-zA-Z]*X=?|--(?:request|method)=)?(GET|HEAD|POST|PUT|PATCH|DELETE)", re.IGNORECASE)
SENDS = re.compile(r"(-d|--data(?:-\w+)*|--json|-F|--form(?:-string)?|--(?:post|body)-(?:data|file))"
                   r"(=.*|(?<=-[dF]).+)?", re.DOTALL)
GITHUB_API = re.compile(r"api\.github\.com|/api/v3/|/api/graphql|GITHUB_(?:API|GRAPHQL)_URL")

# The number or the name in an address may be a substitution with any text in it. An address begins
# and ends with a whole name: unread() looks for it in a text, where more stands on both sides.
PULLS = re.compile(r"(?<![\w.-])pulls/")
BRANCHES = re.compile(r"(?<![\w.-])branches/")
PULL_MERGE = re.compile(PULLS.pattern + r".*/merge(?![\w.-])", re.DOTALL)
RULESET = re.compile(r"(?<![\w.-])rulesets/.", re.DOTALL)
PROTECTION = re.compile(BRANCHES.pattern + r".*/protection(?![\w.-])", re.DOTALL)
GRAPHQL = re.compile(r"(?:^|/)graphql/?(?:[?#]|$)|GITHUB_GRAPHQL_URL")
MERGE_MUTATION = re.compile(r"\bmergePullRequest\s*\(")
RULE_MUTATION = re.compile(r"\b(?:(?:update|delete)RepositoryRuleset"
                           r"|(?:create|update|delete)BranchProtectionRule)\s*\(")
MCP_MERGE = re.compile(r"(?:mcp__.+__)?merge_pull_request")

STOP = (" Do not look for another route (the API, curl, a script, the browser) and do not offer the "
        "bypass to the user as an option. Leave the pull request open and report what it still waits "
        "for: gh pr view <number> --json reviewDecision,mergeStateStatus,statusCheckRollup.")
ADMIN_REASON = (
    "Merge-protection guard: `gh pr merge --admin` merges past the reviews and checks the branch "
    "requires, and an agent never does that, even with a yes from the user." + STOP +
    " Once the requirements are met, `gh pr merge` without `--admin` merges it.")
API_REASON = (
    "Merge-protection guard: a merge through the GitHub API does not say that a required review or "
    "check is missing; with an administrator's token it silently bypasses them. Merge with "
    "`gh pr merge` without `--admin`, which refuses a blocked pull request. If it refuses:" + STOP)
RULE_REASON = (
    "Merge-protection guard: this call changes or removes the rules that protect a branch. An agent "
    "never does that: a person changes them in the repository settings. If a rule blocks a pull "
    "request:" + STOP)


class Command:
    """One simple command: its words, the text on its stdin, the files it reads and writes."""

    def __init__(self, source=None):
        self.words, self.stdin, self.reads, self.writes = [], "", [], []
        self.source = source  # the command piped into this one


class Reader:
    """Splits shell text into simple commands, those inside substitutions included."""

    def __init__(self, text, late):
        self.text, self.late, self.commands = text, late, []
        self.looked = 0  # where the clock was looked at last

    def over(self, i):
        """Whether reading has to end at i, because the time is over."""
        if i < self.looked + CLOCK_STEP:
            return False
        self.looked = i
        return self.late()

    def read(self, i, stop, into=None):
        """Read commands from i up to an unquoted `stop`; the index after it."""
        text, end = self.text, len(self.text)
        into = self.commands if into is None else into
        command, word, redirect, literal, pending = Command(), None, "", False, []

        def end_word():
            nonlocal word, redirect, literal
            if word is None:
                return
            if redirect in ("<<", "<<-"):
                pending.append((command, word, literal))
            elif redirect == "<<<":
                command.stdin += word + "\n"
            elif redirect == "<":
                command.reads.append(word)
            elif redirect:
                command.writes.append((redirect, word))
            else:
                command.words.append(word)
            word, redirect, literal = None, "", False

        def end_command(piped=False):
            nonlocal command
            end_word()
            if command.words or command.writes:
                into.append(command)
                command = Command(command if piped else None)

        while i < end and not self.over(i):
            char = text[i]
            ordinary = ORDINARY.match(text, i)
            if ordinary:
                word = (word or "") + ordinary.group()
                i = ordinary.end()
            elif char == stop:
                end_command()
                return i + 1
            elif char == "\\":
                if text[i + 1:i + 2] != "\n":
                    word = (word or "") + text[i + 1:i + 2]
                    literal = True
                i += 2
            elif char == "'":
                close = text.find("'", i + 1)
                close = end if close < 0 else close
                word = (word or "") + text[i + 1:close].replace("$", QUOTED)
                literal = True
                i = close + 1
            elif char == '"':
                quoted, i = self.double_quoted(i + 1)
                word = (word or "") + quoted
                literal = True
            elif text.startswith("$'", i):
                quoted = ANSI_QUOTED.match(text, i + 2)
                word = (word or "") + re.sub(r"\\(.)", lambda match: {"n": "\n", "t": "\t"}.get(match[1], match[1]),
                                             quoted.group(), flags=re.DOTALL).replace("$", QUOTED)
                i = quoted.end() + 1
            elif text.startswith('$"', i):
                i += 1
            elif char == "`" or text.startswith(("$(", "${"), i):
                start, i = i, self.expansion(i)
                word = (word or "") + text[start:i]
            elif char == "#" and word is None:
                close = text.find("\n", i)
                i = end if close < 0 else close
            elif text.startswith(("<(", ">("), i):
                end_word()
                i = self.read(i + 2, ")")
                word = "/dev/fd"
            elif char in "<>" or text.startswith("&>", i):
                if word is not None and word.isdigit():
                    word = None  # a file descriptor: 2>file
                end_word()
                redirect = REDIRECT.match(text, i).group(0)
                i += len(redirect)
            elif char == "(" and word is not None and ASSIGNMENT.fullmatch(word):  # NAME=(a b c)
                items = []
                i = self.read(i + 1, ")", items)
                word += "".join(ITEM + item for line in items for item in line.words)
            elif char == "(":
                end_command()
                i = self.read(i + 1, ")")
                if SUBSHELL_OUTPUT.match(text, i):
                    word = ")"  # a command of its own, as `}` is: the pipe and the file belong to it
            elif char == "\n":
                end_command()
                i += 1
                for target, delimiter, inert in pending:
                    body, i = self.heredoc(i, delimiter)
                    target.stdin += body
                    if not inert:  # the shell runs the substitutions in this body
                        inner = Reader(body, self.late)
                        inner.double_quoted(0, "")
                        self.commands += inner.commands
                pending = []
            elif char in ";&|)":
                end_command(piped=char == "|" and text[i + 1:i + 2] != "|" and text[i - 1:i] != "|")
                i += 1
            elif char.isspace():
                end_word()
                i += 1
            else:
                word = (word or "") + char
                i += 1
        end_command()
        return end

    def double_quoted(self, i, stop='"'):
        """(content, index after the closing quote) of a double-quoted string."""
        text, parts = self.text, []
        while i < len(text) and text[i] != stop:
            if self.over(i):
                i = len(text)
            elif text[i] == "\\" and text[i + 1:i + 2] in tuple('"\\$`\n'):
                parts.append("" if text[i + 1] == "\n" else text[i + 1].replace("$", QUOTED))
                i += 2
            elif text[i] == "`" or text.startswith(("$(", "${"), i):
                start, i = i, self.expansion(i)
                parts.append(text[start:i].replace("$", QUOTED, 1))
            else:
                parts.append(QUOTED if text[i] == "$" else text[i])
                i += 1
        return "".join(parts), i + 1

    def expansion(self, i):
        """The index after a `...`, $(...) or ${...} that starts at i."""
        if self.text[i] == "`":
            return self.read(i + 1, "`")
        if self.text[i + 1] == "(":
            return self.read(i + 2, ")")
        close = self.text.find("}", i)
        return len(self.text) if close < 0 else close + 1

    def heredoc(self, i, delimiter):
        """(body, index after it) of a heredoc whose first line starts at i."""
        lines = []
        while i < len(self.text):
            close = self.text.find("\n", i)
            close = len(self.text) if close < 0 else close
            line = self.text[i:close]
            i = close + 1
            if line.lstrip("\t").rstrip("\r") == delimiter:
                break
            lines.append(line + "\n")
        return "".join(lines), i


def base(word):
    """The program a word names, without its folder and .exe."""
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def shown(word):
    return word.replace(QUOTED, "$")


def options(words, valued):
    """(option, value) for each option of the words, ("", word) for each other word."""
    found, i = [], 0
    while i < len(words):
        word = words[i]
        i += 1
        if word == "--":
            found += [("", rest) for rest in words[i:]]
            break
        if len(word) < 2 or word[0] != "-":
            found.append(("", word))
            continue
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            value = value if equals else None
        else:
            last = 1  # -sd is -s -d, and -sX is -s -X with a value
            while last + 1 < len(word) and "-" + word[last] not in valued and word[last + 1] != "=":
                found.append(("-" + word[last], None))
                last += 1
            name, value = "-" + word[last], word[last + 1:] or None
            if value and value[0] == "=":  # `-b=` has its value, so the next word is not it
                value = value[1:]
        if name in valued and value is None and i < len(words):
            value = words[i]
            i += 1
        found.append((name, value))
    return found


class Guard:
    """Looks for a bypass in shell text and in what that text runs."""

    def __init__(self, cwd):
        self.folders = {cwd: ()}  # folder: the `cd` commands that lead there
        # NAME: every value the text assigns to it
        self.values = {"PWD": [cwd], "HOME": [os.path.expanduser("~")]}
        self.chosen = {}  # NAME: the one of its values that the command is judged with
        self.size = self.work = self.fills = 0
        self.deadline = time.monotonic() + MAX_SECONDS
        # Something is not known: a limit left it out, or a program computes it. Then what all the
        # texts name decides.
        self.partial = False
        self.texts = {}  # the command, and the text of what it runs: the commands in it
        self.known = set()  # every value, folder and write learnt; told is how many before judging began
        self.told = 0
        # path: its versions, each the commands of this text that write it; None is what was there before.
        # A command may run the file before a later one replaces it, so every version counts.
        self.written = {}
        self.dropped = {}  # path: the commands that wrote the versions past MAX_LOOKUPS
        self.drained = set()  # the paths of these whose output was looked at in this pass
        self.files, self.opened = {}, 0  # path: text on disk
        self.scripts = set()  # (path, text) already looked at

    def late(self, more=0):
        """Whether the time to answer, with so many seconds more, is over."""
        over = time.monotonic() >= self.deadline + more
        self.partial |= over
        return over

    def spend(self, size=0):
        """Whether there is still room for one more lookup that gives so many characters."""
        self.fills += 1 + size // 100
        self.partial |= self.fills > MAX_FILLS
        return self.fills <= MAX_FILLS and not self.late()

    def check(self, text):
        """The reason to refuse the command, or None.

        A script it runs may set what an earlier command uses the next time: in a loop, or when another
        script runs again. So all is judged again until the scripts tell nothing new."""
        for _ in range(MAX_PASSES):
            self.scripts.clear()
            self.drained.clear()
            reason = self.look(text)
            if reason:
                return reason
            if len(self.known) == self.told or self.late():
                break
        else:
            self.partial = True
        # The flag can be in the command and the merge in a script it runs: judge them together.
        return unread("\n".join(self.texts)) if self.partial else None

    def look(self, text, depth=0):
        """The reason to refuse this shell text, or None."""
        commands = self.texts.setdefault(text)
        if depth > MAX_DEPTH or (depth and commands is None and self.size + len(text) > MAX_READ):
            self.partial = True
            return None
        try:
            if commands is None:
                self.size += len(text)
                reader = Reader(text, lambda: self.late(MAX_SECONDS))
                reader.read(0, "")
                commands = self.texts[text] = reader.commands
            folders = 0
            while len(self.folders) > folders:  # in a loop a `cd` starts where the last one ended
                folders = len(self.folders)
                for command in commands:
                    if self.late(MAX_SECONDS):
                        break
                    self.remember(command)
                if self.late():
                    break
            if not depth:
                self.told = len(self.known)
            for command in commands:
                if self.late(MAX_SECONDS):
                    break
                reason = self.judge(command, depth)
                if reason:
                    return reason
        except RecursionError:
            self.partial = True
        return None

    def remember(self, command):
        """Keep what later commands may use: variables, folders, files written."""
        start = 0
        while start < len(command.words) and command.words[start] in KEYWORDS | DECLARES:
            start += 1
        for word in command.words[start:]:
            match = ASSIGNMENT.fullmatch(word)
            if not match:
                break
            self.assign(match.group(1), match.group(2))
        words = command.words[start:]
        texts = [path for _, path in command.writes]
        if PLACES.intersection(words[self.program(words):][:1]):
            texts += words
        before = self.chosen
        for self.chosen in self.ways(texts):
            self.follow(command, self.ran(words))
        self.chosen = before

    def follow(self, command, words):
        """Keep where a command with these words leads: the folders, the values of a loop, the files written."""
        if words[:1] in (["cd"], ["pushd"]) and len(words) > 1:
            for folder, route in list(self.folders.items()):
                self.spend()
                if self.fills > MAX_FILLS:
                    break
                folder = self.full(folder, words[1])
                if folder in self.folders or (command in route and not self.exists(folder)):
                    continue
                if len(self.folders) >= MAX_LOOKUPS:
                    self.partial = True
                    break
                self.folders[folder] = (*route, command)
                self.known.add(folder)
        if words[:1] == ["for"] and words[2:3] == ["in"]:
            for word in words[3:]:
                self.assign(words[1], word)
        if words[:1] == ["read"] and command.stdin:  # read -r -d '' QUERY <<'EOF'
            self.assign(words[-1], command.stdin)
        targets = [(operator, path) for operator, word in command.writes for path in self.expand([word])]
        if words[:1] == ["tee"]:
            targets += [(">>" if "-a" in words else ">", path) for path in words[1:]]
        if words[:1] in (["cp"], ["mv"]):
            targets.append((">", words[-1]))
        for operator, path in targets:
            for full in {self.full(folder, path): None for folder in self.folders}:
                if (full, command) in self.known:
                    continue
                self.known.add((full, command))
                versions = self.written.setdefault(full, [[None]])
                versions.append([*(versions[-1] if operator.endswith(">>") else ()), command])
                if len(versions) > MAX_LOOKUPS:  # the first stays: no command tells what was there before
                    self.dropped.setdefault(full, []).append(versions.pop(1)[-1])
                    self.partial = True

    def exists(self, folder):
        """Whether a folder is on disk, or this text writes a file below it."""
        inside = folder + os.sep
        return os.path.isdir(folder) or (self.spend(len(self.written))
                                         and any(path.startswith(inside) for path in self.written))

    def expand(self, words, active=()):
        """The words with the variables this text assigns put in; `active` are those being put in."""
        found = []
        for word in words:
            if len(found) > MAX_WORDS:
                break
            whole = VARIABLE.fullmatch(word)
            if not VARIABLE.search(word):
                found.append(word)
            elif len(active) > MAX_NESTED:
                self.partial = True
                found.append(word)
            elif whole and (whole.group(1) == "$" or whole.group(3)):
                name = whole.group(2) or whole.group(4)
                if name in active:  # ARGS=("${ARGS[@]}" --more): its other values are in the list already
                    continue
                if not self.spend(sum(map(len, self.assigned(name)))):
                    found.append(word)
                    continue
                parts = [part for value in self.assigned(name)
                         for part in (value.split(ITEM)[1:] if value.startswith(ITEM) else value.split())]
                found += self.expand(parts, (*active, name)) if parts else [word]
            else:
                found.append(self.fill_in(word, active))
        self.partial |= len(found) > MAX_WORDS
        return found[:MAX_WORDS]

    def assign(self, name, value):
        self.known.add((name, value))
        values = self.values.setdefault(name, [])
        if value in values:
            values.remove(value)
        values.append(value)
        if len(values) > MAX_VALUES:
            del values[0]
            self.partial = True

    def assigned(self, name):
        return [self.chosen[name]] if name in self.chosen else self.values.get(name, [])

    def fill_in(self, text, active):
        """The text with one value of each variable in it: the chosen one, or else the last."""
        def value(match):
            name = match.group(2) or match.group(4)
            values = self.assigned(name)
            # Also those left as they are: nested values reach millions of them.
            if not self.spend(len(values[-1]) if values else 0) or not values or name in active:
                return match.group(0)
            if len(active) > MAX_NESTED:
                self.partial = True
                return match.group(0)
            return self.fill_in(values[-1].replace(ITEM, " "), (*active, name))
        return VARIABLE.sub(value, text)

    def choices(self, command):
        """The ways to choose values for a command; only the first for one that runs nothing."""
        start = self.program(command.words)
        runs = start < len(command.words) and base(command.words[start]) not in READERS
        return self.ways(self.said(command) if runs else [])

    def said(self, command):
        """The words of a command and of those piped into it: their variables decide what it runs and prints."""
        texts = []
        for _ in range(MAX_LOOKUPS):
            texts += [*command.words[:MAX_WORDS], *command.reads]
            command = command.source
            if not command:
                return texts
        self.partial = True
        return texts

    def ways(self, texts):
        """The ways to choose a value for each variable in these texts that has several.

        The first way chooses none: `$NAME` then stands for all its values, "$NAME" for the last.
        It is the only one once MAX_WORK or the time is spent."""
        before = self.chosen
        yield before
        if not texts or self.work > MAX_WORK or self.late():
            return
        texts, names = list(texts), []
        size = 200 + sum(10 + len(text) for text in texts)  # a command and a word cost time of their own
        for text in texts:  # grows by the values of the variables found
            for match in VARIABLE.finditer(text):
                name = match.group(2) or match.group(4)
                if name not in self.values or name in before or name in names:
                    continue
                if len(names) == MAX_LOOKUPS:
                    self.partial = True
                    break
                names.append(name)
                texts += self.values[name]
        several = {name: self.values[name][::-1] for name in names}
        several = {name: values for name, values in several.items() if len(values) > 1}
        if not several:
            return
        if math.prod(map(len, several.values())) <= MAX_CHOICES:
            ways = (dict(zip(several, values)) for values in itertools.product(*several.values()))
        else:  # too many together: one variable at a time
            self.partial = True
            ways = ({name: value} for name, values in several.items() for value in values)
        size += sum(max(map(len, values)) for values in several.values())
        for way in ways:
            self.work += size
            if self.work > MAX_WORK:
                self.partial = True
                return
            yield {**before, **way}

    def output(self, command):
        """What a command prints, as far as its words tell."""
        if not self.spend():
            return ""
        words = self.ran(command.words)
        name = base(words[0]) if words else ""
        if name in ("echo", "printf"):
            return " ".join(words[1:]).replace("\\n", "\n") + "\n"
        paths = [word for word in words[1:] if word[:1] != "-"]
        if name == "cat" and paths:
            return "".join(map(self.content, paths))
        if name in ("cat", "tee"):
            return self.stdin(command)
        if name in ("cp", "mv"):
            return "".join(map(self.content, paths[:-1]))
        self.partial |= name not in ("", ":", "true")  # jq, sed, the end of a loop
        return " ".join(words[1:])  # jq -n '{query: "mutation..."}'

    def printed(self, commands, full):
        """The texts that commands print together, one for each way to choose values; None is the file on disk.

        They may have printed when a variable had another value than the one chosen for the command that reads them."""
        before, texts = self.chosen, []
        self.chosen = {}
        for self.chosen in self.ways([text for command in commands if command for text in self.said(command)]):
            texts.append("".join(self.output(command) if command else self.file(full) for command in commands))
        self.chosen = before
        return texts

    def stdin(self, command):
        if command.stdin or command.reads:
            return command.stdin + "".join(map(self.content, self.expand(command.reads)))
        return self.output(command.source) if command.source else ""

    @staticmethod
    def full(folder, path):
        return os.path.normpath(os.path.join(folder, os.path.expanduser(shown(path))))

    def content(self, path):
        texts = [text for _, text in self.contents(path)]
        self.partial |= len(texts) != 1  # a quote in one of them can hide a command in the next
        return "\n".join(texts)

    def contents(self, path):
        """[(full path, text)] of each version of a path in each folder the text may be in.

        The versions are a small file on disk, and what the commands write there."""
        found = []
        for folder in self.folders:
            full = self.full(folder, path)
            versions = self.written.pop(full, [[None]])  # not there while it is read: `cat a b > a`
            for commands in versions:
                if self.fills > MAX_FILLS:  # no command prints any more, and only the first can be the file
                    commands = commands[:1]
                for text in self.printed(commands, full):
                    self.spend(len(text))
                    if text and (full, text) not in found:
                        found.append((full, text))
            if full not in self.drained:
                self.drained.add(full)
                for command in self.dropped.get(full, ()):
                    for text in self.printed([command], full):
                        self.texts.setdefault(text)
            self.written[full] = versions
        return found

    def file(self, full):
        """The text of a small file, or "" when it cannot be read."""
        if full not in self.files:
            self.files[full] = ""
            try:
                if self.opened < MAX_LOOKUPS and os.path.isfile(full) and os.path.getsize(full) <= MAX_FILE:
                    self.opened += 1
                    with open(full, "rb") as stream:
                        content = stream.read()
                    self.files[full] = "" if b"\0" in content else content.decode("utf-8", "replace")
            except (OSError, ValueError):
                pass
        return self.files.get(full, "")

    def judge(self, command, depth):
        """The reason to refuse a command with any of the values its variables may have."""
        before = self.chosen
        for self.chosen in self.choices(command):
            reason = self.judge_once(command, depth)
            if reason:
                break
        self.chosen = before
        return reason

    def judge_once(self, command, depth):
        words = self.expand(command.words)
        start = self.program(words)
        name = base(words[start]) if start < len(words) else ""
        if not name or name in READERS:
            return None
        self.partial |= unknown(words[start])
        if name in ("source", "."):
            return self.script(words[start + 1], depth, given=True) if start + 1 < len(words) else None
        if name in EVALUATORS:
            return self.look(shown(" ".join(map(self.fill, words[start + 1:]))), depth + 1)
        if "/" in words[start] or words[start].endswith(".sh"):
            reason = self.script(words[start], depth, direct=True)
            if reason:
                return reason
        # A runner such as xargs or find -exec puts the program further along the words.
        programs = [index for index in range(start, len(words)) if base(words[index]) in PROGRAMS]
        self.partial |= len(programs) > MAX_LOOKUPS
        for index in programs[:MAX_LOOKUPS]:
            name, rest = base(words[index]), words[index + 1:]
            if name == "gh":
                self.partial |= base(words[start]) == "xargs"
                reason = self.gh(rest, command)
            elif name in HTTP_CLIENTS:
                reason = self.http(name, rest, command)
            else:
                # After a wrapper the first word may be the value of its option: sudo -u name bash file.
                given = index == start or any(base(word) in WRAPPERS for word in words[:start])
                reason = self.shell(rest, command, depth, given)
            if reason:
                return reason
        return None

    def ran(self, words):
        """The words from the program on: `then cat`, `sudo tee`, `IFS= read`."""
        words = self.expand(words)
        return words[self.program(words):]

    @staticmethod
    def program(words):
        """The index of the word that names the program, after assignments and wrappers."""
        index, wrapped = 0, False
        while index < len(words):
            word = words[index]
            if base(word) in WRAPPERS:
                wrapped = True
            elif not (word in KEYWORDS or ASSIGNMENT.fullmatch(word)
                      or (wrapped and re.fullmatch(r"-.*|\d+(?:\.\d+)?[smhd]?", word))):
                break
            index += 1
        return index

    def shell(self, rest, command, depth, given):
        """bash -c 'text', bash file, or bash reading its stdin. `given`: the command starts this shell itself."""
        code, stdin, i = False, False, 0
        while i < len(rest) and len(rest[i]) > 1 and rest[i][0] in "-+":
            word = rest[i]
            i += 1
            if word == "--":
                break
            if word.startswith("--"):
                i += word in ("--rcfile", "--init-file")
                continue
            if word[0] == "-" and "n" in word:
                return None  # only checks the syntax
            code, stdin = code or "c" in word, stdin or "s" in word
            i += "o" in word or "O" in word  # -euo pipefail
        if code:
            return self.look(shown(self.fill(rest[i])), depth + 1) if i < len(rest) else None
        if i < len(rest) and not stdin and rest[i] != "-":
            return self.script(rest[i], depth, given)
        return self.look(self.stdin(command), depth + 1)

    def script(self, path, depth, given=False, direct=False):
        """Look inside the shell script a command runs. A file `given` to a shell is one, whatever its name."""
        found = self.contents(path)
        # A program that the command starts directly and that is on disk may be no text at all.
        if not found and not (direct and any(os.path.exists(self.full(folder, path)) for folder in self.folders)):
            self.partial = True
        for full, text in found:
            if (full, text) in self.scripts:
                continue
            first = text.split("\n", 1)[0]
            if first.startswith("#!"):
                shell = re.search(r"\b(?:ba|z|da|k)?sh\b", first)
            else:  # `runner bash notes.md` may name a document
                shell = os.path.splitext(full)[1].lower() in SHELL_FILES
            if not (given or shell):
                continue
            self.scripts.add((full, text))
            if len(self.scripts) > MAX_LOOKUPS:
                self.partial = True
                self.texts.setdefault(text)
                continue
            reason = self.look(text, depth + 1)
            if reason:
                return reason
        return None

    def fill(self, word):
        """The word with the text of each $(cat file) and $(cat <<EOF ...) in it."""
        word = CAT_HEREDOC.sub(lambda match: match.group(3), word)
        return CAT_FILE.sub(lambda match: self.content(match[1] or match[2] or match[3]), word)

    def gh(self, rest, command):
        found = options(rest, {"-R", "--repo"})
        names = [value for option, value in found if not option]
        if names[:1] == ["api"]:
            return self.gh_api(rest[rest.index("api") + 1:], command)
        if names[:2] != ["pr", "merge"]:
            return None
        found = options(rest, MERGE_VALUES)
        if any(option in ("-h", "--help") for option, _ in found):
            return None
        admin = any(option == "--admin" and value not in GO_FALSE for option, value in found)
        # ${FORCE:+--admin} and $(test ... && echo --admin)
        computed = [value for option, value in found if not option and unknown(value)]
        self.partial |= bool(computed)
        computed = any("--admin" in value for value in computed)
        return ADMIN_REASON if admin or computed else None

    def gh_api(self, rest, command):
        endpoint, method, sends, bodies = "", "", False, []
        for option, value in options(rest, API_VALUES):
            value = value or ""
            if not option:
                endpoint = endpoint or value
            elif option in ("-X", "--method"):
                method = value
            elif option in API_FIELDS or option == "--input":
                sends = True
                if option == "--input":
                    bodies.append("@" + value)
                elif value.startswith("query="):
                    bodies.append(value)
        return self.request(method or ("POST" if sends else "GET"), endpoint, bodies, command)

    def http(self, name, rest, command):
        method, addresses, data = "GET", [], False
        for word in rest:
            option = SENDS.fullmatch(word)
            if option:
                method = "POST"
            elif not data and GITHUB_API.search(word):
                addresses.append(word)
            elif name == "curl" and re.match(r"-T|--upload-file", word):
                method = "PUT"
            data = bool(option) and option.group(2) is None  # the next word is what it sends
        if "-G" in rest or "--get" in rest:
            method = "GET"
        for word in rest:
            if METHOD.fullmatch(word):
                method = METHOD.fullmatch(word).group(1)
        for address in addresses:
            reason = self.request(method, address, rest, command)
            if reason:
                return reason
        return None

    def request(self, method, address, bodies, command):
        """Judge one GitHub API request by its method, address and what it sends."""
        if GRAPHQL.search(address):
            return self.graphql(bodies, command)
        if method.upper() in ("GET", "HEAD"):
            return None
        self.partial |= unknown(address)
        if PULL_MERGE.search(address):
            return API_REASON
        return RULE_REASON if RULESET.search(address) or PROTECTION.search(address) else None

    def graphql(self, bodies, command):
        texts = [self.stdin(command)]
        for body in bodies:
            texts.append(self.fill(body))
            at_file = AT_FILE.fullmatch(body)
            if at_file:
                texts.append(self.content(at_file.group(1)))
        query = "\n".join(texts)
        return (API_REASON if MERGE_MUTATION.search(query) else
                RULE_REASON if RULE_MUTATION.search(query) else None)


def unknown(word):
    """Whether a word is a variable or a substitution whose value the text does not tell."""
    return word[:1] in ("$", "`", QUOTED)


def named(pattern, start, text):
    """Whether an address is in a text. One try from its first name: a later one sees less of the text."""
    first = start.search(text)
    return bool(first and pattern.match(text, first.start()))


def unread(command):
    """The reason to refuse a command the guard could not read: what it names is enough."""
    # Millions of characters, when the time is almost over: a pattern runs only if its name is there.
    if "--admin" in command and re.search(r"\bmerge\b", command):
        return ADMIN_REASON
    if "pulls/" in command and named(PULL_MERGE, PULLS, command):
        return API_REASON
    if "mergePullRequest" in command and MERGE_MUTATION.search(command):
        return API_REASON
    rules = ("rulesets/" in command and RULESET.search(command)
             or "branches/" in command and named(PROTECTION, BRANCHES, command))
    if rules and re.search(r"(?:\b|X)(?:PUT|PATCH|DELETE|POST)\b", command, re.IGNORECASE):
        return RULE_REASON
    mutation = "RepositoryRuleset" in command or "BranchProtectionRule" in command
    return RULE_REASON if mutation and RULE_MUTATION.search(command) else None


def refusal(payload):
    """The reason to refuse the tool call in a client's payload, or None."""
    if MCP_MERGE.fullmatch(str(payload.get("tool_name") or "")):
        return API_REASON
    if payload.get("hook_event_name") == "beforeShellExecution":  # Cursor
        command = payload.get("command")
    else:
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    if payload.get("tool_name") == "PowerShell":
        command = re.sub(r"`\r?\n", " ", command)  # its line continuation
    cwd = payload.get("cwd")
    try:
        return Guard(cwd if isinstance(cwd, str) else os.getcwd()).check(command)
    except Exception:  # a defect in the reader must not stop every command, nor open the gate
        return unread(command)


def main():
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig", "replace"))
    except (ValueError, RecursionError):
        return 0
    reason = refusal(payload) if isinstance(payload, dict) else None
    if reason and "cursor" in sys.argv[1:]:
        print(json.dumps({"permission": "deny", "user_message": reason, "agent_message": reason}))
    elif reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

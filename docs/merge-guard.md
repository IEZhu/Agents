# Merge-protection guard

A hook that refuses an agent's command when it would merge a pull request past a
branch's required reviews or checks, or change the rules that require them.

An agent runs with its user's GitHub rights. When the user is an administrator,
GitHub lets it merge a pull request that lacks a required approval, and `gh pr merge`
names the flag for it in the message with which it refuses. The
[pull request flow](../flows/pr-review.md#5-merge-when-ready) forbids the bypass, but
an instruction alone did not hold: on 2026-12-28 agents merged two pull requests of
this repository with `gh pr merge --admin`. The guard runs before the command does.

## What it refuses

| Command | Why |
|---|---|
| `gh pr merge --admin` | It merges without the required reviews and checks |
| A pull request merge through the API: `PUT .../pulls/N/merge`, the GraphQL mutation `mergePullRequest`, the `merge_pull_request` tool of a GitHub MCP server | The API has no argument for the bypass and gives no warning: with an administrator's token it just happens |
| An update or removal of a ruleset, any write to classic branch protection | It removes the requirement instead of meeting it |

`gh pr merge` without `--admin`, also with `--auto`, passes: gh itself refuses a pull
request that is blocked. So do a new ruleset, every read, and every text that only
mentions these commands, such as a commit message, a pull request body or a search.

There is no switch for the agent. The refusal tells it to leave the pull request open,
to report which review or check is missing, and not to offer the bypass to the user. A
person who decides to bypass a rule does it on GitHub.

## What it does not see

The guard reads the command as shell text: quotes, heredocs, substitutions, variables
assigned in the same command, `bash -c`, `eval`, and shell scripts that the command runs. What the
command gives to `bash` or `source` is a script, whatever its name. A variable counts with every
value the command gives it, as in `[ x ] && D=one || D=two`, also where it names a folder or the
file that a command writes, or stands in the text it writes. The guard does not ask which value
comes last, so a name used again for a second file can lead to a refusal too: use two names.
A script is judged in every version: as it is before the command runs, and as the command
writes it. So a command that first removes the flag from a script, or replaces the script, and
then runs it is refused; edit and run in two steps. The order does not count for the rest
either: a variable, a folder or a file that one script sets counts for every other script of
the same command, because a loop or a second run brings them together.

Some commands do not tell what they run: a program writes the script, a loop or a parameter
holds the flag, or the text is too long or too deeply nested to try everything. Such a command
is refused when it and the scripts it runs together name a bypass anywhere, even in a comment.

It stops a habit, not an attacker. It does not see:

- a gh alias, a make target, or a program in another language that starts gh or calls the API;
- a launcher that takes its command as one string, such as `parallel`, `tmux` or `su`, and
  a script sent to `ssh` on its stdin;
- a bypass that only a script names which the guard could not read: one that a program writes, one
  larger than 256 kB, or one past the limits for one command: 20 files, 20 folders, a million
  characters, three seconds and the number of values it tries for the variables;
- the file a command writes when its name gets its value only further down in the text, as in
  `write() { echo ... > "$OUT"; }; OUT=run.sh; write`;
- a file with an extension other than `.sh`, `.bash`, `.zsh`, `.ksh` or `.command` and without a
  shell's `#!` line, such as `deploy.txt`, that is started directly (`./deploy.txt`) or given to a
  shell by another program (`xargs bash deploy.txt`);
- a click in a browser;
- a client without hooks, or one where the hook is not installed or not trusted.

`gh pr merge` refuses the merge states `BLOCKED`, `BEHIND` and `DIRTY`. While GitHub is
still computing the state it is `UNKNOWN`, and gh goes on, so check
`gh pr view N --json mergeStateStatus` first.

GitHub's own rules stay the boundary. To make them hold for an administrator too, remove
the bypass from the ruleset.

## Install

Normal setup offers the guard for detected Claude Code, Codex and Cursor profiles, next to
the other hook options, and `--yes` accepts it. `--skip-merge-guard` skips
it, `--skip-hooks` and `--skip-mcp` skip every hook. To install it on its own, or to
bring the copy up to date after an update of Agents-Core:

```bash
.venv/bin/python scripts/install_merge_guard.py --dry-run
.venv/bin/python scripts/install_merge_guard.py --clients all
```

On Windows the interpreter is `.venv\Scripts\python.exe`.

| Client | Configuration | Event |
|---|---|---|
| Claude Code; Code tab of the desktop app | `settings.json` in the Claude profile | `PreToolUse` for the tools that run a shell command and for `merge_pull_request` |
| Codex | `hooks.json` in the Codex profile | The same. Review and trust the new hook in `/hooks` |
| Cursor | `~/.cursor/hooks.json` | `beforeShellExecution`, `beforeMCPExecution` |

The installer copies the guard to `hooks/agents-core-merge-guard.py` in the profile, keeps
every other hook and setting, and backs up each file it changes. A profile has one entry
for this copy, so a later run writes that entry anew, even when you changed it or another
installation of Agents-Core wrote it. If you moved the guard into one group with a hook of
your own, setup leaves that group alone and adds its own entry; remove the old one yourself,
because it still names the earlier interpreter. `CLAUDE_CONFIG_DIR` and
`CODEX_HOME` select another profile. [Uninstalling](install.md#uninstall) Agents-Core
removes the entries that are unchanged and run this installation's interpreter, and the copy
when it is unchanged and nothing else names it; what it keeps it lists.

## Verification and sources

```bash
.venv/bin/python -m pytest tests/test_merge_protection_guard.py tests/test_install_merge_guard.py -q
```

The tests feed the guard payloads and use temporary profiles; no client runs in them. The
hook contracts were read on 2026-12-28 in the documentation of
[Claude Code](https://code.claude.com/docs/en/hooks),
[Codex](https://learn.chatgpt.com/docs/hooks) and
[Cursor](https://cursor.com/docs/hooks). The merge states come from
[`merge.go`](https://github.com/cli/cli/blob/trunk/pkg/cmd/pr/merge/merge.go) of gh, and
the missing bypass argument from GitHub's GraphQL schema (`MergePullRequestInput`).

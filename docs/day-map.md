# Day map

The day map lists the Claude Code threads a user worked in on a given day, one closed record per
thread and day, read from the local Claude Code transcripts. This page describes the reader and its
command line in `src/daymap/` (#915); storing days, the service loop, the day view and the day
coordinator are later parts of the day map (#914). The reader saves no thread facts.

## What is read

- `<config dir>/projects/<project>/<session id>.jsonl` of every directory that
  `claude_config_dirs(<state dir>)` (`src/daemon/client_dirs.py`) returns, and
  `<project>/<session id>/**/*.jsonl`, the subagents' transcripts, for output tokens only.
- Files are opened with `open_in_store` (`src/memory/native.py`) from their configuration directory:
  a link, a junction and anything that is not a regular file is refused, and so is a file below a
  directory that was swapped for a link after the listing checked it (on POSIX every component is
  opened without following a link; on Windows the opened handle must be the listed file). A
  directory found to be a link is not listed. On POSIX `projects` and each project directory are
  listed through a descriptor opened the same way, one directory at a time from the configuration
  directory without following a link, so one swapped for a link after its check, or below a
  directory swapped for one, is not listed either and adds one to `skipped_files`. Windows, whose
  Python cannot open a directory that way, lists them by path and reads the identity of each
  directory from the configuration directory down to the listed one before and after the listing:
  a listing for which one of them was a link or a junction either time, or another directory the
  second time, is refused and adds one to `skipped_files`, though a swap there and back while it
  runs is not caught, nor a swap for another directory on a file system without file IDs. A
  subagents' directory is walked by path after its check on every platform. Nothing else in a
  configuration directory is opened. A file last modified before the day starts is not opened, but
  once a session has a transcript modified in the day, the subagents' directory beside each of its
  transcripts is listed, an old one's included.
- A transcript is read line by line. A line that does not parse (a torn last line, bytes that are not
  UTF-8, nesting deeper than the parser allows) is skipped. A row of an unknown type adds to no
  counter, and a row of a known type contributes whatever of it has the expected form: an unusable
  part (a `content` that is not a list, a `usage` without a count, or one whose output count is above
  10^9, `MAX_OUTPUT_TOKENS`, which no response has) adds nothing of its own. An
  `assistant` row without a `message` object, or whose `message.id` is not a string, still makes the
  session active in the day but counts as no response, so its tokens and model are not counted. The
  format is internal to Claude Code, so a missing or changed row leaves a field empty and never drops
  the thread. Every own row, whatever its type, can be the day's `first` or `last`, and its
  `entrypoint` and `cwd` count as any own row's do. A file or directory that cannot be opened,
  examined or listed only adds one to that read's `skipped_files`, which a later read by the same
  `Reader` starts again from zero; a directory already gone when it is examined or listed adds nothing.
- Only a session's own rows count: rows whose `sessionId` equals the file's name, without
  `isSidechain` or `isCompactSummary`. A fork or a resumed session copies its parent's rows under the
  old `sessionId`, and a compaction summary carries `turnOrigin: "human"`. The same session in two
  project directories is one thread, and a row's `uuid` counts once. A copy of a row with no time at
  all, or with a time before the day (see below), does not keep a copy whose time is in the day, in
  another directory, from counting in the day, whichever directory is read first. The row's `cwd` and
  `entrypoint` count at the time of the copy applied (one in the day over one before it, and that over
  one with no time), so the thread's `workspace` and `entry` do not depend on that order either; of
  two copies alike in this, such as two in the day with different times, the one read first applies.
- A row without a `timestamp`, or with one that does not parse into a UTC time between the years 1000
  and 9999, takes the time of the nearest earlier row that has one, and has no time at all when no
  earlier row of its file has one.
- `git config --local --get remote.origin.url`, run in the folder a thread worked in, once per folder
  and process, with a five-second limit; the folder is git's working directory, never an argument, so a
  process listing does not show it, and the variables that point git at another repository (those
  `git rev-parse --local-env-vars` lists, `GIT_DIR` and `GIT_WORK_TREE` among them) are left out of
  its environment.

## What is kept

| Field | From |
|---|---|
| `thread` | `claude:<session id>` |
| `app` | The desktop app's id `local_<uuid>`, only the `sessionId` field of the result of `ccd_session_mgmt__get_session` called with `session_id: "self"` |
| `entry` | `desktop`, `cli` or `other`, from the earliest own row's `entrypoint` |
| `prompted` | Whether the user ever typed a prompt in the thread, up to the day's end |
| `status`, `status_at` | The key of the managed emoji prefix of the last `custom-title` row (`managed_status` in `src/thread_status.py`) and the time of that row; the title's text is dropped |
| `workspace` | `{"class": "open", "repo": "host/owner/name"}` for a repository on the user's open list, otherwise `{"class": "private", "digest": ...}` |
| `prs` | Each linked pull request's number with its repository, open or private as for `workspace` |
| `started_by`, `continues` | The thread that started this one (`derived-from` with `via` `launch`, `fork` or `subprocess`), and the one it continues (`clear`, or `resume` naming another session) |
| `first`, `last` | The day's first and last own row |
| `prompts`, `responses`, `out_tokens` | The day's human prompts (a `user` row with `turnOrigin` `human`, or with none and `origin.kind` `human`, never `isMeta` or a tool result; a human `queued_command`), its responses (one per `message.id`) and their output tokens, the subagents' included (the largest count seen per `message.id`) |
| `models` | The day's model ids `claude-...`, any other value as `other` |
| `messages_from` | Messages from other threads by their app id: `origin.kind` `peer` with `origin.from` `local_<uuid>` and no `handback` |

A session with an own `user`, `assistant` or human `queued_command` row in the day gets a record when
the user prompted it at any time up to the day's end, or when its title carries a status, since a
thread that another one started may wait for the user without a prompt of theirs. Every other such
session is only counted with its output tokens: `headless` when every entrypoint starts with `sdk`,
otherwise `scheduled`. `records.validate` refuses any other key or value, and its errors name the
field, never the value.

A repository is named `host/owner/name` after its `origin` remote or a linked pull request's URL, with
an explicit port kept (`host:8443/owner/name`), so a repository on another port of a listed host
is never shown under the listed name. A port that Python's `urlsplit` refuses (digits that are not
ASCII, or a number above 65535) names no repository in either: such a folder keeps its private
digest, and such a pull request is left out. A name carries its port without leading zeros.

A private digest is an HMAC-SHA256, cut to 16 hexadecimal characters, of the repository's origin or,
without one, of the folder, keyed with a random key in `<state dir>/daymap/key`. The same repository
gives the same digest on one installation and nothing that can be reversed elsewhere.

## What is never kept

The text of titles, prompts, queued prompts and answers; folders and project directory names; git
branches, `slug`, `ai-title`, `agent-name`, `last-prompt`, `frame-link` and `relocated` rows; pull
request URLs; the name of a repository the user did not list as open; the name and the body of a
message from another thread; and the path or content of a transcript that could not be read. None of
these appears in a record, in the command line's output, in an error or in a log.

## The day

A day starts at `day_start_hour` (4 by default) in the saved time zone, so a night's work after
midnight belongs to the day before, and travelling does not move the day. `Settings.day_of(now)` and
`Settings.bounds(day)` in `src/daymap/settings.py` are the only place a day is computed, and both
bounds are converted to UTC before any comparison: in Europe/Madrid the day of 2027-03-27 has 23
hours and the day of 2026-10-24 has 25. `day_of` returns the day whose bounds hold the moment, so
the two agree where a clock change skips the start hour.

## Settings

`<state dir>/daymap/settings.json` holds `enabled` (false), `timezone`, `day_start_hour` (4),
`open_repositories` ([]), `weekly_cap` (85) and `page_titles` (false); the last two are for later
parts of the day map. An `open_repositories` entry that an earlier version saved with a port above
65535 or with a leading zero (`host:08443/owner/name`) no longer loads, so every command then fails
with an error. `open-repo remove` cannot take such an entry off either: it refuses the entry's own
name, whose form it checks before reading the file, and with any other name it fails as it reads the
file. So edit `settings.json` by hand to correct or remove the entry, and add
the repository again with `open-repo add` if it is still wanted. Files in that directory are written only with
`private_dir`, `atomic_private`
and `write_json` (`src/daemon/state.py`) under `file_lock` (`src/file_lock.py`), and read only
through `open_regular` under a shared `file_lock`, so a writer waits for a reader instead of failing
on Windows; a linked `daymap` directory is refused before anything is created in it.

## Command line

```bash
python -m src.daymap threads [--day YYYY-MM-DD] [--json]
python -m src.daymap status
python -m src.daymap enable [--timezone Europe/Madrid]
python -m src.daymap disable
python -m src.daymap open-repo add|remove|list [repository]
```

Each takes `--state <dir>` before the command, as in `python -m src.daymap --state <dir> threads`. A
state directory that cannot be resolved (a symbolic link loop, or `~` without a home directory) is an
error that does not name it.
`threads` works while the day map is
disabled; it refuses a state directory that does not exist and a `--day` whose start or end cannot be
represented (9999-12-31, or 0001-01-01 in a zone more than `day_start_hour` hours east of UTC on that
date, such as Asia/Tokyo). It creates the digest key on first use,
and in place of an empty key file, and then prints the state directory as the commands that write do.
`enable` saves the machine's zone name (`local_zone()` in `src/schedules/tick.py`), or the
one given with `--timezone`; when the machine has no zone name, it asks for `--timezone`. Windows
has no zone database of its own and none is found there, so on Windows run `pip install tzdata` in
the installation's environment first: without it no zone name, `--timezone` included, can be saved. Commands that write print the state directory and warn when it
holds no `service.json`: a state directory belongs to one installation, and the running service may
use another.

`open-repo add` and `open-repo remove` take a repository as `host/owner/name`, as
`host:port/owner/name` or as its clone URL. A clone URL is named as the reader names an `origin`
remote (`origin_identity` in `src/daymap/transcripts.py`), with an explicit port kept:
`https://host.example:8443/owner/name.git` is `host.example:8443/owner/name`, and adding it leaves
`host.example/owner/name` as it is. A port that names no repository, or one written with a
leading zero in `host:port/owner/name`, is refused, except as below.

An earlier `open-repo add` dropped a clone URL's port: for the URL above it saved
`host.example/owner/name`, the name under which the reader shows the repository on the default port.
So `open-repo remove` takes both names of a clone URL off the list, with and without its port, or
the one without it when the port names no repository. Add the repository on the default port again
if it is still to be shown by name; a name given as `host/owner/name` or `host:port/owner/name`
removes only itself. `open-repo remove` prints each name it took off, and when none of them is on the
list it says so, writes nothing and exits with status 2. After going back to an earlier version,
whose `open-repo remove` drops the port too, remove `host.example:8443/owner/name` by that name.

## Verification

`tests/test_daymap_transcripts.py` builds every field of the record from the committed rows in
`tests/fixtures/daymap/rows.jsonl`, covers the cases above, plants one string in every text the reader
must drop and checks that it appears nowhere, and checks the day's length across daylight saving.
Every transcript it writes is dated inside the day under test, so which files the reader lists does
not depend on the clock of the machine that runs it.

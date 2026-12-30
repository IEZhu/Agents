# Day map

The day map lists the Claude Code threads a user worked in on a given day, one closed record per
thread and day, read from the local Claude Code transcripts. This page describes the reader (#915),
the saved days (#916) and their command line in `src/daymap/`; the service loop, the day view and
the day coordinator are later parts of the day map (#914). The reader itself saves no thread facts:
only `scan` and `backfill` write them, into the saved days below.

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
gives the same digest on one installation and nothing that can be reversed elsewhere. Whoever holds
both the key and the saved days can still confirm a guessed repository or folder against them, so
the state directory stays private and out of shared backups.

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

## Saved days

Claude Code deletes old transcripts, so the day map saves each day in
`<state dir>/daymap/days/<YYYY-MM-DD>.json` (`src/daymap/store.py`). On a case-insensitive volume
that name also opens a file whose name differs from it only in case, such as `2026-12-08.JSON`, so
such a file is the day's for every reader, retention and `open-repo remove`; on a case-sensitive
volume the day map neither reads nor lists it. A day file has exactly
`schema` (1), `day`, the day's UTC bounds `start` and `end`, `scanned` (the last scan), `records`,
the `scheduled` and `headless` counts (`sessions`, `out_tokens`) and `unreadable`, the files the
last scan could not read. `store.validate_day` refuses any other key or value, every record passes
`records.validate` before a file is written, and a file that does not validate is refused, never
overwritten. A day whose file would be too large to read back, now or once `open-repo remove`
(below) replaced its open repositories by their digests, which take more room than a short name,
is not written, so `open-repo remove` can always rewrite a saved day: its file stays as it was, the
scan still saves the days after it, prints an error that names that day and exits with 1.
An earlier day's file that only feeds the carry and cannot be read or opened (another
program holds it, for example) is left as it is and carries nothing, so it never stops a later day
from being saved; a day the scan saves itself, a backfill's earlier days, a skipped day it fills in
or the previous day read again, must be readable, or the scan stops with an error that names the
day; so does a link, a directory or another entry that is not a regular file under the name of a
day it was asked for. Under the name of a skipped day it would fill in (below), which no scan can
save, such an entry makes it fill in no day, as scans did before the days were filled in: it still
reads the earlier day again when that day's last scan ended before it, the days it was asked for
carry from the earlier day, and it prints a line naming that day. A day
that has a file keeps the bounds stored in it when the time zone or the day's start hour changes
later; when another scan saves the day with other bounds while this one reads the transcripts, as
when the time zone changed between the two, this scan leaves the day as it is, prints a line that
says so for that day, and the next scan reads it with the stored bounds. The day after it, when no
scan has saved that one yet and it would not start where the stored day ends, is not saved either,
and neither is any later day of this scan, since each carries from the day before it: the scan
prints a line for each, and the next scan saves them. After the start hour was lowered, today can
still begin before yesterday's stored end, and the hours between count in both
([#1192](https://github.com/IEZhu/Agents/issues/1192)).

- **One pass, several days.** `scan` (`src/daymap/scan.py`) reads each transcript modified since the
  start of its first day once (`Reader.read_days`) and sorts every row into each day's own state,
  only for the days a daily scan would have listed its file on (a subagent file only for the days
  its session has a main transcript from), so one scan of three days gives the same files as three
  daily scans, apart from `scanned`. A file that could not be read counts in `unreadable` for each
  day it would have been listed on.
  Transcripts are read without a lock; the day map's `file_lock` is held only to read, merge and
  replace the day files. When the newest earlier day file ended at most 7 days before the scan's
  first day starts (by the start stored in that day's file when it has one, which its span uses,
  not the one the settings give it now), `scan` also saves every day between the two, which no
  scan saved, so each day carries from the day before it; and when that earlier day's last scan
  ended before the day did, or could not read a file of it (`unreadable` above 0), `scan` reads
  that day again first, so its records and the status carried from it include what happened
  between that scan and the day's end. An older day is neither rewritten nor filled in, since its
  transcripts may be gone. A day filled in takes the bounds the settings give it, held between the
  end stored in the earlier day's file and the start of the scan's first day, the stored one when
  that day has a file: the first day filled in starts where the earlier day ends and the last one
  ends where the scan's first day starts, so after a change of the start hour or the time zone no row
  counts in a filled day and a saved one beside it, and a day left with no time between the two is
  not filled in. A day between them that another scan saved meanwhile keeps its stored bounds and
  holds the days filled in on each side of it the same way. What stays unreadable without a
  modification time, such as a project folder that cannot be listed, counts in every day, so every
  scan reads the previous day again, and that day takes its counts and found records from each such
  scan, until it is readable or the day leaves that window; a transcript that cannot be opened counts
  only in the days up to its last modification, so its day is read again only while it is the newest
  earlier day.
- **Merge.** A thread the scan finds replaces its record of that day; one it does not find stays, so
  a deleted transcript loses nothing. A record saved with an open repository keeps it while the
  repository is still on the open list and the scan finds none, as when its folder can no longer be
  read. The counts and `unreadable` are the last scan's. A scan that read the transcripts before the
  saved file's last scan, as when two scans overlap, only adds the threads the file lacks or holds
  only as carried (`first` null): one that scan found active is saved with its record, also where
  the file carries it, as when the later scan could not read its transcript, or the earlier day's
  file, saved meanwhile, would now carry it. When one of the two scans read a thread's activity and
  the other one only a title in another of its files, the day keeps the activity with the status that
  was set later in the day, whichever scan saves first; a status without a time, or one carried from
  an earlier day, does not replace the activity's own. `scanned` keeps whole seconds, so a scan that started
  in the same second as the saved one counts as older.
- **Carried threads.** A day's file also holds every record of the newest earlier day file whose
  status is not `closed` and whose `last` is at most 7 days before the day's start, with `first`
  null, the day's counters at zero and `last` unchanged. Such a record takes the status that its
  transcript's title carries by the day's end, none when the title lost its prefix, so a thread that
  became `needs_user` overnight shows it the next morning; a thread active in the day replaces it.
  Since a scan saves the days it would otherwise skip (above), a title set on a day that no scan
  had saved reaches the carry through that day's file: a thread that turned `needs_user` then is
  carried as such, and one closed then is no longer carried.
  A carried record already in the file keeps what it holds when the earlier day's file changes
  later, as a re-read or a backfill of that day changes it, so a status the day set stays once no
  scan reads its transcript; the carried status follows only the day's own titles.
- **Removing an open repository.** `open-repo remove` replaces that repository by its digest in every
  saved file it can read, names the days whose file it could not rewrite, any day whose name a link,
  a directory or another entry that is not a regular file holds in the days directory (never opened
  or followed), and any day or
  `settings.json` whose temporary copy of a killed write it could not delete, and then exits with 1; when
  another command added the repository back before the days were rewritten, it says so and exits
  with 1, since the days still name it. Every save also replaces a repository that is no longer on
  the open list, read again under the lock. `open-repo add` affects the scans that start reading the
  transcripts after it: the reader names a repository only when it is on the open list the scan
  started with, and a digest cannot be reversed, so a scan already reading when the repository is
  added saves it as a digest. The exception: a scan that was already reading the transcripts when the
  repository was removed and added back names it in the records it saves, since it started with the
  repository listed and its save finds it listed again. A removal that was
  interrupted after the open list changed leaves days that
  still name the repository: run `open-repo remove` again, which rewrites the saved days although the
  repository is no longer listed. A version from before saved days does not rewrite them: after
  going back to one, its `open-repo remove` changes only the open list, so delete
  `<state dir>/daymap/days` or remove the repository again with a version that has saved days.
- **Retention.** A scan deletes saved days more than 400 days older than the newest day it saved;
  one that cannot be deleted stays for the next scan and stops nothing.
  A scan and `open-repo remove` also delete the temporary files of a write that was killed before it
  finished, of a day file or of `settings.json`; one that cannot be deleted stays for the next sweep.
  It stops no scan, and `open-repo remove` names its day or `settings.json` and exits with 1.
- The files stay in the state directory, outside every user-sync group.

`coverage` checks the store against a second, simpler count: per day, the threads with a line of
their own transcript that has the file's own session id, a time inside the day and a human
`turnOrigin` or a human `queued_command`, against how many of them the day's file stores with
activity in the day (a carried record does not count), naming the missing ones; and the threads with
a transcript modified within the newest saved day's carry window whose latest title, by time across
all their transcripts as the reader orders them, is `needs_user` or `review`, against the records of
that day that show so, compared by thread.
The window goes by the transcript's modification time and the carry by the record's `last`, so a
thread idle for longer whose transcript later gets only a title change is reported as not shown.

## Command line

```bash
python -m src.daymap threads [--day YYYY-MM-DD] [--json]
python -m src.daymap scan
python -m src.daymap backfill --days N
python -m src.daymap coverage [--days N] [--json]
python -m src.daymap status
python -m src.daymap enable [--timezone Europe/Madrid]
python -m src.daymap disable
python -m src.daymap open-repo add|remove|list [repository]
```

Each takes `--state <dir>` before the command, as in `python -m src.daymap --state <dir> threads`. A
state directory that cannot be resolved (a symbolic link loop, or `~` without a home directory) is an
error that does not name it.
`scan` saves the current day and `backfill` the last N days, the current one included (at most 30).
Both also fill in the days between the newest saved day before their first one and that first day,
when the saved day ended at most 7 days before ("One pass, several days" above), and so also the
days the day map was disabled: nothing records when it was off, so a day it missed then cannot be
told from one no scan saved.
Both refuse while the day map is disabled, and one that was already reading the transcripts when
`disable` ran saves nothing if the day map is still disabled when it saves: the save reads the
setting again under the lock that `disable` takes, so from the moment `disable` returns no scan
writes a day file until `enable` runs. An `enable` that returns before that save lets the scan save
what it read. `coverage` reads the last N days (1 by default, at most 30).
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
removes only itself. `open-repo remove` prints each name it took off with the number of saved
days it rewrote. When none of them is on the list, it still rewrites the saved days that name a
repository no longer listed, as after an interrupted removal; when no day does either, it says so,
changes nothing and exits with status 2. After going back to an earlier version,
whose `open-repo remove` drops the port too, remove `host.example:8443/owner/name` by that name.

## Verification

`tests/test_daymap_transcripts.py` builds every field of the record from the committed rows in
`tests/fixtures/daymap/rows.jsonl`, covers the cases above, plants one string in every text the reader
must drop and checks that it appears nowhere, and checks the day's length across daylight saving.
`tests/test_daymap_store.py` covers the saved days: a round trip after a transcript is deleted, one
scan of three days against three daily scans, the carried status, the carry window, `open-repo
remove`, the kept bounds and retention, `coverage`, and the planted string in no file under the state
directory.
Every transcript it writes is dated inside the day under test, so which files the reader lists does
not depend on the clock of the machine that runs it.

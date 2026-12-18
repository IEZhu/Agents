# Day map

The day map lists the Claude Code threads a user worked in on a given day, one closed record per
thread and day, read from the local Claude Code transcripts. This page describes the reader (#915),
the saved days (#916), the service's own scan (#917), the day view (#918) and their command line in
`src/daymap/`; the day coordinator is a later part of the day map (#914). The reader itself saves no
thread facts: only `scan`, `backfill` and the service's scan write them, into the saved days below.

## What is read

- `<config dir>/projects/<project>/<session id>.jsonl` of every directory that
  `claude_config_dirs(<state dir>)` (`src/daemon/client_dirs.py`) returns, and
  `<project>/<session id>/**/*.jsonl`, the subagents' transcripts, for output tokens only.
- Files are opened with `open_regular` (`src/memory/native.py`): a link, a junction and anything that
  is not a regular file is refused, no linked directory is listed, and nothing else in a
  configuration directory is opened. A file last modified before the day starts is not opened, but
  once a session has a transcript modified in the day, the subagents' directory beside each of its
  transcripts is listed, an old one's included.
- A transcript is read line by line. A line that does not parse (a torn last line, bytes that are not
  UTF-8, nesting deeper than the parser allows) is skipped. A row of an unknown type adds to no
  counter, and a row of a known type contributes whatever of it has the expected form: an unusable
  part (a `content` that is not a list, a `usage` without a count) adds nothing of its own. An
  `assistant` row without a `message` object, or whose `message.id` is not a string, still makes the
  session active in the day but counts as no response, so its tokens and model are not counted. The
  format is internal to Claude Code, so a missing or changed row leaves a field empty and never drops
  the thread. Every own row, whatever its type, can be the day's `first` or `last`, and its
  `entrypoint` and `cwd` count as any own row's do. A file or directory that cannot be opened,
  examined or listed only adds one to `skipped_files`; a directory already gone when it is examined
  or listed adds nothing.
- Only a session's own rows count: rows whose `sessionId` equals the file's name, without
  `isSidechain` or `isCompactSummary`. A fork or a resumed session copies its parent's rows under the
  old `sessionId`, and a compaction summary carries `turnOrigin: "human"`. The same session in two
  project directories is one thread, and a row's `uuid` counts once.
- A row without a `timestamp`, or with one that does not parse into a UTC time between the years 1000
  and 9999, takes the time of the nearest earlier row that has one.
- `git config --local --get remote.origin.url`, run in the folder a thread worked in, once per folder
  and process (in the service's scan, once per folder and tick), with a five-second limit; the folder is git's working directory, never an argument, so a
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
these appears in a record, in the command line's output, in the day view, in an error or in a log.

## The day

A day starts at `day_start_hour` (4 by default) in the saved time zone, so a night's work after
midnight belongs to the day before, and travelling does not move the day. `Settings.day_of(now)` and
`Settings.bounds(day)` in `src/daymap/settings.py` are the only place a day is computed, and both
bounds are converted to UTC before any comparison: in Europe/Madrid the day of 2027-03-27 has 23
hours and the day of 2026-10-24 has 25. `day_of` returns the day whose bounds hold the moment, so
the two agree where a clock change skips the start hour.

## Settings

`<state dir>/daymap/settings.json` holds `enabled` (false), `timezone`, `day_start_hour` (4),
`open_repositories` ([]), `weekly_cap` (85), `page_titles` (false) and `enabled_on` (null);
`weekly_cap` and `page_titles` are for later parts of the day map. `enabled_on` is the day, in the
saved zone, on which `enable` last turned a disabled day map on; the service's scan never reaches a
day before it. Files in that directory are written only with `private_dir`, `atomic_private`
and `write_json` (`src/daemon/state.py`) under `file_lock` (`src/file_lock.py`), and read only
through `open_regular` under a shared `file_lock`, so a writer waits for a reader instead of failing
on Windows; a linked `daymap` directory is refused before anything is created in it.

## Saved days

Claude Code deletes old transcripts, so the day map saves each day in
`<state dir>/daymap/days/<YYYY-MM-DD>.json` (`src/daymap/store.py`). A day file has exactly
`schema` (1), `day`, the day's UTC bounds `start` and `end`, `scanned` (the last scan), `records`,
the `scheduled` and `headless` counts (`sessions`, `out_tokens`) and `unreadable`, the files the
last scan could not read. `store.validate_day` refuses any other key or value, every record passes
`records.validate` before a file is written, and a file that does not validate is refused, never
overwritten. An earlier day's file that only feeds the carry and cannot be read or opened (another
program holds it, for example) is left as it is and carries nothing, so it never stops a later day
from being saved; a day the scan saves itself, a backfill's earlier days or the previous day read
again, must be readable, or the scan stops with an error. A day
that has a file keeps the bounds stored in it when the time zone or the day's start hour changes
later; when another scan saves the day with other bounds while this one reads the transcripts, as
when the time zone changed between the two, this scan leaves the day as it is, prints a line that
says so for that day, and the next scan reads it with the stored bounds.

- **One pass, several days.** `scan` (`src/daymap/scan.py`) reads each transcript modified since the
  start of its first day once (`Reader.read_days`) and sorts every row into each day's own state,
  only for the days a daily scan would have listed its file on (a subagent file only for the days
  its session has a main transcript from), so one scan of three days gives the same files as three
  daily scans, apart from `scanned`. A file that could not be read counts in `unreadable` for each
  day it would have been listed on.
  Transcripts are read without a lock; the day map's `file_lock` is held only to read, merge and
  replace the day files. When the newest earlier day's last scan ended before that day did, or could
  not read a file of it (`unreadable` above 0), and the day ended at most 7 days before the scan's
  first day, `scan` reads that day again first, so its records and the status carried from it
  include what happened between that scan and the day's end; an older day is not rewritten, since
  its transcripts may be gone. What stays unreadable without a modification time, such as a project
  folder that cannot be listed, counts in every day, so every scan reads the previous day again, and
  that day takes its counts and found records from each such scan, until it is readable or the day
  leaves that window; a transcript that cannot be opened counts only in the days up to its last
  modification, so its day is read again only while it is the newest earlier day.
- **Merge.** A thread the scan finds replaces its record of that day; one it does not find stays, so
  a deleted transcript loses nothing. A record saved with an open repository keeps it while the
  repository is still on the open list and the scan finds none, as when its folder can no longer be
  read. The counts and `unreadable` are the last scan's. A scan that read the transcripts before the
  saved file's last scan, as when two scans overlap, only adds the threads the file lacks; `scanned`
  keeps whole seconds, so a scan that started in the same second as the saved one counts as older.
- **Carried threads.** A day's file also holds every record of the newest earlier day file whose
  status is not `closed` and whose `last` is at most 7 days before the day's start, with `first`
  null, the day's counters at zero and `last` unchanged. Such a record takes the status that its
  transcript's title carries by the day's end, none when the title lost its prefix, so a thread that
  became `needs_user` overnight shows it the next morning; a thread active in the day replaces it.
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
  the open list, read again under the lock. `open-repo add` affects later scans only, since a digest
  cannot be reversed. A removal that was interrupted after the open list changed leaves days that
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

## The service's scan

With `enabled`, the shared service saves the day by itself (`ScanLoop` in `src/daymap/loop.py`), so
nobody has to ask for it.

- **When.** The first tick runs as soon as the service is ready, then one every 5 minutes. Each tick
  reads the settings again, so `enable` and `disable` take effect without a restart; while the day
  map is disabled a tick lists, opens and writes nothing.
- **Catching up.** A tick scans from the newest saved day to today, at most 14 days back and never
  before `enabled_on`, as `backfill` would: the first tick after the day changed completes
  yesterday, and the days the machine slept through or the service was off get their files. A day
  further back stays unsaved; `backfill --days N` still reaches 30. The days the day map was
  disabled stay unsaved too: `enable` after a `disable` records its day, so the first tick after it
  saves that day only, and the unfinished day saved before the `disable` is not read again either.
  When nothing is saved yet, the first tick starts from `enabled_on`, so a day map enabled while the
  service was off gets the days since, up to 14 of them; more than 30 days after `enabled_on` it
  records `ClockAhead` instead (below). A tick that was reading while the day map was disabled and
  enabled again saves nothing when a day it planned is before the new `enabled_on`, and the next tick
  plans with it. `scan` and `backfill` from the command line are not bound by `enabled_on`: `scan`
  on the day of an `enable` may read the unfinished day saved before the `disable` again, with the
  sessions of the hours the map was disabled.
  In a tick, `scan`'s reading again of an unfinished earlier day (above) reaches no day the tick
  could not scan. When the newest saved day's file cannot be read or does not validate, or a directory or a
  link holds its name, it is left as it is, as `scan` leaves such an earlier day, and the tick
  starts with the day after it, so a broken entry never stops later days from being saved. The days
  are planned and read with one reading of the settings.
- **A day before `enabled_on`.** A tick whose day is before `enabled_on` scans nothing and records
  the error `BeforeEnabled`: `enable` moved an enabled day map to a zone further west, where it is
  still the day before `enabled_on`, or the clock went back. The ticks scan again once the day
  reaches `enabled_on`. When no day was saved before such a zone change, the ticks never save the
  hours between the `enable` and the start of `enabled_on` in the new zone: `backfill --days 2`, run
  once the ticks scan again, saves them (run while they wait, it saves the day before as well). A day
  saved before the change keeps its bounds and already holds those hours. `enabled_on` is not moved
  back, because the move would outlast a later change back east and open a day on which the map was
  disabled. The reverse is not caught either: a change to a zone further east before the first day
  is saved lets the first tick save the day before the `enable` in that zone. Only an `enable`
  recorded as an instant rather than a day would close both.
- **A clock far ahead.** A tick whose day is more than 30 days after both the newest saved day and
  `enabled_on` scans nothing and records the error `ClockAhead`: saving a day a year in the future
  would prune every saved day more than 400 days before it. Check the machine's clock first: under a
  wrong clock any scan from the command line saves that future day and prunes the same history.
  After a real absence of more than 30 days, run `python -m src.daymap backfill --days 15`, which
  saves the days the tick would have caught up; the ticks after it scan again. A smaller jump is
  not caught: it can still save a day in the future and prune the oldest
  days ([#952](https://github.com/IEZhu/Agents/issues/952)).
- **Unchanged transcripts are not opened.** The loop keeps, in memory only, each session's files
  with their size and modification time and what the last completed scan took from them for each day
  (`Memory` in `src/daymap/transcripts.py`). A session whose files all match is taken from there
  instead of being read, so a tick over unchanged transcripts opens none and saves what a full read
  would. A session whose transcript changed is read again from its first line, but each of its
  subagent files that did not change is taken from the memory too, since such a file adds only the
  largest output count per response to each day. A session with a file that could not be opened is
  read again at every tick, and every session is read again after the open repositories, the digest
  key or a day's bounds changed, and after the service restarts. Three things a full read would see
  go unnoticed until a session's files change: a file rewritten in place to the same size within the
  same modification time (Claude Code appends to its transcripts), a file that became unreadable
  without such a change (its permissions changed, or on Windows another program holds it), which a
  full read would count in `unreadable` and leave out of the day's counts, and a folder whose
  `origin` remote changed, since a session taken from memory keeps the workspace found when its
  files last changed. A session whose folder git did not answer for within its five seconds is saved
  with the folder's digest and not kept, so the next tick asks git again.
- **Its own thread.** The scan runs on one daemon thread, `agents-daymap`, never on the service's
  shared executor, and is not counted in `io_pending`. It checks a stop event between sessions,
  before every 1,000th line of a transcript and once the save holds the day map's lock; a scan
  stopped by then saves nothing. A stop that comes while the save writes lets it finish: a few files
  under the lock, each replaced whole. `/admin/drain` stops it until `/admin/resume` starts it again
  at once; a drain that comes before the service is ready holds too, so readiness starts nothing,
  unless a resume came before readiness as well.
  The lifespan's shutdown stops it for good, so a readiness that comes after the shutdown began
  starts nothing, and waits for it within the service's drain deadline.
- **Errors.** No exception leaves the thread, since the service's stderr goes to `service.log`: an
  error is logged as `Day map scan failed: <class>`, never with its message, which may hold a path,
  and the next tick tries again.
- **Status.** Each tick but a disabled or stopped one writes `<state dir>/daymap/last-scan.json`,
  with `at` (when it started), `seconds` (how long it took) and `error` (the class, or null), under
  the day map's lock. `python -m src.daymap status` shows it as `last_scan`: null before the first
  scan, or when the file is not in exactly that form or cannot be read. The temporary copy that a write killed midway
  leaves beside it is not swept, unlike those of the day files and `settings.json`; it holds the
  same three values.

## The day view

The MCP tool `day_view` shows one saved day (`src/daymap/view.py`). Its answer is the user's own
activity across every project, so its description asks the model to show it to the user, to
copy it into a commit, pull request, issue or message only when the user asks, and to log an answer
that shows it with `log_interaction` and `journal=false`, which writes no journal entry and keeps a
Stop hook that logs turns from writing one, unless the user asks to keep it. It only reads saved files,
through the readers above: the settings, the day's file, `last-scan.json` and, for a day that still
names a repository taken off the open list, the digest key. It starts no scan,
writes or repairs no file (the only file it can create is the readers' empty `daymap/.lock`, when it
was deleted by hand), and says how old the last scan is: the age of the day's
`scanned`, and the service's last error class when its last scan failed. `build(day, now)` returns
the day as data (the header, the sections, every thread of the day, the links, the counts and the
gaps) and `render(view, budget)` makes the text; the day map's web page is to use `build` as well.
A saved day that still names a repository which is no longer on the open list, as one does after an
`open-repo remove` interrupted before it rewrote the days, is shown with that repository replaced
by its digest, as the next save writes it; the view reads the digest key as saved and never creates
it, and when the key cannot be read it answers `unreadable_day` with its own message instead of
showing the day. That message names `open-repo remove` again, which refuses while `daymap/key` is
there but damaged or not a regular file, until that file is repaired; an empty file (zero bytes)
counts as none, so the command then creates a new key, as it does when the file is deleted, and the
digests saved before no longer match those of later days.

- **Arguments.** `day` (`YYYY-MM-DD`, default today, by the day map's own day), `thread` (one
  thread's whole record with its links instead of the day) and `budget` (1,000 to 8,000 characters,
  default 4,000; a number outside the range is taken as its nearest bound). There is no `workspace`:
  a day spans every project, and the state directory is the server's (`state_dir()`).
- **Header.** The day, the zone saved now and where the saved day starts in it, with its date when
  that is another date. A saved day keeps the bounds it was saved with when the zone or the start
  hour changes later (above), so the start is read from the day's `start`, and the header adds `as
  saved` when those bounds differ from what the settings would give the day now. Then the age of the
  last scan, and the service's last error class when its last scan failed.
- **Sections**, one line per thread, most recent activity first (the latest `last` or `status_at`
  of the threads on the line, so a carried thread whose title changed in the day counts from that
  change):
  **waiting for you** (`needs_user`, `review`), at most 12, then one line counting the rest by age,
  the days from the day of a thread's latest activity to the viewed day: 1 day (the day itself or
  the one before), 2 to 3 days, 4 to 7 days; **blocked**; **working** (`working`, `waiting`), with
  the time since `last`: a status is what the thread's title said at the last scan, so the view
  never calls a thread live; **other threads of the day**, the rest of the threads active in the day,
  `closed` ones included; **carried over**, the remaining open threads of earlier days (`first`
  null), with the days idle since `last`. A section without threads is left out, except waiting for
  you. Then always: ready to close (a count of the `ready_to_close` threads, which no section
  lists), the scheduled and headless sessions with their share of the day's output tokens, and the
  gaps: only Claude Code on this machine is read, the files the last scan could not read
  (`unreadable`) and the listed threads without a status. A carried `closed` thread is not shown.
- **Never prompted.** A thread that was never prompted is listed only while its status is
  `needs_user`, `review` or `blocked`; otherwise it is left out, and only the data counts it.
- **Continued threads.** A thread that a later thread of the day continues (`continues`) is shown
  only on that one's line, followed to the end of the chain: the line adds up the day's prompts,
  responses and output tokens, spans their first and last times, joins their pull requests, counts
  as prompted when any of them was, and names them after `continues`. Its status is that of the
  thread on it with the latest activity, normally the continuer. When two threads continue one, the
  one with the latest activity shows it; a cycle folds nothing.
- **A line**: the status, the first 8 characters of the session id, the open repository or
  `private:` with 4 characters of its digest, the pull requests (`#N` in the line's own repository),
  the prompts, the first and last time in the saved zone (with the date when it is not in the day; a
  carried thread shows only its last), the share of the day's output tokens (those of the records
  and of the scheduled and headless sessions), then its links, and in the first three sections the
  app id.
- **Links**, computed when read and never saved: started by, continues, same pull request and
  messages with a count, the sender found by its app id. On a line each linked thread is named by
  the line that shows it, and two threads on one pull request name each other; a thread's own view
  also names the other direction (started, continued by, messages to). The view keeps the threads of
  each pull request as one group (`same_pr`) instead of a link per pair, so a pull request that n
  threads share costs n entries, not n²: a line names three of the lines that share one of its pull
  requests and counts the rest, each line once (lines on the same pull requests share one count),
  and `thread_links` gives one thread's links with its pull requests' threads, which its own view
  lists while the budget holds them.
- **Naming a thread.** By `claude:<uuid>`, by `local_<uuid>` (when several threads of the day have
  the app id, as threads that continue one desktop session can, the only one of them shown on a line
  of its own) or by a unique prefix of at least 8 characters of the session id; otherwise
  `unknown_thread` or `ambiguous_thread`. Any thread of the day can be named, one that a line
  continues or leaves out included. Its view starts with the day's header, so it too says how old
  the last scan is, then names the line that shows the thread and counts its links, gives every
  field as saved and its links. Over budget the lists of the fields are shortened first, to 3 items
  and then to 1, each with a count of the rest, until the links' header and count fit; then the
  last links go, with a count. Fields too long even then are cut before the links' header. A sender whose app id several threads of the day share is marked so.
- **Over budget**, the last lines of each section go, the sections in this order: carried over,
  other, working, blocked, waiting; each section's title says how many it lost (`over budget`). The
  header, the titles, the count of the waiting threads by age and the closing lines always stay.
- **Answers.** `{status: "ok", day, view}`. While the day map is disabled, `{status: "disabled",
  message, service, timezone_required, command, argv, directory}`: `command` is `enable` with the
  server's own interpreter and `--state` of its state directory, quoted for the platform's shell:
  `sh`, or on Windows `cmd.exe`, where an argument that holds one of its operators `& | < > ^ ( )` or
  delimiters `, ; =` is quoted as one with a space is (`argv` is
  the same as a list, exact for any shell, for a client that quotes for its own), to run in
  `directory`, the source tree the server runs from, once the user agrees. `cmd.exe` expands
  `%NAME%`, and `!NAME!` with delayed expansion on, even between double quotes, so on Windows an
  argument or a `directory` holding `%` or `!` makes `command` null and adds `command_note`, which
  says to run `argv` as an argument list in `directory` instead, with any arguments the message adds
  to `command` (`--timezone`) appended; the same holds for the `command` of the errors below.
  `service` says whether a service is installed with that state directory (it holds
  `service.json`): a server started on its own resolves the default directory, which the service
  may not use, and without a service nothing scans the directory by itself, so the message then
  says that `scan` saves the current day instead of promising the service's scan. `timezone_required` is true when this machine has no time zone
  name, only a fixed offset (as on Windows): `enable` then refuses without `--timezone`, and the
  message asks for it and, on Windows, for the `tzdata` package first. `not_saved` (for one of the
  last 30 days, today included, and not before `enabled_on`, since the days before it were left
  unsaved on purpose) and `unreadable_settings` carry the same three command fields, for
  `backfill --days N` and `status`; `not_saved` also carries `service`, and without a service its
  message names `scan` and `backfill` instead of the service's scan.
  Errors are `{status: "error", code, message}` with a fixed message per code (and `day` once it is
  known): `invalid_day`, `invalid_budget`, `not_saved` (the day has no file), `unknown_thread`,
  `ambiguous_thread`, `unreadable_settings`, `unknown_zone` (the saved zone is not known on this
  machine), `unreadable_day` and `internal`. The text of the exception behind one is never returned,
  logged or passed to `debug_log`, since a transcript's path names a folder; an unexpected one is
  logged by its class only.

## Command line

```bash
python -m src.daymap threads [--day YYYY-MM-DD] [--json]
python -m src.daymap scan
python -m src.daymap backfill --days N
python -m src.daymap coverage [--days N] [--json]
python -m src.daymap status          # the settings and the service's last scan
python -m src.daymap enable [--timezone Europe/Madrid]
python -m src.daymap disable
python -m src.daymap open-repo add|remove|list [repository]
```

Each takes `--state <dir>` before the command, as in `python -m src.daymap --state <dir> threads`.
`scan` saves the current day and `backfill` the last N days, the current one included (at most 30);
both refuse while the day map is disabled, and one that was already reading the transcripts when
`disable` ran saves nothing: the save reads the setting again under the lock that `disable` takes,
so no day file is written once `disable` has returned. `coverage` reads the last N days (1 by default, at most 30).
`threads` works while the day map is
disabled; it refuses a state directory that does not exist, and creates the digest key on first use. `enable` saves the machine's zone name (`local_zone()` in `src/schedules/tick.py`), or the
one given with `--timezone`; when the machine has no zone name, it asks for `--timezone`. Windows
has no zone database of its own and none is found there, so on Windows run `pip install tzdata` in
the installation's environment first: without it no zone name, `--timezone` included, can be saved. Commands that write print the state directory and warn when it
holds no `service.json`: a state directory belongs to one installation, and the running service may
use another. `enable` on a disabled day map records the day as `enabled_on`; on an enabled one it
keeps it, so changing the zone never moves `enabled_on` to a later day (above, under a day before
`enabled_on`, for what a change of zone leaves to `backfill`).

## Verification

`tests/test_daymap_transcripts.py` builds every field of the record from the committed rows in
`tests/fixtures/daymap/rows.jsonl`, covers the cases above, plants one string in every text the reader
must drop and checks that it appears nowhere, and checks the day's length across daylight saving.
`tests/test_daymap_store.py` covers the saved days: a round trip after a transcript is deleted, one
scan of three days against three daily scans, the carried status, the carry window, `open-repo
remove`, the kept bounds and retention, `coverage`, and the planted string in no file under the state
directory. `tests/test_daymap_loop.py` covers the service's scan: missed days filled in at the next
tick with a fake clock and the 14-day limit, no transcript opened while the day map is disabled, none
opened by a second tick over unchanged transcripts and the same files as scans without a memory
across the day change, a scan stopped within 1,000 lines that saves nothing, one stopped while its
save waits for the lock, a drain and a resume of the service while a scan runs, a drain before
readiness with and without a resume before it, a shutdown while a scan runs and one before readiness, the status and a status file that
cannot be read, a clock far ahead, a directory named as the newest day, the disabled days left
unsaved after `enable`, the carry kept within 14 days, one reading of the settings per tick, a git
lookup that timed out asked again, and errors that leave only their class in the state directory
and the log. `tests/test_daymap_view.py` covers the day view: a fixture day rendered with its
sections in order and two threads on one pull request linked both ways, a thread's whole record
with its links, a thread last prompted the day before that now has `needs_user` under waiting for
you also at the smallest budget, 60 waiting threads with the 12 most recent listed and the rest
counted by age, the budget's drop order, thread names, the age of the last scan with no transcript
read, the disabled answer and its command, the day and budget forms, the tool's registration, errors
that carry no exception text, a call that changes no file and shows none of the privacy test's
planted text, the header of a day saved before a change of zone or start hour, the disabled and
`not_saved` answers with and without a service and on a machine with no zone name, 400 threads
on one pull request kept as one group, with a thread's links trimmed to its budget, the lines
that share pull requests with a continued thread folded into its continuer's line, a repository
taken off the open list shown by its digest as workspace and as pull request (a day with no readable
key not shown, and no key created), continued threads placed as a walk from each thread places
them, in any order, and the Windows command with `cmd.exe`'s operators quoted and with none given
for an argument or a directory that `cmd.exe` would expand.

# Durable timers

An agent that must come back to something later (a limit that reopens at six, a build that
should be ready in an hour) can set a timer that the shared service keeps. The timer
outlives a restart of the service, a compaction of the chat and the chat itself, and it says
what to do when it fires. Waiting for it costs no tokens.

Timers need the [shared service](shared-mcp-daemon.md). A standalone stdio server answers
`service_unavailable`.

They are the first part of the [watch service design](proposals/watch-service-design.md),
which is why the tools and the store are named after watches. Waiting for events of GitHub
is not part of it yet.

## The four tools

| Tool | What it does |
|---|---|
| `watch_create` | Sets a timer: a `purpose`, and a time as `due_at` (ISO 8601) or `due_in_seconds`. It can name the work map (`task_id`) and the step (`node`) that wait for it, and the chat (`session_id`) |
| `watch_list` | Lists the project's timers, oldest first, by default those that still need somebody |
| `watch_read` | Reads timers by id, with the command that waits again for one that has not fired. With `take` it gives a fired timer to one chat |
| `watch_cancel` | Closes timers, with an optional `note` on what came of them |

`watch_create` with an `operation_id` can be sent again after a lost answer: the same request
returns the timer it made, and another request under that id is refused with
`operation_conflict`.

A `due_at` without an offset is the computer's local time on that date. "Six o'clock on 5
July", set in January, is then six o'clock in summer time; with January's offset written out it
would be seven. Each answer shows the time both ways, as `due_at` in UTC and as `due_local`.

A `purpose` is a note that an agent left. It is not a request of the user, and it permits
nothing: what needs the user's yes still needs it when the timer fires.

## Whose timer it is

A timer belongs to the project of the session that set it. Every session of that project sees
it and can close it; a linked worktree counts as its repository. `session_id` is only a note
about the chat that set it.

- **A renamed or moved project keeps its timers.** They follow the folder itself within one
  disk.
- **A project whose folder is gone** was deleted, moved to another disk or lies on a disk that
  is not connected. Its open timers would be out of everybody's reach, so every other project's
  listing counts them as `lost`. `watch_list` with `state: lost` names them with their old path,
  and any session can read and close them, or set a timer anew where the work goes on.
- **Two chats can be told of one timer.** Before it acts, a chat reads the timer with
  `take: true` and goes on only when the answer says `yours: true`. The timer is then in its
  hands for six hours (`taken_at`, `taken_by`); after that another chat may take it, as the
  first one may be gone.

## The life of a timer

| State | Meaning |
|---|---|
| `waiting` | Its time has not come |
| `fired` | Its time has come, and nobody has closed it. It stays in the default listing until somebody does |
| `handled` | It fired, and `watch_cancel` closed it |
| `cancelled` | `watch_cancel` closed it before its time |

`told_at` is the first time that a chat was told of a fired timer, `notified_at` the time of the
user's notification, and `late_seconds` says how long after its time it fired. A closed timer stays readable for 30
days.

## How a chat wakes up

`watch_create` returns a `wait_command`. The session runs it as a background command, and the
command ends when the timer fires, which wakes the session in clients that report the end of
a background command, such as Claude Code. Its one line names the timer and repeats the
purpose:

```text
Timer 5f0c… fired at 2027-01-05T05:00:02Z (due 2027-01-05T05:00:00Z). Its note: "read the checks of the open pull requests". Take it with watch_read and take=true before you act, and close it with watch_cancel when it is done.
```

`python -m src.watch wait ID...` is the same command, run from the installation. It takes
several ids and ends with the first of them that no longer waits.

| Exit code | Meaning |
|---|---|
| 0 | One of the timers fired or was closed |
| 2 | The arguments are wrong |
| 3 | The service knows no such timer |
| 4 | The service does not answer: for two minutes after a timer's time, or for ten minutes from the start |
| 5 | The process that started the command is gone |

On Windows the command is written for Git Bash and for PowerShell. When the path of the
service's Python holds a space, PowerShell needs `& ` in front of it.

The command asks the service again after an update or a restart, so neither ends the wait.
Without the command a timer still fires, and a session hears of it in one of the ways below.

## What a chat hears without asking

A command that waits ends with its client, and a chat can forget what it set. So two answers
that every chat gets anyway carry a `timers` text when there is something to say:

- **The first activation of a role, and a restore after a compaction.** It names the fired
  timers that no chat has in hand, the first three of them with their notes, and says how many
  timers wait with no command waiting for them.
- **The answer of `log_interaction`, at the end of a turn.** It names a fired timer that nobody
  has been told of yet, once for all chats of the project.

A chat to which the timer does not belong names it to the user and leaves it alone. A client
whose Stop hook logs the turn does not see the second one. A server without the shared service
says nothing.

## When no chat is there

On macOS the service shows the user a notification when a timer fired a minute ago and no chat
has heard of it: with no command waiting, no answer that named it and no chat that took it. It
says what the timer is for and in which project, and names several timers in one notification.
Each timer is notified of once, also when showing it failed. `AGENTS_TIMER_NOTIFICATIONS=0` in
the service's environment turns this off. Other systems show none.

A notification starts nothing. No chat opens by itself.

## When it fires

The service compares the wall clock with the next due time at least every 15 seconds, and
before it answers any call about timers. So a timer fires once in each of these cases:

- **The Mac slept.** It fires within 15 seconds after the Mac wakes.
- **The service was stopped or the computer was off.** It fires when the service starts.
- **The clock was set forward.** It fires at the next look. A clock set back does not take back
  a timer that fired, so a clock that was wrong for a moment can fire timers early.
- **Two processes read the store.** Firing is one transaction, so only one of them fires it.

Nothing runs while the computer sleeps or is off, or while the service is stopped.

## Limits and storage

| Limit | Value |
|---|---|
| How far ahead a timer can be set | 366 days |
| Open timers (waiting or fired) in a project | 50 |
| Waiting timers in the service | 500 |
| Purpose and note | 500 characters, one line |
| Waiting commands | 64 at once |

Timers lie in `watch/watches.sqlite3` in the service's private folder, readable by the user
only. A purpose is stored as it is written, so it must hold no secret. Nothing is sent
anywhere: what a tool answers goes to the client that called it.

The file belongs to one installation on one computer. Another installation folder or another
computer starts without the timers.

`/health` shows `watches`: `state` (`ready`, `failing` while the store cannot be read, or
`unavailable` when it could not be opened), the number of `waiting` and `fired` timers, and
the number of `waits`. A service whose timers are unavailable keeps all its other tools.

# Watch service design

**Status:** proposal of 2026-12-07; the owner decided D1 and D8 on 2026-12-08, and D2 to D7, D9 and D10 await the owner in [Decisions for the owner](#decisions-for-the-owner); of the plan, PR 1 (#878) is implemented as [durable timers](../watches.md), which reach 366 days ahead instead of the 7 days proposed here. A chat also hears of them in the answer to its first activation and to `log_interaction`, without a hook. It condenses a research report of the same day whose source reading was done at `dev` `476305f7`; the source facts cited here were spot-checked at `06a5575a`, the next merge.

## Summary

Today an external event (a pull request merged or closed, a CI run finished, a bot review on a head, CodeRabbit's review window reopening, a cloud run finished) reaches an Agents-Core session only when that session armed a watcher of its own, and the pull request's own state, the cheapest thing to observe, is watched worst. #859 was merged at 20:38Z on 2026-12-07, and an answer at 20:45Z still proposed merging it; the same class of miss was recorded on 2026-11-10, 2026-11-14, 2026-11-15 and 2026-12-06. Hand-written watchers break on their predicates (baselines, pagination, authors, swallowed errors), not on their timing.

The proposal adds a `WatchService` to the shared daemon: a new `src/watch` package with its own SQLite store and four MCP tools, `watch_create`, `watch_list`, `watch_cancel` and `watch_read`. A watch is a level-triggered predicate over a named GitHub read, with an absolute deadline. One sequential poller serves every session, with conditional requests and one request budget per GitHub user; the design study estimates its cost at about 5% of the hourly limit, against 24 to 48% for today's loops (estimates, not measurements). Deadlines are UTC times checked against the wall clock, because the monotonic clock stops while a Mac sleeps. A session learns an outcome from a background waiter whose exit wakes the model, from hook injection on `PostToolUse` and `UserPromptSubmit`, from an `asyncRewake` hook, and from a `watch_resolved` mailbox notification.

The first stage works with today's clients and needs only Agents-Core code. A push from the daemon into a session, MCP Tasks, Channels, GitHub Event Streams and webhooks each need new client or platform support or a public endpoint; webhooks belong to stage 2, on the hosted coordinator the owner plans to run on the owner's own server.

The plan is eight small pull requests. PR 1, 2, 3 and 5 close the #859 class, and PR 4 makes the outcome known deterministically in the middle of an active turn. Of the 19 recorded watcher failures, 13 are covered, 5 partly (F13, F14, F16, F18, F19) and one, F15, a fault of GitHub's own scheduler, is not. The owner decided D1, which credential polls, and D8 on 2026-12-08; eight decisions remain, and the key one is D5, who arms watches.

## Sources and numbering

The research report behind this proposal combined three studies: an inventory of external events and recorded watcher failures, drawn from the session journal, the recorded lessons and the source; a survey of platform documentation and established practice for durable waits; and a design study. Its numbering is kept for cross-reference: event rows R1 to R13 and failures F1 to F19 come from the inventory, and disagreements K1 to K9, decisions D1 to D10 and PR 1 to PR 8 come from the report's synthesis. PR 1 to PR 8 are this plan's pull requests; existing pull requests and issues are written as #859.

Where the synthesis changed the design study, the change is marked as a review correction. None of the corrections is implemented or tested.

Three different things are called a coordinator below: the cooperation coordinator inside the daemon, a coordinating session that directs other sessions, and the hosted coordinator the owner plans for stage 2.

## Problem

### The pull request's own state is watched worst

- 2026-12-07: #859 was merged at 20:38Z, and an answer at 20:45Z still offered it for merging. That turn re-read CodeRabbit, the review threads and #852; nothing watched the state of #859 (F1).
- 2026-11-10: a pull request merged at 06:14Z was worked on for 45 more minutes, because the desktop app's cached `get_status` still showed it open (F3).
- 2026-11-14 and 2026-11-15: #650, #654, #662 and #653 were reported ready after they had been merged (F2).
- 2026-12-06: the step promised after #828 and #831 were merged had no watch, and the owner had to ask for it in #833 (F6).

### Waits are armed by hand, one session at a time

On 2026-12-07, 25 of the 38 journal entries were turns opened by background notifications: 14 bot reviews, 6 CodeRabbit window timers, 4 full-suite CI runs and one timed wake-up. None was opened by a merge or a close. The entries share one flow activation, so they probably come from one session.

The host's own waiting tools (a background command, `Monitor` for at most 30 minutes, `CronCreate` only while the session is open) live and die with the session, deduplicate nothing across sessions and do not share the `gh` request budget.

### Hand-written watchers break on predicates

Between 2026-11-07 and 2026-12-04 the same classes recurred: a deadline counted from arming (F7), a swallowed parse error (F8), a wrong epoch (F9), a baseline read before the request (F10), a predicate that could never become true (F11), a foreign author and a late baseline (F12), and unpaginated reads (F13). The inventory concludes that the cause is structural: every session writes its own watcher.

### The daemon has the parts but no watcher

The daemon already runs asyncio lifespan tasks (`src/daemon/app.py`), a durable mailbox with cursors and tracked requests that carry `expires_at`, reviewer allowance observations with `next_free_at` (`src/cooperation/quota.py`), and agreements with a trigger and a deadline. It has no observer of GitHub or of cloud runs.

A request's expiry materialises only when something reads it: the [cooperation runtime reference](../agent-cooperation/runtime.md) states that no timer is promised when no client is waiting or reading. `cooperation_wait` waits at most 30 seconds inside a turn and never wakes an idle model. At cooperation journal revision 1592, all three agreements were suspended for `heartbeat_overdue`, with their deadlines past and their merge triggers written as free text.

### Schedules are unreliable and costly

The roadmap map's 20-minute cron slots stayed silent for about six hours, and a scheduled scan ran nine hours late; both workflows now also start on events (`.github/workflows/roadmap-map.yml`, `.github/workflows/copilot-review-autodev.yml`).

The hourly cloud autodev runs selected nothing from 12:51Z on 2026-12-06, and that surfaced only at 21:25Z, in the answer to a message from the owner. Every cloud run is a full session, an idle one included; an idle run took 108 seconds.

## Findings that shape the design

The studies disagreed on nine points. Each was settled by reading the source or the documentation, or is marked as open.

- **K1, the request budget.** GitHub's "Rate limits for the REST API" page counts personal access tokens and the GitHub Apps and OAuth apps acting for a user against that user's personal 5,000 requests per hour, while a GitHub App installation access token has its own limit of at least 5,000 and, outside GitHub Enterprise Cloud, at most 12,500 per hour. A dedicated fine-grained token therefore adds no budget; only a GitHub App installation does, which suits the hosted coordinator (D1, D10).
- **K2, which process answers a session.** The plugin starts `src/server.py` over stdio, but with the shared service installed that start hands the session to the Node bridge (`bridge/stdio.mjs`; see `src/startup.py`), so local sessions reach the daemon's tools, as a successful `cooperation_read` during the research confirmed. Cloud sessions without a daemon get a refusal, as cooperation answers `store_unavailable` today.
- **K3, whether the service can wake a session.** Not on today's stack. The daemon serves MCP as stateless JSON (`stateless_http` and `json_response` in `src/daemon/app.py`); MCP's resource-update notification carries only a URI and reaches the model at the client's discretion; the community matrix of MCP clients does not mark MCP Events for Claude Code. MCP Tasks need protocol revision 2026-07-28, which the pinned `mcp==1.30.0` does not speak. Writing into a session's inbox socket would need the session to hand over the socket and its token through a hook, acceptance from a sender that is not the session's child is undocumented, and the desktop app has no way to approve a held message. These stay future options (D8).
- **K4, no long tool call as the wait.** Claude Code's documentation moves a tool call that runs longer than two minutes into the background and returns it as a task notification if the server sends progress. The daemon answers with `json_response` and cannot send progress in the middle of a call (an inference from its settings), Claude Code reaches it through a stdio bridge with a 30-minute idle window, a background task does not survive the session, and a long `POST /mcp` would hold one of the 32 `MAX_INFLIGHT` slots every call shares. Waiting therefore moves into a separate waiter process; inside a turn, waits stay at 20 to 30 seconds (`watch_read`, `cooperation_wait`).
- **K5, which hook carries the asyncRewake waiter.** The only working precedent here is the [thread-status](../thread-status.md) interrupt watcher: a `UserPromptSubmit` hook with `asyncRewake` and a six-hour timeout. It is limited to the desktop app because of what it does (renaming the chat), and to Claude Code 2.1.287 or later because earlier versions woke Claude repeatedly when the hook script was missing. A `Stop` hook would re-arm after every turn, notification turns included, but is untested here. Start from the precedent and measure `Stop` in PR 4.
- **K6, the clock deadlines use.** On macOS, `time.monotonic` and the asyncio loop clock are based on `mach_absolute_time`, which does not advance while the machine sleeps. A deadline is therefore an absolute UTC time in the store, compared with the wall clock on a tick at least every 30 seconds and immediately after a wake or a restart, never a long `asyncio.sleep`. A deadline that passed during sleep first triggers a fresh read of the state.
- **K7, the load estimate's own imprecision.** The design study's 1,410 issued requests per hour assume one hot 10-minute window per target per hour, while its own model has 15 check-run changes per hour; if every change restored the 30-second cadence, more requests would be issued (an inference, not measured). The conclusion stands: only non-304 answers count, their number follows changes rather than polls, and even twice the flow, about 50 requests a minute, stays far below the secondary limit of 900 points a minute. Whether a 304 counts toward the secondary limit is not established.
- **K8, reads for F13.** The broker's `READS` in `src/schedules/broker.py` already include `pull_comments` (`/pulls/{number}/comments`), `issue_events`, `pull_files` and `pull_commits`, so a `pull_comments` target needs no new path. A review thread's resolved flag exists only in GraphQL and stays uncovered.
- **K9, left open.** The Events API's latency is unreconciled (GitHub's documentation gives 30 seconds to 6 hours; a changelog entry of 2025-08-08 says almost immediately), and the design does not depend on it. `ScheduleWakeup`, like `CronCreate` and `/loop`, fires only between turns of an open session and does not catch up on missed runs, according to the documentation; this was not tested.

## Design

### Where it runs

`WatchService` runs inside the daemon, a LaunchAgent with `RunAtLoad` and `KeepAlive` (`src/daemon/service.py`) that already hosts the cooperation coordinator and drains in-flight work before an update. It does not run in autodev's scheduler, which starts once every 300 seconds (`src/schedules/launchagent.py`).

A new package, `src/watch`, holds:

- `models` and `store`: its own SQLite file, `watch/watches.sqlite3` under the service state directory, following the cooperation store (`BEGIN IMMEDIATE`, `synchronous=FULL`, mode 0600);
- `predicates`: a pure `evaluate(predicate, snapshot)` without I/O, so the same code can later run on webhook payloads;
- `poller` and `service`;
- `__main__`: the waiter command.

The tools `watch_create`, `watch_list`, `watch_cancel` and `watch_read` go through a `_watch_call` modelled on `_cooperation_call` in `src/server.py`, and like it they refuse when no daemon serves the call.

Four properties carry the design:

- A target is keyed by its named read and parameters, so three sessions watching one pull request cause one poll.
- A watch belongs to the workspace the call comes from, the only identity the daemon authenticates: a call carries the daemon's bearer token and reaches the workspace registered for its connection, and the daemon cannot see a Claude Code session id. Creation is idempotent on the pair of workspace and `operation_id`: a replay with the same body returns the same watch, and one with another body is refused as a conflict. Callers pass a fresh UUID, except for the merge watch, whose `operation_id` is derived from the repository and the pull request number and which is sent with a fixed body, so a workspace has at most one active merge watch per pull request: a request while that watch is active returns it, a retry and a new arm alike, and any end of the watch (the close, a cancel or `failed`) frees the `operation_id`, so the next request arms a new watch. A retried request therefore never makes a second active watch, and a pull request that is reopened after its close gets a new merge watch at the flow's next step; a new watch on a pull request that is still closed resolves at its first evaluation. Any session of the workspace can read or cancel the workspace's watches: every local client holds the same bearer token, so the daemon has no finer boundary to enforce, and an outcome carries typed fields only.
- A watch resolves once, in one transaction.
- Predicates are level-triggered: they test a state, so a missed poll or a restart loses no change that is still visible at the next read, such as a merge or a close. A change undone between two reads is not seen: a head that moves from A to B and back to A looks unchanged, so `head_changed` reports only a head that differs from the one the watch started with. Catching such a reversal needs a history of pushes, which stage 2's webhooks provide.

### Register, then read

A watch is recorded first, and the current state is read right after; the condition is a state ("the pull request is merged"), not a transition. A source that reports only the changes after a subscription begins misses whatever happened before it, so the first evaluation runs at creation.

For #859, a watch created even after the merge would have fired on its first poll, and at the pull-request cadence of 30 to 120 seconds the merge at 20:38Z would have been known long before the answer at 20:45Z.

### What a watch observes

The predicates come from the design study, checked against the inventory's event rows.

| Predicate | Read | Resolves when | Rows |
|---|---|---|---|
| `pull_request` | `pull` | `merged`, `closed`, `head_changed`, `ready_for_review` or `labels` | R1, R2, R9 |
| `checks` | `check_runs` and `commit_status` by `head_sha` | `completed` or `failed_any` | R3 |
| `workflow_run` | the run by `run_id` | the run is completed | R3 |
| `review` | `pull_reviews` by reviewer and `head_sha`; for CodeRabbit, its own check run | the reviewer is done with that head; a skipped or rate-limited run gives `paused` with `next_free_at` | R4, R5 |
| `labels` | the pull request or issue | the label state matches | R9 |
| `cloud_task_run` | `matching_refs` under a branch prefix | a branch under the prefix appears or moves | R10 |
| `pull_comments` (review correction) | `pull_comments` | a new reply in a review thread | R7 |
| `timer` | none | the deadline passes; an optional guard (review correction) ties it to an open pull request | R12 |

`cloud_task_run` reads branches because a cloud run's own record is reachable only through the `RemoteTrigger` tool inside a session, and from GitHub a run is visible only as the branch it pushes.

`review` and `checks` carry an `after` field (review correction), so that only runs and reviews after the request count.

`READS` has no entry for matching refs or workflow runs today, so those two are new named reads in PR 6; every other target uses an existing one.

Outside the first wave: Copilot review requests (GraphQL only, R6), owner actions such as Pages and secrets (R8), and the health of GitHub's schedules (R11).

### The poller and the request budget

The daemon keeps one budget per GitHub user (unauthenticated reads have their own, described after this list):

- Requests are conditional GETs with `If-None-Match` or `If-Modified-Since`. GitHub's REST best-practices documentation says an authorized conditional request answered 304 does not count against the primary limit; this was not verified live.
- At most 60 requests are issued per minute, one at a time.
- A sliding ceiling of 1,000 non-304 answers per hour persists across restarts.
- Below 1,000 `x-ratelimit-remaining` the cadence slows fourfold; below 250, polling stops until `x-ratelimit-reset`, while timers keep running.
- `retry-after` is honoured with backoff up to 15 minutes, and `x-poll-interval` is honoured.
- The budget never fails a watch; it only slows it, and `watch_list` says why.
- Cadence: 30 seconds for the first 10 minutes after a watch is created or its target changes, then 60 seconds, doubling up to 300 seconds (up to 120 seconds for `pull`).
- The budget is shared with the `gh` CLI and autodev, so the poller reads `x-ratelimit-remaining` from every answer instead of counting only its own requests.

Unauthenticated reads, D1's last fallback, draw on GitHub's separate limit of 60 requests per hour for the originating IP address, not on a user's 5,000, so the thresholds above do not apply to them. They get a budget of their own: at most 4 targets, each polled no more often than every 5 minutes, which is 48 requests an hour, with the rest kept in reserve; every answer counts, because whether a 304 counts against this limit is not established. Below 10 remaining requests polling stops until `x-ratelimit-reset`, timers keep running, and `watch_list` says that the watch runs unauthenticated and at what cadence. The 5-minute interval never delays a deadline read, which follows the deadline rule below.

A GraphQL batch is not a basis: a POST is never conditional, and each poll costs at least one point.

Today `src/schedules/github.py` sends no validator and treats every 3xx answer, 304 included, as a redirect it refuses; PR 2 accepts a 304 only for a request that carried a validator.

### Load estimate

The design study estimates, without measuring, that 10 open pull requests and 3 sessions make 40 targets, with about 1,410 issued and 230 to 270 counted requests per hour: about 5% of 5,000. By the same estimate, today's `scripts/dev/wait_copilot.sh` costs at least 1,200 counted requests per hour on 10 pull requests (24%), and 2,400 (48%) with a coordinating session polling as well.

The weak point is ETag stability, unmeasured for `pull` (GitHub recomputes `mergeable`) and for check runs in progress: counted requests could be 2 to 5 times the estimate. The ceiling bounds that, and PR 3 records 200 and 304 counters per target so that D2 can be revisited with data.

### Deadlines and outcomes

- Every watch has an absolute deadline at most 7 days ahead. That is the bound `MAX_WAIT_SECONDS` in `src/cooperation/quota.py` sets, but that constant caps only a reviewer's stated pause, so PR 1 adds a limit of the watch service's own and validates it. Callers preferably pass `timeout_seconds` (60 to 604,800), which the daemon converts on its own clock; a deadline already past or beyond the cap is refused.
- At the deadline the state is read again first. A predicate whose source dates the event (`merged_at`, `completed_at`, `submitted_at`) fires if that time is no later than the deadline, and otherwise expires with its last observation. A predicate whose source carries no time (`labels`, `head_changed`) fires if the state read at the deadline satisfies it, with an outcome that says the time of the change is unknown, and otherwise expires. The same rule runs after daemon downtime and after the Mac sleeps.
- A deadline read is made at the deadline whatever the target's cadence, and it counts against the budget like any other request. While the budget has stopped polling, it waits for `x-ratelimit-reset` or `retry-after`. A watch without `renew` is then settled by the rule above, with an outcome that says the read came after the deadline; a renewing watch stays armed until that read completes, and then renews or resolves by the renewal rule below.
- A `pull_request` watch until `closed` can be created with `renew`. At its deadline the pull request is read first, as for any watch; if it is still open, the service sets the next deadline 7 days later in the same transaction and records the renewal in `watch_list`, instead of expiring the watch and waking its waiter. If that read finds the pull request merged or closed, the watch resolves with the close whenever it happened, since each period starts where the last one ended, and its outcome carries the close's own time (`merged_at` or `closed_at`); the rule for dated predicates above applies only to watches without `renew`. A renewing watch resolves only on the close, a cancel, `not_found` or `failed`, so the pull request stays watched after the session that armed it has ended, and the next session in the workspace finds the outcome. It counts as one active watch toward D7's limits.
- A timeout is a reason to read again, never proof that nothing happened.
- An outcome's reason is one of the design study's `event`, `deadline`, `superseded`, `blocked_after_deadline` (a bot's window opens only after the deadline), `not_found` and `cancelled`, plus two review corrections: `pr_closed`, which replaces `unreachable` for any close, merge included, and `failed`, after repeated identical errors.
- A `review` watch defaults to 60 minutes (a review correction), against delays of 4 to 22 minutes for CodeRabbit and 2.5 to 4 minutes for Copilot in the inventory's table.

### A closed pull request resolves everything bound to it

Review correction: merging or closing a pull request resolves every watch bound to it (review, checks, labels, and timers with the optional "pull request open" guard) with the reason `pr_closed`. A merge makes every other wait on the pull request moot and must stop its timers: in F4 and F5, review requests went out 27 to 55 minutes after a merge because their guards read the bot and the checks rather than the pull request. In the design study `unreachable` meant only "closed without merging", and a timer had no guard.

### Who arms watches

Review correction: in the design study a session creates its own watches, and the rule that it must do so rests on the model's memory. F1 to F6 all happened because nobody armed a watch, so arming belongs to what a session already executes:

- the `pr-review` flow ([flows/pr-review.md](../../flows/pr-review.md)), when it opens a pull request or starts on an existing one, creates a renewing `pull_request` watch until `closed`, or gets the active one back through the merge watch's derived `operation_id`; on every push it creates `review` and `checks` watches for the new head (the merge watch with PR 5, the other two with PR 6, which brings their predicates);
- autodev creates a `review` watch when a run ends in `waiting_bots`;
- the rule "report a pull request ready to merge only while a merge watch is active" stays as a safeguard.

Arming from a hook on `gh pr create` and `git push` is an alternative to evaluate in PR 4; it is untested. The choice is D5.

### How a session learns the outcome

From the most reliable channel to the most convenient:

1. **Background waiter.** `watch_create` returns an argv such as `python -m src.watch wait <id>` to run with `run_in_background`. The waiter long-polls `GET /watches/wait` on the daemon, outside `/mcp`, under its own limit of 64 waiters and closed on drain, then exits with one line of a fixed template. Any exit of a background command, a crash included, wakes the model.
2. **Hook injection.** A `PostToolUse` hook records watch ids under the Claude Code session id, which the daemon cannot see (an MCP call reaches it with a workspace, not a session id), and adds outcomes to `additionalContext` on later tool calls. Synchronous injection on `UserPromptSubmit` and `SessionStart` delivers them at turn boundaries.
3. **asyncRewake hook.** A hook that exits with code 2 wakes an idle session without the model's involvement.
4. **Mailbox.** A coordinating session and other participants waiting in `cooperation_wait` receive `watch_resolved` notifications (PR 8).
5. **No open session.** An ended session learns nothing, but the outcome is durable, and the next session in the workspace sees it through `watch_list` or the hook.

Review correction, one waiter per session: one waiter covers all of a session's watch ids (`GET /watches/wait` takes several), exits on the first outcome and is restarted once the outcome is handled. A session that replaces a watch for a new head first stops the old waiter with `TaskStop`; otherwise every superseded watch wakes it once, as the per-head watchers on #587 did. The harness resumes the agent when a background command exits, not when it prints, which is why the waiter exits instead of streaming.

Review correction, liveness of the wake channel: the thread-status `asyncRewake` watcher exited silently on every turn for eight days, because by design every path except the wake exits 0, and hooks do not receive `CLAUDE_CODE_EXECPATH`. The waiter and the hook therefore register with the daemon and hold a long-poll, and `watch_list`, `/health` and the `PostToolUse` context show the watches that have no live channel. The background waiter stays the most reliable channel because any exit wakes the model.

### Who is told what

| Event | Told to |
|---|---|
| Merge or close | The session that promised the next step, through its waiter and hooks; every watch and timer of the pull request (`pr_closed`); peers with stacked branches, through their own watches on the base pull request, armed by the flow; a coordinating session, through `watch_resolved` to its participant |
| Head moved | The branch's owner, before its next push (`head_changed`) |
| CI and reviews | The owning session; a spent bot window is published as a quota observation |
| CodeRabbit window open again | The next session in line; the queue itself is not designed, and today it is first come, first served |
| Cloud autodev and the roadmap map | Their own GitHub triggers |

Agreements whose merge trigger is free text are not integrated; that is stage 2.

### Failure handling

- **Errors are not swallowed** (review correction). HTTP and parse errors are counted per target and shown in `watch_list` and `/health`; after several identical errors in a row a watch resolves `failed` and wakes its waiter. The hand-written watcher on #815 failed to parse JSON 80 times, wrote only to stderr and waited 40 minutes after both bots had finished.
- **Authentication and missing objects.** A 401 puts the service into a degraded state; a 404 resolves the watch `not_found`.
- **Budget.** Exhaustion slows watches and never fails them.
- **Restart.** Updates restart the daemon. On start the service reloads active watches and their ETags, so the first polls are conditional again, and evaluates the deadlines that passed during the downtime before letting them expire. A restart of the cooperation coordinator, which gives every active participant a window to reconnect and suspects those that miss it, leaves watches alone, and a suspect participant can still read its notifications (`allow_terminal`).
- **Daemon down.** While the daemon is stopped or updating, nothing is polled; level-triggered predicates and evaluation before expiry recover every change still visible when polling resumes.

### Security

- The GitHub credential is read on each polling cycle from the user's existing `gh` login, else from the environment (D1), is never stored, and never reaches results, outcomes, logs or the store. Waiters and hooks hold only the daemon's bearer token, which local clients already read.
- The client issues only GETs under `/repos/<repository>/` and follows no redirect; targets are named reads, and a session never passes a URL.
- Outcomes carry typed fields only: enums, numbers, times, 40-hex SHAs, and logins of trusted bots matched by numeric id (`trusted_bot` in `src/schedules/gate.py`). Comment text is read only from CodeRabbit's trusted id, through `observed_pause` in `src/cooperation/quota.py`, and the service keeps only its `next_free_at`, `wait_source` and `rule_id`. That helper also applies `WAIT_RULES` rows that any reviewer's wording can match, returns the whole text as `quote` when no row matches, and `pause_observation` publishes that quote; so the service takes a wait only from a row that names CodeRabbit, treats any other match or no match as the default backoff, never stores the quote, and publishes its quota observations with a fixed evidence template of its own (the check run, the head and the rule) instead of `pause_observation`. The waiter's line and the hook's context follow a fixed template without the creator's note.
- A predicate's repository must match a GitHub remote of the registered workspace. Limits: 50 active watches per workspace, 200 per daemon and 100 targets (D7).

## Today's clients and new client support

### Works today with Agents-Core code only

- Polling GitHub's REST API with conditional requests.
- The background waiter through `run_in_background`: documented, and confirmed in practice by the 25 of 38 turns on 2026-12-07 that background notifications opened.
- `PostToolUse` hooks answering with `additionalContext`: hooks of this kind are already installed.
- `asyncRewake` with exit code 2: a working precedent in the desktop app on Claude Code 2.1.287 or later, with the caveat of F19.
- `cooperation_wait` for up to 30 seconds inside a turn.
- Notifying the owner with `osascript`, as autodev does (`src/schedules/report.py`).
- `PushNotification`, when the model chooses to send one.
- `CronCreate` and `ScheduleWakeup` exist, but neither is a durable deadline.

### Documented but not verified here

- Synchronous injection on `UserPromptSubmit` and `SessionStart`.
- `asyncRewake` in the CLI and on `Stop`.
- A plugin monitor: a background command for the whole session whose output reaches Claude as notifications, in interactive sessions only; untested in the desktop app.
- A cloud task started by a GitHub event, through the Claude GitHub App or `RemoteTrigger`'s `create_webhook_trigger`; events beyond the hourly limits are dropped, and the journal shows no use of it.
- Continuing a closed session headless with `claude -p --resume` and its session id.

### Needs new client or platform support

- **Push from the daemon over MCP**: impossible on stateless JSON HTTP, and Claude Code does not support MCP Events.
- **MCP Tasks**, where an idle Claude picks up a task's result by itself: Claude Code supports them from 2.1.304, but the server would need `mcp` 2.x and protocol revision 2026-07-28 instead of the pinned `mcp==1.30.0`; they do not work with `-p` or in cloud tasks, and they exclude Channels on the same connection.
- **Channels**: a research preview behind launch flags, without delivery confirmation.
- **GitHub Event Streams**: a preview behind a waitlist that needs `gh` 2.105.0 or later (the installed `gh` was 2.102.0), has no replay, and keeps a subscription for 24 hours.
- **Webhooks**: need a public HTTPS receiver. Forwarding to the Mac is for development only, and GitHub's documentation rules out a development forwarding proxy in production, so the receiver is the owner's planned hosted coordinator.
- **A session's inbox socket written by the daemon**: whether it accepts a sender that is not the session's child is undocumented.

Only Claude Code was researched. The delivery channels above are Claude Code's; the watches themselves live in the daemon and are probably usable by any client that reaches it (Codex, Cursor, Antigravity), but that was not checked.

## Failure coverage

| Failure | What happened | Covered by | Coverage |
|---|---|---|---|
| F1 | #859 offered for merging seven minutes after its merge | A renewing `pull_request` watch until `closed`, armed by the flow when it opens a pull request or starts on one (PR 5) and kept by the service until the close (PR 3); injection on `PostToolUse` and `UserPromptSubmit` before the answer is composed (PR 4); the waiter for an idle session (PR 1); the first evaluation at creation also catches a merge that already happened | Covered |
| F2 | Loops polled checks, CI and threads but not the pull request (#650, #654, #662, #653) | Every pull-request target includes `pull` (state, `merged_at`, head), and `pr_closed` resolves all of the pull request's watches | Covered |
| F3 | The desktop app's cached `get_status` showed a merged pull request open for 45 minutes | The daemon reads GitHub itself, not the host's cache | Covered |
| F4 | A watcher with no exit on close spent a CodeRabbit attempt 45 minutes after #686 merged | A `review` watch resolves `pr_closed`; watches only observe and request nothing, and the woken session that makes a request already sees the merge | Covered |
| F5 | Timer-driven requests on #604 and #663, 27 and 55 minutes after their merges | A `timer` with the "pull request open" guard resolves `pr_closed` | Covered |
| F6 | The step promised after #828 and #831 merged had no watch | Automatic arming in the flow (PR 5) and the merge-watch rule; the promising session holds the watch and its waiter | Covered, given D5 |
| F7 | #651's watcher deadline, counted from arming, fell 32 seconds after the request; the round came 22 minutes later | An absolute deadline, shown in `watch_list` and set from the expected action; a fresh read at the deadline; a level predicate also sees a late round from a new watch; a 60-minute default for reviews | Covered |
| F8 | A swallowed parse error on #815 | One tested reader in the daemon, error counters in `watch_list` and `/health`, the `failed` outcome | Covered (review correction) |
| F9 | An epoch constant a year off on #587 | `timeout_seconds` converted on the daemon's clock; a past deadline is refused | Covered |
| F10 | #624's watcher read the skipped check from before the request | A skipped or rate-limited run gives `paused`, not an outcome; the `after` field counts only runs and reviews after the request | Covered |
| F11 | An incremental CodeRabbit review's `commit_id` differs from the head; a watcher fired on an acknowledgement comment; detection by body length cost 52 minutes on #541 | CodeRabbit is done when its own check run is, not on a review's `commit_id`; predicates use no comments except the `WAIT_RULES` window from the trusted id, and never body length; Copilot's `commit_id` behaviour is pinned with fixtures from #554, #635 and #541 | Covered |
| F12 | The owner's reply on #604 counted as a bot review; a late baseline | `trusted_bot` by login and numeric id; level predicates need no baseline | Covered |
| F13 | (a) Unpaginated reviews hid Copilot on #614 and #729; (b) `gh pr view` missed Copilot review requests on #749 and #750; (c) bot replies in resolved threads on #735 went unanswered until the merge | (a) One shared reader whose pagination is pinned by a test; (b) the design waits for the review, not the request, and review requests (GraphQL only) are not covered; (c) the `pull_comments` target, while the resolved flag (GraphQL only) is not covered | Partly |
| F14 | Models of CodeRabbit's window went stale; a head pushed into a closed window (#655) was never reviewed by itself; #714 went without review | An observed `next_free_at` from the trusted check or comment replaces the models; a head pushed into a closed window gets `paused` and a timer on `next_free_at`, after which the session asks for the review itself; one source, so no estimate passes between sessions. Ordering between sessions is not covered: #714 could lose the window again, and a queue in cooperation is outside this plan | Partly |
| F15 | GitHub's cron slots stayed silent for hours | GitHub's scheduler failed, not Agents-Core's polling, and the event triggers in `roadmap-map.yml` and `copilot-review-autodev.yml` already work around it; a predicate "an expected workflow run by a deadline" can come later | Not covered |
| F16 | Hourly cloud runs selected nothing for hours unnoticed; cloud sessions cannot reach the cooperation coordinator | `labels` sees the `autodev:*` label state and `cloud_task_run` the branches of cloud runs; a run that selected nothing leaves no trace on GitHub, and cloud sessions get `store_unavailable`. Full coverage needs cloud runs that report to the hosted coordinator (stage 2) | Partly |
| F17 | Auto-fix did not follow the next pull request (#610); enabling it mid-PR replayed 36 comments; one session held 8 watchers on #614 | Watches armed by the flow on every pull request; predicates with `after` do not replay old items; one target per pull request for all sessions. Auto-fix itself belongs to the host and is outside the plan | Covered in Agents-Core's part |
| F18 | Another session's push to #610's branch; a held commit lost when #594 merged | `head_changed` catches the push while the head still differs at the next read; the lost commit is only detected (the session learns of the merge and moves the commit), not prevented, because the owner merges at any time | Partly |
| F19 | (a) The `asyncRewake` watcher silently dead for eight days; (b) a `pgrep` wait loop matched itself; (c) a watcher per superseded head woke the session with stale reports | (a) Liveness registration and a list of watches with no live channel, while `asyncRewake`'s silent-exit class remains; (b) one waiter command replaces hand-written loops; (c) `superseded`, `TaskStop` and outcomes coalesced within 30 seconds | Partly |

Totals: 13 covered, 5 partly (F13, F14, F16, F18, F19), 1 not covered (F15).

## Plan

Each pull request adds a module or a method and edits only the places its scope names, including places in `src/daemon`, `src/cooperation` and `src/schedules`; none of them rewrites one of those subsystems. Moving to `mcp` 2.x would rewrite the transport and is deferred (D8). Commits and pull request descriptions name no outside project whose practice the design borrows.

PR 1 and PR 2 are independent; PR 3 needs both; PR 4 and PR 5 follow PR 3 in either order; PR 6 follows them, and PR 7 follows PR 6. PR 8 can land at any point after PR 1. PR 1, 2, 3 and 5 close the #859 class; PR 4 makes the outcome known deterministically in the middle of an active turn.

| PR | Title | After |
|---|---|---|
| 1 | `feat(watch): durable watches, timers and the waiter` | none |
| 2 | `feat(schedules): conditional requests in the GitHub client` | none |
| 3 | `feat(watch): pull-request predicates on a shared budget` | 1, 2 |
| 4 | `feat(hooks): watch hooks for Claude Code` | 3 |
| 5 | `feat(flows): arm watches from pr-review` | 3 |
| 6 | `feat(watch): checks, review, labels, workflow and cloud predicates` | 4, 5 |
| 7 | `feat(schedules): autodev and reviewer windows on watches` | 6 |
| 8 | `feat(cooperation): watch_resolved notifications` | 1 |

### PR 1: durable watches, timers and the waiter

Scope: `src/watch` (`models`, `store`, `service`, `__main__`); the four tools in `src/server.py`; the service's lifecycle, `/health` and `GET /watches/wait` in `src/daemon/app.py`; `docs/mcp-tools.md` and a new `docs/watches.md`. Only the `timer` predicate; UTC deadlines with a wall-clock tick; a waiter over several ids.

Tests: a fake clock fires at the deadline; a wall-clock jump with no monotonic progress (sleep) fires exactly once; a deadline passed during downtime resolves once at start; an `operation_id` replay and conflict within one workspace, and the same `operation_id` in another workspace makes another watch; a request while the merge watch is active returns it, and any end of the watch (the close, a cancel or `failed`) frees its `operation_id`, so a reopened pull request gets a new merge watch; cancel; cursor pagination; the waiter's exit codes and template; `/watches/wait` takes no `MAX_INFLIGHT` slot and closes on drain; a refusal without the daemon; a deadline in the past or beyond 7 days is refused.

Value on its own: durable timers that survive a restart and wake an idle session.

### PR 2: conditional requests in the GitHub client

Scope: `src/schedules/github.py` sends `If-None-Match` or `If-Modified-Since` from the target's cache and accepts 304 as "not modified" only when it sent a validator (today any 3xx is a refused redirect); it exposes `x-ratelimit-remaining`, `x-ratelimit-reset`, `retry-after` and `x-poll-interval`, and uses a shorter timeout for polling. The gate and the broker send no validators and behave as before.

Tests on a fake `Transport`: a 304 with a validator is "not modified"; a 304 without one is still an error; the headers are parsed; the existing gate and broker tests stay green.

### PR 3: pull-request predicates on a shared budget

Scope: `src/watch/poller.py` and `src/watch/predicates.py`; the `pull` target; `pull_request` (`merged`, `closed`, `head_changed`, `ready_for_review`, `labels`), with `renew` for a watch until `closed`; `pr_closed` for all of a pull request's watches; the timer guard; the first evaluation at creation; the budget and cadence; the repository check against the workspace's remotes; the credential chain of D1 (`gh auth token`, then `GH_TOKEN` or `GITHUB_TOKEN`, then unauthenticated reads of public repositories); errors and `failed`; per-target 200 and 304 counters.

Tests: a 304 does not count against the ceiling; the ceiling stretches the cadence; `retry-after` pauses all polling; a 404 gives `not_found`; watches of three workspaces share one target; a restart stays conditional; the rule "event no later than the deadline", and an undated predicate that holds at the deadline fires; a deadline read during a budget stop waits for the reset and says it came late; a renewing watch whose deadline passes with the pull request open moves its deadline in one transaction, wakes no waiter, and resolves on a later close, a restart in between included; a close found only after a renewal deadline, after downtime, still resolves it with the close and the close's own time; a renewing watch whose deadline read waits for a budget stop stays armed and then renews or resolves; a merge before the watch exists fires at once (F1); a merge closes the timer and the other watches (F4, F5); `head_changed` (F18); malformed JSON gives `failed` (F8); a hostile title and labels never reach the outcome.

### PR 4: watch hooks for Claude Code

Scope: `scripts/watch_hook.py`, standard library only: a `PostToolUse` recorder and reporter, synchronous injection on `UserPromptSubmit` and `SessionStart`, an `asyncRewake` waiter modelled on `scripts/thread_status_interrupt.py`, and liveness registration; opt-in installation in `scripts/install_client_hooks.py` and removal in `src/uninstall.py`; a measurement of the `Stop` variant and of a plugin monitor.

Tests: payload parsing; ids per session; one wake per outcome; the fixed template; the version and desktop gate; a hook environment without `CLAUDE_CODE_EXECPATH` (the F19 regression); a silent exit shows up through liveness.

### PR 5: arm watches from pr-review

Scope: `flows/pr-review.md`, when it opens a pull request or starts on an existing one, creates a renewing `pull_request` watch until `closed` with the merge watch's derived `operation_id`, which returns the active watch when there is one, and starts the waiter; before reporting "ready to merge" it requires an active merge watch. `scripts/dev/wait_copilot.sh`, `scripts/dev/watch_new_branch.sh` and `scripts/dev/watch_github_run.py` are described as equivalents of `watch_create`.

PR 5 arms only the `pull_request` watch, the one predicate PR 3 provides; the flow's `review` and `checks` watches on every push come with PR 6, so the flow never arms a predicate the service cannot evaluate.

Tests: `scripts/check_docs.py`, and a text test that the flow arms the merge watch with the derived `operation_id` both when it opens a pull request and when it starts on an existing one.

### PR 6: checks, review, labels, workflow and cloud predicates

Scope: the targets `check_runs`, `commit_status`, `pull_reviews`, `pull_comments`, `issue_comments`, `matching_refs` and `workflow_run`; `review` with `paused` and `next_free_at`, the `after` field, `trusted_bot` and `reviewer_identity`; `cloud_task_run`; in `flows/pr-review.md`, the `review` and `checks` watches for each pushed head.

Tests on recorded fixtures of the inventory's cases: a skipped check before the request (F10); an incremental CodeRabbit review (F11); the owner's reply is not a review (F12); Copilot on the second page (F13); a new bot reply in `pull_comments` (F13); the window is read only from the trusted id; a CodeRabbit comment that only a generic row matches, or none, gives the default backoff; hostile comments never reach the outcome, the store or a published quota observation; a text test that the flow arms `review` and `checks` watches on every push.

### PR 7: autodev and reviewer windows on watches

Scope: `src/schedules/sequence.py` registers a `review` watch when a run ends in `waiting_bots`, and `src/schedules/tick.py` treats its resolution as due; a trusted CodeRabbit window puts the reviews target to sleep until one minute before `next_free_at`, and yields `blocked_after_deadline` when the window opens after the deadline.

Tests: a resolved watch makes the tick due; the `next_attempt` clamp is preserved; a window after the deadline gives `blocked_after_deadline`.

### PR 8: watch_resolved notifications

Scope: a new kind in the closed `Literal` of `MailboxNotification` (`src/cooperation/models.py`, which today allows `message_received`, `message_acknowledged` and `request_updated`); one delivery method in `src/cooperation/service.py` that writes a row as `Mailbox._notify` does and calls `mailbox_notifier.notify`; an outbox for watches, where, with the separate store D3 recommends, no transaction spans the mailbox row and the outbox flag: instead a `watch_resolved` notification carries the watch's id as its `message_id`, and the delivery method writes it only when the recipient has no notification of that kind with that `message_id` yet, so a delivery replayed after a crash between the row and the flag changes nothing; `docs/agent-cooperation/schemas.json`, regenerated from `json_schemas()`, which `tests/test_cooperation_models.py` compares with that export exactly; `docs/agent-cooperation/runtime.md`, whose "no timer is promised" then names the watch service.

Tests: the stored schema export equals `json_schemas()` with the new kind; a waiting `cooperation_wait` returns on resolution; delivery to a suspect participant; a crash injected after the mailbox row and before the outbox flag, then the replayed delivery, leaves one notification; no capability is stored.

### Stage 2: webhooks at the hosted coordinator

Stage 2 follows the hosted coordinator on the owner's own server and gets a design document of its own. The hosted coordinator receives repository or GitHub App webhooks: it checks `X-Hub-Signature-256`, answers 2xx within 10 seconds, queues, deduplicates by `X-GitHub-Delivery`, and redelivers failed deliveries within GitHub's 3-day window, because GitHub does not retry by itself. It runs the same pure predicates and keeps an append-only journal.

The local daemon fetches outcomes by cursor over an outgoing connection, so no port opens on the Mac, and local polling stays as the fallback. Cloud sessions create their watches at the hosted coordinator, and cloud runs report to it themselves; agreement triggers become predicates; GitHub Event Streams may serve as an optional accelerator on the Mac.

Tests: a wrong HMAC is refused; a duplicate `X-GitHub-Delivery` is ignored; redelivery within 3 days; a truncated cursor leads to a fresh read of the state; an unreachable hosted coordinator turns local polling on.

Nothing is deployed to the owner's server without the owner's explicit go.

## Decisions for the owner

D1 and D8 are decided; the other eight are pending, each with the recommended option first.

- **D1, the polling credential (decided 2026-12-08).** No token of its own, so that anyone starts at once. The service reads the user's existing GitHub CLI login with `gh auth token` on each polling cycle and never stores it; without `gh`, it uses `GH_TOKEN` or `GITHUB_TOKEN` from the environment; without either, it reads public repositories unauthenticated under a small watch cap and says once that private repositories need `gh auth login`. A dedicated read-only token stays an option, not a requirement. The `gh` login shares the user's 5,000 requests per hour with everything else the user runs, so conditional requests and the shared budget (D2) are required. Stage 2 moves polling to a GitHub App at the hosted coordinator, with a budget of its own and webhooks, and no token on the user's machine.
- **D2, budget numbers (pending).** Recommended: the design study's starting values: a ceiling of 1,000 non-304 answers per hour, a reserve of 1,000 remaining requests, at most 60 requests issued per minute, and a cadence of 30 seconds, then 60 to 300 seconds; revisit after a week of PR 3's 200 and 304 counters.
- **D3, storage (pending).** Recommended: a separate `watches.sqlite3` and a service enabled by default, so watches work without `AGENTS_COOPERATION_ENABLED` and can move to the hosted coordinator with no foreign keys to cooperation's repository records. Alternative: tables in the cooperation journal behind its flag.
- **D4, mailbox delivery (pending).** Recommended: a new `watch_resolved` notification kind, an addition to a closed schema whose readers' compatibility PR 8 checks. Alternative: a message to oneself with a body, which changes no schema but makes the recipient its own sender.
- **D5, who arms watches (pending).** Recommended: automatic arming by the `pr-review` flow and autodev, plus the rule "ready to merge only while a merge watch is active". Alternatives: the rule alone, which leaves the F1 to F6 class on the model's memory; or arming from a hook on `gh pr create` and `git push`, untested and to be evaluated in PR 4.
- **D6, hooks and turns without a prompt (pending).** Recommended: opt-in for the first week, then on by default if that week supports it; `asyncRewake` may start a turn without a prompt only with outcomes coalesced over 30 seconds and a per-session limit on wakes, because every turn costs tokens and may interrupt the owner.
- **D7, scope and limits (pending).** Recommended: only GitHub remotes of the registered workspace; 50 active watches per workspace, 200 per daemon, 100 targets; deadlines at most 7 days ahead; an allowlist once the hosted coordinator exists.
- **D8, platform wake paths (decided 2026-12-08 as recommended).** Do not move to `mcp` 2.x for MCP Tasks now (a transport rewrite rather than an addition, which excludes Channels on the connection and does not work with `-p` or in the cloud), and do not build on Channels (a preview behind launch flags); revisit after PR 4's telemetry. GitHub Event Streams: optionally join the waitlist and update `gh` to 2.105.0 or later, but connect them only as an accelerator after PR 3 and never as the source of truth.
- **D9, when no session is open (pending).** Recommended: for watches flagged `notify_owner`, notify the owner with `osascript`, as autodev does, when the outcome has no live channel. Not now: headless resumption with `claude -p --resume` and cloud tasks started by GitHub events, which are autonomous turns with their own cost and permissions and need a decision of their own.
- **D10, the cloud (pending; the owner returns to it after the watch-service conclusions, and asked on 2026-12-08 that watches work from cloud sessions too, see #886 and #887).** Recommended: the hosted coordinator with webhooks as stage 2's main path and local polling as the fallback; cloud tasks started by GitHub events only for reactions that run in the cloud anyway.

## Risks

- Waking depends on a live session: the waiter dies with it, `asyncRewake` is bounded by the hook timeout and verified only in the desktop app on Claude Code 2.1.287 or later, and `Monitor` lasts at most 30 minutes.
- The budget is shared with interactive `gh` and autodev, and ETag stability is unmeasured: counted requests may be 2 to 5 times the estimate, which the ceiling bounds.
- Prompt injection through GitHub text, answered by typed fields and fixed templates.
- The daemon is a single point of failure: nothing is polled while it is down or updating; level-triggered predicates and evaluation before expiry recover every change still visible when polling resumes, not a head that moved and came back.
- SQLite contention between the poller and tool calls, kept small with short `BEGIN IMMEDIATE` transactions.
- The credential comes from `gh` or the environment, so it works wherever `gh` runs; with neither, only public repositories and timers work.
- Every wake is a turn and costs tokens, which coalescing and a wake limit bound.
- A deadline the model types may be wrong, which `timeout_seconds` reduces.
- The `asyncRewake` channel can fail silently (F19), which liveness registration exposes.
- Claude Code before 2.1.287 woke Claude repeatedly when an `asyncRewake` script was missing, which a version gate prevents.
- Preview platforms (GitHub Event Streams, Channels) may change without notice.

## Unverified assumptions

These are marked and not presented as fact:

- That a 304 answer to an authorized conditional request does not count against the primary limit: documented, not verified live. An unauthenticated test did spend a request, which is consistent with the documented condition.
- Whether a 304 counts toward the secondary limit.
- Whether the account is admitted to GitHub Event Streams, and how they count against the limits.
- Claude Code's wake paths, verified only from its documentation except the `asyncRewake` precedent in the desktop app; `asyncRewake` in the CLI.
- Whether Claude Code sends a progress token.
- Whether a session's inbox socket accepts a sender that is not its child.
- Whether Auto-fix reports merges.
- The design study's estimate: its change frequencies, and, from its memory, that review and comment lists come oldest first, that a 304 carries the rate-limit headers and that `gh pr view` uses GraphQL; also its pagination by the last page through `rel=last`, which needs a test (today's client follows `rel="next"`).
- Whether unauthenticated conditional requests answered with 304 count against the unauthenticated hourly limit.
- The Events API's latency.

## Limits of the research

- All three studies completed. The inventory sampled the journal (17 `read_history` calls) without transcripts or the GitHub API, and took its waiting figures from the journal and the recorded lessons; the bot delays (CodeRabbit 4 to 22 minutes, Copilot 2.5 to 4) come from its table without sources.
- The survey read documentation only: no wake path was run, some pages were read through a summarising fetch, and clients other than Claude Code were not researched.
- The design study ran nothing and assumed change frequencies.
- The review corrections (`pr_closed`, the timer guard, `after`, `failed`, the `pull_comments` target, automatic arming, channel liveness, one waiter per session, the wall-clock tick, the smaller pull requests) are conclusions from the studies' evidence and are neither implemented nor tested; the 60-minute review default is a proposal.

# Development roadmap, December 2026 to February 2030

**Status:** plan, 2026-12-04, re-planned on 2026-12-22 from the throughput measured that day. The first date is the snapshot the [roadmap map](roadmap-map.md) reads closed issues from: the 263 issues open on it keep their themes, and the 117 issues filed since then are added. W0 has ended and W1 is under way; every later wave is a plan, not a commitment. The counts go stale as issues are filed and closed, so re-run the roadmap workflow at the end of each wave rather than editing the numbers in place. Current behaviour of everything named here is documented in the [documentation map](README.md).

Issues are filed about seven times as fast as they are closed: 32 to 35 work items a week against 4.6 to 5.0 closed, so the open backlog grows by about 28 to 30 a week, and in the 18 days since the snapshot it grew by 95 work items, about 37 a week. No date below means that the backlog will be finished, which makes the order of the themes, not their completeness, the decision worth making.

Every open issue of this repository that is not a close report has a theme, a wave and a priority level. Nothing is deferred out of the plan: a low level is a place in the queue and a date, not a refusal. The dates follow the measured throughput, so they say when work would start at the current rate, not how much each theme matters.

## What the numbers say

| Measurement | Value | How it was taken |
|---|---|---|
| Open issues | 263 on 2026-12-04; 372 on 2026-12-22 | `gh issue list --state open --limit 1000`, not counting the 28 open close reports, which the map never places; 14 of the 372 are risk issues |
| Closed per week | 4.6 to 5.0 | 37 closed in the 8 weeks from 2026-10-27 to 2026-12-22, 20 of them in the last 4; closures come in bursts, because GitHub closes an issue by keyword only when its change reaches `main` |
| Delivered into `dev` per week | 4.6 to 6.0 | issues that a pull request merged into `dev` closes by keyword or branch, by the map's own link rules: 37 in the 8 weeks, 24 in the last 4 |
| Filed per week | 32 to 35 work items | 257 in the 8 weeks and 140 in the last 4, counted before #1029 and #1031 were filed on 2026-12-22, not counting the 28 close reports and 14 risk issues filed in the same weeks |
| Pull requests merged into `dev` per week | 21.8 to 24.5 | 174 in the 8 weeks, 98 in the last 4 |
| Release cadence | 1 to 17 days | promotions to `main` on 2026-10-27, 10-28, 11-11, 11-14, 11-15, 12-02, 12-06 and 12-08; none in the 14 days since |
| Delivered work the map had planned | 6 of 14 | of the 14 issues delivered into `dev` since the snapshot, 6 were in the map and 8 were filed after it |
| Planned rate of this map | 2.3 per week | half of the 4.6 lower bound, keeping the other half for bugs and new work, because 8 of the 14 deliveries since the snapshot were new work; the map's own issues moved at that rate too, 6 in the 18 days since the snapshot |

The first map planned at 3.6 a week and kept a quarter of each wave in reserve. In its W1 the cooperation work it planned delivered 1 of 12 issues in the first 15 days, while new work took most of the capacity, so this map keeps half instead. At that rate the waves below end in February 2030; at the first map's quarter reserve, 3.5 a week, the same waves would end in January 2029, counted in whole weeks per wave as the table below counts them, which holds only if new work waits for the next re-plan.

## Waves

| Wave | Level | Dates | Theme | Issues |
|---|---|---|---|---|
| W0 | High | 2026-12-04 to 2026-12-12 | hygiene across themes | 8 |
| W1 | High | 2026-12-07 to 2027-03-07 | Cooperation between sessions, Day map, Self-development console, Results that hold up | 28 |
| W2 | High | 2027-03-08 to 2027-05-09 | Watches and the review round cap | 19 |
| W3 | High | 2027-05-10 to 2027-06-20 | Search and actuality dates | 12 |
| W4 | High | 2027-06-21 to 2027-08-01 | Instructions that fire | 13 |
| W5 | High | 2027-08-02 to 2027-09-12 | Session lifecycle tooling | 13 |
| W6 | Medium | 2027-09-13 to 2028-07-16 | remainders of W1 to W5 | 99 |
| W7 | Medium | 2028-07-17 to 2029-02-04 | MCP proxy, Peer delegation (/2), Review lenses | 65 |
| W8 | Low | 2029-02-05 to 2029-06-17 | Runtime and memory follow-ups, Evals and measurement | 42 |
| W9 | Low | 2029-06-18 to 2030-02-24 | Autodev and flow execution, Instruction guard and hardening, Platform and distribution | 81 |
| | | | **Total** | **380** |

### W0 — Hygiene (level high)

2026-12-04 to 2026-12-12, 8 issues planned.

Close what is already done and take the noise out of the checks: while tests fail because the suite shares a machine and no workflow runs the whole directory, a green run in any later wave means nothing.

By 2026-12-22 six of the eight were closed; #539 waits in the queue and #666 is blocked, and both keep their place here.

Lead issues:

- #640 — Prepared packages: state the per-list item limit so research results do not fail with array_too_large
- #620 — cooperation: acquire after a user-decision pause demands recover although the participant holds no claims
- #539 — Cooperation: a parent's claims lapse while it waits for background workers
- #790 — The work-map fold test asserts wall-clock time, so it fails when the suite shares a machine
- #796 — Cooperation notification tests: the wait window expires during setup, so an empty page reads as a lost wakeup
- #666 — Tests: test_installer_oneliner sync-variables test is flaky in a full run
- #180 — Tests: test_model_migration.py reloads src.engine.config and undoes the conftest data isolation
- #410 — CI: run the complete pytest suite for dev and release pull requests

### W1 — Work in flight (level high)

2026-12-07 to 2027-03-07, 28 issues planned, 52 carried into W6.

W1 began on 2026-12-07, eight days before the first map's date, and most of what moved in it was new: of the 11 issues delivered into `dev` since that day, 4 were in the map. So this wave holds the work in flight instead of the work once planned: its 28 planned issues are the ones already delivered or carrying an autodev label, the labels the cloud pipeline takes its next task from. The rest of its four themes, mostly risk issues, follow-ups and the later phases of #908, carries into W6.

- The day map reaches every thread of every day. Three of its eight slices (#916 to #918) are in the self-development stack and land in order, #916 first; the other five are labelled next or blocked.
- Cooperation between sessions was W1's whole plan: #782 is in `dev`, #633 in review and #797 next. Phase 5 of #908 (#900, #901) makes its effort L.
- The self-development console touches every pull request of the pipeline, and #969 publishes it from `dev` first.
- Results that hold up reaches every delegated stage: the rules #937 to #939 are in `dev`, and the worker-package and work-map slices #998 to #1001 and #1004 are labelled next or ready.

Lead issues:

- #916 — Day map: save each day in closed-schema files
- #917 — Day map: the service scans by itself and fills in missed days
- #918 — Day map: day_view shows the day's threads, what waits for the user and the links
- #969 — Roadmap map: publish the console from dev, not only from main
- #633 — cooperation: the protocol never says how to find a recipient_id, so two sessions each reported no channel
- #797 — cooperation_apply: expected_revision is a global journal revision, so acquire and checkpoint fail repeatedly while other sessions write
- #998 — Worker packages: pin the parent's supported claims as known facts, and record a worker's contradiction
- #1000 — workmap_view: show how much of a map's outcome rests on the parent's own judgement

### W2 — Watches and the review round cap (level high)

2027-03-08 to 2027-05-09, 19 issues planned, 1 carried into W6.

First after W0 in the owner's order of 2026-12-08: the watch service and the round cap, then search, then the cloud coordinator. Both remove a cost that every pull request pays today: a session polls for checks, reviews and the owner's merge, and the interactive review cycle has no round limit while the bot reviewers' allowance is shared; #908 records 5 to 14 bot rounds per pull request. They reach every pull request and every session that waits for one, effort L. #887 needs the hosted coordinator, which has no issue yet, so it carries into W6.

Lead issues:

- #888 — Watch service: external events known to sessions on the Mac and in the cloud
- #878 — watch: durable watches, timers and the waiter
- #880 — watch: pull-request predicates on a shared request budget
- #882 — flows: pr-review arms watches on open and on every push
- #889 — Keep the dev → main promotion PR out of automatic CodeRabbit review
- #890 — pr-review: end the interactive cycle on a below-medium round and on a repeated finding class
- #892 — Count CodeRabbit review events in code and push review-worthy heads only into a safe slot

### W3 — Search and actuality dates (level high)

2027-05-10 to 2027-06-20, 12 issues planned.

Processes enter this wave ahead of search at the re-plan after their issues are filed, as the owner decided on 2026-12-22. Search is second in the owner's order of 2026-12-08, with the eval set first (#866): a search that nobody measures cannot be tuned. It reaches every session that reads the history, shared memory or claims, effort L. The cloud coordinator, third in that order, has no issue yet; it starts with a design document and enters the map at the re-plan after it is filed.

Lead issues:

- #877 — Search and actuality dates: one search across stores, and dates the model can reason with
- #866 — evals: a search eval set and CI gate for read_history, read_shared_memory and claim_lookup
- #867 — read_history, read_shared_memory, claim_lookup: honour since and until in every mode and date every row
- #870 — search: a read-only search tool over history and shared memory (src/search)
- #875 — claims: actuality fields and supersedes

### W4 — Instructions that fire (level high)

2027-06-21 to 2027-08-01, 13 issues planned, 18 carried into W6.

The rules exist but do not fire: the claims store has no trigger, and an installed flow is not consulted until the user names it aloud. Four issues filed since the snapshot join the theme: the protocol hook pack (#928), a decision kept as a dated quote (#957), what `query` holds in a turn nobody typed (#974) and one rule for the closing question (#1005).

Lead issues:

- #739 — Protocol: no trigger for claim_lookup and claim_record
- #679 — Protocol: an installed flow that covers the task is never consulted, because the trigger is "the user names a flow"
- #738 — Protocol: no trigger tells a session to propose save_flow when it repeats a procedure
- #803 — Protocol: the host's closing box can be off screen, so the turn's one question reaches nobody
- #515 — Instruction windows: carry the rules moved out of the 4,096 window on per-activation surfaces
- #516 — Instruction pointers: read the Codex document limit, check worktree sessions, PowerShell commands
- #615 — Persona restore after compaction re-enriches skills from the current request; a short confirmation drops domain skills

### W5 — Session lifecycle tooling (level high)

2027-08-02 to 2027-09-12, 13 issues planned, 28 carried into W6.

39 of the theme's 41 issues were filed in November and December, more than in any other theme. Two of the eight added since the snapshot are already moving: #1017 is in `dev` and #1018 in review.

Lead issues:

- #622 — thread-status: the Claude CLI helper takes `--directory` from the event's cwd and misses the session after a `cd`
- #724 — thread-status: in the Claude Code CLI only the working status reaches the live title
- #786 — thread-close: a forked session shares its transcript prefix with a session that may still be active
- #692 — thread-status: a conditional "mark it green when done" request sets ✅ before the thread close
- #799 — thread_inventory: files written by a shell heredoc redirect do not reach shell_writes
- #801 — thread_inventory: logging_calls counts a log_interaction call that a PreToolUse hook refused
- #807 — thread_inventory: tasks created with the desktop app's scheduled-tasks tool do not reach `scheduled`
- #809 — thread_inventory: title ignores custom-title entries

### W6 — Remainders of W1 to W5 (level medium)

2027-09-13 to 2028-07-16, 99 issues planned.

What the caps of W1 to W5 could not absorb: 52 + 1 + 18 + 28, as W3 fits whole. It gets a wave of its own rather than a silent carry-over, which is how a remainder travels forever. Which issues these are is deliberately not fixed: that depends on what each wave actually closes.

### W7 — MCP proxy, peer delegation and review lenses (level medium)

2028-07-17 to 2029-02-04, 65 issues planned.

The first map's W4 and W5, still in that order, now behind its W2 and W3 and the themes placed ahead of them. The MCP proxy is the only theme here that adds a capability instead of repairing one; it needs an uninterrupted block, not the gaps between bugs. The /1 contract works, which is why /2 waits; with the review lenses it gives the owner the means to check the system itself.

Lead issues:

- #310 — MCP proxy: upstream supervisor in the daemon: lazy stdio and HTTP sessions, idle stop, backoff, catalog cache and logs
- #311 — MCP proxy: expose upstream tools through the Agents-Core entry: naming, scoped tools/list, tools/call passthrough and errors with remedies
- #308 — MCP proxy: server registry in the personal library and secrets in the OS secret store
- #313 — MCP proxy: OAuth 2.1 sign-in run by the daemon, with bearer and header authentication for remote servers
- #316 — Web UI: MCP tab to add, import, authorize, scope and inspect proxied servers
- #795 — The MCP proxy republishes each upstream tool's schemas into tools/list with no size budget
- #626 — MCP proxy: an upstream is reported unavailable for minutes after long-running calls
- #324 — Subagent /2: typed worker voice in the envelope, declined status, reroute, question audience and the validator digest
- #325 — Subagent /2 preparation: worker-voice rule, plan and peers block, 20,000 default budget and size measurement
- #326 — Subagent /2 speaker obligations: managed template, server instructions, contract document, flows and the Delegation paragraph
- #327 — Evaluate /2 peer rights against /1: planted defects, clean tasks, adversarial inputs and cost
- #534 — Delegation: a failed check that records a finding about the reviewed subject escalates like a worker failure
- #589 — validate_subagent_result: a parent cannot tell a truncated diagnostic list from a complete one
- #563 — pr-review: an independent check of declined findings
- #564 — pr-review: show that a regression test fails without its fix
- #570 — Review: a context-cost lens for changes to always-on text

### W8 — Runtime, memory and measurement (level low)

2029-02-05 to 2029-06-17, 42 issues planned.

Runtime and memory tails plus the measurement work. The seven bug-labelled issues here move into the nearest wave's reserve as soon as they start to bite.

Lead issues:

- #783 — read_shared_memory: after a save that empties the store, the process keeps serving its old vectors
- #798 — save_flow: a flow saved from one installation is invisible to another installation on the same machine
- #805 — Memory: a session whose working directory moves into the personal flow library writes a second journal and claims store there
- #806 — read_history: say when a listing is full and name the next offset
- #579 — Updates leave installed hook copies stale: the updater never refreshes opted-in thread-status/readiness hooks or reports them as outdated
- #507 — Local installs: verify the installed version and source Git baseline before replacement
- #250 — Client context: demonstrate a stable instruction prefix and measure cache reuse
- #251 — Evals: add an offline context-size and protocol-preservation audit

### W9 — Autodev, instruction guard and platform (level low)

2029-06-18 to 2030-02-24, 81 issues planned.

The first map's W8 and W9. The pipeline's later phases (execution profiles, flow contracts, pipelines) come after the cooperation and delegation fixes, or they run on the very bugs those themes repair. Native packages, the daemon on Windows and Linux, scheduled flows and instruction signing form the largest and oldest theme: 49 of its 51 issues in this wave were filed before November and have simply not been reached yet.

Lead issues:

- #336 — Autodev: scheduled self-development that selects, implements, reviews and submits a task (epic)
- #350 — Autodev: automatic mode under the owner's account (phase 1b)
- #351 — Flow execution profiles: AI, model and effort per flow (autodev phase 2)
- #352 — Flow contracts and the flow-result/1 envelope (autodev phase 3)
- #463 — Instruction guard: discover repository instructions and capture effective snapshots
- #466 — Instruction guard: provide a trusted owner review queue and snapshot decisions
- #467 — Instruction guard: check every request before instruction ingestion in client adapters
- #199 — Installer: one-command installers and native packages for macOS, Windows and Linux (epic)
- #202 — Installer: Windows package (NSIS)
- #203 — Installer: macOS package (DMG)
- #204 — Installer: Linux packages (deb and rpm)
- #194 — Daemon: run the shared service on Linux
- #195 — Daemon: run the shared service on Windows
- #206 — Scheduled flows: run flows on a schedule through the OS scheduler, managed in the web UI (epic)
- #233 — Instruction integrity: seal installation files and guard repository instructions (epic)

## Themes and coverage

An issue's wave is its theme's wave, with one exception: the eight issues W0 names take W0 whatever their theme (#640, #620, #539, #790, #796, #666, #180, #410). The theme sections below name every number, so any open issue can be looked up here. Which issues of a theme slip past its wave's cap into W6 is deliberately not fixed: that depends on what the wave actually closes. Every open issue that is not a close report belongs to exactly one theme; on 2026-12-22 a script checked that the 380 numbers below are distinct, that all 372 such open issues are among them, and that the only other numbers are the 8 closed since the snapshot, which the map shows as done; the ten waves' planned counts also sum to 380.

The epic #908 is a plan of small pull requests in seven phases rather than one deliverable, so its phases go to the themes that ship them: phase 1 to Watches and the review round cap, phase 5 to Cooperation between sessions, phase 6 to the Self-development console, and the rest, with the epic itself, to Results that hold up.

That check is reproducible from this document, because the theme sections below carry the numbers it used:

```bash
(
set -euo pipefail
theme_numbers() { sed -n '/^## Themes and coverage/,/^## What is not planned/p' docs/roadmap.md \
  | grep -E '^#[0-9]+(, #[0-9]+)*\.$' | grep -oE '[0-9]+'; }
mapped() { theme_numbers | sort -u; }
open=$(gh api --paginate 'repos/IEZhu/Agents/issues?state=open&per_page=100' \
  --jq '.[] | select(.pull_request | not) | select(all(.labels[]; .name != "autodev:close-report")) | .number' \
  | sort -u)                                   # a failed read stops the block here
theme_numbers | sort | uniq -d                 # listed under two themes
comm -23 <(mapped) <(printf '%s\n' "$open")   # placed here, no longer open
comm -13 <(mapped) <(printf '%s\n' "$open")   # open, not placed here
)
```

The duplicate check prints nothing. On 2026-12-22 the first list holds the 8 issues closed since the snapshot and the second is empty. The open issues are read page by page, so no limit cuts the list, and the block runs in a subshell with `set -euo pipefail`, so a failed GitHub read stops it instead of comparing the map against an empty list. `mapped` and the duplicate check read only the theme lines, the lines that hold nothing but issue numbers: the prose of this section names some numbers a second time, the W0 issues among them, and counting it would hide an issue missing from its theme. The duplicate check runs before any `sort -u`, which would hide a number listed twice. Run later, the first list grows with every close and the second with every new issue, which is also the signal that the map needs a fresh run rather than an edit.

| Theme | Issues | Level | Wave |
|---|---|---|---|
| Cooperation between sessions | 25 | High | W1 |
| Day map | 20 | High | W1 |
| Self-development console | 13 | High | W1 |
| Results that hold up | 26 | High | W1 |
| Watches and the review round cap | 20 | High | W2 |
| Search and actuality dates | 12 | High | W3 |
| Instructions that fire | 31 | High | W4 |
| Session lifecycle tooling | 41 | High | W5 |
| MCP proxy | 21 | Medium | W7 |
| Peer delegation (/2) | 23 | Medium | W7 |
| Review lenses | 22 | Medium | W7 |
| Runtime and memory follow-ups | 31 | Low | W8 |
| Evals and measurement | 13 | Low | W8 |
| Autodev and flow execution | 17 | Low | W9 |
| Instruction guard and hardening | 13 | Low | W9 |
| Platform and distribution | 52 | Low | W9 |

### Cooperation between sessions

Two sessions work on one repository without losing each other's claims or needing a `recover` call after every pause. Level high, wave W1, 25 issues, effort L (judgement, not measurement); phase 5 of #908 joins it (#900 renews the lease from the session process, #901 gives a reconnection window), with the risk issues that pre-mortems of its slices filed.

#493, #505, #539, #548, #549, #599, #620, #627, #633, #697, #702, #721, #782, #790, #796, #797, #802, #808, #826, #838, #843, #865, #900, #901, #911.

### Day map

Every thread of the day lands on one map by itself, and one thread can coordinate the day from it. Level high, wave W1, 20 issues, effort M (judgement, not measurement): the epic #914, its eight slices, the nine risk issues that the pre-mortems of those slices filed, and two follow-ups.

#914, #915, #916, #917, #918, #919, #920, #921, #922, #945, #946, #947, #951, #952, #953, #989, #992, #993, #1008, #1019.

### Self-development console

Self-development runs without a coordinating chat: the roadmap map is the owner's console, and a stalled stack, a cancelled check or a half-finished pull request reaches the owner instead of waiting. Level high, wave W1, 13 issues, effort M (judgement, not measurement): the epic #968, the map's own issues, and phase 6 of #908 (#902, #903).

#822, #847, #902, #903, #925, #927, #958, #959, #968, #969, #970, #971, #972.

### Results that hold up

A deliverable re-derives its values and answers every question asked, and a parent accepts a worker's result against known facts, checked criteria and a sample of its evidence, on a work map that shows what the result rests on and what it cost. Level high, wave W1, 26 issues, effort L (judgement, not measurement): the epic #908 with its phases 2, 3, 4 and 7, beside the rules and worker-package slices already in flight.

#893, #894, #895, #896, #897, #898, #899, #904, #905, #906, #907, #908, #937, #938, #939, #955, #973, #998, #999, #1000, #1001, #1002, #1003, #1004, #1016, #1022.

### Watches and the review round cap

A session learns that a check, a review or the owner's action has landed without polling for it, and a pull request's bot review stops at its last useful round. Level high, wave W2, 20 issues, effort L (judgement, not measurement): the epic #888 with the protocol triggers #833 and #933, and phase 1 of #908 (#889 to #892) with #818 and #987, and #1029, which takes the one-review-per-round setting to the other repositories that spend the same CodeRabbit allowance.

#818, #833, #878, #879, #880, #881, #882, #883, #884, #885, #886, #887, #888, #889, #890, #891, #892, #933, #987, #1029.

### Search and actuality dates

One search answers across the history, shared memory, claims, work maps and documents, and every row carries a date the model can reason with. Level high, wave W3, 12 issues, effort L (judgement, not measurement): the epic #877, its eval set #866 first.

#866, #867, #868, #869, #870, #871, #872, #873, #874, #875, #876, #877.

### Instructions that fire

A rule in the always-on text calls the tool it names, without the user having to remind the session. Level high, wave W4, 31 issues, effort M (judgement, not measurement).

#459, #488, #489, #499, #500, #515, #516, #543, #547, #591, #598, #606, #607, #609, #611, #612, #613, #615, #649, #674, #679, #684, #701, #710, #738, #739, #803, #928, #957, #974, #1005.

### Session lifecycle tooling

A thread close sees everything the thread produced, and the status in the title is not wrong. Level high, wave W5, 41 issues, effort M (judgement, not measurement).

#512, #532, #560, #561, #578, #580, #585, #616, #622, #629, #638, #639, #652, #656, #675, #681, #682, #688, #692, #693, #698, #711, #713, #724, #745, #751, #768, #772, #786, #799, #801, #807, #809, #858, #923, #941, #997, #1017, #1018, #1023, #1024.

### MCP proxy

An MCP server is connected once in the web UI and served to every AI app, with its secrets in the OS store. Level medium, wave W7, 21 issues, effort L (judgement, not measurement).

#306, #307, #308, #309, #310, #311, #312, #313, #314, #315, #316, #317, #318, #319, #320, #321, #322, #626, #771, #795, #1007.

### Peer delegation (/2)

A worker can decline, reroute and ask, instead of only returning a result under the /1 contract. Level medium, wave W7, 23 issues, effort L (judgement, not measurement).

#323, #324, #325, #326, #327, #328, #329, #330, #447, #503, #504, #534, #568, #569, #589, #590, #630, #640, #645, #723, #725, #753, #758.

### Review lenses

pr-review picks its lenses from the changed paths and rechecks declined findings. Level medium, wave W7, 22 issues, effort M (judgement, not measurement).

#485, #486, #562, #563, #564, #565, #566, #570, #571, #572, #573, #574, #575, #683, #687, #689, #708, #709, #715, #718, #757, #761.

### Runtime and memory follow-ups

Tails from the daemon, the installer, user_sync and the memory tools; seven of them carry the bug label. Level low, wave W8, 31 issues, effort S to M (judgement, not measurement).

#182, #190, #253, #298, #369, #410, #412, #497, #507, #531, #537, #559, #579, #582, #593, #600, #623, #644, #666, #667, #676, #705, #719, #722, #774, #783, #798, #805, #806, #975, #982.

### Evals and measurement

Numbers instead of opinions: context cost, verifier accuracy, A/B of rules. Level low, wave W8, 13 issues, effort M (judgement, not measurement).

#247, #248, #249, #250, #251, #443, #567, #601, #660, #685, #733, #734, #740.

### Autodev and flow execution

The pipeline picks a task, implements it, reviews it and opens a pull request on a schedule. Level low, wave W9, 17 issues, effort L (judgement, not measurement).

#267, #331, #336, #349, #350, #351, #352, #353, #354, #382, #388, #483, #484, #513, #784, #854, #1012.

### Instruction guard and hardening

Repository instructions are checked before ingestion, and the owner gets a review queue of snapshots. Level low, wave W9, 13 issues, effort L (judgement, not measurement); #1031 adds the owner's review of the vulnerability scan's exceptions.

#463, #464, #465, #466, #467, #468, #506, #511, #553, #555, #657, #659, #1031.

### Platform and distribution

Native packages, the daemon on Windows and Linux, scheduled flows, instruction signing. Level low, wave W9, 52 issues, effort L (judgement, not measurement).

#18, #26, #29, #44, #53, #61, #63, #64, #73, #75, #126, #149, #168, #173, #180, #181, #194, #195, #197, #198, #199, #200, #201, #202, #203, #204, #205, #206, #207, #208, #209, #210, #211, #213, #214, #215, #224, #228, #229, #230, #233, #236, #237, #238, #239, #240, #241, #242, #243, #263, #810, #855.

## What is not planned

Every open issue that is not a close report is placed above. What the map leaves out, and why:

- The 28 open close reports. Each records finished work and waits for the owner's yes, so the map never counts one as unplaced.
- Priorities that have no issue yet, so no wave can hold them: processes, the teams of workers chosen per task type and size, which the owner named the first priority on 2026-12-09, and the cloud coordinator, third in the order of 2026-12-08, which starts with a design document. Each enters the map at the re-plan after its issues are filed; the decision below places processes at W3, ahead of search.
- Nothing is pushed out of the horizon, but W6 to W9 start between September 2027 and June 2029 at the planned rate. That is a statement about capacity, not about worth: the waves before them fill the measured capacity. A user asking, a platform deadline, a trust boundary changing or a dependency closing would bring a theme forward at the next re-plan.

## Why this map may fail

| Cause | What it looks like | Early signal | Prevention |
|---|---|---|---|
| New work overtakes the plan | 8 of the 14 issues delivered since the snapshot were not in it, and the first map's W1 delivered 1 of its 12 planned issues in its first 15 days. At 32 to 35 new issues a week, every wave meets work it did not plan. | At a wave's end, fewer than half of the issues delivered since its start belong to it. | New issues wait for the next re-plan unless they are bugs or the owner marks them urgent; the half of each wave held back is for those. |
| Delivered work waits for review and promotion | No promotion since 2026-12-08, so 10 delivered issues stay open as in_dev, closures fell to 0 in the week of 2026-12-14, and the self-development stack holds five pull requests (#950, #988, #991, #996, #1009). | A week without a promotion while the in_dev count rises. | The round cap of W2, and a promotion at least every two to three weeks. |
| A theme grows inside its own wave | The day map was filed as 9 issues on 2026-12-08 and holds 20 two weeks later: nine risk issues from the pre-mortems of its slices and two follow-ups. | A W1 theme's open count rises while W1 runs. | A theme's new risk issues and follow-ups carry into W6 unless they block the slice in flight, as this re-plan carries them. |

## The decision on order

It is a decision about order, not about closing a backlog.

**Decided on 2026-12-22:** the owner chose the recommended order. W2 stays with the watch service and the round cap, and processes enter at W3, ahead of search, at the re-plan after their issues are filed.

**Recommended: W2 stays with the watch service and the round cap, and processes enter at W3, ahead of search, once their issues are filed.** Processes were named the first priority on 2026-12-09, but none of their issues exists yet, so no wave can hold them, while the watch service and the round cap are filed and were ordered first on 2026-12-08. They also come first by dependency: a process multiplies pull requests, and the review cycle these two fix is the cost every pull request already pays.

**Alternative, declined:** processes take W2 as soon as they are filed, the watch service and the round cap move to W3 and search to W4. Every later wave then starts as many weeks later as the processes' issues take at 2.3 a week, and the processes' pull requests meet today's review cycle unchanged.

## Provenance

- The backlog was not re-triaged. The 263 placements of 2026-12-04 are kept as they were, from the work map `roadmap-2026-12`, which took them from the `triage` node of `release-2026-12-promo-5dd7`. The 117 issues filed since the snapshot (111 that the map's 17:11Z build of 2026-12-22 showed as unplaced, and #1019, #1022 to #1024, #1029 and #1031 filed after it) were classified here, by epic first (#877, #888, #908, #914, #968) and then by title and labels.
- The order of W1 to W3 follows the owner's decisions recorded in the project's journal: W1 began on 2026-12-07; after W0 come the watch service and the round cap, then search with its eval set first, then the cloud coordinator; and the dates come from measured experience rather than a planned rate (all three decided on 2026-12-08); processes enter W3 ahead of search once their issues are filed (decided on 2026-12-22). The first map's themes keep their relative order behind them.
- Throughput was measured on 2026-12-22 with `gh` and the map's own link rules, as "What the numbers say" describes.
- This plan moves no label: the autodev labels follow the owner's yes to a wave.
- Produced by the personal `roadmap` workflow, which refuses to publish a map while any open issue is unplaced.
- Age and silence are evidence about attention, not intent: an untouched issue here is one nobody has reached, and this map never reads a deprioritisation the owner did not state.

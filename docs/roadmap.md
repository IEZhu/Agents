# Development roadmap, December 2026 to April 2028

**Status:** plan, 2026-12-04; nothing in it was implemented on that date, and wave W0 is the first scheduled work. The counts are a snapshot of the 263 issues open on that date, so they go stale as issues are filed and closed; re-run the roadmap workflow rather than editing the numbers in place. Since then [#825](https://github.com/IEZhu/Agents/pull/825) has fixed W0's #620 in `dev`, and the [roadmap map](roadmap-map.md) shows the current stage of each issue. Current behaviour of everything named here is documented in the [documentation map](README.md).

Every open issue of this repository has a theme, a wave and a priority level. Nothing is deferred out of the plan: level C is a place in the queue and a date, not a refusal. The dates follow the measured throughput, so they say when work would start at the current rate, not how much each theme matters.

## What the numbers say

| Measurement | Value | How it was taken |
|---|---|---|
| Open issues | 263 | `gh issue list --state open --limit 500`, 2026-12-04 |
| Closed per week | 5 to 12 | 24 closed in the 4.9 weeks from 2026-11-01 to 2026-12-04 give about 5; 111 closed in the 9.1 weeks from 2026-10-01 to 2026-12-04, 87 of them in October's one-off cleanup, give about 12 |
| Filed per week | 30 to 38 | 341 filed in the 9 weeks of October and November give about 38; the 17 of the first four days of December give about 30 |
| Release cadence | 2 to 3 weeks | promotion pull requests 792 (2026-12-02, 26.12.01.0745), 670, 635, 619, 538 |
| Planned rate of this map | 3.6 per week | 101 issues in waves W0 to W5 over 28 weeks, leaving about 25% of the lower bound as reserve |

Intake exceeds closure by roughly six to one, so the backlog grows by about 25 issues a week. That is the single fact the order below is built on: the horizon cannot absorb the backlog, which makes the order of the themes, not their completeness, the decision worth making.

## Waves

| Wave | Level | Dates | Theme | Issues |
|---|---|---|---|---|
| W0 | High | 2026-12-04 to 2026-12-12 | hygiene across themes | 8 |
| W1 | High | 2026-12-15 to 2027-01-16 | Cooperation between sessions | 12 |
| W2 | High | 2027-01-19 to 2027-02-20 | Instructions that fire | 20 |
| W3 | High | 2027-02-23 to 2027-03-27 | Session lifecycle tooling | 22 |
| W4 | Medium | 2027-03-30 to 2027-05-08 | MCP proxy | 14 |
| W5 | Medium | 2027-05-11 to 2027-06-19 | Peer delegation (/2), Review lenses | 25 |
| W6 | Medium | 2027-06-22 to 2027-09-13 | remainders of W1 to W5 | 45 |
| W7 | Low | 2027-09-14 to 2027-11-29 | Runtime and memory follow-ups, Evals and measurement | 40 |
| W8 | Low | 2027-11-30 to 2028-01-23 | Autodev and flow execution, Instruction guard and hardening | 27 |
| W9 | Low | 2028-01-24 to 2028-04-30 | Platform and distribution | 50 |
| | | | **Total** | **263** |

### W0 — Hygiene (level high)

2026-12-04 to 2026-12-12, 8 issues planned.

Close what is already done and take the noise out of the checks: while tests fail because the suite shares a machine and no workflow runs the whole directory, a green run in any later wave means nothing.

Lead issues:

- #640 — Prepared packages: state the per-list item limit so research results do not fail with array_too_large
- #620 — cooperation: acquire after a user-decision pause demands recover although the participant holds no claims
- #539 — Cooperation: a parent's claims lapse while it waits for background workers
- #790 — The work-map fold test asserts wall-clock time, so it fails when the suite shares a machine
- #796 — Cooperation notification tests: the wait window expires during setup, so an empty page reads as a lost wakeup
- #666 — Tests: test_installer_oneliner sync-variables test is flaky in a full run
- #180 — Tests: test_model_migration.py reloads src.engine.config and undoes the conftest data isolation
- #410 — CI: run the complete pytest suite for dev and release pull requests

### W1 — Cooperation between sessions (level high)

2026-12-15 to 2027-01-16, 12 issues planned, 2 carried into W6.

This is what the owner hits daily: the claim journal is per installation, the revision is global, and a parent goes suspect after 120 seconds inside its own window.

Lead issues:

- #797 — cooperation_apply: expected_revision is a global journal revision, so acquire and checkpoint fail repeatedly while other sessions write
- #782 — cooperation: a parent that relays its child's work unit is suspected 120 s after its own last call, inside the unit's window
- #802 — Cooperation: the journal is per installation, so a reconnect to the other installation on one machine hides a session's own claims
- #697 — cooperation_read: a default read outgrows the client's tool-result limit, because finished participants never retire
- #808 — Work map: work done before the map or outside it can only be marked superseded, which unsettles every dependant
- #633 — cooperation: the protocol never says how to find a recipient_id, so two sessions each reported no channel

### W2 — Instructions that fire (level high)

2027-01-19 to 2027-02-20, 20 issues planned, 7 carried into W6.

The rules exist but do not fire: the claims store has no trigger, and an installed flow is not consulted until the user names it aloud.

Lead issues:

- #739 — Protocol: no trigger for claim_lookup and claim_record
- #679 — Protocol: an installed flow that covers the task is never consulted, because the trigger is "the user names a flow"
- #738 — Protocol: no trigger tells a session to propose save_flow when it repeats a procedure
- #803 — Protocol: the host's closing box can be off screen, so the turn's one question reaches nobody
- #515 — Instruction windows: carry the rules moved out of the 4,096 window on per-activation surfaces
- #516 — Instruction pointers: read the Codex document limit, check worktree sessions, PowerShell commands
- #615 — Persona restore after compaction re-enriches skills from the current request; a short confirmation drops domain skills

### W3 — Session lifecycle tooling (level high)

2027-02-23 to 2027-03-27, 22 issues planned, 11 carried into W6.

31 of the theme's 33 issues were filed in November and December: the hottest cluster, and all of it comes out of the owner's own closing runs.

Lead issues:

- #622 — thread-status: the Claude CLI helper takes `--directory` from the event's cwd and misses the session after a `cd`
- #724 — thread-status: in the Claude Code CLI only the working status reaches the live title
- #786 — thread-close: a forked session shares its transcript prefix with a session that may still be active
- #692 — thread-status: a conditional "mark it green when done" request sets ✅ before the thread close
- #799 — thread_inventory: files written by a shell heredoc redirect do not reach shell_writes
- #801 — thread_inventory: logging_calls counts a log_interaction call that a PreToolUse hook refused
- #807 — thread_inventory: tasks created with the desktop app's scheduled-tasks tool do not reach `scheduled`
- #809 — thread_inventory: title ignores custom-title entries

### W4 — MCP proxy (level medium)

2027-03-30 to 2027-05-08, 14 issues planned, 6 carried into W6.

The only theme that adds a capability instead of repairing one; it needs an uninterrupted block, not the gaps between bugs.

Lead issues:

- #310 — MCP proxy: upstream supervisor in the daemon: lazy stdio and HTTP sessions, idle stop, backoff, catalog cache and logs
- #311 — MCP proxy: expose upstream tools through the Agents-Core entry: naming, scoped tools/list, tools/call passthrough and errors with remedies
- #308 — MCP proxy: server registry in the personal library and secrets in the OS secret store
- #313 — MCP proxy: OAuth 2.1 sign-in run by the daemon, with bearer and header authentication for remote servers
- #316 — Web UI: MCP tab to add, import, authorize, scope and inspect proxied servers
- #795 — The MCP proxy republishes each upstream tool's schemas into tools/list with no size budget
- #626 — MCP proxy: an upstream is reported unavailable for minutes after long-running calls

### W5 — Peer delegation and review lenses (level medium)

2027-05-11 to 2027-06-19, 25 issues planned, 19 carried into W6.

The /1 contract works, which is why /2 waited. With the review lenses it gives the owner the means to check the system itself.

Lead issues:

- #324 — Subagent /2: typed worker voice in the envelope, declined status, reroute, question audience and the validator digest
- #325 — Subagent /2 preparation: worker-voice rule, plan and peers block, 20,000 default budget and size measurement
- #326 — Subagent /2 speaker obligations: managed template, server instructions, contract document, flows and the Delegation paragraph
- #327 — Evaluate /2 peer rights against /1: planted defects, clean tasks, adversarial inputs and cost
- #534 — Delegation: a failed check that records a finding about the reviewed subject escalates like a worker failure
- #589 — validate_subagent_result: a parent cannot tell a truncated diagnostic list from a complete one
- #563 — pr-review: an independent check of declined findings
- #564 — pr-review: show that a regression test fails without its fix
- #570 — Review: a context-cost lens for changes to always-on text

### W6 — Remainders of levels A and B (level medium)

2027-06-22 to 2027-09-13, 45 issues planned.

What the caps of W1-W5 could not absorb: 2 + 7 + 11 + 6 + 19. It gets a wave of its own rather than a silent carry-over, which is how a remainder travels forever.

### W7 — Runtime, memory and measurement (level low)

2027-09-14 to 2027-11-29, 40 issues planned.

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

### W8 — Autodev and instruction guard (level low)

2027-11-30 to 2028-01-23, 27 issues planned.

The autonomous pipeline comes after the measurements of W7 and after the cooperation and delegation fixes: otherwise it runs on the very bugs W1 and W5 repair.

Lead issues:

- #336 — Autodev: scheduled self-development that selects, implements, reviews and submits a task (epic)
- #350 — Autodev: automatic mode under the owner's account (phase 1b)
- #351 — Flow execution profiles: AI, model and effort per flow (autodev phase 2)
- #352 — Flow contracts and the flow-result/1 envelope (autodev phase 3)
- #463 — Instruction guard: discover repository instructions and capture effective snapshots
- #466 — Instruction guard: provide a trusted owner review queue and snapshot decisions
- #467 — Instruction guard: check every request before instruction ingestion in client adapters

### W9 — Platform and distribution (level low)

2028-01-24 to 2028-04-30, 50 issues planned.

Native packages, the daemon on Windows and Linux, scheduled flows, instruction signing. The largest theme and the oldest: 49 of its 50 issues were filed before November and have simply not been reached yet.

Lead issues:

- #199 — Installer: one-command installers and native packages for macOS, Windows and Linux (epic)
- #202 — Installer: Windows package (NSIS)
- #203 — Installer: macOS package (DMG)
- #204 — Installer: Linux packages (deb and rpm)
- #194 — Daemon: run the shared service on Linux
- #195 — Daemon: run the shared service on Windows
- #206 — Scheduled flows: run flows on a schedule through the OS scheduler, managed in the web UI (epic)
- #233 — Instruction integrity: seal installation files and guard repository instructions (epic)

## Themes and coverage

An issue's wave is its theme's wave, with one exception: the eight issues W0 names take W0 whatever their theme (#640, #620, #539, #790, #796, #666, #180, #410). The theme sections below name every number, so any open issue can be looked up here. Which issues of a theme slip past its wave's cap into W6 is deliberately not fixed: that depends on what the wave actually closes. Every open issue belongs to exactly one theme; a script checked that 263 numbers are assigned, 263 are open, none twice and none missing, and that the ten waves' scopes also sum to 263.

That check is reproducible from this document, because the theme sections below carry the
numbers it used:

```bash
sed -n '/^## Themes and coverage/,/^## Why this map may fail/p' docs/roadmap.md \
  | grep -oE '#[0-9]+' | tr -d '#' | sort -un > /tmp/mapped
gh issue list --repo IEZhu/Agents --state open --limit 500 --json number -q '.[].number' \
  | sort -un > /tmp/open
diff /tmp/mapped /tmp/open
```

On the snapshot date the two sets are identical. Run later, the difference is exactly what
was filed or closed since, which is also the signal that the map needs a fresh run rather
than an edit.

| Theme | Issues | Level | Wave |
|---|---|---|---|
| Cooperation between sessions | 18 | High | W1 |
| Instructions that fire | 27 | High | W2 |
| Session lifecycle tooling | 33 | High | W3 |
| MCP proxy | 20 | Medium | W4 |
| Peer delegation (/2) | 23 | Medium | W5 |
| Review lenses | 22 | Medium | W5 |
| Runtime and memory follow-ups | 29 | Low | W7 |
| Evals and measurement | 13 | Low | W7 |
| Autodev and flow execution | 15 | Low | W8 |
| Instruction guard and hardening | 12 | Low | W8 |
| Platform and distribution | 51 | Low | W9 |

### Cooperation between sessions

Two sessions work on one repository without losing each other's claims or needing a `recover` call after every pause. Level high, wave W1, 18 issues, effort M (judgement, not measurement).

#493, #505, #539, #548, #549, #599, #620, #627, #633, #697, #702, #721, #782, #790, #796, #797, #802, #808.

### Instructions that fire

A rule in the always-on text calls the tool it names, without the user having to remind the session. Level high, wave W2, 27 issues, effort M (judgement, not measurement).

#459, #488, #489, #499, #500, #515, #516, #543, #547, #591, #598, #606, #607, #609, #611, #612, #613, #615, #649, #674, #679, #684, #701, #710, #738, #739, #803.

### Session lifecycle tooling

A thread close sees everything the thread produced, and the status in the title is not wrong. Level high, wave W3, 33 issues, effort M (judgement, not measurement).

#512, #532, #560, #561, #578, #580, #585, #616, #622, #629, #638, #639, #652, #656, #675, #681, #682, #688, #692, #693, #698, #711, #713, #724, #745, #751, #768, #772, #786, #799, #801, #807, #809.

### MCP proxy

An MCP server is connected once in the web UI and served to every AI app, with its secrets in the OS store. Level medium, wave W4, 20 issues, effort L (judgement, not measurement).

#306, #307, #308, #309, #310, #311, #312, #313, #314, #315, #316, #317, #318, #319, #320, #321, #322, #626, #771, #795.

### Peer delegation (/2)

A worker can decline, reroute and ask, instead of only returning a result under the /1 contract. Level medium, wave W5, 23 issues, effort L (judgement, not measurement).

#323, #324, #325, #326, #327, #328, #329, #330, #447, #503, #504, #534, #568, #569, #589, #590, #630, #640, #645, #723, #725, #753, #758.

### Review lenses

pr-review picks its lenses from the changed paths and rechecks declined findings. Level medium, wave W5, 22 issues, effort M (judgement, not measurement).

#485, #486, #562, #563, #564, #565, #566, #570, #571, #572, #573, #574, #575, #683, #687, #689, #708, #709, #715, #718, #757, #761.

### Runtime and memory follow-ups

Tails from the daemon, the installer, user_sync and the memory tools; seven of them carry the bug label. Level low, wave W7, 29 issues, effort S–M (judgement, not measurement).

#182, #190, #253, #298, #369, #410, #412, #497, #507, #531, #537, #559, #579, #582, #593, #600, #623, #644, #666, #667, #676, #705, #719, #722, #774, #783, #798, #805, #806.

### Evals and measurement

Numbers instead of opinions: context cost, verifier accuracy, A/B of rules. Level low, wave W7, 13 issues, effort M (judgement, not measurement).

#247, #248, #249, #250, #251, #443, #567, #601, #660, #685, #733, #734, #740.

### Autodev and flow execution

The pipeline picks a task, implements it, reviews it and opens a pull request on a schedule. Level low, wave W8, 15 issues, effort L (judgement, not measurement).

#267, #331, #336, #349, #350, #351, #352, #353, #354, #382, #388, #483, #484, #513, #784.

### Instruction guard and hardening

Repository instructions are checked before ingestion, and the owner gets a review queue of snapshots. Level low, wave W8, 12 issues, effort L (judgement, not measurement).

#463, #464, #465, #466, #467, #468, #506, #511, #553, #555, #657, #659.

### Platform and distribution

Native packages, the daemon on Windows and Linux, scheduled flows, instruction signing. Level low, wave W9, 51 issues, effort L (judgement, not measurement).

#18, #26, #29, #44, #53, #61, #63, #64, #73, #75, #126, #149, #168, #173, #180, #181, #194, #195, #197, #198, #199, #200, #201, #202, #203, #204, #205, #206, #207, #208, #209, #210, #211, #213, #214, #215, #224, #228, #229, #230, #233, #236, #237, #238, #239, #240, #241, #242, #243, #263, #810.

## Why this map may fail

| Cause | What it looks like | Early signal | Prevention |
|---|---|---|---|
| Intake keeps outpacing closure | 30-38 new a week against 5-12 closed. By June about a thousand are open and the map describes a tenth of the backlog. | Two waves in a row after which the open count has risen. | A filing budget: a thread close files at most N issues, and the rest go to a staging label that has to be promoted explicitly. |
| One theme absorbs every wave | Session lifecycle tooling (33) and Instructions that fire (27) are the owner's own tooling: they expand without an external limit, because every thread close finds another miss. | A wave that closed less than 60% of its planned scope. | The cap is a cap: the remainder goes to W6, not into the next wave by default. |
| The MCP proxy does not slice | 20 issues: supervisor, registry, OAuth, sync, UI. It becomes useful only when all of it works, and 14 closed issues give the user nothing. | W4 ends with 14 closed and no scenario anyone can be shown. | Define the minimum usable slice (one stdio server, added in the UI and served to one client) and ship that first. |

## The decision this map asks for

It is a decision about order and capacity, not about closing a backlog.

**Recommended: keep the order as mapped.** Autodev and flow execution is the only theme that can raise the rate, and it sits in W8 not because it matters least: the runner works on top of session cooperation and the worker contract, which is exactly what W1 and W5 repair. Started earlier, it runs into the same `stale_generation` refusals and false escalations the owner currently absorbs by hand.

**Alternative:** raise evals and measurement (13 issues) and autodev and flow execution (15 issues) into level B for April to June and drop W5 (peer delegation and review lenses) into C. The bet is that the pipeline starts closing level C itself and the right half of this map moves left. The risk is that the runner fails on the unhandled edges of delegation, costing both the quarter and the owner's trust in unattended runs.

## Provenance

- The backlog was not re-triaged. The classification comes from the `triage` node of the work map `release-2026-12-promo-5dd7`, which reported 251 open issues against the `dev` head 21b13b61 on 2026-11-27. Its result enumerates 245 of those numbers, and that enumeration is what was reused: 8 of the 245 have since been closed, leaving 237, and the 26 issues open on 2026-12-04 that it never listed were classified here, which gives the 263. The six numbers between its reported 251 and the 245 its lists name are not recoverable from the result, so they were treated as unseen and fall into those 26 where they are still open.
- Throughput and cadence are recorded as validated claims in this workspace's claims store, with the commands above as evidence, so the next run reads them instead of recomputing.
- Produced by the personal `roadmap` workflow, which refuses to publish a map while any open issue is unplaced.
- Age and silence are evidence about attention, not intent: an untouched issue here is one nobody has reached, and this map never reads a deprioritisation the owner did not state.

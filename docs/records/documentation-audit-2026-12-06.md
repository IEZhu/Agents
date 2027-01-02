# Documentation audit — 2026-12-06

**Status:** recorded audit, 2026-12-06, and a historical record since 2026-12-30: the
[audit of 2026-12-30](documentation-audit-2026-12-30.md) covers what came later. It was
taken before each of that day's two `dev` to `main` promotions. The first review covered `origin/dev` at `926827de`, and a
[delta](#delta-for-820-823-and-824) covers #820, merged at `ed1f1f5e`, and #823 and #824, the
fixes that promotion's own review asked for; it was tagged `v26.12.06.0757`. The
[second](#second-promotion) covers `origin/dev` at `b48a6a6c`, with #825, #827, #828,
#830, #831 and #832; its [delta](#delta-for-834) covers #834, merged at `6d4fd3d7`, and a
[second delta](#delta-for-845) covers #845, the fixes that promotion's own review asked for, a [third](#delta-for-859) covers #859, the fixes its second review round asked for, and a [fourth](#delta-for-837-to-857-852-and-863) covers the pull requests merged between #845 and #859, the autodev stack among them, and #852, the regular suite on three platforms, and #863, which a later review of the promotion asked for; both merged into `dev` on 2026-12-08, before the promotion's final head `82075867`. It is evidence for those revisions; repeat the [documentation refresh](../../flows/documentation-refresh.md)
for a later one. The [documentation map](../README.md) lists the current reader
entry points.

This records a bounded source-based refresh of Agents-Core at
`926827de1425eef2a3b56de7fb4bd0beaac40eb3` (`origin/dev`, fetched on 2026-12-06),
on branch `agent/docs-refresh-20261206`, before the first `dev` → `main` promotion. The
release baseline is `origin/main` `676d92361bb5a68655ebb078faebe0ff254ec96a`, the
merge of the previous promotion, tagged `v26.12.01.0745`. It is evidence for this
revision, not a guarantee that later source or installed clients match it.

## Method and scope

`git log --no-merges origin/main..origin/dev` lists 47 commits, and `main` holds
no commit that `dev` lacks, so the scope is the seven pull requests `dev` merged
after the last promotion: [#811](https://github.com/IEZhu/Agents/pull/811),
[#812](https://github.com/IEZhu/Agents/pull/812),
[#814](https://github.com/IEZhu/Agents/pull/814),
[#815](https://github.com/IEZhu/Agents/pull/815),
[#816](https://github.com/IEZhu/Agents/pull/816),
[#817](https://github.com/IEZhu/Agents/pull/817) and
[#819](https://github.com/IEZhu/Agents/pull/819), which change 25 files. Each changed
surface was read in its maintained reference and checked against its source and
tests in both directions. Older guidance was checked only where a change touched
it, plus the catalogs and counts that a new persona, workflow or test file can
leave stale, the documentation map and the language policy.

A script compared every backticked name those pull requests added to
documentation, 88 in all, with the source, tests, flows and workflows. The four it
did not find are notation (`claude/autodev-N-…`, `claude/issue-N-…`), a path whose
file exists (`scripts/templates/roadmap-map/map.css`) and a Claude Code hook event
that the [thread status guide](../thread-status.md) dates (`PostToolUseFailure`). No
worker was delegated. The live installation was only read; all edits stayed in a
linked worktree created with `--no-track` from `origin/dev`.

Dispositions are those of the
[previous audit](documentation-audit-2026-11-26.md#method-and-scope).

## Coverage and corrections

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Development roadmap (#811) | [Roadmap](../roadmap.md), [documentation map](../README.md) | A plan with its `**Status:**` line, listed under proposals | Verified unchanged |
| The Claude Stop hook's version gate and the interrupt watcher (#812, #815) | [Thread status](../thread-status.md), [test guide](../../tests/README.md) | `scripts/thread_status_interrupt.py`, `tests/test_thread_status_interrupt.py` | Verified unchanged: the guide's names resolve in the script, and the test guide already lists the test file |
| Cognitive neuroscientist persona (#814) | [Agent catalog](../../agents/README.md) | `agents/cognitive_neuroscientist/system_prompt.mdc` (`trigger_command: /brain`) and `subagent.mdc`; 47 persona folders | Verified unchanged: the catalog row and its total of 47. The generated repository memory block of `CLAUDE.md` still says 46 (see [Limits](#limits)) |
| Worker result list limits (#816) | [Subagent contract](../subagent-contract.md) | `src/engine/subagent_validation.py`, `tests/test_subagent_exchange.py`; `python -m src.engine.subagent_contract_text --check` lists nothing | Verified unchanged |
| Copilot review requests for cloud autodev pull requests (#817) | [Cloud runs](../cloud-runs.md#cloud-environment-with-agents-core), [test guide](../../tests/README.md) | `.github/workflows/copilot-review-autodev.yml` (`pull_request_target` with `branches: [dev]`), `tests/test_workflow_permissions.py` (`COPILOT_REVIEW_TOKEN` readable only in `copilot-review`) | Corrected: the guide said the workflow serves every pull request labelled `autodev`; it serves those into `dev`. Added: a test guide row and a row in the documentation refresh flow's source table |
| Roadmap map on GitHub Pages (#819) | [Roadmap map](../roadmap-map.md), [documentation map](../README.md) | `scripts/roadmap_map.py`, `scripts/templates/roadmap-map/`, `.github/workflows/roadmap-map.yml`, `tests/test_roadmap_map.py`, which `.github/workflows/documentation-quality.yml` runs | Verified unchanged. Added: a test guide row and a row in the documentation refresh flow's source table |
| `filelock` 4.3.3 in `uv.lock` (#819) | [Quality checks](../quality-checks.md) | The Vulnerability scan passed on #819's last head after failing on 4.2.4 | Verified unchanged: no document names the version |
| Calendar version | [Releases](../releases.md#prepare-a-promotion) | `VERSION`, `plugins/agents-core/.claude-plugin/plugin.json` | Corrected: `26.12.06.0757`, written by `python scripts/bump_plugin_version.py --base origin/main` |

## Delta for #820, #823 and #824

[#820](https://github.com/IEZhu/Agents/pull/820) carried this record and the version, and
merged into `dev` as `ed1f1f5e`. The bot review of the promotion
[#821](https://github.com/IEZhu/Agents/pull/821) at that head then found six defects in what
`dev` holds, fixed by [#823](https://github.com/IEZhu/Agents/pull/823); twelve other findings
went to [#822](https://github.com/IEZhu/Agents/issues/822) and three were declined in their
threads. The promotion's second round, at `02ad1cce`, found a regression in #823's close-report
change and an imprecise contract sentence, fixed by [#824](https://github.com/IEZhu/Agents/pull/824).

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Unplaced issues and close reports (#823) | [Roadmap map](../roadmap-map.md) | `scripts/roadmap_map.py` (the unplaced list skips only accepted reports), `tests/test_roadmap_map.py` | Corrected: the guide said a close report is never unplaced; an issue that only carries the label and fails the checks now is, and the guide says so |
| Old close reports outside the bounded report read (#824) | [Roadmap map](../roadmap-map.md) | `close_report_title` in `scripts/roadmap_map.py` decides from the issue's own record, `tests/test_roadmap_map.py` | Verified unchanged: the guide already says a close report is never unplaced, which holds again |
| A theme whose wave the Waves table lacks (#823) | [Roadmap map](../roadmap-map.md) | `parse_roadmap` raises `RoadmapError`, `tests/test_roadmap_map.py` | Added: the guide names this stop |
| The page's refresh (#823) | [Roadmap map](../roadmap-map.md) | `usable`, `stageCounts` and `newer` in `scripts/templates/roadmap-map/map.js`, run in `node` by `tests/test_roadmap_map.py` | Verified unchanged: the guide does not describe the refresh at this depth |
| Size diagnostics of a text result (#823, #824) | [Subagent contract](../subagent-contract.md) | `_schema_diagnostics` in `src/engine/subagent_validation.py` quotes the line after the length, and only for a text result whose diagnostic has a line | Corrected twice: the length comes before the quoted line, and only when there is one |
| The cognitive neuroscientist persona's citation of Fisher et al. 2018 (#823) | [Agent catalog](../../agents/README.md) | `agents/cognitive_neuroscientist/system_prompt.mdc` | Corrected: the persona now states only that group-level findings need not hold for one person, the paper's stated conclusion; the review read the paper's variance comparison in two opposite ways, so the sentence no longer rests on it |

## Before the promotion

- `VERSION` was `26.12.01.0745`, the version `main` was released at. This branch
  carries `26.12.06.0757` in `VERSION` and the plugin manifest, and
  `python scripts/bump_plugin_version.py --check --base origin/main` against `676d9236`
  reports `changed` false.
- When the review ran, the only other pull request open into `dev` was
  [#804](https://github.com/IEZhu/Agents/pull/804), which the promotion does not
  wait for. [#824](https://github.com/IEZhu/Agents/pull/824) is the promotion's last
  prerequisite; the promotion head is frozen after it merges. The cloud autodev run opens pull requests into `dev` on its own; one
  merged after this record's pull request and before the promotion head is frozen
  needs a delta here.
- Still owed at the frozen promotion head: the release checks, current-head CI,
  the bot reviews and the owner's decision. After the merge: the tag and GitHub
  Release at the exact merge commit, the release run's own scan, and Settings >
  Pages > Source: GitHub Actions, without which the
  [roadmap map](../roadmap-map.md)'s deploy job fails.
- Outcome: [#821](https://github.com/IEZhu/Agents/pull/821) merged into `main` as
  `4254dff7`, which the tag `v26.12.06.0757` names. Pages builds from GitHub Actions,
  and the roadmap map's deploy job succeeded on `main` after that merge. The
  [second promotion](#second-promotion) has its own list below.

## Executed checks

Run from the worktree root on macOS, Python 3.11 from `uv`, with `src` resolving
to the worktree:

- `git diff --check`: no output.
- `python -m src.engine.protocol_text --check` and
  `python -m src.engine.subagent_contract_text --check`: nothing listed, exit 0.
- `python scripts/bump_plugin_version.py --check --base origin/main`: `changed` false,
  `checked` true.
- `python scripts/check_docs.py`: "Checked 203 Markdown files; 0 navigation/tool-index
  errors."
- The release checks of [step 3](../releases.md#prepare-a-promotion) with the
  documentation checker's own tests and the roadmap map's:
  `tests/test_check_docs.py`, `tests/test_flows.py`, `tests/test_release_version.py`,
  `tests/test_bump_plugin_version.py`, `tests/test_version.py`,
  `tests/test_workflow_permissions.py`, `tests/test_vulnerability_gate.py` and
  `tests/test_roadmap_map.py`: 375 passed, 1 skipped.
- Not run: the full regular suite, external URLs and the owner's portal.

## Limits

- The generated repository memory block of `CLAUDE.md` still counts 46 personas
  and 14 workflows; the tree has 47 and 17. Only `describe_repo` with
  `write_repo_summary` rewrites that block, and this refresh did not run them: the
  worktree lies outside the session's workspace, and the block is never edited by
  hand.
- Neither new workflow has run the part that matters after the promotion: the
  Copilot sweep and the roadmap map's schedule run only from `main`, Pages is not
  enabled yet, and the `copilot-review` environment and its secret were not
  inspected here.
- Deterministic checks and fixtures are not live client acceptance.

## Second promotion

This section records the refresh before the day's second promotion, of
`b48a6a6c8fbd0ca09ef19456e9badc0f4854ed7d` (`origin/dev`, fetched on 2026-12-06), on
branch `agent/docs-refresh-20261206-b` in a linked worktree cut from that revision.
The release baseline is `origin/main` `4254dff7ebebc458247a69dbbf8b113ab1fd49a0`, the
merge of [#821](https://github.com/IEZhu/Agents/pull/821), tagged `v26.12.06.0757`.

### Range and method

`git log --left-right --no-merges origin/main...origin/dev` lists 17 commits that only
`dev` holds and none that only `main` holds. They come from six pull requests, which
change 16 files and add none:
[#825](https://github.com/IEZhu/Agents/pull/825) (an idle cooperation participant is
revived by its own next action, closing #620),
[#827](https://github.com/IEZhu/Agents/pull/827) (Copilot is requested for autodev pull
requests by the sweep only), [#828](https://github.com/IEZhu/Agents/pull/828) (the map's
GitHub links open in a new tab), [#830](https://github.com/IEZhu/Agents/pull/830) (the
sweep runs after each Documentation run of a pull request),
[#831](https://github.com/IEZhu/Agents/pull/831) (the map rebuilds on the events that
change it) and [#832](https://github.com/IEZhu/Agents/pull/832) (the map lists unlinked
pull requests that wait for the owner). Each changed surface was read in its maintained
reference and checked against its source and tests in both directions. Older guidance
was checked only where a change touched it, plus the documentation map, the test guide,
the refresh flow's source table and the counts a new workflow or test file can leave
stale. Read-only GitHub API calls confirmed the workflow runs, the Pages source and the
commit status that the guides state. No worker was delegated, and the dispositions are
those of the first refresh.

### Coverage and corrections of the second refresh

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| An idle participant revived by its own next action (#825) | [Runtime](../agent-cooperation/runtime.md#registration-and-responses), [protocol, section 9](../agent-cooperation/protocol.md#9-liveness-and-recovery), [Agent cooperation](../agent-cooperation/README.md) | `_idle` and `_revive_idle` in `src/cooperation/service.py`, and the `apply` path that advances the generation after the reviving call; the docstring of the mailbox's liveness refresh in `src/cooperation/mailbox.py`; the new tests in `tests/test_cooperation_service.py` and `tests/test_cooperation_mcp.py` | Corrected: the [mailbox workflow](../agent-cooperation/runtime.md#mailbox-workflow) still said that only `recover` ends a suspicion, as the mailbox docstring did before #825 rewrote it; an idle participant's own next `cooperation_apply` ends it too. Verified unchanged: the paragraphs #825 wrote, including that a restart's suspicion (`coordinator_restart`), a relayed call and a `cooperation_register` never revive, and that a recovery clears the checkpoint; the overview names explicit recovery without calling it the only way back |
| Copilot requested for autodev pull requests by the sweep only, after each Documentation run of a pull request (#827, #830) | [Cloud runs](../cloud-runs.md#cloud-environment-with-agents-core), [test guide](../../tests/README.md) | `.github/workflows/copilot-review-autodev.yml` (`workflow_run` on `Documentation` `completed`, the schedule as the fallback, one condition for the job and its concurrency group, open non-draft autodev pull requests into `dev` from this repository), `.github/workflows/documentation-quality.yml` (`pull_request` without a filter), `tests/test_workflow_permissions.py`; run 47642444595, for #825's branch, ended in `startup_failure` on `pull_request_target` | Verified unchanged: the guide and the test guide row |
| GitHub links open in a new tab (#828) | [Roadmap map](../roadmap-map.md#zoom-levels) | `link` in `scripts/templates/roadmap-map/map.js` (`target` `_blank` and `rel` `noopener noreferrer` for `github.com`), `test_github_links_open_in_a_new_tab_and_the_map_links_stay` | Verified unchanged |
| The map rebuilds on the events that change it (#831) | [Roadmap map](../roadmap-map.md#deployment), [test guide](../../tests/README.md) | The `issues`, `issue_comment` and `workflow_run` triggers of `.github/workflows/roadmap-map.yml` and the build condition its concurrency group shares, `tests/test_roadmap_map.py`; the deploy job succeeded on `main` after the first promotion's merge | Corrected: the guide's opening still said the map is rebuilt every 20 minutes, which its Deployment section now calls the fallback, and Deployment said the map goes live after the next promotion, though it has deployed from `main` since the first; it now says that a change to the workflow, these triggers included, takes effect once a promotion brings it to `main` |
| Pull requests no issue on the map names that wait for the owner (#832) | [Roadmap map](../roadmap-map.md#pull-requests-waiting-for-you), [test guide](../../tests/README.md) | `owner_pull_candidates`, `owner_pull_ready` and `read_live` in `scripts/roadmap_map.py`, `renderSlot` and `slots` in `map.js`, `tests/test_roadmap_map.py` and its fixture; the combined status of `b48a6a6c` reads `total_count` 0, `state` `pending` | Verified unchanged: the candidates, the readiness rule, the cap of six and its note, `owner_pulls`, `checks: read`, the budget of 38 requests at every bound (26 plus 12) under `MAX_REQUESTS` 40, the four tests that run the page's JavaScript and the fixture's only login, Copilot's |
| Development roadmap (#825) | [Roadmap](../roadmap.md) | #825's body closes #620, one of the eight issues W0 names; #620 is still open, since a merge into `dev` closes nothing | Corrected: the Status line said nothing in the plan is implemented yet; it now dates that to 2026-12-04, says that #825 has fixed #620 in `dev` and links the roadmap map for each issue's stage. Its first date, which the map's parser takes as the snapshot, is unchanged |
| Documentation map, test guide and the refresh flow's source table | [Documentation map](../README.md), [test guide](../../tests/README.md), [refresh flow](../../flows/documentation-refresh.md) | `git diff --name-status origin/main origin/dev`: 16 changed files, none added | Verified unchanged: the rows for cooperation, cloud sessions and the roadmap map and their sources; the new cooperation tests fall under `test_cooperation_*.py` |
| Calendar version and the pre-promotion record | [Releases](../releases.md#prepare-a-promotion) | `VERSION`, `plugins/agents-core/.claude-plugin/plugin.json` | Corrected: `26.12.06.2124`, written by `python3 scripts/bump_plugin_version.py --base origin/main`; step 3 now links [Before the second promotion](#before-the-second-promotion) |

### Before the second promotion

- `VERSION` was `26.12.06.0757`, the version `main` holds and its tag names. This
  branch carries `26.12.06.2124` in `VERSION` and the plugin manifest, and
  `python3 scripts/bump_plugin_version.py --check --base origin/main` against `4254dff7`
  reports `changed` false and `checked` true.
- This record's pull request carries the documentation and the version for the
  promotion; the promotion head is frozen after it merges. A pull request merged into
  `dev` after it and before the head is frozen, one the cloud autodev run opens on its
  own included, needs a delta here.
- Still owed at the frozen promotion head: the release checks, current-head CI, the bot
  reviews and the owner's decision. After the merge: the tag and GitHub Release at the
  exact merge commit and the release run's own scan.
- The new triggers run only from `main`, so the promotion is their first live run: a
  Documentation run of a pull request should start a Copilot sweep, an issue edit or a
  pipeline comment should rebuild the roadmap map, and the `startup_failure` runs that
  `main`'s copy of `copilot-review-autodev` still starts on `pull_request_target`, the
  latest at 21:08Z for #832's branch, should stop.

### Checks of the second refresh

Run from the worktree root on macOS, with `src` resolving to the worktree:

- `git diff --check`: no output.
- `python3 scripts/bump_plugin_version.py --check --base origin/main`: `changed` false,
  `checked` true.
- `scripts/check_docs.py`, with `markdown-it-py` from `uv`: "Checked 203 Markdown
  files; 0 navigation/tool-index errors."
- The release checks of [step 3](../releases.md#prepare-a-promotion) and the roadmap
  map's tests, on Python 3.11 from `uv`: `tests/test_release_version.py`,
  `tests/test_bump_plugin_version.py`, `tests/test_version.py`,
  `tests/test_workflow_permissions.py`, `tests/test_vulnerability_gate.py` and
  `tests/test_roadmap_map.py`: 393 passed, 1 skipped, a check of inherited handles that
  only Windows runs. `tests/test_version.py` imports the engine and the daemon app, so
  `numpy`, `pydantic` and `starlette` joined `pytest`, `pyyaml` and `python-dotenv` in
  the environment.
- Not run: the full regular suite, the cooperation tests (this refresh changed no
  source), a live build of the map and external URLs.

### Delta for #834

[#834](https://github.com/IEZhu/Agents/pull/834) merged into `dev` as `6d4fd3d7` after this
refresh froze its range. It answers a review finding on #832 that arrived after that pull
request had merged: the open pull requests into `dev` were requested in GitHub's default
order, by creation, while the map picks the pull requests that wait for the owner from the
first two pages by their latest update.

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| The order of the open pull requests read (#834) | [Roadmap map](../roadmap-map.md), "What a run reads" | `read_live` in `scripts/roadmap_map.py` requests `sort=updated&direction=desc`; `test_open_pull_requests_are_read_newest_update_first` in `tests/test_roadmap_map.py` | Corrected in #834 itself: the guide says both pull request lists come most recently updated first |
| An open issue counted as in_dev (#834) | [Roadmap map](../roadmap-map.md), "What a run reads" | `build_data` keeps closed pull requests from the 90 days before the snapshot or since, within the list's page bound | Corrected in #834 itself: the guide no longer says every issue delivered before the snapshot is in_dev, only one whose closing pull request is within that window and bound |

### Delta for #845

[#845](https://github.com/IEZhu/Agents/pull/845) carries the fixes that the review of the
second promotion, [#836](https://github.com/IEZhu/Agents/pull/836) on `91adbf02`, asked for,
and the findings of its own three review rounds. Two of the promotion review's four findings
were defects in `dev`; one was declined in its thread and one, a relayed action that never
checks the relaying parent's generation, predates this range and is filed as
[#843](https://github.com/IEZhu/Agents/issues/843).

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Recovery of a relaying parent and of a relay-only child (#845) | [Cooperation runtime](../agent-cooperation/runtime.md), [protocol, section 9](../agent-cooperation/protocol.md#9-liveness-and-recovery) | `_idle` refuses a claim holder and `_recover` accepts `released` evidence with an inspected release-ready checkpoint, in `src/cooperation/service.py` | Corrected in #845: a parent comes back with one call of its own only when it qualifies, otherwise with its own `recover`; a qualifying child without a channel of its own comes back through a relayed `recover` |
| A `stale_generation` about a binding a recovery left behind (#845) | [Cooperation runtime](../agent-cooperation/runtime.md) | `_check_bindings` and `_propose` in `src/cooperation/service.py` | Corrected in #845: it is an agreement matter whoever it names; a proposed agreement is acknowledged again, a suspended one gets a revision, and a committed, active or checkpointed one is replaced by a fresh agreement |
| A retry of an earlier operation ID (#845) | [Protocol, section 9](../agent-cooperation/protocol.md#9-liveness-and-recovery), [cooperation runtime](../agent-cooperation/runtime.md) | `apply` returns the stored receipt before `_revive_idle` runs | Corrected in #845: a retry returns its receipt and revives nobody |
| The Waiting for you slot of the map (#845) | [Roadmap map](../roadmap-map.md) | `.wm-list[data-list="you"]` in `scripts/templates/roadmap-map/map.css`; `test_the_waiting_slot_wraps_so_its_pull_requests_stay_visible` in `tests/test_roadmap_map.py` | Changed in #845, no guide change needed: above 760px the slot now wraps, shows one to three rows by the window's height and scrolls the rest, and below it grows with the page; the guide does not describe the slot's layout. Headless Chrome screenshots at 1280×800, 800×300 and 400×900 were checked |

### Delta for #859

[#859](https://github.com/IEZhu/Agents/pull/859) carries the fixes that the second review of
[#836](https://github.com/IEZhu/Agents/pull/836) asked for, on `a88fbcd5`, the head after #845 and
[#837](https://github.com/IEZhu/Agents/pull/837) merged. Copilot found nothing. Of CodeRabbit's three
findings, one was a gap in the order #837 states; one, a child registration that never checks the
parent's generation, predates this range and joins [#843](https://github.com/IEZhu/Agents/issues/843);
and one was declined: the map's Waiting for you label can describe a head pushed during the map's own
read, while its data records the head it checked and the push triggers the next rebuild.

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| A retried heartbeat whose `ok` arrives after the 120 seconds ran out (#859) | [Cooperation runtime](../agent-cooperation/runtime.md), the [pr-review flow](../../flows/pr-review.md), item 4 of the allowance procedure | `apply` answers a retry from its stored receipt before any liveness check, in `src/cooperation/service.py`; `test_a_late_ok_on_a_retried_heartbeat_does_not_keep_the_allowance` in `tests/test_cooperation_mailbox.py` | Corrected in #859: the late `ok` proves nothing, so the holder uses nothing under the claim, reads a snapshot and, when it shows itself suspected, recovers and acquires again; `REGISTER_GUIDANCE` says the same and its test pins the clause |

### Delta for #837 to #857, #852 and #863

When this delta was written, the head of [#836](https://github.com/IEZhu/Agents/pull/836) was `06a5575a`, the merge of #859. Between #845 and #859 eight more pull requests merged into `dev`, five of them the cloud autodev's stack (#837, #839, #841, #846 and #850, on `claude/autodev-*` branches): [#837](https://github.com/IEZhu/Agents/pull/837), [#839](https://github.com/IEZhu/Agents/pull/839), [#841](https://github.com/IEZhu/Agents/pull/841), [#842](https://github.com/IEZhu/Agents/pull/842), [#846](https://github.com/IEZhu/Agents/pull/846), [#850](https://github.com/IEZhu/Agents/pull/850), [#851](https://github.com/IEZhu/Agents/pull/851) and [#857](https://github.com/IEZhu/Agents/pull/857). Two of them change a maintained reference, and each did so in the same pull request, as do [#852](https://github.com/IEZhu/Agents/pull/852), which runs the regular suite on three platforms, and [#863](https://github.com/IEZhu/Agents/pull/863), which the final review of the promotion asked for. Those two were still open when this delta was written; both merged into `dev` on 2026-12-08, #863 at 06:14Z and #852 at 07:01Z, before the promotion's final head `82075867`.

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| The order a claim holder keeps (#837) | [Cooperation runtime](../agent-cooperation/runtime.md), the [pr-review flow](../../flows/pr-review.md), item 4 of the allowance procedure | `REGISTER_GUIDANCE` in `src/cooperation/service.py`; `test_registration_guidance_states_the_claim_holders_order` in `tests/test_cooperation_service.py` | Corrected in #837 itself: the registration guidance, the runtime document and the flow state one order, and the test pins it clause by clause |
| Stacked autodev pull requests on the map (#842) | [Roadmap map](../roadmap-map.md) | `pulls_toward_dev` in `scripts/roadmap_map.py`; `test_a_stacked_pull_request_links_its_issue_in_review` and the other stacked-pull-request tests in `tests/test_roadmap_map.py` | Corrected in #842 itself: the guide says the map reads the pull requests stacked on those into `dev` and links their issues |
| The regular suite on Linux, macOS and Windows, less each platform's exclusions (#852) | [Test guide](../../tests/README.md), the Full suite paragraph | `.github/workflows/full-suite.yml`; the shard plugin `tests/ci_shard.py` and the Windows exclusions in `tests/conftest.py`; `tests/test_ci_shard.py` | Corrected in #852 itself: the guide describes the workflow, its six shards per platform, the model job and each platform's exclusions |
| The map rebuilds when CodeRabbit's check run succeeds (#863) | [Roadmap map](../roadmap-map.md), "Deployment" | The `check_run` trigger and build condition in `.github/workflows/roadmap-map.yml`; `test_the_map_rebuilds_on_the_events_that_change_it` and `test_only_a_pipeline_comment_builds_and_a_skipped_run_never_takes_the_pages_group` in `tests/test_roadmap_map.py` | Corrected in #863 itself: the guide names the new event and says that Copilot's review and the other workflows' checks start none |

The other six change tests or internal code that no maintained reference describes: #839 counts the work-map fold's copies and scans instead of timing it, #841 names the notification wait window in its test, #846 checks the engine default without reloading the configuration, #850 runs the installer helpers in the test's directory, #851 sees a run's exit on macOS, which has no `os.waitid`, and #857 counts only the selection's own fits in the work-map UI test.

### Limits of the second refresh

- The [pr-review flow's autodev mode](../../flows/pr-review.md#autodev-mode), item 5,
  still tells a runner to record Copilot as not requested for a later head, while
  `copilot-review-autodev`, which runs from `main`, asks for every later head of an
  open, non-draft autodev pull request into `dev`. This refresh was bounded to the
  references the six pull requests changed and left it for the owner.
- The roadmap map guide's figure of about 17 requests for the repository and the lists
  was not measured again: no live build ran.
- The `copilot-review` environment and its secret were not inspected by this refresh. On
  2026-12-07 the environment existed without the secret; the restriction to `dev` and `main`
  that [cloud runs](../cloud-runs.md) asks for is the owner's to set before the secret. A scheduled
  sweep on `main` concluded `success` at 18:54Z, which the job also does without the
  secret.
- GitHub's own rules that the guides rely on, that schedule, `issues`, `issue_comment`
  and `workflow_run` runs use the default branch's copy of a workflow and that
  `pull_request_target` is restricted on public repositories by default, were not read
  again in GitHub's documentation. This repository's evidence is run 47642444595 and
  the later `startup_failure` runs.
- The generated repository memory block of `CLAUDE.md` still counts 46 personas and 14
  workflows against 47 and 17 in the tree, as the first refresh recorded.
- Deterministic checks and fixtures are not live client acceptance.

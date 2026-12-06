# Documentation audit — 2026-12-06

**Status:** recorded audit, 2026-12-06, taken before the `dev` to `main`
promotion. Its review covered `origin/dev` at `926827de`, and a
[delta](#delta-for-820-823-and-824) covers #820, merged at `ed1f1f5e`, and #823 and #824, the
fixes the promotion's own review asked for. It is evidence for those revisions; repeat the [documentation refresh](../../flows/documentation-refresh.md)
for a later one. The [documentation map](../README.md) lists the current reader
entry points.

This records a bounded source-based refresh of Agents-Core at
`926827de1425eef2a3b56de7fb4bd0beaac40eb3` (`origin/dev`, fetched on 2026-12-06),
on branch `agent/docs-refresh-20261206`, before the `dev` → `main` promotion. The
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

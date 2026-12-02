# Documentation audit — 2026-11-26

**Status:** recorded audit, 2026-11-26, taken before the `dev` to `main`
promotion. Its review covered `origin/dev` at `43a1d121`; a
[first delta](#delta-for-756-and-762) covered #756 and #762 at `3a8c624a`, and a
[second](#delta-for-759-760-763-764-765-769-and-770) covers #759, #760, #763, #764,
#765, #769 and #770 at `10e1e6a1`; a
[third](#delta-for-773-776-777-778-779-780-and-785) covers #773, #776, #777, #778, #779,
#780 and #785 at `b5c975a6`; a [fourth](#delta-for-788-and-781) covers #788 and #781 at
`e1c55e6d`, where this record stops. It is evidence for the
revisions named below; repeat the
[documentation refresh](../../flows/documentation-refresh.md) for a later one. The
[documentation map](../README.md) lists the current reader entry points.

This records a bounded source-based refresh of Agents-Core at
`43a1d1219e8a7695c93eddab932cd34b5eb87643` (`origin/dev`, confirmed with
`git ls-remote` on 2026-11-26), on branch `agent/docs-refresh-20261126`, before
the `dev` → `main` promotion. The release baseline is `origin/main`
`19e7e28bf11c71b100c70dd54d767f10f44f3127`, tagged `v26.11.14.1328`. It is
evidence for this revision, not a guarantee that later source or installed
clients match it.

## Method and scope

`git log origin/main..origin/dev` lists 299 commits; `main` holds nine promotion
merges whose content `dev` already contains, so the scope is what `dev` merged
after the last promotion ([#670](https://github.com/IEZhu/Agents/pull/670),
2026-11-15): the 42 pull requests in the table below, #524 and 41 numbered from
#671 to #755. Each changed surface
was read in its maintained reference and checked against its source and tests in
both directions: registered tools and their docstrings in `src/server.py`,
configuration in `src/engine/config.py`, module constants, script options,
workflow steps and test files. Older guidance outside those changes was checked
only where a change touched it, plus the catalogs, counts, the documentation map
and the language policy across the tree.

A script compared every backticked identifier of the changed references with
the source, tests, flows and workflows; each name it did not find was read in
context and is either an external client fact the document dates (listed under
Limits) or notation. A link walk from the documentation map reached every
tracked Markdown file except the protocol section files, which the map links as
a directory, and the frozen legacy reminders, which the
[legacy README](../../scripts/templates/legacy/README.md) lists by name. No worker was delegated: the refresh ran in one session. CodeGraph
was not used; current worktree files were the evidence. The live installation
was only read; all edits stayed in a linked worktree created with `--no-track`
from `origin/dev`.

Dispositions: **corrected** (material drift fixed), **added** (a missing
reference supplied), **verified unchanged** (the bounded check found no required
edit), **historical** (a dated record labelled rather than rewritten), **out of
scope** and **unverified** (with the reason).

## Coverage and corrections

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Validated claims: `claim_record`, `claim_lookup`, `src/claims/`, `src/estimation/`, the warmup hint and the ledger's recent rate (#726, #729, #731) | [Validated claims](../validated-claims.md), [tool index](../mcp-tools.md), [agent guide](../agent-guide.md), [features](../features.md), [architecture](../architecture.md), [test guide](../../tests/README.md), [quality checks](../quality-checks.md), [routing](../routing_flow.md#startup-and-readiness), [model tiers](../subagent-model-tiers.md) | `src/server.py` (`claim_record`, `claim_lookup`, `CLAIM_LOOKUP_MAX`), `src/claims/model.py` (`FAMILIES`, `ROUTES`, the importance needs, `VOLATILITY`, `GATE`), `src/claims/store.py` (limits, `data/claims/claims.jsonl`), `src/engine/warmup_estimate.py`, `src/engine/readiness.py`, `src/engine/subagent_ledger.py` (`ACCEPTANCE_HALF_LIFE_DAYS`), `tests/test_claims.py`, `tests/test_estimation_*.py`, `tests/test_warmup_estimate.py`, `.github/workflows/shared-runtime.yml` | Verified unchanged: parameters, levels, priors, states, limits, errors and the hint. Corrected: the architecture components, the agent guide's persistence line, the test-guide rows and the Shared runtime descriptions in the test guide and quality checks |
| Shared native memory: `read_shared_memory` (#695, #727) | [Shared memory](../shared-memory.md), [repository memory](../memory.md), [tool index](../mcp-tools.md), [README](../../README.md), `CLAUDE.md` repository notes | `src/server.py` (`read_shared_memory`), `src/memory/shared.py` (`get_index` under `data/memory/`, `STORE_NAME`), `src/memory/native.py`, `src/daemon/memory_ui.py`, `tests/test_shared_memory.py` | Verified unchanged. Corrected: the architecture tree, the README's project-memory row, the agent guide's persistence line, a test-guide row. Unverified: the Claude Code and Codex storage facts the guide dates 2026-11-18 were not fetched again |
| Typed turn records and `read_history` by `tag` (#700, #703) | [Turn records](../turn-records.md), [tool index](../mcp-tools.md) | `src/memory/record.py`, `src/memory/history.py`, `tests/test_turn_record.py`, `.github/workflows/workspace-bindings.yml` | Verified unchanged. Added: the test-guide row and the Workspace bindings paragraph |
| Durable memory acceptance, MEM-01 (#524, #694, #703) | [Memory acceptance](../memory-acceptance.md), [repository memory](../memory.md) | `src/memory/history.py` (`fsync` calls), `src/daemon/history_ui.py`, `src/daemon/workspaces.py`, `tests/test_memory_acceptance.py`, `tests/test_history_artifact_safety.py` (`AGENTS_TEST_REQUIRE_SYMLINKS`), `.github/workflows/workspace-bindings.yml` | Verified unchanged. Added: the test-guide row and workflow paragraph |
| Headless profile and activation overhead: `AGENTS_CLIENT_PROFILE`, `AGENTS_TURN_LOG_HOOK`, `ROUTER_SHORTLIST_SIZE`, `ROUTER_COLD_RESOLVE_MARGIN`, `SINGLE_ENCODED_TOOLS`, the section pointer, the bundle trim, procedures moved into tool descriptions, the Stop-hook turn logger, agent catalog cards, `not_a_repository` (#737) | [Configuration](../configuration.md#environment-variables), [routing](../routing_flow.md), [repository memory](../memory.md#turn-logging-by-a-stop-hook), [AGENTS.md](../../AGENTS.md), `CLAUDE.md` repository notes, [legacy templates](../../scripts/templates/legacy/README.md), the evaluation entries of the [map](../README.md#evaluation-guides) | `src/engine/config.py` (defaults and the `_int_env`, `_float_env`, `_choice_env` fallbacks), `src/engine/rules.py` (`HEADLESS_OMITTED_RULES`), `src/engine/persona_bundle.py`, `src/server.py` (`SINGLE_ENCODED_TOOLS`), `src/result_size.py`, `src/reindex.py`, `src/memory/turn_log_hook.py`, `src/memory/describer.py`, `src/engine/protocol_text.py` (`TOOL_PARTS`), `tests/test_client_profile.py`, `tests/test_cold_routing.py`, `tests/test_single_encoded_results.py`, `tests/test_turn_log_hook.py`, `tests/test_reindex_agent_cards.py` | Verified unchanged: every default, range and fallback in the configuration table. Corrected: the architecture tree's `reindex.py` line, which omitted the agent catalog cards |
| Persona restore after a compaction (#743) | [Session readiness](../session-readiness.md#the-restored-bundle), [uninstall](../install.md#uninstall) | `scripts/session_readiness.py` (`RESTORE_PARTS = 12`, `PART_LIMIT = 9500`, `SCAN_BUDGET = 3.0`), `src/uninstall.py` (`READINESS_RESTORE_PARTS`), `tests/test_session_readiness.py` | Verified unchanged. Unverified: the guide's transcript replay counts and timings are a recorded measurement and were not re-run |
| Thread status: attention set last, desktop rename (#680, #744) | [Thread status](../thread-status.md), `rules/rule-thread-status.mdc` | `src/thread_status.py`, `scripts/thread_status.py`, `tests/test_rules.py` (thread-status wording), `.github/workflows/thread-status.yml` | Verified unchanged. Corrected: the test-guide row now names the rule-text step |
| Thread close: the gate ladder, slugs, the miss-rate report and the inventory helper (#699, #714, #716, #717, #728, #730, #749, #750, #755) | [Thread-close flow](../../flows/thread-close.md), [turn records](../turn-records.md#a-rules-recent-miss-rate), [test guide](../../tests/README.md) | `scripts/thread_close_miss_rate.py` (`--workspace`, `--json`, `HALF_LIFE_DAYS = 14.0`, the alias kinds), `scripts/dev/thread_inventory.py`, `tests/test_thread_close_miss_rate.py`, `tests/test_thread_inventory.py`, `.github/workflows/documentation-quality.yml` | Verified unchanged. Added: the miss-rate test in the test guide |
| PR review: reviewer allowance, shared window, cross-PR agreement, resolved threads (#706, #712, #720, #742) | [PR review flow](../../flows/pr-review.md), [cooperation runtime](../agent-cooperation/runtime.md), `docs/agent-cooperation/schemas.json` | `scripts/dev/pr_threads.py` (options and docstring), `src/cooperation/models.py`, `src/cooperation/quota.py`, `tests/test_pr_threads.py` | Verified unchanged at `43a1d121`; #759 and what #765 changed under it are in the [second delta](#delta-for-759-760-763-764-765-769-and-770) |
| Skills and agents: code generation, data intake, clinical lab units, statistical geography, SEC Form 13F (#678, #735, #736, #741) | [Skills](../../skills/README.md), [agent catalog](../../agents/README.md) | `skills/*.mdc` against the skills README, agent frontmatter, `tests/test_data_skills.py`, `.github/workflows/content-checks.yml` | Verified unchanged: every skill file has a README row and its agents name it. Corrected: the agent catalog's total read 45 against 46 persona folders and 46 table rows |
| Flows: consistency audit, verifier accuracy, open-source tuning from an own defect (#673, #677, #732, #748) | [Workflow catalog](../../flows/README.md), [map](../README.md) | the frontmatter of all 22 built-in flows against the catalog's persona paragraphs, `tests/test_flows.py` | Verified unchanged |
| Verifier accuracy measurement (#729, #732, #748) | [Measurement design](../verifier-accuracy-measurement.md), [pilot](verifier-accuracy-pilot.md), [stage 1](verifier-accuracy-stage1.md), [flow](../../flows/verifier-accuracy.md) | `evals/verifier_accuracy/`, `evals/scripts/verifier_accuracy.py`, `tests/test_verifier_accuracy.py` | Historical: recorded results with status lines, not re-run. Verified unchanged: the flow's commands and the map entries. The harness changes of #763 and #770 are in the [second delta](#delta-for-759-760-763-764-765-769-and-770) |
| Worker result rule: an output manifest holds up to 32 entries (#747) | `rules/subagents/rule-worker-result.mdc`, [shared artifacts](../shared-artifacts.md) | `src/schemas/artifacts.py` (`entries` `max_length=32`), `tests/test_subagent_artifacts.py` | Corrected: the artifact tool table now states the 1-to-32 bound |
| Branch names: `agent/` for new work (#752) | [AGENTS.md](../../AGENTS.md), [session playbook](../session-playbook.md), the flows, `CLAUDE.md` | `git grep` for `codex/` in maintained documents: only dated records name such branches | Verified unchanged; the Repository Memory block was refreshed |
| README split and the goal-grouped map (#686, #707) | [README](../../README.md), [install](../install.md), [configuration](../configuration.md), [development](../development.md), [architecture](../architecture.md), [map](../README.md) | `scripts/check_docs.py`, the link walk above, `src/utils/debug_logger.py`, `.github/workflows/vulnerability-scan.yml` | Verified unchanged. Corrected: `AGENTS.md` still sent readers to the README for installation and configuration |
| Legacy reminders v26 and v27 (#691, #704) | [Legacy templates](../../scripts/templates/legacy/README.md) | `python -m src.engine.protocol_text --check`, `tests/test_protocol_text.py` | Verified unchanged |
| CI selection: the pytest bound, journal tests, inventory tests (#671, #703, #755) | [Test guide](../../tests/README.md), [quality checks](../quality-checks.md), [memory acceptance](../memory-acceptance.md) | `.github/workflows/*.yml` run steps | Corrected and added: see the rows above |
| Plugin directory refusal of `26.11.14.1328` (#672) | [Claude plugin](../claude-plugin.md), [distribution ledger](../distribution.md) | The owner's portal evidence as recorded | Unverified: the owner-only portal cannot be read from this session; the dated record stands |
| Repository Memory block of `CLAUDE.md` | `CLAUDE.md` | `describe_repo(force_refresh=True)` and `write_repo_summary` for this worktree, hash `ab1c6470` | Corrected: the block of 2026-11-19 counted 89 skills, 21 flows, 34 tools in `src/server.py` and four memory tools. The writer names the block after the worktree directory; its heading was set back to `Agents` |
| The work map, [#756](https://github.com/IEZhu/Agents/pull/756) | Its own documentation on `agent/workmap` | `gh pr view 756`: open against `dev`, head `e696517541bff96a911823881691f419a044abc0` on 2026-11-26 | Out of scope at `43a1d121`: not merged yet. It merged later that day; see the [delta](#delta-for-756-and-762) |

## Delta for #756 and #762

`6d6213f6` merged `origin/dev` at `3a8c624a13cd861d7171c3187e927295cb849e32` into this
branch, adding two pull requests to the review above:
[#756](https://github.com/IEZhu/Agents/pull/756), the work map (`workmap_update`,
`workmap_view`, `workmap_submit`, `src/workmap/`, `src/safe_store.py`, the `orchestrate`
flow, [the plan](../workmap-plan.md) and its
[implementation plan](../proposals/workmap-implementation-plan.md)), and
[#762](https://github.com/IEZhu/Agents/pull/762), which moved the documents no source
file names into `docs/proposals/` and `docs/records/`, this record among them. The
merge itself brought the tool index, the architecture tree, the worker contract, the
model-tier guide and the moved links; this pass covered the rest of the reader-facing
references.

| Surface | Change in this pass | Source checked |
|---|---|---|
| [README](../../README.md) | Added: the work map in the delegated-workers row and a task-table row with its tools and the `orchestrate` flow | `src/server.py` (`workmap_update`, `workmap_view`, `workmap_submit`, the `workmap_node` and `workmap_inputs` arguments of `get_subagent_context`) |
| [Features](../features.md) | Added: a Work map row and note 10; partial outside Claude Code, the only client where a worker was seen to reach the server's tools | `_workmap_call` (`require_root`), the [spike](../workmap-plan.md#spike-of-2026-11-25) |
| [Agent guide](../agent-guide.md) | Added: a task row, the bound-package steps and `data/workmap/` in the persistence line | `src/workmap/store.py` (`DIRECTORY`), `src/workmap/binding.py`, `flows/orchestrate.md` |
| [Architecture](../architecture.md) | Corrected: the tree listed two of the three work-map tools. Added: a Work map component | `src/server.py`, `src/workmap/` |
| [Documentation map](../README.md), [shared artifacts](../shared-artifacts.md) | Added: a delegation row for the map; `workmap_inputs` and its refusal with `artifact_manifest` | `src/workmap/binding.py` (`invalid_request`) |
| [Test guide](../../tests/README.md) | Added: a Work map row and the CI steps that run its tests; the single-encoded row says which tools `test_single_encoded_results.py` calls and that `describe_repo` and the work-map tools are covered there only by the listed-schema check | `tests/test_workmap_*.py`, `tests/test_single_encoded_results.py`, `.github/workflows/shared-runtime.yml`, `.github/workflows/documentation-quality.yml`, `SINGLE_ENCODED_TOOLS` |
| `CLAUDE.md` | Added: a repository note on the map. The Repository Memory block this pass regenerated (hash `3598eef5`; the previous text counted 34 `@mcp.tool` handlers, 51 tools, 22 flows and 268 test files) was superseded by #766, which regenerated it on `dev` after #760 and #759 (hash `a91aa780`); the merge keeps #766's block unchanged | `describe_repo(force_refresh=True)` and `write_repo_summary` for this worktree, then a comparison of the merged block with `dev`'s |
| [AGENTS.md](../../AGENTS.md), [agent catalog](../../agents/README.md), the six artifact tools of [shared artifacts](../shared-artifacts.md) | Verified unchanged: no tool count or list the merge made stale | `src/artifacts/tools.py`, `src/server.py` |

Tool count at `3a8c624a`: 37 handlers decorated `@mcp.tool` and 3 registered through
`protocol_tool` in `src/server.py`, 6 from `TOOL_NAMES` in `src/artifacts/tools.py`
(the keys of `REQUEST_MODELS` in `src/artifacts/service.py`) and 8 from `TOOL_NAMES` in
`src/local_inference/tools.py`: 54, three more than the review above found. Built-in
flows are 23 with `orchestrate`.

Checks of the delta, run from the worktree root with the installation's Python
environment and `markdown-it-py` on `PYTHONPATH`, which that environment lacks:
`scripts/check_docs.py` reported "Checked 198 Markdown files; 0 navigation/tool-index
errors.", `python -m src.engine.protocol_text --check` listed nothing, and
`tests/test_check_docs.py` gave 9 passed. The full suite and the work-map tests were
not run; this pass changed documentation only.

## Delta for #759, #760, #763, #764, #765, #769 and #770

`origin/dev` is at `10e1e6a1e18c4d957523bcfca8bf1d34460655f5`, the merge of
[#770](https://github.com/IEZhu/Agents/pull/770) (`git ls-remote origin` on 2026-11-28;
`main` is still `19e7e28b`). Nine pull requests merged between `3a8c624a` and it. Two
belong to this record already: [#766](https://github.com/IEZhu/Agents/pull/766)
regenerated the Repository Memory block of `CLAUDE.md`, which the first delta names, and
[#767](https://github.com/IEZhu/Agents/pull/767) carried this record and that delta. This
pass covers the other seven, each read against source and tests at that head. A pull
request description was read as a claim, never copied as evidence.

| Surface (pull requests) | Change in this pass | Source checked |
|---|---|---|
| [PR review flow](../../flows/pr-review.md) (#759; #765 changed what it cites) | Corrected: the overlap step said a `propose` answers `stale_generation` while any participant it binds is `suspect`. Since #765 a `propose` checks liveness only for the proposer and for a cancelled party, so the step now says that a `suspect` peer blocks neither the `propose` nor a consent it gave, must `recover` before it can acknowledge, and has an hour by default, a day at most, to do so. Verified unchanged: the `claim_lookup` and `claim_record` steps for the merge gating and the reviewer allowance key, and the claim states they name | `src/cooperation/service.py` (`apply`, `_check_bindings`, `_reconcile`), `src/cooperation/models.py` (`AgreementTerms`), `tests/test_cooperation_service.py` (`test_turn_based_sessions_commit_an_agreement_minutes_apart_across_a_recover`), `src/server.py` (`claim_record`, `claim_lookup`), [validated claims](../validated-claims.md) |
| [Cooperation runtime guide](../agent-cooperation/runtime.md), [protocol](../agent-cooperation/protocol.md), [`schemas.json`](../agent-cooperation/schemas.json) and the `cooperation_register` description (#765) | Verified unchanged: each rule the pull request documents, namely the acknowledgement window (3600 seconds, at most 86400), consent bound to the generation that gave it, liveness needed to execute only, a commit straight into `suspended` when a consenting party has gone quiet, and `stale_generation` naming the party. Corrected: the runtime guide said a born-suspended agreement's assignments exclude every other session, without the allowance case it describes above. Unverified: the protocol's 44-minute gap between one session's journal actions on 2026-11-26 is a field observation, not source | `src/cooperation/models.py`, `src/cooperation/service.py` (`_acknowledge`, `_acquire`, `_stale_assignment`, `_recover`), `tests/test_cooperation_models.py` (the stored schema, the window bounds), `tests/test_cooperation_service.py` (the six regression tests), `python -m src.engine.protocol_text --check` |
| [Test guide](../../tests/README.md), [quality checks](../quality-checks.md), [user sync guide](../user-sync.md) (#760) | Verified unchanged: the test guide's paragraph on four Windows jobs and two macOS jobs, the User sync row of the quality guide, which states scope and no job count, and the user sync guide's line that the Windows and macOS jobs set `AGENTS_TEST_REAL_SECRET_STORE` | `.github/workflows/user-sync.yml` (the matrix, the `-p tests.ci_shard` step), `tests/ci_shard.py` (`shard_settings`, `shard_for`) |
| [Measurement note](../verifier-accuracy-measurement.md), [flow](../../flows/verifier-accuracy.md), [stage 1 report](verifier-accuracy-stage1.md) (#763, #770) | Verified unchanged: the stage cut, the seed refusal, the `seed` field and the interim look (the note's paragraph on schedule and stages, the flow's steps 5 and 6), and the run lock taken before the load (the note's paragraph alone, which the flow does not mention). Corrected: the stage 1 report called the cut it ran with the current one; it now says what changed and links the note. Left open: nothing describes the new Verifier accuracy workflow, see below | `evals/verifier_accuracy/runner.py` (`stage`, `check_seed`, `first_half`, `load`, `Runner.run`), `evals/verifier_accuracy/control.py` (`RECORD_KEYS`, `exclusive`, `RunLock`), `evals/verifier_accuracy/builder.py` (`build`, `discard`), `evals/scripts/verifier_accuracy.py`, `tests/test_verifier_accuracy.py`, [#733](https://github.com/IEZhu/Agents/issues/733#issuecomment-7193468521) (the owner's decision of 2026-11-26) |
| [Map](../README.md#plans-research-and-recorded-results) and the records it lists (#764) | Verified unchanged: of the 50 targets that section links, 47 open with the title and a `**Status:**` line, 2 are the exempt generated reports and 1 is the maintained [agent cooperation reference](../agent-cooperation/README.md), which has none; none of the 47 tracked Markdown files under `docs/` that the section does not link has one. The statuses' claim that local inference and its Redis backend are disabled by default matches the code | a script over the section's links and `git ls-files docs`, `src/local_inference/config.py` (`OwnerConfig.enabled`, `RedisConfig.enabled`), `env.example` |
| `CLAUDE.md` repository notes and Repository Memory block (#764, #769) | Verified unchanged: the commit format, the branch names, the English-only rule and the status-line convention, which [AGENTS.md](../../AGENTS.md#make-changes), [CONTRIBUTING.md](../../CONTRIBUTING.md) and the map state the same way, and every catalog count of the block (46 personas, 93 skills, 57 implants, 8 always-on and 6 worker rules, 23 flows, 54 tools, 273 test files). Left open: the block counts 14 workflows and the tree has 15, see below | `git ls-files`, `src/server.py`, `TOOL_NAMES` of `src/artifacts/tools.py` and `src/local_inference/tools.py` |
| [Calendar releases](../releases.md#prepare-a-promotion) | Corrected: step 3 linked the pre-promotion section of the 2026-10-25 record, a historical record since 2026-11-26; it links this record's | the [status line of the 2026-10-25 record](documentation-audit-2026-10-25.md) |

Open at this head, in files that other branches change and this pass leaves alone:

- `tests/README.md` describes the Documentation and User sync workflows but not the
  Verifier accuracy one (`.github/workflows/verifier-accuracy.yml`), which runs
  `tests/test_verifier_accuracy.py` on macOS for a change under
  `evals/verifier_accuracy/`, `evals/scripts/verifier_accuracy.py`, that test file or
  the workflow itself.
- The Repository Memory block of `CLAUDE.md` counts 14 workflows; the tree has 15.
  Regenerate it with `describe_repo(force_refresh=True)` and `write_repo_summary`
  once the branches that change `CLAUDE.md` have merged.

This delta stops at `10e1e6a1`. [#773](https://github.com/IEZhu/Agents/pull/773) was an
open draft on 2026-11-28, and whatever else merges into `dev` after this head is outside
it: a final delta covers those pull requests and the two open items above before the
promotion head is frozen.

Checks of the second delta, run from the worktree root with Python 3.13 and `src`
resolving to the worktree: `scripts/check_docs.py` reported "Checked 198 Markdown files;
0 navigation/tool-index errors." at the base and after the edits (no document was added),
`python -m src.engine.protocol_text --check` listed nothing and `git diff --check`
printed nothing. Tests: `tests/test_check_docs.py` and `tests/test_flows.py` 51 passed;
`tests/test_flows_ui_page.py`, `tests/test_schedules_report.py` and
`tests/test_schedules_stages.py`, which also read the PR review flow, 323 passed;
`tests/test_cooperation_models.py`, `tests/test_cooperation_service.py` and
`tests/test_cooperation_instructions.py` 183 passed; `tests/test_verifier_accuracy.py`
115 passed; the nine files of the flow's routing-instructions row 431 passed and 61
skipped. The full suite and the native CI jobs were not run; this pass changed
documentation only.

## Delta for #773, #776, #777, #778, #779, #780 and #785

`origin/dev` is at `b5c975a6543483c2b8d5dfa5b234a54acf1a80d0`, the merge of
[#785](https://github.com/IEZhu/Agents/pull/785) (`git fetch origin` on 2026-12-01;
`main` is still `19e7e28b`, tagged `v26.11.14.1328`). Eight pull requests merged between
`10e1e6a1` and it; [#775](https://github.com/IEZhu/Agents/pull/775) carried the second
delta itself, so this pass covers the other seven, each read against source and tests at
that head, in a linked worktree on branch `claude/release-bump-docs`. Two prepared workers
read disjoint halves and reported corrections with their evidence; the integrator applied
them after checking every citation against the files, and no worker edited anything. A row
that says verified unchanged rests on a worker's reading of the sources named beside it. A
pull request description was read as a claim, never copied as evidence.

| Surface (pull requests) | Change in this pass | Source checked |
|---|---|---|
| [Architecture](../architecture.md), [configuration](../configuration.md) (#773) | Corrected: the module tree called `src/memory/` the headless Stop-hook turn logger, while the same hook logs interactive sessions too, registered with `--interactive`; the `AGENTS_TURN_LOG_HOOK` row said the server tells the model not to call `log_interaction`, which overstates an instruction that asks for no per-turn call and keeps the ones a flow or the user asks for | `src/memory/turn_log_hook.py`, `src/engine/config.py`, `src/engine/protocol/finish.md` (the `hook` and `hook-calls` variants) |
| [Memory guide](../memory.md), [memory acceptance](../memory-acceptance.md) (#773) | Corrected: both described the journal write with no exception, while `journal=false` writes nothing and answers `history.status` `withheld` with `state` `not_written`; the results table now carries that row. Verified unchanged: the turn-logging section, the notice composition, the `--interactive` registration, the entry's fields and the transcript wait | `src/server.py` (`log_interaction`, the `journal` parameter and its early return) |
| [Routing flow](../routing_flow.md) (#778) | Corrected: `get_agent_context` for a flow activation's own agent was said to return a new activation without the `flow-` mark, while a `refresh_persona_context` or a `force_reload` restore of that activation keeps the mark. Verified unchanged: `previous_persona` only with a flow persona, null without a descriptor, absent under a flow activation | `src/engine/persona.py` (`keeps_flow`, `leaving_flow`), `tests/test_server_flows.py`, [flows/README.md](../../flows/README.md) |
| [Test guide](../../tests/README.md) (#773, #785 and the second delta's first open item) | Corrected: the Workspace bindings paragraph listed one job's suites, while the `turn-log-hook` job runs three more on the same three platforms with Python 3.11 only; no row covered the Work map tab, although the History, Memory and Autodev tabs each have one; the Verifier accuracy workflow, open since the second delta, now has its paragraph | `.github/workflows/workspace-bindings.yml`, `.github/workflows/verifier-accuracy.yml`, `tests/test_workmap_ui.py`, `tests/flows_ui_page_harness.mjs` |
| [Documentation map](../README.md), [architecture](../architecture.md) (#785) | Corrected: the work-map row named neither `src/daemon/workmap_ui.py` nor `tests/test_workmap_ui.py` and linked no web view, and the `workmap/` line of the module tree left out `web.py`, so the read-only Work map tab was reachable from the map only through the daemon guide | `src/daemon/workmap_ui.py`, `src/workmap/web.py` |
| [Shared memory](../shared-memory.md) (#780) | Corrected: the project name was said to replace every character but letters and digits, while `SANITIZE` keeps only ASCII letters and digits, so a non-ASCII letter goes too. Verified unchanged: the chunk budget, the fingerprint order and the ASCII case rule | `src/memory/shared.py` (`CHUNK_CHARS`, `TITLE_CHARS`, `SANITIZE`, the index pass), `src/memory/native.py` |
| [Autodev sequence](../autodev-sequence.md), [plan](../autodev-plan.md), [guards](../autodev-guards.md) (#776) | Corrected: a blocked submit stage read as taking the paragraph's branch move with it, while the stage exports and leaves the branch at `refs/heads/<branch>`. Verified unchanged: the plan's protected- and control-path blocks, entry for entry against the two `.github` list files, and the guards' allowlist paragraph | `src/schedules/sequence.py`, `.github/autodev-protected-paths`, `.github/autodev-control-paths`, `tests/test_schedules_paths.py`, `tests/test_schedules_scan.py` |
| [Cooperation runtime](../agent-cooperation/runtime.md), [protocol](../agent-cooperation/protocol.md) and [`schemas.json`](../agent-cooperation/schemas.json) (#779) | Verified unchanged: `_live_until`, the subject-only `last_seen`, the 300-second interval and the error schema, and no maintained document states the 120-second rule; `participant_id` was already exported and test-pinned | `src/cooperation/service.py`, `src/cooperation/models.py`, `tests/test_cooperation_models.py` |
| [Work map plan](../workmap-plan.md), [daemon guide](../shared-mcp-daemon.md), [tool index](../mcp-tools.md) (#785) | Verified unchanged: the four GET routes and their parameters, the five-second poll, 2 MiB, 2,000,000 characters, 20 maps, the page header, the two threads, and the footer rule that `workmap_view`'s description carries. Unverified: the plan's `+175 characters` for the two tool descriptions was not re-measured in this pass | `src/daemon/workmap_ui.py`, `src/workmap/web.py`, `src/workmap/store.py`, `src/daemon/flows_ui.py`, `src/engine/protocol/delegation.md`, `python -m src.engine.protocol_text --check` |
| [Calendar releases](../releases.md#prepare-a-promotion), steps 1 to 3 | Run, not changed: no commit is unique to `main`, so no hotfix goes back to `dev` first; the version bump is in this branch and its check passes | `git log --left-right --no-merges origin/main...origin/dev`, `git tag --points-at origin/main`, `scripts/bump_plugin_version.py --check --base origin/main` |

Open at this head:

- The Repository Memory block of `CLAUDE.md`, the second delta's other open item, now
  drifts in three numbers: 14 workflows against 15, `37 @mcp.tool and 3 @protocol_tool`
  against 36 and 4, because #785 made `workmap_view` a protocol tool, and 273 tracked
  `tests/test_*.py` files against 277, since #781 added `tests/test_user_sync_ahead.py`
  after this head. This pass left the block to a regeneration from the
  main checkout instead of editing the managed section by hand, because
  `write_repo_summary` titles the block after the basename of its `repo_path`
  (`src/memory/describer.py`), so the run from a linked worktree that
  [step 2](../releases.md#prepare-a-promotion) prescribes would name it after that
  worktree. The mismatch between the step and the writer is unfixed.
- [#781](https://github.com/IEZhu/Agents/pull/781) and
  [#788](https://github.com/IEZhu/Agents/pull/788) were open at this head and merged into `dev` at 09:07Z on 2026-12-01; each carried
  its own documentation on its own branch: #781 the `docs/user-sync.md` change its review
  covered, #788 the `docs/README.md`, `docs/mcp-tools.md` and
  `docs/agent-cooperation/README.md` changes beside its schema export. The [fourth delta](#delta-for-788-and-781) is that read. The
  release ships whatever `dev` holds at that head, so neither waits on this delta; it is
  the delta that stops at `b5c975a6`, not the release. The overlap with #788 on
  `docs/README.md` and with #781 on `tests/README.md` is recorded as the cooperation
  agreement `release-bump-docs-vs-788-readme-1`: the hunks were in different regions, #788
  merged first, and the release branch was rebased onto `dev` with both hunks intact.
- `.github/workflows/shared-runtime.yml` triggers on `tests/test_workmap_*.py`, but its
  explicit selection names four work-map files without `tests/test_workmap_ui.py`, so the
  Work map tab's reads run only in the full suite. Adjacent to this pass, and not a
  document.

This delta stops at `b5c975a6`. What merges after it, its own pull request,
[#781](https://github.com/IEZhu/Agents/pull/781) and
[#788](https://github.com/IEZhu/Agents/pull/788) among it, is outside it.

Checks of the third delta, run from the worktree root with `src` resolving to the
worktree: `scripts/check_docs.py` reported "Checked 199 Markdown files; 0
navigation/tool-index errors." at the base and after the edits, so no document was added
or orphaned; `python -m src.engine.protocol_text --check` listed nothing, so every
generated protocol surface is current; `git diff --check` printed nothing. The release
checks of [step 3](../releases.md#prepare-a-promotion) —
`tests/test_release_version.py`, `tests/test_bump_plugin_version.py`,
`tests/test_version.py`, `tests/test_workflow_permissions.py` and
`tests/test_vulnerability_gate.py` — reported 227 passed and 1 skipped, with pytest from
the shared installation's Python 3.14 and the documentation checker in an ephemeral `uv`
environment, since this repository's `.venv` is a dangling symbolic link. The full suite
and the native CI jobs were not run; this pass changed documentation and the two version
files only.

## Delta for #788 and #781

`origin/dev` is at `e1c55e6dd00996bac0967a04b22d9f8e83aa2cd8`, the merge of
[#781](https://github.com/IEZhu/Agents/pull/781) (`git fetch origin` on 2026-12-01). The
owner merged [#788](https://github.com/IEZhu/Agents/pull/788) at 09:07:29Z and #781 at
09:07:52Z, the two the third delta left open, and this pass reads each one's documentation
against the merged source from the release branch rebased onto that head. One prepared
worker read both and reported with its evidence; the integrator checked every citation
against the files before applying it.

| Surface (pull requests) | Change in this pass | Source checked |
|---|---|---|
| [User sync](../user-sync.md) (#781) | Corrected: the kept-refs paragraph gated the reflog scan on "a cycle that finds the histories equal" and closed with a sentence that is false for a branch behind the remote. `_keep_dropped_commits` returns early only when the branch holds commits made outside sync, and `_outside_commits` answers none for a branch behind the remote, so such a cycle scans and keeps as well. Verified unchanged: the retained-ref sentence, the 5 MiB limit, all four relation rows, the portable-ref refusal, "never pushed", the 200 bound on both reflog reads, the staging advice and the Tests paragraph | `src/user_sync/engine.py` (`_keep_dropped_commits`, `_outside_commits`, `DROPPED_TIPS`, `_push`), `src/user_sync/scope.py`, `tests/test_user_sync_ahead.py` |
| [Documentation map](../README.md) (#788) | Corrected: the context-size bullet said the audit reports what "activation puts into a client's context", while #788 widened it to each resource's payload and the whole `tools/list` entry, neither of which an activation sends; the script's own first line says "what Agents-Core puts into a client's context" | `evals/scripts/context_size_audit.py` |
| [Context-size audit](../../evals/scripts/context_size_audit.py) (#788), as released `--help` text | Corrected: #788 inserted a closing paragraph between two bullets of the module docstring that `argparse` renders, so `--help` printed a bullet after it. The paragraph now follows the list and says "the tool numbers", because `ProxyToolsMixin` overrides `list_tools` and `call_tool` and appends no resource | `evals/scripts/context_size_audit.py`, `src/daemon/mcp_proxy/exposure.py` |
| [Cooperation schemas](../agent-cooperation/schemas.json), [their README](../agent-cooperation/README.md), [tool index](../mcp-tools.md) (#788) | Verified unchanged, and both figures of that pull request's own description hold: the export is 424,374 bytes at `b5c975a6` and 131,667 at `cdd4ee7c`, all 120 `$ref` values are `#/schemas/<Name>` as `SCHEMA_REF_TEMPLATE` spells it, and re-exporting `json_schemas()` reproduces the committed file exactly, 76 entries with no `$defs` against 38 roots that copied `CheckpointSpec` into nine. The README's wrap-and-rewrite recipe was executed against the merged export and validates | `src/cooperation/models.py`, `docs/agent-cooperation/schemas.json`, a Draft 2020-12 validator over the merged export |
| [Test guide](../../tests/README.md), [cooperation protocol](../agent-cooperation/protocol.md), [runtime](../agent-cooperation/runtime.md), [daemon guide](../shared-mcp-daemon.md), [documentation refresh](../../flows/documentation-refresh.md) (#788, #781) | Verified unchanged: the cooperation row's glob and its schema item, the sync row #781 edited, the evals row, the two flow ownership rows, and the Sync page, which documents the preview API and an illustrative confirmation list rather than the interface labels #781 changed | `tests/test_user_sync_ahead.py`, `src/user_sync/wizard.py`, `src/daemon/flows_ui.html` |

Open at this head:

- The Repository Memory block of `CLAUDE.md` still drifts, now in three numbers against
  this head: 14 workflows against 15, `37 @mcp.tool and 3 @protocol_tool` against 36 and 4,
  and 273 tracked `tests/test_*.py` files against 277. The third delta states why this pass
  leaves it to a regeneration from the main checkout.
- `.github/workflows/shared-runtime.yml` still triggers on `tests/test_workmap_*.py` without
  naming `tests/test_workmap_ui.py` in its selection, as the third delta recorded.

This delta stops at `e1c55e6d`, and the pull request that carries it is the only one open
into `dev` at that head.

Checks of the fourth delta: `scripts/check_docs.py` reported "Checked 199 Markdown files; 0
navigation/tool-index errors." before and after the edits, `python -m
src.engine.protocol_text --check` listed nothing and `git diff --check` printed nothing. The
release checks of [step 3](../releases.md#prepare-a-promotion) reported 227 passed and 1
skipped on the rebased tree, and `scripts/bump_plugin_version.py --check --base origin/main`
answers `changed` false against `19e7e28b`. The repository's pytest suite was not run for
the two merged pull requests, each of which ran its own on its branch, and the worker could
not run it either, because the worktree holds no `.venv`.

## Before the promotion

- `VERSION` was `26.11.14.1328`, the version `main` was released at, so the
  promotion needed the bump of [step 3](../releases.md#prepare-a-promotion). The
  branch `claude/release-bump-docs` carries it: `26.12.01.0745` in `VERSION` and
  the plugin manifest, with
  `python scripts/bump_plugin_version.py --check --base origin/main` against
  `19e7e28b` reporting `changed` false. It reaches `dev` when that pull request
  merges.
- [#756](https://github.com/IEZhu/Agents/pull/756) was open when the review ran;
  it merged first, and the [first delta](#delta-for-756-and-762) re-checked the
  guides against the integrated tree.
- The deltas reach the promotion head: the second stops at `10e1e6a1`, the
  [third](#delta-for-773-776-777-778-779-780-and-785) at `b5c975a6` and the
  [fourth](#delta-for-788-and-781) at `e1c55e6d`, which is `origin/dev`. Only the pull
  request carrying this record is open into `dev` at that head, so freezing the
  promotion head after it merges needs no further delta. Two items the third delta left
  open are still open, and the fourth repeats them.
- Still owed at the frozen promotion head: the release checks, current-head CI,
  the bot reviews and the owner's decision. After the merge: the tag and GitHub
  Release at the exact merge commit, the release run's own scan and the raw
  `main` URLs of `llms.txt`.

## Executed checks

Run from the worktree root with the installation's Python environment and `src`
resolving to the worktree:

- `git diff --check`: no output.
- `scripts/check_docs.py`: "Checked 194 Markdown files; 0 navigation/tool-index
  errors." (193 at the base, with the same result).
- `python -m src.engine.protocol_text --check` and
  `python -m src.engine.subagent_contract_text --check`: nothing listed, exit 0,
  at the base and after the edits.
- `tests/test_check_docs.py`, `tests/test_flows.py`, `tests/test_protocol_text.py`:
  118 passed.
- The tests that read the edited instruction files or catalogs:
  `tests/test_cooperation_instructions.py`, `tests/test_content_checks_workflow.py`,
  `tests/test_instruction_pointers.py`, `tests/test_managed_section.py`,
  `tests/test_data_skills.py`: 508 passed, 37 skipped.
- `scripts/bump_plugin_version.py --check --base origin/main`: fails, as
  expected before the promotion's bump (above).
- Not run: the full regular suite, external URLs and the owner's portal.

## Limits

- External client facts were not fetched again: the Claude Code and Codex memory
  locations and settings in [shared memory](../shared-memory.md), the hook events in
  [session readiness](../session-readiness.md) and [thread status](../thread-status.md).
- Recorded measurements (the restore replay, the verifier pilot and stage 1, the
  cold-ranker margin) are cited as recorded, not reproduced.
- Deterministic checks and fixtures are not live client acceptance.
- The second delta cites two facts that are not in source as recorded: the owner's
  decision of 2026-11-26 to stop the verifier measurement after stage 1, read from its
  [issue comment](https://github.com/IEZhu/Agents/issues/733#issuecomment-7193468521), and the 44-minute gap
  between one session's journal actions that the cooperation protocol gives.
- The second delta's tests ran on macOS with Python 3.13. CI pins Python 3.11 in most
  workflows, adds 3.10 and 3.14 in the Windows installer workflow and 3.13 on Windows in
  Workspace bindings, and leaves the release, issue-agent and vulnerability scan
  workflows on the runner's own Python. It runs on Linux, Windows and macOS, among
  others the new macOS workflow and the seven-job User sync matrix (one Linux job, four
  Windows shards, two macOS shards). None of those was executed here.

# Documentation audit, 2026-12-30

**Status:** recorded audit, 2026-12-30, taken before the January `dev` to `main`
promotion. It covers `7bdeeb49`, a trial merge of `origin/dev` at `d1507d34` with the
pull requests then planned for the release. It is evidence for that revision; repeat the
[documentation refresh](../../flows/documentation-refresh.md) for a later one, and see
[Before the promotion](#before-the-promotion) for what a later head still needs. A
[delta](#delta-for-1139-1185-1187-1199-and-1208) covers what `dev` took after that tree, up to
the head `d1d73e52` of #1208, and a [second one](#delta-for-1167-and-the-merges-of-1213-1214-and-1218)
the merges up to `bb27a76c`. A [third](#delta-for-1027-1070-1076-and-1093) covers the last four
pull requests taken into the release. The [documentation map](../README.md) lists the current
reader entry points.

The previous record is the [audit of 2026-12-06](documentation-audit-2026-12-06.md),
whose last delta ends at the promotion head `82075867`.

## Base and method

The release baseline is `origin/main` `e83c93ce68fcdadbb4fd00913b103a542f9f8035`: the
release tagged `v26.12.06.2124` and
[#1130](https://github.com/IEZhu/Agents/pull/1130), whose change `dev` holds through
[#1138](https://github.com/IEZhu/Agents/pull/1138). The reviewed tree is
`7bdeeb4900336160448216f77f9e75f3644e16f4`: `origin/dev` with the ten pull requests of
[#1143](https://github.com/IEZhu/Agents/pull/1143), the eight of
[#1191](https://github.com/IEZhu/Agents/pull/1191) and its fixes for
[#1144](https://github.com/IEZhu/Agents/issues/1144),
[#1166](https://github.com/IEZhu/Agents/pull/1166),
[#1188](https://github.com/IEZhu/Agents/pull/1188),
[#1187](https://github.com/IEZhu/Agents/pull/1187) and
[#1139](https://github.com/IEZhu/Agents/pull/1139). `dev` moved to `997e3a82` during the
review. Merging that head, or #1191's head `586d955a`, into the reviewed tree changes no
file.

`git log --no-merges origin/main..7bdeeb49` lists 684 commits of 80 pull requests, which
change 396 files, 54 of them `README.md` and files under `docs/`. The review went both
ways and across the pull requests:

- **Source to documentation.** Scripts compared the public tools with their parameters,
  the command-line options and the environment variables of both revisions, and listed the
  324 names in string literals that `src/`, `scripts/` and `bridge/` gained. The 97 that no
  document has are names inside the code and detail codes that come with a message.
- **Documentation to source.** The changed guides were read against the code and tests they
  describe. Of 2,510 backticked names that documentation gained, 414 are not verbatim in the
  source: notation, external names and names a proposal suggests. The sizes of the rule
  `human-decides` and of worker packages, the cooperation schema, the ages in the validated
  claims guide and the request budget of the roadmap map were computed again.
- **Between pull requests.** Each changed behaviour was looked up in every maintained
  document, also in those the range did not touch. That is where most of the stale lists and
  counts below were.

External client documentation and directory states that guides cite were not read again, no
live client was used and no worker was delegated. Dispositions are those of the
[audit of 2026-11-26](documentation-audit-2026-11-26.md#method-and-scope).

## Coverage and corrections

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Decision queue, signed answers and the Decisions tab (#935) | [Decision queue](../decisions.md), [core specification](../decisions-spec/0000-core.md), [shared service](../shared-mcp-daemon.md#flow-editor) | `src/decisions/`, `src/daemon/decisions_ui.py`, `src/daemon/workspaces.py`, `tests/test_decisions_*.py`; the core's SHA-256 is the one `src/decisions/spec.py` pins | Verified unchanged: the guide's limits, options and refusals. Added: README, feature matrix, agent guide, architecture page, discovery index, contributor notes. Corrected: the service guide counted six tabs, not nine, and lacked two of this tab's actions; the routing reference and the tool safety guide counted five and eight single-encoded tools, not ten |
| Gate for sends and for decisions about people, `--skip-human-gate` (#1139) | [Human gate](../human-gate.md), [install](../install.md#one-command-install-macos-and-linux) | `src/decisions/gate.py`, `action.py`, `tools.py`, `allowed.py` and `guarded.py`, `scripts/install_human_gate.py`, `tests/test_human_gate.py`, `tests/test_human_gate_installer.py`, `scripts/setup_cloud_env.sh` | Verified unchanged: states, limits, removal, and that a cloud environment leaves it out. Corrected: the list of setup's defaults, README, agent guide, thread status guide and privacy policy left it out; no page said that an update alone does not install it; the feature matrix said that it holds every action about a person, not those the agent marks. Unverified: the client behaviour it cites from the client's documentation of 2026-12-26 and 2026-12-27 |
| Rule `human-decides`, with the personas and skills that word advice about people (#1139) | [Rules](../../rules/README.md#priority-zero-human-decides), [user rules](../user-rules.md), [worker rules](../subagent-contract.md#worker-rules) | `MANDATORY_RULES` in `src/engine/config.py`, `src/engine/rules.py`, `src/component_toggles.py`, `tests/test_human_decides.py` | Verified unchanged, its measured sizes included |
| Rules `derived-values`, worker completion and waits inside a turn (#943, #944, #1014) | [Rules](../../rules/README.md), [worker rules](../../rules/subagents/README.md), [thread status](../thread-status.md) | `rules/rule-derived-values.mdc`, `rules/subagents/rule-worker-completion.mdc`, `src/thread_status.py`, `tests/test_rules.py`, `tests/test_thread_status.py` | Verified unchanged |
| Worker packages: default budget 24,000, brief preflight, date, a running worker's transcript, a lone `none`, the open output schema, usage counters and the ledger's default (#942, #1047, #1048, #1055, #1056, #1153, #1168) | [Subagent contract](../subagent-contract.md), [model tiers](../subagent-model-tiers.md#ledger) | `src/schemas/subagent.py`, `src/engine/subagent_preflight.py`, `subagent_exchange.py`, `subagent_text.py` and `subagent_ledger.py`, `src/transcript_usage.py`, `tests/test_subagent_preflight.py`, `tests/test_subagent_exchange.py`, `tests/test_subagent_ledger.py` | Verified unchanged: both guides. Added: `AGENTS_SUBAGENT_LEDGER` among the variables. Corrected: the page about the README's recording did not say that the refusal it shows is gone since #1153 |
| Work map: evidence sample, `carry`, cost line, loops and stalls, outcome line, failure classes, `done` (#1038, #1042, #1045, #1049, #1057, #1059, #1077) | [Work map](../workmap-plan.md), [orchestrate flow](../../flows/orchestrate.md) | `src/workmap/`, `tests/test_workmap_*.py` | Verified unchanged: limits, states and the rollout of `done`. Corrected: the plan's Status line named only the evidence sample as a later addition; the documentation map lacked the test of the stall signals |
| Event-storming flow and the issue agent on a work map (#1011, #1037) | [Workflow catalog](../../flows/README.md), [cloud runs](../cloud-runs.md) | `flows/event-storming.md`, `flows/issue-agent.md`, `flows/issue-implementation.md`, `tests/test_flows.py` | Verified unchanged: catalog and personas. Corrected: the cloud guide called `/agent review` no required follow-up, while every plan is a map that only this review verifies |
| Review and closing flows, one CodeRabbit review per round, the merge rule and the thread check (#926, #976, #980, #1021, #1030) | [Session playbook](../session-playbook.md), [review configuration](../review-config.md) | `flows/pr-review.md`, `.coderabbit.yaml`, `scripts/templates/review/`, `scripts/dev/pr_threads.py`, `tests/test_flows.py`, `tests/test_pr_threads.py`, `tests/test_install_review_config.py` | Corrected: the playbook's merge rule lacked Gemini Code Assist as second reviewer. Verified unchanged: the review configuration guide |
| Unattended runner: the broker's thread check, the third trusted bot, Copilot's refusals, the stage prompts (#1021, #1030, #1075, #1139) | [Autodev broker](../autodev-broker.md), [sequence](../autodev-sequence.md), [runner](../autodev-runner.md) | `src/schedules/broker.py`, `gate.py`, `stages.py` and `thread_check.py`, `tests/test_schedules_broker.py`, `tests/test_schedules_gate.py` | Corrected: the runner guide counted findings from two bots, not three. Historical: the table of the [autodev plan](../autodev-plan.md), which names two |
| Validated claims: evidence dates, an end of validity, replacement (#1064) | [Validated claims](../validated-claims.md) | `src/claims/model.py`, `src/claims/store.py`, `tests/test_claims.py` | Verified unchanged: the guide and its table of ages. Corrected: the tool index lacked the four new arguments, and the memory guide called dated evidence future work |
| Journal and notes: a range, dates, actuality, copies of one turn, redaction before the write (#1050, #1063, #1171) | [Repository memory](../memory.md), [memory acceptance](../memory-acceptance.md), [shared memory](../shared-memory.md), [turn records](../turn-records.md) | `src/actuality.py`, `src/memory/entry_actuality.py`, `history_results.py`, `log_safety.py` and `shared.py`, `tests/test_actuality.py`, `tests/test_entry_actuality.py`, `tests/test_log_safety.py`, `tests/test_shared_memory.py` | Corrected: the turn record guide said that the server masks no logged field. Verified unchanged: the others |
| `describe_repo`: what to do about a missing summary, a worktree's name (#804, #1169) | [Repository memory](../memory.md) | `src/memory/describer.py`, `tests/test_describer.py`, `tests/test_server_describe.py` | Verified unchanged: the guide. The generated block of `CLAUDE.md` is stale ([open points](#open-points)) |
| Cooperation: older revisions, relayed calls, allowance reads, refusals that name the cause, the reconnection window, lease renewal, guidance and diagnostics, with its sequence and race tests (#864, #912, #924, #930, #934, #1040, #1052, #1053, #1068, #1152, #1166, #1170) | [Agent cooperation](../agent-cooperation/README.md), [runtime](../agent-cooperation/runtime.md), [protocol](../agent-cooperation/protocol.md) | `src/cooperation/`, `bridge/stdio.py`, `bridge/stdio.mjs`, `tests/test_cooperation_*.py`, `tests/test_python_stdio_bridge.py`, `bridge/test.mjs` | Verified unchanged: the 120 and 3,600 second bounds, `quota_keys`, the errors. Corrected: the whole schema document has 47,788 characters, not 47,708 |
| Service: a committed update or token rotation is finished, not undone (#1077); the pinned MCP SDK | [Shared service](../shared-mcp-daemon.md) | `src/daemon/update.py`, `src/daemon/rotation.py`, `tests/test_daemon_update.py`, `tests/test_daemon_rotation.py`, `pyproject.toml` | Verified unchanged: `recover`. Corrected: the SDK is 1.30.0, not 1.28.1 |
| Protocol text: the default budget, the ledger and work without a bundle (#942, #1048, #1139) | [Routing reference](../routing_flow.md), the managed section of [CLAUDE.md](../../CLAUDE.md) | `src/engine/protocol/`, `scripts/templates/`; `python -m src.engine.protocol_text --check` lists nothing | Verified unchanged: the generated surfaces are current, and the list of legacy reminders holds both new copies |
| The server's date in activations and packages (#1055) | [Routing reference](../routing_flow.md) | `src/engine/clock.py`, `src/schemas/protocol.py`, `tests/test_clock.py` | Verified unchanged |
| Attached flow libraries and agents' notes in library sync (#981) | [Attached libraries](../../flows/README.md#attached-libraries), [library sync](../user-sync.md) | `src/user_flows.py`, `src/user_library.py`, `src/user_sync/scope.py`, `tests/test_flow_libraries.py`, `tests/test_user_sync_memory.py` | Verified unchanged: both guides. Added: tool index, `AGENTS.md`, `CLAUDE.md`, test guide |
| Day map: reader, saved days, command line (#948, #950, #1020 and the fixes for #1144) | [Day map](../day-map.md) | `src/daymap/`, `tests/test_daymap_transcripts.py`, `tests/test_daymap_store.py` | Verified unchanged: the guide. Added: feature matrix, architecture page, discovery index, `CLAUDE.md`, and the saved days in the documentation map |
| Installer on macOS and Linux: Python 3.11 to 3.14 or a private copy, a failed pip (#1154, #1187) | [Install](../install.md#python) | `install.sh`, `scripts/_helpers/python_bootstrap.sh`, `scripts/init_repo.sh`, `tests/test_installer_python.py`, `tests/test_installer_oneliner.py`, `tests/clean_install/` | Verified unchanged: the Python section. Corrected: the discovery index and the [listing text](../distribution.md) required a local Python; the list of setup's defaults lacked the hooks and the shared service; what `--skip-env` and `--skip-index` leave out was not stated; the command that refreshes the instructions named only the system's Python |
| Windows setup: the Python range and the progress of the index (#1156) | [Install](../install.md#after-cloning) | `scripts/init_repo.bat`, `tests/test_installer_windows.py`, `tests/test_installer_indexing.py` | Corrected: the guide named three options and said that `--yes` only stops the sync question; it accepts the hooks, the service and cooperation |
| Session readiness: the Desktop helper and a kept backup (#1111, #1112) | [Session readiness](../session-readiness.md) | `scripts/install_session_readiness.py`, `scripts/session_readiness_mcp.py`, `tests/test_session_readiness.py` | Verified unchanged: the backup. Added: hook copies and instruction sections do not follow an update, what to run then, and the Desktop helper that needs its installer once |
| Removal: project stores stay, the private Python and the gate's entries go (#935, #1139, #1154) | [Uninstall](../install.md#uninstall) | `src/uninstall.py`, `scripts/uninstall.sh`, `tests/test_uninstall.py` | Verified unchanged |
| Telemetry of ONNX Runtime off (#1136) | [Configuration](../configuration.md) | `src/engine/onnx_embedding.py`, `tests/test_onnx_embedding.py` | Verified unchanged |
| Claude Code plugin and its privacy policy | [Plugin README](../../plugins/agents-core/README.md) | `src/uninstall.py`, `src/transcript_usage.py`, `src/memory/turn_log_hook.py`, `scripts/session_readiness.py`, `src/daymap/` | Corrected: the policy named none of a project's stores under `data/` and not the usage ledger, and said that nothing beyond a tool's input is read, while results are read from transcripts and the optional hooks and the day map read them |
| Skills for Telegram messages, reactions and answers inside a deliverable (#940, #979, #1013, #1071) | [Skills](../../skills/README.md), [agents](../../agents/README.md) | The skill files; `scripts/validate_agents.py`: 47 of 47 personas valid | Verified unchanged |
| Roadmap map and roadmap (#960, #962, #1028, #1066, #1130, #1138, #1142) | [Roadmap map](../roadmap-map.md), [roadmap](../roadmap.md) | `scripts/roadmap_map.py`, `scripts/templates/roadmap-map/`, `tests/test_roadmap_map.py` | Corrected: the Review rounds count three bots, not two; the test guide's row lacked the For you, Stack, Changes and Review rounds levels. Verified unchanged: stages, bounds, deployment. Historical: the roadmap's issue lists, a dated plan |
| CI: one runner per operating system, the clean install, expiring scan exceptions, Copilot for stacked pull requests, checks before a push (#936, #984, #1026, #1051, #1128, #1135, #1154) | [Test guide](../../tests/README.md#the-suite-in-ci), [quality checks](../quality-checks.md), [development](../development.md), [releases](../releases.md), [instruction signing](../instruction-signing-core.md) | `.github/workflows/`, `.trivyignore.yaml`, `.github/scripts/check_scan_exceptions.py`, `tests/test_ci_shard.py`, `tests/test_vulnerability_gate.py`, `tests/test_prepush_checks.py`, `tests/test_workflow_permissions.py` | Verified unchanged: no maintained guide names a removed workflow. Corrected: the test guide's list of the Documentation workflow lacked `test_roadmap_map.py` |
| Thread inventory helper (#956, #983, #1015, #1025, #1165) | [Thread-close flow](../../flows/thread-close.md) | `scripts/dev/thread_inventory.py`, `tests/test_thread_inventory.py` | Verified unchanged |
| README recording, Glama badge, submission ledger, neutral example names (#1155) | [Recording](../media/README.md), [submission ledger](../distribution.md), [MCP proxy](../mcp-proxy.md) | `docs/media/`, `README.md` | Corrected: the badge table lacked the Glama badge. Unverified: the directories' states, read on 2026-12-28 and not again |
| Evaluation scripts for the budget, the ledger's switch and the mandatory rule (#942, #1048, #1139) | [Verifier accuracy](../verifier-accuracy-measurement.md) | `evals/verifier_accuracy/`, `evals/scripts/bench_significance.py`, `tests/test_bench_significance.py` | Verified unchanged |
| Watch service design (#861), bot finding classes (#1051) | [Proposal](../proposals/watch-service-design.md), [record](bot-finding-classes-2026-12-23.md) | Their Status lines | Out of scope: a proposal of which nothing is implemented. Historical: a dated measurement |
| `pyarrow` 26.0.1 (#1188) and the combined merge #1143 | [Development](../development.md) | `uv.lock` | Verified unchanged: no document names the version, and the ten pull requests of #1143 are in their own rows |
| Documentation map, contributor instructions and the refresh flow's source table | [Documentation map](../README.md), [AGENTS.md](../../AGENTS.md), [refresh flow](../../flows/documentation-refresh.md) | `git diff --name-status origin/main 7bdeeb49` | Verified unchanged: `AGENTS.md` on the suite in CI. Added to the table: removal, validated claims, work maps, the decision queue, the gate, the day map, context compaction and the vulnerability gate |

## Before the promotion

- **Order.** #1191, #1187 and #1139 have to merge first; the corrections that name the gate
  belong after #1139 and are a commit of their own. A pull request that merges after this
  record and before the head is frozen needs a delta here.
  [#1190](https://github.com/IEZhu/Agents/pull/1190) changes the work map's guides and is
  outside the reviewed tree; [#1189](https://github.com/IEZhu/Agents/pull/1189) changes tests
  only.
- **Version.** `VERSION` still holds `26.12.06.2124`, the version of `main`. The bump of
  [step 2](../releases.md#prepare-a-promotion) is owed.
- **Checks.** Owed at the frozen head: the release checks of
  [step 3](../releases.md#prepare-a-promotion), current-head CI, the reviews and the owner's
  decision.
- **Scan exception.** `.trivyignore.yaml` accepts CVE-2026-137940 until 2027-01-21. From that
  date on the scan fails and a publication is refused.

## Open points

- The generated repository memory block of `CLAUDE.md`, of 2026-12-02, is stale. It counts 46
  personas, 93 skills, 8 rules, 23 flows, 54 tools, 15 workflows and 277 test files; the tree
  has 47, 95, 10, 24, 56, 9 and 303, and three of the four workflows it names are gone. It also
  says that a summary carries the worktree's name, which #1169 ended. Only `describe_repo` with
  `write_repo_summary` may rewrite it.
- Four texts in code and in a flow were stale, and #1191 corrects them after the review: the
  trusted bots in `flows/autodev-gate.md`, which are three as in `gate.TRUSTED_BOTS`, the size of
  the cooperation schema in `src/server.py`, the file time a fact is dated by in
  `src/actuality.py`, and what `--yes` accepts in the header of `scripts/init_repo.bat`.
- The README's recording shows a refusal that the server no longer gives. Its page says so; a
  new recording is the owner's choice.
- The privacy policy of the plugin changed. The owner should read it before the listing is
  updated.

## Executed checks

Run from the worktree root on macOS with Python 3.11, on this branch:

- `python scripts/check_docs.py`: "Checked 215 Markdown files; 0 navigation/tool-index
  errors."
- `python -m src.engine.protocol_text --check` and
  `python -m src.engine.subagent_contract_text --check`: nothing listed, exit 0.
- `git diff --check`: no output.
- The tests that read the changed documents, one file at a time: `tests/test_check_docs.py`,
  `tests/test_flows.py`, `tests/test_claude_plugin.py`, `tests/test_prepush_checks.py`,
  `tests/test_cooperation_instructions.py`, and of `tests/test_roadmap_map.py`,
  `tests/test_entry_actuality.py`, `tests/test_log_interaction_contract.py` and
  `tests/test_human_gate.py` the tests that open a guide: passed.
- The commits before the one about the gate apply without a conflict to the reviewed tree
  without #1139, and `check_docs.py` finds no error there.
- Not run here: the full regular suite, whose run on this tree the description of
  [#1191](https://github.com/IEZhu/Agents/pull/1191) reports, external URLs and live clients.

## Delta for #1139, #1185, #1187, #1199 and #1208

The reviewed tree held [#1187](https://github.com/IEZhu/Agents/pull/1187) and
[#1139](https://github.com/IEZhu/Agents/pull/1139) as planned. `dev` then took #1187, unchanged
for the guides, at `e0650d9e`, [#1185](https://github.com/IEZhu/Agents/pull/1185) at `a9ef373c`,
and #1139 at `e57cc8cb` with [#1199](https://github.com/IEZhu/Agents/pull/1199), the findings of
its last reviews. [#1208](https://github.com/IEZhu/Agents/pull/1208) followed at `6bd63c6a`,
its head `d1d73e52`. It holds the fixes of the release review and
[#1189](https://github.com/IEZhu/Agents/pull/1189),
[#1190](https://github.com/IEZhu/Agents/pull/1190),
[#1193](https://github.com/IEZhu/Agents/pull/1193),
[#1197](https://github.com/IEZhu/Agents/pull/1197),
[#1200](https://github.com/IEZhu/Agents/pull/1200) and
[#1210](https://github.com/IEZhu/Agents/pull/1210). The changed passages of the guides were read
against the code named here, and the commits that change no guide were read for a guide that
should have changed.

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Gate: no time ends a No, a used approval is noted for good, `held` speaks for one hour, linked settings and folders (#1139, #1199) | [Human gate](../human-gate.md) | `KEEP_SECONDS` and `SAW_SECONDS` in `src/decisions/gate.py`, `src/decisions/allowed.py`, `tests/test_human_gate.py` | Changed with the code; verified. That a No wins when both answers have one moment (#1208) needs no passage: the guide already says that a No stays |
| History index: a refresh beside the search, its progress kept, a listing of machines that fails (#1185) | [Memory specification](../memory-subsystem-spec.md#42-historymd-append-only-repo-root), [routing reference](../routing_flow.md), [shared service](../shared-mcp-daemon.md), [library sync](../user-sync.md#repository-history) | `src/memory/history.py`, `src/server.py`, `src/user_sync/history.py`, `tests/test_history.py`, `tests/test_user_sync_history.py` | Changed with the code; verified |
| Work map: `needs_attention` accepted with a reason, the reason of a final refusal, the rollout of both (#1190, #1193) | [Work map](../workmap-plan.md), [subagent contract](../subagent-contract.md#work-map-binding), [tool index](../mcp-tools.md), [orchestrate flow](../../flows/orchestrate.md), [event storming](../../flows/event-storming.md) | `src/workmap/store.py`, `src/workmap/binding.py`, `tests/test_workmap_store.py`, `tests/test_workmap_binding.py` | Changed with the code; verified. An installation that has accepted a node this way must not go back to an older version: that version skips the entry and all later ones of the map |
| Short status line on prompts of the desktop app (#1197) | [Thread status](../thread-status.md) | `scripts/thread_status.py`, `tests/test_thread_status.py` | Changed with the code; verified. The installed copy changes only when the hook's installer runs, as [session readiness](../session-readiness.md) says |
| Setup: an environment that was interrupted, one that Windows cannot make, Python behind an active environment, `CDPATH` (#1208) | [Install](../install.md#after-cloning) | `scripts/init_repo.sh`, `scripts/init_repo.bat`, `scripts/_helpers/python_bootstrap.sh`, `tests/test_init_repo_venv.py`, `tests/test_installer_windows.py` | Changed with the code; verified. The uninstaller's choice of a Python needs no passage: the guide names no version for it |
| Journal and `describe_repo`: file names redacted, repository text inside its fence, paging while a refresh runs (#1208) | [Repository memory](../memory.md) | `src/server.py`, `src/memory/describer.py`, `src/memory/history_results.py`, `tests/test_log_safety.py`, `tests/test_describer.py`, `tests/test_read_history_size.py` | Changed with the code; verified. The advice on paging stands in the answer itself |
| Validated claims: the confidence starts anew after an end of validity (#1208) | [Validated claims](../validated-claims.md) | `src/claims/model.py`, `tests/test_claims.py` | Changed with the code; verified |
| Cooperation: an acquire reads again when an allowance was seen paused (#1208) | [Protocol](../agent-cooperation/protocol.md) | `src/cooperation/service.py`, `tests/test_cooperation_service.py` | Changed with the code; verified |
| Bridge and service state: a renewal ends with its client, a state file replaced while it is read (#1208) | [Shared service](../shared-mcp-daemon.md) | `bridge/stdio.py`, `src/daemon/state.py`, `tests/test_python_stdio_bridge.py`, `tests/test_daemon_state.py` | Verified unchanged: no guide described the faults that these fixes end |
| Tests and one repository script (#1189, #1200, #1210) | [Test guide](../../tests/README.md) | `tests/`, `scripts/clean_whitespace.py` | Verified unchanged |
| Gate: a new page that only the user can open is not asked about, unless a decision about a person was asked about or refused within a day (the pull request of this delta) | [Human gate](../human-gate.md#a-new-page-of-the-users-own) | `new_page` in `src/decisions/tools.py`, `_anything_held` in `src/decisions/gate.py`, `tests/test_human_gate.py` | Changed with the code; verified. Unverified: the behaviour of the client's own server for pages, which the guide takes from its tools' descriptions and says so |
| Journal: footers and links to artifacts and scheduled runs stay (the pull request of this delta) | [Repository memory](../memory.md) | `src/memory/turn_redaction.py`, `tests/test_turn_redaction.py` | Changed with the code; verified |
| Setup of a cloud environment: a server whose answer came after the timeout (the pull request of this delta) | [Cloud runs](../cloud-runs.md) | `scripts/setup_cloud_env.sh`, `tests/test_setup_cloud_env.py` | Verified unchanged: the guide promises no text for this failure |
| Installer hotfix of `main` (#1186), merged back by the pull request of this delta | [Install](../install.md) | Each line that `main` added was looked up in `dev` | Verified unchanged: `dev` had all of it, some of it corrected by #1208, and the merge changes no file |
| Repository graph: the overview and the neighbours that `describe_repo` returns, its limits and the reasons it can be missing for ([#1213](https://github.com/IEZhu/Agents/pull/1213), read on its branch at `4a2e3ecd`) | [Repository memory](../memory.md), [tool index](../mcp-tools.md), [agent guide](../agent-guide.md), [test guide](../../tests/README.md) | `src/memory/repo_graph.py`, `src/server.py`, `src/schedules/gitsafe.py`, `tests/test_repo_graph.py`, `tests/test_server_describe.py`, all on that branch | Changed with the code; verified. The row counts from the merge of #1213 on |
| Gate, after this delta: a program connected through the MCP proxy is judged as a server of its own, and a change of a page is asked about when the call names other readers (branch `agent/gate-two-gaps`, read on `dev` at `fddbbfb0`) | [Human gate](../human-gate.md#a-change-of-a-page), [MCP proxy](../mcp-proxy.md), [test guide](../../tests/README.md) | `program`, `own` and `CHANGES_PAGE` in `src/decisions/tools.py`, `src/decisions/allowed.py`, `src/decisions/gate.py`, `src/daemon/mcp_proxy/exposure.py`, `tests/test_human_gate.py` | Changed with the code; verified. Unverified: what the client's own server for pages does with a call that names wrong readers, as the guide says |
| Co-authors and the line that credits an idea (the pull request of this delta) | [CONTRIBUTORS.md](../../CONTRIBUTORS.md), [CONTRIBUTING.md](../../CONTRIBUTING.md) | Issue [#1212](https://github.com/IEZhu/Agents/issues/1212) | Added |

The same pull request settles two points above: `VERSION` and the plugin manifest have the next
calendar version, and the repository memory block of `CLAUDE.md` describes this tree again.

Checks of this delta: `python scripts/check_docs.py` on this branch. The suite on three systems
passed on #1208 at `d1d73e52`. A pull request that merges after this one and before the head is
frozen needs a delta of its own.

## Delta for #1167 and the merges of #1213, #1214 and #1218

After the delta above `dev` took [#1214](https://github.com/IEZhu/Agents/pull/1214) at `58d7d967`,
[#1213](https://github.com/IEZhu/Agents/pull/1213) at `fddbbfb0`,
[#1218](https://github.com/IEZhu/Agents/pull/1218) at `4eb40b65` and
[#1167](https://github.com/IEZhu/Agents/pull/1167) at `bb27a76c`. The first three have their rows
above, read on their branches: #1214 as the pull request of that delta, #1213 by its number and
#1218 as the branch `agent/gate-two-gaps`.

| Surface (pull requests) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Merge-protection guard: what it refuses and what it does not see, setup with `--yes` and `--skip-merge-guard`, removal (#1167) | [Merge guard](../merge-guard.md), [install](../install.md), [human gate](../human-gate.md#install-and-remove), [thread status](../thread-status.md), [pull request flow](../../flows/pr-review.md) | `scripts/merge_protection_guard.py`, `scripts/install_merge_guard.py`, `scripts/install_client_hooks.py`, `scripts/install_setup_options.py`, `scripts/init_repo.sh`, `scripts/init_repo.bat`, `src/uninstall.py`, `tests/test_merge_protection_guard.py`, `tests/test_install_merge_guard.py`, `tests/test_install_client_hooks.py`. After setup on macOS, 27 made-up commands were given to the hook processes that the configurations of Claude Code, Codex and Cursor name; the pull request reports a live refusal in Claude Code | Changed with the code; verified. The README, the [feature table](../features.md#client-integration), the [agent guide](../agent-guide.md) and `llms.txt` did not name the guard, which setup installs by default; corrected here |
| The four indirect commands that the guard lets through | [Merge guard](../merge-guard.md#what-it-does-not-see) | Issue [#1225](https://github.com/IEZhu/Agents/issues/1225) | The guide did not list them; added here. The fix is open |
| Gate at `4eb40b65`, after the reviews of #1218 | [Human gate](../human-gate.md) | 19 made-up calls, given to the hook process that Claude Code's settings name; no client sent anything | Verified: each answer was the one the guide names |

Checks of this delta: `python scripts/check_docs.py` on this branch. The suite on three systems passed on #1167 at
`a63c268b`, whose tree is the one of `bb27a76c`.

## Delta for #1027, #1070, #1076 and #1093

On 2027-01-01 the owner took four finished pull requests into the release, with its January number.
Each had changed its documents with its code; they were read again on the merged tree.

| Surface (pull request) | Maintained reference | Source and test evidence | Disposition |
|---|---|---|---|
| Reaction skill and the wait marker of the thread status (#1027) | [Thread status](../thread-status.md) | `src/thread_status.py`, `skills/skill-chat-reaction-feedback.mdc`, `tests/test_thread_status.py`, `tests/test_rules.py`, `tests/test_chat_reaction_feedback_skill.py` | Changed with the code; verified |
| A second vendor's reviewer from the command line (#1070) | [Pull request flow](../../flows/pr-review.md#a-second-vendors-reviewer-from-the-command-line) | The section itself, `tests/test_flows.py`; the client's commands were not run again here | Corrected here: it was written before the rules on the second review and on counting a round that a local review covered, and now follows them |
| Work map zoom down to 20 % and the Whole map button (#1076) | [Work maps](../workmap-plan.md) | `src/daemon/flows_ui.html`, `tests/test_flows_ui_page.py` | Changed with the code; verified. No maintained document names the former Fit button as current |
| `workspace` of the artifact readers and in the reads a worker package prints (#1093) | [Shared artifacts](../shared-artifacts.md), [worker contract](../subagent-contract.md), [MCP tools](../mcp-tools.md) | `src/artifacts/tools.py`, `src/engine/subagent.py`, `src/server.py`, `tests/test_artifact_mcp.py`, `tests/test_subagent_artifacts.py` | Changed with the code; verified |
| The merge guard in the [agent guide](../agent-guide.md) | [Merge guard](../merge-guard.md) | [#1236](https://github.com/IEZhu/Agents/issues/1236) | The sentence left out the trust step in Codex and the commands that change the rules; replaced |
| How much of the library's history a sync reads ([#1239](https://github.com/IEZhu/Agents/issues/1239)) | None states it | `src/library_history.py`, `src/user_sync/engine.py`, `tests/test_library_history.py` | No document needs a change |

Checks of this delta: `python scripts/check_docs.py` on this branch, and the tests of the changed modules on macOS.

# Playbook for agent sessions on this repository

Practices that held up in the 2026-09 and 2026-10 sessions (the component ablation
sweep, the A/B evals and the review rounds). [AGENTS.md](../AGENTS.md) is the contributor entry
point; [CLAUDE.md](../CLAUDE.md) covers the routing protocol and the code layout.
This page covers how to work. For documentation maintenance, execute
[documentation-refresh.md](../flows/documentation-refresh.md). Related pages: [cloud-runs.md](cloud-runs.md)
for evals and the issue agent in cloud sessions, [`evals/ablation/README.md`](../evals/ablation/README.md)
for the ablation runbook, [`evals/telemetry/README.md`](../evals/telemetry/README.md)
for Langfuse analysis.

## Ground rules

When selecting or sequencing issues, consult the optional personal-library plan
through the [repository instruction pointer](../AGENTS.md#personal-issue-planning-context).
Use its dated graph to find relevant dependencies, then apply the whole contract
of that section rather than its first step: verify those dependencies against
current GitHub and source evidence, recheck the relevant current issues, native
blockers and linked pull requests, separate component readiness from final issue
acceptance, and retain every unique requirement. Keep the personal plan and its
snapshot catalog in the personal library. The lookup rules, the freshness
requirement, the execution scope and the authorization limits are owned by the
tracked section linked above, not by the plan, which carries no rule of its own.
A missing personal library does not block independent work or authorize
recreating or publishing its contents.

Apply [bounded execution and evidence reuse](flow-execution.md) to implementation,
review and closing: batch independent reads, save raw evidence, and consume one
monitor's completion per pending run while retaining the required quality gates.

- **Commit identity.** Check `git config user.email` in each checkout before the first
  commit; a repository-local setting overrides the global one. When amending, use
  `git commit --amend --reset-author` so author and committer both change.
- **Branches.** Use the requested base; otherwise cut from `origin/dev`, the
  integration branch, and open the PR against `dev` (`main` takes release PRs from
  `dev`: [release procedure](releases.md#procedure)). A documentation refresh uses
  the requested revision, or `origin/dev` by default for this repository. When branching from a
  remote ref, use `--no-track`
  (`git worktree add --no-track -b agent/task-name <path> origin/dev`), so a GUI client never
  pushes a feature branch to the upstream it was cut from. The repository deletes a
  PR's branch when it is merged.
- **Live installation.** Never edit, commit, stash, reset or switch branches in the
  checkout the daemon runs from: the updaters fast-forward it only while it is on
  `AGENTS_AUTO_UPDATE_BRANCH` (its update channel in `.env`, read by the stdio
  servers and the daemon's controller alike) with no tracked changes, switch it to
  that branch only from the previous setting, and otherwise skip it
  (`SKIPPED_WRONG_BRANCH`, or `SKIPPED_DIRTY` for tracked changes or a failed
  `git status`; untracked files do not cause it). An untracked file that an
  incoming commit adds makes the fast-forward fail instead. The owner
  changes the channel with `python -m src.daemon channel set` or the web UI. If
  the checkout is already off a channel branch, has tracked changes or holds
  untracked files an update would overwrite, tell the user instead of repairing it.
- **Parallel work.** Give each change its own worktree, for example under
  `.worktrees/` or `.claude/worktrees/`, never in a temporary directory or session
  scratchpad, which get cleaned with any unpushed work. Check existing worktrees
  first and remove only your completed worktree once its changes are preserved and
  it is clean.
- **One heavy process at a time.** The development laptop has rebooted under parallel
  pytest runs and embedding-model loads. Run the regular suite, which excludes tests
  marked `slow`, once and alone:
  `LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/ -q`; add `-m ''`
  to include slow tests.
  Run targeted test files while iterating; [tests/README.md](../tests/README.md)
  covers setup, slow tests and worktree isolation.
- **Keep eval outputs out of the main line and out of temporary directories** that
  get cleaned: `~/evals-runs/<name>/` has been the convention for local runs. The
  [A/B eval flow](../flows/ab-eval.md) keeps its runs on an `eval/<name>` branch that
  is never merged, because its cloud routine reads them from there; only the results
  document reaches the main line, with the change it measured.
- **Secrets.** `.env` holds the Langfuse keys; the OpenRouter key for hosted A/B evals
  lives in a user-level env file, not in the repository. Never print a secret; a
  token that was pasted into a chat or printed in a log is rotated.
- **Prompt freshness.** Protocol 2 builds each issued bundle from current source
  content; an explicit refresh can update the active persona without restarting.
  A local `keep` retains the existing bundle. The running router and retrieval
  indexes are separate state: after changing agent membership, routing metadata
  or indexed skill/implant content or metadata, reload the serving process so
  those changes are indexed. For HTTP, run `.venv/bin/python -m src.daemon restart`
  ([service control](shared-mcp-daemon.md#service-control)); for stdio, reconnect
  the server. The protocol text in `src/engine/protocol/` is composed when the
  server process starts: after `python -m src.engine.protocol_text --write`,
  restart or reconnect it the same way and reconnect clients, or a first
  activation in a checkout that holds the new template warns that the server is
  older. See [routing](routing_flow.md) for refresh semantics.
- **Closing a thread.** Before `/clear` or an unrelated task, run
  [flows/thread-close.md](../flows/thread-close.md) to verify the thread's results
  and secure unsaved work.

## Delegated work

Before every AI delegation, follow the [shared worker contract](routing_flow.md#delegated-workers): `get_subagent_context` must return `status: prepared` before native spawning, and `validate_subagent_result` must return `valid: true` before the result is accepted: by the receipt's `contract_revision` and `result_ref` for file delivery, or by the retained `contract` and the unchanged output for inline delivery. For file delivery, start the worker with the receipt's `launch` text and only necessary task materials, without the parent transcript; for inline delivery, which returns no `launch` text, retain the `contract` and start the worker with `worker_context` unchanged. Use `fork_turns="none"` with Codex collaboration. Independently verify evidence after structural validation. Correct and revalidate invalid output, and report unavailable preparation or validation instead of using an unprepared worker or unvalidated report. An unmet independent-review requirement still blocks the relevant workflow.

Pass the assignment's `complexity` (`low`, `standard` or `high`) and the parent's
`client` (`claude`, `codex` or `cursor`) when preparing it. Use the returned
`execution.spawn` arguments when present; do not infer a model from the persona
name. If validation returns an escalation after a corrected result is still
invalid, or for a partial/failed result or failed check, prepare a new attempt
with a new `attempt_id` and the returned complexity. Keep each attempt's
`contract_revision` (inline delivery: its contract) with its own result.
[Model tiers](subagent-model-tiers.md) explains
resolution, conservative floors and the distinction between model selection and
verified result quality.

## PR review loop

Execute [flows/pr-review.md](../flows/pr-review.md) for the review and merge
process. It is the shared source for concise English descriptions, checking their
alignment after every commit, reviewing full discussions, and replying in English
without long dashes or judgments about findings.

Review the diff yourself before the bots, and every fix before pushing it. Run the
[checks before a push](../tests/README.md#checks-before-a-push) first: in a couple of seconds
they catch two finding forms the bots raised, a test file that a workflow starts for and does
not run and a link label that a move left behind.
CodeRabbit and Copilot start the first review automatically in the expected GitHub
setup. Confirm that they started. Handle each round's findings together and push
the fixes once. On a head whose `.coderabbit.yaml` turns off CodeRabbit's
reviews of later pushes, a later push starts no CodeRabbit review: after that
push, the session holding CodeRabbit's allowance claim asks for one with a
single `@coderabbitai review` comment, never `@coderabbitai full review`, and a
round CodeRabbit cannot take now gets the local independent review instead. A
head without that setting still gets a pass on every push, so
[obtain reviews](../flows/pr-review.md#3-obtain-reviews-for-the-current-head)
reads the head's file before asking.
Re-request Copilot explicitly after each push of fixes while it is available, at
the Lite review effort: a review at Balanced (GitHub's default since
2026-09-28) stops further requests until the owner switches it. From the third
round, fix in the PR only blocker, major, security, data-corrupting and
production-code findings and regressions of the PR's own fixes, and move the
rest to the PR's Follow-ups
([converging](../flows/pr-review.md#keep-the-cycle-converging)).
When a bot reports a quota limit, rate limit or error,
follow the flow's [quota rules](../flows/pr-review.md#quota-rate-limits-and-errors):
record the evidence and the next attempt time, pause that bot instead of
re-requesting it on every push, and continue with the available bots. Use the
flow's current-head review, validation, and merge conditions before finishing:
no merge without a CodeRabbit review of the final head and one second
independent review, Copilot's, Gemini Code Assist's or a contract-validated one
by a model of another family ([merge when ready](../flows/pr-review.md#5-merge-when-ready)); a
`CodeRabbit` check concluded skipped or paused on the head is not a review. Keep
the branch current with the target before each review request and the final
report; resolve conflicts keeping both sides' intent, and after a rebase push
to the verified source remote with an explicit
`--force-with-lease=refs/heads/<branch>:<last seen head>`, never relying on the
default remote or upstream ([keep the branch current](../flows/pr-review.md#keep-the-branch-current-and-git-healthy)).

**Merged PRs.** Unresolved threads on merged or closed PRs, and resolved ones where a
reviewer spoke after the resolution, are still answered:
`python scripts/dev/pr_threads.py --closed` lists them.

## Evals

- Routing, retrieval and tier regressions use the deterministic harness:
  `./scripts/eval.sh run` scores `evals/datasets/routing.jsonl`. `save` writes a dated
  report and `diff <report>` compares it with the committed
  `evals/reports/baseline.md`; `baseline` rewrites that file. The committed baseline
  (2026-05-04) predates the `microsoft/harrier-oss-v1-270m` default and does not
  record its embedding model, so its retrieval rows also differ by model: to measure
  a change, `save` a report on the base revision too and compare the two reports
  with `diff -u <base report> <change report>`, because `./scripts/eval.sh diff`
  always compares with the committed baseline. The harness needs the `evals` extra, fetches query texts from
  Hugging Face unless `evals/datasets/_unlabeled.jsonl` exists locally, and loads the
  embedding model, so run it alone. `./scripts/eval.sh help` lists the other
  commands. `bench` (MCP vs vanilla) and the `scripts/bench_*.sh` wrappers read API
  keys, endpoints and the judge from `.env`.
- Run A/B evals with the [A/B eval flow](../flows/ab-eval.md), on hosted models
  (OpenRouter) and Opus, not local ones: local models on the laptop are too slow, and
  hosted models are not deterministic even at temperature 0, so compare across
  samples. `evals/LOCAL_MODELS.md` documents `prompt_ab`.
- Pairwise judges prefer the second answer (64% of decisive verdicts in 2026-09): judge
  every pair in both orders and count a win only when both orders agree.
- Screen, then confirm. A single component losing on 2 cases is usually noise (in the
  2026-09 sweep, the null model predicted about 9 such losers out of 129 components);
  re-test flagged components on 6 fresh cases before acting. Of the sweep's 14
  flagged components, 4 were confirmed.
- Judges may use web search for facts that decide a verdict, because their knowledge
  cutoff can make a correct recent fact look wrong.
- Long fan-out evals run in cloud sessions: [cloud-runs.md](cloud-runs.md).

## Telemetry

When configured and enabled, Langfuse records instrumented routing, loading,
retrieval and memory operations. `evals/telemetry/` exports and summarises those
traces; see its README for the procedure and for what the telemetry can and cannot tell.

# Previously generated routing reminders

Exact copies of routing memory files that earlier installers wrote. The migration
helper compares an installed reminder with these bytes: a match is replaced with
the current `../memory-routing.md`, anything else is preserved as user-edited.
Do not edit these files.

`../memory-routing.md` is generated from `src/engine/protocol/`. When
`python -m src.engine.protocol_text --write` replaces it, the command saves the
released reminder (the one at the merge base with `origin/dev` or `dev`) here
unchanged as `memory-routing-v<N>.md`, using the next unused number, and prints its
name and source; it does so on every run, so a reminder released after the branch
last changed its own is kept too, and `--check` fails while one is missing. When git
or a `dev` base is unavailable, the released reminder cannot be determined: the
command keeps no copy, since the working-tree reminder may never have been
installed, prints a warning, and `--check` does not report the directory. Fetch
`dev` and run the command again. The helper reads only
files matching `memory-routing-*.md`; without that copy, installed reminders of
the previous version are reported as user-edited and are not migrated. Also add
the new copy where the tests list the existing ones
(`grep -rn memory-routing-v tests/`).

Only the reminder at the merge base is checked. When another pull request
changes the reminder and lands on `dev` after this branch's merge base, the
reminder released by that merge is neither the merge-base one nor the rendered
one, and nothing keeps it until the branch is merged with or rebased onto the
current `dev`, which moves the merge base. Update the branch from `dev` before
the last `--write`, so the reminder installations run from `dev` is kept too.

The concurrent artifact and cooperation branches both introduced a distinct
`memory-routing-v11.md`. Preserve every historical reminder byte-for-byte so
installations from either branch can migrate:

- `memory-routing-v11.md` retains the upstream reminder immediately before the persistent artifact-manifest instructions were added.
- `memory-routing-v12.md` retains the cooperation branch's original `memory-routing-v11.md`, with coordination guidance before MCP mailbox instructions were added.
- `memory-routing-v13.md` retains the artifact branch's current reminder before the cooperation instructions were merged.
- `memory-routing-v14.md` retains the cooperation branch's current reminder before the artifact instructions were merged.
- `memory-routing-v15.md` retains the reminder before the bounded `cooperation_wait` and request-tracking instructions were added.
- `memory-routing-v16.md` retains the reminder before it told the model to call `Agents-Core` rather than the denied `Agents-Core-Desktop` (#421).
- `memory-routing-v17.md` retains the reminder before it told the model to rate `complexity`, launch with `execution.spawn` and follow `escalation` (model tiers for delegated workers).
- `memory-routing-v18.md` retains the reminder before it told the model to pass `client` with `complexity`.
- `memory-routing-v19.md` retains the reminder before first-work repository bootstrap and turn-ending progress attribution were added.
- `memory-routing-v20.md` retains the reminder before MCP-unavailable first-work fallback and explicit ownership-consent delivery were aligned.
- `memory-routing-v21.md` retains the reminder before secret redaction in logged fields was made explicit.
- `memory-routing-v22.md` retains the reminder before the compact worker exchange (file receipts, plain-text results, validation by `contract_revision` and `result_ref`).
- `memory-routing-v23.md` retains the reminder before it was rendered from the protocol source in `src/engine/protocol/` (#431), which unified its delegation, artifact, cooperation and first-work wording with the MCP instructions, and before the progress-message definition (#432) was added.
- `memory-routing-v24.md` retains the reminder before the parent-side bound on delegation volume: how much of the work to hand to workers and keeping the fan-out inside the user's assignment.
- `memory-routing-v25.md` retains the reminder before it named the subagent transcript as the `result_ref` (#581): the absolute path of `agent-<id>.jsonl` under `projects/<project>/<session>/subagents/` (in its `workflows/wf_<id>/` subdirectory for a Workflow agent), with a background agent's `.output` file only as a fallback when it is not empty, and before it said that validation reports only the first stage that failed and what `truncated.produced` counts.
- `memory-routing-v26.md` retains the reminder before durable memory acknowledgements (#524): it still said that `log_interaction` returns at once, where it now waits for the local journal commit and the model reports any memory acceptance error.
- `memory-routing-v27.md` retains the reminder before two #734 changes: the first-work rule now names a git repository and the `not_a_repository` answer, where it said to describe any repository and a plain folder was given a summary prompt; and the delegation, artifact, local-inference and cooperation procedures moved into the descriptions of `get_subagent_context`, `validate_subagent_result`, `local_context_create` and `cooperation_register`, where the reminder stated the whole delegation exchange, the artifact and output-artifact rules, the local-inference manifest rules and the cooperation mailbox procedure and now states a trigger for each that names the tool to read.
- `memory-routing-v28.md` retains the reminder before the work-map hand-back exemption: the delegated-worker rule now says that a work-map worker's one-line `submitted` hand-back holds no result and is read with `workmap_view` instead of validated, where it required `validate_subagent_result` for every output.
- `memory-routing-v29.md` retains the reminder before the turn-log notice (#701): logging now yields to the notice an interactive session's own Stop hook puts beside a prompt and to the latest `SUCCESS` over the server instructions, where it yielded only to the server instructions or a `SUCCESS`, and a message that ends the turn is logged like any other instead of being told to log it.
- `memory-routing-v30.md` retains the reminder before the one-entry-per-turn rule (#793): a turn's
  first log call now takes a fresh `idempotency_key` that is kept for a corrected answer, logged
  under it with `revises=true`, where the reminder said only to reuse a key for retries, so each
  delivery of the same answer left its own entry.
- `memory-routing-v31.md` retains the reminder before the default worker-context budget
  rose to 24000: the delegation trigger now names `max_context_chars=24000` among the
  default compact budgets, where it named 16000, which the mandatory context of some
  worker packages had outgrown.
- `memory-routing-v32.md` retains the reminder before it named the priority-zero rule
  `human-decides` (#1139): the fallback for a session without the server now says to read
  `rules/rule-human-decides.mdc` and, even without that file, to leave every decision on a
  person's life, health or reputation to a human, where it named no rule at all.

# Tests

The suite covers routing, the persona protocol, prompt assembly, memory, daemon
operations, installers and evaluation runners. The `slow` marker and its default
exclusion are configured in [pyproject.toml](../pyproject.toml); pytest discovers
`tests/test_*.py` by its defaults.

## Environment

Use Python **3.11 or later**, as required by the package. From the repository root:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -e '.[evals]' 'markdown-it-py>=3,<5'
```

`requirements.txt` includes pytest and pytest-asyncio; the package and `evals`
extra provide the runtime and evaluation dependencies used by the suite.
`markdown-it-py` is for `test_check_docs.py`, which imports the documentation
checker; without it the whole run stops at collection. Reuse an existing
environment when it already has those dependencies.

## Run checks

Run the regular suite, excluding tests marked `slow`:

```bash
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/ -q
```

Run focused files while iterating:

```bash
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_language.py -q
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_install_instructions.py tests/test_installer_instructions.py tests/test_codex_instructions.py tests/test_codex_mcp.py tests/test_protocol_migration.py -q
```

The default local-inference selection uses deterministic fake native HTTP/process
and Redis adapters. It never requires a GGUF, running Redis, optional redis-py or
cloud key; the real Redis module skips before optional imports:

```bash
PYTHONDONTWRITEBYTECODE=1 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_local_inference_*.py -q -p no:cacheprovider
```

Process/adapter tests use private temporary Unix sockets, adversarial loopback
listeners and actual POSIX file-size limits. A sandbox must permit those bounded
listeners; a denied socket is an environment failure, not native acceptance. The large snapshot test streams a
sparse payload above 512 MiB with bounded chunks instead of retaining it whole.
Enabled version 1 is POSIX-only: Windows collection omits these native/capture
fixtures, while `test_optional_inference_disabled.py` checks portable disabled
status, transport refusal and platform rejection before native I/O.
For explicit real-server acceptance, provide a dedicated loopback endpoint through
`AGENTS_REDIS_LIVE_TEST_URL` and set `AGENTS_RUN_REDIS_LIVE_TESTS=1`; the optional
Redis extra must be available. Also set `AGENTS_RUN_REDIS_LIVE_LARGE=1` to select
the separately gated 512-MiB-plus-one-byte streaming roundtrip. These tests create
random installation namespaces, delete only their own keys, and never flush the
database. See [the Redis live report](../docs/shared-kv-mcp/redis-live-report.md).
Only one heavy test, embedding process or live model may run at once. For offline
regular-suite checks select an already cached `EMBEDDING_MODEL` and set
`HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1`; do not download a replacement to make a
test pass. See [the live validation contract](../docs/shared-kv-mcp/validation.md)
and [actual implementation results](../docs/shared-kv-mcp/implementation-report.md).

Include slow tests, or select only slow tests:

```bash
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/ -m '' -q
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/ -m slow -q
```

The optional wrapper runs `tests/` with verbose output and forwards additional
pytest arguments. It selects `.venv`, then `venv`, then a pyenv interpreter:

```bash
LANGFUSE_TRACING_ENABLED=false ./scripts/run_tests.sh --tb=short
LANGFUSE_TRACING_ENABLED=false ./scripts/run_tests.sh -k russian
```

The wrapper runs the whole selected suite, not only language detection tests.
Use the direct Python command when you need to select specific test files.

The [Documentation workflow](../.github/workflows/documentation-quality.yml) runs
the offline documentation checker and `test_check_docs.py`, `test_flows.py`,
`test_version.py`, `test_workflow_permissions.py`, `test_subagent_contract_text.py`,
`test_content_checks_workflow.py`, `test_pr_threads.py`, `test_thread_inventory.py`,
`test_workmap_context.py`, `test_roadmap_map.py` and `test_verifier_accuracy.py` for every pull request and pushes to `main`/`dev`.
It checks the source-derived README badge as well as navigation and public tool
references. It installs the runtime test dependencies for the registration and
flow checks, but starts no model. Declared flow bundles use real source components
and formatters, with a guard rejecting embedding-model initialization. See
[badge scope](../docs/quality-checks.md).

### The suite in CI

The [Full suite workflow](../.github/workflows/full-suite.yml) runs the whole
regular selection, what `pytest tests/` selects, for every pull request and every
push to `dev` or `main`, in one job per system: Linux, macOS and Windows, less the
platform exclusions described below. No other workflow starts a macOS or Windows
runner. The organization's plan runs 20 hosted jobs at once, five of them on macOS,
so a job per topic and shard made pull requests wait for each other.

One process would take up to three and a half hours, so `run_shards.py` runs the suite
as parallel pytest processes on the job's machine, one for each shard of the opt-in
`tests.ci_shard` plugin, which assigns each node ID to exactly one shard; ordinary
pytest runs stay unchanged. The launcher prints the shards' progress every minute and,
as soon as a shard ends, how it ended and its failed tests, at most 50 of them. Once all
have ended it prints each shard's log in a group of its own and a closing summary that names every
failed test. A shard counts as passed only when its pytest came to its own end with
every selected test run to its end, so a test that ends the process or the session with
status 0 fails the run.
At its time limit, or when it is stopped, the launcher ends what still runs, all
shards at once, names the test each one was in and shows the end of its log. However
a shard ends, the processes that its tests left behind end with it: Windows holds them
in a job object, and elsewhere a marker in their environment finds them, or a scan
every five seconds while their parent lives. A process that empties its environment
and loses its parent between two scans escapes.
`test_run_shards.py` checks each of these on small samples;
`test_ci_shard.py` checks that the shards cover the collection completely, once and
independently of its order, and that the workflow keeps the layout described here.

To run a selection the same way, set the number of processes; every argument goes to
pytest. A process can take 3 GB, so on a machine that does other work run one shard
at a time, by its index:

```bash
AGENTS_TEST_SHARD_COUNT=4 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -B tests/run_shards.py tests/ -q
AGENTS_TEST_SHARD_COUNT=4 AGENTS_TEST_SHARD_INDEX=2 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/ -p tests.ci_shard -q
```

The plugin hashes each node ID modulo the count, so another count selects other
tests; invalid or incomplete settings fail before collection.
`AGENTS_TEST_SHARD_MINUTES` limits the whole run.

The counts and limits in the workflow's matrix rest on these figures of 2026-12-26.
"One process" is the sum of the shards of
[run 51908608154](https://github.com/IEZhu/Agents/actions/runs/51908608154), each on
a machine of its own; one of the six Windows shards hung there and counts as the mean
of the others. "Suite" is the longest of the parallel processes and "job" the whole
job with its other checks in
[run 51960867331](https://github.com/IEZhu/Agents/actions/runs/51960867331), the first
one with this layout.

| System | Hosted runner | One process | Processes | Suite | Job | Limit of the suite |
|---|---|---|---|---|---|---|
| Linux | 4 CPUs, 16 GB | 27 min | 4 | 17 min | 20 min | 30 min |
| macOS | 3 CPUs, 7 GB | 119 min | 5 | 59 min | 60 min | 90 min |
| Windows | 4 CPUs, 16 GB | about 220 min | 4 | 70 min, and 8 min for the listed files | 86 min | 130 min, and 30 min |

The Linux job has taken 25 minutes since it also runs library sync with PyYAML alone.
A later run of the same day needed 92 minutes for the suite on Windows and 61 on macOS
([run 51978781861](https://github.com/IEZhu/Agents/actions/runs/51978781861)).
A test that code stays linear measures `time.process_time()`: the wall clock also counts the
wait for a CPU that the other processes use.
The sums of the 14 runs before the first one differ by up to 28%, so keep at least that
much room above a new measurement. More processes than CPUs help little: a test
that starts git or another interpreter already uses a second CPU. One test,
`test_lazy_retrievers_use_the_test_copy` in `test_data_isolation.py`, embeds the whole
skill and implant library, 7 minutes on Linux and 21 to 35 on macOS under this load,
so its shard ends last: on macOS the other four were done after 28 to 32 minutes.
A loaded machine also slows single commands down, which is why `conftest.py` gives
library sync's git commands two minutes instead of ten seconds on Windows.

Each system collects the whole directory less its exclusions. The local autodev
runner, `src/schedules`, supports macOS alone (#210 brings the others), so
`conftest.py` leaves the test files that import its POSIX-only modules out of Windows
collection, where they cannot be imported, runs its other tests there, and skips,
visibly, the seven runner files whose worker launches assume macOS on Linux; macOS
runs them all. The `test_local_inference_*.py` files stay out of Windows too, since
native inference is POSIX-only. The macOS job selects the Command Line Tools as the developer
directory, since the runner's stage sandbox allows only their git (#854).

[windows_known_failures.txt](windows_known_failures.txt) lists the test files with
tests that fail on Windows until #855 fixes them. The launcher leaves them out of the
suite there (`AGENTS_TEST_LEAVE_OUT` names the list) and runs them in a step of their
own (`AGENTS_TEST_ONLY`), whose log names their failures and which turns them into a
warning. Every other failure on Windows fails the job. Take a file off the list with
the fix of its failures.

The suite runs offline with `requirements.txt`, what the `evals` and `signing-tests`
extras add, `pyOpenSSL`, `markdown-it-py` and the embedding model from the Actions cache, which the
job downloads and saves when the key is new. The project itself is not installed, as
in a real installation, so a script that does not find `src` by itself fails here too.
The job sets the switches that opt a test in to the runner's own services:
`AGENTS_TEST_REAL_SCHEDULER` installs, queries and removes a real scheduled job,
`AGENTS_TEST_REAL_SECRET_STORE` writes and deletes a uniquely named Keychain or
Credential Manager item, `AGENTS_TEST_REQUIRE_SYMLINKS` fails the symbolic-link cases
where the runner lacks the privilege instead of skipping them, and
`AGENTS_TEST_PYTHON310` names the interpreter the Windows installer has to refuse.
`test_ci_shard.py` fails when a test file reads a switch that the job does not set.
Tests that need a live service, credentials or the owner's runtime skip themselves
when it is absent, and no job provides one.

The steps around the suite run what it cannot. Each runs whatever the checks before
it concluded, so one run shows everything, and a failure in any of them fails the job:

| Check | Systems | Why it is a step of its own |
|---|---|---|
| The installers that write instruction files: the 5 files the step names | Windows with Python 3.14 | The newest interpreter, where replacing `CLAUDE.md` once failed (#577) |
| Workspace resolution, the installer's migration and the journal: the 26 files the two steps name | Windows with Python 3.13 | Another interpreter |
| `test_uninstall.py`, `test_uninstall_thread_status.py`, `test_install_merge_guard.py` and the uninstaller's entry point | all | They run before the server's dependencies are installed, because the uninstaller has to work without them |
| `test_installer_windows.py`, `test_daemon_peer.py` and the other files of [the Windows installer](#native-windows-installer-checks) | Windows | The same: the installer meets a machine without them. The suite runs these files again with everything installed |
| The library history, user sync and executables tests with PyYAML alone | Linux; macOS and Windows only collect them | The sync engine needs no other package. The suite runs these tests again with everything installed |
| Collection of the whole suite with `requirements.txt` alone | Linux | An installation has nothing else, and the extras would hide an import it cannot make. `test_check_docs.py` and `test_openrouter_provider.py` are left out, since they import `markdown-it-py` and `openai` |
| The `slow` marker's tests | Linux all of them, macOS and Windows `test_startup_handshake.py` | The regular selection leaves the marker out |
| `bridge/test.mjs` and the context compaction mod's `compaction.test.js` | all | They are Node tests, run with Node 22 |
| `scripts/dev/peer_check_probe.py` as a temporary standard user | Windows | The runner's own account is an administrator |

### Checks before a push

Two finding forms that review bots raised are decided locally, so that a push does not spend
a review round on either. Each is the one form of a repeated class that the tree alone decides:

```bash
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_prepush_checks.py -q
```

It takes a couple of seconds and needs neither the embedding model nor `markdown-it-py`.

- **Workflow wiring**, raised on three pull requests. Every `tests/test_*.py` file is named by
  a pytest step of some workflow; a workflow whose `paths:` filter starts it for a test file
  also names that file in a step; and a path-filtered workflow is started by each test file its
  steps name. This is the grep that [AGENTS.md](../AGENTS.md#make-changes) asks for after
  adding a test. A filter pattern that starts a workflow for a family of test files of which its
  steps name only some is recorded in `KNOWN_PARTLY_RUN`, by pattern and not by file, so a new
  file in such a family changes nothing; the record is empty since the full suite took over the
  path-filtered test workflows (#1128). A new file that any other pattern matches fails until a step names it or, for a
  session that may not edit workflows, until the pattern is recorded there, and a recorded
  pattern fails once it no longer describes its workflow. The filter rules read only a workflow
  that invokes pytest. The check reads which files a step's script hands to pytest; it does not
  execute the step, which only the [content guard](#the-content-guards-executing-leg) does.
- **Link labels**, raised once. An inline Markdown link whose visible text is a repository path
  names the file the link leads to: the path from the repository root, a trailing part of it or
  the path from the document's directory. A move that updates only the destination fails here.
  A label that is a path on purpose and leads elsewhere, such as a file name that links to the
  guide about it, fails too: add words to that label.

The [baseline](../docs/records/bot-finding-classes-2026-12-23.md) says which findings these two
checks would have caught and which repeated classes no local check decides. The full suite
collects the file on every pull request into `dev` or `main`.

### Checks outside pytest

Check local Markdown navigation and the public MCP tool inventory without
importing the server, loading a model or starting a service:

```bash
.venv/bin/python -B scripts/check_docs.py
.venv/bin/python -B scripts/check_docs.py README.md docs/mcp-tools.md
```

The default checks tracked `.md` files; explicit paths also cover new documents
before they are staged. The checker needs `markdown-it-py`, which neither
`requirements.txt` nor `pyproject.toml` declares. Install it with the same
interpreter that runs the checker, at the version bound CI pins
(`.github/workflows/documentation-quality.yml`):

```bash
.venv/bin/python -m pip install 'markdown-it-py>=3,<5'
```

The checker ignores inline/fenced examples, checks local paths and rendered
heading/HTML anchors, and compares `docs/mcp-tools.md` with source registrations
using AST reads. It does not fetch external URLs. `--skip-tool-index` selects
navigation only. `tests/test_check_docs.py` checks the parser, path boundaries,
anchors and tool additions/removals against temporary fixtures.

The optional native context compaction adapters have offline policy, installer
and fake-UI checks. They never send a real slash command, read credentials or
start a model:

```bash
PYTHONDONTWRITEBYTECODE=1 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_context_compaction*.py -q -p no:cacheprovider
node --test plugins/agents-core-context-compaction/tests/compaction.test.js
claude plugin validate plugins/agents-core-context-compaction
```

Claude's static mod validation requires a current Claude Code installation;
Python and Node tests need no client login. A live UI/native compaction smoke
check is separate and consumes the signed-in client's normal usage. See
[supported surfaces and live verification](../docs/context-compaction.md#verification).

Agent metadata and workspace transport have focused checks. Run these commands
for changes in those areas; listing them here does not claim a live-client pass:

```bash
.venv/bin/python scripts/validate_agents.py  # agent frontmatter and metadata
node --test bridge/test.mjs                  # Node bridge; Node 22+, no npm install
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_workspace_auto.py tests/test_config_client_root.py tests/test_python_stdio_bridge.py tests/test_python_workspace_hook.py tests/test_standalone_workspace.py tests/test_standalone_workspace_mcp.py tests/test_daemon_clients.py tests/test_daemon_registrations.py -q
```

For the shared calendar version, preparation helper and release gate, run
`python -m pytest tests/test_bump_plugin_version.py tests/test_release_version.py tests/test_version.py tests/test_workflow_permissions.py tests/test_vulnerability_gate.py -q`.
These checks cover the canonical `VERSION`, matching plugin manifest, monotonic
preparation, runtime labels, strict tag collisions, the legacy no-`VERSION`
fallback and the dependency scan that publication waits for. They use temporary Git repositories and fake APIs, never a live release.

The workspace checks use isolated temporary directories, fake MCP roots and local
HTTP fixtures. They cover empty sessions, marker discovery, unsafe and removed
launch directories, root ambiguity and changes, override/fixed-identity precedence,
Python fallback, standalone signed hints before schema validation, request-local
reset and concurrent isolation, and compatible managed-layer upgrades. They do not establish
which cwd or roots a native client UI supplies, hook approval behavior in that UI,
or successful resumption of a real chat. Check those separately in the intended
client, including multiple open workspaces, and reconnect after managed entry
changes. The supplied Antigravity hook has Node and standard-library Python
implementations; test their signing and approval-preserving output separately.

The daemon smoke and soak tests (`scripts/daemon_smoke.py`) need the default
model's plain-file copy (`microsoft/harrier-oss-v1-270m`) and start a temporary daemon. Run them alone in a dedicated checkout, as
described in [daemon validation](../docs/shared-mcp-daemon.md#validation).

### Persistent artifact checks

The [artifact workflow](../docs/shared-artifacts.md) has focused checks using
temporary filesystem stores and fake boundary services, with no model or Redis
required:

```bash
PYTHONDONTWRITEBYTECODE=1 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_artifact_store.py tests/test_artifact_service.py tests/test_artifact_mcp.py tests/test_subagent_artifacts.py -q -p no:cacheprovider
```

The Full suite runs them on Linux, macOS and Windows; the cases that need POSIX, such
as a FIFO, a `flock` holder or a rename onto an open file, skip on Windows. It starts
no real Redis, and native Windows inference remains unsupported in version 1.

These files cover durable identity and first-descriptor retention, workspace and
safe-capture boundaries, byte quotas, complete integrity checks, bounded UTF-8
reads, manifest expiry/release and immutable task-contract binding. Also run the
local-inference selection above when changing manifest hydration or the checks
before dispatch, publication and result retrieval. Shared instruction changes
need the focused installer/migration and persona checks listed below. These are
commands and coverage descriptions, not a recorded acceptance run; historical
KV reports do not establish artifact-layer test or deployment results.

## Choose tests by change

The executable metadata boundary runs the same behavioral cases through its ESM
module and generated no-import code-mode adapter. It tests retained sources,
allowlisted output, exact serialized limits, invalid/truncated MCP envelopes and
credential redaction without reading real history or client profiles. It also
runs the documented code-mode recipe verbatim against Agents-Core-shaped results
in the legacy `structuredContent.result` wrapper, for a success and a refusal:

```bash
node --test tests/mcp_metadata_guard.test.mjs
PYTHONDONTWRITEBYTECODE=1 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_flows.py tests/test_mcp_tool_safety.py -q -p no:cacheprovider
```

The flow checks cover default TokenSave selectors and the AX observation/action
dependency.
See [the boundary and code-mode recipe](../docs/mcp-tool-safety.md) for its opt-in
scope and for the bounded-return gate each client class follows.

The optional bounded GitHub run observer is tested offline with scripted API
responses and a fake clock. Repeated unchanged states produce no intermediate
model output; timeout, identity changes, reruns, skipped/failed jobs and partial
pagination cannot pass. No live GitHub mutation or model is needed:

```bash
PYTHONDONTWRITEBYTECODE=1 LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_watch_github_run.py -q -p no:cacheprovider
```

| Area | Starting points |
|---|---|
| OMS/profile, exact verified bytes, protected inventory and local authority | `test_instruction_signing.py`, `test_instruction_inventory.py`, `test_instruction_signing_authority.py` (scoped trust, private storage, accepted policy, revocation, corruption, fault/concurrency checks and native Windows ACL refusal); `test_instruction_signing_interop.py` uses the optional `signing-tests` extra with pinned model-signing 1.1.1; [API and commands](../docs/instruction-signing-core.md) |
| Routing and intent | `test_routing.py`, `test_intent.py`, `test_cold_routing.py` (a cache miss: the capped shortlist with `universal_agent`, the keyword and embedding rankings, the agent catalog cards that persist and rebuild under another model, the headless resolution with `alternatives` that does not train the cache), `test_reindex_agent_cards.py` (`src.reindex` builds the cards after the stores), `test_client_profile.py` (the `AGENTS_CLIENT_PROFILE` switch and its fallback on an unknown value) |
| Protocol 2, fresh bundles and the footer version | `test_persona_protocol.py`, `test_persona_bundle.py` (including the headless trim), `test_version.py`, `test_single_encoded_results.py` (over stdio `route_and_load`, `get_agent_context`, `refresh_persona_context` and `log_interaction` return their object once instead of inside `{"result": ...}`; `route_and_load` and `get_agent_context` are also validated against the listed output schema in a client session and keep the wrapper under the shared service; for every tool in `SINGLE_ENCODED_TOOLS`, `describe_repo` and the work-map tools included, it checks only that the listing gives an object output schema accepting both shapes and changes nothing else), `test_clock.py` (the server's date and UTC offset that a `SUCCESS`, a `NO_CHANGE` and a worker contract state, on the real clock and on set ones) |
| Compact worker profiles, bounded preparation, the plain-text exchange and result validation | `test_subagent.py`, `test_subagent_mcp.py`, `test_subagent_exchange.py` (text format, file receipt, validation by `contract_revision` and `result_ref`, transcript reads and the usage counters `src/transcript_usage.py` counts from one), `test_subagent_preflight.py` (the brief preflight: each refusal and warning code, the phrases that state a rule and those that only mention it, real linked worktrees for the base check, and that a refusal stores and publishes nothing); include `test_persona_protocol.py`, `test_log_interaction_contract.py`, `test_protocol_text.py` and installer/migration checks when shared instructions change |
| Protocol text: the section files in `src/engine/protocol/`, every surface rendered from them including the pointers of their `pointer` section, and when `src/client_instructions.py` sends the initialization pointer | `test_protocol_text.py` (committed files match the render, no rule stated twice, the load-bearing phrases of each shared variant on every surface that composes it, and that each procedure moved out of the always-on surfaces reaches the description of its tool), `test_log_interaction_contract.py` (what the 2,048- and 4,096-character server windows must hold, and that the validation rules reach `validate_subagent_result`'s description), `test_instruction_pointers.py` (each pointer names every rule of the full text it replaces, and is sent only when every checkout's file is current; the section pointer of a `SUCCESS` under the headless profile and for a verified Codex client), `test_cooperation_instructions.py` |
| Delegated model tiers, catalogs, launch arguments and escalation | `test_model_tiers.py`, `test_subagent_tiers.py`, `test_subagent_tiers_mcp.py`, `test_subagent_ledger.py` (the tier ledger, its default, the usage counters and rejection codes of a validation line, its report and the recent acceptance rate per client, tier and model); fake catalogs and prepared contracts cover complexity/floor resolution, overrides, client detection, execution integrity and escalation. These checks do not establish worker quality or token savings; [model-tier contract](../docs/subagent-model-tiers.md) |
| Persistent artifacts, manifests and artifact-backed workers | `test_artifact_store.py`, `test_artifact_service.py`, `test_artifact_mcp.py`, `test_subagent_artifacts.py`; include `test_local_inference_*.py` for exact hydration and manifest rechecks, and installer/migration plus persona checks for shared instruction changes; [workflow](../docs/shared-artifacts.md) |
| Cooperation mailbox, private notifications and request tracking | `test_cooperation_*.py`, including real initialized MCP clients, schema-1/2/3 migration, durable receipt replay, private cursors, revision races, deadline-only wakeups, lost-wakeup boundaries and cancelled/shutdown waits, and the session process's lease (#900: binding, renewal, the absolute bound, a coordinator restart (#901) and the daemon's `/cooperation/lease` route, in `test_cooperation_service.py` and `test_cooperation_mcp.py`); include `test_tool_annotations.py`, `test_subagent_combined_budget.py` and installer/migration checks when shared guidance changes. Tests use isolated stores and ASGI clients, never a live daemon or model; [runtime contract](../docs/agent-cooperation/runtime.md#request-tracking-and-event-waits) |
| Durable timers | `test_watch.py` (how a time and an id are read, firing by the wall clock through sleep, a stopped service and a clock set back, two processes at one time, repeats, limits, pages and other projects, a renamed project and a deleted one, summer time, two chats at one timer, what a chat hears without asking, the user's notification, waits and their end on a drain, the exit codes of the command that waits, the four tools over the service, and the real command through a restart of a real service) |
| Skills, implants and rules, and their on/off switches | `test_skill_freshness.py`, `test_skill_invariants.py`, `test_implant_gating.py`, `test_rules.py`, `test_human_decides.py` (the approved text of the priority-zero rule and its checksum, the texts a session follows without the server, and every way to leave a rule out, none of which takes it), `test_web_search_skill.py`, `test_chat_reaction_feedback_skill.py`, `test_component_toggles.py` |
| A new test file, a workflow's test list or `paths:` filter, a moved or renamed document | `test_prepush_checks.py` (the [checks before a push](#checks-before-a-push): which test files the workflows start for and run, and link labels that spell a path other than their destination) |
| The content library's own checks, and the workflow that keeps them wired | `test_skill_invariants.py` (the mechanical invariants of a volatile skill), `test_skill_freshness.py` (the calendar freshness of its figures), `test_source_check_classification.py` (the one decision in `scripts/check_skill_sources.py` that needs no network), `test_data_skills.py` (the data skills stay wired to their agents, every listed skill exists, core skills stay within three, and each row of the lab-unit table agrees with its factor), `test_content_checks_workflow.py` (each of those four is named in a workflow's pytest command, and the freshness check sits on a schedule no condition can skip). The [Content checks workflow](../.github/workflows/content-checks.yml) runs the first four on a path filter, weekly on a cron and on manual dispatch, installing `pytest`, `python-dotenv` and `pyyaml` rather than the whole requirements file; the wiring guard runs in Documentation, which triggers on every path. The freshness check fails on the earlier of a skill's rolling window and its pinned `review_on` date, so its failure is caused by the calendar and not by a change, and a green local run says nothing about next week. `scripts/check_skill_sources.py` itself stays out of CI because it needs the network |
| URL-subscribed user rules | `test_rule_sources.py` (HTTPS, DNS/address policy, auth and bounded fetches without external network), `test_user_rules.py` (cached lifecycle, revision conflicts and damaged snapshots), `test_user_rule_tools.py` (MCP lifecycle), `test_user_rule_integration.py` (persona/worker delivery, exact selections and UI conflicts); [operator guide](../docs/user-rules.md) |
| Embedding model, its prompts, batching and the one-time model switch | `test_onnx_embedding.py`, `test_embedder.py`, `test_embedding_prompts.py`, `test_model_migration.py` (no model is loaded); the service's switch is in `test_daemon_update.py` |
| Installers: one-command install, version checks, client profiles, instructions, migration and the sync step | `test_installer_oneliner.py` (`install.sh` and `init_repo.sh --yes`; an update from a terminal that runs the real sync step and leaves the library's `.git` byte for byte; the GitHub token reaching `init_repo.sh` and never git; `AGENTS_BRANCH` becoming the update branch of a new `.env`; the list of everything missing before the clone; Unix only), `test_setup_cloud_env.py` (`scripts/setup_cloud_env.sh`; Unix only), `test_installer_python.py` (which Python setup takes and how it downloads a private one, with fake interpreters and no network), `test_installer_windows.py`, `test_installer_indexing.py`, `test_installer_profiles.py`, `test_install_instructions.py`, `test_installer_instructions.py`, `test_codex_instructions.py`, `test_protocol_migration.py`, `test_inject_mcp.py`, `test_installer_sync.py` (both installers' sync section around a stub, the GitHub token only for the step; a pseudo-terminal on Unix, `cmd.exe` on Windows) |
| Agent frontmatter and metadata | `scripts/validate_agents.py` |
| Stdio bridges, automatic workspace binding and the bridge's cooperation lease renewals (#900) | `node --test bridge/test.mjs`, `test_python_stdio_bridge.py`, `test_python_workspace_hook.py`, `test_workspace_auto.py`, `test_config_client_root.py`, `test_daemon_clients.py`, `test_daemon_registrations.py` (isolated fixtures; native client UI checks remain separate) |
| Repository memory and `log_interaction` | `test_describer.py` (hash, plan, prompt, protected writes and the context bundle's caps in shown units), `test_managed_section.py` (the repository-memory section editor), `test_server_describe.py` (the tool's responses, including large and escape-dense repositories that stay under Claude Code's inline limit), `test_server_sandbox.py`, `test_history.py`, `test_read_history_size.py` (`read_history` listings under Claude Code's result limit, an entry read whole by its id, the `since` and `until` range in every mode and each row's dates), `test_actuality.py` (the server clock's spelling and a row's `as_of`, `as_of_source` and `age_days`, which `test_shared_memory.py` and `test_claims.py` check for their tools), `test_per_repo_memory.py`, `test_log_interaction_async.py`, `test_log_worker_startup.py` (sink threads start on the first write, not on import; concurrent first writes share one consumer; a failed start drops that write and a later one retries), `test_log_interaction_contract.py`, `test_log_safety.py` (the checks before a write: redaction, withheld fields, glued tool-call markup and the short `revises` note that keeps the longer entry), `test_turn_log_hook.py` (the hook that logs a headless or interactive turn from its transcript: the notice beside a prompt, the last delivered answer per turn under a key that survives rotation, the turns left to the model's own call or kept out by `journal=false`, secret cleaning with the repository's detectors and `src/memory/turn_redaction.py` against the second review's corpus of secrets and false positives, attribution against the footer and only by Agents-Core's servers while the model's own `log_interaction` counts under any server name, and under another name only with Agents-Core's arguments, so a CRM's tool of that name leaves the turn to the hook, every installed agent's name, visible failures, the watchdogs, also without a usable standard error (the hard one on `os.devnull` while a computation holds the interpreter lock, the soft one's message guarded, the reason never raised), and the fallback journal, the keyed journal writer and its removals recorded for sync before the journal changes and taken back when the change or the record fails, kept when the file is unreadable after the move, every place that records one, and the finish rules the protocol texts carry), `test_turn_redaction.py` (the line rule that masks the rest of a line after a word that names a secret, against the final verification's 141 secret shapes, 117 syntaxes around a secret's name and 1,000 symbol passwords, and the attempt 4 verification's shapes by class: values below a label line, fences, tables, name-value pairs, heredocs and continuations, joined names and client options, prose-common words, dotted calls and property names, values written before their label, bounded quotes and URL user tokens; the shapes that still pass, over-masking on 79 benign strings, 60 sentences of everyday prose and the lines the new classes must leave alone, no line break lost outside a masked span, and the time of long lines and of the ten shapes that were slow; and the attempt 5 verification's classes: values after a command or a label line in any form and a prompt's output, database clients' tables, an element named like the mask, element and object pairs, plurals, quoted CSV fields, client options in any order, URLs with slashes and Oracle credentials, the bounds below a label, sentences that point below, names that begin with a strong word, Russian words and misspellings, values on standard input, apostrophes, seed phrases, everyday environment names, blocks that keep their line breaks, indentation and fences, code bodies, steps and properties that stay, shared memory's own patterns, and the slow shapes linear at 1 MB; and the attempt 6 verification's classes: a value in inline backticks under a label that opens no fence, seed phrases after any label that names one and by their shape while prose about a seed stays, box-drawing tables and a box of keys and values that is none, credential bullets of any length and steps with paths that stay, label lines that end in a dash, an arrow, `is`, a remark or an emoji, lead-ins and remarks before a colon, Latin-1 letters, swapped letters, keyboard-layout slips, lookalike letters and Russian words for credentials, heredocs cut short and Windows paths that mask nothing past their block, and these classes linear at 1 MB), `test_turn_log_hook_sync.py` (the hook's removals recorded for sync on the two machines and the local bare repository of `test_user_sync_history.py`: a corrected answer or a withdrawal after a reconcile, both writes in one second, a record taken back when the journal change fails, the window of a hook killed inside the change, the checkout resolved before the journal lock, and unchanged reconciles), `test_turn_record.py` (the closed v1 `record` schema; [turn records](../docs/turn-records.md)), `test_memory_acceptance.py` (MEM-01: durable acceptance, `idempotency_key` retries and recovery; [acceptance](../docs/memory-acceptance.md)), `test_history_artifact_safety.py` (journal artifacts never read or import a linked private journal), `test_thread_close_miss_rate.py` (`scripts/thread_close_miss_rate.py`: outcomes per slug, the old spellings it merges, the rate and its band) |
| The repository graph in `describe_repo` (#1201) | `test_repo_graph.py` (which lines become links and that each cited line holds its target, the overview and a node's neighbours within their budgets, what is read again after an edit, hostile text and names, symlinks, `.env` files and `core.fsmonitor`, the caps, the time of hostile files, and a description that survives a failed graph); temporary git repositories |
| Shared native memory (`read_shared_memory`) | `test_shared_memory.py` (the native stores, scopes, skipped secret-bearing files, the background index and the tool), `test_memory_ui.py` (the Memory tab that reads the same places); temporary homes, and a deterministic bag-of-words embedding for the index checks; [guide](../docs/shared-memory.md) |
| Actuality of entries and notes (#876) | `test_entry_actuality.py` (the closed `actuality` map and its refusals, the replacements readers derive from the journal without rewriting an archive or a synced segment, a turn's copies folded into one row and a replaced entry ranked below its replacement, through the module and through `read_history` with vectors that rank by a number in each entry, and the same keys in a memory note's frontmatter); the argument's contract is in `test_log_interaction_contract.py`; [actuality](../docs/memory.md#actuality) |
| Validated claims and the Kalman estimators | `test_claims.py` (the filter's states, contradictions, decay, evidence dates, an end of validity and replacement, the store and both tools), `test_estimation_kalman.py` (the scalar filter, gating and time to a threshold), `test_estimation_rate.py` (the fading-memory Beta rate), `test_warmup_estimate.py` (the warmup duration learned across starts and the `warming_up` hint it phrases); a fake clock and temporary stores; [guide](../docs/validated-claims.md) |
| Work map | `test_workmap_store.py` (parent operations with `carry`, server records, folding and the shared safe-file pattern of `src/safe_store.py`), `test_workmap_view.py` (dependency order, budgets, deltas, the cost line that totals the workers' usage counters and node records), `test_workmap_stalls.py` (the loop and stall signals of the map view, each at its threshold and below it, with ages under an injected clock), `test_workmap_binding.py` (packages bound to nodes, the submission through `workmap_submit` and the usage records a node keeps), `test_workmap_tools.py` (`workmap_update` and `workmap_view` over the registered workspace), `test_workmap_evidence.py` (the `detail="evidence"` sample: its order, cuts, error shapes, every result type and a pruned contract), `test_workmap_context.py` (the hand-back measurement of `evals/scripts/workmap_context.py`); [guide](../docs/workmap-plan.md) |
| Decision queue | `test_decisions_store.py` (every operation and refusal, field limits, all-or-nothing calls, torn lines and torn writes, the size cap, concurrent writers, the fold cache and `python -m src.decisions`), `test_decisions_chain.py` (the hash chain: links and commitments, a damaged or rewritten line found by the fold and `verify`, a broken chain read but never written to, concurrent appends, signatures and statements checked in the log, the export that holds no closed body and verifies alone, the pinned core specification, the `spec` event of a new addendum, a log of the test-only addendum 9999 read by this version, `critical` events and `needs_newer_reader`, a SHA3-256 commitment, `ext`), `test_decisions_signing.py` (passkey enrollment and signed answers, batches, outcomes and openings through the routes, with a software P-256 key (`decisions_webauthn.py`) and browser-shaped client and authenticator data, and every refused assertion: origin, 127.0.0.1, relying party, UP, UV, type, another key, another statement, a reused, expired or other session's challenge, the counter, a stale revision, a changed question, an unsigned answer after enrollment), `test_decisions_quality.py` (confidence, expectation and review dates, outcomes from agents and the user, review due, `follows_from` and `led_to`, stats per signer), `test_decisions_tools.py` (`decision_update` and `decision_view`: registration and hints, answers encoded once over stdio, the workspace refusals the work-map tools give, answers kept within the inline limit), `test_decisions_ui.py` (`/ui/api/decisions…`: the reads behind the UI session and the page header and not activity, the writes behind the Origin and the header and counted as activity, 409 on a stale revision, the batch accepted all or none, the Also waiting counts, and no path in any answer; a test daemon), `test_decisions_integrity.py` (each finding of the security reviews and the bot reviews, played as its reviewer played it), `test_flows_ui_page.py` with the `decisions*` scenarios of `flows_ui_page_harness.mjs` (the tab's sections, cards, links and strip, a full and an empty queue, the answer flow, the in-page batch confirmation, a revision conflict, enrollment at localhost, the link to localhost from 127.0.0.1 and `signature_required`, signing with a stubbed `navigator.credentials`, the opening dialog, the review section, the stats panel, badges, the visibility filter and the integrity banner); [guide](../docs/decisions.md) |
| Gate for sends and for decisions about people | `test_human_gate.py` (every state of the gate's table asked through the hook's own process with events, button reports and transcript rows in Claude Code's form: ordinary sends in every permission mode and what their prompt says, the human's allow rules and where the client saves them, the files the gate stands on and every way that leads to one, servers by who registered them, the one new page that is not asked about and every call that is not that one, a change of a page by the readers its call names and while something is held, inputs made to fail the hook, signatures made through the Decisions tab's routes with the software passkey, another text, addressee, tool or key, several questions about one action, files a call names, a used, expired, corrected or withdrawn approval, two sessions at once, broken logs and state, buttons and forged reports of them; the question about one action; the guide's table and what it says is not recognised held to the code's), `test_human_gate_installer.py` (what the installer writes, run as the client runs it, a gate whose script, interpreter or code is gone and what that stops, setup options and warnings, every byte of the user's settings kept, removal by the installer and the uninstaller; temporary profiles); no client is started; [guide](../docs/human-gate.md) |
| Day map | `test_daymap_transcripts.py` (the record built from the committed rows of `fixtures/daymap/rows.jsonl`, the row rules, privacy, the day's bounds across daylight saving, links, settings and the command line), `test_daymap_store.py` (saved days: merge, one pass over several days, carried threads, overlapping and concurrent scans, unreadable earlier days, `open-repo remove`, temporary files, retention, `coverage`, privacy of the state directory); temporary configuration and state directories, an injected git; [guide](../docs/day-map.md) |
| Installed workflows and caller targeting | `test_flows.py`, `test_server_flows.py`, `test_flow_result_size.py` (the result size `run_flow`, `get_flow` and the persona tools declare), `test_config_client_root.py`, `test_daemon.py`, `test_thread_inventory.py` (the `thread-close` helper), `test_pr_threads.py` (the `pr-review` thread helper with a faked `gh`: the default mode, resolved threads where someone else spoke last, `--closed`, the autodev mode, which refuses `--resolve-mine`, shows the owner's reviews and marks each thread and review as a trusted bot source or not, and `--check-complete`: the rule of `src/schedules/thread_check.py` that the broker's `gh.check_complete` shares, the owner's exemptions, the marker for both autodev identities and a refused listing that fails the check) |
| Cloud issue-agent dispatch, startup acknowledgement and its deletion, reactions and receipt collapse | `test_issue_agent_bridge.py` (template and installed workflow, mocked APIs; no live sessions) |
| Copilot review requests for cloud autodev pull requests | `test_workflow_permissions.py` (the `COPILOT_REVIEW_TOKEN` secret is read only by jobs in the `copilot-review` environment, no workflow triggers on `pull_request_target`, a job that reads a token secret on `workflow_run` checks nothing out, and the sweep runs after each Documentation run of one of this repository's pull requests, while a run that sweeps nothing never takes the sweep's concurrency group); the request script of `.github/workflows/copilot-review-autodev.yml` has no automated test; [guide](../docs/cloud-runs.md#cloud-environment-with-agents-core) |
| Roadmap map on GitHub Pages | `test_roadmap_map.py` (the roadmap parser, the ten stage rules and their order, pull request links, the trust rule for pipeline comments, the pull requests no issue on the map names that wait for the owner (each readiness failure, drafts, forks and linked ones left out, the cap of twelve and its note, their three reads each, their chips in the Waiting for you slot), what stops the merge of each open pull request (a conflict, open threads, failed or running checks, a state GitHub has not worked out, and the clean one that still waits for the owner), the growing pauses of its request on a fake clock, the last release, the For you level (what the pipeline holds for the owner, close reports and new risks), the Stack level (each chain from `dev`, a held update, the usage gate line), the Changes feed and its stored window, the Review rounds (findings by severity, the round limit, a repeated path), the request and redirect bounds at their worst case, the page's content security policy and text sinks, the copied web UI tokens, the workflow's permissions and deploy condition, its event triggers and the pipeline-comment filter it shares with its concurrency group, and the one build that follows an unknown merge state, against the synthetic `fixtures/roadmap_map/github.json`; the tests that run the page's own JavaScript skip without `node`; the Documentation workflow runs the file; no live GitHub read); [guide](../docs/roadmap-map.md) |
| Personal and repository flows, attached libraries, the `/ui` settings page and its sign-in | `test_user_flows.py`, `test_flow_libraries.py` (`AGENTS_FLOW_LIBRARIES`: entries refused, a flow that two libraries hold applied from neither, the library a save goes to), `test_component_toggles.py` (switches and the Agents listing), `test_daemon_peer.py` (loopback owner lookup per OS), `test_flows_ui_page.py` (page script in Node through `flows_ui_page_harness.mjs`; skipped without `node`) |
| Git-backed local flow versions and migration | `test_library_history.py` (durable writes, recovery, legacy aliases and Git isolation), `test_user_flows.py` (MCP/editor read and restore contract), `test_user_sync_versions.py` (complete filtered history across machines); the Full suite runs them on Linux, Windows and macOS |
| Existing library connection choices | `test_user_sync_connection.py` (whole-library comparison, explicit merge/replace, stale confirmation, private adoption recovery and publication boundaries), `test_sync_ui.py` (mode-bound preview/detail API and authentication), `test_user_sync_github_setup.py` and `test_flows_ui_page.py` (terminal and web wizards), `test_user_sync_install.py` (unattended setup requires a choice) |
| Sync of the personal library between machines | `test_user_sync.py` (two libraries as two machines against a local bare repository), `test_user_sync_ahead.py` (commits made in the library outside sync, and every relation of the local branch to the remote one), `test_user_sync_github.py` and `test_user_sync_github_setup.py` (GitHub sign-in, API and the wizard against a fake GitHub), `test_user_sync_history.py` (each repository's history merged across machines), `test_user_sync_memory.py` (files under `memory/`, format 3 and what an older version does with it), `test_user_sync_schedule.py` and `test_user_sync_trigger.py` (scheduled runs with a fake OS, the stdio trigger), `test_user_sync_install.py` (the installers' sync step and setup from `AGENTS_USER_SYNC_*`); the Full suite runs them on Linux, Windows and macOS, with the real scheduler and secret store of each runner. `test_daemon_user_sync.py` covers the daemon's sync loop, its admin endpoints and `user-sync` command with a fake engine (no git); `test_sync_ui.py` the web UI's `/ui/api/sync` routes (access checks, the queue, no secret in any answer) with a fake engine and a fake GitHub, and `test_flows_ui_page.py` the header chip, the Sync page and its wizard |
| The settings page's landing page: answer counts from history files, connected AI apps, `X-Agents-Client` and the overview | `test_usage_stats.py` (fixture histories, a fake clock and a test daemon; no model), `test_daemon_clients.py` (the header per client), `test_landing_overview.py` (repository links, sizes, configured apps), `test_updates_ui.py` (the Updates section's data and route), `test_flows_ui_page.py` (the page itself) |
| The settings page's Autodev page (#348) | `test_autodev_ui.py` (`/ui/api/autodev…`: access checks, the defaults, saves through the config module with the file's content, mode and no partial file after a failed write, every refusal leaving the file unchanged, a changed or invalid file, the switch: `run` refused without `accept_shared_account`, without a passing `autodev ready` recorded in the last 15 minutes or after a trip, and turned on with the acceptance once both hold (#350), the turn-off withdrawing it, Codex's stage availability from the stored check, the status with the recorded result and the missing items and without secrets; a test daemon, a temporary state directory, a fake command runner and broker credentials, a GitHub client and a key reader that fail the test when used (the daemon reads no credential), so no CLI, model, scheduler job, keychain read or network call happens), `test_flows_ui_page.py` (the page: the defaults, Codex unavailable with the reason, the recorded `autodev ready`, `run` offered only on a recent passing one and turned on after the acceptance question, a save, a refusal, the switch), `test_schedules_codex.py` (the configured stage availability) |
| The settings page's History tab | `test_history_ui.py` (`/ui/api/history…`: access checks, registered workspaces and history files only, portions, search; a test daemon), `test_flows_ui_page.py` (the tab, portions on scroll, Contents by day, Source, files, search and links) |
| The settings page's Memory tab (#297) | `test_memory_ui.py` (`/ui/api/memory…`: the Claude Code configuration directories from the environment and `client-configs.json`, access checks, places only from that discovery, symlinks refused, merged projects named after registered workspaces, the newest item by `metadata.modified`, search, saves against the version shown, creation, delete into the trash, copy and move with `target_exists` and Replace; a temporary home and a test daemon), `test_flows_ui_page.py` (the tab: per-directory chips, Contents with Not in MEMORY.md and Broken links, Rendered and Source, `[[name]]` links, a save with a conflict and Reload, Add to MEMORY.md, a new item with its type, Delete and Move confirmations, Copy with Replace, the directory select and search) |
| The settings page's Work map tab | `test_workmap_ui.py` (`/ui/api/workmap…`: the tab's reads of registered workspaces' work maps, behind the UI session and the page header, read-only; a test daemon, no model and no network), `test_flows_ui_page.py` with the `workmap*` scenarios of `flows_ui_page_harness.mjs` (the slots the tab summarizes, the layers, docking and lanes its layout computes, the geometry of its edges, the map picker, which map a link opens and what the page says of an unknown one, how a map is named, Present, refit and resize, a held or retried map read, and a revoked session) |
| Daemon and client configuration | `test_daemon*.py`, `test_config_client_root.py` |
| The autodev runner (`src/schedules/`) | `test_schedules_tick.py` (slots, catch-up, `missed`, continuations and allowed hours on a fake clock), `test_schedules_gate.py` (every gate branch on GitHub responses in `fixtures/autodev_gate.json`, forged state comments ignored, and real responses of IEZhu/Agents recorded read-only in `fixtures/autodev_gate_recorded.json`), `test_schedules_github.py` (the read-only client and the keychain provider, both faked; redirects refused against a local HTTP server), `test_schedules_supervise.py` (no process of a run survives a normal exit, a timeout, a double fork or a stop signal to the supervisor; `caffeinate`; the run lease), `test_schedules_launchagent.py` (the scheduler job with a fake `launchctl`), `test_schedules_drift.py` (content compared with the trusted repository's tree, unaffected by index flags, ignore rules or a `pinned` the installation lacks), `test_schedules_repos.py` (the trusted repository, one-off session repositories, bundle refusals and quarantine refs and files with their pruning, the commit cap, an oversized symbolic link target refused unread, the import against the session's base after main moved, fast-forward-only promotion, planted hooks and configuration, drift against the trusted `pinned`, environments with a fake builder: only commits of main, no symbolic links, built in a sibling and renamed; throwaway repositories under `tmp_path`, a local path as the remote), `test_schedules_runner.py` (the commands, configuration and run records; a killed run's socket removed after the sweep), `test_schedules_automatic.py` (the automatic mode of #350: `autodev ready` naming each missing condition, among them each protection value, credential, a missing, failed or future probe record per mode and kind (an old passing one still counts), a Codex select's Claude fallback probes and a missing, outdated, withdrawn, future-dated or stale acceptance (a trip by count or date, an unreadable `tripwire.json`); the recorded result for the page; `enable --mode run` with and without `--accept-shared-account`, a trip during its checks, the withdrawal by `disable` and `dry-run`; the tick's refusal of a scheduled run and continuation and the child's check after a trip; the schedule-off notification's fixed phrases; the risk list pinned to the plan; synthetic GitHub answers in `fixtures/autodev_preconditions_synthetic.json` and stored probe records only), `test_schedules_socket.py` (the runner socket on real sockets: placement away from session-writable paths, also by file identity against case-variant and `/System/Volumes/Data` aliases, the fallback for an over-long path, cleanup after a run, an exception, SIGTERM or SIGHUP and after a SIGKILL, the whole-request read timeout against a trickling writer, handler deadlines and one overall close wait, session-bound types, the narrow argument defaults, the request registry and the thin clients on the resolved base interpreter), `test_schedules_workers.py` (the worker launcher with fake `claude` and `codex` workers and a throwaway trusted repository: argv, environment and stdin of both worker types, a wrong `worker_context` length, `valid: false`, `partial`, `failed` and `input_required`, evidence naming another head, session refs that try to inject a git option, `--end-of-options` on every git call, an outside symbolic link and a gitlink in the materials, a decoy read and a decoy marker in the output, the follow-up effort, the restricted last review, the pre-mortem and the verification review, the records read back by the broker, the Codex schema derivation and the fallback to Claude, the thin client end to end), `test_schedules_heavy.py` (the heavy-process lease: a second grant and a foreign `pytest` refused, also end to end through the real client and probe, refused when `ps` fails, the requester's ancestors excluded only up to the session root, no lease held after the socket closes during a grant, release when a client disconnects or dies, the `heavy` client's command and status); `test_daemon_autoupdate.py` covers the auto-update waiting for the run lease. No test reaches GitHub, the keychain or launchd |
| The autodev run sequence (#347) | `test_schedules_sequence.py` (whole runs with the fake `claude`'s stage, probe and worker modes, synthetic GitHub answers in `fixtures/autodev_select_synthetic.json` and `fixtures/autodev_preconditions_synthetic.json`, a fake broker transport and push runner and a throwaway trusted repository: the dry-run printout with an empty broker log, select, implement and submit with the exact broker operations, each missing precondition, the control-path patch and bundle, a changed `.git`, invalid outputs, the checks after implement, the decoy tripwire, a failed probe, the stage timeout, resume with a foreign head, a new review before the push and the merge base, the Codex select stage and the Codex fallbacks; macOS only), `test_schedules_candidates.py` (the GET-only candidate fetch), `test_flow_execution.py` (the effort table from a stored `claude --help` excerpt), `test_schedules_stages.py` (the stage schemas pinned to the flows, the models, prompts, inputs files and the stream parser), `test_schedules_preconditions.py` (each missing item of a real run), `test_schedules_run_state.py` (`state.json` and its read-only copy), `test_schedules_report.py` (the report and the notification's arguments), `test_schedules_broker_sequence.py` (the broker's runner-internal operations), `test_schedules_repos_sequence.py` (the session repository with the branch, the export and the quarantine), `test_schedules_integrity.py` (the post-session `.git` check) and `test_schedules_workers_sequence.py` (one worker service across stages, open security risks and risk candidates). No test starts a model, reaches GitHub or reads the keychain; the owner's live steps are listed in docs/autodev-sequence.md |
| The update channel (#381): the branch an installation follows | `test_update_channel.py` (the `.env` key read without the rest of `.env`, an exported override, `set_branch`'s refusals and records, `channel` and `python -m src.update_channel`), `test_self_update.py`, `test_daemon_update.py` and `test_daemon_autoupdate.py` (switching inside the update transactions: only from the previous setting, never for an exported branch, a release merge commit is no downgrade, a target branch in another worktree, a channel saved during the build, the activation gates and the rollback of the target branch's upstream), `test_env_file.py` (the `.env` bindings both writers change, checked against python-dotenv's parser, and the installers' branch helper; on Windows also run without the server's dependencies), `test_updates_ui.py` (`/ui/api/updates`: access checks, the channel without secrets, a save of `dev`, a stale revision, unsafe, unoffered and missing branches, a downgrade only with its confirmation, a busy `control.lock`, `set_branch` off the event loop), `test_flows_ui_page.py` (the overview's Updates section: a save, a confirmed and a declined downgrade, a conflict), `test_installer_oneliner.py` (`AGENTS_BRANCH` through `install.sh` and the real `.env` step of `init_repo.sh`, and `scripts/_helpers/env_branch.py`, which `init_repo.bat` calls too). Temporary git repositories and a local bare remote; nothing is updated |
| Updates, startup and readiness | `test_self_update.py`, `test_startup.py`, `test_readiness.py`, `test_startup_handshake.py` (slow; a fake dense adapter, no model), `test_langfuse_compat.py` |
| Dependency changes delivered by both updaters (#181) | `test_daemon_update_dependencies.py` (which manifest changes need no environment, a new one or maintenance; comment-only requirements edits; the changed fields named, #364), `test_environments.py` (the environment id, what a build installs, carried extras, refused option, path and conflicting lines, the base interpreter and its version, `requires-python`, reuse, a failed or late build leaving nothing, the `.venv` switch from the setup directory and between links with its restore, the Windows junction path with a stub and, on Windows, a real junction, pruning and an interrupted prune), `test_self_update.py` (the stdio updater: the staged reindex on the new environment, the switch after the fast-forward and the store move, `.venv` restored after a failed merge, store move or switch, a resumed activation, the in-place path refusing), `test_daemon_update.py` and `test_daemon_autoupdate.py` (the service: the build while serving, the switch in maintenance, a failed switch, probation failure and `recover`, the `environment` note, the bridge refusal and a failed build's reason), `test_init_repo_venv.py` (setup with a `.venv` link), `test_schedules_drift.py` (modules under `.venvs` are not runner code), `test_clean_whitespace.py` (the cleaner skips `.venvs`), `test_uninstall.py` (`.venvs` and the `.venv` link). `venv`, `pip` and the version probe are faked: no network and no package installs |
| Personal runtime composition for the daemon and standalone stdio | `test_personal_runtime.py` (the Personal default: stdio serves before the deferred update and sync callbacks, history after strict daemon readiness, the editor and sync lifecycle), `test_runtime_composition.py` (injected daemon components and history hook, stdio join and log drain after startup or transport failures, a failing sync start); fake startup boundaries and temporary directories, no model or live daemon; [boundary](../docs/personal-runtime-boundary.md) |
| Optional session readiness hooks and compaction reminders | `test_session_readiness.py` covers generated adapters, event/output shapes, copied runtimes, backups, uninstall and a real stdio helper handshake. It calls no model and does not establish interactive client rendering; [installation and limits](../docs/session-readiness.md) |
| Emoji thread status and the Claude desktop interrupt watcher | `test_thread_status.py`, `test_thread_status_interrupt.py`, `test_thread_status_installer.py`, `test_codex_thread_titles.py` (temporary profiles and transcripts, fake SDKs), the rule's wording in `test_rules.py -k thread_status`, `test_uninstall_thread_status.py` (removal of the generated handlers and runtimes, which the Full suite also runs without the server's dependencies); no live client; [guide](../docs/thread-status.md#verification-and-sources) |
| Merge-protection guard | `test_merge_protection_guard.py` (commands the hook refuses and lets through, the answers for each client), `test_install_merge_guard.py` (registration, update and removal in temporary profiles); no live client and no GitHub call; [guide](../docs/merge-guard.md) |
| Calendar versions and release publication | `test_bump_plugin_version.py`, `test_release_version.py`, `test_version.py`, `test_workflow_permissions.py`, `test_vulnerability_gate.py`; temporary Git histories and fake APIs cover displayed versions, immutable tags, retries and publication permissions, without writing to GitHub; [release procedure](../docs/releases.md) |
| Data isolation and storage | `test_data_isolation.py`, `test_vector_store.py`, `test_file_lock.py` |
| Language detection | `test_language.py` |
| Evaluation runners and providers (`evals/runners/`) | `test_persona_dialogue*.py`, `test_bench.py`, `test_local_provider.py`, `test_openrouter_provider.py`, `test_eval_cache_routing.py`, `test_eval_retrieval.py` |
| Evaluation of the searches over stored notes (`./scripts/eval.sh search`) | `test_eval_search.py` (one run over the corpus with recorded embeddings, without a model or a network; the gate against `thresholds.json` and its failure on broken rankings; the committed report; the tools rank as the evaluation does), `test_eval_search_data.py` (labels, counts and wording of the questions), `test_eval_search_metrics.py` (each metric on an example worked out by hand), `test_eval_search_live.py` (`--live` over temporary stores writes no text); when a search changes its numbers on purpose, run `./scripts/eval.sh search --baseline <version>` and commit the report and the thresholds; [data](../evals/datasets/search/README.md) |
| Evaluation scripts, statistics and telemetry | `test_ablation_harness.py`, `test_ablation_compare.py`, `test_ablation_hosted.py`, `test_prompt_ab.py`, `test_local_ab.py`, `test_compare_rules.py`, `test_bench_significance.py`, `test_label_with_claude_alloc.py`, `test_telemetry.py`, `test_context_size_audit.py` (`evals/scripts/context_size_audit.py` measures what activation puts into a client's context, offline and without the embedder) |

Patterns in this table name groups of files. See the directory for the full list.
Do not treat an old test count or duration as an expected result; pytest reports
the selected, passed, skipped and deselected tests for each run.

## Native Windows installer checks

The [Full suite workflow](../.github/workflows/full-suite.yml) runs
`test_installer_windows.py` on Windows with real Python 3.10 and 3.11 environments,
once before it installs the server's dependencies and once with the suite.
It launches the unchanged batch installer through `cmd.exe`, including its version
probes and `set /p` prompt. Explicit `N` and empty Enter must reject an existing
Python 3.10 venv, one that reports version 3.15 or a broken venv whose base interpreter
is missing, preserve the environment, and exit before activation. A supported venv
reaches an activation sentinel that exits with code 77. The choice of Python runs with
stand-ins for `py`, `python` and `python3` as the only ones on `PATH`: the newest
supported version wins, an activated `.venv` of the checkout does not count, and without
a usable Python setup names the reason, keeps a working environment and refuses to
recreate it. One case recreates an environment with a real Python. This checks the choice
and the reuse gate; it does not complete dependency installation, download a model, or
change MCP client settings.
`test_installer_indexing.py` runs the installer's indexing section in `cmd.exe` with a
stub engine and requires that setup shows its progress before each index. Its other case
takes the same program from the file's `echo` lines and runs on every system.

The run before the dependencies also includes the Codex discovery, MCP registration and
managed-instruction migration checks.
`test_install_client_hooks.py` covers detected-client lifecycle selection, independent
prompts, explicit skips, SDK setup failure and preservation in temporary profiles.
The native installer hook harness verifies both real setup entrypoints.
`test_codex_mcp.py` covers isolated TOML profiles, transport preservation, repeat
setup, malformed input and failed writes or backups. The instruction hook harness
checks that real setup writes both instructions and MCP, and that `--skip-mcp`
writes neither.
`test_installer_profiles.py` also runs the actual MCP setup hooks against default
and alternate client profiles, using native `cmd.exe` on Windows and Bash on Unix.
It checks exact configuration targets, preserved inactive profiles, and paths with
spaces without modifying the user's client files. Backup regressions freeze the
clock, preserve pre-existing and repeated snapshots, and reject updates when backup
creation fails. `test_backup_file.py` checks the shared backup helper and partial-copy
cleanup without changing live configuration. Unix-specific cases also repeat
malformed-config failures (including empty files, BOM-only files, malformed JSON
with a UTF-8 BOM, and invalid UTF-8) and require exit code 1 while preserving the
original bytes and every backup. Repeated Claude Code permission updates also
preserve each snapshot byte for byte.
`test_installer_sync.py` runs each installer's token handling, argument parsing,
sync section and summary line around a stub of `python -m src.user_sync`: `--yes`
and `AGENTS_ASSUME_YES` reach the step, which then never asks; stdin from NUL is no
console; the GitHub token reaches no child on Windows and only the step on Unix
(fake `pip`, `git` and `python` report it); and a failing step never fails setup.
On Unix it also runs the real step in a pseudo-terminal, in a copy of the
installation.
`test_installer_instructions.py` executes the actual template selection, skip guard
and Codex instruction hook from each installer in temporary directories. Unix
uses Bash; Windows uses native `cmd.exe`. These focused checks cover template
selection (a stale `AGENTS_PERSONA_PROTOCOL` value is ignored), repeated updates,
override precedence and errors without running dependency installation or
editing real client settings.
`test_daemon_peer.py` (standard library only) checks the flow editor's loopback
owner lookup on a real connection from a child process: `GetExtendedTcpTable` and
the process token on Windows, `/proc/net/tcp` on Linux, `lsof` on macOS. Because
the hosted runner is elevated, a step of its own runs `scripts/dev/peer_check_probe.py`
as a temporary standard (non-administrator) local user.

To reproduce the run without the server's dependencies in PowerShell, with a Python
3.11+ selected that has none of them installed:

```powershell
python -m pip install pytest python-dotenv
$env:AGENTS_TEST_PYTHON310 = 'C:\absolute\path\to\Python310\python.exe'
python -m pytest tests/test_installer_windows.py tests/test_installer_instructions.py tests/test_codex_instructions.py tests/test_codex_mcp.py tests/test_install_instructions.py tests/test_installer_profiles.py tests/test_backup_file.py tests/test_install_client_hooks.py tests/test_hook_config_concurrency.py tests/test_install_merge_guard.py tests/test_merge_protection_guard.py tests/test_installer_sync.py tests/test_protocol_migration.py tests/test_daemon_peer.py tests/test_file_lock.py tests/test_env_file.py -v
```

The workflow sets `core.autocrlf false` before checkout so the byte-exact
migration checks see the committed line endings; use a checkout made with the
same setting.

`test_installer_windows.py` skips on macOS/Linux; there the profile and
instruction hook tests run their Bash variants and skip the `cmd.exe` cases. On
Windows, the Python 3.10 cases skip when the variable is absent locally and fail
if it is absent in CI. The workflow supplies the actual interpreter path from
`setup-python`.

## Clean installation

```bash
tests/clean_install/run.sh ubuntu:22.04 private --packages python3 -- --skip-index
```

This installs the committed state of the checkout in a fresh container with
`install.sh` on standard input, as the README command does, and needs Docker. An
ordinary user without `sudo` runs it; the container has only `git`, `curl`,
certificates and the packages named. It checks where the environment's Python came
from (`system` or `private`), the stdio handshake and, without `--skip-index`, that
every skill and implant is indexed. Then it installs a second time, which must
download no Python, and uninstalls. The
[Clean install workflow](../.github/workflows/clean-install.yml) runs it on Ubuntu,
Debian and Fedora when an installer file changes, and weekly on the default branch,
because a new distribution release can break an unchanged installer.

## Isolation and resource use

[conftest.py](conftest.py) redirects derived stores and update state into a
temporary directory before test collection. It seeds available skill/implant
stores from this checkout and pins the embedding model from the environment,
or from this checkout's `.env` when the environment has no override. It also
redirects `AGENTS_ROUTER_DATA_DIR` away from live router state and removes an
inherited `CLAUDE_PROJECT_DIR`, which Claude Code exports to the servers and
hooks it starts. Otherwise that variable would outrank the working directory
that client-root tests set and aim memory and flows at the live project. It also
removes `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `AGENTS_CURSOR_MCP_CONFIG`,
`AGENTS_CLAUDE_DESKTOP_CONFIG` and `AGENTS_ANTIGRAVITY_MCP_CONFIG`, which would
otherwise outrank the temporary home of installer and migration tests and make
them write the user's real client configuration. Tests that need one of these
variables set it themselves. It also points `AGENTS_SERVICE_DIR` to a temporary directory,
and the autouse `service_state_dir` fixture gives every test its own empty one.
Without it, a test that reads or writes the service state (`src.daemon.state.state_dir`):
the daemon's files, the autodev configuration, run records and the run lease, would
use the live installation's directory under `~/Library/Application Support`. A test
that needs the default location removes the variable with `monkeypatch.delenv`.
The autouse `no_real_notifications` fixture fails a test that would let the autodev
runner's notification (`src.schedules.report.notify`) run the real `osascript` on macOS:
a test context passes a fake `notify_runner`.
The autouse `server_clock` fixture sets the server clock (`src.engine.clock.now`) to
2026-12-07 in UTC+01:00 for every test: a persona answer states today's date and a
worker contract hashes the day of its preparation, so a test that activates or
prepares twice and compares the two would otherwise fail in the run that crosses
midnight. The fixture returns a function that moves the clock; `test_clock.py`
overrides it and reads the real one.

Tests that build the skill or implant retriever, such as `test_data_isolation.py`,
may still load an embedding model and re-embed the temporary stores, even when slow
tests are excluded. A fresh worktree has no copied `.env` or `data/`, so it may need a
cached model or a download even when slow tests are excluded: the engine default,
`microsoft/harrier-oss-v1-270m`, is about 1.1 GB. To use a model that is already
cached, export it, for example
`EMBEDDING_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`. Do not copy secrets
or symlink the live `data/` directory just to make a documentation check run.
Run one heavy test or embedding process at a time; start with focused checks.

### The content guard's executing leg

[test_content_checks_workflow.py](test_content_checks_workflow.py) and
[test_project_manifests.py](test_project_manifests.py) do not only read the
workflows. Some of their assertions execute a workflow's `run:` script, which
is the only way to tell a step that really runs a check from one that mentions
it, and executing a step means running that script with a shell on this
machine. What the step gets instead of the machine: a throwaway copy of the
repository's tracked path names with `HOME` inside it, a `PATH` holding
recording shims for every spelling of pytest, pip and the interpreter plus
`cat`, `chmod`, `ls`, `mkdir` and nothing else, and a refusal to start a step
that would run another program, dispatch through a builtin such as `eval`,
define a shell function, `cd` out of that copy, write a shim outside it or
redirect anywhere but a literal path inside it. The argv a shim records then
goes to the installed pytest in a second throwaway tree, with a built
environment, plugin autoloading off, no path argument outside that tree and no
option that would let the run write or import beyond it. What all of it is for
is a confused step, not an adversarial one: it keeps a step that reaches for a
real program from doing real work and leaves what the step started readable,
which is the whole question these two modules put to it.

That is a noise filter and explicitly not a security boundary. `PATH` decides a
bare command name, so an allowlisted program's own arguments, an absolute path
to one, a command substitution inside an argument, a `shell:` template,
`working-directory` and the workflow's own `env` all reach past it; the list is
kept in one place, in the module docstring of
[test_content_checks_workflow.py](test_content_checks_workflow.py). A step
written with one of those shapes can start a real program and reach the
network, so the harness installs nothing of its own and intends no network
access rather than preventing either. That is why the executing half runs where
the step's own code already runs -- on CI, where both workflows are
`pull_request`, a fork gets no secrets and the ephemeral runner already runs
pytest from the pull request -- and off CI only when someone asks for it. `CONTENT_GUARD_EXECUTE=1` runs it on this machine whatever the
platform, and `CONTENT_GUARD_EXECUTE=0` turns it off on a CI leg, which is what
to reach for when a runner is contended:

```bash
LANGFUSE_TRACING_ENABLED=false CONTENT_GUARD_EXECUTE=1 .venv/bin/python -m pytest \
  tests/test_content_checks_workflow.py tests/test_project_manifests.py -q
```

Without the variable those assertions skip, carrying the reason, and every
other case in both files still runs.

When reusing another checkout's interpreter, run from the worktree root and use
its absolute interpreter path. Confirm imports resolve to the worktree:

```bash
/absolute/path/to/environment/bin/python -c 'import src; print(src.__file__)'
```

## Add or update tests

Use `test_*.py`, pytest fixtures and temporary paths for mutable state. Check the
observable contract rather than duplicating implementation details. Run the
relevant files first and broaden to the regular suite when the change warrants it.

For a documentation refresh, follow the focused validation guidance in
[the workflow](../flows/documentation-refresh.md).

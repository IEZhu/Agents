# Shared MCP daemon operations

For manually configured Streamable HTTP and stdio upstreams, use the [MCP proxy](mcp-proxy.md). Its UI is `/ui/mcp`; CLI management uses `python -m src.daemon mcp`. Cached tools are exposed as `<alias>__<tool>` through the existing authenticated endpoint. Reconnect MCP in open chats after catalog or scope changes.

A macOS LaunchAgent, or on Windows a Task Scheduler task (see
[Windows](#windows-task-scheduler)), serves local MCP clients at
`http://127.0.0.1:8765/mcp`.
One Python process holds the embedding model (`microsoft/harrier-oss-v1-270m` by
default), the router, and shared
indexes. Desktop Chat connects through a stdio bridge: `bridge/stdio.mjs`
(Node 22+, no npm dependencies) when Node is available, otherwise
`bridge/stdio.py` (Python standard library, no extra package). MCP SDK 1.30.0 is pinned in `pyproject.toml`, `requirements.txt`,
and `uv.lock`. The port above is the default; `install --port` can change it.
Installation requires the default model's plain-file copy under
`FASTEMBED_CACHE_DIR` (default `~/.cache/fastembed`, then
`local/microsoft--harrier-oss-v1-270m/<pinned revision>/` with its `.complete`
marker); `install` does not download the model. `scripts/init_repo.sh` downloads
it, since setup installs this one model on every machine. `install --model
intfloat/multilingual-e5-large` pins a cached e5-large snapshot instead. See
[Embedding model](#embedding-model) for the switch on update. `install` reads `FASTEMBED_CACHE_DIR` from the shell
environment, not from `.env`, so export a custom cache directory before running
it; the service then always uses the path recorded at installation.

`GET /watches/wait` (bearer token; not an MCP tool) answers when one of the named
[durable timers](watches.md) no longer waits, or after at most 50 seconds. Like a
notification stream it is idle: it takes none of the slots for requests, does not count as
activity, and ends on a drain. At most 64 run at once, and a 503 is asked again.

A stdio bridge also names its own process to the daemon. It sends a random key in
`X-Agents-Lease` with the `cooperation_register` and `cooperation_apply` calls it
forwards and, once its session has made one, posts that key to
`POST /cooperation/lease` (bearer token; not an MCP tool, so a model cannot call it)
on a timer, so that the session's cooperation participants stay live while its model
can make no call. The
[cooperation runtime guide](agent-cooperation/runtime.md#priority-and-host-limitations)
states the rules and their bound. A daemon that runs no coordinator answers 404 and
the bridge stops asking until the next of those two calls, or asks again at once when
one of them was forwarded while that renewal was on its way. A renewal writes to the
cooperation journal, so the route admits it only while the daemon is ready (503 while
it starts or drains) and counts it among the requests a drain waits for. A 503, or no
answer at all, stops nothing: the bridge asks again every 30 seconds, for an hour after
the last answer it read, so a daemon that is gone for good costs one local request in 30
seconds for that hour. A renewal runs on threads of its own, apart from those the models'
calls share, so slow calls in their queue do not hold it back, and one still writing
after its request went away counts in `io_pending` until it ends. It is not refused when
the requests in flight reach their limit, which would let the participants of a busy
daemon lapse; renewals have a limit of their own instead, four at once, past which the
route answers 503 at once, so that they cannot crowd out the models' calls either. It
does not reset the service's idle time, so a session that only renews does not keep an
[automatic update](#automatic-updates-opt-in) waiting. The restart of such an update
ends no lease: the coordinator's next start leaves the participants a window of 120
seconds to reconnect, and the bridge's next renewal inside it is enough. The bridge has
gone on asking while the daemon was away, so that holds also when the restart takes
several minutes, as a switch of the [embedding model](#embedding-model) can.

The daemon supports persona protocol 2 only. Transport migration does not
rewrite client instructions. Follow [the routing protocol](routing_flow.md) when
keeping, switching, restoring, or refreshing a role. Persona tools never sample the final
answer. Optional local inference executes separate completions as described below.
HTTP does not expose `clear_session_cache`; administrative cache clearing
uses the controller command below.

## Persistent shared artifacts

The six `artifact_*` tools persist exact UTF-8 task inputs under the private
service-state `artifacts/` directory, independently of Redis or a live model.
Publish content or a safe workspace-relative file capture, create a task
manifest, then retain its exact ID and SHA256 for reads and verification. The
authenticated workspace root bounds capture; memory's canonical worktree
normalization and local-inference source aliases do not broaden it. Stdio
requires a resolved client root, and HTTP uses the registered workspace header.

Pass the complete manifest to `get_subagent_context.artifact_manifest` for
contract-bound native-worker read instructions, or to
`local_context_create.artifact_manifest` for exact broker hydration before byte
and token budget checks. Local completions still have no tool loop. The parent
must independently verify artifact-backed evidence alongside structural worker
result validation. Expiry/release ends access without deleting persistent data;
there is no garbage collection in this format, so release does not reclaim
quotas. The [artifact operations guide](shared-artifacts.md) documents all six
tools, persistence limits, required-input failures and both execution paths.

## Local inference

Local text generation is disabled by default and separate from the embedding
executor. Install `.[local-inference]` in the service environment only when
enabling it; `.[local-inference-redis]` additionally supplies the optional
redis-py 7.0 client. These extras are not needed to import the server or call
disabled tools. No tool downloads models or deploys configuration.

Set `AGENTS_LOCAL_INFERENCE_CONFIG` to an absolute owner JSON path in the daemon's
environment. Start from the [configuration example](shared-kv-mcp/owner-config.example.json),
select an existing GGUF and executable, and register source roots against the
authorized workspace root. Version 1 targets llama.cpp build 11429, commit
`d81235049384534c167caea52b85a694f6103d14`; other builds fail closed. The service
owns one child with a fresh private Unix socket, API key and spool; native HTTP
never falls back to TCP or attaches to another engine. The schema-1 `port` field
is accepted but unused. Only the owned child can be terminated. Effective context capacity is
reported after startup, including the pinned engine's one-token headroom.

For a normal installed service, put `AGENTS_LOCAL_INFERENCE_CONFIG` in the
canonical installation's `.env`; the daemon loads that file at startup without
overriding an existing process environment value. Restart with the controller
after changing the path or JSON content. The broker retains its first loaded
configuration, including a configuration error, for its lifetime. To disable it,
remove the setting or set `enabled: false` in the owner JSON, then restart.
Enabled native inference is POSIX-only; Windows supports the disabled API and
refuses native startup.

Call `local_inference_status` through the HTTP connection to inspect the optional
configuration. Ordinary daemon `status` and `/health` do not read that JSON or
start the native engine: the embedding runtime can be ready while optional
inference is disabled, invalid or `not_started`. The explicit tool reads the
configuration but also starts no engine or capability probe. Before a native
startup, its effective token capacity is unknown and its cache capabilities stay
`unknown`; an enabled configuration alone does not establish live acceptance.

Use `local_context_create`, retain its separate owner/access tokens privately,
and grant bounded child capabilities with `local_context_grant`. Submit a UUID
request with `local_generate`; it returns a job immediately. Poll with
`local_generation_result` (at most 20 seconds per poll), then release the context.
The submitting grant can inspect its jobs; the owner token can inspect all of
the context's jobs. Actor labels do not authorize access. Repeated identical
submissions keep their job and budget reservation; conflicting arguments fail.
The [API contract](shared-kv-mcp/api-contract.md) gives exact schemas and errors.
Direct stdio returns `transport_unsupported`; the existing stdio-to-HTTP bridge
can reach this service. Workspace partitioning is for one trusted local OS owner.

One FIFO transaction includes rendering, source freshness checks, generation,
snapshot operations and fencing. Cancelling a waiter does not prove native work
stopped: the service reaps its child before admitting the next transaction.
Drain waits for local jobs and cleanup separately from embedding work. Shutdown
has a bounded local grace period. Public logs, tracing, health and validation
errors omit prompts, outputs, bearer tokens, source bytes and Redis credentials.

Resident hits come from native counters checked against exact token prefixes.
Missing owner probe evidence leaves capabilities `unknown`; observed reuse does
not silently upgrade them. `cache_mode="off"` performs no snapshot reads/writes.
Redis is disabled by default, stores chunked opaque state under signed bounded
manifests, and never grants access independently of a live broker capability.
Broker restart discards capabilities; engine-only restart can restore a verified
snapshot for the still-live context. Snapshot failures fall back before one
generation or retain an already completed answer with a cache warning.

An artifact-backed context hydrates every selected manifest entry exactly and
rechecks access/integrity before dispatch, publication and result reads. Reuse
one context with separate grants for a common prefix; persistent artifact bytes
do not enlarge effective model capacity or preserve ephemeral capabilities
across a broker restart. See [shared artifacts](shared-artifacts.md#optional-local-completion).

Run the explicit owner diagnostic and benchmark only in a separate private state
directory with their own private native socket namespace. Their commands and observed acceptance
are in the [implementation report](shared-kv-mcp/implementation-report.md).
No ordinary status/import call runs a capability probe. See the
[snapshot protocol](shared-kv-mcp/redis.md) and [validation matrix](shared-kv-mcp/validation.md).

## Installation and client migration

An owner-controlled service configuration may explicitly set `runtime_root` to
the absolute source tree executing `src.daemon`, while retaining `installation`
as the canonical content/state identity. Without this field, the executing
source and installation must match. Bootstrap binds these paths before engine
imports and refuses mismatched sources or a late/conflicting binding. The
canonical installation still supplies `.env`, component catalogs, personal
flows, indexes, scheduler/user-sync identity and the installation lease; health
reports both roots. This preserves the original stdio bridge's installation
check. Both trees remain excluded from trusted runner locations.

When `runtime_root` differs from `installation`, both manual and scheduled Git
updates refuse before building or stopping the service. They retain the override
and explain that the owner must explicitly migrate the runtime and verify its
launcher first: updating the content checkout cannot replace pinned source code.

This field does not select an interpreter, copy dependencies, switch a running
service or protect a mutable source tree. A source override requires a persistent
owner-managed launcher/interpreter, verified source manifest, compatible existing
dependencies, explicit updater handling and configuration rollback. Retain its
worktree while it serves; never repoint a running daemon at edited files. The
[resident deployment report](shared-kv-mcp/resident-deployment-report.md) records
the local rollout and its exact checks separately from normal installation.

Run commands from the installation root with its Python interpreter. For the
first migration:

1. While the current clients are still running, capture the process baseline
   (macOS alone: on Windows look at the Python processes in Task Manager), back
   up client configurations and run `audit`.
2. Stop this installation's stdio servers by disabling Agents-Core in open
   clients or ending those sessions; the client applications can stay open.
   `install` fails while any stdio server of this installation holds the
   installation lease.
3. Run `install`, `start` and `migrate`.
4. Reconnect MCP in open clients and repeat the baseline (see below).

Migration changes client configurations only. Keep each project's `history.md`:
the service reads and appends to the same file.

```bash
.venv/bin/python scripts/daemon_baseline.py --installation "$PWD" --output /tmp/agents-before.json
.venv/bin/python -m src.daemon audit
.venv/bin/python -m src.daemon install
.venv/bin/python -m src.daemon start
.venv/bin/python -m src.daemon migrate --clients codex,claude,cursor
.venv/bin/python -m src.daemon migrate --workspace /absolute/project --clients codex,claude,cursor
.venv/bin/python -m src.daemon migrate --clients desktop
.venv/bin/python -m src.daemon status
```

Installation records absolute Python, Node, `git`, `ssh-keygen`, `ssh-keyscan` and
(macOS) `lsof` paths, the installing shell's PATH, and the local model snapshot
([tools and PATH](#tools-and-path)). It checks port availability before changing configurations and
does not terminate another process occupying the port. Use `install --port NUMBER`
to select another port. `install --python PATH` and `install --node PATH` override
the recorded interpreters (by default, the Python running `install` and the first
`node` on PATH). Node is optional: an absent or unavailable recorded Node selects
`bridge/stdio.py` with the recorded absolute Python interpreter, including for
Desktop and tracked configurations. The Antigravity lifecycle hook also has a
standard-library Python fallback (`bridge/antigravity_hook.py`), so its automatic
workspace binding does not require Node.

Registering the same realpath again returns its existing UUID.
`migrate --clients claude`, `migrate --clients codex` and `migrate --clients antigravity`
write the user-scope entry as a stdio bridge (Node or Python, `workspace: "auto"` in its private
`bridges/claude-code-auto.json`, `bridges/codex-auto.json` or `bridges/antigravity-auto.json`). Claude Code starts
one bridge per session in the session's directory and names it in
`CLAUDE_PROJECT_DIR`. The Codex CLI starts a stdio server without `cwd` in the
session's working directory, so the Codex entry carries no `cwd`. Like a stdio
server's cwd, a bridge's launch directory resolves to the nearest `.git`,
`CLAUDE.md` or `AGENTS.md` at or above it, or to the safe existing session folder itself.
An empty folder needs no per-project migration. Automatic cwd inference rejects
installation and runtime trees, application bundles and editor extensions, so a
client launched inside its extension runtime must supply a usable MCP root or
trusted project signal. Antigravity starts MCP servers from `/` without project
environment variables or MCP roots; user-scope migration also provisions an
Antigravity plugin (`~/.gemini/config/plugins/agents-core`) with a
`PreToolUse` lifecycle hook (`bridge/antigravity_hook.mjs` or the Python fallback)
and registers it as `plugins.agents-core.enabled: true` in `~/.gemini/config/config.json`. Other
plugins, user settings and custom fields are preserved. The registry is backed
up and restored with the manifest, hooks and `rules/AGENTS.md`. The rules file
contains the canonical managed persona protocol and is loaded by Antigravity
before the first response. It requires initial activation before answering,
completion of `ROUTE_REQUIRED` with `get_agent_context`, the exact bundle footer,
and `log_interaction` before final output; `keep` requires a retained bundle.
User text outside the managed rules section is preserved. Invalid routing
markers, JSON or non-object registry entries stop migration before writes.
Rerun `migrate --clients antigravity`, restart Antigravity and start a new chat
to pick up the startup rules. A fresh ordinary query without protocol reminders
is the behavioral check; installer tests establish which instructions are delivered.
The hook signs the active
workspace path (`workspacePaths[0]`) with an HMAC-SHA256 signature using the daemon bearer
token (`workspace_signature`). The hook returns `decision: "ask"`, preserving
Antigravity's approval policy, including the user's **Always Allow** choice.
Unless a non-empty `AGENTS_CLIENT_REPO_ROOT` overrides the auto session,
the bridge verifies the signature and registers that project through
`POST /workspaces` with `origin: "hook"`. This origin accepts a safe existing
folder without a `.git`, `CLAUDE.md` or `AGENTS.md` marker, but refuses unsafe
system, program, filesystem-root and home directories. The HMAC authenticates the
local hook's path; an unsigned model claim cannot establish that trust. After
successful verification and registration, an auto bridge binds the session to that workspace and sends its
`X-Agents-Workspace` on later requests. A subsequent authenticated workspace
switch updates the binding, including for calls without a `workspace` argument.
A non-empty `AGENTS_CLIENT_REPO_ROOT` remains authoritative for an auto bridge:
it selects the session workspace before signature verification, and signed calls
do not register or change that binding.
New projects, clones and worktrees get memory on their first call without a
migration. A tool call's `workspace` argument (see
[Repository Memory](memory.md)) is registered the same way,
either verified via HMAC `workspace_signature` or inside the MCP roots the bridge's client declares;
when the daemon refuses it, a session's bridge keeps using the session's project. A session that started
while the daemon was unreachable registers on its next request. An existing
installation gets the bridge without a command: the service brings the registrations
it wrote up to date at every start (see [Registrations kept current](#registrations-kept-current)).
Node is optional for these bridges; Python provides the same workspace binding
when Node is unavailable, including the Antigravity lifecycle hook. A client
launched from `/` without roots or a trusted hook needs an explicit project binding.
Cursor's user entry is the same session bridge. For every client, a sole current
MCP root also selects the workspace automatically; several roots require an
explicit `workspace` inside one of them. Native-client launch and roots behavior
must be checked in that client. `migrate --workspace /absolute/worktree` remains
available for clients without a usable signal and for intentional fixed project
registrations. It also pins a Claude Code or Codex project to one registration.
Do not copy an MCP configuration containing another project's UUID.

Codex reads project `.codex/config.toml` in a trusted project; Claude Code uses
local scope in its selected user configuration; Cursor uses project
`.cursor/mcp.json`. An existing Claude project `.mcp.json` is also updated.
Codex merges a server's fields across `~/.codex/config.toml` and a project's
`.codex/config.toml`, so all layers of a client take the same transport: a stdio
user layer merged with an HTTP project layer is an entry Codex refuses (`url is not
supported for stdio`), and the threads of that project stop resuming. A managed
Codex or Cursor project layer therefore uses the bridge with the project's fixed
identity, using Node or Python as available. Claude Code takes an entry whole from
one scope, so its local and project pins stay HTTP. `migrate --clients codex` (or
`cursor`) moves that client's project layers to the user layer's new transport in
the same transaction, and refuses, changing nothing, when one of them has to stay
as it is; `migrate --workspace` gives a project layer the transport of the user
layer it is merged with. Tracked configurations hold no token: the bridge, or for a
tracked Codex project under an HTTP user layer, an `http_headers_helper` that reads
a private configuration outside the repository.
Secrets are neither printed nor written to tracked configurations. Untracked files
containing a token are added to the local Git exclude file.

Each managed entry also names its app in an `X-Agents-Client` header
(`claude-code`, `claude-desktop`, `codex` or `cursor`), so the settings page
counts requests per app (see [Overview and statistics](#overview-and-statistics)). The private bridge
configuration is one file per app and workspace. A configuration written
before this header counts as `unknown` until `migrate` runs again.

The Desktop bridge is named `Agents-Core-Desktop`. Desktop migration also adds
denials for its namespace in Claude Code while retaining other policies. Verify
the Code tab separately: importing Desktop servers can create a lightweight
bridge, while tools are provided through the native `Agents-Core` entry.

Reconnect MCP in open clients after writing configurations. An existing stdio
process does not automatically become an HTTP client. `audit` reports scopes,
names, transports, and header names without values. Inspect user, local, project,
and plugin scopes, then repeat the baseline: the acceptance criterion is one
process holding the model.
Module-invoked `python -m src.server` processes and every
`python -m src.daemon ... serve` process are counted across the host because
their command lines do not identify an installation. Check the reported PIDs
when multiple installations or a smoke-test daemon are present.

While the service is installed, setup (`scripts/init_repo.sh`, also run by
`install.sh`) keeps Codex, Cursor, Claude Code, Claude Desktop and Antigravity on the service:
instead of writing standalone entries, it applies the same user-scope migration
with a private backup and refreshes compatible managed registrations after MCP
setup while automatic upkeep is enabled. It fails during maintenance or while another controller
command holds the lock. Do not rerun setup while the service runs (see
[Updates and recovery](#updates-and-recovery)); use `restore-clients` and
`uninstall` to return to stdio.

### Registrations kept current

With automatic upkeep enabled, at every start and so after every update, the
service brings the client registrations it wrote to the form `migrate` writes now (`src/daemon/registrations.py`).
It runs in the background; during an update's probation it waits until the
controller releases `control.lock`. It covers the user entries of Claude Code
(`~/.claude.json` and every Claude registry `client-configs.json` records), Codex
and Cursor, owned Claude Desktop entries and native-profile Antigravity entries,
and the Codex and Cursor project files of every registered or recorded
workspace. Claude Code's local and project pins stay as they are.
Antigravity's native workspace plugin is repaired even when its MCP transport
is already current. External Antigravity profiles are preserved because their
active hook location is unknown.

- It changes only entries this installation wrote: its endpoint with no headers
  other than `Authorization`, `X-Agents-Workspace` and `X-Agents-Client` and its
  token, the old `http_headers_helper`, its bridge, or its `src/server.py`. It never
  adds an entry where none exists. An entry with a `cwd`, an
  `AGENTS_CLIENT_REPO_ROOT` override, or a project pin to another registered
  workspace counts as the user's own. A project entry without transport fields
  (only `enabled` or tool approvals, say) is left as it is: Codex merges the user
  layer's transport into it.
- A client's layers change together in one backup, or not at all. A layer the
  installation did not write, an unreadable file, a symbolic link (which migrate
  never writes through) or a Git-tracked file that would change leaves all of that
  client's files as they are, with the reason in the report; for a tracked file the
  reason names the `migrate` command that changes it on purpose. Managed HTTP
  registrations upgrade to the automatic bridge, with Node or the Python fallback,
  and compatible known project layers change in that same transaction; fixed
  project UUIDs are retained. A client that writes its file meanwhile (Claude
  Code writes `~/.claude.json` often) is prepared again. `control.lock` is held only
  while files are written.
- Open sessions keep the registration they started with: reconnect MCP there
  (`/mcp` in Claude Code) or restart the app. New sessions use the new one.

The report of the last run is in `registrations.json` in the service state and on
the overview page's AI apps card.

```bash
.venv/bin/python -m src.daemon registrations status    # the switch and the last report
.venv/bin/python -m src.daemon registrations run       # now, also while turned off
.venv/bin/python -m src.daemon registrations disable   # leave registrations as they are
.venv/bin/python -m src.daemon registrations enable
```

While the agents-core Claude Code plugin is installed and enabled in a Claude Code profile,
Claude Code's report is `skipped` for that profile's `.claude.json` (other profiles are still
kept current, and listed under `plugin` when some are skipped): the plugin starts its own server,
and `migrate` writes no user-level Claude Code entry there either. A profile forced with
`--force-claude-code-mcp` stays forced (`claude_code_forced`). `registrations status` and the web
UI then warn (`warnings`) when a profile still has another `Agents-Core` entry, and name the
command that removes it ([Claude plugin](claude-plugin.md#alongside-the-installer)).

Each upgraded client's report names its backup; `restore-clients <backup>` returns
those files to their previous content (see
[Client rollback and uninstall](#client-rollback-and-uninstall)). Turn the
automatic run off first, or the next start upgrades them again.

### Tools and PATH

The service starts `git`, `ssh-keygen`, `ssh-keyscan` and, on macOS, `lsof` by
absolute path (`src/executables.py`, #244). `install` looks each one up in its own
PATH and then in the system directories, skips empty and relative PATH entries
(the current directory), and takes the first one that the user's own processes
cannot replace over earlier ones they can:

- on macOS and Linux, the file and every directory above it belong to root and are not
  writable by group or others, both where it is found and where its symlinks lead;
- on Windows, its real path (junctions resolved) lies under the Windows directory or
  Program Files, as the registry (`HKLM`) names them. Default ACLs leave these to
  administrators. `install` records that real path. This is a heuristic: `os.access` ignores ACLs,
  so loosened ACLs or a user-writable folder such as `C:\Windows\Temp` in PATH go unnoticed.

A git older than 2.32, which user sync needs, counts only when no newer one exists;
a git the user could replace is run to learn its version only when no protected one
is recent enough. macOS's `/usr/bin/git` counts only when the git it forwards to,
under `xcode-select -p` (Command Line Tools or Xcode), exists, and is protected only
when that one is. A tool found only where the user can write, such as
`/opt/homebrew/bin` without the Command Line Tools, is still recorded, and `install`
adds a line to `warnings`. The output's `tools` shows each recorded path (`null`
when none was found). `service.json` keeps them as `git`, `ssh_keygen`,
`ssh_keyscan` and `lsof`.

The service, its updater and the controller commands start the recorded tools and
run with system directories as PATH (`/usr/bin:/bin:/usr/sbin:/sbin`; on Windows
`System32`, the Windows directory, `Wbem`, Windows PowerShell and `OpenSSH`), not
with the installing shell's, and without Git Bash's `MSYSTEM`, which would keep Git
for Windows from setting up its own PATH. Inherited `GIT_*` variables and macOS's
`DEVELOPER_DIR`, which `launchctl setenv` or the user's environment could set, are
dropped too (#279). The service's LaunchAgent carries that
PATH from its next start; an updater LaunchAgent written before #244 keeps the old
one until `auto-update enable` runs again, which changes nothing because the
updater sets its own. A recorded path that is gone, that the user could replace
(an installation from before #244 recorded `git` from its PATH alone) or that is
unusable is looked up again as `install` does. The recorded directory comes first among
the replaceable candidates; the recorded installer PATH (`path`) serves only for these
lookups, as for a tool the installation did not record. `service.log` names a tool
used instead of the recorded one, and one the user could replace.

Other processes, such as a stdio server or `python -m src.user_sync`, run the tool
their own PATH names first, as the user's shell would, except from an empty or
relative entry.

With git 2.38 or later, git on the installation's own repository does not read the
user's global git configuration (`~/.gitconfig`, `$XDG_CONFIG_HOME/git/config`; #279). That git runs in
the updater, in `update` and for the version footer, also outside the service (a
standalone installation's own auto-update). Keys there can run programs:
`core.fsmonitor` on `git status`, `core.hooksPath` on the update's merges and
worktrees, filter drivers. `url.<base>.insteadOf` can redirect the update's fetch.

Still applied:

- the system configuration: Git for Windows keeps its credential manager and TLS
  settings there, Apple's git `osxkeychain`;
- the installation's repository configuration;
- the user's `core.autocrlf` and `core.eol`, which decide how the checkout's line
  endings were written and run nothing. Without them a CRLF checkout would look
  modified and the updater would refuse to update;
- the user-level attributes and ignore files, which name no programs.

Put a setting the update needs in the system or the installation's repository
configuration, for example `git -C <installation> config http.proxy
http://proxy:8080`. This applies to `http.proxy`, `http.sslCAInfo`, `core.sshCommand`
and a credential helper for a private fork. The same goes for the `GIT_SSH_COMMAND`
or `GIT_SSL_CAINFO` variables, which this git no longer inherits.
`auto-update enable` checks that the remote answers without the global configuration
and adds a `warning` when it does not.

The installation is `safe.directory` for these commands, so a global entry for it is
not needed. This needs git 2.38 or later: older git reads that setting only from the
system and global configuration, so it keeps reading the user's global configuration
for these commands, as before #279, and drops only the inherited `GIT_*` variables.

Git on the user's own repositories (a workspace's origin, client configuration files)
keeps the user's configuration, and user sync has its own isolation
(`src/user_sync/gitcmd.py`).

User sync's SSH stays `ssh` inside `GIT_SSH_COMMAND`: git runs it through a shell
with the service's PATH, which finds `/usr/bin/ssh` on macOS, and Git for Windows
puts its own `usr/bin` first in that shell.

### Stdio servers of a service installation

A client that still starts this installation's `src/server.py` over stdio, one that
was never migrated or was added later by hand, is served by the service too, so the
installation runs one engine (#266). Such a stdio server loads no engine: it hands
its session to the bridge that migrated clients run (Node or Python), with the
configuration the service keeps for it, `bridges/stdio-auto.json`
(`X-Agents-Client: stdio`, `workspace: "auto"`). The service writes that file at
`install` and at every start, and `token rotate` rewrites it with the other bridge
configurations. On macOS the bridge replaces the server process; Windows, which has
no exec, runs it as a child on the same standard handles, in a job object that ends
it with the server.

The session's workspace comes from `AGENTS_CLIENT_REPO_ROOT` when the client's
configuration sets it, which then decides alone, as it does for a stdio server; else
from the current sole MCP root, or an explicit `workspace` inside the current
roots when several are available. Without roots it uses `CLAUDE_PROJECT_DIR` or
the safe launch directory, including an empty folder, as for a migrated client's
bridge. No first or last root is pinned across calls. The server
also retains a standalone Antigravity hook's installation-bound signing config
when forwarding; the bridge verifies that native proof separately from its HTTP
credentials. It holds no installation lease, so it does not hold up `update` or `auto-update`. While
the service is stopped its requests fail, as a migrated client's do; during
maintenance it exits at startup, as before. Without a usable bridge interpreter
or that configuration file, the stdio server serves standalone and says so on stderr.
`AGENTS_STDIO_STANDALONE=1` in the client's environment keeps it standalone, for
debugging the server itself. Through the service the session runs on the
service's configuration: other settings in the client's environment, such as
`EMBEDDING_MODEL` or `RULES_ENABLED`, do not apply. `describe_repo` is read-only
on every transport and answers `needs_summary` when a refresh is needed.
Migrating the client remains the better setup: its bridge starts directly, without
a Python process first.

### Sync at installation

`install` reports `user_sync`: `set up`, `pending` (set up but not started) or
`off`, with how to finish or set up [user library sync](#user-library-sync): the
[Sync page](#sync-page) of `flows-ui` once the service runs, or
`python -m src.user_sync setup` in a terminal. When setup asks whether to set up
sync and the service is installed, yes opens that page only when the service
answers `/health` as ready and its page has the Sync page; otherwise setup starts
the terminal wizard, without a connection error. The wizard, and setup from the
`AGENTS_USER_SYNC_*` variables ([installers](user-sync.md#installers)), keep
sync's settings in the service's state directory (`<directory>/user-sync`, the
directory `install --state` chose), where its loop finds them.

### Alternate client configurations

Migration and audit share the same client path resolver. For each user target, an
explicit `--client-config CLIENT=PATH` takes precedence over its environment
override, then its default path. With `--workspace`, Codex and Cursor use the
fixed project paths below, ignoring user configuration overrides; an explicit
`--client-config` can select a different file. Paths identify configuration files;
workspace identity is supplied separately with `--workspace`.

| Client target | Default file | Environment override |
| --- | --- | --- |
| `claude` | `~/.claude.json` | `CLAUDE_CONFIG_DIR` selects `<dir>/.claude.json` |
| `claude-deny-desktop` | `~/.claude/settings.json` | `CLAUDE_CONFIG_DIR` selects `<dir>/settings.json` |
| `codex` | `~/.codex/config.toml`, or `<workspace>/.codex/config.toml` with `--workspace` | `CODEX_HOME` selects the user configuration directory; project paths stay unchanged |
| `cursor` | `~/.cursor/mcp.json`, or `<workspace>/.cursor/mcp.json` with `--workspace` | `AGENTS_CURSOR_MCP_CONFIG` selects the user MCP file; project paths stay unchanged |
| `desktop` | macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`; setup on Linux: `$XDG_CONFIG_HOME/Claude/claude_desktop_config.json` (default `~/.config`); setup on Windows: the Microsoft Store (MSIX) app's copy in `%LOCALAPPDATA%\Packages\Claude_<publisher>\LocalCache\Roaming\Claude\claude_desktop_config.json` once it exists, otherwise `%APPDATA%\Claude\claude_desktop_config.json` (see below) | `AGENTS_CLAUDE_DESKTOP_CONFIG` selects an exact configuration file |
| `antigravity` | `~/.gemini/config/mcp_config.json` | `AGENTS_ANTIGRAVITY_MCP_CONFIG` selects an exact configuration file |
| `claude-project` | `<workspace>/.mcp.json` | No environment override; requires `--workspace` |

Export variables in the shell that runs migration or audit. The controller does
not read them from `.env` and cannot infer another process's environment from the
daemon. Setup (`install.sh`, `scripts/init_repo.sh`/`.bat`) and
`scripts/install_instructions.py` likewise read the ones they use only from their
process environment (see [env.example](../env.example)). A nonempty
`CLAUDE_CONFIG_DIR` also changes the location of the user JSON: explicitly setting
it to `~/.claude` selects `~/.claude/.claude.json`, while leaving it unset selects
`~/.claude.json`. `CODEX_HOME` is the Codex state directory, not the configuration
file itself. Use an existing directory and absolute paths for alternate profiles.

`AGENTS_CURSOR_MCP_CONFIG`, `AGENTS_CLAUDE_DESKTOP_CONFIG` and
`AGENTS_ANTIGRAVITY_MCP_CONFIG` are Agents-Core settings. They tell migration,
audit and setup which existing client file to manage; they do not reconfigure
the client application's own path selection. In particular, a Cursor
`--user-data-dir` or UI profile does not establish the location of its MCP
file. Supply the file that the client actually reads.

On Windows the Claude desktop app from the Microsoft Store is an MSIX package with
file system write virtualization. It writes under AppData into its own copy in
`%LOCALAPPDATA%\Packages\Claude_<publisher>\LocalCache\Roaming` and reads AppData
merged with it: once the copy of `claude_desktop_config.json` exists, it hides
`%APPDATA%\Claude\claude_desktop_config.json` from the app, while a process
outside the package (a terminal, the service's scheduled task) sees only the
AppData file. Setup, `migrate` and `audit` therefore use the copy when it exists,
and also when the app keeps its Claude folder there and no AppData file exists
for it to read instead (#270). With more than one `Claude_*` package holding
such a copy, nothing tells which app runs, and the AppData file stays the
default. `AGENTS_CLAUDE_DESKTOP_CONFIG` and `--client-config desktop=` still
select any file. `audit` lists the servers of an
AppData file that differs from the copy under the scope `desktop:unread`; run
inside the package, where the AppData path shows the copy itself, it lists only
the copy.

`restore-clients` puts back the file that a migration journaled. Migrations
before #270 wrote Windows configurations in text mode (CRLF line ends, the ANSI
code page) while journaling the plain bytes, so restoring their backups failed;
it now accepts that form. A backup taken before #270 and journaled as the AppData
file restores the copy when the migration ran inside the package and wrote there.

Select a Claude profile for both user and project-local registrations:

```bash
CLAUDE_CONFIG_DIR="$HOME/.claude-work" .venv/bin/python -m src.daemon migrate --clients claude
CLAUDE_CONFIG_DIR="$HOME/.claude-work" .venv/bin/python -m src.daemon migrate --clients claude --workspace /absolute/project
```

Use explicit files for other profiles or a Codex named profile that contains its
own MCP entry:

```bash
.venv/bin/python -m src.daemon migrate --clients codex,cursor \
  --client-config codex=/absolute/codex-home/work.config.toml \
  --client-config cursor=/absolute/cursor-profile/mcp.json
.venv/bin/python -m src.daemon migrate --clients desktop \
  --client-config desktop=/absolute/desktop-profile/claude_desktop_config.json \
  --client-config claude-deny-desktop=/absolute/claude-profile/settings.json
```

`migrate` accepts one explicit file per client target and rejects repeated
overrides for the same target. Migrate another profile in a separate invocation.
Select each overridden target with `--clients`; Desktop migration also selects
`claude-deny-desktop`, and Claude workspace migration selects an existing project
`.mcp.json` as `claude-project`.
Existing unrelated fields and client enablement settings are preserved. When a
workspace is supplied, the selected MCP entry receives that workspace's UUID.
Claude's user JSON keeps separate local entries for each project. Other file
formats hold a single `Agents-Core` entry: do not reuse the same file for
different projects that need separate memory.

Audit accepts repeated files for the same client and an optional workspace:

```bash
.venv/bin/python -m src.daemon audit --workspace /absolute/project \
  --client-config claude=/absolute/claude-work/.claude.json \
  --client-config claude=/absolute/claude-personal/.claude.json \
  --client-config cursor=/absolute/cursor-profile/mcp.json
```

Audit checks standard and active configuration roots, project scopes discovered
in the selected Claude registries, Codex named `*.config.toml` files, and plugin
MCP manifests under the selected client roots. It also checks explicit files and
previously migrated paths retained in private `client-configs.json`. Migration
records targets so a later audit can inspect an inactive profile after its
environment override is no longer set. Paths migrated before this registry was
introduced need an explicit path if they are outside the standard or active
roots. Restoring client configuration retains this inventory so audit can report
restored standalone entries; later migrations of other profiles do not block the
restore. Audit reads these sources without modifying them and reports malformed
files without exposing credentials.

This is a bounded configuration inventory, not a search of the entire disk or
every running process. Supply arbitrary inactive paths explicitly at least once
to migrate them. Inline command-line MCP definitions, dynamic extension
registrations, and another process's configuration environment may introduce
additional servers outside this inventory. After reconnecting clients, repeat
the process baseline to verify that only one model process remains.

The client path contracts are documented in [Claude Code environment
variables](https://code.claude.com/docs/en/env-vars), [Codex configuration and
profiles](https://learn.chatgpt.com/docs/config-file/config-advanced),
[Cursor MCP configuration](https://cursor.com/docs/mcp#configuration-locations),
and the [Claude Desktop MCP setup guide](https://modelcontextprotocol.io/docs/develop/connect-local-servers).

## Service control

```bash
.venv/bin/python -m src.daemon status
.venv/bin/python -m src.daemon stop
.venv/bin/python -m src.daemon start
.venv/bin/python -m src.daemon restart
.venv/bin/python -m src.daemon workspace list
.venv/bin/python -m src.daemon workspace register /absolute/project
.venv/bin/python -m src.daemon clear-cache
.venv/bin/python -m src.daemon token rotate
```

After editing skills or implants in the installation, `restart` drains, stops
and starts the service; its warmup rebuilds changed skill and implant indexes
with the service's pinned model before it reports ready. `clear-cache` clears only the
process-local enriched-prompt cache (the HTTP counterpart of
`clear_session_cache`), not the persistent routing cache in `router/` under the
private state directory.

Private state lives at
`~/Library/Application Support/Agents-Core/<installation-hash>`. Directory
permissions are 0700; token, configuration, and backup permissions are 0600.
Place `--state /absolute/private/dir` before the subcommand to use isolated state.
The LaunchAgent is named `local.agents-core.<state-directory-name>` (the
installation hash for the default directory), so give isolated state directories
distinct names. It uses ProcessType Interactive, RunAtLoad and KeepAlive: launchd
starts it at login and restarts it after an unsuccessful exit. `stop` and
`restore-clients` unload it for the current login session only, so it starts
again at the next login; `uninstall` removes its plist from `~/Library/LaunchAgents`.
Windows keeps the state elsewhere and runs the service differently; see
[Windows](#windows-task-scheduler).

The service writes its output to `service.log` in the private state directory
(LaunchAgent stdout and stderr are discarded), limited to six 10 MiB files. With
`AGENTS_DEBUG=1` in the installation `.env`, debug JSON files go to
`debug/<date>/` in the same directory, limited to seven days and 100 MiB. Debug
writes skip symlinked path components and create mode-0600 JSON files
exclusively. Debug pruning leaves symlinked directories and JSON entries untouched.

The three persona tools record complete requests and exact returned responses,
paired by `data.call_id`; successful responses include all instruction blocks and
the footer. See [Debug Logging](development.md#debug-logging) for the snapshot fields
and stored prompt/history content. The debug flag is read at process startup;
restart the daemon after changing it in `.env`.

Token rotation includes custom client paths recorded by successful migrations,
using the same private backup journals as standard paths. Merely auditing a file
does not make it a managed rotation target. Rotation also updates private bridge
configurations; it does not depend on the profile environment remaining active.
Rotation does not reach clients that already loaded the previous token: HTTP
clients receive 401 `unauthorized`, and running bridge processes report
`Agents-Core unavailable or response uncertain`. Reconnect MCP in every client
after `token rotate`.

`status` reports ready, starting, draining, or failed state when the service
responds; otherwise it reports `not_installed`, `starting`, or `stopped` from local
configuration and launchd. A live response includes PID, boot ID, request
counts (`inflight` for work, `streams` for open client notification streams),
`idle_seconds` since the last request finished, and pending job counts
(`io_pending` for running or queued I/O jobs, user sync, artifact work and lease
renewals included,
`inference_pending` for embedding work, and `local_inference_pending` for detached
local-generation work), and the `user_sync` summary
(see [User library sync](#user-library-sync)).
Automatic update admission checks `local_inference_pending` both before building
and again before draining, so detached generation prevents an idle update.
When an installed service does not respond, `status` also reports `supervised` (launchd
has the job loaded; on Windows, the task's repetition is on), `maintenance` and `transaction`, and reads the `user_sync`
summary with the sync engine; a `transaction` that remains while no controller
command is running requires `recover`. Without an installed service it reports
`not_installed` and none of these three, even when an interrupted update left its
files behind. `/health` requires a
bearer token and, besides the MCP SDK `version`, returns `agents_core_version`
(the Agents-Core version shown in the footer, see
[routing reference](routing_flow.md)) and `agents_core_commit`, the full Git commit
of the source tree actually executing the service. Both are cached during process
startup; changing the checkout cannot change the identity of an already running
process. A source archive with a valid canonical `VERSION` reports that version and
a null commit; without `VERSION`, its version is unknown. Git metadata in the
canonical content installation does not supply an archive's own source commit.
Readiness means the model and indexes have warmed successfully.
Admission is bounded at 32 work requests, plus up to 32 open notification streams
counted separately, with eight I/O workers and one inference worker. Capacity
exhaustion returns busy. Cancelling an HTTP waiter retains the quota for its
running job and does not replay a mutation.

### Windows (Task Scheduler)

On Windows the service is a hidden Task Scheduler task of the current user,
`agents-core-daemon-<state-directory-name>`. It runs `pythonw.exe -m src.daemon
--state DIR serve` in the installation (no console window), only while the user
is logged on (`InteractiveToken`, least privilege: no stored password and no
administrator rights), at normal priority, without an execution time limit and
on battery. Run the commands above with `.venv\Scripts\python.exe`. The task has
two triggers:

- a logon trigger, on unless `autostart` is off in `service.json`;
- a time trigger repeated every minute. Task Scheduler's restart on failure
  applies only when a task fails to start, not when its process exits, so this
  repetition restarts a service that exited or was killed, within a minute;
  `IgnoreNew` makes it a no-op while the service runs.

`install` registers the task with the repetition off, so the service starts with
`start` or at the next login. `start` turns the repetition on and runs the task.
`stop` and `restore-clients` drain the service, turn the repetition off and ask
the service to exit (`POST /admin/exit`): it shuts down as it does on launchd's
SIGTERM, flushing queued `log_interaction` telemetry. Memory is committed before
the tool acknowledges it. Task Scheduler's `/End`
terminates the process without that, so it is only the fallback for a service
that does not answer or does not exit within two minutes. As on macOS, the
service stays stopped until `start` or the next login, and a start by the logon
trigger turns the repetition on again. Registering the task
again leaves a running instance alone, so a transaction's probation rewrites the
task without restarting the verified process. `uninstall` deletes the task. When
the service does not respond, `status` reads the task's XML (`schtasks /Query
/XML`, which, unlike its status text, is not localized), and reports `unknown`
with the error when `schtasks` does not answer.

Private state lives in `%USERPROFILE%\.agents-core\<installation-hash>`, and the
service keeps user sync's settings in its `user-sync` subdirectory, as on macOS.
It is not under `%LOCALAPPDATA%`: the Claude desktop app is an MSIX package, and
every process it starts (Code sessions, their terminals, stdio servers) writes
new files under AppData into the package's private copy
(`%LOCALAPPDATA%\Packages\Claude_<id>\LocalCache`), which the task never sees.
A home directory outside AppData looks the same to both. In place of mode 0700
the directory gets a protected DACL with one entry, full control for the current
user, which the token, configurations, bridge configurations and backups created
in it inherit: `icacls` shows `DOMAIN\user:(OI)(CI)(F)` on the directory and
`DOMAIN\user:(I)(F)` on its files. `serve` refuses a token that anyone else may
read, and `private_dir` refuses a directory that another account owns (the
Administrators group may own it). The bridge cannot check mode bits on Windows
and relies on that ACL. `uninstall` keeps the state directory, and user sync
keeps finding its settings there afterwards.

`update` and `auto-update` work as on macOS, with the installation leases taken
by `LockFileEx` instead of `flock`. Such a lock belongs to the process that took
it: a child does not inherit it. The controller's git and reindex children
therefore run in a job object that ends them when the controller exits, instead
of keeping the leases after it, as they do on macOS. A standalone stdio server of
this installation holds the shared installation lease too, so `install` and
`update` refuse while one runs (one that serves through the service holds none); a
stdio server started from code before #195 holds none, so restart such servers once
after updating the checkout. `auto-update enable`
registers a second hidden task, `agents-core-daemon-<state-directory-name>-updater`,
with only the repeating trigger (see [automatic updates](#automatic-updates-opt-in)).

User sync set up without the service keeps its settings in the same
`%USERPROFILE%\.agents-core\<installation-hash>\user-sync`, so an `install` with
the default state directory finds them in place. Before #256 it kept them in
`%LOCALAPPDATA%\Agents-Core\<installation-hash>\user-sync`, or in an MSIX
package's copy of that directory. `install` first moves such a state into the
default directory, as user sync itself does (see
[Private files](user-sync.md#private-files)). It never moves the state straight
into another `--state`: an install that failed later would leave it where
nothing looks. `install` also removes the scheduled sync run. So that sync never
stops without a word, an `install --state` into another directory refuses while
the default one holds the settings: run `python -m src.user_sync schedule
disable`, move that directory into the service's state directory, then run
`install` again.

### Drain and connected clients

`stop`, `restart`, `uninstall`, `restore-clients`, `update`, `recover`, and
`token rotate` first drain the service: new requests get 503, and the command
waits up to 60 seconds for `inflight` (work), `io_pending` (running or queued I/O
jobs, including user sync's last cycle, at most 10 seconds after the last
request) and `streams` (open notification streams) all to reach zero. If any stays
above zero, including a stream that fails to close, the drain times out: the
controller resumes the service without killing active work, and the command fails
with `Drain timed out; runtime resumed without killing active work` without
applying its change. Retry after the work finishes. Two commands differ:
`uninstall` has already disabled automatic updates, and `token rotate` rolls back
by draining again and restarting the service; if that second drain also times
out, run `recover`. `log_interaction` waits for its local memory commit; Langfuse
still uses a best-effort queue outside the request drain. The stopping service
flushes that queue for up to 10 seconds before it exits. See
[memory acceptance](memory-acceptance.md) for retry and crash guarantees.

Commands that restart the service (`restart`, `update`, `recover`, or `stop`
followed by `start`) do not require closing connected clients. Each client holds
a long-lived GET notification stream; those are counted as `streams`, not as
work, and drain ends them cleanly
([#76](https://github.com/IEZhu/Agents/issues/76)). The transport is stateless,
so a client's next request reaches the restarted process without a new session.
A client keeps the tool list it read when it connected, though: a changed tool
declaration, such as the result size of `run_flow`, `get_flow` or the persona
tools, reaches it only after it lists the tools again. Reconnect MCP (`/mcp` in
Claude Code); a new session can reuse a cached tool list.
A request sent during the stop window fails and can be retried. After
`token rotate`, however, clients must reconnect MCP (see [Service control](#service-control)).

## Flow editor

```bash
.venv/bin/python -m src.daemon flows-ui          # opens the browser
.venv/bin/python -m src.daemon flows-ui --no-open
.venv/bin/python -m src.daemon flows-ui --revoke  # end every browser session
.venv/bin/python -m src.daemon flows-ui --auto off  # require the one-use code and end every session (on restores the default)
```

The daemon serves a local settings page at `/ui` with nine tabs: Flows, Agents, Rules,
Skills, Implants, History, Memory, Work map and Decisions.

`/ui` opens on an overview of the installation
([#188](https://github.com/IEZhu/Agents/issues/188)) in the place of the list and
the item, with no tab active:

- **About**: what Agents-Core does, with links to the repository of the
  installation's `origin`, its README, the documentation map and its issues.
- **Statistics**: answers today and over 7 and 30 days, a 30-day chart, the top
  agents and repositories, and how long the service has been running.
- **How it works**: a request's path from the app through Agents-Core, the
  embedding model and the agent to the answer and `history.md`, each step with
  its live values. The newest answers run along it one at a time; under
  `prefers-reduced-motion` it stays still and lists them instead. Each answer
  links to its entry on the History tab.
- **AI apps**: Claude Code, Claude Desktop, Codex and Cursor, each connected,
  configured or not set up, in words.
- **Updates** ([#381](https://github.com/IEZhu/Agents/issues/381)): the version, the
  branch the installation follows (its [update channel](install.md#update-channel))
  and where that setting comes from, the checked-out branch, whether scheduled
  updates are on and the last scheduled run, and when a change applies: at the next
  scheduled run, or with the `update` command it names. A `main` / `dev` choice with
  **Save** writes the setting; a switch to a branch that does not contain the
  installed code asks for a confirmation first.
- **Model, directories and sizes**: the embedding model and its size,
  the counts of agents, rules, skills, implants and flows, and each directory with
  its path, size and **Copy**.

**Don't show on open**, kept in the browser, opens Flows instead; without browser
storage the overview still opens. The version in the header opens the overview from
every tab either way, and `/ui#overview` opens it in a new browser tab. The page
reads `GET /ui/api/overview` when it opens and `GET /ui/api/stats` every 30
seconds while the browser tab is visible (see
[Overview and statistics](#overview-and-statistics)). Below 760 px the blocks stack.

- **Flows** edit [personal and repository
  flows](../flows/README.md#personal-and-repository-flows). A User/System switch
  shows one category at a time. *User* lists personal flows and, below them, the
  repository flows of every repository under `flows/.user/repos/`, grouped by
  the stored origin (else the last known path, else the key); no repository has to be
  selected, and an existing repository flow is opened, saved, deleted and its
  history shown by key. *System* lists the read-only built-in flows. Creating a
  repository flow, or "Edit copy for a repository", asks which registered
  workspace it belongs to. Personal and repository flows keep saved versions in
  the library's local Git repository, created during installation without
  requiring remote sync. The editor reads those Git versions and restoration
  creates a new version. A flow's text opens at once (`GET /ui/api/flow` leaves
  the versions out); the page then asks `GET /ui/api/flow/history` for the
  History list, which reports a flow that neither exists nor has versions as not
  found and keeps listing a deleted flow's versions. Each process keeps the
  library's computed versions in memory, keyed by the commits of the history
  refs, and reads only the commits a save or a sync added, also when a rewritten
  ref drops others; replace refs and grafts are ignored. The memory is bounded by
  counts, not bytes: 8 libraries and 4096 version digests, and a library's entry
  grows with its history (blob IDs, no file contents). A version list or a version
  read now reads only that flow's blobs, so a corrupt blob of an unrelated
  version no longer fails it; reading all versions at once still reports it.
  Earlier `.history` snapshots are imported automatically.
  The editor also compares a local copy with its built-in flow ("Show built-in") and detects
  conflicts with edits made from chat.
  The **Persona** panel of an open flow (built-in ones included) chooses the
  agent and, per kind, either the agent's default or an exact list of skills,
  implants and rules; see [choosing a flow's
  agent](../flows/README.md#choose-a-flows-agent-and-components). The choice is
  personal, stored in `flows/.user/personas/`, and never changes the flow's text;
  "Reset to flow default" restores the flow's frontmatter. Components switched
  off on the other tabs are marked "(off)" and still load when a flow names them.
- **Agents** lists the same agents as the Persona panel: every
  `agents/<name>/system_prompt.mdc` whose `identity.name` matches its directory,
  by display name with the role below. An open agent shows its ID, role, tone,
  trigger command, aliases when it has them, routing keywords, core, preferred and
  capable skills, preferred implants and a read-only view of its prompt body. The
  tab is read-only: agents have no switch, and their files are never changed.
- **Rules**, **Skills** and **Implants** list every `rules/rule-*.mdc`,
  `skills/*.mdc` and `implants/*.mdc` with its description, a read-only view of its
  body (skills also show the agents that declare them and their tier, implants the
  agents that prefer them) and a switch. The files are never edited, renamed or
  deleted.
- **History** ([#189](https://github.com/IEZhu/Agents/issues/189)) lists every
  registered workspace that has `history.md` or a monthly archive
  `history/YYYY-MM.md`, the most recent first, with its path and the age of its
  newest entry; a workspace whose directory is gone stays listed as unavailable.
  An open history shows *Rendered* entries newest first, each under its local time,
  agent and persona action, with the UTC time and the hash below and the fields as
  Markdown. Entries load 20 at a time as the reader scrolls; "Contents" lists every
  entry of the file by day (Today, Yesterday, then dates), and an entry there loads
  what is missing up to it. *Source* is the file as it is, read-only, and a select
  switches between `history.md` and the archives. `/ui#history/<workspace>/<entry
  id>` opens an entry. The page reads `GET /ui/api/history/repos`,
  `GET /ui/api/history?workspace=&file=&before=&limit=` (`before` counts from the
  oldest entry, so answers appended meanwhile never shift a portion; with
  `entry=<id>` and `time=` it finds the file and reaches that entry, as ids repeat),
  `GET /ui/api/history/source` and
  `GET /ui/api/history/search?q=`. Like the Sync page's reads they need the page's
  `X-Agents-UI` header, and they read only `history.md` and `history/` archive
  names of a registered workspace. The fallback journal (#292), the turns whose
  project did not resolve, is listed as "Without a project": each entry shows the
  directory its session named and offers "Move to a project", which suggests the
  registered project that holds that directory and posts
  `POST /ui/api/history/adopt {to, entries}`. Entries that other machines shared through
  library sync are not shown here. The text cannot be edited, but each entry has
  **Delete entry**: after a confirmation that names it, `POST
  /ui/api/history/delete` (`workspace`, `file`, `entry`, `time`) removes exactly
  that heading and its fields, under the lock `log_interaction` appends under, and
  refuses with 409 `entry_changed` when the entry is no longer there as shown.
  With [user library sync](user-sync.md#repository-history) the entry also leaves
  what this machine shared, though the library's git history keeps it.
- **Memory** ([#297](https://github.com/IEZhu/Agents/issues/297)) shows the AI
  clients' file-based memory and changes it.
  - *Where it looks.* Claude Code keeps one Markdown file per item in
    `<config dir>/projects/<project>/memory/`, with YAML frontmatter (`name`,
    `description`, `metadata.type`, `metadata.modified`), and the index `MEMORY.md`,
    one `- [Title](file.md) — hook` line per item, which a session loads at its
    start. `<project>` is the project's path with every character but letters and
    digits replaced by `-`. The configuration directories are the daemon's own
    (`CLAUDE_CONFIG_DIR` or `~/.claude`), `~/.claude` and every directory a `claude`
    or `claude-deny-desktop` record of `client-configs.json` names: a
    `.claude.json` lies in its directory, except `~/.claude.json`, which belongs to
    `~/.claude`, and a `settings.json` lies in its directory. Only directories that
    exist count, each once (`src/daemon/client_dirs.py`, which the planned
    Integrations tab, #298, is to share).
  - *Other places and clients.* The top-level `<config dir>/memory/`, where the
    installer puts the routing reminder, is listed as "Outside projects". Codex's
    `$CODEX_HOME/memories/` is listed when it holds files, as plain text until a
    real store has been seen. Cursor keeps no memory in files, and the list says so.
  - *The list.* One row per project, merged across configuration directories: the
    registered workspace's name and path when one matches, a chip per configuration
    directory with its item count, and the age of the newest item (its
    `metadata.modified`, or the file's time without one), the most recent first. The
    search matches names here and item text on the server.
  - *An open project.* It shows one configuration directory at a time, the most
    recently changed one first; a select switches to the others that hold its
    memory. *Rendered* shows each item under its name, with a badge for its type,
    its file, modified time and description, then the body as Markdown; a
    `[[name]]` link opens the item of the directory whose `name` that is, whatever
    characters it holds, and an unknown name stays as written. *Source* shows the files as they are. "Contents" lists the items in
    `MEMORY.md` order, then "Not in MEMORY.md" and "Broken links" (index lines that
    point to missing files); `MEMORY.md` itself comes last.
  - *Changing it.* **Edit** opens the whole file, frontmatter included, and
    `MEMORY.md` is edited the same way. **New item** asks for a file name and a type
    and starts from a frontmatter template, optionally adding its line to
    `MEMORY.md`, which is created when missing; **Add to MEMORY.md** does the same
    for an item the index does not link. **Delete** asks for a confirmation that
    names the file, moves it to `memory-trash/<UTC time>/<config dir>/<project>/` in
    the state directory, from where it can be restored by hand, and removes the
    index lines that link to it. **Copy to** and **Move to** put the item into the
    same project of another Claude Code configuration directory, creating the
    project's directory there when needed, and append the item's index line unless
    the target's index already links it. A file of the same name there is shown
    beside the item, and **Replace** overwrites it only as shown. A move is a copy
    followed by a Delete of the source and stops when the copy fails. When the
    change itself is done but `MEMORY.md` cannot be updated, or a move's source
    cannot be removed, the answer carries `index_warning`,
    `source_index_warning` or `move_warning` and the page shows it; a new item
    that cannot join the index is removed again instead.
  - *Concurrency.* Claude Code writes memory without a lock, and the page takes
    none. Every write carries the SHA-256 of the version shown, and the daemon
    refuses with 409 `file_changed` when the file differs right before its atomic
    rename (a temporary file in the same directory, keeping the file's mode); the
    page keeps the text and offers to reload. Only a session writing in that very
    instant can still win or lose. A create is installed with a hard link, so it
    never replaces a file that appeared after the check (a file system without hard
    links falls back to the checked rename), and a create that cannot add its index
    line removes the new file again. A delete renames the file aside before it
    checks the version: a file written under the name after that rename is kept.
    On POSIX, a session that opened the file before the rename and writes through
    that handle writes into the file being deleted, and those writes are lost, so
    delete an item only while no session is writing it. Files are read without
    following a symlink that replaced them after they were listed (`O_NOFOLLOW`; on
    Windows, a check right before opening). Directories are checked step by step,
    created one step at a time, and must resolve inside the configuration directory;
    a directory a session replaces with a link between that check and the next
    system call is still followed, since only directory-anchored calls, which
    Windows lacks, would close that window.
  - *Requests.* The page reads `GET /ui/api/memory/projects`,
    `GET /ui/api/memory?store=&project=`, `GET /ui/api/memory/file?store=&project=&file=`
    and `GET /ui/api/memory/search?q=`, and writes with
    `PUT /ui/api/memory/file {store, project, file, text, sha256, index?}`
    (`sha256: null` creates the file and refuses an existing one),
    `POST /ui/api/memory/delete {store, project, file, sha256}` and
    `POST /ui/api/memory/copy {store, project, file, sha256, to_store, move?, replace_sha256?}`
    (`memory_ui.py`).
  - *Limits.* The reads need the page's `X-Agents-UI` header, as History's do. A
    request names only a discovered configuration directory, an existing project
    directory under its `projects/` (or the top-level `memory/`) and a plain file
    name of at most 255 characters. In a Claude Code directory the name matches
    `[A-Za-z0-9][A-Za-z0-9._-]*\.md`, and `MEMORY.md`, in any case, since Windows and
    macOS usually ignore it, is the index: it has the file routes, never the item
    routes (copy, delete). In Codex's `memories/` any name
    matching `[A-Za-z0-9][A-Za-z0-9._-]*` is a plain file, `MEMORY.md` included,
    with no index. Symlinks and Windows junctions are refused, and the resolved
    path must stay inside the memory directory. Files over 256 KB or not valid
    UTF-8, `MEMORY.md` and a Replace's target included, are shown but the daemon
    refuses to rewrite them (`file_too_large`, `not_utf8`), since saving would lose
    their bytes; a copy keeps the source's bytes as they are. Files over 1 MB are
    listed without their text, though their frontmatter still gives their name,
    type and time.
    `CLAUDE.md`, `AGENTS.md` and other instruction files are not edited here.
- **Work map** shows the [work maps](workmap-plan.md#web-view-and-footer-link) of every
  registered workspace, read-only, in the place of the list and the item: a summary of
  the chosen map (progress by category, the critical path, and one row of slots for what
  waits for you, what needs attention, what runs now and what can start next), its graph
  top to bottom with the goal last, and the panel of the node selected in it. The stored
  result is fetched only on **Show full result** and shown as text in a dialog.
  **Present** hides the page header and the slots for a projector and keeps the graph at
  a readable zoom, saying what a larger map leaves below the fold; a reload in the same
  browser tab keeps it. Everything is drawn in the browser, so following a map costs no
  model tokens. The open map is polled every
  five seconds; the polls are not activity, so an open map never holds back an automatic
  update. The header, the map select and the browser tab name a map by its title, then its
  task id. `/ui#workmap/<task id>`, the link in a chat's footer, and
  `/ui#workmap/<workspace id>/<task id>` open the map they name and no other, also in a page
  that is open already; when there is none the page says so beside the list.
  `/ui#workmap` opens the open map that changed last among each repository's 20
  most recently written maps, and says so when another is open. The reads
  (`GET /ui/api/workmap/maps`, `/map`, `/node`, `/result`, `workmap_ui.py`) need the
  page's `X-Agents-UI` header, as History's do, and none of them writes; they fold each
  map file once per change, on two threads of their own, draw no log over 2 MiB, and
  name no path in an answer. Signing out takes the map, a shown result and every name of a
  map off the page and stops its polls. The header's **Auto**, **Light** and **Dark** switch sets the
  theme of every tab; in Present, which hides the header, a **Dark** switch in the
  summary stands in for it.

  What a UI session can read here: the maps and the stored stage results of every
  registered workspace, each result up to 2,000,000 characters and unredacted (a result
  is whatever its worker wrote), with each node's history. This is the model of the
  History and Memory tabs, by design: a UI session is the owner's, and any process of the
  daemon's OS user can open one by automatic sign-in unless `flows-ui --auto off` turned
  it off. A tool confined to one directory but allowed to reach loopback can therefore
  read the results of other repositories through this tab; the MCP tools themselves read
  only the store of the workspace a session is registered for. If that matters for such a
  tool, turn automatic sign-in off.

- **Decisions** shows the [decision queues](decisions.md#the-decisions-tab) of every
  registered workspace in the place of the list and the item: the questions sessions asked
  with `decision_update`, grouped and in priority order, each with its options, the
  recommended one marked, its links and what it blocks. The user answers, defers, comments,
  reopens, records an outcome, opens a decision for sharing or accepts a group's
  recommendations there; those actions are the page's alone and need its `Origin` and
  `X-Agents-UI` header, while the reads (`GET /ui/api/decisions/list`, `/one`,
  `decisions_ui.py`) are polls and not activity. A read-only strip at the bottom counts
  the work-map nodes that need attention, per repository.

The **Autodev** chip under the version, and `/ui#autodev`, open the autodev
schedule's settings ([#348](https://github.com/IEZhu/Agents/issues/348)) in the place
of the list and the item, as the Sync page opens: the slots, the catch-up window,
the allowed hours and the AC-power requirement; the limits; the client, model and
effort of every stage and delegated step, the effort of the later reviews and the
pre-mortem role; whether Codex can be a stage client, with the reason when it
cannot; the switch (run mode only while the last `autodev ready` the CLI recorded
passed less than 15 minutes ago and the owner's acceptance of the residual risks is
current, #350; the daemon reads no credential and nothing from GitHub for it) and the
status with the recorded result, what is missing, the next slot and the newest runs. It reads and writes `<state_dir>/schedules/autodev.json` through
the autodev configuration's own checks; see
[the runner's settings page](autodev-runner.md#settings-page).

The page fills the window: the header and the detail pane stay in place and only
the list on the left scrolls (in the narrow layout, the list above the detail
pane scrolls on its own, and the detail pane scrolls separately when its content is
taller). The header holds the version, the [sync status](#sync-page) and the
Autodev chip, the controls of the open item, the tabs and, on Flows, "New flow". A flow's controls are *Rendered / Source*, "Contents",
the history, "Show built-in" (on a local copy of a built-in flow), "Delete" and
"Save" (a built-in flow shows its "Edit copy" buttons instead of the history,
"Delete" and "Save"); a rule, skill or implant has *Rendered / Source*, "Contents" and its
switch, an agent the same without a switch, a history *Rendered / Source*,
"Contents" and its file select, and a project's memory *Rendered / Source*,
"Contents", its configuration-directory select and "New item". With nothing open the header
shows none. The controls end at the divider before the tabs and form the tab of
the open item's pane: the two share one tint and join like a folder and its tab,
and the list and the item are rounded panels. The page measures where the
controls fit: when the tab would reach past the pane's rounded corner, the controls
move left, right after the version, and keep the tint without the join; when the
first header row cannot hold them, they take a row of their own, right-aligned. The
item's title stays above the document. In the narrow layout, where the list sits
between them, the tab and the pane keep the tint but are not joined.
Every tab has a search box above its list (`/` focuses it, `Esc` clears
it). Matching is case-insensitive and every whitespace-separated term must
appear. Items whose name (ID, title, short name; an agent's ID and display name)
matches are listed first, then items that match only in their text (description
and body; flow content; an agent's role, routing keywords and prompt body), marked
"in text" (on Flows, a group heading, such as Personal or a repository, is repeated for its text-only matches; on History and Memory the entry and item text is searched on the server). While a query is active the box shows "N of M" for the visible
category, the query is kept per tab, and the open item stays open when the query
hides it. The filter runs in the page: `GET /ui/api/flows?with_content=1` adds a
`content` field to every flow, including repository flows, and
`GET /ui/api/agents?with_content=1` adds the fields the Agents tab shows and
searches; without the parameter either response is unchanged (for agents, the
`id`, `display_name` and `role` that the Persona panel uses).

Markdown is shown rendered. A flow opens in a *Rendered* view with a
*Rendered / Source* switch; editing happens in *Source*, which is the textarea
that save, unsaved-change tracking and conflict detection keep using, so
*Rendered* always shows the current unsaved text. New drafts, "Edit copy", a
loaded history version and a save conflict open in *Source*. A rule, skill,
implant or agent body opens rendered, with *Source* showing its raw text; these
bodies arrive without their frontmatter (the Agents tab lists an agent's fields).
A flow's leading frontmatter block is a collapsed "Metadata" section. When a document has
headings (levels 1-4), a table of contents appears on its left and an entry
scrolls the document to its heading. "Hide contents" hides it at once, even with the pointer
still over it; while hidden, hovering the left edge of the view shows it as an overlay, and the
header's "Contents" button
toggles it (the way on touch screens). The choice is remembered in the browser's
`localStorage` and shared by all documents; without a stored choice it starts hidden at
widths up to 760 px. The renderer is part of the page script (no library, no
external request). It creates DOM nodes with `createElement`, `createTextNode`
and `setAttribute` only, so HTML in a document stays visible text; links are
made only for `http:`/`https:` URLs and in-page `#anchors`, images show their alt
text, and heading ids carry an `md-` prefix. Syntax it does not handle degrades to
readable text.

The switches are one installation-wide state in `flows/.user/components.json`
(git-ignored, written atomically, read fresh on every bundle build; a missing or
damaged file means everything is on). A switched-off component is left out of
persona bundles: its block, `*_loaded` list, footer entry and therefore
`bundle_revision`. Switching off a rule, a core skill or a preferred implant is
never an error, except for the
[laws](../rules/README.md#laws-laiws) `human-decides` and `laiws`, which have no switch: their
page says **Always on**, a request to switch one off is refused with `component_mandatory`
(403), and their names in the file are ignored. With every other rule off, the `rules_block`
holds them alone, as with `RULES_ENABLED=0`. The `load_implants` tool also leaves out
switched-off implants. The per-query path (`_load_and_enrich` and the enrichment, which only the
evaluation harnesses use) ignores the switches on purpose, so evaluation results do not depend on local
settings. A change applies to the next bundle the server builds (a new
conversation, a switch to another agent, a restore, or a refresh whose revision
changed); conversations that keep their bundle are unaffected.

Access is separate from MCP. Nothing has to be run: when the page gets `401`,
it asks `/ui/api/session` to sign it in without a code, and the daemon agrees
only if the other end of that loopback connection is a process of the OS user
running the daemon. The check reads the operating system's connection table
([`src/daemon/peer.py`](../src/daemon/peer.py)): `/proc/net/tcp` and `tcp6` on
Linux (they record each socket's owner), `GetExtendedTcpTable` on Windows (the
owning process's user SID, and that process must be older than the socket's
bind, so a reused PID does not count), and `lsof` elsewhere, including macOS
(without root it lists only this user's processes, so another account's
connection is never found). Every error is a refusal, and so is any request
carrying `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host` or `X-Real-IP`; the
daemon starts uvicorn with `proxy_headers=False`, so the checked address is
always the socket's own peer. The trust boundary is your OS account: a process
of yours that relays connections for others, such as Docker Desktop's
`host.docker.internal` forwarding, `ssh -R` or a tunnel to port 8765, also
passes. If that matters on your machine, `flows-ui --auto off` turns automatic
sign-in off (the marker `ui_auto_sign_in_off` in the state directory) and, like
`--revoke`, replaces the key, ending every session; `--auto on` turns it back on.
An automatic sign-in still being checked when either command runs is refused,
and its cookie is signed with the key read before the check, so no automatic
session outlives either command. A refused browser, for example one run by another
account, still signs in with the one-use code: the command obtains it
(valid two minutes) with the service token and opens `/ui#code=...`. Either way
the page receives an HttpOnly, SameSite=Strict cookie limited to `/ui`. The
browser never receives the bearer token, and the cookie cannot call `/mcp` or
administration. Requests must use the loopback Host; changes, sign-in included,
also need a same-origin `Origin` and the `X-Agents-UI` header, so a cross-site
page cannot sign itself in. The page loads no external assets and runs under a
nonce-based Content Security Policy.
The cookie is signed (HMAC-SHA256) with a random
key in the private state directory (`ui_session_key`, mode 600, never logged or
served), so no session table exists and sessions survive daemon restarts and
updates. A session lasts 30 days from the last visit: every editor API response
sets a fresh cookie, so a browser that opens the page at least monthly stays
signed in. `flows-ui --revoke` replaces the key, which ends every session at once
(the daemon rereads the key on each request, so it works while the daemon runs);
browsers of the daemon's user then sign in again by themselves unless
`--auto off` is set, while a copied cookie stops working. `token rotate` does not revoke editor sessions. The sign-in
page, which names the command, appears only when automatic sign-in is refused. The
header shows `Agents-Core <version>` once. The persona footer links the version to
the bare `http://127.0.0.1:<port>/ui` address, which never carries a code. A copied valid
cookie works until revoked, like any bearer cookie; it is HttpOnly, limited to
`/ui` and useful only on the loopback port.

### Sync page

A chip under the version says how [user library sync](user-sync.md) stands, in
words: `Synced 2m ago`, `3 pending`, `Syncing…`, `Offline, retry 14:05`, `Paused`,
`Needs attention` (a setup that has not started included), `2 conflicts` or
`Sync off`. It sits under the version, in the height the version's line had, so it
takes no width from the open item's controls and the header keeps its one row at
1250 px. A click opens the Sync page in place of the list and the item; a tab, or
the chip again, returns to what was open, unsaved text included. The page reads the status
when it loads and every 30 seconds while the browser tab is visible; a status that
cannot be read shows as "Sync status unavailable", not as the last one that could.
These polls take the status the daemon keeps while it is younger than a scan
interval, counted from its read or from the last scan that confirmed it. A scan
confirms it only when nothing changed in the library or in sync's own files (the
settings, the state and this machine's key pair) since that status was read with
the library in sync, so what the command line changes (`configure`, `run`,
`github regenerate-key`, `disconnect`) shows within a scan. A status read that
started before a newer one was kept, or before an operation that changed what it
says ended, is not kept. Opening the Sync page and the page's own actions read the
status afresh, and no poll replaces such a read while it runs. Polls do not count
as activity, so an open page never holds back an automatic update; a GitHub
sign-in's polls do while the sign-in waits for its code, because an update would
end it.

While sync is off, the page is a wizard:

1. **Connect.** GitHub sign-in shows the code on the page with a link to GitHub's
   device page; the daemon asks GitHub for the code and polls it, so neither the
   device code nor the token reaches the browser. Another host takes an SSH URL.
2. **Repository** (GitHub): a library found on the account, a new private
   repository (default `agents-library`) or another private one by `OWNER/NAME`.
3. **Identity**: the commit name and email (required) and the machine label. Setup
   follows: another host's key fingerprints to confirm, this machine's public key
   to add as a deploy key (on GitHub it is added, and a missing one can be added
   again), and Check access.
4. **What syncs**: every scope group on by default; including one again first lists
   the files it would upload. "Ask before uploading" is set here too.
5. **Compare and choose**: the complete library inventory lists identical, local-only,
   remote-only and changed paths, settings, versions and retained local paths. When
   local content or saved versions meet an existing remote, choose **Merge libraries**
   or **Replace local with repository**; neither is selected automatically.
6. **Review and confirm**: the selected result lists uploads, downloads, local deletions,
   conflicts, scanner hits and repository groups. Open a path to compare its local,
   remote and resulting text. Replacement keeps discarded versions in private Git
   history and excludes them from later uploads. Where privacy cannot be checked,
   the owner confirms it. Confirmation sends the selected mode and preview hash,
   so a changed plan is shown again instead of started.

The page reads `GET /ui/api/sync/preview?connection_mode=merge|replace` for a selected
plan and `GET /ui/api/sync/comparison?path=PATH&confirm=HASH&connection_mode=MODE` for
its bounded text details. `POST /ui/api/sync/start` carries `confirm` and
`connection_mode`. These operations run through the sync queue and require the
editor session, loopback Host and same-origin UI header. Comparison details are
refused if their plan has changed; oversized or binary files have no text preview.

Once sync has started, the page has these sections:

- **Status**: state, last success and attempt, repository (`owner/name` on GitHub,
  never with credentials), branch, pending changes and next fetch; Sync now,
  Pause or Resume (which answer at once, also while another request of the page
  runs), and the fetch interval. A confirmation the engine waits for (a rewritten
  remote, a mass deletion) shows its preview with "Confirm and sync".
- **Machines**: this machine's label and the deploy keys Agents-Core added to the
  repository on GitHub (titled `Agents-Core <label>`), with Remove for the other
  machines. Deploy keys that sync did not add are listed apart, under "Other deploy
  keys", and never removed from here. This machine's key is marked in either list:
  found by its public key, or by the deploy key recorded as this machine's when sync
  added or found it (`deploy_key_id` in `user-sync.json`).
- **Conflicts**: Open (a flow opens in the editor with the kept version beside the
  current text in the split pane; another file shows both versions here), Keep
  current, Use mine (a normal save of the kept version) and Dismiss.
- **What syncs**: the groups with their switches, repositories uploaded for the
  first time with a one-click Exclude, groups waiting for approval with Approve
  (after their upload list), and "ask before uploading".
- **Access**: the GitHub account (Reconnect; Forget account, with the page where
  the authorization is revoked) or manual SSH, this machine's public key with Copy,
  Check access and Regenerate key. For a repository on GitHub, a new key needs the
  account signed in: the new key becomes a deploy key first and the old one is
  removed after it; for another host, you add the new public key yourself.
- **Identity**: commit name and email, machine label.
- **Activity**: the last 20 cycles with their time, result, the flows sent and
  received and the machines they came from; changed non-Markdown files (scripts)
  are marked separately.
- **Disconnect**: the library's files and `.git` stay; this machine's key is deleted
  here and, while the GitHub account is signed in, its deploy key (found by the key,
  or by the recorded `deploy_key_id`) is removed from the repository (otherwise the
  page says to remove it in the repository's settings).

A flow open in the editor that a cycle updates shows "Updated from laptop at 14:02"
with Reload. Unsaved text stays: saving it meets `flow_conflict`, and the message
names the sync while the split pane shows the synced text. A flow that a cycle
deleted says so, and its text stays in the editor to copy. A setup that stopped at
the host's fingerprints, and then the page was reloaded, shows the fingerprints
again. On GitHub, where nothing waits for a confirmation, such a setup (one that
stopped before GitHub's host keys were stored) offers Set up again, which stores
them and adds this machine's deploy key, as the first setup does. The page chooses
between the wizard and its steps by whether sync is set up and started, which every
answer reads afresh, never by a status that may be a scan old.

While a request of the page runs, its other controls wait: buttons ignore clicks,
text fields are read-only and switches and choices go back, so nothing typed
meanwhile is lost or sent half-changed. Pause and Resume never wait.

The page calls only the daemon, under `/ui/api/sync`, with the editor's
protections: loopback Host, the session cookie, `X-Agents-UI` and a same-origin
`Origin`. A GET here needs the header too, and an `Origin` it carries must be the
page's own, because some reads reach the network. Answers carry
`Cache-Control: no-store` and never the GitHub token, this machine's private key or
a sign-in's device code.

| Route | Body or query | Runs |
|---|---|---|
| `GET /ui/api/sync` | optional `fresh=1` | the engine's status with `loop`, `set_up`, `started`, `conflict_list` (at most 50; `conflict_total` counts them all), `repository`, `github` and `host_key_unconfirmed`, which are read with every request; the status itself, without `fresh=1`, is the one the daemon keeps (read, or confirmed by a scan, within a scan interval: see above), and with `fresh=1` a read of its own that starts with the request |
| `POST /ui/api/sync/github/device`, then `GET …/github/device?attempt=` | — | at once; a poll sooner than GitHub's interval is answered without asking GitHub, polls of one sign-in run one at a time, and a sign-in that GitHub grants after Forget account keeps nothing |
| `GET …/github/libraries`, `POST …/github/create` (`name`), `…/github/forget` | — | at once (GitHub's API only) |
| `POST /ui/api/sync/setup` | `github` (`owner/name`) or `remote`; `name`, `email`; optional `label`, `trust_host_key`, `ask_new_repositories`; or `again` (with an optional `trust_host_key`): setup with the remote and identity sync keeps, followed on a repository of the signed-in GitHub account by this machine's deploy key | queued |
| `GET …/preview` | optional `connection_mode`: `merge` or `replace` | queued |
| `GET …/comparison` | `path`, `confirm`; optional `connection_mode` | queued; hash-bound bounded local, remote, base and result text |
| `POST …/check`, `POST …/start` (`confirm`, optional `confirm_private`, `connection_mode`), `POST …/run` (optional `confirm`), `POST …/key/regenerate`, `POST …/github/add-key`, `POST …/disconnect` | | queued |
| `PUT /ui/api/sync/settings` | `fetch_minutes`, `ask_new_repositories`, `name`, `email`, `label`, `paused` | at once |
| `GET …/conflict?id=`, `POST …/conflicts/resolve` (`id`, `action`: `keep`, `mine` or `dismiss`) | | at once |
| `GET`, `PUT …/scopes` | `exclude`, `include`, `approve`, `approve_files`, `confirm` | at once; including or approving answers `confirmation_needed` with `hash` and `upload` until the same request carries that hash |
| `GET …/machines`, `POST …/machines/remove` (`id`) | | queued, because they read this machine's key, which a new key may be replacing (GitHub's API only; no status is read after them); `managed` marks the keys sync added and `this` this machine's key; this machine's key (`this_machine`) and keys sync did not add (`not_a_machine`) are refused |

Queued operations run in the sync task, one at a time with its cycles (see below).
These requests do not count in `inflight`: like `/admin/user-sync/*` they follow the
sync task's drain. Bodies are JSON objects of at most 64 KiB (413 otherwise). Answers:

- 400 with `status`, `reason` (`invalid_request`, or `identity` for a name, email
  or label that sync or git would refuse, checked before anything is stored) and
  `message` for a body or parameter that does not fit the route;
- 404 for an unknown route, and for a sign-in poll whose attempt is unknown or over
  (`reason: no_sign_in`);
- 409 with `status`, `reason` and `message` when the engine or GitHub refuses, among
  them a sign-in poll after its code expired (`reason: expired_token`, which ends
  the attempt) and one that Forget account cancelled (`reason: cancelled`);
- 503 with `error: draining` and a `message` while the service drains, and with
  `error: unavailable` when the sync task is not running, for a queued operation
  that would never start;
- 500 without a traceback for an unexpected failure.

### Overview and statistics

`GET /ui/api/stats` tells how Agents-Core is used on this machine
([#187](https://github.com/IEZhu/Agents/issues/187)); the landing page
([#188](https://github.com/IEZhu/Agents/issues/188)) shows it. It has the Sync
page's protections, `X-Agents-UI` on GET included, and answers with
`Cache-Control: no-store`. Its polls are not activity, so an open page never
holds back an automatic update. Nothing leaves the machine, and no answer holds the
text of a query or an answer.

- **Answers** come from `history.md` and the monthly archives `history/YYYY-MM.md`
  of every registered workspace: answers today and over 7 and 30 days, per day for
  the last 30 days, and per agent, repository, persona action and app over the
  30 days. An entry counts under the agent of its `Persona (…)` line, else under
  the default `Agent: <name>` action, else as `unknown`. Text parsing only, off the
  event loop: each file is kept as a compact summary (time, agent, persona action,
  app) while its inode, size and modification time stay the same, and archives
  older than the window are not read. A workspace whose directory is gone or
  unreadable is listed in `skipped`; the others still count.
- **Events** are the 50 newest answers across workspaces: the time, agent, persona
  action, repository and app.
- **Apps** are counted as they use the service, by the `X-Agents-Client` header
  (requests without it count as `unknown`): whether the app is connected now (an
  open notification stream, or a request within `connected_window_seconds`, 300),
  when it was last seen, its requests today, and the client name and version
  from its latest MCP `initialize` with the workspace it named. With stateless HTTP,
  `initialize` is the only request that carries them. Clients that start
  `src/server.py` over stdio reach the service through the bridge and count
  together as `stdio`. A standalone stdio server does not show as connected; its
  answers still count through `history.md`.

`log_interaction` from a known app also writes `client` into the entry's `**Meta:**`,
so answers count per app from then on; older entries count as `unknown`.

`GET /ui/api/overview` has the same protections and also tells nothing it does not
need: the version; links to the repository of the installation's `origin`, its
credentials stripped; the embedding model and its size in the model cache; the
counts of agents, rules, skills, implants and flows (built-in, personal and in
repositories); the directories (the installation, `data/`, the service directory,
personal flows, the model cache and the stdio servers' logs) with their sizes; and
per app whether a client configuration this machine has holds an Agents-Core entry
(read like `audit`, without any header value), and the update channel: the
configured branch and its source (`.env` or the default; the service's own
environment does not count), the checked-out branch, whether scheduled updates are
on and their interval, the last scheduled run (its strings without credentials),
the offered branches, the `update` command, when a saved change applies and the
setting's `revision`. Sizes are measured off the event loop,
without following symlinks, at most every 5 minutes; the rest is read with each request.

`GET /ui/api/updates` answers the version and that update channel; `PUT
/ui/api/updates` with `{expected_revision, branch, allow_downgrade}` saves `main` or
`dev` through `src.update_channel.set_branch`, the writer of `channel set`, in a
worker thread (it reads the remote) and under `control.lock`. Both need the session
and `X-Agents-UI` with a same-origin `Origin`. The PUT answers 400 for a branch the
page does not offer, an unsafe one or one the remote does not have, 409 `conflict`
for a stale revision, 409 `downgrade` until the page sends the owner's confirmation,
409 `busy` while another control command runs, and 502 when the remote cannot be read.

## User library sync

When [user library sync](user-sync.md) is set up and started, the daemon runs its
cycles (`src/daemon/sync_loop.py`). Its task starts with the service and does
nothing by itself until the service is ready, so it never competes with the model
warmup. Triggers:

- **A change in this process.** A save in the flow editor (flows, personas,
  component switches) or through an MCP tool (`save_flow`, `delete_flow`,
  `set_flow_persona`) schedules a cycle 10 seconds later. Later changes do not
  move it; a change during a cycle schedules one more.
- **A scan every 30 seconds** finds writes by stdio servers and manual edits. It
  compares the names, sizes and modification times below the library (`.git`
  aside) with those recorded when the library was last seen in sync; only when
  they differ does it ask the engine's status, which reads every file and applies
  the scope rules. A change that needs sending starts a cycle at once.
- **A fetch every `fetch_minutes`** (the setting in `user-sync.json`, 1 to 60,
  default 5), and one right after the service becomes ready. After a network
  failure the next cycle waits for the engine's `retry_at` (1, 2, 5, 10, then
  every 30 minutes); "Sync now" does not.
- **Sync now:** `user-sync run`, `POST /admin/user-sync/run` or the [Sync page](#sync-page).

Nothing runs by itself while sync is off, waiting for access (set up but not
started) or paused, or while `maintenance.json` or `transaction.json` shows an
update transaction; a held cycle runs when the transaction ends, and until then
the summary says `held: "update"` (a file that stays behind after an interrupted
update needs `recover`). Cycles, `run`, `setup`, `check`, `preview`, `start` and
`disconnect`, and the Sync page's operations that run git or reach the remote (a new
key included), run one at a time, so the service's own operations do not collide.
`pause` and `resume` answer at once, also while one of them runs, and so do the
page's settings, scopes and conflicts: the loop
follows the settings it read last, so a cycle or job that read them before a
pause never turns sync back on. Engine calls run in their own threads and count
in `io_pending`: automatic updates and a drain wait for them.

When the service starts, and at `install`, it removes this installation's
scheduled sync run (`python -m src.user_sync schedule`), which would only compete
with the daemon's loop for the sync lock; a removal that fails is logged in
`service.log`. `uninstall` says how to schedule runs again.

On drain (`stop`, `restart`, `update`, a logout), once the requests admitted
before the drain have ended, the task commits and pushes what is left in one last
cycle: changes heard or found that no cycle sent yet. It has 10 seconds, and
`io_pending` holds the drain until then. A cycle still running after that is
abandoned: it stops counting, the task ends, and the stopping process ends it.
The engine's sync lock and its stale-lock cleanup make that harmless; the next
start syncs what was left. This last cycle also runs during an update
transaction, which stops the service next. After `/admin/resume` the loop
continues, and every later drain gets its own last cycle, also one that starts
while the previous drain's last cycle still runs.

Use the commands below while the daemon runs. The engine's own command line
(`python -m src.user_sync`), which also lists and resolves conflicts and changes
the scope, keeps working next to it: the engine's lock lets one runner sync at a
time, and the other reports `lock_held`. The scan picks up the files it changes.

```bash
.venv/bin/python -m src.daemon user-sync status
.venv/bin/python -m src.daemon user-sync setup --remote git@github.com:me/agents-library.git \
    --name "My Name" --email me@example.com [--label laptop] [--ask-new-repositories]
.venv/bin/python -m src.daemon user-sync check
.venv/bin/python -m src.daemon user-sync preview
.venv/bin/python -m src.daemon user-sync start --confirm <hash from preview>
.venv/bin/python -m src.daemon user-sync preview --connection-mode merge
.venv/bin/python -m src.daemon user-sync comparison common/example.md --connection-mode merge --confirm <hash>
.venv/bin/python -m src.daemon user-sync start --connection-mode merge --confirm <hash from that preview>
.venv/bin/python -m src.daemon user-sync run [--confirm <hash>]   # Sync now
.venv/bin/python -m src.daemon user-sync pause | resume | disconnect
```

Each command calls the service and prints its JSON answer with `"via": "service"`.
When nothing listens on the service's port, or the service is not installed, it
runs the same engine operation in the command's own process (`"via": "direct"`)
on the service's library (`AGENTS_USER_FLOWS_DIR` from the environment or `.env`)
and its state directory, holding the installation's session lease like the
engine's command line: while an update is installed it answers `busy` and runs
nothing. A service that answers slowly (`timeout`), resets the connection
(`service_unreachable`) or answers with something other than its JSON
(`service_error`) is not bypassed, so an operation it may still finish never runs
twice. The exit code is 1 when the answer is an error or the state needs
attention, `status` included; `busy`, like `lock_held`, is not an error. `setup`
also takes `--branch`, `--trust-host-key SHA256:…` and `--confirm-private`, as in
[the engine's command line](user-sync.md#command-line).

The service's endpoints need the bearer token like every `/admin` path:

| Endpoint | Body (JSON) | Answer |
|---|---|---|
| `GET /admin/user-sync/status` | — | the engine's status and `loop`: `state`, `active`, `syncing`, `held`, `next_fetch_seconds`, `last_cycle` |
| `POST /admin/user-sync/run` | optional `confirm` | one cycle that ignores the retry delay |
| `POST /admin/user-sync/setup` | `remote`, `name`, `email`; optional `label`, `branch`, `ask_new_repositories`, `trust_host_key`, `confirm_private` | the engine's setup result, with the public key to add as a deploy key |
| `POST /admin/user-sync/check` | — | the engine's access result |
| `POST /admin/user-sync/preview` | optional `connection_mode`: `merge` or `replace` | the engine's comparison and selected preview |
| `POST /admin/user-sync/comparison` | `path`, `confirm`; optional `connection_mode` | bounded text details for the same preview |
| `POST /admin/user-sync/start` | `confirm`: the preview's hash; `connection_mode` when a choice is required | the confirmed initial connection |
| `POST /admin/user-sync/pause`, `resume`, `disconnect` | — | the engine's results |

An engine refusal answers 409 with `status`, `reason` and `message` (for example
`lock_held` from `check` while another runner holds the library); a body that is
not a JSON object, or a client that leaves while sending it, 400, a body larger
than 64 KiB 413, a wrong method 405, an unexpected failure 500 without a
traceback, and a draining service 503 for everything except `status`, `pause`
and `resume`. `/health` and the controller's `status` include `user_sync`:
`state` (`syncing` while a cycle runs), `reason`, `last_success`, `conflicts`,
`pending` and `held`, never the key, the remote, the identity or a path. When the
service does not answer, `status` reads that summary with the engine.

## Memory and errors

HTTP never selects a project from its own cwd, environment variables or client
roots. `X-Agents-Workspace` carries a UUID from the private registry. A bridge
obtains one from `POST /workspaces` (bearer token; not an MCP tool, so a model
cannot call it). `{path}` is the safe existing directory the client started the
bridge in: resolve the nearest `.git`, `CLAUDE.md` or `AGENTS.md` at or above it, else
use that directory itself. `{path, origin: "CLAUDE_PROJECT_DIR"}` uses the same
marker discovery for a directory named by the client. A git worktree normalizes
to its main checkout. Home, system, program and filesystem-root directories are
refused; automatic launch-directory inference additionally refuses installation,
runtime, application and editor-extension trees. An unavailable cwd never falls
back to the installation as a project.

`{path, roots}` is a root-verified selection. On each request a client declaring
MCP roots can supply an explicit `workspace` inside a current root; when omitted,
a sole distinct local root is selected automatically. Multiple roots require the
caller to identify its workspace. Roots are reread rather than pinning the first
or last project globally. With no usable current root, a model path alone cannot establish a verified
selection. A client that does not declare roots cannot use an unverified model
path to replace its process-derived identity. A non-empty
`AGENTS_CLIENT_REPO_ROOT` on an auto bridge and a fixed private
`X-Agents-Workspace` identity remain authoritative. Trusted signed hooks can
update an auto session's binding; unsigned claims cannot.

Standalone Antigravity setup provisions the same native workspace hook without
requiring a daemon. Its private `data/native-workspace/antigravity.json` holds a
stable installation-bound key; the MCP entry receives only the absolute config
path through `AGENTS_WORKSPACE_AUTH_CONFIG`. The standalone dispatcher verifies
the signature before schema validation and binds it only for that request,
including tools using synchronous workspace resolution. HTTP identities and
explicit project overrides remain authoritative. Setup preserves custom
transports and external profiles whose active hook location is unknown.

The registration answer is `{workspace_id, root}`, or `{error, message}` with
status 400. `workspace_required`, `workspace_unsafe` and `workspace_invalid` mean
project memory is unavailable: routing can continue, and logging must not be
retried in a loop. No per-project migration is needed for ordinary safe empty
session folders; clients without a usable cwd, roots or trusted hook still need
an explicit project binding.

A turn whose project does not resolve is not dropped: `log_interaction` appends it
to the installation's fallback journal, `unresolved/history.md` next to user
sync's state (the service's state directory, also one installed with `--state`,
which stdio servers find through `data/.shared-service.json`; XDG state on Linux),
and answers with `workspace: {root: null, source: "fallback", claimed, reason,
detail, journal}` and an `instruction` to mention it once. `claimed` is the
directory the client named. For `log_interaction` and `read_history` a bridge
sends it, percent-encoded, in `X-Agents-Claimed-Workspace` when no workspace
resolved: the call's `workspace`, else `AGENTS_CLIENT_REPO_ROOT`,
`CLAUDE_PROJECT_DIR` or its working directory. Over stdio it is the call's
`workspace` or the start directory. Only a normalized absolute path of printable
characters up to 4096 characters counts; it is recorded as `claimed_workspace`
with the entry and never written to. A history call whose named workspace the
daemon refuses goes on without it, with the refusal's code in
`X-Agents-Workspace-Refused`, so the shared Desktop bridge keeps such a turn too;
other tools still fail with the reason. A stdio client with no unique current
MCP root and no explicit workspace is asked to retry once with a path inside a
current root.
`read_history` without a project lists the fallback entries of the same claimed
directory (all of them when nothing was claimed), `query` as a text match, with the
fallback entries other machines shared merged in as for a repository.
`describe_repo`, `write_repo_summary` and `repo:` flows still refuse, with a
`remedy` that says how to register the project.

Fallback entries move into a project only when the user says so, keeping their
id, time and metadata; a project that already holds an entry keeps its copy, and
the entry leaves the fallback journal either way:

```bash
.venv/bin/python -m src.daemon history unresolved                     # by claimed directory
.venv/bin/python -m src.daemon history adopt --to /absolute/project --claimed /claimed/dir --dry-run
.venv/bin/python -m src.daemon history adopt --to /absolute/project --entry <id>
```

`adopt` registers the project as a workspace and refuses the fallback journal's own
directory. Without `--state` the commands use the journal the servers write, found
as they find it; with `--state`, that service's. With user library sync, the moved
entries leave what this machine shared under `_unresolved` and follow the project's
sharing like its new turns: in an approved project they are shared without another
review. The History tab offers the same move
(see [Overview and statistics](#overview-and-statistics)). With user library sync,
the fallback journal is shared like a repository under the key `_unresolved`
([details](user-sync.md#repository-history)). `run_flow` also requires
this header and never uses `repo_path` as a replacement for workspace identity.
`list_flows`, `get_flow`, `save_flow`, `delete_flow` and `set_flow_persona` for
built-in and personal (`user:`) flows work without it; `repo:` flows need it. See the
[flow guide](../flows/README.md) for loading workflows into the caller's repository.

On both transports, memory tools also return
`workspace_invalid: memory path escapes workspace` when the project's
`history.md`, `history/`, `CLAUDE.md` or `data/memory` resolves outside the
project, for example a `CLAUDE.md` symlinked to a shared file. Registering the
workspace again does not help: replace such links with files inside the project.
Workflows do not check these paths.

`describe_repo` never samples or writes project files. Follow its `instruction`
before persisting: the running installation and runtime source root refuse
summary writes with `status: rejected` and a `live_installation` reason, before
creating a lock or cache. Directory identity checks also reject case variants
and macOS volume aliases of the protected checkout. Existing summaries remain
readable. A worktree may
normalize to its main checkout. For a nested worktree inside the authorized
workspace, select its explicit physical `repo_path`. For an external worktree,
first set a per-project `AGENTS_CLIENT_REPO_ROOT` to its physical path and
reconnect MCP, or register that physical root over HTTP. Obtain a fresh
description for the writable target before persisting its summary.

For a writable project, after `describe_repo`, pass the original `workspace_id`, `repo_path`, and
`repo_hash` to `write_repo_summary` together with the summary. The header must
identify the original workspace; source files are hashed again under the project
lock. If the write is rejected, obtain a fresh description. After an ambiguous
network result, read the output before retrying.

Stable sidecar locks protect `history.md` and managed sections. The daemon's
derived router and history indexes live in private service state. On platforms
with process locking, stdio reuses persistent slots under `data/stdio` in the
installation, holding an exclusive slot lease for the process lifetime. Concurrent
stdio servers use separate slots, and history indexes within each slot are keyed
by workspace. A restart reuses an available slot and its compatible indexes.
Without process locking, stdio uses temporary state and file locks serialize
threads within that process only. The HistoryStore LRU holds
at most eight stores and retains active entries: those a search uses and those
whose index is being refreshed. Cache resets and rollback retain source history.

## Updates and recovery

```bash
.venv/bin/python -m src.daemon update
.venv/bin/python -m src.daemon recover
```

Updates require a clean target branch and a fast-forward. A target that changes
the Python dependencies gets an environment of its own inside the same
transaction. Clients may stay connected (see [Drain and connected
clients](#drain-and-connected-clients)). Hook scripts and instruction sections that setup
copied into client profiles stay as they were; refresh them
[after an update that changes them](install.md#after-an-update-hooks-and-instructions).

`update` and `recover` act on the service whose state directory they find: the one
`--state` or `AGENTS_SERVICE_DIR` names, else the one of the checkout whose code runs
them (`python -m src.daemon` imports `src` from the working directory). A directory
without a `service.json` that names an installation, such as a checkout that is not the
installation, ends as `{"state": "not_installed", "error": ...}` with exit code 1. The
error names the directory it looked in and the command to run from the installation, and
nothing is created there, no run lease and no lock. When the directory holds the journal of
an interrupted update (`transaction.json`, `maintenance.json`), as `uninstall` leaves it, the
error names those files too: only a service can recover them, so install the service again
and run `recover`. Nothing is cleared.

They also run only from the installation's own tree. The updater keeps its record and its
prepared build in the `data/` of the tree whose code runs it, so a checkout that is not the
installation, pointed at the installed service with `--state`, would update the installation
and leave the update in its own `data/`. That ends as `{"state": "refused", "error": ...}`
with exit code 1, before a lease is taken or anything starts, as `serve` refuses a service
configuration for another source. Run `python -m src.daemon update` in the installation's own
directory with its `.venv` interpreter, adding `--state <dir>` when the service was installed
with one.

The manual and scheduled controllers use the same dependency gate
(`src/daemon/update_dependencies.py`), as does the standalone stdio updater. A
`pyproject.toml` change may update metadata or package data and declare a new
optional extra without touching the environment; requirement ordering is ignored,
and so is a `uv.lock`-only change, since installs read `requirements.txt`.
`requirements.txt` is compared by its requirement lines: comments (a `#` at the
start of a line or after whitespace, as pip reads them), blank lines and
surrounding spaces do not count, so a comment-only edit needs nothing. A changed
requirement line, or a change to the environment contract of `pyproject.toml`,
needs a new environment, which the update builds and switches to (below). That
contract is `project.dependencies`, `project.requires-python`, every optional
extra the installed revision declares (a new extra was unavailable before and
needs nothing; a changed or removed one counts, since the controller cannot tell
which extras the owner installed) and the whole `build-system` table, including
backend and backend options. The reason names each changed field:
`requirements.txt`, `project.dependencies`, `project.requires-python`,
`project.optional-dependencies.<name>` or `build-system`.

Building that environment needs a service started through the installation's
`.venv` interpreter (the `python` that `install` recorded, `.venv/bin/python`
by default) and a `.venv` that is the directory setup created (with its
`pyvenv.cfg`) or a link into `.venvs`, not a file or a link elsewhere. It needs a
base interpreter of the Python version that made `.venv` (`pyvenv.cfg`'s
`executable`, then its `home`'s `python<major>.<minor>`, `python3` and `python`,
the first that runs that version) satisfying the target's `requires-python`.
On Windows a `.venv` directory that setup created is refused: Windows cannot
rename the directory of the running interpreter. Only a `.venv` that is already
a junction into `.venvs` is switched there, and setup does not create one yet,
so a Windows installation gets there only through a junction made by hand.
Requirement lines that are pip options (`-r`, `-e`, `--index-url` …), local
paths, continued on the next line or with a version part other than
`<operator><version>` clauses, one distribution pinned to two different
versions (`==` or `===`), changes to `bridge/package.json`
or `bridge/package-lock.json` (nothing installs npm packages), missing or
malformed manifests and dynamic dependency declarations need explicit
environment maintenance. The refusal names the manifest and field. For it, stop
the service, update the checkout, install the dependencies as below and start it
again.

The update is built while the service keeps serving. Holding the updater lock,
the controller checks out the target in a worktree under `data/.prepared/<sha>`.
It copies the live skill and implant indexes there and runs the reindex in a
separate process with the service's interpreter and model. The reindex re-embeds
only an index whose sources changed. While it re-embeds, a second model process
runs next to the service. A target that moved, or whose dependency change cannot be
delivered, is refused before anything is built. A target that changes the
dependencies first gets its environment, `.venvs/<id>` in the installation, from
the base interpreter of the service's environment: `python -m venv`, then `pip
install` of the target's `requirements.txt`, its `pyproject.toml` runtime
dependencies and the carried extras, within `AGENTS_AUTO_UPDATE_ENVIRONMENT_TIMEOUT`
(default 1800 s). An extra is carried when both revisions declare it and every one
of its distributions is installed in the active environment, also as a dependency
of another package; it installs the target's requirements. httpx comes with mcp and
anthropic, for example, so `local-inference` is carried and every automatically
built environment also gets `httpx>=0.28.1,<0.29`. Plain requirements of one
distribution from several places become one line with all their specifiers, such
as `pytest>=7.0.0,<10,>=8.0` when `evals` or `signing-tests` is carried; lines with
extras, markers or URLs stay as written. venv and pip run in the
new environment's directory without `PYTHONHOME`, `PYTHONPATH`, `PYTHONSTARTUP`,
`PYTHONUSERBASE`, `PIP_USER`, `PIP_TARGET` or `PIP_PREFIX`. A complete environment
with the same requirements is reused, and the reindex runs with its interpreter. A
failed environment build removes the partial environment, leaves the service
serving and reports `PREPARE_ENVIRONMENT_FAILED` with the reason; the next run
tries again. The reindex gets the installation's `.env`
under the controller's own settings, as the service does. The build records
the settings that shape the embeddings (`EMBEDDING_*`, `AGENTS_MODEL_*` and
`FASTEMBED_*`). If they change while it builds or at any point before
activation, which checks them once more after the stop, the build is not
activated and is made again, so the restarted service does not re-embed its
indexes during warmup. Every build passes
activation's checks before the service stops, so a build that activation would
refuse fails here. A failed build leaves the service and the live tree untouched,
and the next run retries it.

A build can take minutes: scheduled runs build at the updater LaunchAgent's
`Background` priority, or the updater task's below-normal one on Windows (see
[automatic updates](#automatic-updates-opt-in)). The controller does not hold the control lock while it builds, so `stop`, `restart`
and `auto-update disable` keep working, and `AGENTS_AUTO_UPDATE_REINDEX_TIMEOUT`
(default 3600 s) only stops a hung build. Afterwards the controller takes the
control lock again. If the service configuration changed meanwhile, it defers,
and the next run builds for the new configuration. A scheduled run then checks
again that the service is ready and idle and that no stdio server holds the
installation. If that changed, it defers and keeps the build, and the next
scheduled run uses that build without rebuilding; a manual `update` always
builds anew.

Only then does the controller enter maintenance, wait up to 60 seconds for drain,
stop the service, and acquire the exclusive installation lease and the updater
lock. A running standalone stdio server of this installation blocks the update. Activation
backs up the live indexes, fast-forwards the checkout to the built commit and
moves the built indexes into `data/`. For a dependency change it then points
`.venv` at the new environment (a symbolic link; on POSIX the first switch renames
the directory setup created to `.venvs/legacy-<UTC time>`, while on Windows only a
junction already in place is replaced by another), and the
service restarts on `.venv/bin/python`, which now resolves to it. The switch runs
in maintenance, with the service stopped and the leases held: POSIX replaces the
link atomically, while Windows removes the junction and then creates the new one.
The journal records what `.venv` pointed at before the switch: a failed switch, a
failed probation, a rollback and `recover` point it back together with the code
and indexes. A successful activation removes the environments other than the
active and the previous one.
These are file operations only, so the
service is down for its stop, the activation and its warmup. Before the build
moved ahead of the stop, the reindex ran while the service was down: on
2026-10-04 an update that added one skill kept it down for six minutes, and
Claude Code, which stops reconnecting after about 17 seconds, had to be
reconnected by hand. A failed fast-forward, move or environment switch restores the previous code
and indexes. If the tree changed after the build was checked, activation discards
the build and the service restarts on the previous code. A rollback or `recover`
also discards the build, so a partly moved build is never activated later. Git
and reindex subprocesses retain leases until they exit. While the service is
installed, this installation's stdio servers serve through it
([stdio servers](#stdio-servers-of-a-service-installation)); a standalone one does
not self-update. During maintenance or an unfinished transaction they exit at
startup with `Shared service is in maintenance; use the controller to recover`.

After the file transaction, writer leases are released and the same LaunchAgent
receives a single-use probation admission. The update succeeds only after
readiness and an exact match between `agents_core_commit` and the activated
target. A ready service running a stale source, an unknown commit or a version
without commit health triggers rollback, as does failed warmup. Rollback checks
the restored commit too. For a previous version whose health predates this field,
only recovery or an unchanged-code restart may accept readiness without a commit;
the returned health explicitly records `commit_verified: false`. A present but
wrong or null commit never receives that compatibility exception. If a restored
service fails probation during rollback, recovery or restoration after an update
fails before mutation, the controller attempts to stop it and retains the recovery
journal and maintenance barrier. If that stop also fails, the original probation
error is raised with a note about the stop failure; the service may still be
running and recovery is still required. The controller journal remains until
probation completes; use `recover` after interruption. Do not delete journals
manually. An update or a token rotation writes its journal (`transaction.json`)
before the maintenance barrier and removes it after the barrier, so an interrupted
one always leaves the journal for `recover`. Before it removes any of these files,
a transaction that succeeded (its service passed probation, when it runs) writes
`committed` into its journal, an update with the commit that probation verified
(`committed_sha`), and from then on nothing undoes it. An error or a killed
controller during that cleanup leaves the committed journal, and `recover`
finishes it instead of rolling it back: when the transaction leaves the service
running (every update, a token rotation of a running service), it restarts the
service under probation, verifying an update's commit, then removes the files and
answers `{"state": "recovered_committed", "health": ...}`, with a null `health`
when the service stays stopped. If that probation fails, the service is stopped
and the journal stays committed for the next `recover`. A
`maintenance.json` or `probation.json` left without a journal, or with an empty
one, holds nothing to finish or undo: `recover` removes those files and answers
`{"state": "recovered_without_journal", "removed": [...]}`. A symbolic link left
as `transaction.json`, `maintenance.json` or `probation.json` counts as that file
even when it points nowhere, as stdio servers and the work map count one in place
of the first two when they refuse. An earlier version
removed the journal first, so a controller that died between the two removals left
the barrier alone, and `recover` answered `no_transaction` and kept it.

A manual `update` with nothing to apply and no model switch pending leaves the
service running. When it applies a commit or switches the embedding model, it
drains and restarts a running service, and it also starts a stopped service for
probation and leaves it running; `auto-update` leaves a stopped service alone.

While the service runs, update the installation only with `update` or
`auto-update`: `install.sh`, `git pull` or `scripts/init_repo.sh` in the checkout
change code, dependencies or indexes without drain, maintenance, index backup,
probation or rollback. `update` refuses a dependency change it cannot deliver
(see above). For such a target, `stop` the service and close this installation's
stdio servers, fast-forward the checkout (`git pull --ff-only`), install the
dependencies an automatic build would (`.venv/bin/python -m pip install -r requirements.txt`,
then each `project.dependencies` entry of `pyproject.toml` that `requirements.txt`
does not list and the requirements of each extra in use), then `start` the
service; its warmup rebuilds changed skill and implant indexes.
Git credentials and SSH must work with the service's system-directory PATH and
the LaunchAgent's (on Windows, the task's) environment ([tools and PATH](#tools-and-path)).

### Automatic updates (opt-in)

```bash
.venv/bin/python -m src.daemon auto-update enable
.venv/bin/python -m src.daemon auto-update enable --interval 900 --idle-seconds 120
.venv/bin/python -m src.daemon auto-update status
.venv/bin/python -m src.daemon auto-update disable
```

`enable` installs a second LaunchAgent, `local.agents-core.<state-directory-name>.updater`,
that runs `auto-update run` every `--interval` seconds (default 900, minimum
60). On Windows it is a hidden Task Scheduler task,
`agents-core-daemon-<state-directory-name>-updater`, of the same user: a time
trigger repeated every interval, rounded up to whole minutes, with no logon
trigger, so the first run comes one interval after `enable`, as with the
LaunchAgent. It runs at Task Scheduler's background priority (7, below normal),
without an execution time limit, and `IgnoreNew` skips a run while the previous
one still updates. A run fetches `AGENTS_AUTO_UPDATE_REMOTE` /
`AGENTS_AUTO_UPDATE_BRANCH` (defaults `origin` / `main`) and stops there when the installation is up to date
and no [model switch](#embedding-model) is pending.
These two are the installation's [update channel](install.md#update-channel), which
the stdio servers use as well: the controller (`update`, `auto-update run` and
`status`, `channel`) reads them, `AGENTS_AUTO_UPDATE_PREVIOUS_BRANCH` and
`AGENTS_AUTO_UPDATE_ALLOW_DOWNGRADE` from the installation's `.env` with
`dotenv_values`, without loading the rest of `.env` into its environment. A
variable exported in the controller's shell overrides the file for that command.
`AGENTS_AUTO_UPDATE_TIMEOUT`, `AGENTS_AUTO_UPDATE_REINDEX_TIMEOUT` and
`AGENTS_AUTO_UPDATE_ENVIRONMENT_TIMEOUT` still come only from the controller's own
environment: the updater LaunchAgent does not set
them, so scheduled runs use the defaults, and a manual `update` uses the values
exported in its shell.

`.venv/bin/python -m src.daemon channel show` prints the configured branch and
its source, the checked-out branch, HEAD, the remote tip and the last update
results (`last_update`: [which entry is whose](install.md#update-channel));
`channel set <branch> [--allow-downgrade]` saves another branch under
`control.lock`, and the overview's Updates section of the [flow editor](#overview-and-statistics) saves
`main` or `dev` through the same function (`PUT /ui/api/updates`, with the
session, `X-Agents-UI`, same-origin and revision checks of the other UI writes).
Saving changes no code: the next `update` or scheduled run switches a checkout
that is on the previous setting (`AGENTS_AUTO_UPDATE_PREVIOUS_BRANCH`, recorded by
`set`) to the configured branch, inside the same transaction (gates, build while
serving, probation, rollback to the previous branch, the target branch's old tip
and upstream settings, and the stores). The transaction re-reads the channel
after the build and defers, discarding the build, when it changed meanwhile. A
branch exported over `.env` never switches; `update` reports the override in `note`. A target that
lacks non-merge commits of HEAD is a downgrade and is skipped until the
confirmation that `set --allow-downgrade` or the UI records for that HEAD; a
release's merge commit is not one ([calendar releases](releases.md#procedure)).

A run skips a target without touching the service when the checked-out branch is
neither the configured branch nor the previous setting, or a switch would be needed
to a branch exported over `.env`, the target branch is checked out in another
worktree, tracked files have local changes, the target is not a fast-forward (or, for a switch, an
unconfirmed downgrade), its dependency change cannot be delivered, or a
different `runtime_root` pins the service to another source. Each skip is logged
once per target. A target that changes the dependencies is available with an
`environment` note, which the run's record keeps. Otherwise it waits until the service is ready, has no
work in flight, and has been idle for `--idle-seconds` (default 120), and then
runs the same transaction as `update`. It also waits while any stdio server of
this installation is running, since `update` would stop the service only to find
it busy: macOS lists the processes holding the installation lease with `lsof`,
and Windows, which does not say who holds a lock, finds the stdio slots
(`data/stdio/<n>/.lease`) that a running server holds. A stdio server that serves
through the service holds neither and does not defer a run. A stopped service is
left stopped. An unfinished transaction blocks further runs until `recover`.

Downtime is the stop, the activation and the warmup; the build runs before the
stop. The updater LaunchAgent runs as a `Background` process with low-priority
I/O, and its reindex inherits that throttling. A skills index that rebuilds in
about 30 seconds at normal priority took about six minutes in a scheduled run,
which is why the build must not run while the service is down. A model switch
that rebuilt both indexes there came close to the former 600 s ceiling, so
`AGENTS_AUTO_UPDATE_REINDEX_TIMEOUT` now defaults to 3600 s: a build that hits
the ceiling fails and is retried on every run, so a short ceiling on a slower
machine means an update that never lands. The last outcome
is in `auto-update.json` and the history in `auto-update.log`, both in the private
state directory. `uninstall` also removes the updater.

### Embedding model

`service.json` pins the model by `model`, `model_path` and `model_artifact`,
and records `model_generation`. A service installed before the current
generation ([src/model_migration.py](../src/model_migration.py)) moves to
`microsoft/harrier-oss-v1-270m` once, from e5-large or any other model, in an
`update` transaction:

1. While the service still serves, the controller downloads the pinned plain-file
   copy (about 1.1 GB). A failed download changes nothing; the next `update` or
   scheduled run retries it.
2. After the drain, stop and file update, it saves `service.json` and the skill and
   implant indexes in `rollback/` under the private state directory, writes the new
   model into `service.json` and rebuilds the indexes with it, holding the
   installation leases (`AGENTS_AUTO_UPDATE_REINDEX_TIMEOUT`, default 3600 s; in
   the [2026-10-03 measurements](embedding-models-eval-results.md#results) a
   harrier index build peaked at 2.8 GB). Unlike a file update, this rebuild still
   runs while the service is down. A file update that failed to build or to
   activate (`PREPARE_…`, `ACTIVATE_…` or `INVALID_…`) leaves the switch pending
   for the next update.
3. Probation starts the service on the new model. When it fails, the transaction
   restores the previous `service.json`, indexes and code and starts the service
   again; `recover` does the same after an interrupted switch.

Histories re-embed and the router cache resets on first use; a history search
answers `warming_up` with its progress until its index is ready. With automatic
updates enabled, the first scheduled run after the update that brought this code
switches the model even without a new commit, once the service is idle. Without
them, run `update` once more after the update that brought this code: the
running controller is still the previous version during that update. A model
chosen after the switch stays. To choose one, run `uninstall`, then
`install --model ...` (the model must already be cached) and `start`. `install`
writes a new token, so rerun `migrate` for every client and workspace, and run
`auto-update enable` again if you used it.

### Client rollback and uninstall

`migrate` reports its private backup directory. To roll back client migration,
run `restore-clients` before `uninstall`; `uninstall` deletes the service
configuration that restoration needs:

```bash
.venv/bin/python -m src.daemon restore-clients /absolute/private/backup
.venv/bin/python -m src.daemon uninstall
```

Both commands drain the service first (see [Drain and connected
clients](#drain-and-connected-clients)) but do not restart it. Clients connected
to the service lose Agents-Core until you reconnect MCP, which after
`restore-clients` loads the restored stdio entries.
Restoration checks the maintenance barriers and holds the controller lock across
daemon shutdown and configuration writes. It also checks that configurations
have not been edited since migration. `token rotate` and setup runs on an
installed service also write backups under `backups/` in the private state
directory without printing their paths; directory names follow creation time,
and `migration.json` names the most recent. Restore backups newest first: a
migration backup that wrote the token into client files is refused with
`Client config changed after migration` until the backup of any later
`token rotate` is restored, which also returns the previous token. Uninstall
retains backups, the registry, and history.

## Validation

Test isolation and model selection are described in
[tests/README.md](../tests/README.md#isolation-and-resource-use). Unless
`EMBEDDING_MODEL` is set in the environment or the checkout's `.env`, tests use
the engine default `microsoft/harrier-oss-v1-270m` (about 1.1 GB on first use),
which is also the service's default.

Run the suite from a checkout with `tests/conftest.py` and its development dependencies:

```bash
LANGFUSE_TRACING_ENABLED=false scripts/run_tests.sh
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest -m slow tests/test_routing.py
node --test bridge/test.mjs
.venv/bin/python scripts/daemon_smoke.py
.venv/bin/python scripts/daemon_smoke.py --soak
```

Run the slow tests, the smoke test and the soak test one at a time, never
alongside another embedding process. See [tests/README.md](../tests/README.md)
for environment setup.

Fast transport, controller, and configuration tests do not load the model. Smoke
tests require the default model's plain-file copy under `FASTEMBED_CACHE_DIR`
(default `~/.cache/fastembed`), use port `18765`, one
temporary daemon, and isolated projects. They can still rebuild derived indexes
in the installation checkout, so run them in a dedicated checkout rather than a
live installation. They cover 20 clients, memory, digest and identity checks,
absence of sampling, and graceful shutdown. The soak test adds 1,000 connections, 20
workspaces, and a five-minute idle CPU measurement. Verify Dock launch,
sleep/wake, and reconnection separately in each GUI client; CLI and HTTP tests
do not cover those application workflows.

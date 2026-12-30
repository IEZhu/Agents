# Session readiness banner

Normal setup offers readiness independently from emoji thread status, for detected clients. The readiness installer covers all five Agents-Core client families. Their native
lifecycle and display contracts differ, so it installs a matching adapter rather
than treating every client as Claude Code.

| Client | Configuration | Trigger and delivery |
|---|---|---|
| Claude Code; local Claude Desktop Code tab | Claude profile `settings.json` | `SessionStart` matching startup/clear; native `systemMessage`. A second group matching compact returns `additionalContext` that asks the model to [restore its persona](#persona-restore-after-compaction) |
| Codex CLI, desktop and local IDE sessions using that profile | Codex profile `hooks.json` | `SessionStart` matching startup/clear; native `systemMessage`; verified CLI 0.162.1 runs it at the first user turn. The same compact group as Claude Code |
| Cursor local IDE/CLI | `~/.cursor/hooks.json` | `sessionStart`; `additional_context` requests the banner in the first response |
| Google Antigravity app/CLI/IDE | `~/.gemini/config/hooks.json` | Named `SessionStart` handler list; `injectSteps` requests the banner in the first response |
| Ordinary Claude Desktop Chat | Platform-specific `claude_desktop_config.json` | Separate read-only `Agents-Readiness` MCP server requests tool use and display in the first response; no native clear hook |

"First response" delivery is model-controlled. It cannot force an idle empty chat
to display content, and a model may fail to follow the display instruction. It is
not equivalent to an immediate native UI banner. Cursor/Antigravity new-conversation
events are used where no dedicated clear source is documented. Cursor cloud agents
do not load the local user hook and currently do not support the same `sessionStart`.

The message contains the local date, time, timezone and UTC offset; session
directory; Git branch, detached commit, clean/changed state and upstream divergence
when available; user, hostname, local IPv4 address; operating system and architecture;
and the model and permission mode when the client supplies them. `Ready` means the
banner has run, not that MCP servers, authentication or remote services were checked.
Git's changed count counts porcelain records, including untracked directories,
rather than individual files inside those directories.

## Install

From the installation checkout, using Python 3.11 or newer.

macOS and Linux:

```bash
.venv/bin/python scripts/install_session_readiness.py --dry-run
.venv/bin/python scripts/install_session_readiness.py --clients all
```

Windows (PowerShell):

```powershell
.\.venv\Scripts\python.exe scripts\install_session_readiness.py --dry-run
.\.venv\Scripts\python.exe scripts\install_session_readiness.py --clients all
```

All clients are selected by default. Use `--clients claude,codex,cursor,antigravity,desktop`
or any subset to choose adapters. The installer honors `CLAUDE_CONFIG_DIR`,
`CODEX_HOME`, and the existing Claude Desktop path/override resolution in
`src/client_paths.py`. It copies the standalone standard-library runtime into
each native profile's `hooks/agents-core-session-readiness.py`. The Claude and
Codex profiles get two groups running the same command: one matches
`^(startup|clear)$`, the other `^compact$`. In the Claude profile the compact
group also runs that command with `--restore-part 2` to `--restore-part 12`
([the restored bundle](#the-restored-bundle)). Reinstalling adds the compact group
beside an existing startup/clear group and leaves that group as it is. Cursor uses a direct `sessionStart` list;
Antigravity uses a direct `SessionStart` list under `agents-core-readiness`.
The recorded interpreter path must remain installed.
On Windows, native commands use an explicit PowerShell encoded command with
UTF-16LE command encoding, UTF-8 event forwarding and exit-code propagation, so
Git Bash, cmd and PowerShell do not reinterpret literal paths. The runtime decodes
event bytes explicitly as UTF-8 and emits ASCII-safe JSON escaping for Unicode
fields, independent of Python's configured standard-stream encoding. Live Windows execution is not tested
by the macOS suite. A disabled Antigravity entry containing unrelated handlers is
rejected without enabling those handlers; rename the conflicting entry before
installing readiness.

For ordinary Claude Desktop Chat, the runtime and `session_readiness_mcp.py` are
copied under `agents-core-readiness/hooks/` next to its configuration. The
`Agents-Readiness` entry uses the installer interpreter. Use the Agents-Core
virtual environment: this helper needs the installation's existing `mcp` package.
It exposes only `get_session_readiness(workspace?)`, with read-only annotations,
plus initialization instructions to use it once per fresh conversation. Existing
native snapshots take precedence to avoid duplication in inherited Code sessions.
Repeated installation updates the owned hook without duplicating it. Existing
hooks, permissions, models and Claude's custom status line remain in place. Changed
configuration files receive an exclusively created adjacent `.backup.<unique-suffix>`
copy through the shared backup helper; existing snapshots are never overwritten.
A failed backup stops before runtime or configuration changes. When a later write fails, the
copy is deleted if the configuration still has its original content; if another program changed
the configuration meanwhile, the copy stays and the error names it.
The main Agents-Core installers offer this option, and `--yes` (including the one-command install) accepts it. Use `--skip-readiness` to skip only readiness, or `--skip-hooks` / `--skip-mcp` to skip both lifecycle options. The standalone command above still supports an explicit client selection.

Start a fresh client session after installation. In Codex, open `/hooks` and review
and trust the new hook before it can run; the installer does not manufacture a
trust decision or bypass managed-hook policy. If the desktop app has no hook review
control, use the CLI with the same `CODEX_HOME` to review the definition. Managed
configuration can prevent user hooks from running. Current installed-client
behavior must be checked separately from the script's tests. Restart Claude
Desktop and enable the new `Agents-Readiness` server/tools if the app prompts.
An existing Code-tab setup is covered by the Claude Code profile. Cursor reloads
its hook configuration; start a new conversation. In Antigravity, use a fresh
conversation and check Customizations > Hooks. Older clients that do not implement
the documented event need upgrading; installing configuration alone cannot add it.

The runtime and the Desktop helper are copies and do not follow later updates of the
checkout: run the installer again after an update that changes them. Its `--dry-run`
reports `changed: true` while a copy is out of date. A Desktop helper installed before the
fix of [#1110](https://github.com/IEZhu/Agents/issues/1110) needs this once: until then it
does not start where `PYTHONSAFEPATH=1` is set, and the chat has no `Agents-Readiness`
server.

## Output and limits

The runtime reads event JSON on stdin. Claude/Codex return `{"systemMessage":"..."}`;
these clients document it as a user-facing warning/message. Cursor returns only
`additional_context`: its `sessionStart` ignores `user_message`. Antigravity
returns `injectSteps` containing its nested system-message object. Those two
adapters ask the model to render a quoted snapshot once, with snapshot values
explicitly treated as data. Cursor background-agent sessions return `{}` without
probing or requesting a banner. This is a snapshot, not a persistent custom footer
or a live clock.
In the verified Codex CLI/app-server 0.162.1 installation, `SessionStart:clear`
runs on the first user turn in the new chat. Clearing the terminal alone therefore
does not immediately display the banner. A local protocol probe with a deliberately
unreachable loopback model provider confirmed that the installed hook completes
and returns its warning entry before any model response. Desktop rendering was
not visually verified. In Claude Code 2.1.296, the startup banner was observed in
the interactive terminal; immediate clear-event rendering was not established
by clearing an empty conversation.
Plain hook stdout in Claude/Codex would become model context instead of a visible
banner; their startup/clear output therefore carries no `additionalContext`. Only
the compact group adds model context, described below. Claude may discard a
SessionStart hook's result if another clear or conversation switch happens before
it finishes. Client rendering and placement vary.

## Persona restore after compaction

A compaction summary can drop the active Agents-Core persona's instructions or
some fields of its descriptor. The protocol already says to restore the role with
`get_agent_context(force_reload=True)`, but nothing reminded the model at that
moment: in one observed session no reload followed a compaction, the summary had
lost the descriptor's `scope`, and the next `log_interaction` was stored as
`unverified`.

On `SessionStart` with source `compact`, the runtime returns no banner and probes
nothing. It returns `hookSpecificOutput.additionalContext`, which Claude Code and
Codex add to the model's context before the next model request.

### The restored bundle

A reload costs the first answer after a compaction a tool search and a
`get_agent_context` call before any work starts, so in Claude Code the hook puts
the bundle back itself. Claude Code appends to its transcript, and the activation
from before the compaction stays in the file the event's `transcript_path` names.
The runtime replays that file's persona responses as the protocol applies them:
only results of `get_agent_context`, `route_and_load`, `refresh_persona_context`
and `run_flow`'s `persona_activation`, from an Agents-Core server under any of its
registrations (`Agents-Core`, `Agents-Core-Desktop`, a plugin's), on the main
thread rather than a worker's. A complete `SUCCESS` applies when its
`replaces_activation_id` is the active activation or null; a stale one, a
`NO_CHANGE`, an `ERROR` and a repeated record change nothing. A null replacement
counts after an activation too, because a model that re-routes, or loads a flow's
persona, without `current_persona` applies the result: in a replay of 170 local
sessions that logged an activation, a stricter rule that ignores it restored a
persona the model had already left in 13, and this rule in none. The server sends
the full instruction only to a first activation (a null `replaces_activation_id`)
or a `force_reload`; a later `SUCCESS` carries a pointer to it. Under the headless
profile even a first activation gets a pointer to the managed section of the
client's instruction file instead; Claude Code attaches that file again after a
compaction, so the section the pointer names is still in context. The bundle takes
the instruction of its own `instruction_revision` from those. When the transcript holds
only a pointer for that revision, which happens after a server update changes the
revision mid-conversation, the pointer itself asks for a reload, so the hook asks
for it too.

The hook returns that `SUCCESS` unchanged: its descriptor, exact footer, full
instruction and four blocks, then an end marker, with a header that tells the model
the bundle is applied and retained, to continue with `keep` and not to call
`get_agent_context` or `route_and_load` to recover it. Claude Code 2.1.330 keeps
one hook's `additionalContext` inline only up to 10,000 UTF-16 code units and
writes longer text to a file the model sees as a preview, while a bundle runs to
29,000 to 69,000 characters, most of the spread in the skills block. The Claude
compact group therefore runs `RESTORE_PARTS` (12) handlers: the plain command
returns part 1, and `--restore-part 2` to `--restore-part 12` return the further
parts, each at most 9,500 code units, about 114,000 in all. The client collects
every handler's context into one entry, not necessarily in the handlers' order (one
run delivered 3, 1, 4, 5, 2), so each part is labelled `part K of N` with the
activation it belongs to. A part the bundle does not need returns `{}`.

When nothing certain is found, part 1 returns the reload request below and the
other parts return nothing. That covers no transcript, no applied `SUCCESS`, a
persona result saved to a file (its bundle is unreadable, so the state is unknown
until a later `SUCCESS`), no full instruction of the bundle's revision, a bundle
larger than twelve parts, and a scan that runs past its 3-second budget. If a part
or the end marker is missing from the model's context, the header asks for the
same reload.

Measured on this machine's Claude Code transcripts, 170 of which logged an
activation: 149 restored the activation the model last passed to
`log_interaction`; 20 fell back to the reload request, each a long conversation
whose revision had changed with a server update; one restored a `force_reload`
activation newer than that session's last log, written while it was still running.
The 151 restored bundles took four to eight parts, 29,204 to 68,668 code units; the
three eight-part ones were `purchase_researcher` activations with skills blocks of
25,931 to 27,345 characters. No scan took longer
than 0.19 s, and all twelve handlers started together on the largest transcript,
57 MB, finished in 0.37 s. A headless Claude Code 2.1.325 session given five parts
from a real transcript saw all of them inline, in the order 3, 1, 4, 5, 2, found
the end marker and answered that it would keep the persona without a reload.

### The reload request

Codex, and Claude when the hook finds nothing to restore, get a request instead.
The text asks the
model, if a persona was active, to call `get_agent_context` with the agent name,
`force_reload=True` and its last complete 7-key descriptor, to use the returned
descriptor and footer from then on, and to log that turn with
`persona_action="restore"`. When the summary lost descriptor fields, the model
recovers them from the last successful activation result in the transcript by its
`activation_id`, or omits `current_persona`: the server rejects a partial
descriptor. The event's `transcript_path` is quoted as data. A session without a
persona ignores the text.

| Client | Compact handler |
|---|---|
| Claude Code; Desktop Code tab | Yes: `SessionStart` source `compact`, `hookSpecificOutput.additionalContext`; the restored bundle in up to twelve parts, else the reload request |
| Codex | Yes: Codex documents the same source and field; the reload request only: the runtime scans the rollout, but its entries (`response_item`, `event_msg`) carry no Claude Code `message`, so no activation is found, and with one handler in its compact group a bundle could only arrive as part 1 of several, whose header asks for the reload; not yet verified on an installed client |
| Cursor | No: `sessionStart` has no source, and `preCompact` can only show a user message |
| Antigravity | No: its hooks document no compaction event |
| Claude Desktop Chat | No: the MCP fallback has no lifecycle hook |

Existing installations get the compact group, and Claude its parts, when the
installer runs again.

Cursor uses `workspace_roots` and Antigravity uses `workspacePaths`/`modelName`.
When a workspace is missing, these adapters show `(workspace not bound)` instead
of accidentally reporting the directory where the global hook process starts.
The Desktop MCP helper accepts an explicit existing absolute directory or reads
local MCP roots when advertised, with a bounded wait. It never assumes that its
process directory is the chat's project. Without a root it reports the same
unbound state and omits Git. Host/IP always describe the local machine executing
the helper, which need not be a remote chat's frontend machine.

Git and route/interface probes share a 1.5-second budget and each subprocess has a
maximum 0.75-second timeout. IP discovery reads local state on macOS and Linux,
without external requests or DNS. Windows still displays the other fields, with
`IP: unavailable`. Missing route access or an offline host also displays
`IP: unavailable`. Failed Git probes omit the Git segment, without claiming a
clean working tree. No credentials, remote URLs, transcript content or public IP
services are read.

Preview the real output without clearing a conversation:

```bash
.venv/bin/python scripts/session_readiness.py --text < /dev/null
```

Use `--client cursor` or `--client antigravity` with event JSON on stdin to preview
those adapters. To remove an adapter, delete only its owned command from Claude/
Codex `SessionStart`, Cursor `sessionStart`, or Antigravity's named
`agents-core-readiness` entry. For Desktop Chat, remove only
`mcpServers.Agents-Readiness`. Remove copied files after unlinking the adapter.
Avoid restoring the entire backup after other settings have changed.

The [full uninstaller](install.md#uninstall) also inventories these adapters. It removes
unchanged generated entries whose interpreter is in the selected installation's `.venv`,
including encoded Windows commands. It keeps unrelated handlers in a mixed group and backs
up edited configurations. Copied runtimes are removed only if they still match that
installation's source and no remaining adapter in any inventoried client configuration references
them. The uninstaller rechecks every configuration before deleting a runtime, including the Desktop
helper's dependency; unreadable configurations or uncertain commands keep the copies. Modified
settings or files, adapters using another interpreter, and copies whose source has changed since installation
are reported as kept for manual removal. Use `--dry-run` to inspect this inventory first.

Official references: [Claude Code hooks](https://code.claude.com/docs/en/hooks#sessionstart),
[Codex hooks](https://learn.chatgpt.com/docs/hooks),
[Codex `/clear`](https://learn.chatgpt.com/docs/developer-commands?surface=cli),
[Cursor hooks](https://cursor.com/docs/hooks),
[Antigravity hooks](https://www.antigravity.google/docs/hooks), and
[Claude Chat versus Code/Cowork hooks](https://support.claude.com/en/articles/13837440-use-plugins-in-claude).
Cursor can also import Claude hook configurations; the imported native
`systemMessage` does not replace the Cursor-specific `additional_context` adapter.
Do not enable duplicate Cursor adapters through both user and project configuration.

## Verification

```bash
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest tests/test_session_readiness.py -q
```

The checks cover actual clean/dirty/detached Git repositories, no repository,
event directory and optional fields, JSON output, malformed input, bounded failed
probes, local IP parsing, terminal control characters, existing hooks/settings,
profile paths with spaces, backups and repeat installation. They do not establish
interactive rendering in a client. Additional checks cover all five configuration
shapes, preserving unrelated MCP servers, Cursor/Antigravity payloads and output,
background-session suppression, unbound workspaces, and a real stdio MCP handshake,
tool listing and tool calls. Compact checks cover the restore context and its key
list against the server's descriptor, the unchanged startup/clear output, adding
the compact group to an existing installation, and the uninstaller removing it.
Restore checks replay transcripts built from the server's own `PersonaResponse`:
the applied chain past a stale `SUCCESS`, `NO_CHANGE`, `ERROR`, a worker's
activation, another server's lookalike result, an incomplete descriptor and a
repeated record; flow and wrapped results; the unknown state after a result saved
to a file; parts within the limit with astral characters and a line longer than a
part, reassembling to the whole bundle; the fallback; the `--restore-part` command
line; and replacing a single-handler compact group with the parts. No test calls a
model.

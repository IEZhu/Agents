# Claude plugin

`plugins/agents-core` is the Claude plugin submitted to Anthropic's plugin directory (#362).
The owner's last recorded portal evidence (2026-11-15) showed the release version refused, not a
published listing: the directory takes a local MCP server, and a file outside its allowed types,
only from a Verified organization, and this one is not. That reading is the first of this refusal
to name the version and commit it applies to, `26.11.14.1328` at `19e7e28`, and it reports that
version's scan as passed, so policy alone stops it.
See the [submission ledger](distribution.md#submitted-destinations) for dates, evidence and follow-up links. The
Connectors Directory takes only remote `https://` MCP servers and no longer takes MCPB
extensions, so a local server like Agents-Core can be listed only inside a plugin.

## What it contains

| File | Purpose |
|---|---|
| `.claude-plugin/plugin.json` | Manifest: `name` (`agents-core`, permanent), `displayName`, `version`, `description`, `author`, `homepage`, `repository`, `license` |
| `.claude-plugin/icon.png` | Listing icon, 1024×1024 PNG (an agent ring around a core). The portal takes it once, when the plugin is first saved or submitted; replacing the file later does not change the listing |
| `.mcp.json` | The `Agents-Core` stdio server: `${CLAUDE_PLUGIN_ROOT}/scripts/start-server.sh` |
| `scripts/start-server.sh` | Starts `~/.agents-core/.venv/bin/python ~/.agents-core/src/server.py` (or under an absolute `AGENTS_HOME`), the command `scripts/init_repo.sh` registers for Claude Code, with the same NixOS `LD_LIBRARY_PATH` (`/run/current-system/sw/share/nix-ld/lib`) for its own process; exits with setup instructions when the installation is missing |
| `README.md` | Listing text: what it does, setup, uninstall, Privacy Policy |
| `LICENSE` | MIT, a copy of the repository's |

The server itself is not in the plugin: the plugin is a launcher for a separately installed
local server (`install.sh`), so **the launcher runs code outside the plugin folder**. The
pre-submission checklist says that people who install a plugin get only its folder and that
everything it runs has to be inside it; expect a policy review of this plugin, and possibly a
rejection on that ground, not only the hold below. Every tool in `src/server.py` declares a
`title` and `readOnlyHint`, plus `destructiveHint` (and `idempotentHint` where it is clear) for
tools that change something, and `openWorldHint`: true for the tools whose changes user sync can
push to the private Git remote the user set up (`save_flow`, `delete_flow`, `set_flow_persona`,
`log_interaction`), and for `subscribe_user_rule` and `refresh_user_rule`, which fetch explicitly
selected HTTPS rule sources. It is false for the rest (`TOOL_HINTS`, checked by
`tests/test_tool_annotations.py`, which the Full suite runs on every pull request).

## Alongside the installer

The plugin and the installer would both register `Agents-Core` for Claude Code, and Claude Code
would then list every tool twice and start two servers (#367). So while the plugin is installed
and enabled in a Claude Code profile, `scripts/init_repo.sh`, `python -m src.daemon migrate` and
the service's registration upkeep (`registrations run`, and the run at every start) write no
user-level `Agents-Core` entry for that profile (`~/.claude.json`, or `.claude.json` in
`CLAUDE_CONFIG_DIR`), and say why. Each profile is decided on its own: `migrate --client-config
claude=<file>` checks the profile of that file, and the upkeep checks the profile of each
`.claude.json` it keeps current (the default one and those `client-configs.json` records), so a
second profile without the plugin is still written. A project's `.mcp.json` (`migrate
--workspace`) is still written and kept current: the file is shared with collaborators, who may
not have the plugin. Everything else still runs: the managed routing section in Claude Code's
`CLAUDE.md`, the routing memory, Codex's `AGENTS.md`, and the registrations of Codex, Cursor,
Claude Desktop and Antigravity. `--skip-mcp` keeps its meaning and skips all of that too, so the
plugin's README no longer asks for it. `scripts/init_repo.bat` never skips: the plugin's
`start-server.sh` does not run on Windows, so the check there always reports no plugin.

To register Claude Code's own entry anyway, pass `--force-claude-code-mcp` to the installer,
`migrate` or `registrations run`, or set `AGENTS_FORCE_CLAUDE_CODE_MCP=1`. The flag is kept per
profile in the service's `registrations.json` (`claude_code_forced`): `migrate` and the
installer (with the shared service installed) keep it for the profile they wrote, `registrations
run --force-claude-code-mcp` for every profile it knows, and the upkeep then keeps those forced
entries current after a change of transport, port or token. Nothing clears it yet; to drop it,
remove the profile from `claude_code_forced` in that file.

`python -m src.daemon registrations status`, and the Apps card of the web UI, add a `warnings`
entry (`duplicate_claude_code_server`) for each profile where the plugin is enabled and Claude
Code also has an `Agents-Core` entry at user scope, in a project's local scope in that profile's
`.claude.json`, or in a registered workspace's `.mcp.json`. It names the fix: `claude mcp remove
Agents-Core --scope user` (`--scope local` or `--scope project` for the others), or disabling
the plugin.

The detection (`src/claude_plugin.py`) only reads Claude Code's own files, as the Claude Code
documentation describes them (checked 2026-10-13). Its rule: when unsure, write the entry; a
duplicate server is noisy, a missing one is broken.

- the profile is `~/.claude` for `~/.claude.json`, otherwise the directory that holds the
  `.claude.json`; with `CLAUDE_CONFIG_DIR` set, Claude Code keeps settings and plugins there
  ([settings](https://code.claude.com/docs/en/settings));
- the plugins root is `<profile>/plugins`, or `CLAUDE_CODE_PLUGIN_CACHE_DIR` when set in the
  environment or in the `env` block of the profile's `settings.json`
  ([plugin loading reference](https://code.claude.com/docs/en/plugins/loading#find-plugins-on-disk),
  [environment variables](https://code.claude.com/docs/en/env-vars)); when the two name
  different directories, it counts as no plugin. A `CLAUDE_CONFIG_DIR` in that `env` block that
  names another directory also counts as no plugin;
- `installed_plugins.json` in that root records each install, under the plugin's id, with its
  `scope`, `installPath` and `version`; the plugin counts when it has a `user`-scope record
  under an id `agents-core@<marketplace>`. The docs name these keys but do not print the whole
  file; the `{"version": 2, "plugins": {"<id>": [records]}}` layout read here is the one Claude
  Code writes today (not confirmed by the docs);
- `enabledPlugins` merges across user, project, local, `--settings` and managed settings, and a
  managed `false` blocks the plugin; an id nobody sets starts enabled, because the manifest leaves
  `defaultEnabled` at its default, `true`
  ([plugin loading reference](https://code.claude.com/docs/en/plugins/loading),
  [manifest reference](https://code.claude.com/docs/en/plugins/manifest-reference#defaultenabled)).
  A `false` in any layer read here counts as disabled: the profile's `settings.json`; the
  managed settings files `managed-settings.json` and `managed-settings.d/*.json` in
  `/Library/Application Support/ClaudeCode` (macOS) or `/etc/claude-code` (Linux and WSL)
  ([managed settings](https://code.claude.com/docs/en/managed-settings)); the server-managed
  cache `<profile>/remote-settings.json`
  ([server-managed settings](https://code.claude.com/docs/en/server-managed-settings)); the
  macOS configuration profile for `com.anthropic.claudecode`, read from `/Library/Managed
  Preferences/com.anthropic.claudecode.plist` and its per-user copy in `/Library/Managed
  Preferences/<user>/` (these two paths are where macOS usually keeps managed preferences, not
  confirmed by the Claude Code docs); and `.claude/settings.json` and
  `.claude/settings.local.json` of the projects known to the writer (`migrate --workspace`, and
  the registered workspaces for the upkeep and the warning). A managed source that is present
  but unreadable counts as no plugin, and so does one that sets `blockedMarketplaces`,
  `strictKnownMarketplaces`, `allowManagedMcpServersOnly`, `allowedMcpServers` or
  `deniedMcpServers`: such a policy may keep the plugin's server from loading, so the entry is
  written. `AGENTS_FORCE_CLAUDE_CODE_MCP=1` is kept per profile like the flag.

Gaps that can leave a duplicate server: `--settings` flags, server-managed settings Claude Code
has not cached yet, Windows registry policies, project- or local-scope installs of the plugin,
plugins synced from claude.ai (`agents-core@synced`, which have no install record) and
session-only `--plugin-dir` copies. One gap can leave a project without the server: a project
the writer does not know (not registered, and not the `--workspace` of `migrate`) that disables
the plugin in its own settings while the user settings leave it enabled. `python -m src.daemon
migrate --clients claude --workspace <dir>` then writes the user-level entry, as does
`--force-claude-code-mcp`.
The installer (`scripts/init_repo.sh`) knows no project, so it reads only the user and managed
layers.

## Validate

```bash
claude plugin validate ./plugins/agents-core     # from the repository root; prints "Validation passed"
claude plugin validate .                       # checks .claude-plugin/marketplace.json too
LANGFUSE_TRACING_ENABLED=false .venv/bin/python -m pytest -q tests/test_tool_annotations.py
```

`claude plugin validate` checks only that the files are well-formed. The developer portal's
**Validate** runs the directory's checks ([pre-submission
checklist](https://claude.com/docs/plugins/pre-submission-checklist)). Results for this plugin,
expected and observed:

- **Structural checks**: expected to pass. The folder has `.claude-plugin/plugin.json`, a README of
  more than 40 words, a `LICENSE`, a lowercase ASCII name, regular files only (no symlinks,
  `.DS_Store` or binaries other than the icon), and every path in its manifest and `.mcp.json` stays inside the
  plugin folder, written from `${CLAUDE_PLUGIN_ROOT}`.
- **Refused again on 2026-11-15**, the check of `26.11.14.1328` at `19e7e28`, read in the portal the
  same day: *Directory policy refused this version*, on the two findings below and nothing else. It
  is the first evidence of this refusal that names the version and the commit it applies to, and the
  first to separate the two gates: the page's activity reads *New version detected*, then *Scan
  passed, but this version doesn't meet directory policy*, then *Blocked from going live by
  directory policy*. This version's scan passed, so `LOCAL_CODE_NOT_CHECKED` is not among the
  reasons it is refused, and the check of `26.10.28.1144` keeps its own result. The page also
  states that a new version meeting the rules can go live, that new commits are picked up about
  every six hours on a scheduled check, and that no version of this plugin goes live without an
  Anthropic reviewer.
- **Blocked since 2026-11-11**, read in the portal on 2026-11-14: *Directory policy failed* with two
  findings, *Local MCP servers accepted only from Verified organizations* and *Files outside the
  allowed types accepted only from Verified organizations*. They reach `.mcp.json`, which declares
  the stdio server, and `scripts/start-server.sh`, which begins with `#!`. Both gate on the
  organization rather than on the version, so neither a bump nor another check clears them, which
  the refusal above confirms on a fresh version at a fresh commit, and the portal states that
  Anthropic chooses who is a Verified organization and that there is no way to ask to become one
  yet. The [submission ledger](distribution.md#submission-record) carries the
  evidence and the follow-up channels.
- **Blocked earlier, on 2026-10-28**, the check of `26.10.28.1144` at `5f59fdb`, read in the portal on
  2026-11-08: *Directory policy failed* with `LOCAL_CODE_NOT_CHECKED`, "the scan of this version
  didn't confirm that it read the whole plugin". The version stays unpublished and the submission
  sits at **Needs changes**. The portal's own remedy is another check: a pushed commit is checked
  when it arrives, and **Check for new commits** re-checks the newest commit even when nothing
  changed. The same check asked that a script the plugin runs be shipped inside the plugin, so the
  setup hint of `scripts/start-server.sh` names the README's Setup section instead of printing an
  installer command line; the `curl ... install.sh | bash` left in the plugin README is
  documentation, which that finding exempts. It also reported that `.claude-plugin/icon.png` was
  let through without being read as code. The findings above have since replaced this one.
- **Starting the installed server was not a policy failure then.** That check listed "The plugin starts
  an MCP server ... as a program on the user's machine", and the local stdio transport, for
  information only, so the "everything inside the plugin folder" rule did not stop this version.
  The launcher does run a file outside the plugin (`$installation/.venv/bin/python` on
  `$installation/src/server.py`), which is inherent to a local server that is not bundled; a
  reviewer reads the script. Say so in the submission notes: the plugin is a launcher for a
  separately installed local server, and the README's Setup section installs it. A reviewer may
  still decline it under that rule; then the server stays available through `install.sh` and
  `scripts/init_repo.sh`, which register it with Claude Code directly. Since 2026-11-05 a local
  server is refused outright from an organization that is not Verified, which is the first finding
  above; that refusal is a separate rule from the one described here.
- **Not met, by design**: claude.ai chat does not start local MCP servers, so the plugin adds
  nothing there; on Windows the shell start script does not run (the README sends Windows users
  to `scripts\init_repo.bat`).

## Release

### Repository marketplace

The root [`.claude-plugin/marketplace.json`](../.claude-plugin/marketplace.json) lists
`agents-core` from `./plugins/agents-core`. Its marketplace name is also `agents-core`, so the
install id is `agents-core@agents-core`. The relative source resolves from the repository root.
The plugin manifest carries the version consumed by Claude Code; it mirrors the root
[`VERSION`](../VERSION), and the marketplace does not duplicate it.

After the marketplace file reaches `main`, users can run `/plugin marketplace add IEZhu/Agents`
and `/plugin install agents-core@agents-core` in Claude Code. This distribution path needs no
Anthropic directory approval; the separately installed local server is still required.
Follow the [marketplace creation guide](https://code.claude.com/docs/en/plugin-marketplaces)
and [marketplace reference](https://code.claude.com/docs/en/plugins/marketplace-reference).
The [distribution guide](distribution.md) records third-party routes and submission status.

### Anthropic directory

The directory follows a tracked branch or tag of `IEZhu/Agents` and scans each new commit it
picks up, so a release is a push:

1. Prepare the plugin version in a contribution worktree before promoting `dev`
   to `main`, following [the version preparation step](releases.md#prepare-a-promotion).
2. Run the checks above.
3. Merge to the tracked branch (or push the tracked tag).

The root [`VERSION`](../VERSION) is the canonical `YY.MM.DD.HHMM` calendar
version, shared by the server, plugin manifest and `vVERSION` release tag. The
[manifest reference](https://code.claude.com/docs/en/plugins/manifest-reference#version)
accepts a version string without enforcing SemVer. For Git/repository marketplace
installs, an explicit manifest version controls updates: a new commit or Git tag
with the same version does not refresh the installed copy. This pinning rule does
not apply to marketplaces hosted on claude.ai; the repository's manifest still
receives each prepared version.

`python3 scripts/bump_plugin_version.py --base origin/main` prepares the UTC
calendar number and synchronizes the manifest. It chooses at least one minute
above the published baseline, preserves an already newer `VERSION`, and does
not bump again when repeated against that baseline. Review both file changes and
merge them through a PR into `dev`. The read-only promotion check
(`python3 scripts/bump_plugin_version.py --check --base origin/main`) requires
`VERSION` to exceed the pinned `main` base version and the manifest to match it.
The publication job reads those files at the exact merge SHA and does not rewrite
them after merge. See [calendar releases](releases.md#prepare-a-promotion) for
baseline fallback and validation details.

The directory's next scan and review/publication settings still determine when
that version becomes visible there; see
[updating a published plugin](https://claude.com/docs/plugins/submit#update-a-published-plugin).
When a check stopped the newest commit, **Check for new commits** in the portal
asks for another check of it, even when nothing has changed.

## What the owner submits

At [claude.ai/directory/manage](https://claude.ai/directory/manage) (a paid Claude plan;
the agent prepares everything up to the portal and never submits):

1. **Submit new**, then **Plugin bundle**.
2. Repository `IEZhu/Agents`, plugin path `plugins/agents-core`, the branch or tag to follow.
3. **Validate**; fix anything **Blocking**, push, **Re-validate**.
4. The data-handling answers (they match the README's Privacy Policy: no data collected by the
   author, everything local, optional third parties only when the user configures them) and the
   four acknowledgements.
5. GitHub connected on claude.ai with push access to the repository.

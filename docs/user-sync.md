# User library sync

The [MCP proxy and host-inventory guide](mcp-proxy.md) describes the `mcp` sync scope for shared HTTP/stdio definitions and host selections. Server/host JSON can sync, while credentials, runtime catalogs and local execution confirmation stay on each host. Upgrade all syncing installations before using the scope; older versions reject an unknown scope group. A received host record never grants local execution consent.

The engine and its command line (#165), GitHub sign-in through the API (#166), scheduled
runs, the stdio trigger and the terminal wizard (#168), the sync loop of the macOS daemon (#167),
the merge of each repository's history across machines (#172,
[Repository history](#repository-history)), the status, Sync page and wizard of the web UI (#170)
and the installers' step with setup from the environment (#171) are implemented, as parts of the
[epic #173](https://github.com/IEZhu/Agents/issues/173).

Installation creates the personal library (`flows/.user`, or `AGENTS_USER_FLOWS_DIR`) as a
managed local Git repository at `flows/.user/.git`, even without remote sync, a network or SSH.
Each flow save, deletion and restoration is committed before the operation returns. Local
commits use an Agents-Core service identity without changing global Git configuration. Repeated
installation preserves the repository's commits and remote; a foreign `.git` is refused without
modification.

Sync connects that same repository to one private remote with one branch for current files,
which is never force-pushed. `refs/agents-core/history` preserves the complete local flow
history. Separate `refs/agents-core/portable/*` chains publish permitted flow versions only;
their commits never have private commits as ancestors. Incoming version refs are fetched into
`refs/agents-core/incoming/*`, and the flow tools read them alongside local history. The
locally retained `refs/agents-core/received/*` tips keep received versions available when a
remote history ref is later deleted or rewritten, including after Git garbage collection.
`refs/agents-core/local-commits/*` keeps the commits someone made in the library outside sync,
which never leave the machine ([below](#commits-made-in-the-library-outside-sync)).
These retained refs are never pushed. The
`.agents-history-event.json` records in these Git trees are transport metadata, never another
directory of snapshot files in the library.
This separation lets another machine restore intermediate versions, such as B after A → B → C,
while retaining scope exclusions and scanning historical content for secrets. Nothing else in
the installation changes.

Current files and saved versions are sent in separate Git pushes. If the current-file push
succeeds but the version push fails, the activity and new-repository announcements retain the
files already sent. Status reports that saved versions are still waiting, with the usual
network retry or access error. The pending version refs are retried; `last_success` advances
only when both parts finish.

Git is the sole store for flow versions. The earlier `.history` snapshot directories are
imported automatically with their original timestamps and version IDs, then removed after
verifying every imported text. Interrupted migration resumes safely and repeated installation
does not duplicate versions. Known OS/editor leftovers (`.DS_Store`, `Thumbs.db`, `.tmp-*`,
`*~`, `*.swp`) are preserved byte for byte on the private `refs/agents-core/legacy-support`
ref and verified before removal. In the personal library repository, `git show
refs/agents-core/legacy-support:legacy-support.json` lists their original relative names;
these leftovers are never published. Older sync clients refuse the newer library format. Existing
published commits are preserved, including legacy snapshot files already in their historical
trees. The interaction journal `history.md` and approved `repos/<key>/history/**` segments keep
their separate purpose; they are not duplicate flow-version stores.

## Command line

Every runner uses `src/user_sync/`. Run the commands from the installation root
with its Python environment (`.venv/bin/python` on macOS/Linux,
`.venv\Scripts\python.exe` on Windows). Activate that environment before using any bare
`python` example below, including the daemon commands. Where the shared daemon runs, on macOS or
Windows, it syncs by itself; use `python -m src.daemon user-sync …`, described in
[User library sync](shared-mcp-daemon.md#user-library-sync). Without the daemon:

```bash
python -m src.user_sync setup      # in a terminal: the wizard below walks through everything
python -m src.user_sync github login                          # GitHub: sign in with a device code
python -m src.user_sync setup --github me/agents-library --name "My Name" --email me@example.com
python -m src.user_sync setup --remote git@git.example.com:me/agents-library.git \
    --name "My Name" --email me@example.com [--label laptop] [--ask-new-repositories]
# another host: add the printed public key to the repository as a deploy key with write access
python -m src.user_sync check      # access, and the remote is empty or an Agents-Core library
python -m src.user_sync preview    # what would be uploaded and downloaded, and the conflicts
python -m src.user_sync start --confirm <hash from preview>
python -m src.user_sync preview --connection-mode merge     # choose how to connect existing data
python -m src.user_sync preview --connection-mode replace
python -m src.user_sync comparison common/example.md --connection-mode replace --confirm <hash>
python -m src.user_sync start --connection-mode replace --confirm <hash from that preview>
python -m src.user_sync run        # one cycle; --force ignores the retry delay
python -m src.user_sync status | conflicts | pause | resume | disconnect
python -m src.user_sync configure [--fetch-minutes 1-60] [--[no-]ask-new-repositories] \
    [--name "My Name"] [--email me@example.com] [--label laptop]
python -m src.user_sync resolve <conflict id> keep|mine|dismiss
python -m src.user_sync scope [--exclude GROUP] [--include GROUP] [--exclude-file PATH] \
    [--include-file PATH] [--allow-secret PATH] [--approve repos/<key>] [--confirm HASH]
python -m src.user_sync github login          # sign in with a device code
python -m src.user_sync github status
python -m src.user_sync github libraries      # your private repositories that hold a library
python -m src.user_sync github create [NAME]  # a new private repository (default agents-library)
python -m src.user_sync github add-key        # this machine's deploy key, again
python -m src.user_sync github regenerate-key # a new key pair and deploy key for this machine
python -m src.user_sync github logout         # Forget account
python -m src.user_sync history export [--repo KEY]... [--path PATH]...   # entries not shared yet
python -m src.user_sync history export --confirm <hash from the preview>
python -m src.user_sync history revoke <key>
python -m src.user_sync history share all|approved     # every repository's history, or approved ones
```

Each command takes `--json`; prompts and the sign-in code then go to stderr. `configure --name`,
`--email` and `--label` change the commit identity and this machine's label without the network;
a value that sync or git would refuse is refused before anything is saved (`identity`). `--state DIR` and
`--library DIR` before the command name the private state directory and the library explicitly;
scheduled runs pass both, so they never depend on the scheduler's environment. The command line reads the installation's `.env` like the MCP servers,
and holds the installation's shared session lease while it runs, so an update never replaces the
code under it. Setup records the library; a run on another library stops with
`library_mismatch`.

Hosts other than github.com print their host key fingerprints at setup; confirm one with
`--trust-host-key SHA256:…` after comparing it with the host's published fingerprint. github.com's
keys are refreshed from its API on every setup. Where privacy cannot be checked over HTTPS,
`--confirm-private` records the owner's confirmation. Setting up another remote starts a new
history there: one root commit with the current files, so old commits never travel to it, nor
do [commits made in the library](#commits-made-in-the-library-outside-sync) between setup and
the first upload.

### The wizard

`python -m src.user_sync setup` without `--remote` or `--github`, in a terminal, asks step by step:
GitHub sign-in with a device code (it opens a graphical browser when there is one) or an SSH URL
for another host; the repository (a new private one, a library found on the account, or another
private repository by `OWNER/NAME`); the commit name and email, which it never reads from your git
configuration; and the machine label. It then sets up sync (on GitHub it adds this machine's
deploy key; elsewhere it shows the public key and the host key fingerprints to confirm), checks
access, asks to confirm privacy where the host cannot be checked, and shows the preview: uploads,
downloads, conflicts, files the secret scanner held back and repository groups with their
origins. When both libraries contain data, it compares the whole library and requires a choice
between merging and replacing local data, then shows the selected result. You can inspect the
local, remote and resulting text of an individual path before confirmation. Sync starts only
after you type `yes`. Without a terminal, `setup` prints its usage and
exits with code 2.

### Connecting an existing library

The terminal and web wizards compare current flows, persona choices, component settings,
repository groups and saved versions before starting. The complete file inventory distinguishes
identical, local-only, remote-only and changed paths. It also lists excluded, machine-local,
pending, unreadable and unsafe paths that will remain on this machine.
If a file on one side occupies a directory used by the other side, the affected path and
its descendants are retained in both modes. Resolve that file/directory conflict manually
and review an explicit scope approval before those paths can be synchronized.

When local content or restorable local versions already exist and the remote is populated,
neither choice is selected automatically. **Merge libraries** keeps data from both sides and
shows the merged result and conflicts. **Replace local with repository** installs the remote's
permitted data and shows every local replacement and deletion; retained paths are listed
separately. Replacement does not delete or rewrite the remote. An empty remote cannot replace
local data. Empty local libraries can use the reviewed download without a merge/replace choice.
Disconnecting an established connection preserves received restorable versions in local Git
history, so reconnecting to the same repository still requires a choice when only deleted
flows' versions remain locally.

The chosen mode and exact local files, local history, remote revision, remote history and sharing
policy are bound to the preview hash. Changing the mode requires a new preview. If any of those
inputs change before confirmation, start refuses the stale plan and requests another review.
`setup --from-env` stops with `connection_choice_required` for a populated connection, including
one without conflicts, and prints the commands for both previews. It does not discard or combine
local data unattended.

Confirmed replacement records a private Git adoption commit before writing files. It preserves
the discarded current flow text as a restorable version, even for a flow with no earlier versions,
and retains the older private history. Its publication boundary excludes discarded local versions
from future uploads, including after reconnecting, changing remotes or enabling a scope again.
Accepted remote versions remain available. An interrupted replacement retains its exact approved
transaction for recovery; unexpected external edits are refused instead of overwritten.
If replacement is interrupted, use **Finish replacement** in the web wizard or run
`python -m src.user_sync run` to finish the already accepted transaction before another preview.

### The web UI

Where the shared daemon runs, the settings page (`python -m src.daemon flows-ui`) shows the state
of sync in its header (`Synced 2m ago`, `3 pending`, `Offline, retry 14:05`, `Needs attention`,
`2 conflicts`, `Sync off` and so on) and opens the Sync page from there; see
[Sync page](shared-mcp-daemon.md#sync-page). While sync is off, the page walks through the same
steps as the terminal wizard: GitHub sign-in with the code shown on the page (or an SSH URL), the
repository, the identity and label, what syncs (everything on by default), comparison, the explicit
merge/replace choice where needed and the selected preview. The confirmation sends that mode and
preview hash. The browser never calls GitHub and never receives the token or the device
code; the daemon does the work, and operations that run git go through its sync task. Once sync
runs, the page shows the status with Sync now, Pause and Resume, the machines (the repository's
deploy keys on GitHub), conflicts with Open, Keep current, Use mine and Dismiss, what syncs with
the approvals waiting here, the GitHub account or the manual SSH key, the identity, the activity
of the last 20 cycles and Disconnect. A flow open in the editor that a cycle updates says from
which machine and offers Reload; unsaved text stays.

## GitHub

Setup does not need the `gh` CLI: Agents-Core signs in to the GitHub API itself
(`src/user_sync/github.py`) and uses it to create the repository, check its privacy and manage
deploy keys. Git never uses the GitHub token: it runs on this machine's deploy key.

- **Sign-in.** `github login` runs the OAuth device flow of the Agents-Core OAuth App: open
  `https://github.com/login/device`, enter the printed code, and approve the `repo` scope, which
  creating a private repository needs. The page opens in a graphical browser when there is one; in
  an SSH session without `DISPLAY` or `WAYLAND_DISPLAY`, or with only a console browser such as
  lynx or w3m, you open the printed link yourself. The app's client ID ships in the code
  (`DEFAULT_CLIENT_ID`); a fork or GitHub Enterprise Server sets `AGENTS_GITHUB_CLIENT_ID` (and
  `AGENTS_GITHUB_HOST`) to its own app, for example in the installation's `.env`.
- **The token** is kept in the macOS Keychain, the Windows Credential Manager or the Secret Service
  (`secret-tool`), never in the library, logs or settings. Where none of them works, it goes to a
  private file in the state directory, and `github status` says so. `github logout` (Forget
  account) deletes it from this machine and prints the page where you revoke it on GitHub. A
  store that refuses (the Keychain in an SSH session) does not stop it when that store never held
  the token. When it may still hold an earlier sign-in's token, the account stays and the error
  says to run `github logout` where the store works (a desktop session) or to revoke the token on
  GitHub.
- **Repository.** `github libraries` lists your private repositories that hold an Agents-Core
  library; `github create [NAME]` creates an empty private repository (default `agents-library`).
  Before anything changes here or on GitHub, `setup --github OWNER/NAME` checks through the API
  that the repository exists, is private, is empty or holds a library on the sync branch, and
  belongs to you; a repository of an organization or another user needs `--confirm-owner OWNER`,
  because everyone who can read it there can read the library. It then adds this machine's public
  key as a deploy key with write access (titled `Agents-Core <label>`; a read-only one is
  replaced) and runs setup with the repository's SSH URL. GitHub accepts a key on one repository
  only: when an earlier setup that never started put it on another repository, `--move-key`
  removes it there. A repository that does not exist is refused with a hint to run
  `github create`. `github add-key` checks privacy and content the same way.
- **Privacy.** For a repository on the signed-in account's host, the check before the first upload
  and the daily check ask GitHub's API: public and internal repositories are refused. When the API
  cannot answer, the anonymous check decides: after a refused token (it was revoked; the account
  then shows "reconnect needed" in `github status`, and sync keeps running on the deploy key), an
  outage, a rate limit, a 403 or a 404. A privacy confirmation (`--confirm-private`) covers one
  repository: setup for another one clears it.
- **A refused key.** When `check` is refused on a repository of the signed-in account, its error
  says whether GitHub still has this machine's deploy key; `github add-key` adds it again. When
  `check` finds content that is not a library before sync started, it removes the deploy key
  `setup --github` added there, and says so.
- **A new key.** `github regenerate-key`, or Regenerate key on the Sync page, makes a new key
  pair. For a repository on the account's GitHub host the account must be signed in (otherwise
  `not_signed_in`, or `reconnect_needed`): the new public key becomes a deploy key first, then the
  key files are replaced under the sync lock, and after it the old deploy keys are removed: the one
  with the old public key and the one recorded as this machine's. When the new key cannot be
  installed, its deploy key is taken off GitHub again (the error names one that could not be),
  then the new pair is dropped; once the new private key is in place it is never rolled back, not
  even by an interrupt (Ctrl-C), which leaves the old deploy key on GitHub, listed under Machines
  on the Sync page with Remove. When its public key file cannot be written, the old public file is
  removed, so that ssh derives the public key from the new private key, and the error says so. For
  another host the new public key is shown to add by hand, and the remote refuses this machine
  until it is added.
- **This machine's deploy key** is recorded in the settings (`deploy_key_id`) whenever sync adds
  it or finds it on GitHub, so a new key and Disconnect on the Sync page remove it, and the Sync
  page marks it, also when its public key file is gone. `check` withdraws it from a repository
  that holds other content only when `setup --github` added it (`deploy_key_added`), never one it
  found. Setup derives a missing public key file from the private key instead of making a new key.
- **Signed out.** Sync itself never needs the account: it runs on the deploy key. Without it, the
  Sync page lists no machines, Disconnect cannot remove this machine's deploy key on GitHub (it
  says so), and a new key for a GitHub repository is refused.
- **Port 443.** When `check` cannot reach `git@github.com:…` on port 22 (some networks block it),
  it tries `ssh://git@ssh.github.com:443/OWNER/NAME.git`, GitHub's SSH service on port 443, and
  keeps that as the remote when it reaches GitHub there; a refusal on port 443 (a key or host key)
  is then the error `check` reports. Setup for the same repository keeps the port 443 URL and the
  sync history. Only `check` moves to port 443; an offline run on port 22 names it. The host keys
  for port 443 are written with github.com's at setup.

## Running without the daemon

```bash
python -m src.user_sync schedule enable [--interval MINUTES]   # default: the fetch interval, 5
python -m src.user_sync schedule disable
python -m src.user_sync schedule status
```

`schedule enable` installs one job per installation that runs
`python -m src.user_sync --state <dir> --library <dir> run` every few minutes for the current user:
a hidden Task Scheduler task on Windows (`pythonw.exe`, least privilege, only while the user is
logged on), a systemd user timer on Linux or one crontab line where `systemctl --user` cannot reach
a user manager, and a LaunchAgent on macOS. On macOS and Windows, an installed daemon runs its
own loop and refuses a separate scheduled sync job, even while the daemon is stopped. Starting
the service removes this installation's old scheduled sync job. After that handoff, stopping
the service stops its background sync loop too. Start the daemon again to resume daemon-owned
sync. To enable a standalone schedule, first uninstall the daemon.
Enabling again replaces the interval; `disable` removes the job. Paths a scheduler would misread
are refused rather than quoted wrongly. A scheduler that fails or hangs is reported with the
reason `schedule`.

A stdio MCP server runs one cycle about ten seconds after a write to the library (a saved flow, a
persona or a switch) while sync is set up, started and not paused, and no other runner holds the
sync lock; a run that finds it busy is tried again a few seconds later. The command never blocks the request that saved.

### Several libraries

A library attached with `AGENTS_FLOW_LIBRARIES` ([attached libraries](../flows/README.md#attached-libraries))
syncs with its own remote and its own private state directory, which every command names before
the command name:

```bash
sync="python -m src.user_sync --state ~/.agents-core-sync/team --library /srv/team-library"
$sync setup --remote git@github.com:owner/team-library.git --name "Team" --email team@example.com
# add the printed public key to owner/team-library as a deploy key with write access, then:
$sync check
$sync preview            # prints the hash; if it asks, run it again with --connection-mode merge|replace
$sync start --confirm <hash from preview>   # plus the same --connection-mode, if preview used one
$sync run                # every few minutes from a timer of its own
```

Use a deploy key (`--remote`) for an attached library rather than `--github`. The GitHub sign-in
is stored once per installation (its secret is named after the installation, not the state
directory), so `github login` with a second state directory replaces the token the personal
library uses, and `github logout` from either removes it for both.

The state directory records its library, so a run against another library stops with
`library_mismatch`. The daemon's loop, the scheduled job and the cycle a stdio server starts after
a save sync the personal library only; run an attached library's cycle from a timer of its own.
Files under `memory/` are written by the tools that keep them, not by Agents-Core, and sync like
flows: changes, deletions, conflicts, the secret scanner and the mass-deletion guard work the same.
A library that holds `memory/` takes format 3 in `.agents-library.json` at its next sync, in the
commit that first carries the files and in the file on this machine, and later cycles never lower
it, also after the last note is deleted. Joining or replacing with another remote continues that
remote's history, so the result takes the remote's format unless it holds `memory/`. A version
without the `memory` group stops syncing such a library with `format_newer` until it is updated,
and its flow history refuses the library too, so it can neither carry those files half nor delete
them, and a machine rolled back to it pauses instead of diverging. Notes that a commit made by hand
put in a format-2 library, and that a version without the group then integrated, are outside this
guarantee: that version kept them only in its history, and the next update treats their absence
here as a deletion, which the preview and the mass-deletion guard show like any other. Exclude the
group like any other to keep notes out of the repository; a version that does not know the group
stops with `scopes_invalid` when the shared `scopes.json` names it.

## Installers

`scripts/init_repo.sh` and `scripts/init_repo.bat` run `python -m src.user_sync installer`
(`src/user_sync/installer.py`) after the client configuration, and `installer --summary` in their
summary. The step first initializes local history and migrates older snapshots under the library
lock, including under `--yes` or without a terminal. Git is required for that local step; SSH and
remote credentials are required only when connecting a remote. The summary says whether sync is on, whether it runs in the background (the daemon, or the
scheduled run) and how to turn either on. With a terminal and without `--yes`, the step asks once:
"Set up sync between your machines now? [y/N]". On macOS or Windows, yes opens the daemon's settings page
when the daemon answers `/health` as ready and serves the Sync page (its page calls
`/ui/api/sync`); otherwise it starts [the wizard](#the-wizard), without a connection error. The
one-use link is printed only when no browser opened it. After the wizard has started sync on a
machine without the daemon, it asks "Also sync every 5 minutes in the background? [Y/n]" and, by
default, runs `schedule enable`. It asks nothing under `--yes` or `AGENTS_ASSUME_YES=1`
(`install.sh` always passes `--yes`; on Windows `--yes` stops only this question), without a
terminal (on Windows, a console that answers `GetConsoleMode`: `isatty` is true for NUL too), when
sync is set up (it reports the state), when git 2.32 or newer or `ssh-keygen` is missing, or when
the library has a foreign `.git`, which it only reads. With no remote requested the step creates
no sync settings or SSH key; it holds the installation's session lease (`data/.sessions.lock`)
while it runs and deletes a marker of setup from the environment that a disconnected setup left
behind (see below). A failure never fails the remaining setup; a setup that did not start exits 1, so the
installer warns. For a setup that has not started, the summary names where it stopped and the
next step: confirming another host's key, confirming privacy, waiting for the network, adding the
deploy key, or reviewing the preview and starting with its hash. The daemon's `update` and
`auto-update` do not run the installers.

### Setup from the environment

`python -m src.user_sync setup --from-env`, which the step also runs whenever one of the first two
variables is set, also under `--yes`, sets sync up without a question:

| Variable | Meaning |
|---|---|
| `AGENTS_USER_SYNC_REPO` | `OWNER/NAME` of a private repository on the GitHub host (`AGENTS_GITHUB_HOST`) |
| `AGENTS_USER_SYNC_REMOTE` | instead, an SSH URL; one on the GitHub host is handled as `OWNER/NAME` |
| `AGENTS_USER_SYNC_NAME`, `AGENTS_USER_SYNC_EMAIL` | the commit identity, required |
| `AGENTS_USER_SYNC_LABEL` | this machine's label, optional |
| `AGENTS_GITHUB_TOKEN` | optional, for a repository on the GitHub host: a token with the `repo` scope |

They count only as the command's process environment gives them: the command line reads them
before the installation's `.env`, removes what `.env` adds and says so, so that an update never
continues a setup. Every command of `python -m src.user_sync` takes `AGENTS_GITHUB_TOKEN` out of
its own environment before anything else, so no child process it starts (git, ssh, ssh-keygen, the
browser) inherits it; only the step and `setup --from-env` receive it, never `installer --summary`.
`init_repo.sh` keeps the token in a variable that is not exported and gives it to the step's
command alone; `install.sh` gives it to `init_repo.sh` alone, never to git. `init_repo.bat` clears
it, because cmd cannot keep a variable from its children, and says that on Windows only a
separate `setup --from-env` reads it. Run that command with the token scoped to it, from the
installation root:

```bash
read -rs t
AGENTS_GITHUB_TOKEN="$t" AGENTS_USER_SYNC_REPO=me/agents-library AGENTS_USER_SYNC_NAME="My Name" \
    AGENTS_USER_SYNC_EMAIL=me@example.com .venv/bin/python -m src.user_sync setup --from-env
unset t
```

In PowerShell, where the token lives in the session's environment until it is removed:

```powershell
$secure = Read-Host -AsSecureString "GitHub token"
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
$env:AGENTS_GITHUB_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
$env:AGENTS_USER_SYNC_REPO = "me/agents-library"
$env:AGENTS_USER_SYNC_NAME = "My Name"
$env:AGENTS_USER_SYNC_EMAIL = "me@example.com"
.venv\Scripts\python.exe -m src.user_sync setup --from-env
Remove-Item Env:AGENTS_GITHUB_TOKEN
```

The token is checked with GitHub and kept in the secret store like a device-flow sign-in
(`complete_sign_in`), and never printed. A token GitHub refuses (wrong or expired), or one that
cannot see the repository (a private repository needs the `repo` scope), is reported with the
variable's name and that scope. With it, or with an account connected earlier, setup adds
this machine's deploy key through the API; otherwise it prints the public key to add by hand and
stops at `waiting_for_access`, and the installer's summary suggests running it again. Setup then
checks access and privacy and prints the preview. When local content or saved versions meet a
populated remote, it stops at `connection_choice_required` and prints both
`preview --connection-mode merge` and `preview --connection-mode replace` commands. Review the
selected result, then run `start --connection-mode MODE --confirm HASH`. An empty remote uses
the reviewed upload; an empty local library uses the reviewed download.
Where privacy cannot be checked, another host's key needs confirming, or the repository belongs to
another owner, it stops with the command to rerun with `--confirm-private`, `--trust-host-key` or
`--confirm-owner OWNER`. On a machine without the daemon it then
enables the scheduled run (`schedule enable`, every `fetch_minutes`, 5 by default) and says so.
`setup --from-env` and the step say once which of these variables `.env` set. The commands the
step and setup print themselves say where to run them, since `-m src…` works only in the
installation: `cd <installation> && …` on macOS and Linux, `in <installation>, run …` on Windows,
where cmd and PowerShell chain commands differently. Commands quoted in the engine's own messages
(`python -m src.user_sync …`) run there too.

Running again with the same variables continues a setup that stopped. A setup that it made itself
and that never started may be replaced by a run with another remote: `user-sync-from-env.json` in
the sync state directory records its remote and this machine's public key, which `disconnect`
deletes. The marker is written whenever setup saved the settings, also when it stopped after that
(a mistyped or unreachable host, a refused deploy key), and it follows the settings. GitHub accepts
a key as the deploy key of one repository only: once the new repository has passed the checks of
`setup --github` (private, its owner, empty or a library), this machine's deploy key is removed
from the old repository through the API and the settings forget its id (`deploy_key_id`); without
the API, or when that fails, this machine gets a new key pair, and setup names the old repository,
which may still hold the old key. A key GitHub still refuses is reported with that repository and `disconnect`. Every
other setup that has not started is refused; the message lists the ways out: finish it with the
wizard, or `disconnect` and run again. A managed local repository without sync settings is reused,
including one left after disconnecting an earlier remote. Only a foreign `.git` must be moved
away. Once sync has started it
changes nothing. The exit code is 1 when setup stopped, sync did not start (`offline`,
`lock_held` and the like, reported as `attention` with that reason) or sync needs attention;
waiting for the deploy key is not an error.

## What syncs

| Synced by default | Never synced |
|---|---|
| `common/**` (personal flows), `personas/**`, `components.json`, permitted Git flow versions | `.lock`, `.tmp-*`, `__pycache__`, `*.pyc`, `.DS_Store` and other file-manager junk |
| `mcp/servers/<alias>.json`, `mcp/machines/<id>.json` ([MCP connections](mcp-proxy.md)) | MCP credentials, private confirmation state, runtime catalogs and other files under `mcp/` |
| `repos/<key>/**` for keys derived from an `origin`, with their personas, flow history and [repository history](#repository-history) | repository groups without an `origin` (machine-local), `**/.repo.local.json` |
| `memory/**`: files agents keep in the library, such as a team's shared notes; a library holding them takes format 3 | |
| `.agents-library.json`, `.gitignore`, `.gitattributes`, `.agents-sync/**` | symlinks, files over 5 MiB, names some platform cannot store, anything else at the root |

Scope groups are `common`, `personas`, `history`, `components`, `mcp`, `memory` and `repos/<key>`; a repository's
shared history segments (`repos/<key>/history/**`) belong to both `history` and `repos/<key>`.
These segments and flow-version metadata are neither named in commit messages nor counted by
the mass-deletion guard. Exclusions live
in the tracked `.agents-sync/scopes.json`, so every machine agrees. Excluding takes the files out
of the repository but never deletes them from any machine. A missing `scopes.json` is restored
from the last commit: losing it must not lift every exclusion. Including a group or file again,
and allowing a file the secret scanner flagged, needs the hash the command prints first, which
covers the list of files it would upload. When another machine includes a group or file again,
this machine's own copies wait for `scope --approve <group>` (or `--approve-file`) here. A
repository group that is new to the library is uploaded and announced in the activity; with
`--ask-new-repositories` it waits for `scope --approve repos/<key>` instead.

Excluding `history` also stops publication of flow-version events. For permitted history,
the current group and file exclusions apply to every local version before publication, and the
secret scanner checks earlier contents as well as current files. A running process scans each
saved version once and remembers the result by its Git blob ID (and path, for MCP records), up
to 65,536 results; it reads a version again only to publish it, and repository metadata, which
publication rewrites, on every pass. A skipped historical secret is reported as
`history_blocked`; it remains available locally. Permissions apply before any
private event is rewritten into a portable commit. Already published commits remain in the
remote's Git history when a scope is later excluded, as do previously shared repository-history
segments; exclusion cannot revoke a copy another machine has already received.

Sync carries contents, not permissions: a file another tool committed as executable keeps its mode
in the repository while its content is unchanged, and is written to the library without the
executable bit. The library's own files (`.agents-library.json`, `.gitignore`, `.gitattributes`
and everything under `.agents-sync/`) cannot be excluded.

Files that sync never handles but finds in the remote (a `README.md` added in GitHub's web UI, a
directory a newer version syncs) stay in the repository as they are; they are neither written to
nor deleted from the library. A `.repo.json` written before #169 that still holds a clone path is
split first: the path moves to `.repo.local.json`.

## Repository history

Each checkout's `history.md`, which `log_interaction` appends to, stays that checkout's append-only
journal: entries from other machines are never written into it. A repository's entries leave this
machine only after the owner has seen them, or once the owner chose to share every repository
(`history share all`, below):

```bash
python -m src.user_sync history export                        # every entry waiting here
python -m src.user_sync history export --repo <key> --json    # one repository, the full list
python -m src.user_sync history export --confirm <hash>       # approve them and share them
python -m src.user_sync history revoke <key>                  # share nothing more of it from here
python -m src.user_sync history share all                     # every repository, without a review
python -m src.user_sync history share approved                # back to approval one repository at a time
```

The fallback journal, which keeps the turns whose project did not resolve (#292), is shared like a
repository under the key `_unresolved` with the origin `agents-core:unresolved`, the same on every
machine; `repo_key` never makes a key without `-`, so it is no repository's. Its directory is told
by a marker that holds its own path, never by git, so a dotfiles repository around the state
directory does not lend it an origin. Approval, `history share all`, `history revoke _unresolved`,
the scope exclusions and the secret scanner apply as to any repository; its entries carry the
directory each session named (`claimed_workspace`). Only the journal next to this machine's sync
state counts, so a marker planted in another directory names nothing. An entry moved into a
project (`python -m src.daemon history adopt`) leaves `_unresolved` and follows that project's
sharing like its new turns.

Approval covers a repository's future entries on this machine and exactly the past entries the
owner saw. The preview lists, for each repository with an `origin`, every entry that waits on this
machine, as one line (UTC time, the intent cut to about 80 characters, and the entry hash), with
totals; entries the secret scanner flags are counted as staying here. What waits:

- for a repository not approved here, every entry of its checkouts not shared yet;
- for an approved one, the past of a checkout that joined it later: another clone or worktree, or
  a checkout whose `origin` changed to it. The entries such a checkout held when this machine first
  saw it wait as unreviewed; the turns logged there after that follow the approval.

The preview covers the checkouts this machine has seen since sync was set up (a registry in the
private state directory); `--path PATH` adds one Agents-Core has not used here since, and its past
waits like the others. The hash covers each listed repository's checkouts and the hashes of its
listed entries up to the newest one. Entries written in those checkouts after the preview (for
example the turn of the agent that ran it) leave it valid; another checkout, or an older entry it
did not list, changes it. `--confirm` records the keys as approved in this machine's settings
(`history_repositories`), releases the listed entries and shares them; it waits at most a few
seconds in total for a busy library and says what it left to a later run. `revoke` withdraws the
approval: nothing more is shared, segments already shared stay, and its failure and other-origin
reports are cleared. Approval is per machine: another machine's approval never shares this
machine's entries.

`history share all` (`history_share` in the settings) replaces the review on this machine: every
repository with an `origin` is shared as soon as this machine sees one of its checkouts, past
entries included, and nothing waits as unreviewed, also for a checkout that joins later. Switching
catches up every checkout seen so far at once (within a few seconds; the rest follows in a later
run). `revoke <key>` still stops one repository and remembers it (`history_revoked`), so it stays
out until an `export --confirm` approves it again. The scope exclusions and the secret scanner
apply as always. `history share approved` returns to the review: keys approved before stay
approved, and the other repositories' new entries wait again, as does the unshared past of a
clone that joined an approved repository meanwhile; what was shared stays.

`status` reports, without changing the sync state: `history_waiting`, the repositories with entries
waiting for the owner here and how many could be shared (entries the scanner keeps local are not
counted, so approving always clears it); `history_share`, `all` or `approved`;
`history_repositories`, the approved keys; `history_revoked`, the keys `share all` leaves out;
`history_error`, the last failure of an approved repository with its reason and time; and
`history_other_origin`, keys whose segments or group name another origin, approved or not.

Shared entries live in this machine's segments of the library:

```
repos/<key>/history/<label>/<YYYY-MM>.md     this machine's entries of that month (UTC)
repos/<key>/history/<label>/<YYYY-MM>-2.md   the continuation once a part would pass 4 MiB
```

A part starts with a short header (repository origin, machine label, month, format) and holds the
entry blocks of `history.md` with one more field line, `**Machine:** <label>`. The heading, and with
it the entry's content hash, is the same on every machine. Only the machine with that label writes
its files, so segments never conflict; keep machine labels unique (setup's default label has a
random suffix).

Sharing is a catch-up rather than a copy per append: for each approved repository and each of its
checkouts on this machine, the reviewed entries missing from this machine's segment are appended,
deduplicated by entry hash. It does not depend on the clock: `history.md` is read whole every time,
and a per-checkout watermark (the newest entry handled, never later than now) only lets a run skip
archive months before it, so a turn logged with a wrong clock, ahead or behind, stops nothing. One
worker thread per process runs it after appends, when a server or the daemon starts, on `resume`
and right after approval; a checkout marked while a catch-up of every checkout waits runs after it.
It takes the library's `.lock` without waiting and retries with backoff for about 30 seconds (from
the command line, a few seconds in total); when the lock stays held, the entries wait for the next
run. It reads the settings again under the lock, so a `revoke` or `pause` that came meanwhile wins.
`log_interaction` never waits for it, and a server leaving waits for it at most two seconds in all.

Each run writes each part it changes with one append and one `fsync`; a new part is written whole.
A crash or a full disk can still cut the last block of a part short. Such a block does not count as
shared: the next run cuts it off and appends the entry again whole. Until then, readers on other
machines leave out a part's last block when its `**Machine:**` line is missing.

Only a checkout's top level (`git rev-parse --show-toplevel`) with an `origin` takes part: a
workspace in a subfolder of a repository keeps its history local, as does a repository without an
`origin`. Exclusions apply on top: nothing is shared while `history` or `repos/<key>` is excluded,
and a month whose part is excluded file by file stays on this machine until that file is included
again. Entries the secret scanner would flag stay in `history.md`, because one hit would keep the
whole month's segment out of every commit, and so does an entry larger than a part. A repository
whose group is new to the library is announced, or with `--ask-new-repositories` waits for
`scope --approve repos/<key>` as well, as for its flows; the state then says that the shared history
of that group waits.

`read_history` merges a checkout's journal (`history.md`, `history/*.md`) with the segments of its
key: other machines' entries, and this machine's own entries from its other checkouts of the
repository. It is a union by entry hash, where the checkout's own copy wins, ordered by time and
read newest month first until `limit` is filled. Each entry carries `machine`: null for the
checkout's own entries, this machine's label for entries from its other checkouts, and another
machine's label for that machine's entries. `read_history(machine=…)` keeps one label's entries;
`local` keeps this checkout's own, and this machine's label keeps
everything this machine wrote. Parts whose header, or whose group's `.repo.json`, names another
origin are left out and reported as `other_origin`. On a machine where `history` or `repos/<key>`
is excluded, nothing is merged. A git that does not answer in time, as on an overloaded machine,
says nothing about the checkout: reads and deletions then go by the origin git last gave for it, and
sharing waits for the next run. The semantic index covers the merged entries and embeds only
entries it has not embedded yet. Without sync set up on the machine, in a subfolder workspace or
for a repository without an `origin`, `read_history` lists and searches `history.md` alone, as
before. `read_history(entry_id=…)` looks through the whole journal either way, `history/*.md`
included, and with sync through the segments too. It returns the copy a full merged read shows,
this checkout's own first, which can differ from the copy a shorter listing showed.

An entry deleted on the web UI's History tab, and one the [turn-log hook](memory.md#turn-logging-by-a-stop-hook)
replaced with a corrected answer or withdrew, leaves this machine's segment at the next run: the
deletion (its id and time) is kept in the sync state, a run takes the entry out of the part (a part
left without entries is removed), and other machines lose it with their next pull. The hook writes
that record before it changes the journal, and resolves the checkout's key before it takes the
journal's locks, so only the state write happens under them. A record that cannot be written, such
as a sync state on a full disk, fails the replacement or withdrawal before the journal changes, so
both machines keep the earlier answer until the turn's next Stop writes it again, and `status` names
the failure as `deletion_unrecorded` when that report could be written (on a disk still full only
the warning in the log says so).
Without sync set up for the repository nothing is recorded, and the hook's write goes on as before.
A journal change that fails after the record, such as a write on a full disk, or an interruption
inside the record step, takes the record back for every entry the journal still holds, except the
two kinds of record named below, so both machines keep the earlier answer until the turn's next
Stop replaces it. A file that cannot be read back at that moment holds the entry only
while it is the file the entry was read from (the same size and modification time): a change that
failed after its new file was moved in removed the entry, so its record stays. A hook killed inside
the change itself (the replacement of `history.md`, about a millisecond) cannot take it back: the
next run takes the shared copy out, so nothing stale stays shared, and the turn's next Stop shares
the corrected answer; without a next Stop the other machines read no entry of that turn, while this
machine's journal keeps it. A record that was there before a write began, such as the one a killed
hook left, stays when that write fails too, since taking it back would leave the entry shared. A
record whose earlier state the hook could not read counts as one of those, so its entry then leaves
the shared history while this machine's journal keeps it, the same window as a killed hook's; that
needs the read to fail and the write to fail after the record was made. A record that pushed the
oldest of the kept deletions out is taken back
without bringing that one back. A replacement always carries a later time than the
entry it replaced, also within one second. While sync is paused, the repository is not approved
here or the group is excluded, the
deletion waits and the entry stays in what was shared; merged reads on this machine leave it out at
once either way. The newest 1,000 deletions of a repository are kept, so no run shares such an
entry again, also from another checkout that still holds it; a record whose id and time no part of
this machine holds any more costs a run nothing. The library's git history keeps the entry: to
remove a leaked secret, rewrite that history as well.

### Growth and pruning

This version prunes nothing automatically. Each machine adds one file per approved repository and
month, about the size of that month's entries in `history.md`: by default `log_interaction` stores
the request and the answer, typically 1 to 5 KB per entry, so 100 turns a day come to roughly 3 to
15 MB a month for one machine and repository, in parts of at most 4 MiB. Every cycle reads and scans
the segments like other library files, and they count toward the 200 MiB repository size warning;
the mass-deletion guard does not count them. Deleting old months from the library by hand removes
them from the remote's current tree and, at their next sync, from every other machine's library,
so their `read_history` loses those entries (each machine's own `history.md` keeps its own). It
does not make the repository smaller: sync never rewrites history, so the old versions stay in the
remote's git history.

## One cycle

History is linear and holds only what was meant to sync. The local branch points at the last
remote commit this machine integrated, with any [commits made in the library outside
sync](#commits-made-in-the-library-outside-sync) on top of it. A cycle builds one commit on top of
the remote head whose tree is the three-way merge of that integrated tree, the working tree and the
remote tree, filtered by the merged exclusions; nothing is committed on its own first, so text
another machine excluded never reaches the remote in any commit.

1. `git fetch`, without any lock.
2. Under the library's `.lock`, which every writer of personal flows and component switches takes:
   read the working tree once (scope rules, size limit, secret scanner), merge by the policy below,
   write new history versions and conflict records first and the merged files after them, and
   build the commit. Writers wait only for these local steps, never for the network. A file whose
   bytes changed since sync read it, for example an edit that bypassed the lock, is never replaced:
   it stays, and the next cycle reconciles it as a conflict, again keeping the local text before
   it writes the other version. Windows refuses to replace or delete a file another process holds
   open; sync retries for a moment, and otherwise finishes that file in the next cycle without a
   conflict, since its local text was already settled.
3. `git push`, without any lock. A non-fast-forward rejection starts again, at most three times.

One syncer runs per library: `.git/agents-sync.lock` is taken without waiting, and a second
runner reports `lock_held`. Git lock files that a killed run left behind are removed after ten
seconds. Network calls time out after 60 s and local git calls after 10 s. A network failure
retries after 1, 2, 5, 10 and then every 30 minutes; access and safety failures stop with a reason
until the owner acts.

Git commands that receive input bytes read them from a private temporary file, closed after
the command completes or fails. This lets batch commands emit output before consuming their
input without blocking the caller in a pipe write and preventing its timeout from running.
Commands without input receive EOF; none inherit the MCP server's stdin. A timed-out child
is terminated and reaped before the error reaches the caller and its library lock is released.

Commits carry the configured identity and messages such as
`sync(laptop): update user:release-notes, persona builtin:pr-review` with the trailer
`Agents-Sync-Machine: laptop`.

### Commits made in the library outside sync

Someone may run `git commit`, `git merge`, `git rebase` or `git commit --amend` in the library, as a
session does when it commits files by hand. Such commits never leave this machine: their messages,
authors and intermediate versions stay here. A cycle counts their files as edits of the working
tree since a commit the remote held, and its own commit, with the configured identity and the
usual scope rules, size limit and secret scanner, uploads what may go up. Every version a cycle
keeps for a file it cannot commit (a scanner hit, a file over 5 MiB, an unreadable one) comes from
that commit too, never from a commit made by hand, and so do the exclusions when a commit made by
hand deletes `.agents-sync/scopes.json`. Before the first upload no commit is the remote's, so the
cycle stands on none: an empty repository receives one root commit of what may go up, and a joined
one a commit on its head. None of the commits made by hand since setup, nor their messages, reaches
the repository, and they stay here under the ref described below. An earlier version of a file goes
up only as a saved version that the history recorded after the secret scanner, so a credential
committed and then removed never does.

| Relation | What a cycle does |
|---|---|
| The branch holds the remote head: commits on top of it, or a merge or rebase onto it by hand | the remote head is the base: nothing goes back to the remote's version, nothing conflicts, and the preview is an upload; unattended, unless the upload would undo what the remote changed since the last cycle (a `git merge -s ours` or `git reset --soft` onto it), which waits for the owner's confirmation |
| The branch no longer holds the remote head: the remote moved on, or the branch was reset, amended or rebased by hand | `confirmation_needed` naming the case; the preview merges on the last commit both hold, so a received change the branch dropped comes back instead of being deleted on every machine |
| The remote branch is gone | as before, the owner confirms an upload; it goes on the commit the branch holds, which is the remote head integrated last unless the branch was reset behind it by hand, and never on the commits made by hand, so a repository recreated empty receives the old branch history again up to that commit. A library that then knows no remote head at all (that confirmed upload had nothing to send, or the state file was lost) asks before its upload starts a new history; confirming that today needs the history refs left on the repository (`refs/agents-core/portable/*`) removed first, because the preview refuses a repository that holds branches but not `main` |
| The remote was rewritten or is unrelated | as before, a join after the owner confirms the preview |

Before the branch moves on, `refs/agents-core/local-commits/<commit>` keeps the commits it leaves
behind that neither the fetched remote head nor the one integrated last contains, and a Replace or a
setup for another repository keeps the branch's commits the same way unless a remote-tracking branch
holds them. Commits that
one of those two holds are not kept: a rewritten remote may have meant to drop them. The refs are
never pushed and never pruned; list them with `git for-each-ref refs/agents-core/local-commits` in
the library and remove one with `git update-ref -d <ref>` once its commits are no longer needed.
A commit dropped by hand before any cycle saw it on the branch, `git commit` and then
`git reset --hard` back to the synced head, is kept the same way: a cycle that finds no commits made
outside sync on the branch, an equal history or one behind the remote, reads the newest 200
branch tips from the reflog and keeps each one that no commit it knows of
contains and that the remote never held, which the remote-tracking branch and the newest 200 entries
of its own reflog say. A branch that does hold commits made outside sync keeps its own tip instead,
as above, and a rebase or an amend by hand put what it dropped on that tip. An older tip, one whose
reflog entry git has already expired, and one the branch dropped before a cycle that did find commits
made outside sync on it are beyond reach.

Stage by path when committing in the library. `git add -A` also stages files that never sync here
(excluded or machine-local groups, files at the root, `.DS_Store`), because the library's
`.gitignore` is shared by every machine and cannot list what only this machine keeps out. Sync
never uploads them, but each such commit stays here under its own ref, and the files come back as
untracked after every cycle.

## Conflicts

A text file the owner edits (a flow's Markdown, a script or another file of `common/` and
`repos/<key>/`) that two machines changed differently is merged line by line against the version
both started from (a diff3 merge, like `git merge-file`'s): when the changes touch different
lines, the merged text goes to every machine, and the flow's local text from before the merge
becomes a normal `.history` version. Changes to the same lines, or to adjacent lines with no
unchanged line between them, overlap; then, as for files that are not merged line by line, the
version that reached the remote first stays in place and the other one is kept.

| Case | Working tree | Kept |
|---|---|---|
| A flow or script changed on different lines on two machines | the merged text | a flow's local text as a normal `.history` version; no record |
| A flow changed on the same lines on two machines | the remote version | the local text as a normal `.history` version, and a conflict record (`overlapping_changes`) |
| Changed on one machine, deleted on the other | the changed version | a "deletion undone" record; a flow's text, override marker and persona overlay return together |
| The same change, or deleted on both | no conflict | — |
| `.history/**` | union (names are unique) | — |
| Persona overlay, `*.meta.json`, other files | the remote version | the local content inside the record (`not_text`) |
| `components.json`, `.agents-sync/scopes.json` | a three-way merge of their sets; it cannot conflict | — |
| Joining a library that has its own flows | matching paths as "changed on two machines" without a common version (`no_common_base`), the rest merged | as above; preview required |

Records are `.agents-sync/conflicts/<id>.json`, one per conflict, so records from two machines
never collide; they sync like other files. A record of two changed versions says why they were not
merged in `reason`: `overlapping_changes` (with the number of `overlaps`), `no_common_base`,
`not_text` (JSON, binary or not the owner's text), `too_large` (over 256 KiB), `too_complex` (so
many changed lines that matching them could hold the library lock for long),
`changed_during_sync` (edited while a cycle wrote it) or `held_open` (a reader kept the file open
while a cycle wrote a merge, and the remote rejected that cycle's commit). A merge a reader kept
from being written here is reported by the cycle that finally writes it. The Sync page shows the reason, the
activity lists the files a cycle merged (`merged`), and so do `run` and `preview`. `list_flows`,
`get_flow` and `run_flow` return a flow's open records as `sync_conflicts`, so the model tells
the user before it edits or runs that flow. When `history` is excluded, the kept local version
stays on the machine that lost it. `resolve <id> mine` restores the kept local version with a
normal save (or, for a deletion, a normal delete, which keeps the text in the flow's history);
`keep` and `dismiss` delete the record.

## Joining and safety

| Case | Behavior |
|---|---|
| Empty remote | the first upload, one root commit of what may go up, after the owner confirms the preview |
| Foreign content (no `.agents-library.json`) | refused |
| Empty local library | the library is downloaded |
| Initial connection with local content or saved versions and a populated remote | the owner chooses Merge or Replace, reviews the selected comparison, and confirms its current preview |
| Remote history rewritten or reset during an already-started connection | merge recovery preserves files from either side after the owner confirms the preview; connection modes apply only before sync starts |
| [Commits made in the library outside sync](#commits-made-in-the-library-outside-sync) | their files go up as edits of the working tree in a sync commit and the commits stay here; when the branch no longer holds the remote head, or the upload would undo what the remote changed since the last cycle, the owner confirms first |

- The remote must be empty or hold `.agents-library.json`; a newer `format` stops with
  `format_newer` (format 3 marks a library that holds `memory/`).
- A commit that would delete at least 10 of the owner's files (flows, personas, switches; history
  and records do not count) and more than half of them waits for the owner's confirmation.
- A public remote is refused before the first upload and checked again daily. A repository of the
  signed-in GitHub account is checked through the API, which also refuses an internal one; other
  remotes get an anonymous `git ls-remote` over HTTPS with an empty configuration, because a
  credential helper would make a private repository look public.
- The secret scanner looks for PEM private keys, GitHub, GitLab, AWS, Slack and `sk-` tokens and
  `password=` in every file about to be committed; a hit keeps that file out of the commit and sets
  `attention: secret`.
- Git runs with sync's own configuration on every call (`GIT_CONFIG_GLOBAL`,
  `GIT_CONFIG_NOSYSTEM=1`, explicit `--git-dir` and `--work-tree`, hooks off, no signing, no line
  ending conversion, no credential helper). Inherited `GIT_*` variables are dropped, and so are
  variables named like secrets (tokens such as `AGENTS_GITHUB_TOKEN`, passwords, API keys). SSH uses
  this machine's key only, sync's own `known_hosts` with strict checking, an empty `ssh_config`
  and no agent. The minimum git version is 2.32 (`GIT_CONFIG_GLOBAL`).
- The key is ed25519 with the comment `agents-core-sync:<label>`; the label defaults to the
  platform and a random suffix, never the hostname. `local` is reserved: it names this machine's
  own entries when history is filtered by machine.

## States

`status` reports `off`, `waiting_for_access`, `synced`, `pending` (with a count of changed flows
and other items), `syncing`, `offline` (with `retry_at`), `paused`, or `attention` with a reason:
`auth`, `host_key`, `public_repo`, `unknown_remote`, `secret`, `identity`, `format_newer`,
`git_too_old`, `confirmation_needed`, `new_repository` (flows waiting for approval on this
machine), `scopes_invalid`, `foreign_git`, `library_mismatch`, `library_unreadable`, `git_error`,
`internal` (an unexpected error; the traceback is in `user-sync.log`, and the next cycle tries
again) or `stale`. It also reports the conflict count, the last success, the activity of the
last 20 cycles (sent and received flows, the labels of the machines whose commits a cycle
received, from their `Agents-Sync-Machine` trailers, as `received_from`, the files merged line by
line as `merged`, and changed non-Markdown files listed separately), newly uploaded repository groups and the
[repository history](#repository-history) fields (`history_waiting`, `history_repositories`,
`history_error`, `history_other_origin`). `stale` turns true 24 hours after the last success, and
the state turns
to `attention` after 72 hours.

## Private files

Settings (`user-sync.json`), state (`user-sync-state.json`), the repository history state
(`user-sync-history.json`: the checkouts seen, their watermarks, waiting counts and the last
failure), this machine's key, `known_hosts`, the isolated `gitconfig`, an empty hooks directory,
`user-sync.log` (1 MiB, three backups) and the GitHub account's record (`github-account.json`:
host, login and where the token is, never the token itself; `github-token` only in the file
fallback) live in a private per-installation directory, never in the library. The token's entry
in the OS secret store is named `agents-core-sync-<id>`:

- macOS: `~/Library/Application Support/Agents-Core/<id>/user-sync`, inside the daemon's state
  directory (`AGENTS_SERVICE_DIR`, or the directory an installed daemon recorded in
  `data/.shared-service.json`);
- Windows: `%USERPROFILE%\.agents-core\<id>\user-sync`, inside the daemon's state directory in
  the same way;
- Linux and others: `$XDG_STATE_HOME/agents-core/<id>/user-sync` (default `~/.local/state`).

`<id>` is the first 16 hex digits of the SHA-256 of the installation path, as for the daemon.

On Windows the directory is outside AppData because the Claude desktop app is an MSIX package
with write virtualization: what the processes it starts (Code sessions, their terminals, stdio
servers) write under AppData lands in the package's private copy,
`%LOCALAPPDATA%\Packages\<package>\LocalCache\Local`, which a Task Scheduler run never sees. The
schedule's lock files (`user-sync-schedule-<id>.lock`) are in `%USERPROFILE%\.agents-core` for
the same reason. Before #256 sync kept its state in `%LOCALAPPDATA%\Agents-Core\<id>\user-sync`.
The first lookup of the state directory that finds no settings there moves such a state in, once:

- It takes one state from AppData itself or from any package's copy, a started one before one that
  never started, then the most recently used. It copies the state beside the new directory and
  renames the copy into place, so an interrupted move leaves nothing half done. Files that were
  already in the new directory without settings are renamed aside, never mixed in.
- It then removes that state and every other one with the same private key. A state with another
  key stays where it is.
- A process inside a package sees AppData merged with that package's copy, a file of the copy hiding
  the one of the same name. Such a process leaves the AppData directory as it is, since it cannot
  read it alone.
- `user-sync.log` names what moved and what stayed, and `appdata-moved.json` records the move, so a
  later `disconnect` does not bring back a state that stayed.

A task scheduled before the move still passes the old directory as `--state`. Its `run` reads that
as the new directory, while any other command keeps a directory it is given. The next
`schedule enable` writes the new path into the task.
`disconnect` deletes the settings, both state files and the key; the library files and
`flows/.user/.git` stay.

## Tests

`tests/test_user_sync.py` runs two libraries as two machines against a local bare repository: the
joining cases, every row of the conflict table, exclusions (checked against every object the remote
holds, not only its last tree), the scanner, privacy, a hostile global git configuration, symlinks,
concurrent saves, push races, offline retries, refused keys, stale git locks, mass deletions and
seeded random edits on both machines. `tests/test_user_sync_ahead.py` pins each relation of the local
branch to the remote one on the same setup: equal, behind, ahead with commits made outside sync
(also merged, rebased or amended by hand, and each kind of file that never goes up), diverged,
unrelated, a rewritten remote and a remote recreated empty; none of them loses a local commit, and
no hand commit, its message or a held-back file reaches the remote.
`tests/test_user_sync_history.py` adds clones of one project
for the repository history: nothing shared before approval, the preview (also limited to one
repository, and changed by another checkout or an older entry), waiting counts that leave out what
stays local, revocation, also while a run waits for the library; the past of a clone, a worktree or
a changed origin that joins an approved repository; the catch-up at a server's start, after a pause,
a failed export, a lock held past the wait, a failure between parts or a wrong clock in either
direction; coalesced runs that never drop a checkout; exclusions on both machines, subfolder
workspaces, other origins, the merged and filtered `read_history` (also across two checkouts on one
machine, and against a full merge for random journals), bounded reads, segments that never conflict,
the 4 MiB continuation, one write per part and run, appends in place, entries torn after their
heading or by a lost final blank line, caches that tell a replaced file by its inode,
`log_interaction`, readers and the exit drain while the library lock or an index rebuild is held
(with a fake embedder). `tests/test_user_sync_github.py` covers the device flow,
token storage and every API call against a fake GitHub on `127.0.0.1`, and
`tests/test_user_sync_github_setup.py` the privacy check, `setup --github`, `add-key`, a new key, port 443
and the wizard, with git going to a local bare repository through a fake SSH command.
`tests/test_user_sync_merge.py` covers the line merge: the diff3 rules, the line search (a longest
common subsequence, and its bound on repeated lines), clean merges compared with
`git merge-file` for random edits, overlaps that never merge, what is not merged and why, two
machines merging a flow and a script, a conflict with its reason, a join without a common version,
the preview and its hash, and `sync_conflicts` in the flow tools until the record is resolved.
`tests/test_user_sync_install.py` covers the installers' step and setup from the environment: the
question, the settings page on a fake daemon, background sync with a fake scheduler, the token
kept from child processes, `.env` ignored, exit codes, reruns, replacing a setup (a deploy key
moved on a fake GitHub), the pending summary and loopback calls that skip an HTTP proxy. The real
Keychain, Credential Manager and Secret Service are used only when `AGENTS_TEST_REAL_SECRET_STORE=1`.
The [Full suite workflow](../.github/workflows/full-suite.yml) runs these tests on Linux, Windows and
macOS and sets that variable; its Linux runner has no Secret Service session, so the store's test
skips itself there. It also sets `AGENTS_TEST_REAL_SCHEDULER=1`, with which
`tests/test_user_sync_schedule.py` installs, queries and removes a real scheduled job on each system.

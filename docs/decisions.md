# Decision queue

A question that needs the user's decision, with options, a recommendation and the links and
context the user needs to answer it, goes into the workspace's decision queue instead of
scrolling away in a chat. Agents ask and read the answers through two MCP tools,
`decision_update` and `decision_view`; the user answers in the Decisions tab of the
daemon's local web UI; and `python -m src.decisions` imports a prepared list of questions.
The queue is per workspace, append-only and local: nothing in it leaves the machine.

When a question needs the user's decision and has options or context, an agent puts it in
the queue (with its options, a recommendation and links) and names it in its chat answer.
It reads the answer with `decision_view`. When the user answers in the chat instead, the
agent records that answer with `answer_from_chat` and the user's own words, verbatim; the
answer is then marked as given in the chat everywhere it is shown.

## A decision

A decision is addressed by its **key**: 1 to 120 characters of `a-z`, `0-9` and
`. _ : / -`, trimmed and lower-cased, such as `processes.tiers` or `release/2026.12:port`.
Its **id** is the first 16 hexadecimal characters of the SHA-256 of the key, which the web
UI uses. Asking again under the same key revises the same decision.

| Field | Limits | Meaning |
|---|---|---|
| `title` | 1 to 160 characters, one line | What is to be decided |
| `question` | 1 to 4000 characters, line breaks kept | The question itself, plain text |
| `context` | 0 to 4000 characters, line breaks kept | Background the user needs |
| `options` | 0 to 8 items `{key, label, detail?}`: `key` 1 to 16 characters of `a-z`, `0-9` and `-`, unique; `label` 1 to 200; `detail` 0 to 1000 | The choices; none means a free-text answer |
| `recommended` | an option key or null | The option the asker recommends; it must name one of the options |
| `recommendation` | 0 to 1000 characters | Why that option |
| `recommended_by` | 0 to 80 characters | Who recommends it |
| `group` | 0 to 80 characters | A heading such as `Processes` |
| `priority` | `now`, `soon` (the default) or `later` | How soon an answer is needed |
| `blocks` | 0 to 20 items of 1 to 200 characters | What waits on the decision, such as `IEZhu/Agents#899` |
| `depends_on` | 0 to 20 decision keys | Decisions to take first; neither repeated nor the decision itself |
| `links` | 0 to 20 items `{label, url}`: `label` 1 to 120; `url` 1 to 500 | `url` starts with `https://` or `claude://` and holds no whitespace, control character, quote, angle bracket or backslash, else `invalid_link` |
| `source` | `{thread?, agent?, flow?}`, each 0 to 80 characters | Where the question came from |

Plain text refuses control characters other than tabs and line breaks. One-line fields have
every run of whitespace turned into one space.

The queue derives the rest: `status` (`open`, `answered`, `deferred` or `withdrawn`),
`revision` (the number of the decision's events), `created_at` and `updated_at`, `answer`
(`{option, text, by, at}`, `by` being `ui` or `chat`, and for a chat answer `quote` and
`recorded_by` too), `deferred_until`, `due` (deferred and that time has passed: a due
decision is listed with the open ones), `comments` (`[{text, at}]`) and `history`, the
decision's events, oldest first; an ask's entry names the fields it set.

## Operations

`decision_update` takes 1 to 50 operations. They are checked in order, each against the
state the ones before it leave, and written together or not at all. An optional `revision`
makes an operation optimistic: it is the decision's revision as the caller read it, and
another one is refused with `stale_revision`. An ask names the fields of the table above at
the top level of the operation, beside `op` and `key`.

| Operation | Who | What it does |
|---|---|---|
| `ask {key, title?, question?, …, revision?}` | an agent, the import | Creates a decision (`title` and `question` required) or revises an open or deferred one: the fields it names replace the stored ones, and its status, deferral and comments stay. An ask that changes nothing writes nothing (`unchanged`). Asking on an answered or withdrawn decision is refused with `decision_closed` |
| `withdraw {key, reason?, revision?}` | an agent | Withdraws an open or deferred decision; `reason` 0 to 500 characters |
| `answer_from_chat {key, option? or text?, quote, recorded_by, revision?}` | an agent | Records the answer the user gave in the chat: `quote` 1 to 1000 characters, the user's words verbatim, and `recorded_by` 1 to 80, the session or agent recording it, are required. The answer is marked `by: chat` |
| `answer {option? and/or text?, revision}` | the web UI | The user's answer: an option of the decision, a text of 1 to 2000 characters, or both |
| `defer {until, revision}` | the web UI | Defers the decision to a UTC ISO time in the future, at most 90 days ahead |
| `comment {text, revision}` | the web UI | A comment of 1 to 2000 characters, on a decision in any status |
| `reopen {revision}` | the web UI | An answered decision goes back to open; the earlier answer stays in its history |
| `accept_recommended` over listed ids | the web UI | Answers each listed decision with its recommended option; each must be open, or deferred and due, and have one; all or none |

An answer needs an option of that decision or a non-empty text, or both. The web UI's
operations are refused from `decision_update` and from the import with `ui_only`: an agent
cannot answer, defer, comment on or reopen a decision for the user.

Refusals carry a code and a message that names the field and never repeats the caller's
text: `invalid_request` (a shape or a limit), `invalid_link`, `unknown_option` (an answer's
option or the recommended key names no option of the decision), `unknown_decision`,
`stale_revision`, `decision_closed`, `invalid_transition` (reopening a decision that is not
answered, accepting one that is deferred and not due or has no recommendation), `ui_only`,
`store_full` and `unsafe_store`; the tools add the workspace codes below.

`decision_update` answers `{status, results: [{key, id, revision, status, change}],
workspace}`: `status` is `applied`, or `unchanged` when nothing was written, and each
result's `change` is `created`, `revised`, `unchanged`, `withdrawn` or `answered`.

## Reading the queue

`decision_view` without a key lists compact items: key, id, title, group, priority, status,
due, recommended, `answer {option, by, at}` when answered, `updated_at` and `blocks` (the
number of items it blocks). They come priority `now` first, then the decisions that block
something, then the oldest. `status` is `open` (the default, which includes the deferred
decisions now due), `answered`, `deferred`, `withdrawn` or `all`; `group` keeps one group;
`since`, an ISO time (a date is its first second, a time without an offset is UTC), lists
the decisions answered since then; `limit` is 1 to 100, 30 by default. The answer also
carries `total`, the number of matching decisions, and `counts` for the whole queue: by
status, with `open` counting the due ones, plus `due`, `now` and `blocking`, which count the
open and due decisions of priority now and those that block something.

With `key` it returns the whole decision with its history. Every answer stays within the
50,000 characters Claude Code keeps inline ([result size](../src/result_size.py)): a listing
drops its last items and says how many in `omitted`; one decision drops its oldest history
entries, then its oldest comments (`omitted: {history, comments}`), and only then halves its
longest texts, naming them in `cut`.

Both tools resolve the workspace exactly as the work-map tools do: over HTTP the workspace
registered for the connection decides, and over stdio the client's MCP roots. A `workspace`
argument outside that grant is refused by `decision_update` with `workspace_mismatch`, and
nothing is written; `decision_view` answers for the registered workspace and says what it
did not follow in `workspace_note` ([workspace targeting](routing_flow.md)).

## The store

One JSON line per event in `<workspace>/data/decisions/decisions.jsonl`: the directory is
0700 and holds a `.gitignore` with `*`, the file is 0600, and both are opened without
following a link. Writers go only through [src/safe_store.py](../src/safe_store.py), under an
exclusive lock on the file, and append; nothing is rewritten or deleted. Above 8 MiB the store
refuses new events with `store_full`; archive the file by hand to start a new queue.

Each event carries the format version `v`, its kind `op` (`ask`, `withdraw`, `answer`,
`defer`, `comment` or `reopen`; an accepted recommendation and an answer from the chat are
answers), the decision's `id` and `key`, its UTC time `at`, an event id `event`, and the
`batch`, `seq` and `of` that tie the events of one call together. The state is folded from
the events on every read and never stored; a fold cache keyed on the file's device, inode,
size and modification time makes a read of an unchanged queue one `stat`.

The fold holds every line to the rules its writers follow. A line that does not parse, does
not come from a writer (another format version, an id that is not its key's, a field no
normaliser would leave as it is) or breaks an event's rules is skipped, and so is the rest of
its batch: a write torn part-way, a batch whose first lines were lost and one holding a
refused event apply none of their events.

## Import and list from the command line

```bash
python -m src.decisions import questions.json --workspace /absolute/path/to/repo
python -m src.decisions list --workspace /absolute/path/to/repo
```

`import` reads a JSON array of ask operations (each an object whose `op` is `ask` or left
out), applies them all or none, up to 1,000 in one write, and prints how many decisions it
created, revised and left unchanged. Any other operation is refused, the web UI's with
`ui_only`. `list` prints the open decisions, the due ones included, one line each, in the
order `decision_view` lists them. Both work on the store directly and need no daemon; the
workspace is the absolute path of an existing directory.

## The Decisions tab

The Decisions tab of the [web UI](shared-mcp-daemon.md#flow-editor) (`/ui`, after Work map)
shows the queues of every registered repository in the place of the list and the item. Its
header counts the open decisions, those of priority now and those that block something, and
holds a search box (every word in the title, key, question, group or context), a status
filter (open, answered, deferred, withdrawn, all) and a group filter. The decisions come in
collapsible sections, one per group (and per repository when more than one has decisions),
priority now first, then those that block something, then the oldest.

A card shows the title, the group, the priority, its age and source, the question with its
line breaks, the context (folded when long), the options as radio choices with their
details, the recommended option marked **Recommended** with the recommendation and who
recommends it, the links (only `https://` and `claude://` ones become links, opened apart
from the page; anything else is shown as text), what it blocks, and what it depends on: a key
the listing holds is a button that scrolls to that card. Every text a session wrote is set as
text, never as markup.

- **Answer** sends the chosen option and an optional note; a decision without options takes
  its answer as text.
- **Own answer** sends a free text in place of the options.
- **Defer** takes a date, at most 90 days ahead: the decision falls due again at nine in the
  morning of that day, local time. **Comment** adds a comment for the session that asked.
- An answered card shows the answer, with a **from chat** badge and the user's words when it
  was recorded from the chat, and **Reopen**.
- **Accept recommendations** in a group's heading opens a confirmation in the page listing
  exactly the decisions it will answer (the open or due ones with a recommended option) and
  answers them all or none. The page never uses the browser's alert, confirm or prompt.

When a decision changed after the page showed it (a session revised it, or recorded an answer
from the chat), the server refuses the action with a revision conflict: the card says so and
is read again as it is now. The tab polls every 15 seconds; a poll that finds a decision
unchanged keeps its card, and whatever is typed in it. At the bottom, the read-only **Also
waiting for you** strip counts, per repository, the nodes of its open work maps that need
attention and links to the Work map tab. The tab works at a width of about 400 pixels.

## Web UI routes

The daemon serves the queues of the workspaces in its registry to the web UI
([src/daemon/decisions_ui.py](../src/daemon/decisions_ui.py)), addressed by the registry's
workspace id and never by a path from the request:

| Route | What it does |
|---|---|
| `GET /ui/api/decisions/list?status=` | Per registered workspace that has a queue, its id and display name, the decisions the status shows (`open` by default, with the due ones) as cards (every field but the history) in the queue's order, up to 200, and counts by status and by group; beside them `waiting`, the Also waiting strip: per registered workspace, how many nodes of its open work maps need attention, counts only |
| `GET /ui/api/decisions/one?workspace=&id=` | One decision with its history |
| `POST /ui/api/decisions/act` | `{workspace, id, action, option?, text?, until?, revision}`, `action` being `answer`, `defer`, `comment` or `reopen` |
| `POST /ui/api/decisions/batch` | `{workspace, action: accept_recommended, items: [{id, revision}]}`, all or none |

They sit behind the UI session like every other route of the page. The reads need the
page's `X-Agents-UI` header, as the History and Work map tabs' do, and are not activity, so
an open tab never holds back an automatic update. The writes need a matching `Origin` and
the header, as every mutation of the page does, and count as activity. A revision that is no
longer the decision's answers 409 with `stale_revision`, any other refusal 400 with its code
(404 for an unknown decision, 507 for a full queue, 500 for one the store refuses to open). The
routes read and write on two threads of their own, fold each queue once per change, and name no
path in an answer.

## Sources

[src/decisions/](../src/decisions/) (`validation.py` the fields and operations, `fold.py` the
fold and the views, `store.py` the file, `__main__.py` the command line),
[src/server.py](../src/server.py) (`decision_update`, `decision_view`),
[src/daemon/decisions_ui.py](../src/daemon/decisions_ui.py) (the routes),
[src/daemon/flows_ui.html](../src/daemon/flows_ui.html) (the tab), and the tests
`tests/test_decisions_store.py`, `tests/test_decisions_tools.py`,
`tests/test_decisions_ui.py` and the `decisions*` scenarios of `tests/test_flows_ui_page.py`.

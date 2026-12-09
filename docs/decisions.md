# Decision queue

A question that needs the user's decision, with options, a recommendation and the links and
context the user needs to answer it, goes into the workspace's decision queue instead of
scrolling away in a chat. Agents ask, read the answers and record what happened afterwards
through two MCP tools, `decision_update` and `decision_view`; the user answers in the
Decisions tab of the daemon's local web UI; and `python -m src.decisions` imports a prepared
list of questions, checks the log and exports what can be shared. The queue is per workspace,
append-only and local: nothing in it leaves the machine unless the user exports it.

When a question needs the user's decision and has options or context, an agent puts it in
the queue (with its options, a recommendation and links) and names it in its chat answer.
It reads the answer with `decision_view`. When the user answers in the chat instead, the
agent records that answer with `answer_from_chat` and the user's own words, verbatim; the
answer is then marked as given in the chat everywhere it is shown. When an agent sees what
a decision led to, it records an `outcome`.

The log is a tamper-evident hash chain: every event's header names the hash of the header
before it and commits to the event's private body, so a change anywhere is found. Once the
user enrolls a passkey, their answers are signed with it (Touch ID), so an answer in the
log proves the person answered and not a process that drove the web UI. Every decision
starts closed; the user can open one, once and for good, and an export then shares its
bodies beside the headers of everything else. The exact format is the
[decision log specification](decisions-spec/0000-core.md).

## A decision

A decision is addressed by its **key**: 1 to 120 characters of `a-z`, `0-9` and
`. _ : / -`, trimmed and lower-cased, such as `processes.tiers` or `release/2026.12:port`.
Asking again under the same key revises the same decision. Its **id**, which the web UI
uses, is 32 hexadecimal characters: 16 random bytes made at its first ask, never derived
from the key, so a header that names the id does not confirm a guessed key.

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
| `follows_from` | 0 to 20 decision keys | Decisions this one follows from; neither repeated nor the decision itself. Each of those shows this one in its `led_to` |
| `links` | 0 to 20 items `{label, url}`: `label` 1 to 120; `url` 1 to 500 | `url` starts with `https://` or `claude://` and holds no whitespace, control character, quote, angle bracket or backslash, else `invalid_link` |
| `source` | `{thread?, agent?, flow?}`, each 0 to 80 characters | Where the question came from |

Plain text refuses control characters other than tabs and line breaks. One-line fields have
every run of whitespace turned into one space. Every operation of `decision_update` may also
carry `ext`, an object of at most 16 members named `<addendum id>/<name>` (four digits other
than `0000`, a slash, then `a-z`, `0-9`, `. _ -`) whose canonical JSON is at most 4,096
bytes. It is kept and returned untouched; only an addendum of the specification gives it a
meaning.

The queue derives the rest: `status` (`open`, `answered`, `deferred` or `withdrawn`),
`revision` (the number of the decision's events), `created_at` and `updated_at`, `answer`,
`deferred_until`, `due` (deferred and that time has passed: a due decision is listed with
the open ones), `review_due` (below), `visibility` (`closed` or `open`) and `opened_at`,
`led_to` (the keys of the decisions whose `follows_from` names this one, computed on every
read), `comments` (`[{text, at}]`), `outcomes`, `ext` (the members every event's `ext` set,
the later ones replacing the earlier), `needs_newer_reader` (below) and `history`, the
decision's events, oldest first, each with its `kind`, `at` and `seq`; an ask's entry names
the fields it set.

An `answer` is `{option, text, by, at, signer, followed_recommendation}`, plus `confidence`,
`expected` and `review_at` when the user gave them, and for a chat answer `quote` and
`recorded_by`. `by` is `ui` or `chat`; `signer` is the key id of the passkey that signed it,
or null; `followed_recommendation` is true or false, or null when nothing was recommended.

## Operations

`decision_update` takes 1 to 50 operations. They are checked in order, each against the
state the ones before it leave, and written together or not at all. An optional `revision`
makes an operation optimistic: it is the decision's revision as the caller read it, and
another one is refused with `stale_revision`. An ask names the fields of the table above at
the top level of the operation, beside `op` and `key`, so a file of asks of the shape
`{op: ask, key, title, question, context, options, recommended, recommendation,
recommended_by, group, priority, blocks, depends_on, follows_from, links, source, ext}`
imports as it is.

| Operation | Who | What it does |
|---|---|---|
| `ask {key, title?, question?, …, revision?, ext?}` | an agent, the import | Creates a decision (`title` and `question` required) or revises an open or deferred one: the fields it names replace the stored ones, and its status, deferral and comments stay. An ask that changes nothing writes nothing (`unchanged`). Asking on an answered or withdrawn decision is refused with `decision_closed` |
| `withdraw {key, reason?, revision?, ext?}` | an agent | Withdraws an open or deferred decision; `reason` 0 to 500 characters |
| `answer_from_chat {key, option? or text?, quote, recorded_by, revision?, ext?}` | an agent | Records the answer the user gave in the chat: `quote` 1 to 1000 characters, the user's words verbatim, and `recorded_by` 1 to 80, the session or agent recording it, are required. The answer is marked `by: chat` and is never signed |
| `outcome {key, verdict, note?, links?, agent, revision?, ext?}` | an agent | Records what an answered decision led to, as an agent saw it: `verdict` `better`, `as_expected`, `worse`, `mixed` or `unclear`; `note` 0 to 2000 characters; `links` 0 to 10, `https://` and `claude://` only; `agent` 1 to 80 characters names who saw it |
| `answer {option? and/or text?, confidence?, expected?, review_at?, reveal?, revision}` | the web UI | The user's answer: an option of the decision, a text of 1 to 2000 characters, or both. `confidence` 50 to 100 (how sure, in percent, that the option is right), `expected` 0 to 1000 characters (what the user expects to happen), `review_at` a UTC date after today and at most 730 days ahead (when to look at the consequences), `reveal: true` (Publish open) also opens the decision in the same write |
| `defer {until, revision}` | the web UI | Defers the decision to a UTC ISO time in the future, at most 90 days ahead |
| `comment {text, revision}` | the web UI | A comment of 1 to 2000 characters, on a decision in any status |
| `reopen {revision}` | the web UI | An answered decision goes back to open; the earlier answer stays in its history |
| `accept_recommended` over listed ids | the web UI | Answers each listed decision with its recommended option; each must be open, or deferred and due, and have one; all or none |
| `outcome {verdict, note?, links?, revision}` | the web UI | The user's outcome of an answered decision |
| `reveal {revision}` | the web UI | Opens the decision, once and for good (below) |

An answer needs an option of that decision or a non-empty text, or both. The web UI's
operations are refused from `decision_update` and from the import with `ui_only`: an agent
cannot answer, defer, comment on, reopen or open a decision for the user. Unknown
operations are refused.

Refusals carry a code and a message that names the field and never repeats the caller's
text: `invalid_request` (a shape or a limit), `invalid_link`, `unknown_option` (an answer's
option or the recommended key names no option of the decision), `unknown_decision`,
`stale_revision`, `decision_closed`, `invalid_transition` (reopening a decision that is not
answered, accepting one that is deferred and not due or has no recommendation, an outcome
of a decision that is not answered), `ui_only`, `already_open`, `signature_required`,
`content_changed`, `statement_mismatch`, `chain_broken`, `needs_newer_reader`,
`addendum_conflict`, `store_full` and `unsafe_store`; the tools add the workspace codes
below.

`decision_update` answers `{status, results: [{key, id, revision, status, change}],
workspace}`: `status` is `applied`, or `unchanged` when nothing was written, and each
result's `change` is `created`, `revised`, `unchanged`, `withdrawn`, `answered` or
`outcome`; the web UI's actions also answer `commented`, `deferred`, `reopened` and
`opened`.

## Signed answers

The daemon signs a browser of its own OS user in to the web UI without a code, so any
process of that user can drive the UI's routes: a press of a button there does not prove
the owner pressed it. A WebAuthn passkey with user verification does. Once a passkey is
enrolled, the user's answers, accepted recommendations, outcomes and openings in the web UI
are signed with it, and an unsigned one is refused with `signature_required`; without one,
they are taken and marked unsigned, and the tab invites the user to enroll. Answers an agent
records from the chat are never signed and stay marked as from the chat. Agents and the MCP
tools never sign and never answer as the web UI.

- **Enrollment.** At `http://localhost:<daemon port>/ui`, the Decisions tab asks for a name
  for the passkey (`owner` by default) and creates an ES256 passkey for the relying party
  `localhost` with user verification required. The daemon checks the registration (its
  type, challenge, origin, relying party, user presence and verification, the algorithm and
  the P-256 key) and keeps the signer, `{key_id, credential_id, public_key_spki, label,
  created_at, sign_count}`, in `decision_signers.json` of its private state directory
  (0600, replaced atomically), never in a workspace. The key id is the first 16 hexadecimal
  characters of the SHA-256 of the public key. One passkey is enrolled through the page;
  while one is, another is refused with `signer_enrolled`.
- **Signing.** The page asks for the statement of the action and its challenge, the user
  touches the sensor, and the assertion goes with the action. The statement names the
  workspace (the digest of its registry id), each decision's key, revision and the hash of
  its question as shown, the answer, the log's head, the server's time and a nonce; the
  challenge is the SHA-256 of its canonical bytes. A challenge is single use, lives two
  minutes and belongs to the UI session that asked for it. The daemon checks the assertion
  (the challenge, its type and the origin `http://localhost:<port>`, the relying party, user
  presence and verification, a signature counter that increases when it is not zero, and the
  ECDSA P-256 signature with the enrolled key), then that each decision still has the content
  (`content_changed`) and the revision (`stale_revision`) the statement names, and writes.
  A batch is one statement and one touch.
- **In the log.** A signed event's header holds the public signature material and its body
  the statement, so each log verifies alone: the first time a key signs in a workspace, a
  `signer` event with its public key goes into that workspace's log. `python -m
  src.decisions verify` checks every signature again.

WebAuthn refuses IP addresses, so a page at `http://127.0.0.1:<port>/ui` cannot sign: the
tab says so and links to the same page at `localhost`, where the daemon's sign-in works the
same way. A process of the same OS user can still write the signer file or enroll the
first passkey before the user does, so the key id each signed answer shows is what the user
compares with their own passkey's.

## Outcomes and reviews

An outcome records what an answered decision led to: a verdict, a note and links. Agents
record the consequences they observe with `decision_update` (`by: agent`, naming the
agent); the user records theirs in the Decisions tab (`by: ui`, signed once a passkey is
enrolled). A decision gathers any number of outcomes over time.

An answered decision whose `review_at` date has come (its first second, UTC) and that has no
outcome recorded on or after that date is **due for a review**: `review_due` is true,
`decision_view` lists it with `status: review_due`, and the Decisions tab shows it at the
top under **Review consequences**. An outcome recorded on or after the date ends the review;
reopening the decision takes its answer, and the date, away.

The **stats** count, per signer key id (`unsigned` for the web UI's unsigned answers, `chat`
for those recorded from the chat), the answered decisions, how many followed the
recommendation (`followed`, `overridden`, `no_recommendation`, and `followed_share`), the
verdict of each decision's latest outcome split the same way, and the calibration: among
the answers that gave a confidence and have an outcome, the mean confidence beside the share
of `better` or `as_expected` verdicts. They hold counts only, never a text, so the answers of
different people can be compared later.

## Closed and open decisions

Every decision starts **closed**: its header can be shared, its body cannot. Only the user
can **open** a decision, only from the Decisions tab, with **Open this decision**, whose
confirmation in the page says that it cannot be undone, or with **Publish open** in the
answer form, which writes the answer and the opening together, all or nothing. Once a
passkey is enrolled, an opening is signed like an answer. Opening is irreversible: a second
opening is refused with `already_open`, and nothing makes a decision closed again. It covers
the whole decision: every earlier and later event of it may then be shared, and anyone can
check those bodies against the headers. Signer and spec events are always open.

The **export** writes the shareable projection: every header, and the body and salt only of
the open decisions' events and of the signer and spec events. A closed decision's key,
question and answer appear nowhere in it, and a statement shows the other decisions of a
signed batch only as the digests of their items. An export made after a decision was opened
has the same headers as one made before, so the bodies it adds verify against the headers
shared first. `verify --shared` checks an export alone.

## Reading the queue

`decision_view` without a key lists compact items: key, id, title, group, priority, status,
due, review_due, visibility, recommended, `answer {option, by, at, signer}` when answered,
`outcomes` (how many), `updated_at` and `blocks` (the number of items it blocks). They come
priority `now` first, then the decisions that block something, then the oldest. `status`
is `open` (the default, which includes the deferred decisions now due), `answered`,
`deferred`, `withdrawn`, `review_due` or `all`; `group` keeps one group; `since`, an ISO
time (a date is its first second, a time without an offset is UTC), lists the decisions
answered since then; `limit` is 1 to 100, 30 by default. The answer also carries `total`,
the number of matching decisions, and `counts` for the whole queue: by status, with `open`
counting the due ones, plus `due`, `now` and `blocking`, which count the open and due
decisions of priority now and those that block something, `review_due`, and `closed` and
`opened`, each decision's visibility.

With `key` it returns the whole decision with its history, outcomes, `follows_from` and
`led_to`. With `mode: stats` it returns the stats per signer and the counts. Every answer
carries `chain_head {seq, hash}`, the log's head, and `integrity`: `{ok: true}`, or
`{ok: false, seq, reason, error}` when the log fails its check (below). Every answer stays
within the 50,000 characters Claude Code keeps inline ([result size](../src/result_size.py)):
a listing drops its last items and says how many in `omitted`; one decision drops its oldest
history entries, then its oldest comments and outcomes (`omitted: {history, comments,
outcomes}`), and only then halves its longest texts, naming them in `cut`.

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

A line is `{header, body, salt}`. The header holds the event's `seq`, `prev` (the hash of the
header before it), `at`, `kind`, the decision's `uid`, its `visibility`, the commitment to the
body, the public signature material of a signed event, the addenda it `uses`, and the `batch`
and `of` that tie the events of one call together; the body holds everything else, with a
fresh 32-byte salt ([specification](decisions-spec/0000-core.md)). A log opens with the `spec`
event of the core specification. The state is folded from the verified events on every read
and never stored; a fold cache keyed on the file's device, inode, size and modification time
makes a read of an unchanged queue one `stat`.

The fold checks the whole chain: each header's link to the one before it, each body against
its commitment, every signer and signature, and the statement each signature covers. A line
that does not parse is a write that was torn and is skipped; a write torn part-way applies
none of its events, and the next write goes on after the events that are whole. An event the
writers would refuse (a field no normaliser leaves as it is, a transition the rules forbid)
is not applied, and neither is the rest of its write.

When the chain fails its check, at the first event that does not hold, reads still work and
show the state the events before it made, with `integrity: {ok: false, seq, reason}` in
`decision_view`, a banner in the Decisions tab and the failure in `verify`; every write is
refused with `chain_broken`. Recovery is by hand: run `python -m src.decisions verify
--workspace <path> --events` to see the failing event, then move
`data/decisions/decisions.jsonl` aside, which keeps it as evidence and starts an empty queue,
or, when only the end of the file was damaged by a write that stopped part-way, cut the file
after the last event that verifies. Nothing in the queue's code rewrites the file.

## Extending the format

The format grows by appending to its [specification](decisions-spec/), never by migrating a
log. `0000-core.md` is the core; an extension is a new numbered addendum that only adds, and
`ADDENDA` in [src/decisions/spec.py](../src/decisions/spec.py) pins each addendum's file by
its SHA-256, which a test holds. The first write that relies on an addendum adds its `spec`
event to the log, in the same write, and every header names the addenda it `uses`, so the
chain says from which event which rules apply. A reader keeps working across extensions: it
hashes header fields it does not know as written, lists events of kinds it does not know
without letting them change the state, passes `ext` through, and marks a decision
`needs_newer_reader` when an event it cannot read says it is `critical`; a writer of this
version then refuses to act on that decision. Every hash names its algorithm (`sha256:…`),
so a later addendum can add another one for new events.

## Import, list, verify and export from the command line

```bash
python -m src.decisions import questions.json --workspace /absolute/path/to/repo
python -m src.decisions list --workspace /absolute/path/to/repo
python -m src.decisions verify --workspace /absolute/path/to/repo [--events]
python -m src.decisions export --workspace /absolute/path/to/repo --out shared.jsonl
python -m src.decisions verify --shared shared.jsonl [--events]
```

`import` reads a JSON array of ask operations (each an object whose `op` is `ask` or left
out), applies them all or none, up to 1,000 in one write, and prints how many decisions it
created, revised and left unchanged. Any other operation is refused, the web UI's with
`ui_only`. `list` prints the open decisions, the due ones included, one line each, in the
order `decision_view` lists them. `verify` checks the chain, every body against its
commitment, every signer and signature, and each statement against its event and the
decision it was signed for; it prints the log's head, its signers and addenda, the signed
answers, the unsigned answers from the web UI, the answers from chat, the outcomes, the
openings and the unknown events, with `--events` one line per event, and the failure with
its seq, and it exits 1 on a failure. `export` writes the shareable projection to a new file
(it never overwrites one) and refuses a log that fails its check; `verify --shared` checks
such a file alone: the chain, the commitments of the bodies it holds and every signature.
All of them work on the store directly and need no daemon; the workspace is the absolute
path of an existing directory.

## The Decisions tab

The Decisions tab of the [web UI](shared-mcp-daemon.md#flow-editor) (`/ui`, after Work map,
or `/ui#decisions`) shows the queues of every registered repository in the place of the list
and the item. Its header counts the open decisions, those of priority now and those that
block something, and holds a search box (every word in the title, key, question, group or
context), a status filter (open, answered, deferred, withdrawn, review due, all), a group
filter and a visibility filter (closed and open, closed, open). The decisions come in
collapsible sections, one per group (and per repository when more than one has decisions),
priority now first, then those that block something, then the oldest.

Under the header, the signing panel says how answers are signed: at `localhost` without a
passkey it invites the user to enroll one, with the name it will carry; with one it names
the passkey and its key id; at `127.0.0.1` it says **Open at localhost to sign** and links
there. A banner names a log that fails its check. **Review consequences** lists the answered
decisions due for a review, each with its answer, its earlier outcomes and a form for the
outcome. Below the sections, **Answers and outcomes** shows the stats per repository and
signer, counts only, and the footer shows each log's head.

A card shows the title, the priority, its status, a **Closed** or **Open** badge, the group,
its age and source, the question with its line breaks, the context (folded when long), the
options as radio choices with their details, the recommended option marked **Recommended**
with the recommendation and who recommends it, the links (only `https://` and `claude://`
ones become links, opened apart from the page; anything else is shown as text), what it
blocks, and what it depends on, follows from and led to: a key the listing holds is a button
that scrolls to that card. Every text a session wrote is set as text, never as markup.

- **Answer** sends the chosen option and an optional note; a decision without options takes
  its answer as text. **Confidence, expectation, review date** opens the optional fields, and
  **Publish open**, on a closed decision, opens it with the answer.
- **Own answer** sends a free text in place of the options.
- **Defer** takes a date, at most 90 days ahead: the decision falls due again at nine in the
  morning of that day, local time. **Comment** adds a comment for the session that asked.
- An answered card shows the answer, marked **Signed** with the passkey that signed it,
  **Unsigned**, or **from chat** with the user's words, then its confidence, review date and
  expectation, its outcomes, **Reopen** and **Add outcome**.
- **Open this decision** opens a confirmation in the page that says the opening shares the
  whole decision and cannot be undone, and opens it only when confirmed.
- **Accept recommendations** in a group's heading opens a confirmation in the page listing
  exactly the decisions it will answer (the open or due ones with a recommended option) and
  answers them all or none, with one touch of the passkey when one is enrolled.

The page never uses the browser's alert, confirm or prompt. With a passkey enrolled, an
action that signs asks for Touch ID; a cancelled prompt saves nothing and the card says so,
and at `127.0.0.1` the server's `signature_required` is shown with the link to `localhost`.
When a decision changed after the page showed it (a session revised it, or recorded an
answer from the chat), the server refuses the action with a revision conflict: the card says
so and is read again as it is now. A decision marked `needs_newer_reader` takes no action.
The tab polls every 15 seconds; a poll that finds a decision unchanged keeps its card, and
whatever is typed in it. At the bottom, the read-only **Also waiting for you** strip counts,
per repository, the nodes of its open work maps that need attention and links to the Work
map tab. The tab works at a width of about 400 pixels.

## Web UI routes

The daemon serves the queues of the workspaces in its registry to the web UI
([src/daemon/decisions_ui.py](../src/daemon/decisions_ui.py)), addressed by the registry's
workspace id and never by a path from the request:

| Route | What it does |
|---|---|
| `GET /ui/api/decisions/list?status=` | Per registered workspace that has a queue, its id and display name, the decisions the status shows (`open` by default, with the due ones; or `answered`, `deferred`, `withdrawn`, `review_due`, `all`) as cards (every field but the history) in the queue's order, up to 200, counts by status and by group, `review` (the cards due for a review), `stats`, `chain_head` and `integrity`; beside them `waiting`, the Also waiting strip (how many nodes of each workspace's open work maps need attention, counts only), and `signing` (`enrolled`, the signers' key ids, labels and enrollment times, `rp_id` and the `origin` a passkey signs at) |
| `GET /ui/api/decisions/one?workspace=&id=` | One decision with its history |
| `POST /ui/api/decisions/act` | `{workspace, id, action, …, revision, signed?}`, `action` being `answer` (`option`, `text`, `confidence`, `expected`, `review_at`, `reveal`), `defer` (`until`), `comment` (`text`), `reopen`, `outcome` (`verdict`, `note`, `links`) or `reveal` |
| `POST /ui/api/decisions/batch` | `{workspace, action: accept_recommended, items: [{id, revision}], signed?}`, all or none |
| `GET /ui/api/decisions/enroll-challenge` | A registration challenge for this session: `{challenge_id, challenge, rp, user_id, algorithms, timeout, origin}`; `signer_enrolled` while a passkey is enrolled |
| `POST /ui/api/decisions/enroll` | `{challenge_id, label, credential_id, public_key, public_key_algorithm, client_data_json, authenticator_data}` from `navigator.credentials.create` |
| `POST /ui/api/decisions/sign-challenge` | The body the action will send (`act`'s or `batch`'s, without `signed`), for `answer`, `accept_recommended`, `outcome` or `reveal`: answers `{challenge_id, challenge, statement, rp_id, allow_credentials, timeout}`, the challenge being the SHA-256 of the statement's canonical bytes; `no_signer` without an enrolled passkey |

`signed` is `{challenge_id, credential_id, authenticator_data, client_data_json, signature}`,
base64url without padding as `navigator.credentials.get` returned them; the action must be
the one the challenge was given for (`statement_mismatch`). Challenges are kept in memory
only, single use (`challenge_used`), two minutes (`challenge_expired`) and per UI session
(another session's is `challenge_unknown`); a failed check of an assertion or a registration
is `signature_invalid`, naming the check.

They sit behind the UI session like every other route of the page. The reads need the
page's `X-Agents-UI` header, as the History and Work map tabs' do, and are not activity, so
an open tab never holds back an automatic update. The writes need a matching `Origin` and
the header, as every mutation of the page does, and count as activity. A revision that is no
longer the decision's answers 409 with `stale_revision`, and a question that changed after it
was signed 409 with `content_changed`; `already_open`, `chain_broken`, `needs_newer_reader`,
`signer_enrolled` and `no_signer` answer 409, `signature_required` 403, an unknown decision
404, a full queue 507, a store the safe-file helpers refuse 500, and any other refusal 400
with its code. The routes read and write on two threads of their own, fold each queue once
per change, and name no path in an answer.

## Sources

[src/decisions/](../src/decisions/) (`validation.py` the fields and operations, `canonical.py`
canonical JSON and digests, `chain.py` the header checks and the chain, `webauthn.py` the
passkey checks, `statement.py` the signed statements, `spec.py` the pinned addenda,
`fold.py` the fold and the views, `store.py` the file and the export, `signers.py` the
enrolled passkeys, `__main__.py` the command line), [src/server.py](../src/server.py)
(`decision_update`, `decision_view`), [src/daemon/decisions_ui.py](../src/daemon/decisions_ui.py)
(the routes), [src/daemon/flows_ui.html](../src/daemon/flows_ui.html) (the tab), the
[specification](decisions-spec/0000-core.md), and the tests `tests/test_decisions_store.py`,
`tests/test_decisions_chain.py`, `tests/test_decisions_signing.py`,
`tests/test_decisions_quality.py`, `tests/test_decisions_tools.py`,
`tests/test_decisions_ui.py` and the `decisions*` scenarios of `tests/test_flows_ui_page.py`.

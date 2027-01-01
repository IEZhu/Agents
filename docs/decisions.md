# Decision queue

A question that needs the user's decision, with options, a recommendation and the links and
context the user needs to answer it, goes into the workspace's decision queue instead of
scrolling away in a chat. Agents ask, read the answers and record what happened afterwards
through two MCP tools, `decision_update` and `decision_view`; the user answers in the
Decisions tab of the daemon's local web UI; and `python -m src.decisions` imports a prepared
list of questions, checks the log and exports what can be shared. The queue is per workspace,
append-only and stored locally: the store sends nothing anywhere, and an export shares only
what the user opened. What `decision_view` answers goes to the MCP client that called it,
which handles it as it handles any tool result: a client that runs a hosted model sends it
there, closed decisions included.

When a question needs the user's decision and has options or context, an agent puts it in
the queue (with its options, a recommendation and links) and names it in its chat answer.
It reads the answer with `decision_view`. When the user answers in the chat instead, the
agent records that answer with `answer_from_chat` and the user's own words, verbatim; the
answer is then marked as given in the chat everywhere it is shown. When an agent sees what
a decision led to, it records an `outcome`.

The log is a tamper-evident hash chain: every event's header names the hash of the header
before it and commits to the event's private body, so a change to an event is found by
every later link. A rewritten and re-linked tail verifies on its own: what catches it is a
head noted earlier (the daemon notes the newest head it read or wrote of each log and warns
when the log no longer holds it, below, The store), or a later signature of the owner's
passkey over a head that the rewrite changed. Once the user enrolls a passkey, their answers are signed
with it (Touch ID), so an answer in the log proves the person answered and not a process
that drove the web UI. Every decision starts closed; the user can open one, once and for
good, and an export then shares the entries the opening named, signed with the passkey,
beside the headers of everything else. The exact format is the
[decision log specification](decisions-spec/0000-core.md).

## A decision

A decision is addressed by its **key**: 1 to 120 characters of `a-z`, `0-9` and
`. _ : / -`, trimmed and lower-cased, such as `processes.tiers` or `release/2026.12:port`.
Asking again under the same key revises the same decision. Its **id**, which the web UI
uses, is 32 hexadecimal characters: 16 random bytes made at its first ask, never derived
from the key, so a header that names the id does not confirm a guessed key.

| Field | Meaning |
|---|---|
| `title` | What is to be decided, one line |
| `question` | The question itself, plain text with its line breaks |
| `context` | Background the user needs, plain text |
| `options` | The choices `{key, label, detail?}`, keys unique; none means a free-text answer |
| `recommended` | The option the asker recommends, or null; it must name one of the options |
| `recommendation` | Why that option |
| `recommended_by` | Who recommends it |
| `group` | A heading such as `Processes` |
| `priority` | How soon an answer is needed: `now`, `soon` (the default) or `later` |
| `blocks` | What waits on the decision, such as `IEZhu/Agents#899` |
| `depends_on` | Decision keys to take first; neither repeated nor the decision itself |
| `follows_from` | Decision keys this one follows from; neither repeated nor the decision itself. Each of those shows this one in its `led_to` |
| `links` | `{label, url}`, `url` starting with `https://` or `claude://` (else `invalid_link`) |
| `source` | `{thread?, agent?, flow?}`: where the question came from |

The limit of every field and the normaliser that holds it (what a one-line text and a text
keep, and what whitespace, a control character and a format character are) decide which
events of the log apply, so they are part of the log's format: they are in [The fold's
rules](decisions-spec/0000-core.md#the-folds-rules) of the core specification, which a test
holds the code to, and a later version widens one only through an addendum. In short: the
only whitespace a plain text keeps is the space and the line feed. It refuses a tab, every
other space of Unicode (a no-break space, an ideographic space and the like), a line or
paragraph separator and every control character but the line feed; it removes the spaces
before a line break and at either end, turns a run of spaces inside a line into one (the
spaces that begin a line, its indentation, stay, up to 12; more is refused) and a run of
empty lines into one, so no space hangs unseen at the end of a line. A one-line field
refuses the same spaces and has every other run of whitespace turned into one space. No text
holds a format character (a zero-width space, a direction override and the like), a
character that draws nothing (a variation selector, a Hangul filler, a reserved
default-ignorable code point: the core's table of Unicode 17.0's
Default_Ignorable_Code_Point) or a blank code point that draws no ink (U+2800 BRAILLE
PATTERN BLANK, U+303F, U+13441 and U+13442, U+16FE4, U+1D159, and U+FFFC OBJECT REPLACEMENT
CHARACTER, which the system font of a Mac draws as nothing), except the two emoji
presentation selectors, U+FE0E and U+FE0F, which every text drops so an emoji still works.
Nor does a text hold an overlay mark (U+0334 to U+0338 and the others the core lists:
Unicode 17.0's Canonical_Combining_Class 1), which draws over the character before it, whose
ink can cover it, or more than three combining marks in a row (the core's table of Unicode
17.0's categories Mn and Me), which can draw over one another. A link's `url` holds
printable ASCII only, so a writer percent-encodes an address that is not ASCII. Every
operation of `decision_update` may also carry `ext`, an object of at most 16 members named
`<addendum id>/<name>` (four digits other than `0000`, a slash, then `a-z`, `0-9`, `. _ -`)
whose canonical JSON is at most 4,096 bytes and which nests at most 30 levels (29 in a
signed statement or item); every string in it, member names included, holds no character
that draws nothing or no ink, no control, format, line or paragraph separator character, no
tab, no space but U+0020, no overlay mark, no more than three combining marks in a row, and
no space at either end or beside another, refused rather than dropped or normalised. It is
kept and returned untouched; only an addendum of the specification gives it a meaning.

The queue derives the rest: `status` (`open`, `answered`, `deferred` or `withdrawn`),
`revision` (the number of the decision's events in writes that applied, of any kind, so
every version counts it alike), `content_hash` (the digest of the question
as it is now) and `entries_hash` (the digest of the list of the header hashes of its
applied events), which the web UI sends back with an action, `created_at` and `updated_at`,
`answer`, `deferred_until`, `due` (deferred and that time has passed: a due decision is
listed with the open ones), `review_due` (below), `visibility` (`closed` or `open`),
`opened_at` and `opening` (`{at, seq, signer, signer_enrolled}`), `published` (whether an
opening or a publish the enrolled passkey signed shares it), `unpublished` (how many events
of an open decision no export shares yet, below), `pending_keys` (keys the decision named
before those decisions were asked, below), `led_to` (the keys of the decisions whose
`follows_from` names this one, computed on every read), `comments` (`[{text, at, by,
signer, signer_enrolled}]`), `outcomes`, `ext` (the members every event's `ext` set, the
later ones replacing the earlier), `needs_newer_reader` (below) and `history`, the
decision's events, oldest first, each with its `kind`, `at`, `seq`, `signer`,
`signer_enrolled`, `shared` (whether an export shares it), `whole` (whether this version can
show it whole: false for an event of a kind it does not know or one that uses an addendum it
lacks, which an opening leaves out and which stays private) and its own text: an ask's entry
the fields it set with their values (`fields`, the decisions it names by their keys) and
the keys it named before they were asked (`pending_keys`), a withdrawal its `reason`, an
answer, an outcome or a comment its own fields, `ext` as written, and the `ext` its signed
statement holds (`statement_ext`).

An `answer` is `{option, text, by, at, signer, signer_enrolled, followed_recommendation}`,
plus `confidence`, `expected` and `review_at` when the user gave them, and for a chat answer
`quote` and `recorded_by`. `by` is `ui` or `chat`; `signer` is the key id of the passkey
that signed it, or null; `signer_enrolled` is true only when the passkey enrolled in this
installation signed it at an origin it signs at, false when it is unsigned or signed by
another key, and null for a reader that knows no enrolled passkey; `followed_recommendation`
is true or false, or null when nothing was recommended. An outcome carries `signer` and
`signer_enrolled` the same way, and `by: agent` with the agent's name for one an agent saw;
a comment's `by` is `ui`, the Decisions tab.

`depends_on` and `follows_from` are given and shown as keys. The log keeps each as the id of
the decision it names when that decision exists when the ask is written, so an opened
decision never names a closed one by its key; a key no decision has yet is kept as written,
and the card lists it in `pending_keys`, which the opening dialog names before it shares
them.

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
| `ask {key, context, action {tool, input}, …}` | an agent | The same for one exact action about a person: the server writes the title, the question and the options from the call the agent wants to make ([below](#a-decision-about-a-person)). One per update, and not in an import |
| `withdraw {key, reason?, revision?, ext?}` | an agent | Withdraws an open or deferred decision, with an optional reason |
| `answer_from_chat {key, option? or text?, quote, recorded_by, revision?, ext?}` | an agent | Records the answer the user gave in the chat: `quote`, the user's words verbatim, and `recorded_by`, the session or agent recording it, are required. The answer is marked `by: chat` and is never signed |
| `outcome {key, verdict, note?, links?, agent, revision?, ext?}` | an agent | Records what an answered decision led to, as an agent saw it: `verdict` `better`, `as_expected`, `worse`, `mixed` or `unclear`; a note; `https://` and `claude://` links; `agent` names who saw it |
| `answer {option? and/or text?, confidence?, expected?, review_at?, reveal? or publish?, revision}` | the web UI | The user's answer: an option of the decision, a text, or both. `confidence` from 50 to 100 (how sure, in percent, that the option is right), `expected` (what the user expects to happen; left out when empty), `review_at` a UTC date after today and at most 730 days ahead (when to look at the consequences), `reveal: true` (Publish open on a closed decision) also opens the decision in the same write, and `publish: true` (Publish open on an open decision with entries not yet published) also publishes those entries in the same write, each after the page's dialog drew what it shares |
| `defer {until, revision}` | the web UI | Defers the decision to a UTC ISO time in the future, at most 90 days ahead; never signed |
| `comment {text, revision}` | the web UI | A comment, on a decision in any status; signed once a passkey is enrolled |
| `reopen {revision}` | the web UI | An answered decision goes back to open; the earlier answer stays in its history. Signed when the answer it takes away was signed |
| `accept_recommended` over listed ids | the web UI | Answers each listed decision with its recommended option; each must be open, or deferred and due, and have one; all or none |
| `outcome {verdict, note?, links?, revision}` | the web UI | The user's outcome of an answered decision |
| `reveal {revision}` | the web UI | Opens the decision, once and for good (below) |
| `publish {revision}` | the web UI | Shares what was added to an open decision since its opening or its last publish: the entries this version shows whole up to the decision's latest one (below) |

Every operation of the web UI may also name `content_hash`, the digest of the question as
the page showed it, and `entries_hash`, the digest of the decision's applied entries as the
page showed them; a decision that is no longer that one is refused with `content_changed`,
and the page always sends both.

An answer needs an option of that decision or a non-empty text, or both. The web UI's
operations are refused from `decision_update` and from the import with `ui_only`: an agent
cannot answer, defer, comment on, reopen or open a decision for the user. Unknown
operations are refused.

Refusals carry a code and a message that names the field and never repeats the caller's
text: `invalid_request` (a shape or a limit), `action_too_long` (an action a question cannot
show whole), `invalid_link`, `unknown_option` (an answer's
option or the recommended key names no option of the decision), `unknown_decision`,
`stale_revision`, `decision_closed`, `invalid_transition` (reopening a decision that is not
answered, accepting one that is deferred and not due or has no recommendation, an outcome
of a decision that is not answered, publishing one that is closed or has nothing new),
`ui_only`, `already_open`, `signature_required`, `signer_mismatch` (reopening an answer
another key signed), `reference_invalid` (an ask whose reference by key names a decision
that exists, or by id one that does not), `visibility_without_reveal`, `origin_unrecorded`,
`origin_conflict` (below), `content_changed`, `statement_mismatch`, `chain_broken`,
`needs_newer_reader`, `addendum_conflict`, `store_busy` (another process holds the log's
lock longer than ten seconds), `memory_unavailable` (the daemon's memory of the heads it saw
cannot be held for the write, so nothing is written; below, The store), `store_full` and
`unsafe_store`; the tools add the workspace codes below, and the web UI's routes
`head_warning` (below, The store).

`decision_update` answers `{status, results: [{key, id, revision, status, change}],
chain_head?, head_warning?, action?, workspace}`: `status` is `applied`, or `unchanged` when nothing
was written, and each result's `change` is `created`, `revised`, `unchanged`, `withdrawn`,
`answered` or `outcome`; the web UI's actions also answer `commented`, `deferred`,
`reopened`, `opened` and `published`. An applied write answers `chain_head`, the head it
produced, which the daemon remembers (below, The store), and `head_warning` when the log no
longer holds the head the daemon remembered; a write whose head the memory cannot note is
refused with `memory_unavailable` before anything is appended, since the head is noted
before the append.

## Signed answers

The daemon signs a browser of its own OS user in to the web UI without a code, so any
process of that user can drive the UI's routes: a press of a button there does not prove
the owner pressed it. A WebAuthn passkey with user verification does. Once a passkey is
enrolled, the user's answers, accepted recommendations, outcomes, openings, publishes and
comments in the web UI, and a reopening of a signed answer, are signed with it, and an
unsigned one is refused with `signature_required`; so it is once the workspace's log holds a
signer event, even while the signer file is missing. A first enrollment waits for the
unsigned actions that looked before it and lands before any that look after it, so none is
taken unsigned once the passkey is enrolled. A deferral is never signed. Without a
passkey, the actions are taken and marked unsigned, and the tab invites the user to enroll.
Answers an agent records from the chat are never signed and stay marked as from the chat.
Agents and the MCP tools never sign and never answer as the web UI.

A process with the file can write a signer event of its own key into a log, and sign with
it. So a signature says whose it is only beside the passkey enrolled in this installation,
compared by its whole public key (the SHA-256 of its SubjectPublicKeyInfo), never by the
16-character key id alone: the listing, `decision_view` and `verify` say for every signed
event whether that passkey signed it (`signer_enrolled`), and the tab draws any other key's
signature as a warning, **Signed by another key**, never as **Signed**. Every reader of a
log folds the same decisions; what the enrolled passkey decides is only what is shared. An
opening or a publish that passkey did not sign (taken before it was enrolled, written
straight into the file, or signed by another key or a replaced one) opens the decision in
the queue for everyone and shares nothing of it, in a log with a signer event or without
one: the tab shows it as **Open, not yet published with your passkey** and offers
**Publish**, one touch after its dialog. Once a log holds a signer event, an unsigned
answer, outcome, opening, publish or comment from the web UI in it does not apply
(`signature_required`), and `verify` lists it among the writes not applied; a log in which
the passkey has not signed yet holds no signer event, so there an unsigned answer written
straight into the file applies and reads **Unsigned**. A reopening of a signed answer is
signed by the key that signed the answer (`signer_mismatch` otherwise), so another key
never takes the owner's answer away; the owner cannot reopen an answer another key signed
either, and asks the decision again under a new key instead.

- **Enrollment.** At `http://localhost:<daemon port>/ui`, the Decisions tab asks for a name
  for the passkey (`owner` by default) and creates an ES256 passkey for the relying party
  `localhost` with user verification required. The daemon checks the registration (its
  type, challenge, origin, relying party, user presence and verification, the algorithm, the
  P-256 key, only in the uncompressed form, and that this key is the one the authenticator
  data's attested credential carries as an ES256 COSE key; with `attestation: "none"` that
  data is not signed, so the check refuses a key put in place of the passkey's beside it,
  and one that writes the whole registration is the limit below) and keeps the signer,
  `{key_id, credential_id, public_key_spki, label, created_at, sign_count, origins}`, in
  `decision_signers.json` of its private state directory (0600, replaced atomically), never
  in a workspace, and read as its other state files are: without following a link or
  waiting, as a regular file of at most 1 MiB, so a link, a FIFO or another kind of file
  there answers `signers_unreadable` at once, the tab then naming no signer and answers
  staying refused unsigned. `origins` starts with the daemon's origin. The key id is the
  first 16 hexadecimal characters of the SHA-256 of the public key; the tab shows a fingerprint of
  128 bits of the same hash, which is what the user compares with their passkey. One passkey
  is enrolled through the page; while one is, another is refused with `signer_enrolled`, and
  the tab says so when the user's own enrollment meets one.
- **Signing.** The page asks for the statement of the action and its challenge, naming each
  decision's revision, the content hash of its question and the entries hash of its applied
  entries as the card shows them, and the directory the listing named for the entry the card
  was drawn from; a decision that changed since, or another directory that took the
  workspace's path since, even with the same log, is refused with `content_changed` before
  the user is asked to touch anything, and so is a log whose signer
  event for the passkey records another address than the one it was enrolled at
  (`origin_conflict`: only mending the log by hand helps, below), and so is a log that no
  longer holds the head the daemon remembers of it, or whose head memory cannot be used
  (`head_warning`: the next signature would vouch for a tail the daemon cannot tell from a
  rewritten one, below, The store). The user touches the sensor, and the assertion goes with
  the action. The statement names the workspace (the
  digest of its registry id), each decision's key, revision and the hash of its question as
  shown, the answer, the entries an opening or a publish shares (by their header hashes),
  the log's head, the server's time and a nonce; the challenge is the SHA-256 of its
  canonical bytes, and every event the write records takes the statement's time. A challenge is
  single use, lives two minutes and belongs to the UI session that asked for it; a session
  keeps its own newest few, and no session's challenges push out another's. It is taken only
  in the directory it was given for: another that took the workspace's path since, even with
  the same log, is refused (`statement_mismatch`) and nothing is written. The daemon
  checks the assertion (the challenge, its type and the origin `http://localhost:<port>`,
  which the enrolled passkey must sign at, the relying party, user presence and
  verification, a signature counter that increases when it is not zero, and the ECDSA P-256
  signature with the enrolled key), then that each decision still has the content
  (`content_changed`), the revision (`stale_revision`) and the entries (`content_changed`)
  the statement names, and writes. A batch is one statement and one touch.
- **In the log.** A signed event's header holds the public signature material, nothing the
  assertion does not sign beside the key id of its signer (the key id, the authenticator
  data, the client data JSON, the signature and its algorithm; never the credential id,
  which stays in the signer file and only names the passkey to the route), and its body the
  statement, so each log verifies alone: the first time a key signs in a workspace, a
  `signer` event with its public key and the origin it was enrolled at goes into that
  workspace's log. Every assertion of that key in the log must carry an origin it recorded
  there. `python -m src.decisions verify` checks every signature again.

Every page of the machine shares the relying party `localhost`, whatever its port: a page
another process serves at `http://localhost:3000` can ask the same passkey to sign. The
origin in the signed client data is what tells the daemon's page from such a page, so the
daemon takes an assertion only at its own origin, a log's reader only at an origin the
signer recorded, and the tab tells the user to touch the sensor only when the prompt comes
from the daemon's own page. When the daemon's port moves, the tab says the passkey has not
signed at the new address and offers **Add this address**: one touch there signs an origin
statement, which the daemon keeps with the signer and copies into each log, as an `origin`
event, the first time the key signs there at that address. Until then the page signs
nothing (`origin_unrecorded`).

WebAuthn refuses IP addresses, so a page at `http://127.0.0.1:<port>/ui` cannot sign: the
tab says so and links to the same page at `localhost`, where the daemon's sign-in works the
same way. A process of the same OS user can still write the signer file or enroll the
first passkey before the user does, so the fingerprint the tab shows is what the user
compares with their own passkey's.

## A decision about a person

The rule [`human-decides`](../rules/README.md#priority-zero-human-decides) leaves a decision
on which a person's life, health or reputation depends to a human, and the queue is where
such a decision is recorded. The agent prepares it and asks. The user answers in the
Decisions tab and signs with the passkey. The log is append-only and keeps every text, so the
question says no more about the person than the decision needs.

**When the agent would act itself**, it asks about the exact call:
`{op: ask, key, context, action: {tool, input}}`, one per update. `action` names the tool and
its whole input. The server writes the `title`, the `question` and the two `options` from it,
so the question shows the addressee, the text and every other field, a file the input names
with its path and SHA-256, and which fields only point to something it does not hold. The ask
takes none of these itself. `context` is required: the facts,
the risks and what is not known. `recommendation` holds the agent's opinion, and no option is
marked as recommended, so **Accept recommendations** never signs such a decision with others.
An action that does not fit the 4,000 characters of a question is refused with
`action_too_long`. The answer of `decision_update` carries `action {key, sign, held, next,
ask_user_question?}`: whether a passkey or a button approves it here, whether the gate's hook
saw this ask and so holds the call, and what to do next.

**When the agent only answers and the human acts**, such as the dose a parent gives a child,
it asks with a `question` of its own and no `action`, in the group `About a person`. It gives
its full answer at once and waits for nothing. The user signs the decision all the same.

The signed statement names the hash of the question as the card showed it, so an action with
another text or another addressee needs a decision of its own. The human has taken and signed
the decision when `decision_view` shows all of this:

- `status` is `answered`, and `integrity.ok` is true;
- the answer's `by` is `ui` and its `signer_enrolled` is true;
- the question names exactly the action that is about to be taken.

An answer recorded from the chat keeps the user's words and is never signed, so the action
goes on waiting. It also waits after an unsigned answer in the tab, an earlier decision or a
general permission. An unsigned answer in the tab tells the agent one thing more: no passkey
can sign here, because the tab takes no unsigned answer while one is enrolled.

Where no passkey can sign, because there is no web UI, no enrolled passkey or no fingerprint
reader, a button takes its place: the agent passes `ask_user_question` to `AskUserQuestion` in
Claude Code unchanged, and records the answer with `answer_from_chat`. The client shows the
question and returns the answer, so the model cannot press the button, while a typed yes could
answer anything. The button counts for this one action, for the question it was pressed under
and on this machine only: where a passkey is enrolled, the passkey signs, and where the gate
saw one that is gone, no button takes its place. A client with neither leaves the act to the
user, and the agent hands over what it prepared.

In Claude Code the [gate for decisions about people](human-gate.md) holds the action back
until then: a hook reads the conditions above before the call, writes the question again from
the call itself and lets exactly this action through once. It is no lock against an agent that
has a shell and sets out to get around it, it cannot see everything, and other clients have no
such hook. There the rule is an instruction to the model, and it is the model that has to look.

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
verdict of the latest outcome recorded after each decision's current answer split the same
way, and the calibration: among the answers that gave a confidence and have such an
outcome, the mean confidence beside the share of `better` or `as_expected` verdicts. An
outcome of an answer a reopening took away stays in the history and judges no later answer. They hold counts only, never a text, so the answers of
different people can be compared later.

## Closed and open decisions

Every decision starts **closed**: its header can be shared, its body cannot. Only the user
can **open** a decision, only from the Decisions tab, with **Open this decision**, whose
confirmation in the page draws the decision's key and every entry the opening shares and
says that it cannot be undone, or with **Publish open** in the answer form, which opens the
same confirmation, with the answer beside the entries, before anything is signed, and then
writes the answer and the opening together, all or nothing. Once a passkey is enrolled, an
opening is signed like an answer. A decision is open once its opening applied, never because a header says so, and it
is open for every reader of the log whoever signed the opening; only what is shared depends
on the passkey. Opening is irreversible: a second opening is refused with `already_open`,
and nothing makes a decision closed again.

An opening names, by its header hash, every entry of the decision this version can show
whole: the whole history up to the opening, the earlier wordings of the question, a
withdrawal's reason, an answer a reopening took away, outcomes, comments, `ext` and the
`ext` a signed statement holds included. Its dialog draws each of them with its own text
before the touch, with the decision's key at its top and any key the decision named before
that decision was asked, and lists by seq and kind the entries it leaves out because this
version cannot show them whole (an event of a kind it does not know, or one that uses an
addendum it lacks): what is named is what is shared, and naming fewer shares less, so such an
entry stays private. Anyone can check the shared bodies against the headers. What is added later
is shared when the user publishes it: **Publish** on the card opens the same dialog, drawing
every entry not yet shared and the keys it names, and one touch then shares those entries,
named by their header hashes. What the user signs in the tab with the enrolled passkey (an
answer, an outcome, a comment) is shared at once only while every entry of the decision
before it is shared already; otherwise it is written closed and waits for the next Publish,
which shares it with those entries, so an export never shows the owner's signature beside an
earlier wording than the one signed. **Publish open** on the answer form of such a decision
opens the Publish dialog with those entries and the answer, and the one write it signs
publishes them together. An agent's outcome, an answer recorded from the chat and an
unsigned action added after the opening stay private until then, and the card says how many
entries are not yet published and that an answer given now is not shared until they are. An opening or a publish the enrolled
passkey did not sign shares nothing, and so does one this version cannot show whole (one a
newer version wrote under an addendum this one lacks): it names nothing for this version,
which shares the entries it names only once the user publishes them. A reader that knows no
enrolled passkey (an export of an installation where none is enrolled) shares no decision's
body. The decision stays open throughout. Signer, origin and spec events are always open.

The **export** writes the shareable projection: every header, and the body and salt only of
the signer, origin and spec events of writes that applied and of what each open decision
shares as above, from the events that applied; a signer, origin or spec event of a write
that did not apply comes without its body, and a reader of the export counts it for
nothing. A closed decision's key, question and answer appear nowhere in it: an
open decision names the decisions it depends on or follows from by their ids, never by
their keys, unless a key was written before its decision was asked, and the dialogs name
such keys first. A statement shows the other decisions of a signed batch only as the
digests of their items. Before it writes anything, the export lists what it would share
that the owner did not open: events of a kind this version does not know, events that use
an addendum it lacks, header members it does not know, signer and origin events that are
not the enrolled passkey's as it was enrolled (another key, another address, another label
or, where the reader knows it, another enrollment time, each with its label), spec events
of an addendum it does not pin, and the events of writes that did not apply, which the
product's own writers never write. A signer event of another key says how many events of
the log that key signed, since accepting it exports their signature material too. The
Decisions tab shows the same list for each log, and counts the events of writes that did not
apply. Each item is named by its seq and the first 32 hexadecimal characters of its header's
hash, `7:ab12cd34ef56ab12cd34ef56ab12cd34`. While the list is not empty the export refuses
(`unvouched`) and prints it, and writes it only when `--include-unvouched` names every item
so, once the person has read them, never all at once; a token of another form is refused
(`invalid_request`), and an item whose line changed since the list was read is refused
(`content_changed`). The token binds those 128 bits of the line's header hash: a process that
writes the log and wants to swap another line of its own in after the list was read needs two
of its lines whose hashes share them, about 2^64 tries, where the 48 bits an earlier version
bound fell to a search of about a minute. Before it answers, the export reads the bytes it
wrote back through the descriptor it wrote them with, never by opening the path again, holds
them to the bytes it wrote (a file emptied or changed in place meanwhile fails), and checks
them as `verify --shared` does and with the same enrolled passkey. When that check fails, it empties
the file and removes it from `--out` while that path still names it (`shared_check_failed`,
with the check's lines): it moves what the path names aside first, under a name of its own,
`.<name>.<16 hexadecimal characters>.taken-back` beside `--out`, and removes only the file
it wrote, so a file another process put there is never removed. That file goes back to
`--out`, unless a third file took the path meanwhile, which is never overwritten: then it
stays under that name, and the export says where. An export stopped between moving it aside
and putting it back (killed, or interrupted) leaves it under that name too, with no word of
it, so look for that name beside `--out`. When the export cannot remove its own file, the
error says that the file still
stands there and must be removed before the next export; when the check finds what only a newer version can check, it keeps
the file and exits 3, as `verify --shared` does. So a log that verifies never gives an export
that does not, unnoticed, and the writes of a log that did not apply, torn or refused, never
make its export fail.

What a process that writes the file can still carry in what an export shares is measured,
not closed: about 20 bytes a line in the fields of headers the core defines (16 in a uid,
a few in the time, and a few bits more in a commitment by trying salts), which now needs
lines of writes that applied, and so events the queue shows; the salt of a shared body, 32
bytes its writer chooses, in each event an opening or a publish of the owner shares; one bit
a signed event, in rewriting its ECDSA signature `(r, s)` as `(r, n - s)`, which verifies
as well; and the nonces and item digests of a statement another key signed and the client
data and the authenticator data of a signature another key made (up to 4,096 bytes each,
which that key signs itself), whose signer event the export's list names with how many
events it signed. An export carries every header.

An export made after a decision was opened has the same headers as one made before, so the
bodies it adds verify against the headers shared first. `verify --shared` checks an export
alone: the chain, the commitments of the bodies it holds, every signature and what each
signed body records; that no event of a decision a statement signs stands between the head
the statement names and the write it signs; and, from the headers and the signed statements
alone, which events the export may share by the rule it shares by. It reads the file without
following a link and without waiting (a FIFO answers at once), as a regular file of at most
8 MiB, and says so otherwise; it holds a signature's client data and authenticator data to
4,096 bytes each and its signature to 128 bytes. It cannot tell a write the rules refused
from one that applied, so it holds the signature counter only between the events that come
with their bodies, and it does not read a signer, origin or spec event that comes without
its body beyond its header: that event counts for nothing, its signature is not checked and
its challenge is not spent. A signed event that comes without its body is held to no
statement: verify says that it carries a signature that verifies with its signer's key and
that what it signs is not shown, counts it as no one's, and takes no opening or publish
without its body as sharing anything. An event without its body whose signer, the origin its
signature was made at, or an addendum it uses is not counted in the file (its write did not
apply, so its signer, origin or spec event came without its body) is held to nothing: its
signature is not checked, though its signature object is held to its form (its byte members
base64url within their caps, its client data JSON naming a challenge and an origin; the
reference reader also takes each byte member only when it holds at least one byte in the one
spelling that encoding its bytes gives back) and its challenge to its reuse, it marks nothing, and verify names it, with its seq, its kind and
what is not counted, says with `--events` that its signature object names that key and was
not checked, and counts it as no one's; with its body the same event fails, as it would in
the log. It names every event the export may share for the enrolled passkey that comes
without its body as withheld, and fails (`body_not_vouched`) at the first event that comes
with a body it may not share, a body of an event of no decision other than a spec, signer or
origin event included, so an edited export can neither put a closed body back nor add a
wording the owner never saw; without a known enrolled passkey it vouches for no decision's
body and says why. It holds every shared signed item to the file: when the events of the
item's decision before it that come with their bodies are as many as the item's revision and
fold to its key and question, verify takes an event of it there without its body as one the
signature does not count, of a write that did not apply, and says so as the inference it is.
A reader of an export cannot tell a refused whole write from one that applied, so past the
accepted limit of a rewritten tail (an owner-signed write rewritten after the fact, which
the head memory warns of until the owner accepts the log, below, The store) a file can show
an applied event of the decision that way; the core names the remedy, a signed `ext` that
commits to the decision's entries the signature counts, as a possible addendum. Otherwise,
where an event of the item's decision before it comes without its body, it names that event,
says that the signature was given for a wording the file does not show, and fails
(`wording_not_shown`) unless `--accept-unshown` names that event's seq once the person has
read it; where every one comes with its body, it folds the shared asks and holds the item's
key, revision and question to them (`statement_mismatch`). Verify names each event without
its body once, with the first twenty signed items after it and how many more there are. A
body this version cannot show
whole, or one of a decision it marks needs a newer reader, is neither vouched for nor taken
as an edit: verify names it (`needs_newer_reader`, with its seq), vouches for nothing of
that decision, and exits 3, apart from 0 for an intact file and 1 for a failure.

## Reading the queue

`decision_view` without a key lists compact items: key, id, title, group, priority, status,
due, review_due, visibility, recommended, `answer {option, by, at, signer, signer_enrolled}`
when answered, `opening {at, signer, signer_enrolled}` and `published` when opened,
`outcomes` (how many), `updated_at` and `blocks` (the number of items it blocks). Both tools
read as the daemon does: with the passkey enrolled in this installation, so
`signer_enrolled` says whether it signed, and with the registry id this installation's
registry holds for the workspace's root (and the ids it keeps for the directory that stands
there now), which every statement must name; `decision_view` answers that id as `workspace_id`, or null
with `workspace_id_note` for a directory the registry does not know, whose statements are
then held to no workspace, and `lineage_note` when the registry's lineage cannot be read, so
that no earlier id was taken. They come
priority `now` first, then the decisions that block something, then the oldest. `status`
is `open` (the default, which includes the deferred decisions now due), `answered`,
`deferred`, `withdrawn`, `review_due` or `all`; `group` keeps one group; `since`, an ISO
time (a date is its first second, a time without an offset is UTC), lists the decisions
answered since then; `limit` is 1 to 100, 30 by default. The answer also carries `total`,
the number of matching decisions, and `counts` for the whole queue: by status, with `open`
counting the due ones, plus `due`, `now` and `blocking`, which count the open and due
decisions of priority now and those that block something, `review_due`, and `closed` and
`opened`, each decision's visibility.

With `key` it returns the whole decision with its history, outcomes, comments,
`follows_from` and `led_to`. With `mode: stats` it returns the stats per signer and the
counts. Every answer carries `chain_head {seq, hash}`, the log's head, and `integrity`:
`{ok: true}`, or
`{ok: false, seq, reason, error}` when the log fails its check (below), and `head_warning`
when the log no longer holds the newest head the daemon saw of it, `{reason: head_lost, seq,
hash, at, now}`, or when that memory cannot be used, `{reason: memory_unavailable, error}`
(below). A read that a write overtook is read again before it warns of a lost head, and the
answer then comes from that second read: its head, its queue and its warning are always of one
read of the log. Every answer stays
within the 50,000 characters Claude Code keeps inline ([result size](../src/result_size.py)):
a listing drops its last items and says how many in `omitted`; one decision drops its oldest
history entries, then its oldest comments and outcomes, then the last members of its `ext` by
name and the last keys of its `led_to` (`omitted: {history, comments, outcomes, ext,
led_to}`), and only then halves its longest texts, naming them in `cut`; the stats keep the
counts of the signers with the most answers and say how many others they left out
(`omitted: {signers}`); what still does not fit answers `result_too_large` instead of a
result over that limit. What an answer says of its fit, `omitted` and `cut`, is counted in
it while it is fitted, as it would be sent, so a list gives up one more entry where they take
the room before that answer is given, and keeps every entry that fits beside them. A list that
does not fit even when it is left out whole, which the cut texts may still mend, is left out
only where that makes the answer smaller: one short key of `led_to` takes less room than the
count sent in its place, and stays.

Both tools resolve the workspace exactly as the work-map tools do: over HTTP the workspace
registered for the connection decides, and over stdio the client's MCP roots. A `workspace`
argument outside that grant is refused by `decision_update` with `workspace_mismatch`, and
nothing is written; `decision_view` answers for the registered workspace and says what it
did not follow in `workspace_note` ([workspace targeting](routing_flow.md)).

## The store

One JSON line per event in `<workspace>/data/decisions/decisions.jsonl`: the directory is
0700 and holds a `.gitignore` with `*`, the file is 0600, and both are opened without
following a link. Writers go only through [src/safe_store.py](../src/safe_store.py), under an
exclusive lock on the file, and append; nothing is rewritten or deleted. A writer waits for
that lock at most ten seconds, then refuses with `store_busy`, so a process that holds it
keeps no route or tool waiting; the Decisions tab's reads run on threads of their own and
never wait behind a write, and a write of the tab counts in the daemon's work in flight until
its thread is done, so a shutdown that cancels its request still waits for it. Above 8 MiB the store refuses new events with `store_full`;
archive the file by hand to start a new queue.

A line is `{header, body, salt}`. The header holds the event's `seq`, `prev` (the hash of the
header before it), `at`, `kind`, the decision's `uid`, its `visibility`, the commitment to the
body, the public signature material of a signed event, the addenda it `uses`, and the `batch`
and `of` that tie the events of one call together; the body holds everything else, with a
fresh 32-byte salt ([specification](decisions-spec/0000-core.md)). A log opens with the `spec`
event of the core specification. The state is folded from the verified events on every read
and never stored; a fold cache keyed on the file's device, inode, size, modification and
change time and the SHA-256 of its bytes makes a read of an unchanged queue one `stat`, one
read of the file (at most 8 MiB) and one hash instead of a fold. The digest is what no
timestamp gives on every platform: an edit in place that keeps the size and falls within one
tick of a file system's timestamps, or puts them back, leaves the times as they were, and on
Windows the change time a file reports is the time it was created, which no edit changes. A
fold the cache keeps is always of the bytes its key hashed.

The fold checks the whole chain: each header's link to the one before it, each body against
its commitment, every signer with the origins it signs at, every signature and the reuse of
its challenge, the statement each signature covers, what each signed event records against
the item it signs, and that each signed write holds one event per item of its statement. A
line that does not parse is a write that was torn and is skipped; a write torn part-way
applies none of its events, and the next write goes on after the events that are whole. A
last line that lost only its newline is read by the writer, which holds the lock, but not by
an ordinary reader, which takes it for a line still being written: a call that changes nothing
finishes it then, so the retry of a write whose newline was lost is read too. An
event the writers would refuse (a field no normaliser leaves as it is, a transition the
rules forbid, an unsigned action of the user once the log holds a signer event) is not
applied, and neither is the rest of its write. A line the reader cannot check for a reason
of its own is a failure at its seq (`reader_error`), the events of its write applied before
it are taken back, and the daemon's listing shows one workspace's failure without keeping
the others from the page.

When the chain fails its check, at the first event that does not hold, reads still work and
show the state the events before it made, with `integrity: {ok: false, seq, reason}` in
`decision_view`, a banner in the Decisions tab and the failure in `verify`; every write is
refused with `chain_broken`. Recovery is by hand: run `python -m src.decisions verify
--workspace <path> --events` to see the failing event, then move
`data/decisions/decisions.jsonl` aside, which keeps it as evidence and starts an empty queue,
or, when only the end of the file was damaged by a write that stopped part-way, cut the file
after the last event that verifies. Nothing in the queue's code rewrites the file.

A log whose signer event for the enrolled passkey records another address than the one the
passkey was enrolled at (a process wrote it before the passkey first signed in that log)
takes no signature made in the tab: the server refuses before the touch with
`origin_conflict`. Recovery is the same: move the file aside, or cut it before that signer
event when nothing after it is to be kept.

The daemon keeps, in `decision_heads.json` of its private state directory (0600, replaced
atomically, never in a workspace), the newest head `{seq, hash, at, n}` it has seen of each
directory a registered workspace's log was read in, under the directory's mark (its device,
inode and, where the platform keeps one, birth time), and of each workspace's registry id,
that is of its path, with the mark of the directory it was seen in, `n` numbering the notes
in the order they were written. A read takes the mark of the directory at the workspace's
path when it reads, with the earlier ids recorded for that mark, and the log is held to that
directory's own entry, and to its path's when that was seen of the same directory. Every
read or write of a registered workspace, by the tab, `decision_view`, `decision_update`,
`import`, `verify` and `export` (whatever `--workspace-id` names), then opens the log
through the directory whose mark it took, or reads and writes nothing (`content_changed`: 409
from a route, exit 1 from the command line, and a listing shows that workspace as unreadable
until its next read); so does one whose mark could not be read with its ids, or whose
directory is gone by the time it is opened. On POSIX the log is opened from that
directory's own descriptor, so another directory put at the path in between is never folded
under the mark and the earlier ids read for the one that left, nor has its head noted under
that mark, nor takes a write meant for it. Windows has no descriptor-relative open: there
the directory at the path is compared with the mark before the log is opened and again once
it is open (and, for a write or an acceptance, locked), and the open log must then be the
file the path names. A directory put at the path after the first comparison is refused that
way, whether it is still there at the second or was swapped back. What comparisons by path
cannot rule out remains on Windows: a process that swaps directories at the path back and
forth, each swap timed between two of those comparisons, can have another directory's log
read or written under the mark, and a write refused there may already have made the log's
directories, its empty file or its lock file in the directory swapped in. A checkout moved
to another path, registered there
or not, and moved back is held to the newest head seen of it at any of them, and what
another directory at a path it left is accepted at or writes changes nothing it is held to.
A directory with no entry of its own, a new one or the same one with another mark (restored
from a backup, copied in place, moved across file systems), is held to its path's entry,
whatever directory was seen there, since the daemon cannot tell a log put back from an older
copy from another directory's: such a log is warned of until the owner accepts it, once. The
Decisions tab notes the head on
every read (`decision_view`, a read-only tool, reads it without changing it), and every write of the routes, of `decision_update` and of `import` takes the
memory's lock before its append, while its writer holds the log's lock, notes there the head
it will produce and only then appends, so a tail cut between a write and the next read is
caught too, however the write ends. When the memory's lock cannot be taken within a quarter
of a second, or its file cannot be read or written, the write is refused with
`memory_unavailable` (503) and nothing is appended: no write stands that the memory does not
hold, and none is answered as applied with its head unnoted. The log and that file cannot
change as one: an append that fails after the note (a full disk, say) takes the note back
unless the write's bytes are in the log, and a daemon stopped between the note and the append
leaves the memory holding a head the log never got, which the next read warns of as it warns
of a cut, until the owner accepts the log as it is: a warning too many, never a saved event
the memory does not hold. An unsigned write onto a log that no longer holds the remembered
head answers that `head_warning`, and the tab shows it beside the listing's own (a signed one
is refused, below). When a log no longer holds that head (another hash at its
seq, or fewer events), the listing carries `head_warning` and the tab a banner,
`decision_view` carries `head_warning` too, and the noted head stays as it is: the end of the
log was rewritten, cut or replaced, and what follows it is not to be trusted until the user
has looked. While it stands nothing is signed in the tab (`head_warning` at sign-challenge),
since the owner's next signature would vouch for that tail; a signed action whose challenge
came before the loss is refused at its write too, under the log's lock and before its append
(`head_warning`, nothing written). Moving the log aside or cutting
it by hand raises the same warning; once you have checked the log, **Accept the current
log** in the banner shows the head the daemon remembers and what the log holds now, and,
signed with one touch once a passkey is enrolled, makes the daemon remember the log as it is
now (its own state, never an event of the log). The dialog names the directory the listing
read the log from, and the acceptance and its challenge are refused (`content_changed`)
when another stands at the path: another directory that took the path after the dialog
opened, even with the same log and the same warning, is never accepted for the one the
owner looked at, except on Windows, where these comparisons are made by path and the timed
swaps described above for reads and writes can slip another directory past them here too.
The acceptance reads the log again, under its lock too, through the
directory whose warning it read (`content_changed` when another stands at the path by
then), and a signed acceptance takes only the directory its challenge was given for
(`statement_mismatch` for another); such a directory is left to be accepted on its own.
Removing an entry from `decision_heads.json` by hand accepts a log as that button does only
when it removes both the directory's entry under its mark and its path's entry under the
workspace's id. A file of the
version before the directories' entries, keyed by registry id alone, is read as the paths'
entries and written in the current form at the next note. The memory's lock is waited for a quarter of a
second at most, and its file is opened without following a link and without waiting, as a
regular file of at most 1 MiB, and parsed only within a bound of nesting: a lock another
process holds, a lock file that is a link, or a file that is a link, a FIFO, too large, nested
too deep or that cannot be read or written makes every check answer `head_warning` with
`reason: memory_unavailable` instead of a wait, an exception or silence, and every write is
refused meanwhile; only mending that file by hand lifts it. A note that would make the file
larger than that bound is not written: the file stays as it was, the workspace whose entry
does not fit is told that the memory cannot be used, and the others go on as before. `verify` and `export` of a registered workspace read the same memory without changing
it, under the id the registry holds for the directory and the mark read with it, that of the
directory whose log they read, even when `--workspace-id` names another workspace id: verify
prints a warning that stands, and export refuses while one does unless
`--despite-head-warning` is given; before either says that the log lost a head, it reads the
log once more, so an import that landed after its first read is not taken for a cut, and it
prints or writes the log as it read it then. A process that rewrites both the log and that file is
beyond what it catches, as one that writes both the log and the signer file is.

## Extending the format

The format grows by appending to its [specification](decisions-spec/), never by migrating a
log. `0000-core.md` is the core; an extension is a new numbered addendum that only adds, and
`ADDENDA` in [src/decisions/spec.py](../src/decisions/spec.py) pins each addendum's file by
its SHA-256, which a test holds. The first write that relies on an addendum adds its `spec`
event to the log, in the same write, and every header names the addenda it `uses`, so the
chain says from which event which rules apply. A reader keeps working across extensions: it
hashes header fields it does not know as written, counts every event of a decision in a
write that applies in its revision, of any kind, so every version counts alike, lists
events of kinds it does not know without letting them change anything else, keeps events
that use an addendum it lacks private, passes `ext` through, and marks a decision
`needs_newer_reader` when an event it cannot read says it is `critical`; it then applies no
later event to that decision and holds none of its signed events to its own fold of it, a
writer of this version refuses to act on it, and no export of this version shares its
bodies. An addendum marks critical every event a reader without it would refuse or would
fold into another state, so a wider limit of the fold's rules, a new field or a new
transition comes with critical events. The event that creates a decision is an ask every
reader of the core applies, never critical and relying on an addendum for `ext` only, so
every reader holds every decision's key; an addendum adds to a new decision with a later
event of the same write, and a critical event, or one of a kind the reader does not know,
that names a decision no earlier event created does not apply (`unknown_decision`). An event of a kind it does not know that says it
opens a decision is an opening it cannot check: it marks that decision `needs_newer_reader`
too. Every hash names its algorithm (`sha256:…`), and every digest is checked under the
algorithm it names, so a later addendum can add another one for new events. A header
member the core does not define is allowed only on an event whose `uses` names an addendum a
`spec` event introduced, and the bodies of `spec`, `signer` and `origin` events, statements
and items hold exactly the members the core names, the last two beside `ext`. The core
specification is frozen after the review of its pull request, the last change to its text:
from here on it changes only through addenda.

## Import, list, verify and export from the command line

```bash
python -m src.decisions import questions.json --workspace /absolute/path/to/repo
python -m src.decisions list --workspace /absolute/path/to/repo
python -m src.decisions verify --workspace /absolute/path/to/repo [--events] [--signer <key>] [--label <label>] [--origin <origin>] [--workspace-id <id>]
python -m src.decisions export --workspace /absolute/path/to/repo --out shared.jsonl [--signer <key>] [--label <label>] [--origin <origin>] [--workspace-id <id>] [--include-unvouched <seq:hash,...>] [--accept-unshown <seq,...>] [--despite-head-warning] [--no-workspace-id]
python -m src.decisions verify --shared shared.jsonl [--events] [--signer <key>] [--label <label>] [--origin <origin>] [--workspace-id <id>] [--accept-unshown <seq,...>]
```

`import` reads a JSON array of ask operations (each an object whose `op` is `ask` or left
out), from a regular file it opens without following a link or waiting, applies them all or
none, up to 1,000 in one write, and prints how many decisions it
created, revised and left unchanged. In a workspace this installation's registry knows, it
reads the log as `decision_update` does, under the workspace's ids and through the directory
whose mark it read with them, and its write holds the daemon's memory of heads as
`decision_update`'s does (below, The store): it is refused with `content_changed`, nothing
appended, when another directory stands at the path by the time the log is opened, and with
`memory_unavailable` when that memory cannot be held or the head it will produce cannot be
noted there before its append, and prints a head warning its write answered; no daemon needs
to run. Any other operation is refused, the web UI's with `ui_only`. `list` prints the open decisions, the due ones included, one line each, in the
order `decision_view` lists them; for a log that fails its check it prints those the events
before the failure made and exits 1 with the failing event, never "no open decisions".
`verify` checks the chain, every body against its
commitment, every signer with its origins, every signature and the reuse of its challenge,
and each statement against its event and the decision it was signed for. It prints the
log's head; its signers, each with its fingerprint, the SHA-256 of its public key, its
origins, whether it is the enrolled passkey and, last and quoted, its label; the enrolled
passkey and where it came from; with `--signer` and no `--origin`, every signed event it
counts as the enrolled passkey's with the origin it was made at, to check; the workspace
ids every statement must name, or that it knows none, so that no statement was held to a
workspace, and, when the registry's `workspace-lineage.json` cannot be read, that no earlier
id was taken; its addenda;
the applied signed answers (how many by the enrolled passkey), the unsigned answers from
the web UI and the answers from chat; the outcomes; every opening with its signer (one the
enrolled passkey did not sign shares nothing); the publishes and comments; the unknown
events; the events that need a newer reader; the writes not applied, each with its seq and
reason; what an export would share that the owner did not open (the export's list, above);
with `--events` one line per event, its signer named as the enrolled passkey, the enrolled
passkey at an origin it does not sign at, or another key, and marked when its write did not
apply or it changed nothing here; for a registered workspace, a head warning of the
daemon's memory that stands; and the failure with its seq. It exits 1 on a failure, and with
`--shared` 3 for a file that holds what only a newer reader can check (above, The export);
whatever goes wrong, it answers with one line, never a traceback. Everything it prints from
the log is escaped, every control, format, separator, private use or unassigned character,
every character that draws nothing or no ink, every overlay mark, every combining mark of a
run after the second, every whitespace but the space, and every space that ends a line or
what it prints written as `\u{XXXX}`, and a value of the log comes last
on its line, quoted, so a label or a value in the log can neither move the terminal's cursor,
rewrite a line, hide text nor pass for what verify says.

The enrolled passkey is the one in this installation's signer file. `--signer` names
another by its whole public key: a file with it (SPKI DER, raw or in base64url), opened as
`verify --shared` opens its file, never through a link and never waiting, or the 64
hexadecimal characters of its SHA-256, never a 16-character key id alone; `--origin` names
the origins it signs at (repeat it), else any origin the log recorded for it counts and
verify lists what it counted that way. The label and the enrollment time a signer event is
held to come from the signer file's record of that key, so an honest export of the owner's
own log lists nothing; for a key the file does not keep, `--label` names the label, and
verify says that the enrollment time is not compared. Without `--signer` and without a
signer file, `verify` checks the log alone and says so. `--workspace-id` takes the
workspace's registry id (the 36 characters of a UUID), which every statement must name;
without it, `verify` and `export` of `--workspace` take the id this installation's registry
holds for that directory, with the ids it kept from earlier registrations, as the daemon's
own reads and the tools do. Either way, for a directory the registry knows they read its
lineage once, and read the log only through the directory whose mark they read then, or
refuse (`content_changed`), so the ids, the remembered head and the log they check are of
one directory. `export` writes the shareable projection to a new file (it never
overwrites one) and refuses a log that fails its check; it shares what an opening or a
publish signed by the enrolled passkey shares and nothing else, so without an enrolled
passkey no decision's body. It refuses while it would share what the owner did not open,
unless `--include-unvouched` names every item of that list as the list prints it, its seq and
the first 32 hexadecimal characters of its header's hash (comma-separated or repeated); while
the daemon's memory warns
that the log no longer holds a head it saw, unless `--despite-head-warning` is given; for a
directory the registry does not know, whose statements it holds to no workspace, unless
`--no-workspace-id` is given; and when the file it wrote does not pass its own shared check,
which it then empties and removes, unless the check fails only for events `--accept-unshown`
names. It exits 3, keeping the file, when that check finds what only a newer version can
check. Before it answers, it holds `--out` once more to the file it wrote, the path not
followed: when another process moved or replaced that file meanwhile, it answers
`output_replaced` and exits 1, rather than say that the path holds the export.
`verify --shared` checks such a file alone, as above (The export): it fails with
`body_not_vouched` at a body it may not share and with `wording_not_shown` for a shared
signed item whose decision has an event before it without its body, unless `--accept-unshown`
names that event, and says when it held the file's statements to no workspace. All of them
work on the store directly and need no daemon; the workspace is the absolute path of an
existing directory.

## The Decisions tab

The Decisions tab of the [web UI](shared-mcp-daemon.md#flow-editor) (`/ui`, after Work map,
or `/ui#decisions`) shows the queues of every registered repository in the place of the list
and the item. Its header counts the open decisions, those of priority now and those that
block something, and holds a search box (every word in the title, key, question, group or
context), a status filter (open, answered, deferred, withdrawn, review due, all), a group
filter and a visibility filter (closed and open, closed, open). The decisions come in
collapsible sections, one per group (and per repository when more than one has decisions),
priority now first, then those that block something, then the oldest. The tab lists the
first 200 of a repository for the status chosen and says how many more it did not list; the
search and the group filter cover the listed ones only, and the page says so.

Under the header, the signing panel says how answers are signed: at `localhost` without a
passkey it invites the user to enroll one, with the name it will carry; with one it names
the passkey, its key id and its fingerprint, and says to touch the sensor only when the
prompt comes from this page; at an address the passkey has not signed at, after the
daemon's port moved, it offers **Add this address**; at `127.0.0.1` it says **Open at
localhost to sign** and links there. A banner names a log that fails its check; another
names a log that no longer holds the newest head the daemon saw of it, with **Accept the
current log** (above, The store), or one whose head memory cannot be used, and the last
action written onto a log that no longer held the head the daemon remembers, as that action
answered; and a notice names,
per log, what an export would share that the owner did not open, item by item, as the export
lists it. **Review consequences** lists the answered decisions due for a review, each
with its answer, its earlier outcomes and a form for the outcome. Below the sections,
**Answers and outcomes** shows the stats per repository and signer, counts only, and the
footer shows each log's head, the earlier registry ids its statements may name, or why none
is known when the registry's lineage cannot be read, and how many events of writes that did
not apply it holds.

A card shows the title, the priority, its status, a **Closed** or **Open** badge, the group,
its age and source, the decision's key, the question with its line breaks, the context (folded when long), the
options as radio choices with their details, the recommended option marked **Recommended**
with the recommendation and who recommends it, the links (only `https://` and `claude://`
ones become links, opened apart from the page; anything else is shown as text), what it
blocks, and what it depends on, follows from and led to: a key the listing holds is a button
that scrolls to that card. Every text a session wrote is set as text, never as markup, and
the card, both dialogs and the notices draw as a visible escape, `\u{XXXX}`, every character
of the core's tables that draws nothing or no ink, every overlay mark, every combining mark
of a run after the second, every whitespace but the space and the line feed (a tab, a
no-break space and the like), every space before a line feed or at the end of a text set
with its line breaks, which would hang there unseen, every control, format, separator,
private use or unassigned character but a line feed, and every character to which the
page's own font gives no advance and no ink, measured once per character with the page's
canvas where it has one, and every copy after the first of a run of a character the font gives
no advance, which draws over the first; and every character of extension data outside printable ASCII the
same way. So no character the queue refuses, and none the page's font draws as nothing, is
drawn unseen. What stays open is the choice among characters drawn alike (a Latin and a
Cyrillic letter, a composed and a decomposed form), which the drawn text bounds at about a
bit per such character, and a run of one character of no advance that is not a combining
mark (U+0674 ARABIC LETTER HIGH HAMZA and U+1843 MONGOLIAN LETTER TODO LONG VOWEL SIGN draw
so in the system fonts of macOS): the core bounds runs of marks by their Unicode category,
not by how a font draws them, so such a run is taken and carries its length; the page draws
its copies after the first escaped where its canvas measures them, and `verify`, which has
no font, draws them as they are.

- **Answer** sends the chosen option and an optional note; a decision without options takes
  its answer as text. **Confidence, expectation, review date** opens the optional fields, and
  **Publish open**, on a closed decision, opens it with the answer: the answer then opens
  the same confirmation as **Open this decision**, which also draws the answer, and nothing
  is signed or sent until it is confirmed. On an open decision with entries not yet
  published, the card says that an answer given now is not shared until they are, and
  **Publish open** opens the Publish confirmation with those entries and the answer, whose
  one touch writes the answer and the publish together; unchecked, the answer waits for a
  later **Publish**, which shares it with them.
- **Own answer** sends a free text in place of the options.
- **Defer** takes a date, at most 90 days ahead: the decision falls due again at nine in the
  morning of that day, local time. **Comment** adds a comment for the session that asked.
- An answered card shows the answer, marked **Signed** when the enrolled passkey signed it,
  **Signed by another key** with a warning when any other key did, **Unsigned**, or **from
  chat** with the user's words, then its confidence, review date and expectation, its
  outcomes (an agent's marked with its name), **Reopen** and **Add outcome**. Comments and
  the opening are marked the same way.
- **Open this decision** opens a confirmation in the page that draws the decision's key at
  its top and every entry the opening shares, each with its own text (the earlier wordings
  of the question, a withdrawal's reason, an answer taken back, outcomes, comments,
  extension data as JSON, signed extension data, the keys it depends on and follows from),
  lists by seq and kind the entries it leaves out because this version cannot show them
  whole, names any key the decision wrote before that decision was asked, says that it
  cannot be undone, and opens it only when confirmed. An open card says how many entries are
  not yet published and, with a passkey enrolled, offers **Publish**, which opens the same
  confirmation for the entries not yet shared. An opening the passkey did not sign shows
  **Open, not yet published with your passkey**, the card says that it was opened without
  your passkey before it offers **Publish**, and that **Publish** shares the whole decision
  with one touch after the confirmation.
- **Accept recommendations** in a group's heading opens a confirmation in the page listing
  exactly the decisions it will answer (the open or due ones with a recommended option) and
  answers them all or none, with one touch of the passkey when one is enrolled. One write
  takes at most 50: a group with more offers its first 50, in the queue's order, and the
  confirmation says how many wait for the next accept.

The page never uses the browser's alert, confirm or prompt. With a passkey enrolled, an
action that signs asks for Touch ID; a cancelled prompt saves nothing and the card says so,
and at `127.0.0.1` the server's `signature_required` is shown with the link to `localhost`.
Every action names the content hash of the question and the entries hash of the decision's
entries as the card shows them, and the directory the listing named for the entry the card
was drawn from (a card is drawn again when a poll names another directory for the same
queue): an action, signed or not, is taken only in that directory, and another that took the
workspace's path since is refused with `content_changed`, nothing written. When a decision
changed after the page showed it (a
session revised it, recorded an answer from the chat, or a line of its log was rewritten
in place), the server refuses the action with a revision conflict or `content_changed`:
the listing is read again, with the status filter chosen, and the card says so as the
decision is now, or, when it no longer shows under that filter, the tab's notice names it and
says to choose All; an older answer than the listing on screen is never drawn over it. A
decision marked `needs_newer_reader`
takes no action. The tab polls every 15 seconds; a poll that finds a decision unchanged,
everything its card draws alike, keeps its card, and whatever is typed in it; any change,
an outcome's note or a chat answer's quote rewritten in place included, draws it again. At
the bottom, the read-only **Also waiting for you** strip
counts, per repository, the nodes of its open work maps that need attention and links to the
Work map tab. The tab works at a width of about 400 pixels.

## Web UI routes

The daemon serves the queues of the workspaces in its registry to the web UI
([src/daemon/decisions_ui.py](../src/daemon/decisions_ui.py)), addressed by the registry's
workspace id and never by a path from the request:

| Route | What it does |
|---|---|
| `GET /ui/api/decisions/list?status=` | Per registered workspace that has a queue, or whose log the daemon remembers a head of that it no longer holds (one moved aside or cut to nothing, listed with its `head_warning`), or that has none while the daemon's memory of heads cannot be used to tell (listed with that `head_warning`), its id and display name, the decisions the status shows (`open` by default, with the due ones; or `answered`, `deferred`, `withdrawn`, `review_due`, `all`) as cards (every field and the history, each entry with its own text, with `content_hash`, `entries_hash` and `published`) in the queue's order, up to 200, counts by status and by group, `review` (the cards due for a review), `stats`, `signers` (the log's signers, each with its fingerprint, its origins and whether it is the enrolled passkey), `chain_head`, `integrity`, `head_warning`, `earlier_ids` (the workspace's earlier registry ids, which its statements may name too), `lineage_warning` (why no earlier id is known, when the registry's lineage cannot be read, else null), `directory` (the directory the entry was read from: the SHA-256 of its mark, which names no path and which every action, its challenge and an acceptance name back), `unvouched` (what an export would share that the owner did not open, each item with its seq, its `accept` token for `--include-unvouched` (the seq and the first 32 hexadecimal characters of its header's hash) and `text`, as the export lists it, up to 50, with `unvouched_total`) and `not_applied` (how many events of writes that did not apply the log holds); beside them `waiting`, the Also waiting strip (how many nodes of each workspace's open work maps need attention, counts only), and `signing` (`enrolled`, the signers' key ids, fingerprints, labels, enrollment times and origins, `rp_id`, the `origin` of this page and `origin_recorded`, whether the passkey signs there). An entry's warning, head and cards come from one fold of its log. A workspace whose queue cannot be read is listed as unreadable, and the others still are |
| `GET /ui/api/decisions/one?workspace=&id=` | One decision with its history, and `head_warning` |
| `POST /ui/api/decisions/act` | `{workspace, id, action, …, revision, content_hash?, entries_hash?, directory, signed?}`, `action` being `answer` (`option`, `text`, `confidence`, `expected`, `review_at`, `reveal` or `publish`), `defer` (`until`), `comment` (`text`), `reopen`, `outcome` (`verdict`, `note`, `links`), `reveal` or `publish`, and `directory` the listing entry's the card was drawn from (`content_changed` when another directory stands at the path, nothing written); it answers the card as it is now, or `decision` null and `refresh` when the card cannot be read back after the write, which stands, and `head_warning` when the log no longer holds the head the daemon remembers, and is refused with `memory_unavailable`, nothing appended, when the daemon's memory of heads cannot be held for the write or the head it will produce cannot be noted there |
| `POST /ui/api/decisions/batch` | `{workspace, action: accept_recommended, items: [{id, revision, content_hash?, entries_hash?}], directory, signed?}`, all or none, in the directory the listing entry named, with `head_warning` as `act` has it |
| `GET /ui/api/decisions/enroll-challenge` | A registration challenge for this session: `{challenge_id, challenge, rp, user_id, algorithms, timeout, origin}`; `signer_enrolled` while a passkey is enrolled |
| `POST /ui/api/decisions/enroll` | `{challenge_id, label, credential_id, public_key, public_key_algorithm, client_data_json, authenticator_data}` from `navigator.credentials.create` |
| `POST /ui/api/decisions/sign-challenge` | The body the action will send (`act`'s or `batch`'s, without `signed`), for `answer`, `accept_recommended`, `outcome`, `reveal`, `publish`, `comment` or `reopen`, with the `content_hash` of each question and the `entries_hash` of each decision as the page showed them, both required, and the listing entry's `directory` (`content_changed` when one of them changed or another directory stands at the path): answers `{challenge_id, challenge, statement, rp_id, allow_credentials, timeout}`, the challenge being the SHA-256 of the statement's canonical bytes, taken only in the directory it was given for (`statement_mismatch` at the act or batch in another); `no_signer` without an enrolled passkey, `origin_unrecorded` at an origin it does not sign at, `origin_conflict` for a log whose signer event for the passkey records another address, `signer_mismatch` for a reopening of an answer another key signed, `head_warning` while the log no longer holds the head the daemon remembers or that memory cannot be used. With `{action: origin}` alone, the origin statement that adds this page's origin to the enrolled passkey; with `{action: accept_head, workspace, seen, head, directory}`, the statement that accepts the log as it is now, `seen` and `head` being the remembered head and the log's head as the page showed them and `directory` the listing entry's (`content_changed` when either head changed or another directory stands at the path) |
| `POST /ui/api/decisions/origin` | `{signed}`: the assertion over the origin statement, made at this page's origin; the passkey signs there from then on |
| `POST /ui/api/decisions/accept-head` | `{workspace, seen, head, directory, signed?}`: the daemon remembers the log's head as it is now in place of the head it remembered, which the log no longer holds, for the directory the listing entry named (`directory`; `content_changed` when another stands at the path); signed over the `accept_head` statement once a passkey is enrolled (`signature_required` otherwise), at an origin the passkey signs at, as every signed action is (`origin_unrecorded` at another, its challenge refused too). Daemon state, never a log event; the log is read again under its own lock and the memory changed in the order every write takes the two, and a log that is not there, which has no lock, is read once more under the memory's, so a write that landed since the page drew the heads is refused with `content_changed`, and so is another directory put at the workspace's path since the warning was read; a signed acceptance of another directory than the one its challenge was given for is refused with `statement_mismatch`; `memory_unavailable` while the head memory cannot be used, `invalid_transition` when no warning stands |

`signed` is `{challenge_id, credential_id, authenticator_data, client_data_json, signature}`,
base64url without padding as `navigator.credentials.get` returned them; the action must be
the one the challenge was given for (`statement_mismatch`). Challenges are kept in memory
only, single use (`challenge_used`), two minutes (`challenge_expired`) and per UI session
(another session's is `challenge_unknown`); a session keeps its newest eight, and a new one
past that drops the session's own oldest, never another session's (with 1,024 waiting in
all, `challenges_busy`). A failed check of an assertion or a registration is
`signature_invalid`, naming the check.

They sit behind the UI session like every other route of the page. The reads need the
page's `X-Agents-UI` header, as the History and Work map tabs' do, and are not activity, so
an open tab never holds back an automatic update. The writes need a matching `Origin` and
the header, as every mutation of the page does, and count as activity. A revision that is no
longer the decision's answers 409 with `stale_revision`, and a decision that changed after it
was signed or shown, or a workspace whose directory was moved or replaced while it was read,
409 with `content_changed`; `already_open`, `chain_broken`,
`needs_newer_reader`, `signer_enrolled`, `no_signer`, `origin_unrecorded`, `origin_conflict`
`signer_mismatch` and `head_warning` answer 409, `signature_required` 403,
`challenges_busy` 429, `store_busy` and `memory_unavailable` 503, an unknown decision 404, a full queue 507, a store the safe-file helpers
refuse 500, and any other refusal 400 with its code. The routes read on two threads of
their own and write on two others, fold each queue once per change, and name no path in an
answer.

The daemon's registry gives a workspace an id per path, and keeps, for each directory
registered (by its mark: its device and inode and, where the platform keeps one, its birth
time), the ids of every path it was registered at (`workspace-lineage.json` beside
`workspaces.json`). A reader takes the mark of the directory at the workspace's path when it
reads, and accepts a statement that names the path's id or any id recorded for that
directory: a checkout moved and registered at its new path keeps the ids it had, and so does
one that comes back to a path it left, whatever was registered meanwhile and in whatever
order. Another directory at a path a checkout left, registered there or not, takes that
path's id and none of the other ids recorded for the checkout, and a copy of a checkout is
another directory and keeps none. The mark is what tells one directory from another, so a
mark change is a new directory, never the old one: a checkout moved to another file system,
restored from a backup or copied in place is read under its path's id alone, a statement the
owner signed under another of its ids is refused there as another workspace's
(`statement_mismatch`), and the head memory holds it to its path's head. On a platform or a
file system that reports no birth time the mark is the device and inode alone: the same
directory read with and without one has two marks, and a directory created after another was
deleted can take over its inode and is then taken for it (held to the head seen of it, a
warning the owner accepts, and read under its ids). An earlier id counts
only in the registry's own form, the 36 characters of a UUID, and any other entry is
dropped, so no reader meets an id it cannot encode. A file of the form before this one,
keyed by registry id, ties no id to any directory, and a registration writes the current
form. The tab shows each workspace's earlier
ids. A process of the same user that writes the registry or `workspace-lineage.json` is
beyond what the workspace id catches, as one that writes the signer file is: adding an id
there makes a log copied from that workspace read as this one's, which is why the tab shows
them. A directory the registry does not know (a stdio session without the daemon's
registration, or the command line on such a path) is read with no workspace id:
`decision_view`, `verify` and `export` say so, and `export` refuses unless told to go on.
`workspace-lineage.json` is read as the head memory is, without following a link or waiting
and within bounds of size and nesting; when it cannot be read no earlier id is taken, and
the listing (`lineage_warning`), `decision_view` (`lineage_note`) and `verify` say so.

## Sources

[src/decisions/](../src/decisions/) (`validation.py` the fields and operations, `canonical.py`
canonical JSON and digests, `chain.py` the header checks and the chain, `webauthn.py` the
passkey checks, `statement.py` the signed statements, `spec.py` the pinned addenda,
`trust.py` what a reader knows beyond the log, `installed.py` how this installation opens a
queue, `printable.py` text with nothing in it hidden, `fold.py` the fold, what an opening shares
and the views, `store.py` the file and the export, `signers.py` the enrolled passkeys and
their origins, `heads.py` the daemon's memory of the heads it saw, `__main__.py` the command
line), [src/server.py](../src/server.py)
(`decision_update`, `decision_view`), [src/daemon/decisions_ui.py](../src/daemon/decisions_ui.py)
(the routes), [src/daemon/flows_ui.html](../src/daemon/flows_ui.html) (the tab), the
[gate](human-gate.md#sources) (`gate.py`, `action.py` the question about one action, `tools.py`,
`pages.py`, `allowed.py` and `guarded.py`), the
[specification](decisions-spec/0000-core.md), and the tests `tests/test_decisions_store.py`,
`tests/test_decisions_chain.py`, `tests/test_decisions_signing.py`,
`tests/test_decisions_quality.py`, `tests/test_decisions_tools.py`,
`tests/test_decisions_ui.py`, `tests/test_decisions_integrity.py` (the six security
reviews' findings, one scenario each, and the test that holds the code to the core's tables
of the fold's rules) and the `decisions*` scenarios of `tests/test_flows_ui_page.py`.

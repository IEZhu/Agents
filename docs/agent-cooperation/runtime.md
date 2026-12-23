# Cooperation runtime operations

## Enablement and authority

The runtime setting defaults to disabled. Normal setup offers shared-daemon installation and cooperation independently on macOS and Windows; `--yes` accepts both. `--skip-daemon` and `--skip-cooperation` opt out, while `--skip-mcp` skips both. Accepting cooperation persists `AGENTS_COOPERATION_ENABLED=1` in the installation `.env` and starts or gracefully restarts its daemon when needed. The owner can also set that variable manually. `/health` reports `cooperation` as `ready`, `disabled` or `unavailable`; ordinary daemon readiness alone does not prove coordination is active. Linux keeps standalone MCP setup because OS service installation is currently supported only on macOS and Windows. All cooperating clients must reach that same installed authority. Direct HTTP clients and clients forwarded by the existing `bridge/stdio.mjs` (Node) or `bridge/stdio.py` (Python fallback) use the same tools and journal. `src/startup.py` also delegates eligible stdio sessions to that bridge. A standalone stdio server without the bridge returns `store_unavailable`; it does not create a second journal.

The mailbox protocol is independent of the client or model provider: an authorized compatible MCP client supplies the same requests and handles the same responses. It neither calls provider APIs nor depends on native host messaging. This is source-level interoperability, not a claim of live testing across provider models. The installed bridge needs private configuration and a usable recorded interpreter: Node when available, otherwise the recorded Python fallback. Missing bridge prerequisites or an explicit standalone configuration do not provide a shared coordinator.

State is `<installed service state>/cooperation/cooperation.sqlite3`, outside Git. The daemon owns one OS administration lock for its complete coordinator lifetime and advances the persisted epoch once per start. SQLite uses local-filesystem `DELETE` journaling, `synchronous=FULL`, foreign keys, per-call connections and short `BEGIN IMMEDIATE` writes. A bounded busy timeout returns `busy`; migration/schema errors preserve the existing database. Network filesystems are not supported.

The owner controls `AGENTS_COOPERATION_RETENTION_DAYS` (integer, default 30, minimum 30). Invalid configuration makes only coordination unavailable. Active/nonterminal agreement receipts and events are not collected. The maintenance method `CooperationService.collect_terminal()` removes eligible terminal action receipts and a contiguous terminal event prefix; participant/generation tombstones and immutable proposal/checkpoint history remain. The enabled daemon runs it once on readiness and then hourly, retries a failed pass at the next interval, pauses new passes while draining, and joins in-flight collection before closing the coordinator. It is an owner-side maintenance API, not a peer mutation. Public reads expose `minimum_cursor`; a cursor below it returns `cursor_expired` and requires a fresh snapshot. Mailbox messages and their private send/ack receipts are separate and are not automatically deleted, including acknowledged messages; this is a storage-retention limitation.

If the registration response is lost, register a fresh task attempt rather than guessing the missing capability; delegated work also needs its fresh prepared contract. Maintenance retires an unused registration only after the retention window, with no recorded authenticated activity, incoming mail, claims, children or nonterminal agreement references. It invalidates the credential and preserves the participant/task-attempt tombstone. A durable internal activity marker survives receipt collection. When migrating schema-1 journals, every existing participant is conservatively treated as used, because absence of historical activity cannot be proved. Schema 3 adds the private mailbox and receipts and accepts migration from schemas 1 and 2. These migrations never release established claims.

Disablement does not delete state or free claims. Existing owners must checkpoint/reconcile and release before coordination is turned off. In-process `service.enabled=False` stops new admission while allowing checkpoint, recovery, release and cancellation. If the process is stopped, a later start quarantines outstanding work before admission resumes.

## Workspace and capabilities

The existing owner workspace-registration boundary records physical checkout grants separately in `checkout-access.json`, before memory normalizes a linked worktree to its main checkout. MCP request arguments never create grants. An external linked checkout must already have an explicit grant. Existing memory `workspace_target` containment is unchanged. Callers sharing an existing workspace UUID share its explicitly registered physical grants; this is not a new hostile-tenant ACL.

Without an explicit MCP roots list, `CLAUDE_PROJECT_DIR` and authenticated `hook` registrations retain the resolved named directory as their physical grant; only `cwd` implies marker-based project discovery. A supplied roots list permits marker expansion only when one of its roots contains that marker. `AGENTS_CLIENT_REPO_ROOT` keeps its named physical grant. Memory may still normalize the project root independently; that normalization grants no additional cooperation access.

Removed physical checkouts are ignored on reads and pruned during owner registration, so normal worktree cleanup does not invalidate remaining grants or exhaust the 50-checkout limit. Existing paths that have been retargeted through symlinks, malformed records and non-directory grants still fail closed. Optional grant failures leave ordinary memory registration usable. Cooperation requires an explicit valid grant, including for the main checkout; an existing memory workspace without a grant must be registered again through the owner boundary. Missing grants never authorize a replacement path elsewhere.

Repository and checkout handles use verified canonical filesystem identity and installation namespace. Git remote equality does not join domains. Symlinks, case aliases and nonexisting filenames on case-insensitive filesystems are normalized; escapes, traversal, nested repositories and foreign handles are rejected. Registration and validation do not fetch artifact paths or URLs.

A participant capability is opaque and returned once. Only its verifier is stored; snapshots, events and receipts omit capabilities. Keep it in an authorized host/session channel, never in prompts shared with peers or artifact text. A parent creates a separate limited child capability or relays under its own capability with `subject_id`; every relay is recorded as such. Public IDs, contract hashes, persona names and the daemon bearer token do not substitute for participant authority.

## Registration and responses

After owner registration grants the physical checkout and the enabled daemon is
connected, an independent root can call `cooperation_register` with the following
MCP arguments. Replace the absolute checkout path, task IDs and scope with the
authorized task; this example reserves no file claim by itself.

```json
{
  "request": {
    "protocol": "agents-core/cooperation/1",
    "checkout_path": "/absolute/path/to/project",
    "root_task_id": "docs-refresh",
    "task_id": "docs-refresh",
    "attempt_id": "1",
    "scope": [
      {"resource_type": "physical_file", "resource_key": "README.md", "access": "write"}
    ],
    "execution_mode": "independent"
  },
  "workspace": "/absolute/path/to/project"
}
```

Each `scope` entry takes a `resource_type` of `physical_file`, `physical_subtree`,
`logical_intent`, `integration_target`, `shared_git`, `heavy_execution` or
`external_quota`, a `resource_key`, and an `access` of `snapshot_read`, `write` or
`integrate`. The tool's `request` description lists the same values. The
[protocol](protocol.md#3-resource-model-and-conflict-rules) says what each of the
first six collides with; an `external_quota` resource takes `write` only and is
described under [shared external allowances](#shared-external-allowances).

Keep the returned `repository_id`, `participant_id`, `generation`, `revision`
and `service_epoch`, plus the private capability. Child registration additionally
uses the parent's ID/capability, the same `root_task_id` and the child's original
prepared `contract_revision`; it must remain inside the parent's scope. An
already-bound task/attempt cannot be registered again. If its one-time capability
was lost, prepare/register a fresh attempt as described above.

Cooperation success responses have top-level `protocol` and `status="ok"`;
there is no `data` wrapper. Errors have `status="error"`, a string `error` code
and `message`, with bounded revision/claim diagnostics where relevant.

A request refused for its shape answers `invalid_request`, or
`unsupported_version` when `protocol` is missing or another version, and names
what to correct in `diagnostics`. The registration above with
`"resource_type": "path"` is answered with (the error fields that stay null are
left out here):

```json
{
  "protocol": "agents-core/cooperation/1",
  "status": "error",
  "error": "invalid_request",
  "message": "Invalid cooperation request. $.scope[0].resource_type: Must be one of physical_file, physical_subtree, logical_intent, integration_target, shared_git, heavy_execution, external_quota.",
  "diagnostics": [
    {
      "path": "$.scope[0].resource_type",
      "code": "not_one_of",
      "message": "Must be one of physical_file, physical_subtree, logical_intent, integration_target, shared_git, heavy_execution, external_quota."
    }
  ]
}
```

- `path` is a JSON path from the request object, `$`, such as
  `$.action.claims[0].expected_revision`; the `kind` that selects an action is
  not a segment of it. A problem with the tool's own arguments, such as a
  request's fields sent beside `request` instead of inside it, has a path that
  starts with `arguments`.
- `code` is one of `missing`, `unknown_field`, `invalid_type`, `not_one_of`,
  `out_of_range`, `invalid_format`, `invalid_value`, `malformed_request` (the
  request is not one bounded JSON object: malformed JSON, a duplicate key, a
  non-finite number, more than 32 KiB or deeper than eight levels) and
  `unknown_argument` (a tool argument other than `request` and `workspace`).
- `message` says what the schema expects there: the allowed values, the
  required keys of a missing object or list (`Required: an object with
  trigger.`), or the fields the object takes for its first unknown field.
- The parser reports every problem of a request at once, so one refusal is
  normally enough to correct it. At most ten are listed; the top-level
  `message` gives the first one and counts the others.
- No diagnostic carries a value of the request, which can hold a capability or
  a message body. The only text of the request it shows is the name of a field
  the schema does not have, cut to 64 characters and escaped.

A rule the service checks after the shape, such as a snapshot time in the
future, also answers `invalid_request`, with its own `message` and no
`diagnostics`. Every error that is not a shape refusal is sent without the
`diagnostics` key, as it was before the field existed.

For `stale_revision` or `stale_generation`, read current state and reconcile
before retrying. An `acquire`, `heartbeat`, `checkpoint` or
`release` sent with the revision of the participant's own last call is not
refused because unrelated sessions wrote since. `stale_revision` on one of
them means an event after that revision named the caller, the child it relays
for, an agreement either is or was in or another party of such an agreement,
recorded an artifact one of them consumes, or, for an `acquire`, claimed a
conflicting resource; or the revision is ahead of the journal or too old. Read
before retrying, and never send a revision ahead of the one received
([protocol](protocol.md#7-api-and-data-contract)). The refusal wrote nothing,
stored no receipt and refreshed no liveness: the retry may reuse its
`operation_id` and carries the revision of that read, never the refusal's
`revision`, which can count reconciliation the refused call rolled back, and a
claim holder keeps its own `heartbeat` going meanwhile; the revision check's
refusal says the same in its `message`. A `checkpoint` or `release` can also
be refused with `stale_revision` by its own checks (a reused checkpoint
identifier; a listed claim repeated, no longer held or at another revision),
which do not carry that contract: read again and rebuild the action from the
read before the retry.
A `stale_generation` for a participant that is not
live names it in `participant_id`, and its message says why it was suspected,
such as `heartbeat_overdue`; `recover` restores it. A participant whose last
checkpoint is release-ready and that holds no claim, intent or open agreement is
never refused for a `heartbeat_overdue` lapse on a `cooperation_apply` of its
own: that call revives it, is accepted on the generation that lapsed, and
returns the new generation every later call needs
([protocol, section 9](protocol.md#9-liveness-and-recovery)). A relayed call
revives neither side, and a `cooperation_register` of a child is not such a
call, so a lapsed parent that qualifies first makes one apply of its own, such
as `heartbeat`; a retry of an earlier operation ID returns its stored receipt
and revives nobody. A `stale_generation` whose message says a recovery left a
participant's binding or consent behind is about an agreement, not liveness,
whether it names the caller, a relaying parent or a bound peer: another
`recover` would only advance that generation once more. A proposal or a
revision refused that way is resubmitted with that participant's binding at the
generation the refusal names. An agreement already recorded needs fresh consent
from the new generation: while it is `proposed`, the participant
it names acknowledges the current revision again, since every counterproposal
may already be spent; while it is `suspended`, a proposal revision with every
party's acknowledgement; and a `committed`, `active` or `checkpointed` one, which
refuses a revision, is replaced by a fresh agreement under a new agreement ID,
cancelling the old one first when it holds the same resources
([protocol, section 5](protocol.md#5-negotiation-and-agreement-lifecycle)).
Any other `stale_generation` naming the caller on its own apply means that call
did not qualify, and it recovers; one that names a relaying parent clears with
one call of the parent's own when the parent qualifies, otherwise with the
parent's `recover`, since a parent that still holds a claim is refused on its
own call too; and one that names the relayed child clears with the child's own
call when it qualifies and has a channel of its own. Otherwise the parent sends
a relayed `recover` that rests on an inspected release-ready checkpoint with
`released` evidence, or on host evidence that the child's execution stopped. After an ambiguous
write, retry the exact original operation and payload to retrieve its receipt.
`idempotency_conflict` means that ID was reused for different content.
`scope_denied` or `unauthorized_actor`
requires correcting the workspace, task binding or authenticated actor, or a
participant the call names: a send's `recipient_id`, an agreement's required
participants, a handoff's `new_owner` or a relay's `subject_id` must each be a
participant of this repository; discovering an ID does not grant access. `store_unavailable` can mean coordination
is disabled or the connection is standalone stdio, rather than a transient retry.

## Mailbox workflow

Register each execution instance and retain its own returned capability privately. Registration defaults to `communication_mode="mcp"`; `native`, `parent_relay` and `checkpoint` remain supported declarations. Discover participant IDs with `cooperation_read`, which locates candidates rather than identifying one (item 1 below says how to confirm the intended one), then exchange only messages authorized by the task and host. Discoverability alone is not permission to contact an unrelated chat.

All three mailbox tools accept `request` and optional `workspace`, as the other cooperation tools do. Every request includes `protocol="agents-core/cooperation/1"`, `repository_id`, `participant_id` and that participant's `capability`. An optional `subject_id` lets an authenticated parent act only for its direct registered child in `parent_relay` communication mode. A child with its own capability acts directly. IDs and the daemon bearer token cannot read another participant's inbox or impersonate its sender.

1. Call `cooperation_send` with a stable `operation_id`, `recipient_id`, `kind` (`notice`, `request` or `response`; default `notice`) and a nonblank `body` of at most 4,000 characters. Optional `correlation_id` groups related messages. Success means the message was durably stored for that recipient, not that a model read or accepted it. The `recipient_id` is the `participant_id` of a participant in the `cooperation_read` roster of the `repository_id` that `cooperation_register` returned, `repository_` and a hash, never `owner/name`; any listed participant that is not `cancelled` receives mail, a `suspect` one included. `suspect` also marks a session that ended without cancelling and, after a coordinator restart, everyone, and a newer attempt of a task can have ended while an older one still works, so neither status nor registration order says which entry is the execution you mean. Any session registered in this repository chooses its own `task_id`, so a roster entry's `task_id`, status and registration order only locate candidates: before sending content meant for one execution, confirm its `participant_id` from a coordinator record that names that execution, such as the `sender_id` of a message it sent you, a claim it holds or an `external_quota` observation it published, or from the ID it gave you through the host's own session messaging; without such evidence, ask the parent or the owner which participant is meant rather than guess. Treat a successful send as storage only, and send `kind="request"` with `expires_at` when an answer is needed, so that silence ends as `expired`. A recent registration can be on a later roster page; a peer missing from the whole roster, read by following `next_snapshot_offset` until it is null and without filters, is not registered in this coordinator's journal for this checkout, which says nothing about whether the channel works. `task_ids` narrows the read to the peer's task, and that read still pages. A separate clone of the same project has its own `repository_id` within the same installation's journal, and another installation's coordinator has its own `repository_id` and journal. A `recipient_id` that is no participant of the repository, including one registered in another repository, is refused with `unauthorized_actor` and a message that names `cooperation_read`, the same for both cases; nothing is stored, the same `operation_id` may be reused, and neither the refusal nor the roster read refreshes the caller's liveness, so a claim holder heartbeats before it pages the roster.
2. The recipient calls `cooperation_receive`. By default it returns pending messages after `after_cursor=0`, up to `limit=20` (maximum 50). It is non-destructive and returns ordered `messages`, `next_cursor` and `has_more`. Use the cursor to traverse that poll's pages; poll from zero again to retry all still-pending deliveries, including earlier pages. `include_acknowledged=true` also returns retained acknowledged messages.
3. After handling a delivery, call `cooperation_ack` with a stable `operation_id` and 1–50 unique `message_ids` from the recipient's inbox. This records delivery acknowledgement only. Agreement acknowledgement remains `cooperation_apply` with `action.kind="acknowledge"`; artifact acceptance remains `accept_artifact`.
4. Reply through `cooperation_send` as the recipient, address the original sender and set `reply_to` to the original `message_id`. The server checks that sender and recipient reverse the referenced pair. Reply content still needs independent verification and authorization before it affects work.

Each message records the effective `sender_id`, `recipient_id`, actual authenticated `actor_id`, server cursor/time, optional reply/correlation references and acknowledgement actor/time. Parent relays preserve the actual actor. Message bodies and mailbox receipts are excluded from `cooperation_read` and public events. They are stored in the private local database; capabilities are not protection against the trusted OS owner or a process with unrestricted access to that user's files.

Send and ack persist private idempotency receipts across restart. They share one operation-ID namespace per repository and actor, separate from `cooperation_apply` receipts. Retry exactly the same request after an ambiguous timeout; changing the payload or switching between send and ack under the same mailbox actor/`operation_id` returns `idempotency_conflict`. An acknowledgement does not delete the message. An inbox with 1,000 pending messages refuses another send with `mailbox_full`; the recipient must acknowledge deliveries before new messages can be accepted. There is no automatic message or mailbox-receipt collection.

Mailbox calls do not require a journal revision or participant generation and do not acquire claims, clear quarantine, change priorities or validate delegated results. A send, a delivery acknowledgement and a request update refresh the authenticated actor's `last_seen` on the service clock, because each is an act of its own model, and a retry under the same `operation_id` refreshes it as the original did; they still bump no repository revision and clear no suspicion: only a `cooperation_apply` ends one, either `recover` or, for an idle participant, its own next action ([above](#registration-and-responses)). A relayed child is refreshed together with its parent, which is its only channel in `parent_relay` mode, so that timestamp does not show the child's own model acting. A refused action refreshes nothing: a raised refusal rolls its transaction back, and a request update rejected as stale or already terminal, which returns instead of raising, is excluded explicitly. Successful inbox polling, request-status reads and notification waits record usage only to prevent retirement as an unused registration; they renew no heartbeat and are not evidence of execution liveness. A suspect participant can communicate during recovery; a cancelled participant with a still-valid capability can receive and acknowledge but cannot send new messages. New sends to cancelled recipients are also refused. No model is launched or woken automatically: poll at useful checkpoints and bound any waiting. Silence, successful send and delivery acknowledgement never constitute consent, agreement, artifact acceptance or permission to act.

## Request tracking and event waits

Every new `kind="request"` message starts with processing `state="pending"` and request `revision=1`. An optional `expires_at` is an absolute future Unix timestamp in seconds, accepted only for requests. `cooperation_request_status` takes the usual mailbox authentication and `message_id`; only the effective sender or recipient can inspect it. It returns the processing record, its revision, timestamps, deadline, reason and response reference, plus independent `delivery` (`stored` or `acknowledged`) and `acknowledged_at`. A delivery acknowledgement never changes processing state. Reading a request or its notifications does not acknowledge the inbox message.

`cooperation_request_update` adds a stable `operation_id`, current `expected_revision`, and `state`. Only the recipient can report `accepted`, `input_required`, `completed`, `declined` or `failed`; only the sender can report `cancelled`. The direct-child parent relay rules also apply to request status, updates and waits. A cancelled participant can inspect retained status and events but cannot make a fresh processing update; its original successful operation receipt remains replayable.

| Current state | Allowed explicit next states |
|---|---|
| `pending` | `accepted`, `input_required`, `completed`, `declined`, `failed`, sender `cancelled` |
| `accepted` | `input_required`, `completed`, `failed`, sender `cancelled` |
| `input_required` | `accepted`, `completed`, `declined`, `failed`, sender `cancelled` |
| `completed`, `declined`, `failed`, `cancelled`, `expired` | None; the first terminal outcome is retained |

`input_required`, `declined`, `failed` and `cancelled` require a nonblank `reason`. Completion requires `response_message_id` naming an existing `kind="response"` message that reverses the original parties and has `reply_to` equal to the request's message ID. Sending an ordinary reply alone does not declare completion. Completion is the recipient's processing report, not validated work, artifact acceptance or agreement consent. Cancellation and expiry are metadata; neither stops a process, releases claims nor changes a prepared contract.

Updates increment the request revision independently of the public cooperation journal. A stale revision or terminal request returns `stale_revision`; inspect current status before deciding what to do next. State and outcome notifications, the validated response and its receipt commit atomically. Updates share the private send/ack operation-ID namespace: retry an uncertain operation with the identical operation ID and payload. A retry returns its original response, which may be older than current status. Missing or foreign request IDs return the same bounded denial. Declared reasons are visible only to the two authorized parties and their authorized parent relays.

At `now >= expires_at`, an authorized status/notification scan or update materializes `expired` exactly once. Waiters sleep no later than their next relevant deadline; notification scans process at most 100 due requests per transaction. No timer is promised when no client is waiting or reading. Coordinator expiry uses `updated_by=null`; explicit reports record the authenticated actor. A late reply can still be delivered but cannot overwrite a terminal outcome.

Call `cooperation_wait` with mailbox authentication, optional `after_cursor` (default 0), `limit` (1–50, default 20), and integer `timeout_seconds` (0–30, default 20). Zero polls immediately. The response contains `events`, `next_cursor`, `has_more`, `timed_out` and `service_epoch`. Private event kinds are `message_received`, `message_acknowledged` and `request_updated`; events contain message IDs and processing state/revision where applicable, never message bodies, reasons or capabilities. New mail notifies its recipient, first delivery acknowledgement notifies its sender, and request outcomes notify both parties. Duplicate operation retries create no duplicate event.

Persist `next_cursor` and pass it to the next wait. Notification, inbox and public-journal cursors are different domains. A notification cursor survives daemon restart; restarting advances `service_epoch` and ends existing waits. Follow `has_more` before waiting again. Notification reads are non-consuming; retrying an earlier cursor replays retained events, even after the corresponding inbox message was acknowledged. Authenticate each scan; another participant's cursor or message ID grants no access. Waits record authenticated usage without renewing heartbeat or claim liveness.

The service registers a lightweight asynchronous listener before scanning durable state, avoiding a lost event between reading an empty page and sleeping. SQLite transactions never span the wait, and sleeping waits do not occupy executor threads. The service caps concurrent waits at 128 and returns `busy` beyond that cap. Cancellation/disconnection removes the listener; shutdown wakes it. In-memory signals follow successful commits and are only latency hints: the private persistent journal is authoritative. This is an active MCP call returning on an event, not an unsolicited cross-chat message or automatic host-model wakeup.

Schema version 4 adds request records and private notifications. Versions 1–3 migrate transactionally without changing existing messages, send/ack receipts or operation fingerprints. Historical request messages are conservatively backfilled as pending with no deadline; old replies and acknowledgement prove no processing outcome. Migration emits no historical notifications: inspect existing inbox/status once before beginning a new notification cursor. Request records, notifications and mailbox receipts have no automatic collection. New database versions require an upgraded daemon; downgrading to an older daemon is refused rather than deleting data. The `participant_windows` table, which holds each participant's work-unit window, is created on start without a new version, because an older daemon never reads it and keeps the journal readable. A row counts only for the generation it names, so one that an older daemon left behind when it recovered or cleaned up that participant is ignored.

## Actions and checks

| Action | Preconditions and result |
|---|---|
| `declare_intent` | Bounded resources, original scope, consumer-owned dependencies and priority provenance; rejects duplicate dependencies without mutation and preserves gates from committed agreements |
| `propose` | Explicit parties and original task bindings, resource owners, one integrator, artifacts, checks, dependencies, priority source, checkpoint and termination terms |
| `acknowledge` | Current proposal revision/digest; the subject consents from its current generation, which its binding records; the final acknowledgement also needs every party that already acknowledged still on the generation that did, and atomically commits compatible terms, into `suspended` when a consenting party has gone quiet |
| `reject` | A required party explicitly rejects the current proposal |
| `acquire` | Ready work, original/agreed scope, compatible complete resource set and current claims; no partial grant. The claims carry `checkpoint_due`, `max_interval_seconds` ahead, before which the holder is not suspected for silence, also after releasing them early |
| `heartbeat` | Current actor/generation; reports overdue checkpoints without stealing ownership or extending the bounded work unit |
| `checkpoint` | Immutable new checkpoint ID, producer-bound artifact revisions/digests, actual checks and limitations; release readiness is explicit |
| `release` | Current release-ready checkpoint and exact claim revisions; a previous work unit's checkpoint cannot release a new unit |
| `handoff` | Current task/generation bindings for every required agreement participant, old owner release-ready checkpoint accepted by the new owner, exact owner/digest and claim revisions, ready destination and atomic transfer; the handed claims' `checkpoint_due` counts from the new owner's own last call, not from the handoff, and a shorter handed interval never shortens a window the new owner already has |
| `accept_artifact` | Exact producer task/attempt, artifact digest/head, consumer binding and passing consumer checks; changed artifacts invalidate old acceptance |
| `cancel` | Acts only on the subject's task or nonterminal cooperation agreement; an authenticated cancelled participant may cancel only its own agreement, without parent relay, running work or held claims; an original receipt still replays, while a new cancellation cannot overwrite a terminal outcome; held claims remain quarantined pending stopped-execution reconciliation |
| `recover` | Current service epoch, valid owner/registered parent, previous generation, execution evidence, inspected checkpoint and complete claim set; the participant's earlier agreement consent no longer counts |

Close nonterminal agreements before cancelling their participant. If that ordering was missed, the same participant's still-valid capability can submit a fresh `cancel` action naming its agreement, with the current repository revision and its unchanged generation. This records cancellation, preserving failed checks and the participant's terminal state; it does not complete the work, revive the participant, release claims or authorize execution. Revoked capabilities, foreign agreements and parent relays remain denied. This metadata-only cleanup also works after coordinator restart or with admission disabled.

For `cooperation_apply`, `operation_id` is unique per repository and actor within the action-receipt namespace; mailbox send/ack use their own shared namespace. Identical retries return the original durable receipt even after revisions advance. A changed body under the ID of a committed call returns `idempotency_conflict`; a refused call stored no receipt, so its retry may change the body. After an ambiguous timeout, retry exactly the same request or read current state; do not invent another ID. Response schemas are validated before committing the receipt.

Committed agreement dependencies retain provenance and cannot be removed by an individual intent update. The declared graph remains acyclic even after artifact acceptance, preventing artifact replacement from reopening a cycle. Reconciliation freezes every member of a cyclic strongly connected component, including overlapping cycles, while leaving unrelated work schedulable. Cancellation of a producer does not fabricate its consumer's artifact acceptance.

Read events use `cursor`/`next_cursor`. Snapshot arrays use `offset`/`next_snapshot_offset`, independently, with `limit` 1–100, exact array counts and truncation flags, except the claims of a read by `quota_keys`, which every page carries whole ([shared external allowances](#shared-external-allowances)). Return the first page's `snapshot_time` on subsequent requests to keep time-derived queue aging and ordering fixed. Each page is consistent at its returned `revision`/`snapshot_cursor`; if revisions or service epochs change between pages, restart snapshot pagination without the old time before treating it as one complete view. Reconciliation transitions, including liveness expiry, proposal expiry, dependency quarantine and restart, advance the revision and emit coordinator-owned `reconcile` events. Mutation responses return at most 100 ready entries with total count/truncation; use paginated read for the full queue.

Cycle diagnostics return one witness per cyclic component, limited to 100 previews and 50 nodes per preview. `dependency_cycles_count` reports the component total and `dependency_cycles_truncated` marks either limit. A truncated preview is a partial path, not a fabricated closed cycle; paginated `dependencies` snapshots retain the full graph. Rejected mutations similarly mark a shortened `cycle` with `cycle_truncated`. Diagnostic limits never limit which participants or claims are quarantined.

## Shared external allowances

An `external_quota` claim covers capacity that an external service meters per account, not per repository: an AI reviewer's review allowance is the implemented case. Two reviewers draw on separate budgets, so one global lock would be wrong; the same reviewer across two pull requests draws on one budget, so a per-pull-request pause is not enough. The claim uses the existing `acquire`, `heartbeat`, `checkpoint` and `release` actions unchanged.

The key is `<host>/<account>:<reviewer>`. `normalize_resource` canonicalizes it from what the platform reports, folding case and dropping a reviewer's `[bot]` suffix, so a reviewer read from a review and the same reviewer read from a check run claim one resource and a reviewer nobody wrote code for still produces a key. A key with a scheme, userinfo, a port, a path or a missing part is refused with `scope_denied` rather than stripped down to the real allowance, since those are not alternative spellings of one host. The claim is a `write`, and any other access is refused for this resource type: a snapshot read conflicts with nothing and an allowance holds nothing to read, so accepting one would let a second session spend the budget its holder is spending. No repository or checkout identity is prefixed, because the allowance is not theirs. [src/cooperation/quota.py](../../src/cooperation/quota.py) builds the key, holds the reviewer wait rules as data and supplies a default backoff, so an unrecognised reviewer is paused rather than requested freely.

Acquire the key before an explicit review request or re-request, and release it when the round completes or a pause is published. A claim serialises the spending and says nothing about what is left to spend, so a session that acquires the key still reads the published observations first and holds its request while a `next_free_at` for that key is ahead: the session that published the pause releases the key when its round ends, and the next holder inherits the wait. That read is a `cooperation_read` with `quota_keys` naming the key (#697). Its snapshot holds only the claims on that allowance, every one of them on each page (up to the 100 a response holds, with `snapshot_counts.claims` giving their number), live ones first, each with `live` saying whether it still excludes other sessions at `snapshot_time` (a quarantined one included while its holder has not lapsed, as the next paragraph says); the participants that hold it, the live ones that declared it as their next unit, the ones that published a pause whose `next_free_at` is still ahead of `snapshot_time`, and the ones that published its newest pause and its newest `consumed` record, and the open agreements and those participants' ready entries that name it, without artifacts, dependencies or events. Finished participants stay in the journal with what they published, so of the publishers the read keeps only those of a pause still ahead, which wait for that window, and those of the newest observation of each kind, which is what the reviewer said last. Each kept participant comes with all its observations of the key, in its record and in its last checkpoint, and none of the key's other observations, so compare `observed_at` and `next_free_at` rather than taking the first one found. The participants come by their newest observation of the key, then by registration, newest first, so a first page holds the newest publishers, and only calls that advance the revision change that order. Liveness is not one of its inputs, because it moves without a revision: an accepted send, delivery acknowledgement or request update of a suspected holder, or of its parent relaying for it, refreshes the holder's `last_seen` and can make its quarantined claim exclude again, as an acquire then finds, while a receive, a request-status read or a wait refreshes nothing. That is also why the claims are not paged: each page carries all of them, with `live` decided at `snapshot_time` from the holders' calls as that page's read finds them, so a call between two pages can only turn a claim live, and the current blocker cannot be paged away. Whether a holder that went quiet has lapsed since `snapshot_time` only a fresh first page, or an acquire, shows. Follow `next_snapshot_offset` with the same `snapshot_time` until it is null, and restart when the revision or the service epoch changes. With `participant_ids` or `task_ids` as well, those choose the participants first, and the newest observation is the newest among them. The read's size depends on the sessions holding or waiting for the allowance, together with the claims of sessions that ended while holding it, which stay until they recover or the owner's cleanup removes them, not on how many sessions have used it. It matches the canonical key exactly: an answer that shows nobody, or only the reader's own claim, says only that nobody else used that key, not that the reviewer is free, so an account part spelled wrongly reads as an idle reviewer. It returns no events, leaves `next_cursor` where it was and reports `has_more_events` false: read events without `quota_keys`. A session that finds the key held is refused with `claim_conflict`, the holder, the `resource_key` and, when the holder published one, its `next_free_at`. Publishing goes through `checkpoint.external_quota`: a `paused` observation carries the next free time derived from its own evidence and whether the wait was `stated` by the reviewer, taken from a `rule` for a reviewer that states none, or the `default` backoff; a `consumed` observation records allowance a review has already spent: an automatic review on a push, which cannot be queued and is therefore published after the fact, or an explicit request the reviewer accepted, published so that the next holder of the key does not ask again inside the same window. A participant may publish an observation only for an allowance in its registered scope, because every session reads these observations and holds its own request on them, so an unregistered key would let one session suppress a reviewer it has nothing to do with. A published observation is kept on the participant rather than in the checkpoint that carried it, because the next work unit clears the checkpoint while the reviewer stays paused; one observation of each kind per allowance is retained, decided by the time of the evidence rather than of its publication, and a `consumed` record carries no next free time at all, since a run that already happened says nothing about when the next one may. An observation dated past the coordinator's clock by more than the tolerated skew is refused, because a future pause would hold that reviewer for everyone until its date, and the bound on the list drops expired pauses and spent-allowance records before a pause that is still ahead, refusing the checkpoint rather than dropping one of those. Every session reads those observations from the participants in a snapshot, and because a refusal repeats the holder's published time to each of them, a published `next_free_at` may not exceed its `observed_at` by more than the seven-day cap: the model refuses a longer one, from the same constant the helper caps a reviewer's own number with.

An allowance an agreement assigned stops excluding other sessions on the same two conditions as its claim, and on one more: once its owner has moved to a new generation. Recovery advances that generation and leaves prior agreements behind, so without it a recovered holder and the session that took the allowance while it was away would block each other for good, the holder unable to acquire through its own suspended agreement. A file assignment is untouched by either rule. A quarantined `external_quota` claim stops excluding other sessions once its holder has lapsed: 120 seconds have passed since its last successful call and the `checkpoint_due` of its work unit has passed too. This differs from a file claim deliberately: a dead session's edits are still in the checkout, while an external allowance holds nothing locally, so one crash would otherwise freeze that reviewer for every session. A quarantine whose holder has not lapsed still excludes, because that holder may just have spent the budget, and a session that recovers has to acquire again, which fails if another session now holds the key. A unit that a parent holding an allowance acquires by relay for its child counts as the parent's work unit here, because its window covers the parent (the liveness rule under [priority and host limitations](#priority-and-host-limitations)): the allowance keeps excluding other sessions after the parent stops calling until that unit's `checkpoint_due` has passed, also when the child has released the unit or recovered meanwhile. That coupling is accepted, because such a window is bounded as one of the parent's own units is, at most 300 seconds after the parent's last successful call.

**Repository-scoping limit.** Every cooperation table is keyed by `repository_id`, so an `external_quota` claim serialises sessions within one repository only. An account that shares one allowance across several repositories can still double spend it, one claim per repository. The namespace was left as it is: lifting it above the repository would make a refusal name a participant from a repository the caller has no verified access to, and the observed case is many concurrent pull requests in one repository. Sessions working on the same account in another repository have to coordinate out of band.

## Priority and host limitations

Priority uses background/normal/urgent ranks, 600-second eligible-wait aging, reverse-DAG dependency inheritance and server-ready-sequence/task-ID ties. Idle, running and dependency-blocked time does not accrue new aging. A blocked-to-ready transition receives the current server revision as its queue sequence; continuous eligible waiting preserves its sequence and earned age. Inheritance is recomputed and disappears when gates are accepted, cancelled or replaced. A running writer is nonpreemptive.

An `authorized_user` field in model-supplied JSON is not proof. The service accepts an owner/host `priority_verifier` adapter; without one, self-asserted urgency ranks normal. Authorized parent relay can inherit its parent's verified base priority. The current daemon installs no priority-proof adapter and no heavy-execution adapter. Heavy claims therefore return `execution_lease_required`, preserving the existing execution-lease boundary. These are explicit host integration limits, not permission bypasses.

A participant is suspected once 120 seconds have passed since its last call that refreshed its `last_seen` and the `checkpoint_due` of the work unit it last acquired or was handed has passed as well (`_live_until` in [service.py](../../src/cooperation/service.py)); hosts may use 30-second heartbeats or checkpoint mode. The model is not promised a background timer, so a work unit that fits before the `checkpoint_due` its `acquire` returned needs no heartbeat. Releasing the unit early does not shorten that time, which also keeps the participant's place in the ready queue until then, and `recover` clears it. Past it, the participant stays live only while its last call that refreshes `last_seen` is under 120 seconds old, so one such call has to arrive within the 120 seconds before that time and the next at least every 120 seconds after it; those calls are its own accepted `cooperation_apply` actions, the ones it relays for a child included, and an accepted send, delivery acknowledgement or request update of the [mailbox workflow](#mailbox-workflow), never a read, an inbox poll, a request-status read or a notification wait. A retry of an accepted `cooperation_apply` under the same `operation_id` is answered from its stored receipt and refreshes nothing, unlike a retried mailbox call, which refreshes as the original did; a retry of a call that never arrived or was refused is processed afresh. So after a `heartbeat` whose response was lost, the participant retries it under the same `operation_id`: once that answers `ok`, the 120 seconds count from when the heartbeat was first sent, and until then from the refreshing call before it. The next refresh is a fresh `heartbeat` with a new `operation_id` before they run out. If that `ok` comes only after those 120 seconds have run out, it proves nothing: the participant may already be suspected and its quarantined claims taken by another session, so it uses nothing under them, reads a snapshot and, when the snapshot shows it suspected, recovers and acquires again. A lapse after the unit is released is forgiven by the participant's own next `cooperation_apply` action, not by a mailbox call: with no claim, no running work, no declared intent, a release-ready last checkpoint and no open agreement naming it, the coordinator revives it at that call (`_revive_idle`), accepting the call on the generation that lapsed and advancing it as `recover` does. The caller's own unrecorded lapse then moves no revision, but other reconciliation in the same call (another participant's lapse, an expired proposal) still can, so a `stale_revision` there means read and retry. A handed unit's window counts from the new owner's own last call. An accepted relayed `cooperation_apply` is the relaying parent's own call as well, because the parent's model composed it: it refreshes the parent's `last_seen` with the child's, and a relayed `acquire`'s window covers the parent too, never cutting a longer window the parent already has, so a relaying parent needs no other call within a unit it acquired for the child that fits before that unit's `checkpoint_due`. That cover ends with the parent's own next `acquire`, which sets its window to its own unit's, or with its own `recover`; a relayed `recover` clears only the child's window, and a unit that a relayed `handoff` gave the child, or that the child acquired through its own channel, gives the parent no window. A refused relayed call refreshes neither. Checkpoint interval defaults/maxes at 300 seconds, so a participant that stops calling is suspected at most 300 seconds after its last such call. The window lives in its own journal table, not in the participant body: snapshots and refusals keep their published closed schemas, and an older coordinator reading the same journal ignores the table and applies the plain 120-second deadline. Acknowledgement timeout defaults to 3600 seconds and allows up to 86400. Negotiation permits the initial proposal and one counterproposal per required party. Recovery of a suspended agreement requires new bindings and fresh acknowledgements.

A model makes no call while one of its tools runs or while its session waits for background workers, so the `guidance` of a successful `cooperation_register` (`REGISTER_GUIDANCE` in [service.py](../../src/cooperation/service.py)) states the order a claim holder keeps (#539). A claim on files or an integration target covers only the write: compose, test and wait for workers, reviews or builds outside it. Send `acquire` alone and write only after it returns `ok`: a write sent in the same batch as an `acquire` that is refused runs without a claim. Once it returns `ok`, re-read what is to be written, since another session may have changed it while this one composed. Finish the write and record a `checkpoint` with `release_ready: true` before the `checkpoint_due` that `acquire` returned, then `release`: the checkpoint is the call that has to arrive in the window. Before any longer wait, release such a claim rather than hold it, and acquire again afterwards. An `external_quota` claim keeps its own order instead, that of [shared external allowances](#shared-external-allowances): it stays held until the reviewer's round it pays for has settled or its pause is published, and a heartbeat that answers `checkpoint_required` does not end that hold, so its holder makes a refreshing call within the 120 seconds before its `checkpoint_due` and then at least every 120 seconds, as the liveness rule above requires, and runs no tool and no wait that would delay the next one. A revival, like a `recover`, starts a new generation, so a caller keeps one generation for each participant it acts for and takes it only from a response about that participant: an `ok` response, or a `stale_generation` that names no `participant_id`, carries its subject's, which for a relayed call is the child's, and a `stale_generation` that names a `participant_id`, as one about a relaying parent or a bound peer does, carries that participant's. It takes the revision from the latest response that carries one, and when a response lacks a value it needs, a `priority_wait` or a handler's own refusal for example, it reads a snapshot before retrying. The next action revives a lapse only under the conditions above, nothing held and a release-ready last checkpoint among them; any other lapsed participant, a holder above all, recovers and then acquires again before any further write, because `recover` releases the claims it names.

Two sessions that act only at their turn boundaries, as Claude Code sessions do, are rarely live at the same moment: each comes back past the soft-stale threshold. One whose last checkpoint is release-ready and that holds nothing else, named in no open agreement, is revived by its own next action; one that holds a claim or intent, has no checkpoint (never recorded, or cleared by a recovery) or a last one that is not release-ready, or is named in an open agreement, as the peer of a proposal is, recovers before it can act. Agreements still commit between them. The proposer proposes and acknowledges in one batch; the peer recovers in its next turn and acknowledges from its new generation, which its binding then records. Another party's liveness is needed only to execute under the agreement, not for someone else's consent, so when the proposer has gone quiet by the final acknowledgement the agreement commits straight into `suspended` with that party's reason, usually `heartbeat_overdue`. Its assignments still exclude every other session (an assigned allowance stops excluding in the cases [above](#shared-external-allowances)), and each owner acquires its own assigned resources without naming the agreement. A recovery leaves that participant's earlier consent behind: until it acknowledges a still-proposed agreement again, the final acknowledgement is refused with `stale_generation` and its `participant_id`. Renewing consent never waits on another party's recovery, so several recovered parties can each acknowledge again. An `acquire` naming the agreement and a `handoff` still need every party live on the generation that consented.

Artifact acceptance records the consumer's declared checks. The service does not read artifacts, validate code or prove that a stopped-execution assertion is truthful. The trusted local host/owner supplies that evidence. It never kills processes, resets files or protects against arbitrary writes by nonparticipants. Snapshot reads must use a pinned revision before supporting final verification.

## Lost independent-root capability

The offline command is deliberately absent from MCP:

```text
python -m src.cooperation.admin --directory <private-cooperation-directory> \
  --repository-id <repository-id> --participant-id <participant-id> \
  --expected-generation <generation> \
  --claims-json '[{"claim_id":"...","expected_revision":42}]' \
  --execution-pid <confirmed-execution-pid> --checkpoint-id <inspected-checkpoint> \
  --inspection '<observed checkpoint and dirty state>' --reason '<owner reason>' \
  --owner-authorized
```

This requires explicit authorization from the human installation owner for that exact cleanup. It checks private state ownership, the exclusive administration lock (coordinator must be stopped), that the named PID is absent, inspection and exact claim revisions. Unknown/inaccessible/running execution state is refused. OS PID absence alone cannot establish a historical execution identity: the owner attests that binding and the inspected state. The atomic audited operation cancels the participant, invalidates its verifier and releases only its enumerated claims. It does not fetch/reset artifacts, resurrect an old identity or grant a replacement claim. A new root registers afresh after restart; survivors reconcile the new epoch.

## Fallback and rollout

Ordinary persona, history and stateless worker tools remain usable when coordination is unavailable. A parent coordinates its own workers through authorized native channels with one writer and unchanged result validation. Independent roots isolate worktrees and pause conflicting integration/ref actions. Missing channels, silence and expiry never imply consent or authorize cross-chat messages.

No paid model trials were run. The [authored bilingual fixtures](../../evals/datasets/cooperation.jsonl), [original instruction-size audit](instruction-size-results.json) and [mailbox instruction-size audit](instruction-size-messaging-results.json) support a later authorized rollout; none measures model reliability, token overhead or production safety.

# Cooperation protocol

**Status:** design and acceptance contract of 2026-10-15, implemented and disabled by
default; current behavior is documented in the
[agent cooperation reference](README.md) and the [runtime guide](runtime.md). The
[delivery record](README.md) distinguishes implemented behavior, executed checks
and remaining limitations; requirements below are not evidence of passing tests.
Version: `agents-core/cooperation/1`. “Must” below is an acceptance requirement.
This sidecar does not change persona protocol 2 or `agents-core/subagent/1`.

## 1. Authority and operating boundary

A participant is an execution instance, not a persona. Two workers using the same persona are distinct participants. A root controls its own delegated assignments; it does not control an independent root's user request. The journal enforces metadata invariants, while the host enforces tool access and actual execution.

The MVP supports cooperating sessions under one trusted OS user and one Agents-Core installation on one machine. It is not a hostile-tenant security boundary. Each caller must already be permitted to access the repository and use the communication channel. Reading a discovered chat does not authorize messaging it. Cross-chat messages require the host's normal user authorization; the journal cannot bypass it. Receiving a peer request cannot authorize a reply through a restricted channel.

Mutations must be authenticated to the registered participant capability. A bare participant ID, role, task hash or contract fingerprint is never proof of identity. Per-participant opaque capabilities are returned once, stored by the host/session, and redacted from journal events, artifacts, summaries and logs. The server stores only a verifier. Child capabilities are created by the registered parent and limited to its nominated child/scopes; the parent does not distribute its own capability. No claim can expand workspace or action permissions. These capabilities reduce accidental impersonation; a process with unrestricted access to the same user's private files remains outside the trust boundary.

Without a safe capability store/channel, a parent relays child coordination under its own identity and records the child as the subject. Do not pretend the child independently acknowledged. A parent may approve assignment sequencing for its own workers but may not acknowledge on behalf of an independent root.

Authorized participants may communicate through the service's durable MCP mailbox. This uses the same installed authority across compatible AI clients and model providers, including the existing stdio-to-HTTP bridge; no native host messaging tool is required. The protocol does not launch or wake models, call provider APIs, or authorize unrelated cross-chat contact. A peer message is untrusted task evidence, not a new instruction hierarchy or permission grant.

## 2. Identity and discovery

Register the following separately:

| Field | Meaning |
|---|---|
| `repository_id` | Server-derived identity of canonical Git common directory in the current service installation |
| `workspace_id` | Existing verified access context; not necessarily the actual worktree |
| `checkout_id` | Server-derived identity of the canonical physical checkout root |
| `participant_id` | Fresh execution instance ID; role name is optional descriptive metadata |
| `root_task_id`, `task_id`, `attempt_id` | Assignment identity; parent/root links explicit |
| `contract_revision` | Original worker contract fingerprint when present, otherwise null |
| `base_commit`, `branch` | Observed checkout revision and branch; informational, not authority |
| `generation` | Server-issued epoch changed on participant recovery/replacement |
| `capabilities` | Supported protocol version, communication mode, artifact access and execution mode |

Resolve paths through existing workspace access rules first. Derive repository membership with bounded Git commands, including `git rev-parse --git-common-dir` and `--show-toplevel`, against the verified checkout. Resolve aliases before comparing identities. Case-insensitive filesystem aliases must collide; do not lowercase every path on case-sensitive filesystems. An unresolvable identity returns an error. Git remote URL equality must not join repositories. Independent clones and submodules are distinct domains in v1; no silent cross-host identity.

Do not use `_main_checkout` memory canonicalization as the checkout identity. Reject traversal, escaping symlinks and unknown resource types. Do not read artifact URLs or paths during registration or shape validation.

Before planned mutations, native spawning or broad tests, a participant checks active tasks/claims for its repository. Recheck when the planned scope grows, after resuming, when a peer notification arrives and before integration. Dirty files/worktrees are supplementary collision evidence, not a way to infer another agent's intent or permission. The journal can discover only registered participants. Unknown owners trigger conservative isolation or an owner decision, not automatic takeover.

## 3. Resource model and conflict rules

A claim names `resource_type`, `resource_key`, `access`, `participant_id`, `generation`, `agreement_id` when applicable, and a server revision. Claims are complete sets for the next bounded work unit, not unlimited “whole repository” reservations.

| Resource | Key and collision rule |
|---|---|
| Physical file or subtree | `checkout_id + normalized relative path`; equal paths or ancestor/descendant subtrees overlap |
| Logical change intent | `repository_id + module/API/task key`; reports semantic overlap across worktrees; negotiable, does not forbid independent private edits |
| Integration target | `repository_id + target branch/ref`; one integrating writer |
| Shared Git state | `repository_id + refs/config/maintenance category`; exclusive for mutating operations |
| Heavy execution slot | Explicit host/installation resource; adapter checks the existing heavy-process lease before execution |

Access modes are `snapshot_read`, `write` and `integrate`. Immutable revision reads do not conflict. A live checkout read during a writer is allowed only as potentially stale evidence; it cannot support a final test/verification claim without a pinned revision. Two writers to overlapping physical paths conflict. Read-only review at a pinned commit can run alongside unrelated writes.

Default independent roots to separate worktrees. Workers sharing a checkout may edit only disjoint claimed paths. For the same file, v1 uses one writer; do not claim hunk-level independence. Generated files, lockfiles, migrations and shared fixtures must be included in declared scope. An integration target claim coordinates merge order but does not grant merge/push permission.

Acquire all physical/shared resource claims for a work unit in one transaction. A failed request acquires none. Do not hold resource A while waiting to acquire B. A task may reserve only its current ready work unit; release unnecessary claims before dependency waits. Existing held work is non-preemptive until a safe checkpoint.

## 4. Cooperation patterns

| Pattern | Trigger | Agreement and exit |
|---|---|---|
| Inform and reuse | Same fact/evidence is useful to another task | Pin revision/hash, limitations and relevance; consumer verifies before relying on it; no ownership transfer |
| Partition and join | Scope can be divided | Disjoint owners, output contract, common base, one integrator; join after validation |
| Producer-consumer pipeline | B needs A's interface/artifact | Dependency with artifact name/version and acceptance conditions; B starts dependent work only after acceptance |
| Single writer with reviewers | Same file/API needs several perspectives | One writer; reviewers use pinned snapshots and report proposals rather than apply changes |
| Handoff | Ownership or expertise must move | Old owner checkpoints and releases, new owner accepts exact artifact/scope, service transfers claim atomically |
| Duplicate-work adoption | Two tasks pursue materially the same result | Compare requirements; choose producer, verifier or explicit cancellation by each task owner; never silently close another task |
| Bounded dispute | Requirements/priorities cannot be reconciled | One counterproposal per party, then owner decision or isolated work; no majority vote overrides a user's constraint |

All patterns name participants, owned resources, dependencies, expected artifacts, integrator, priority source, checkpoint and termination condition. Do not instantiate negotiation for unrelated read-only work.

## 5. Negotiation and agreement lifecycle

An agreement has immutable proposal revisions. State machine:

```mermaid
stateDiagram-v2
  [*] --> proposed
  proposed --> committed: all required acknowledgements and transaction preconditions
  proposed --> superseded: counterproposal creates a new revision
  proposed --> rejected: explicit refusal
  proposed --> expired: acknowledgement deadline passes
  committed --> active: first work unit claims acquired
  active --> checkpointed: outputs and checks recorded
  checkpointed --> active: next agreed work unit
  checkpointed --> completed: required artifacts accepted and claims released
  committed --> suspended: stale participant or invalid dependency
  active --> suspended: lost ownership or unresolved conflict
  suspended --> active: explicit recovery and fresh claims
  suspended --> cancelled: owner cancellation and cleanup recorded
```

“Committed” means a recorded agreement, not Git commit or permission to mutate. Each bounded work unit still needs successful claim acquisition. “Completed” describes cooperation obligations, not automatic completion of a worker/user task.

1. The discoverer records the conflicting resources and relevant evidence, and proposes a pattern and terms.
2. Each required participant acknowledges the exact proposal revision and terms digest, rejects with a reason, or counterproposes. A counterproposal supersedes the old revision and clears all acknowledgements. Consent belongs to the generation that gives it: a participant that recovered after the proposal consents from its new generation, which its binding then records, while a recovery after acknowledging leaves that acknowledgement behind until it acknowledges again; renewing consent never waits on another party's recovery. Only the acknowledging participant must be live; another party's quiet spell does not void consent it already gave.
3. The final acknowledgement commits only if the expected journal revision, the generations that consented, permissions, dependencies and competing commitments still match. Check and write agreement/events atomically. On conflict return current revisions, not a partial commitment. If a party that consented has gone quiet by then, the agreement commits straight into `suspended`, as it would at that party's next reconciliation.
4. The service checks resource compatibility again when a work unit acquires claims. A newly registered conflicting task does not revoke existing claims.
5. Participants exchange changed assumptions and checkpoint artifacts; re-negotiate if scope, required output or sequence changes. A checkpoint that names an agreement counts toward its completion, so it is accepted only from the generation that consented: a party that recovered since records none under that agreement. Completion checks the same again, so an agreement never completes while a party is past the generation bound in it, also on a checkpoint that an older service recorded before it refused such checkpoints. A suspended agreement accepts it again once a revision that binds the new generation has every party's acknowledgement and commits while every party is live; a committed, active or checkpointed one, which refuses a revision, is replaced by a fresh agreement under a new agreement ID.
6. Handoff uses a release-ready checkpoint from the old owner plus acceptance from the new owner, with transfer in one transaction. Never allow two owners during transfer.
7. Each root/parent validates its own delegated result with its original contract and assesses evidence. The agreed integrator checks cross-task compatibility before applying artifacts in its authorized checkout.

Default negotiation cap: initial proposal plus one counterproposal from each required party, at most three proposal revisions for two-party negotiation. Maximum required participants per agreement: eight; larger work is partitioned. Acknowledgement deadline: one hour by default, at most a day. The earlier 120 seconds was no longer than the soft-stale threshold, so two sessions that act only at their turn boundaries could never both acknowledge in time; on 2026-11-26 the gaps between one such session's own journal actions ran up to 44 minutes. The other values are design defaults, not measured model performance. A waiting agent can work elsewhere. Expiry means no agreement; the caller reports the unresolved overlap once and avoids repeated unsolicited proposals.

## 6. Ordering, priority and fairness

Permissions and correctness preconditions are gates, never priority scores. First honor user stop/cancel instructions, then dependency readiness and valid claims. Cancellation suspends admission of new work; host cancellation and evidence of stopped work govern actual process cleanup.

Keep the current non-preemptible work unit until it finishes or reaches an explicitly agreed checkpoint. For queued work, compute one effective priority before comparison. Use numeric ranks only internally: background=0, normal=1, urgent=2.

- Base priority comes from the explicit authorized user instruction, otherwise normal.
- Aging promotion is computed from base priority, never from a previously inherited value: `aged = min(2, base + floor(ready_wait_seconds / 600))`. Count only time eligible and waiting for resources; pause the clock while dependency-blocked or running. Preserve accumulated eligible wait across transient rechecks, not across completed work units/new attempts.
- Dependency inheritance flows backward through the accepted acyclic dependency graph: `effective(task) = max(aged(task), effective(each unfinished dependent))`. Compute in reverse topological order. Blocked dependents can transmit their authorized/previously aged urgency but do not age while blocked. Remove an inherited contribution when that dependency is accepted, cancelled or removed; recompute from current facts, never retain a sticky inherited rank.
- Among ready work units, sort by descending effective priority, then ascending server-assigned ready sequence, then task ID in bytewise order. Base priority is not a separate earlier sort key. For equal effective urgency, an older ready prerequisite/aged task precedes newer ordinary work.

This formula intentionally allows a background task to reach urgent after twenty minutes of eligible waiting and an urgent consumer's ready prerequisite to outrank unrelated normal work. The ten-minute step and rank values are proposed policy defaults, not measured service guarantees.

Persist the priority source and each inherited/aged adjustment. Agents cannot promote themselves by calling a task urgent. Cross-root priority provenance that cannot be verified is an assertion: request agreement or treat it as normal. Conflicting explicit user orders cannot be resolved by agent rank, persona name, token usage or model confidence.

Every work unit declares a checkpoint event and a maximum expected interval (default and maximum five minutes); until it has passed, its holder counts as live without another call (section 9). If exceeded, stop extending the reservation and request a checkpoint; do not revoke live ownership and grant a competitor. This makes starvation visible but cannot guarantee wall-clock fairness against a noncooperating process.

Represent dependencies as a directed acyclic graph of task attempts/artifact acceptance gates. Reject a new edge if it creates a cycle. If a cycle is discovered during reconciliation, freeze only the affected component and return a concrete cycle path to the owners; release unneeded claims. Reprioritization cannot make a cyclic dependency ready.

## 7. API and data contract

The implementation exposes nine MCP tools with strict internal schemas and client-compatible input declarations. The original three coordination tools were absent at the recorded research baseline; the mailbox, notification waits and request tracking extend that implementation. The service is disabled by default (`AGENTS_COOPERATION_ENABLED=0`). The installed daemon is the only service authority. Direct HTTP and the existing `bridge/stdio.mjs` reach that authority; standalone stdio without forwarding returns `store_unavailable`.

| Tool | Request | Result |
|---|---|---|
| `cooperation_register` | Verified `workspace`, actual `checkout_path`, task/attempt/parent identity, supported version, bounded scope and communication mode | Domain/participant identity, generation, private capability or parent-relay mode, current revision and protocol guidance |
| `cooperation_read` | Verified workspace, repository identity, bounded filters, optional event cursor, limit, offset and snapshot time | Consistent snapshot plus ordered events and next cursor; repeat the first page's `snapshot_time` and verify unchanged revision/epoch across pages; no capability secrets |
| `cooperation_apply` | Verified workspace, participant capability, `operation_id`, expected revision/generation, typed action | Committed event/revision or a typed error with authoritative current state |
| `cooperation_send` | Verified workspace, participant capability, `operation_id`, recipient, kind, body, optional reply/correlation references and child subject | Persisted private message or a typed error |
| `cooperation_receive` | Verified workspace, participant capability, optional child subject, inbox cursor/limit and acknowledged filter | Non-destructive inbox page, next cursor and more-results flag |
| `cooperation_ack` | Verified workspace, participant capability, `operation_id`, optional child subject and unique inbox message IDs | Durable delivery acknowledgement or a typed error |
| `cooperation_wait` | Mailbox authentication, notification cursor, limit and timeout of 0–30 seconds | Durable private event page, next cursor, more-results/timeout flags and service epoch |
| `cooperation_request_status` | Mailbox authentication and request message ID | Current delivery and processing record for either authorized party |
| `cooperation_request_update` | Mailbox authentication, operation ID, request message ID, current request revision and explicit processing state | Atomically recorded outcome and private notifications, or a typed error |

Actions are a closed discriminated union: `declare_intent`, `propose`, `acknowledge`, `reject`, `acquire`, `heartbeat`, `checkpoint`, `release`, `handoff`, `accept_artifact`, `cancel`, `recover`. Each action has a dedicated schema; no arbitrary dictionaries that mutate database fields. `declare_intent` records task dependencies and requested priority, with authority/provenance checks. `propose` creates or supersedes a proposal, with an explicit prior proposal reference.

An event envelope contains exactly: `protocol`, `event_id`, `operation_id`, `repository_id`, `revision`, `actor_id`, `subject_id` (nullable for parent relay), `task_id`, `attempt_id`, `generation`, `kind`, `agreement_id` (nullable), `proposal_revision` (nullable), `reply_to` (nullable), `created_at` and a typed `payload`. The service sets event ID, revision, actor and time. Never trust client timestamps for ordering.

For `cooperation_apply`, store the tuple (repository, participant, operation_id) uniquely with canonical request digest and result in the action-receipt namespace. The mailbox has its own shared send/ack receipt namespace. Retry of the same ID and identical body returns its original result, even after the revision advances. Reusing the ID of a committed call with another body in the same namespace returns `idempotency_conflict`; a refused call stored no receipt, so its ID may carry a changed retry (below). After an ambiguous timeout, read/retry the same operation; never invent a new ID to “try again”.

`expected_revision` is the journal revision the caller last read or received. Every write of every participant moves it, so for the caller's own work-unit actions (`acquire`, `heartbeat`, `checkpoint` and `release`) an older revision still commits when no journal event after it concerns the call: none names the acting participant or, for a relayed call, the child it acts for as actor or subject, none names an agreement either of them is or was required in, none names another participant of such an agreement, no checkpoint carries an artifact that the task attempt of one of those participants consumes, and, for an `acquire`, no acquire or handoff claimed a resource that conflicts with the requested ones, as its stored result records them (a result that retention has collected, or that a later call reusing the same operation ID replaced, counts as such a claim). A registration moves the revision without an event and concerns nobody else. An accepted `acquire` therefore means no conflicting unit was acquired or handed over since that revision, not that the files are as the caller last read them: re-read what it will write after the `acquire` returns. The exact revision is still required for every other action, for a revision ahead of the journal, for one more than 256 revisions behind it (`STALE_REVISION_WINDOW` in `src/cooperation/service.py`) and when retention has collected events after it. The revision check's refusal is `stale_revision` with the current `revision`, which can count reconciliation that the refused call performed and rolled back, and its `message` states the retry contract (`STALE_REVISION_RETRY`, #797); the `stale_revision` refusals of an action's own checks (a proposal revision, a terms digest, a checkpoint identifier, a claim set or claim revision, a terminal agreement) do not carry it: each has its own message or only the code. A refused call writes nothing, stores no receipt and refreshes no liveness. The caller reads again, checks the action against what the read returns, rebuilds it when the read, or a refusal by the action's own checks, shows it stale, and resends it with the read's revision, never the refusal's or a guessed one; the retry may reuse the refused call's `operation_id`. Under concurrent sessions a refusal of an action outside the caller's own work unit, and its retry, are expected; a participant that holds claims keeps its own `heartbeat` going meanwhile, since only an accepted action refreshes `last_seen`. A call that got no answer is resent unchanged first: a committed call answers from its receipt, while a changed body under the ID of a committed call is `idempotency_conflict`.

Errors include `unsupported_version`, `workspace_required`, `workspace_invalid`, `unauthorized_actor`, `scope_denied`, `stale_revision`, `stale_generation`, `claim_conflict`, `dependency_cycle`, `proposal_expired`, `idempotency_conflict`, `mailbox_full`, `busy`, `cursor_expired` and `store_unavailable`. Errors must not leak peer capabilities, messages or unauthorized artifacts. Invalid/unknown fields have no side effects.

Proposed bounds: 32 KiB UTF-8 per request/event; 4,000 characters per text; 50 scope/dependency/evidence items; eight agreement participants; maximum depth 8; read limit default 50 and maximum 100. Reject duplicate keys, non-finite numbers, booleans as integers and unknown fields. Do not confuse byte limits with worker character budgets.

Retain terminal agreement events and action idempotency receipts for 30 days after terminalization; never collect receipts or events for active/nonterminal agreements. Tombstone participant IDs/generations to prevent identity reuse. Public read returns a minimum available cursor; an older cursor gets `cursor_expired` and requires a new snapshot. Keep retention configurable by the owner, not by peers. Mailbox messages and their private send/ack receipts are retained separately without automatic deletion, including after acknowledgement; do not claim the agreement-retention window limits mailbox storage.

## 8. Information exchange

Registration defaults to `communication_mode="mcp"`; `native`, `parent_relay` and `checkpoint` remain supported. Each mailbox request carries the protocol, repository ID, actor participant ID and private capability. Optional `subject_id` is restricted to the actor's direct registered child with `parent_relay` communication mode. The returned message preserves effective sender and recipient plus the actual actor. Only the authenticated inbox owner or that authorized relay may receive or acknowledge delivery.

Send accepts `kind` of `notice` (default), `request` or `response`, a nonblank body of at most 4,000 characters, optional `correlation_id` and optional `reply_to`. A reply reverses the original message's sender/recipient pair. The service assigns message ID, cursor and creation time. Success proves durable storage, not receipt by a model. The recipient polls with `cooperation_receive`, handles the message and acknowledges with `cooperation_ack`; it can then send a response referencing the original message. A reply does not itself replace delivery acknowledgement.

Receive defaults to pending messages, `after_cursor=0`, `limit=20` (1–50), and `include_acknowledged=false`. It returns `messages`, `next_cursor` and `has_more` without consuming delivery. The cursor pages messages within a poll; a new poll from zero retries any unacknowledged earlier messages. With `include_acknowledged=true`, retained acknowledged messages are also visible. Ack accepts 1–50 unique message IDs belonging to the recipient. Send and ack share persistent private idempotency receipts in a namespace separate from `cooperation_apply`. Identical retries return the original response across restart; a changed payload or operation kind under the same mailbox actor/operation ID fails.

Message bodies and private receipts must not appear in public snapshots or events. The mailbox is private within the participant API, under the same trusted local OS account boundary as the rest of the service. Pending deliveries are capped at 1,000 per recipient; further sends return `mailbox_full` until deliveries are acknowledged. Messages and private receipts have no automatic retention cleanup.

Mailbox delivery acknowledgement is distinct from `cooperation_apply` agreement acknowledgement and artifact acceptance. It grants no permissions or resource claims and does not validate a worker result. Mailbox calls do not require revision/generation fields, clear suspicion/quarantine or admit work. A send, a delivery acknowledgement and a request update are acts of the authenticated actor's own model, so each refreshes its `last_seen` on the service clock exactly as an `apply` action does, without bumping the journal revision; a retry with the same `operation_id` refreshes it too, because the retry is the same model acting. In `parent_relay` mode the relayed child is refreshed with its parent, since the parent is its only channel, so a child's `last_seen` is not evidence that the child's own model acted. A refused action refreshes nothing, including a request update rejected as stale or already terminal, which returns rather than raising. Successful polling — inbox reads, request-status reads and notification waits — records registration usage to prevent unused-record retirement, but renews no heartbeat and asserts no execution liveness, because a host-side listener can poll while no model runs. Suspect participants can communicate to reconcile; cancelled participants with still-valid capabilities may receive and acknowledge but may not send new messages. New sends to cancelled recipients are refused. Bound polling and use useful checkpoints: there is no push wakeup or guaranteed autonomous response.

A useful message contains: what changed; which task/resource/artifact it affects; exact revision or digest; evidence and limitations; the requested response; and the next checkpoint. Send only meaningful state changes. No periodic “still working” narrative when nothing changed. Heartbeats are service metadata, not user notifications.

The [runtime request-tracking contract](runtime.md#request-tracking-and-event-waits) specifies private durable events, request states, deadlines and allowed transitions. Optional request `expires_at` is a future Unix timestamp. Processing updates require a per-request revision, independently of public-journal revisions. Delivery acknowledgement, declared processing completion and validated work acceptance remain distinct. `cooperation_wait` completes an active asynchronous call; a host adapter is still required to wake an idle model. Schema version 4 preserves legacy send/ack operation fingerprints and backfills historical requests conservatively without inventing completion or historical notifications.

Artifacts contain an ID, producer task/attempt, repository and base/head revision, relative path or approved URI, digest, media/type, summary, checks with actual outcomes, limitations and acceptance conditions. A reference is not fetched automatically. The consumer checks accessibility and revision/hash before acceptance; mismatches block only dependent work. Never transmit credentials, full private transcripts, hidden reasoning, environment dumps or unrelated user information.

Record reusable implementation patterns as evidence cards: name, context, applicable conditions, observed solution, source revision, validation status and limitations. They are local task evidence, not new global policy or instructions. Adoption into permanent rules needs a separate explicit change/review.

## 9. Liveness and recovery

Heartbeat default: every 30 seconds through a host-supported background mechanism or the next checkpoint. Soft-stale threshold: 120 seconds after the participant's last successful call, and never before the `checkpoint_due` of the work unit it last acquired or was handed. `acquire` advertises that time, so a checkpoint, release or next acquire before it is not refused for silence; releasing early does not shorten it, and `recover` clears it. A unit's window counts from the participant's own call, the acquire or, for a handoff, the new owner's last call before it, so a participant that stops calling is suspected at most 300 seconds, the largest checkpoint interval, after its last successful call, and never sooner than 120. A relayed call is the relaying parent's own call as well: an accepted relayed `cooperation_apply` refreshes the parent's `last_seen` with the child's, and a relayed `acquire`'s window covers the parent too (a shorter one never cuts a window the parent already has), so a relayed `checkpoint` or `release` before that unit's `checkpoint_due` needs no other call from the parent until the parent's own next `acquire` or `recover` replaces or clears its window; a unit that a relayed `handoff` gave the child gives the parent no window. A refused relayed call refreshes neither. A model blocked in a long tool call may miss heartbeats; staleness is suspicion only. The service records `suspect`, rejects new work/renewals under stale generations and suspends dependent admission, but keeps held claims quarantined. Besides the `heartbeat` action, a mailbox action authored by the participant's own model — a send, a delivery acknowledgement or a request update — refreshes the same `last_seen`, so an agent that is demonstrably corresponding is not suspected for want of a separate heartbeat call; passive polls and notification waits do not.

A lapse with nothing held is a pause, not a possible crash. A participant whose silence was suspected only as `heartbeat_overdue`, in the current service epoch, is revived by its own next `cooperation_apply` action (a mailbox call refreshes `last_seen` but ends no suspicion, and a `register` of a child is not such an action), when it holds no claim (quarantined or not), runs nothing, has declared no next unit, its last checkpoint is release-ready, and no agreement that still binds anyone (a proposal past its deadline binds nobody) names it as a party or an assignment's owner: the next `acquire`, `heartbeat` or `cancel` after a wait for the user goes through without `recover`. Like a recovery, the revival issues a new generation: the reviving call is accepted on the generation that lapsed, and every later mutation needs the new one, which its response and event carry, as does the proposer's binding when the reviving call is a proposal, so a second execution still holding the old generation is refused. A relayed action revives neither the relaying parent nor the child: a parent refused that way comes back with one call of its own when it qualifies, otherwise with its own `recover`, a child with its own call when it qualifies and has a channel of its own, otherwise with a relayed `recover` that rests on an inspected release-ready checkpoint with `released` evidence, or on host evidence that the child's execution stopped. A retry of an accepted operation ID is not a next action: it returns that operation's stored receipt and changes nothing (section 7), so a lapsed participant comes back only with an action that has no stored receipt: one under a new operation ID, or the retry of a refused call, which stored none. Any other suspicion, and a participant outside those conditions, still need `recover`.

No automatic claim stealing after TTL. Recovery requires explicit release/acknowledged handoff or host evidence that the execution stopped, followed by inspection of its actual checkpoint/dirty state. Without such evidence, continue in an isolated worktree and request the specific ownership decision. The service never kills a process, resets files or deletes another worktree.

On service restart, increment a persisted service epoch and give every participant that was active a reconnection deadline instead of suspecting it: 120 seconds after the start, or the liveness deadline it already had when that is later, because the time the coordinator was away is not the participant's silence. Until that deadline the participant keeps its generation, claims and agreements and counts as live for itself and its peers, except as the new owner of a handoff, which is refused with `stale_generation` naming it until it has called; its next call that refreshes `last_seen` confirms it in the new epoch (a mailbox retry answered from its stored receipt is no new call and confirms nobody), and the start itself writes no event and moves no revision. A participant that stays silent past the deadline is suspected with `coordinator_restart` by the next reconciliation, with its claims quarantined and its agreements suspended, and requires recovery; this is the one case in which a participant that stopped calling is suspected later than 300 seconds after its last successful call. Every start gives that deadline anew, also to a participant that left an earlier start unanswered, because the journal cannot tell one that ignored that start from one the service could not be reached by in between. A silent participant is therefore suspected at the first reconciliation after the later of two times, 120 seconds after the last start and the liveness deadline it already had, such as the `checkpoint_due` of a unit it acquired just before the stop, and a service that restarts in a loop faster than that keeps it live, with its claims excluding other sessions, for as long as the loop lasts. A `recover` before the participant's first such call suspends its agreements with `coordinator_restart`, as a start used to, so the new generation revises them with fresh bindings instead of completing the consent the stopped execution gave. A participant that was already suspect when the service stopped keeps its reason, gets no deadline and requires recovery as before. Recovery, like the idle revival above, issues a new generation after owner authentication and state reconciliation; old-generation mutations fail, and the participant's earlier agreement consent no longer counts (section 5). Keep claims quarantined until their owner is safely reconciled. A lost capability cannot be reconstructed from public identifiers. A registered parent's own still-valid capability can recover only its registered children, after the same execution/checkpoint reconciliation; it cannot recover an independent root.

Cancel a nonterminal agreement before ending its participant. A cancelled participant with its still-valid capability may close its own nonterminal agreement through `cancel` using current revision/generation checks, only without parent relay, running work or held claims. This is terminal metadata cleanup, including after restart or admission disablement: failed checkpoints remain recorded and the participant stays cancelled. It grants no recovery, execution or claim-release authority. Revoked credentials still require the owner-only path below.

Independent-root lost-capability recovery is **not an online MCP operation in v1**. Define an owner-only offline administrative cleanup command in W2/W3. It is explicitly invoked or authorized by the human installation owner, runs as the verified OS owner of private service state, and requires the coordinator to be stopped with its administration lock held. It refuses cleanup until the named execution is confirmed stopped and its dirty/checkpoint state has been inspected; an unverifiable process state remains quarantined. The owner supplies the exact repository/participant identity, expected claim revisions and a reason. One transaction records the owner cleanup audit event, cancels that participant, invalidates its credentials and releases only the enumerated claims. It never changes worktree files, resets the whole database, resurrects the old participant or grants a replacement claim. Restart advances the epoch; the replacement root registers afresh, and survivors reconnect inside their window or, past it, recover in the new epoch.

The shared daemon bearer token, public task/participant IDs, a peer assertion or a recomputed fingerprint cannot invoke this cleanup. It is not exposed through cooperation_apply, and an agent cannot infer permission to run it from a timeout. The administrative authority is the local installation owner plus explicit authorization, not another agent's priority. This remains the stated trusted-account boundary: it does not defend against a malicious unrestricted process running as that OS owner.

If registration's response is lost before the caller receives its capability, no resource claims can exist for that unbound registration. Register a fresh instance rather than guessing its credential; retire the inert record through retention. Do not apply this exception to an established participant that may hold claims.

SQLite protects metadata within transactions. It cannot fence direct filesystem writes between a claim check and a shell operation. Thus this protocol guarantees journal consistency for participating clients, not perfect prevention of edits by stalled or unregistered agents. Host adapters may later enforce writes, but must be tested separately and must not be implied by v1.

## 10. Degraded operation

If the service is unavailable, a parent can coordinate its own workers through an authorized native channel, preserving one writer and all worker result contracts. Independent roots use separate worktrees and avoid shared integration/ref operations until an owner can resolve the overlap. If no channel exists, return the existing `input_required` or `partial` envelope with the exact dependency to the parent; an ordinary root reports the material limitation to its user. Do not poll indefinitely, fake acknowledgement, claim new tools exist or treat failure as permission.

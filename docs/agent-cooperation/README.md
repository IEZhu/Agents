# Agent cooperation

The coordinator is **implemented in source and disabled by default**. These references describe the source contract, not the current state of an installation. See [validation results](validation-results.md) for the implementation's recorded checks and remaining rollout limits.

The optional local coordinator lets workers of one parent and independent sessions discover overlapping work, negotiate a bounded agreement, order artifact dependencies, and exchange messages through a durable MCP mailbox. Different AI clients and model providers can use the same protocol when they connect to the same enabled installed daemon, directly over HTTP or through its existing stdio bridge. It serves one trusted local OS user, one installation and one machine. Linked worktrees share their Git common-directory domain; independent clones and submodules do not.

The service reserves metadata and stores addressed messages for authenticated recipients to poll. It does not lock files against arbitrary shell writes, launch or wake workers, call model providers, run tests, apply patches, merge, or expand a participant's permissions. Native host messaging is not required for the mailbox. Independent sessions should continue using separate worktrees. Parents retain and validate the original `agents-core/subagent/1` contracts; persona protocol 2 and existing worker result shapes are unchanged.

## Runtime entry points

| Interface | Purpose |
|---|---|
| `cooperation_register` | Bind a fresh task attempt, verified physical checkout, bounded scope and optional parent; return a private capability once |
| `cooperation_read` | Read a consistent repository snapshot, queue, ownership, agreements and event cursor |
| `cooperation_apply` | Commit one authenticated typed action with revision/generation checks and an idempotency receipt |
| `cooperation_send` | Persist an authenticated message addressed to a participant in the same repository |
| `cooperation_receive` | Poll only the authenticated participant's inbox, without consuming messages |
| `cooperation_ack` | Record receipt of selected inbox messages; does not acknowledge agreement terms or accept artifacts |
| `cooperation_wait` | Await private durable mailbox events with a separate resumable cursor and a bounded asynchronous wait |
| `cooperation_request_status` | Read a sent or received request's delivery, processing state, revision, deadline and response reference |
| `cooperation_request_update` | Record recipient processing or sender cancellation with a request revision and durable idempotency receipt |
| `agents-core://cooperation/schema` | Read-only MCP resource containing the exact closed request, action, event and response JSON Schemas, each model defined once |
| `agents-core://cooperation/schema/{name}` | The same layout for one named model and everything it references, for a caller that needs one request rather than the whole document |

Every tool accepts `request` (an object or raw JSON string) and optional `workspace`. Read the schema resource before constructing actions; [schemas.json](schemas.json) is its reproducible source export. Every model appears once under `schemas`, and a nested object is a sibling entry that a `#/schemas/<Name>` reference points at, so resolve references against the whole document rather than feeding one entry to a validator on its own. The export carries no `title` keys, because Pydantic derives each from the name the key already holds, and `Identifier` and `Text` are definitions of their own, which the models do not have: with a `type` beside `const` or `enum` dropped and a nullable scalar written as a type array, that took the document from 72,325 characters to 47,558 in #787 without changing what validates; a nullable enum keeps its `anyOf`, because null is not one of the values an enum lists. One model and everything it references come from `agents-core://cooperation/schema/{name}` instead: `RegisterRequest` is about 1,700 characters against the whole document's 47,708, while the whole document stays the shorter read for the responses, whose closures together exceed it. Each tool lists an open object as its output schema and names its own closed one there, because the nine response closures were 108,838 of the 130,136 characters of output schema this server published; the server still validates every response against its model before sending it, so what a client gives up is its own check of the closed shape. Looking a model up by name is for reading; Draft 2020-12 does not promise that a validator treats targets under a key of our own choosing as schemas, so to validate a value against one named entry wrap the export as `{"$ref": "#/$defs/RegisterRequest", "$defs": <the schemas object>}` and rewrite each reference's `#/schemas/` prefix to `#/$defs/`. Raw JSON rejects duplicate keys, nonfinite values and unknown fields. Inputs/events are limited to 32 KiB, text fields to 4,000 characters, scope/dependency/evidence lists to 50 and agreements to eight parties.

Successful responses expose their fields at the top level with `protocol` and `status="ok"`; failures use `status="error"`, a string `error` code and `message`. They do not use the artifact API's `data` envelope. The [registration example and error guidance](runtime.md#registration-and-responses) show the outer MCP arguments and how to retain returned identifiers.

The typical sequence is registration, intent/discovery, message exchange, proposal, explicit agreement acknowledgement by every party, complete-set claim acquisition, checkpoint/artifact exchange, consumer acceptance, and release. Each agreement acknowledgement names the exact proposal revision and terms digest. A mailbox acknowledgement confirms delivery only. A parent relay records the actual parent actor and child subject; it cannot impersonate an independent root. A scope change requires a newly prepared worker attempt.

Use `communication_mode="mcp"` (the default) for direct mailbox participation; `native`, `parent_relay` and `checkpoint` remain available. Send a bounded request, let the recipient poll and acknowledge delivery, then reply with `reply_to` naming that message. Neither a received request nor an acknowledgement grants permission or transfers claims. See the [mailbox workflow](runtime.md#mailbox-workflow) for credentials, retries, cursors and limits. Provider independence describes the shared transport and schema; no cross-provider model trial or live deployment was performed.

See [runtime operations](runtime.md) for configuration, access, priority, retention and recovery. The runnable examples are the isolated [MCP tests](../../tests/test_cooperation_mcp.py), [mailbox tests](../../tests/test_cooperation_mailbox.py) and [service tests](../../tests/test_cooperation_service.py). The historical [examples.json](examples.json) remains a design artifact, not a current request fixture.

For notifications and processing outcomes, see [request tracking and event waits](runtime.md#request-tracking-and-event-waits). Notification delivery completes an active wait; it does not launch an idle model. A request marked completed remains subject to the parent's original contract validation and evidence checks.

## Ownership and recovery

Claims are all-or-none per bounded work unit. Shared files have one writer; physical paths include the actual checkout identity, while integration targets and shared Git state include repository identity. Logical overlap is visible without forbidding independent private edits. Existing heavy-execution leases remain authoritative; the default service refuses heavy admission without a host adapter.

An `external_quota` claim serialises a rate-limited external service, such as an AI reviewer's review allowance. Its key is `<host>/<account>:<reviewer>`, canonicalized by the server from what the platform reports, and deliberately carries no repository, because the allowance belongs to the account. The claim is always a `write`, because the allowance is spent rather than read. See [shared external allowances](runtime.md#shared-external-allowances) for claiming, publishing a next free time and the repository-scoping limit.

Silence, an expired proposal and a missed heartbeat do not transfer ownership. Stale participants and claims are quarantined. Coordinator restart advances its persistent epoch once and no longer suspects everyone: a participant that was active keeps its claims and agreements while it calls again or its session process renews its lease inside its reconnection window, and is quarantined like any silent participant otherwise ([runtime guide](runtime.md#priority-and-host-limitations)). Explicit recovery requires a valid capability (or registered parent relay), execution-stop/release evidence, inspected checkpoint and exact held claim revisions. A fresh generation acquires claims again. Handoff additionally requires acceptance of an existing immutable release-ready checkpoint, bound to its owner and digest.

Loss of an independent root's capability has no online reset. Only explicitly authorized installation-owner offline cleanup, while the service and execution are stopped, can cancel that participant and release the enumerated claims. It never edits the checkout or grants replacement ownership.

## Documents and source

1. [Runtime operations](runtime.md): implemented behavior and host limitations.
2. [Validation results](validation-results.md): commands, results and deterministic scenario coverage.
3. [Protocol](protocol.md): normative semantic contract.
4. [Evaluation](evaluation.md): acceptance scenarios and authored model fixtures.
5. [Research](research.md), [implementation checklist](implementation.md), [draft instruction history](draft-instructions.md) and [source manifest](source-manifest.json): retained design provenance.

Implementation lives in [src/cooperation](../../src/cooperation), with thin MCP wrappers in [src/server.py](../../src/server.py), daemon lifecycle/access in [src/daemon](../../src/daemon), and concise [conversation](../../rules/rule-agent-cooperation.mdc) and [worker](../../rules/subagents/rule-worker-cooperation.mdc) instructions. Existing active personas pick up changed conversation rules only through a new activation or explicit refresh.

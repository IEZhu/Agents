"""Closed, byte-bounded contracts for the local cooperation journal.

These schemas describe metadata, not execution authority. Path, capability and
assignment authorization are checked by the service after shape validation.
"""
from __future__ import annotations

import json
import math
from typing import Annotated, Any, ClassVar, Literal, TypeVar

from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, RootModel,
                      StringConstraints, TypeAdapter, ValidationError,
                      model_serializer, model_validator)
from pydantic.json_schema import models_json_schema

from .quota import MAX_WAIT_SECONDS, canonical_quota_key

PROTOCOL = "agents-core/cooperation/1"
# Where one exported schema points at another; the export is read as one document.
SCHEMA_REF_TEMPLATE = "#/schemas/{model}"
MAX_REQUEST_BYTES = 32 * 1024
MAX_EVENT_BYTES = MAX_REQUEST_BYTES
MAX_JSON_DEPTH = 8
MAX_ITEMS = 50
ACKNOWLEDGEMENT_TIMEOUT_SECONDS = 3600
MAX_ACKNOWLEDGEMENT_TIMEOUT_SECONDS = 86400
#: The longest interval between a work unit's acquire and its checkpoint, and so
#: the longest liveness window a call can give (``service._live_until``).
MAX_CHECKPOINT_INTERVAL_SECONDS = 300


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("text must not be blank")
    return value


Text = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=4000),
                 AfterValidator(_nonblank)]
Identifier = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=128,
                                             pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]
QuotaKey = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512),
                     AfterValidator(canonical_quota_key)]
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-f0-9]{64}$")]
RevisionNumber = Annotated[int, Field(strict=True, ge=0)]
MailboxCursor = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Generation = Annotated[int, Field(strict=True, ge=1)]
Timestamp = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
TextList = Annotated[list[Text], Field(max_length=MAX_ITEMS)]
IDList = Annotated[list[Identifier], Field(max_length=MAX_ITEMS)]
Protocol = Literal["agents-core/cooperation/1"]
Access = Literal["snapshot_read", "write", "integrate"]
ResourceType = Literal["physical_file", "physical_subtree", "logical_intent",
                       "integration_target", "shared_git", "heavy_execution",
                       "external_quota"]
PriorityValue = Literal["background", "normal", "urgent"]
Pattern = Literal["inform_reuse", "partition_join", "producer_consumer",
                  "single_writer_reviewers", "handoff", "duplicate_adoption",
                  "bounded_dispute"]
CommunicationMode = Literal["mcp", "native", "parent_relay", "checkpoint"]
MessageKind = Literal["notice", "request", "response"]
RequestState = Literal["pending", "accepted", "input_required", "completed",
                       "declined", "failed", "cancelled", "expired"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ResourceSpec(StrictModel):
    resource_type: ResourceType
    resource_key: Text
    access: Access


ResourceList = Annotated[list[ResourceSpec], Field(max_length=MAX_ITEMS)]
RequiredResources = Annotated[list[ResourceSpec], Field(min_length=1, max_length=MAX_ITEMS)]


class OwnedResource(ResourceSpec):
    owner: Identifier


class Priority(StrictModel):
    value: PriorityValue = "normal"
    source: Literal["default", "authorized_user", "parent", "asserted"] = "default"
    evidence_ref: Text | None = None

    @model_validator(mode="after")
    def provenance(self) -> Priority:
        if self.source == "default" and self.value != "normal":
            raise ValueError("default priority must be normal")
        if self.source in {"authorized_user", "parent"} and self.evidence_ref is None:
            raise ValueError("authorized priority requires an evidence reference")
        return self


class CheckpointSpec(StrictModel):
    trigger: Text
    max_interval_seconds: int = Field(default=MAX_CHECKPOINT_INTERVAL_SECONDS, ge=1, le=MAX_CHECKPOINT_INTERVAL_SECONDS)


class TaskBinding(StrictModel):
    participant_id: Identifier
    task_id: Identifier
    attempt_id: Identifier
    generation: Generation
    contract_revision: Digest | None = None
    parent_id: Identifier | None = None


class Dependency(StrictModel):
    """An unaccepted artifact gate, directed from producer to consumer."""

    producer_task: Identifier
    consumer_task: Identifier
    artifact_id: Identifier
    producer_attempt_id: Identifier = "1"
    consumer_attempt_id: Identifier = "1"
    gate: Literal["consumer_accepted"] = "consumer_accepted"


Dependencies = Annotated[list[Dependency], Field(max_length=MAX_ITEMS)]


class ArtifactContract(StrictModel):
    artifact_id: Identifier
    producer: Identifier
    consumer: Identifier
    acceptance: Annotated[list[Text], Field(min_length=1, max_length=MAX_ITEMS)]


class Check(StrictModel):
    name: Text
    status: Literal["passed", "failed", "not_run"]
    evidence_refs: TextList = Field(default_factory=list)


Checks = Annotated[list[Check], Field(max_length=MAX_ITEMS)]


class Artifact(StrictModel):
    artifact_id: Identifier
    producer_task_id: Identifier
    producer_attempt_id: Identifier
    repository_id: Identifier
    base_revision: Text
    head_revision: Text
    path: Text | None = None
    uri: Text | None = None
    digest: Digest
    media_type: Text
    summary: Text
    checks: Checks = Field(default_factory=list)
    limitations: TextList = Field(default_factory=list)
    acceptance_conditions: TextList = Field(default_factory=list)

    @model_validator(mode="after")
    def one_reference(self) -> Artifact:
        if (self.path is None) == (self.uri is None):
            raise ValueError("artifact requires exactly one path or URI")
        if self.path is not None:
            # Filesystem resolution remains in the identity layer; references
            # are never fetched during validation.
            path = self.path.replace("\\", "/")
            if path.startswith("/") or ":" in path or ".." in path.split("/"):
                raise ValueError("artifact path must be relative and contained")
        return self


class AgreementTerms(StrictModel):
    scope: Text
    resources: Annotated[list[OwnedResource], Field(min_length=1, max_length=MAX_ITEMS)]
    dependencies: Dependencies = Field(default_factory=list)
    artifact_contracts: Annotated[list[ArtifactContract], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    integrator: Identifier
    priority: Priority = Field(default_factory=Priority)
    checkpoint: CheckpointSpec
    completion_conditions: Annotated[list[Text], Field(min_length=1, max_length=MAX_ITEMS)]
    # A peer that acts only at its turn boundaries answers minutes or hours
    # later, past its heartbeat deadline (at most 300 seconds after its last
    # call, when a work unit's window keeps it live that long), so the window
    # has to span a turn gap. A pending proposal reserves nothing, and the
    # proposer can cancel it; the bound still lets an unanswered one expire.
    acknowledgement_timeout_seconds: int = Field(
        default=ACKNOWLEDGEMENT_TIMEOUT_SECONDS, ge=1, le=MAX_ACKNOWLEDGEMENT_TIMEOUT_SECONDS,
        description="Seconds every required participant has to acknowledge; cover the peer's gap between turns.")


class DeclareIntent(StrictModel):
    kind: Literal["declare_intent"]
    resources: ResourceList = Field(default_factory=list)
    dependencies: Dependencies = Field(default_factory=list)
    priority: Priority = Field(default_factory=Priority)
    checkpoint: CheckpointSpec


class Propose(StrictModel):
    kind: Literal["propose"]
    agreement_id: Identifier
    proposal_revision: Generation = 1
    supersedes: Generation | None = None
    pattern: Pattern
    required_participants: Annotated[list[Identifier], Field(min_length=1, max_length=8)]
    task_bindings: Annotated[list[TaskBinding], Field(min_length=1, max_length=8)]
    terms: AgreementTerms

    @model_validator(mode="after")
    def participant_set(self) -> Propose:
        participants = set(self.required_participants)
        bindings = [binding.participant_id for binding in self.task_bindings]
        if len(participants) != len(self.required_participants):
            raise ValueError("required participants must be unique")
        if len(set(bindings)) != len(bindings) or set(bindings) != participants:
            raise ValueError("task bindings must match required participants exactly")
        owners = {resource.owner for resource in self.terms.resources}
        artifact_parties = {party for item in self.terms.artifact_contracts
                            for party in (item.producer, item.consumer)}
        if not owners | artifact_parties | {self.terms.integrator} <= participants:
            raise ValueError("terms may name only required participants")
        if self.proposal_revision == 1 and self.supersedes is not None:
            raise ValueError("initial proposal cannot supersede a revision")
        if self.proposal_revision > 1 and self.supersedes != self.proposal_revision - 1:
            raise ValueError("counterproposal must name its preceding revision")
        return self


class Acknowledge(StrictModel):
    kind: Literal["acknowledge"]
    agreement_id: Identifier
    proposal_revision: Generation
    terms_digest: Digest
    acceptance_mode: Literal["self", "parent_relay"] = "self"
    accepted_checkpoint: Identifier | None = None


class Reject(StrictModel):
    kind: Literal["reject"]
    agreement_id: Identifier
    proposal_revision: Generation
    reason: Text


class Acquire(StrictModel):
    kind: Literal["acquire"]
    resources: RequiredResources
    work_unit_id: Identifier
    checkpoint: CheckpointSpec
    agreement_id: Identifier | None = None


class Heartbeat(StrictModel):
    kind: Literal["heartbeat"]
    checkpoint_id: Identifier | None = None


class ExternalQuotaObservation(StrictModel):
    """A published observation about a shared external allowance.

    ``paused`` is a limit response with the next free time derived from its own
    evidence; ``consumed`` is allowance a review has already spent: an automatic
    run, which cannot be queued and is therefore recorded after the fact, or a
    request the reviewer accepted. The key is canonicalized so sessions reading
    different platform surfaces agree.
    """

    resource_key: QuotaKey
    kind: Literal["paused", "consumed"]
    evidence: Text
    observed_at: Timestamp
    next_free_at: Timestamp | None = None
    wait_source: Literal["stated", "rule", "default"] | None = None

    @model_validator(mode="after")
    def published_wait(self) -> ExternalQuotaObservation:
        if self.kind == "paused" and (self.next_free_at is None or self.wait_source is None):
            raise ValueError("a paused allowance must publish its next free time and where the wait came from")
        if self.wait_source is not None and self.next_free_at is None:
            raise ValueError("a stated wait requires the next free time it produced")
        if self.next_free_at is not None and self.next_free_at < self.observed_at:
            raise ValueError("the next free time cannot precede its evidence")
        if self.next_free_at is not None and self.next_free_at - self.observed_at > MAX_WAIT_SECONDS:
            raise ValueError("the published wait exceeds the maximum an allowance pause may state")
        if self.kind == "consumed" and (self.next_free_at is not None or self.wait_source is not None):
            raise ValueError("a consumed allowance publishes no next free time; publish a pause for a wait")
        return self


class Checkpoint(StrictModel):
    kind: Literal["checkpoint"]
    checkpoint_id: Identifier
    artifacts: Annotated[list[Artifact], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    checks: Checks = Field(default_factory=list)
    limitations: TextList = Field(default_factory=list)
    external_quota: Annotated[list[ExternalQuotaObservation], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    release_ready: bool = False
    agreement_id: Identifier | None = None


class ClaimReference(StrictModel):
    claim_id: Identifier
    expected_revision: RevisionNumber


ClaimReferences = Annotated[list[ClaimReference], Field(min_length=1, max_length=MAX_ITEMS)]


class Release(StrictModel):
    kind: Literal["release"]
    claims: ClaimReferences
    reason: Text


class Handoff(StrictModel):
    kind: Literal["handoff"]
    claims: ClaimReferences
    old_owner: Identifier
    new_owner: Identifier
    old_generation: Generation
    new_generation: Generation
    checkpoint_id: Identifier
    agreement_id: Identifier


class AcceptArtifact(StrictModel):
    kind: Literal["accept_artifact"]
    artifact_id: Identifier
    digest: Digest
    head_revision: Text
    producer_task_id: Identifier
    producer_attempt_id: Identifier
    consumer_task_id: Identifier
    consumer_attempt_id: Identifier
    checks: Checks = Field(default_factory=list)
    decision: Literal["accepted", "rejected"] = "accepted"
    reason: Text | None = None


class Cancel(StrictModel):
    kind: Literal["cancel"]
    reason: Text
    agreement_id: Identifier | None = None


class ExecutionEvidence(StrictModel):
    kind: Literal["stopped", "released"]
    reference: Text
    execution_id: Identifier


class Reconciliation(StrictModel):
    checkpoint_id: Identifier | None
    inspected: bool
    summary: Text


class Recover(StrictModel):
    kind: Literal["recover"]
    service_epoch: Generation
    previous_generation: Generation
    execution_evidence: ExecutionEvidence
    reconciliation: Reconciliation
    claims: Annotated[list[ClaimReference], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)


Action = Annotated[DeclareIntent | Propose | Acknowledge | Reject | Acquire |
                   Heartbeat | Checkpoint | Release | Handoff | AcceptArtifact |
                   Cancel | Recover, Field(discriminator="kind")]
ACTION_MODELS = (DeclareIntent, Propose, Acknowledge, Reject, Acquire, Heartbeat,
                 Checkpoint, Release, Handoff, AcceptArtifact, Cancel, Recover)


class RegisterRequest(StrictModel):
    protocol: Protocol
    checkout_path: Text
    root_task_id: Identifier
    task_id: Identifier
    attempt_id: Identifier
    scope: RequiredResources
    contract_revision: Digest | None = None
    parent_id: Identifier | None = None
    parent_capability: Text | None = Field(default=None, repr=False)
    role: Text | None = None
    communication_mode: CommunicationMode = "mcp"
    artifact_access: TextList = Field(default_factory=list)
    execution_mode: Literal["independent", "parent_relay"] = "parent_relay"

    @model_validator(mode="after")
    def parent_credential(self) -> RegisterRequest:
        if (self.parent_id is None) != (self.parent_capability is None):
            raise ValueError("parent identity and capability must be supplied together")
        return self


class ReadRequest(StrictModel):
    protocol: Protocol
    repository_id: Identifier
    cursor: RevisionNumber | None = None
    limit: int = Field(default=50, ge=1, le=100)
    offset: RevisionNumber = 0
    snapshot_time: Timestamp | None = None
    participant_ids: IDList = Field(default_factory=list)
    agreement_ids: IDList = Field(default_factory=list)
    task_ids: IDList = Field(default_factory=list)
    # External allowance keys, canonicalized as a claim's key is: a read that
    # names them holds only what concerns those allowances (#697).
    quota_keys: Annotated[list[QuotaKey], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)


class ApplyRequest(StrictModel):
    protocol: Protocol
    repository_id: Identifier
    participant_id: Identifier
    capability: Text = Field(repr=False)
    operation_id: Identifier
    expected_revision: RevisionNumber
    expected_generation: Generation
    subject_id: Identifier | None = None
    action: Action


class MailboxRequest(StrictModel):
    protocol: Protocol
    repository_id: Identifier
    participant_id: Identifier
    capability: Text = Field(repr=False)
    subject_id: Identifier | None = None


class SendRequest(MailboxRequest):
    operation_id: Identifier
    recipient_id: Identifier
    kind: MessageKind = "notice"
    body: Text = Field(repr=False)
    reply_to: Identifier | None = None
    correlation_id: Identifier | None = None
    expires_at: Timestamp | None = None

    @model_validator(mode="after")
    def request_deadline(self) -> SendRequest:
        if self.expires_at is not None and self.kind != "request":
            raise ValueError("Only requests can have a deadline")
        return self


class ReceiveRequest(MailboxRequest):
    after_cursor: MailboxCursor = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=MAX_ITEMS)] = 20
    include_acknowledged: bool = False


class AckRequest(MailboxRequest):
    operation_id: Identifier
    message_ids: Annotated[list[Identifier], Field(min_length=1, max_length=MAX_ITEMS)]

    @model_validator(mode="after")
    def unique_messages(self) -> AckRequest:
        if len(self.message_ids) != len(set(self.message_ids)):
            raise ValueError("message IDs must be unique")
        return self


class RequestStatusRequest(MailboxRequest):
    message_id: Identifier


class RequestUpdateRequest(RequestStatusRequest):
    operation_id: Identifier
    expected_revision: Generation
    state: Literal["accepted", "input_required", "completed", "declined", "failed", "cancelled"]
    reason: Text | None = None
    response_message_id: Identifier | None = None

    @model_validator(mode="after")
    def outcome_details(self) -> RequestUpdateRequest:
        if self.state in ("input_required", "declined", "failed", "cancelled") and self.reason is None:
            raise ValueError("This outcome requires a reason")
        if self.state == "completed" and self.response_message_id is None:
            raise ValueError("Completion requires a response message")
        if self.state != "completed" and self.response_message_id is not None:
            raise ValueError("Only completion can bind a response message")
        return self


class WaitRequest(MailboxRequest):
    after_cursor: MailboxCursor = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=MAX_ITEMS)] = 20
    timeout_seconds: Annotated[int, Field(strict=True, ge=0, le=30)] = 20


class TrackedRequest(StrictModel):
    message_id: Identifier
    sender_id: Identifier
    recipient_id: Identifier
    state: RequestState
    revision: Generation
    created_at: Timestamp
    updated_at: Timestamp
    expires_at: Timestamp | None
    reason: Text | None
    response_message_id: Identifier | None
    updated_by: Identifier | None
    delivery: Literal["stored", "acknowledged"]
    acknowledged_at: Timestamp | None


class MailboxNotification(StrictModel):
    cursor: MailboxCursor
    kind: Literal["message_received", "message_acknowledged", "request_updated"]
    message_id: Identifier
    created_at: Timestamp
    request_state: RequestState | None
    request_revision: Generation | None


class Message(StrictModel):
    message_id: Identifier
    cursor: MailboxCursor
    repository_id: Identifier
    sender_id: Identifier
    recipient_id: Identifier
    actor_id: Identifier
    kind: MessageKind
    body: Text = Field(repr=False)
    reply_to: Identifier | None
    correlation_id: Identifier | None
    created_at: Timestamp
    acknowledged_at: Timestamp | None
    acknowledged_by: Identifier | None


class Claim(StrictModel):
    claim_id: Identifier
    repository_id: Identifier
    participant_id: Identifier
    generation: Generation
    agreement_id: Identifier | None
    revision: RevisionNumber
    resource: ResourceSpec
    work_unit_id: Identifier
    quarantined: bool
    acquired_at: Timestamp
    checkpoint_due: Timestamp
    # Set only by a read by quota_keys, which returns its claims whole on every
    # page: whether the claim still excludes other sessions at the read's
    # snapshot_time, a quarantined allowance claim included while its holder
    # has not lapsed (#697). Null everywhere else.
    live: bool | None = None


class OwnerCleanupPayload(StrictModel):
    """Owner-only offline audit record, deliberately absent from ApplyRequest."""

    reason: Text
    inspection: Text
    execution_pid: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    checkpoint_id: Identifier | None
    released_claims: IDList


class ReconcilePayload(StrictModel):
    """Coordinator-only transition, never a participant mutation action."""

    kind: Literal["reconcile"] = "reconcile"
    reason: Literal["heartbeat_overdue", "dependency_cycle", "proposal_expired", "coordinator_restart"]


class EventEnvelope(StrictModel):
    protocol: Protocol
    event_id: Identifier
    operation_id: Identifier
    repository_id: Identifier
    revision: RevisionNumber
    actor_id: Identifier
    subject_id: Identifier | None
    task_id: Identifier
    attempt_id: Identifier
    generation: Generation
    kind: Literal["declare_intent", "propose", "acknowledge", "reject", "acquire",
                  "heartbeat", "checkpoint", "release", "handoff", "accept_artifact",
                  "cancel", "recover", "owner_cleanup", "reconcile"]
    agreement_id: Identifier | None
    proposal_revision: Generation | None
    reply_to: Identifier | None
    created_at: Timestamp
    payload: Action | OwnerCleanupPayload | ReconcilePayload

    @model_validator(mode="after")
    def event_kind(self) -> EventEnvelope:
        payload_kind = "owner_cleanup" if isinstance(self.payload, OwnerCleanupPayload) else self.payload.kind
        if self.kind != payload_kind:
            raise ValueError("event kind must match its typed payload")
        return self


ErrorCode = Literal["invalid_request", "unsupported_version", "workspace_required",
                    "workspace_invalid", "unauthorized_actor", "scope_denied",
                    "stale_revision", "stale_generation", "claim_conflict",
                    "dependency_cycle", "proposal_expired", "idempotency_conflict",
                    "busy", "cursor_expired", "store_unavailable", "dependency_wait",
                    "priority_wait", "execution_lease_required", "artifact_mismatch", "mailbox_full"]


class ErrorResponse(StrictModel):
    protocol: Protocol = PROTOCOL
    status: Literal["error"] = "error"
    error: ErrorCode
    message: Text
    revision: RevisionNumber | None = None
    generation: Generation | None = None
    minimum_cursor: RevisionNumber | None = None
    cycle: TextList = Field(default_factory=list)
    cycle_truncated: bool = False
    service_epoch: Generation | None = None
    claim_ids: IDList = Field(default_factory=list)
    owner: Identifier | None = None
    participant_id: Identifier | None = None
    resource_key: Text | None = None
    next_free_at: Timestamp | None = None


class IdentityProjection(StrictModel):
    repository_id: Identifier
    workspace_id: Text
    checkout_id: Identifier
    checkout_path: Text
    base_commit: Text | None
    branch: Text | None
    common_dir: Annotated[str, StringConstraints(strict=True, max_length=4000)] = ""


class RecordedCheckpoint(Checkpoint):
    revision: RevisionNumber
    created_at: Timestamp


class Participant(StrictModel):
    """Public journal projection: capability/verifier fields are forbidden."""

    participant_id: Identifier
    repository_id: Identifier
    workspace_id: Text
    checkout_id: Identifier
    root_task_id: Identifier
    task_id: Identifier
    attempt_id: Identifier
    contract_revision: Digest | None
    parent_id: Identifier | None
    role: Text | None
    scope: RequiredResources
    communication_mode: CommunicationMode
    artifact_access: TextList
    execution_mode: Literal["independent", "parent_relay"]
    identity: IdentityProjection
    generation: Generation
    service_epoch: Generation
    status: Literal["active", "suspect", "cancelled"]
    created_at: Timestamp
    last_seen: Timestamp
    ready_since: Timestamp | None
    eligible_wait_seconds: Timestamp
    ready_sequence: RevisionNumber
    base_priority: Annotated[int, Field(strict=True, ge=0, le=2)]
    priority_source: Literal["default"] | Priority
    intent: ResourceList
    checkpoint: RecordedCheckpoint | None
    running: bool
    # Published allowance observations outlive the checkpoint that carried
    # them: the next work unit clears the checkpoint, while the reviewer stays
    # paused and other sessions still have to read that time.
    external_quota: Annotated[list[ExternalQuotaObservation], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    reason: Text | None = None
    checkpoint_spec: CheckpointSpec | None = None
    terminal_at: Timestamp | None = None


class Agreement(Propose):
    state: Literal["proposed", "committed", "active", "checkpointed", "completed",
                   "superseded", "rejected", "expired", "suspended", "cancelled"]
    terms_digest: Digest
    counterproposers: Annotated[list[Identifier], Field(max_length=8)]
    deadline: Timestamp
    revision: RevisionNumber
    terminal_at: Timestamp | None
    reason: Text | None = None


class ReadyTask(StrictModel):
    id: Text
    participant_id: Identifier
    base_priority: Annotated[int, Field(strict=True, ge=0, le=2)]
    eligible_wait_seconds: Timestamp
    ready_sequence: RevisionNumber
    ready: bool
    running: bool
    resources: ResourceList
    effective_priority: Annotated[int, Field(strict=True, ge=0, le=2)]


ReadyTasks = Annotated[list[ReadyTask], Field(max_length=100)]
Claims = Annotated[list[Claim], Field(max_length=100)]


class RegisterSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    participant_id: Identifier
    repository_id: Identifier
    workspace_id: Text
    checkout_id: Identifier
    generation: Generation
    service_epoch: Generation
    capability: Text = Field(repr=False)
    revision: RevisionNumber
    communication_mode: CommunicationMode
    guidance: Text


class SnapshotCounts(StrictModel):
    participants: RevisionNumber
    agreements: RevisionNumber
    claims: RevisionNumber = 0
    artifacts: RevisionNumber = 0
    dependencies: RevisionNumber = 0
    ready: RevisionNumber = 0


class ReadSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    repository_id: Identifier
    revision: RevisionNumber
    service_epoch: Generation
    minimum_cursor: RevisionNumber
    snapshot_cursor: RevisionNumber
    snapshot_time: Timestamp
    next_cursor: RevisionNumber
    has_more_events: bool
    participants: Annotated[list[Participant], Field(max_length=100)]
    agreements: Annotated[list[Agreement], Field(max_length=100)]
    snapshot_counts: SnapshotCounts
    snapshot_truncated: bool
    snapshot_offset: RevisionNumber = 0
    next_snapshot_offset: RevisionNumber | None = None
    claims: Claims
    artifacts: Annotated[list[Artifact], Field(max_length=100)]
    dependencies: Annotated[list[Dependency], Field(max_length=100)]
    dependency_cycles: Annotated[list[TextList], Field(max_length=100)] = Field(default_factory=list)
    dependency_cycles_count: RevisionNumber = 0
    dependency_cycles_truncated: bool = False
    ready: ReadyTasks
    events: Annotated[list[EventEnvelope], Field(max_length=100)]
    limitations: Text


class SendSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    repository_id: Identifier
    message: Message


class ReceiveSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    repository_id: Identifier
    participant_id: Identifier
    messages: Annotated[list[Message], Field(max_length=MAX_ITEMS)]
    next_cursor: MailboxCursor
    has_more: bool


class AckSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    repository_id: Identifier
    participant_id: Identifier
    message_ids: Annotated[list[Identifier], Field(min_length=1, max_length=MAX_ITEMS)]
    acknowledged_at: Timestamp


class RequestStatusSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    repository_id: Identifier
    request: TrackedRequest


class WaitSuccess(StrictModel):
    protocol: Protocol
    status: Literal["ok"]
    repository_id: Identifier
    participant_id: Identifier
    events: Annotated[list[MailboxNotification], Field(max_length=MAX_ITEMS)]
    next_cursor: MailboxCursor
    has_more: bool
    timed_out: bool
    service_epoch: Generation


class ApplySuccess(StrictModel):
    """Shared receipt fields; concrete subclasses add only their action result."""

    protocol: Protocol
    status: Literal["ok"]
    revision: RevisionNumber
    generation: Generation
    service_epoch: Generation
    event: EventEnvelope
    cursor: RevisionNumber
    action_kinds: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="after")
    def matching_action(self) -> ApplySuccess:
        if self.event.kind not in self.action_kinds:
            raise ValueError("Receipt result does not match its event action")
        return self


class DeclareIntentSuccess(ApplySuccess):
    action_kinds = frozenset({"declare_intent"})
    base_priority: Annotated[int, Field(strict=True, ge=0, le=2)]
    priority_verified: bool
    ready: ReadyTasks
    ready_count: RevisionNumber = 0
    ready_truncated: bool = False


class AgreementSuccess(ApplySuccess):
    action_kinds = frozenset({"propose", "reject", "cancel"})
    agreement: Agreement


class AcknowledgeSuccess(ApplySuccess):
    action_kinds = frozenset({"acknowledge"})
    agreement: Agreement
    acknowledged: Annotated[list[Identifier], Field(max_length=8)]


class AcquireSuccess(ApplySuccess):
    action_kinds = frozenset({"acquire"})
    claims: Claims
    execution_admitted: bool
    guidance: Text | None = None

    @model_serializer(mode="wrap")
    def omit_absent_guidance(self, handler):
        data = handler(self)
        if data.get("guidance") is None:
            data.pop("guidance", None)
        return data


class HeartbeatSuccess(ApplySuccess):
    action_kinds = frozenset({"heartbeat"})
    checkpoint_required: IDList


class CheckpointSuccess(ApplySuccess):
    action_kinds = frozenset({"checkpoint"})
    checkpoint_id: Identifier


class ReleaseSuccess(ApplySuccess):
    action_kinds = frozenset({"release"})
    released: IDList


class HandoffSuccess(ApplySuccess):
    action_kinds = frozenset({"handoff"})
    claims: Claims


class AcceptArtifactSuccess(ApplySuccess):
    action_kinds = frozenset({"accept_artifact"})
    accepted: bool


class CancelPendingSuccess(ApplySuccess):
    action_kinds = frozenset({"cancel"})
    cancel_pending: Literal[True]
    guidance: Text


class CancelSuccess(ApplySuccess):
    action_kinds = frozenset({"cancel"})
    cancelled: Literal[True]


class RecoverSuccess(ApplySuccess):
    action_kinds = frozenset({"recover"})
    released: IDList
    reconciled: Literal[True]
    guidance: Text


ApplyResult = (DeclareIntentSuccess | AgreementSuccess | AcknowledgeSuccess |
               AcquireSuccess | HeartbeatSuccess | CheckpointSuccess | ReleaseSuccess |
               HandoffSuccess | AcceptArtifactSuccess | CancelPendingSuccess |
               CancelSuccess | RecoverSuccess)


class RegisterResponse(RootModel[RegisterSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class ReadResponse(RootModel[ReadSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class ApplyResponse(RootModel[ApplyResult | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class SendResponse(RootModel[SendSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class ReceiveResponse(RootModel[ReceiveSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class AckResponse(RootModel[AckSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class RequestStatusResponse(RootModel[RequestStatusSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class WaitResponse(RootModel[WaitSuccess | ErrorResponse]):
    model_config = ConfigDict(json_schema_extra={"type": "object"})


class InvalidRequest(ValueError):
    """A deliberately bounded error that never includes request values."""

    def __init__(self, message: str, code: str = "invalid_request"):
        super().__init__(message)
        self.code = code


MAX_VALIDATION_MESSAGE_CHARS = 150

_ACTION_MODEL_BY_TAG: dict[str, type[StrictModel]] = {}
for _action_model in ACTION_MODELS:
    _ACTION_MODEL_BY_TAG[_action_model.__name__] = _action_model
    _kind_field = _action_model.model_fields["kind"].annotation
    for _literal_tag in getattr(_kind_field, "__args__", ()):
        _ACTION_MODEL_BY_TAG[str(_literal_tag)] = _action_model

_OPERATION_MODELS: dict[str, type[StrictModel]] = {
    "register": RegisterRequest,
    "read": ReadRequest,
    "apply": ApplyRequest,
    "send": SendRequest,
    "receive": ReceiveRequest,
    "ack": AckRequest,
    "request_status": RequestStatusRequest,
    "request_update": RequestUpdateRequest,
    "wait": WaitRequest,
}


def _normalize_loc(loc: tuple[Any, ...]) -> list[str | int]:
    """Strip Pydantic's discriminated-union branch segment directly under ``action``."""
    parts = list(loc)
    if len(parts) >= 2 and parts[0] == "action" and isinstance(parts[1], str) and parts[1] in _ACTION_MODEL_BY_TAG:
        del parts[1]
    return parts


def _format_loc(parts: list[str | int]) -> str:
    if not parts:
        return "request"
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = f"{out}.{part}" if out else str(part)
    return out


def _container_field(parts: list[str | int]) -> str | None:
    if len(parts) >= 2 and isinstance(parts[-1], int) and isinstance(parts[-2], str):
        return parts[-2]
    return None


def _format_one_error(item: dict[str, Any], operation: str | None) -> str:
    raw_loc = tuple(item.get("loc") or ())
    err_type = str(item.get("type") or "")
    ctx = item.get("ctx") or {}

    if err_type == "extra_forbidden":
        # Never echo the unknown key name (it may hold a misplaced secret or prompt text).
        parent_parts = _normalize_loc(raw_loc[:-1])
        parent = _format_loc(parent_parts)
        field = _container_field(parent_parts)
        if field == "claims":
            return f"{parent}: unexpected field; expected {{claim_id, expected_revision}}"
        if field in ("resources", "scope"):
            return f"{parent}: unexpected field; expected {{resource_type, resource_key, access}}"
        if parent == "action" and len(raw_loc) >= 2 and isinstance(raw_loc[1], str) and raw_loc[1] in _ACTION_MODEL_BY_TAG:
            allowed = ", ".join(_ACTION_MODEL_BY_TAG[raw_loc[1]].model_fields)
            return f"action: unexpected field (allowed: {allowed})"
        if parent == "request" and operation in _OPERATION_MODELS:
            allowed = ", ".join(_OPERATION_MODELS[operation].model_fields)
            return f"request: unexpected field (allowed: {allowed})"
        return f"{parent}: unexpected field (closed schema)"

    parts = _normalize_loc(raw_loc)
    path = _format_loc(parts)
    field = _container_field(parts)

    if err_type == "literal_error":
        expected = ctx.get("expected")
        if isinstance(expected, str):
            compact = expected.replace("'", "").replace(" or ", "|").replace(", ", "|")
            return f"{path}: expected {compact}"
        return f"{path}: invalid literal value"
    if err_type in ("union_tag_invalid", "union_tag_not_found"):
        expected = ctx.get("expected_tags")
        target = f"{path}.kind" if path == "action" else path
        return f"{target}: expected {expected}" if expected else f"{target}: required action kind"
    if err_type in ("model_type", "dict_type"):
        if field == "claims":
            return f"{path}: expected object {{claim_id, expected_revision}}"
        if field in ("resources", "scope"):
            return f"{path}: expected object {{resource_type, resource_key, access}}"
        return f"{path}: expected object"
    if err_type == "missing":
        if len(parts) >= 3 and parts[-3] == "claims" and isinstance(parts[-2], int):
            return f"{path}: required; each claim is {{claim_id, expected_revision}}"
        return f"{path}: required"
    if err_type == "value_error":
        msg = str(item.get("msg") or "invalid value")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        return f"{path}: {msg}"
    msg = str(item.get("msg") or err_type or "invalid value")
    return f"{path}: {msg}"


def format_validation_error(error: ValidationError, *, operation: str | None = None) -> str:
    """Format Pydantic validation errors safely: no user values, no unknown key names, bounded length."""
    parts: list[str] = []
    for item in error.errors(include_url=False, include_input=False):
        text = _format_one_error(item, operation)
        if text not in parts:
            parts.append(text)
        if len(parts) >= 2:
            break
    if not parts:
        return "Invalid cooperation request."
    summary = "; ".join(parts)
    if len(summary) > MAX_VALIDATION_MESSAGE_CHARS:
        return summary[:MAX_VALIDATION_MESSAGE_CHARS - 3].rstrip(" ,;:") + "..."
    return summary


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidRequest("Duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise InvalidRequest("Non-finite JSON number")


def bounded_object(value: dict[str, Any] | str) -> dict[str, Any]:
    """Decode without coercion, duplicate keys, nonfinite values or oversized trees."""
    try:
        if isinstance(value, str):
            if len(value.encode("utf-8")) > MAX_REQUEST_BYTES:
                raise InvalidRequest("Request exceeds 32768 UTF-8 bytes")
            value = json.loads(value, object_pairs_hook=_object_pairs,
                               parse_constant=_reject_constant)
        if type(value) is not dict:
            raise InvalidRequest("Request must be a JSON object")
        stack = [(value, 1)]
        nodes = 0
        while stack:
            current, depth = stack.pop()
            nodes += 1
            if nodes > MAX_REQUEST_BYTES:
                raise InvalidRequest("Request has too many values")
            if type(current) in (dict, list):
                if depth > MAX_JSON_DEPTH:
                    raise InvalidRequest("Request exceeds maximum JSON depth 8")
                if len(current) > MAX_REQUEST_BYTES:
                    raise InvalidRequest("Request has too many values")
                if type(current) is dict:
                    if not all(type(key) is str for key in current):
                        raise InvalidRequest("JSON object keys must be strings")
                    children = current.values()
                else:
                    children = current
                stack.extend((item, depth + 1) for item in children)
            elif type(current) is float:
                if not math.isfinite(current):
                    raise InvalidRequest("Non-finite JSON number")
            elif type(current) not in (str, int, bool, type(None)):
                raise InvalidRequest("Request contains a non-JSON value")
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise InvalidRequest("Request exceeds 32768 UTF-8 bytes")
    except (UnicodeError, RecursionError, OverflowError, json.JSONDecodeError) as exc:
        raise InvalidRequest("Malformed JSON request") from exc
    if value.get("protocol") != PROTOCOL:
        raise InvalidRequest("Unsupported cooperation protocol", "unsupported_version")
    return value


ModelT = TypeVar("ModelT", bound=StrictModel)


def _parse(model: type[ModelT], value: dict[str, Any] | str) -> ModelT:
    return model.model_validate(bounded_object(value))


def parse_register(value: dict[str, Any] | str) -> RegisterRequest:
    return _parse(RegisterRequest, value)


def parse_read(value: dict[str, Any] | str) -> ReadRequest:
    return _parse(ReadRequest, value)


def parse_apply(value: dict[str, Any] | str) -> ApplyRequest:
    return _parse(ApplyRequest, value)


def parse_send(value: dict[str, Any] | str) -> SendRequest:
    return _parse(SendRequest, value)


def parse_receive(value: dict[str, Any] | str) -> ReceiveRequest:
    return _parse(ReceiveRequest, value)


def parse_ack(value: dict[str, Any] | str) -> AckRequest:
    return _parse(AckRequest, value)


def parse_request_status(value: dict[str, Any] | str) -> RequestStatusRequest:
    return _parse(RequestStatusRequest, value)


def parse_request_update(value: dict[str, Any] | str) -> RequestUpdateRequest:
    return _parse(RequestUpdateRequest, value)


def parse_wait(value: dict[str, Any] | str) -> WaitRequest:
    return _parse(WaitRequest, value)


_REFERENCE_PREFIX = SCHEMA_REF_TEMPLATE.removesuffix("{model}")

# Four rewrites a validator cannot tell apart, measured on this export (#787). Pydantic
# titles every field and model after its own name, so resource_key carries
# "title":"Resource Key" beside the key that already says it: 12,988 of 72,325 characters of
# an annotation JSON Schema says a validator ignores. Identifier's body stands at 147 nodes,
# 145 of them exact copies a reference replaces and two carrying a sibling key, and
# Text at 64, each copy longer than a reference, while the numeric aliases are shorter inline
# and stay as they are. An anyOf of one typed branch and null says what a type array says,
# unless that branch fixes its values. A type beside const or enum says what they already
# fix. Together: 72,325 to 47,558.
# Each is a transform of the exported document and never of a model, so what the service
# accepts is untouched.
SHARED_SCALARS = ("Identifier", "Text")


def _drop_titles(node: Any) -> Any:
    """Every ``title``, which Pydantic derives from the name the key already carries."""
    if isinstance(node, dict):
        return {key: _drop_titles(value) for key, value in node.items() if key != "title"}
    if isinstance(node, list):
        return [_drop_titles(value) for value in node]
    return node


def _hoist_shared_scalars(schemas: dict[str, Any]) -> dict[str, Any]:
    """Each alias of ``SHARED_SCALARS`` as one definition that its copies reference.

    A copy is recognised by equality with what the alias itself produces, so a changed
    constraint keeps the two in step; a node carrying anything besides that body, a default
    for instance, is left inline.
    """
    bodies = {}
    for name in SHARED_SCALARS:
        body = TypeAdapter(globals()[name]).json_schema()
        body.pop("title", None)
        bodies[name] = body

    def rewrite(node: Any) -> Any:
        if isinstance(node, dict):
            for name, body in bodies.items():
                if node == body:
                    return {"$ref": SCHEMA_REF_TEMPLATE.format(model=name)}
            return {key: rewrite(value) for key, value in node.items()}
        if isinstance(node, list):
            return [rewrite(value) for value in node]
        return node

    return {**{name: rewrite(schema) for name, schema in schemas.items()}, **bodies}


def _merge_null_branches(node: Any) -> Any:
    """``anyOf`` of one typed branch and null, written as that branch with a type array.

    Only where the branch carries a plain ``type`` and no fixed value: the length, pattern
    and bound keywords beside it ignore null, but ``enum`` and ``const`` list the accepted
    values and null is not among them, so merging a nullable enum into a type array would
    reject the null its model allows. A branch that is a reference has no type to extend.
    """
    if isinstance(node, dict):
        rewritten = {key: _merge_null_branches(value) for key, value in node.items()}
        branches = rewritten.get("anyOf")
        if isinstance(branches, list) and len(branches) == 2 and {"type": "null"} in branches:
            branch = next(item for item in branches if item != {"type": "null"})
            if (isinstance(branch, dict) and isinstance(branch.get("type"), str)
                    and not ("enum" in branch or "const" in branch)):
                del rewritten["anyOf"]
                return {**branch, **rewritten, "type": [branch["type"], "null"]}
        return rewritten
    if isinstance(node, list):
        return [_merge_null_branches(value) for value in node]
    return node


def _drop_type_beside_a_fixed_value(node: Any) -> Any:
    """``type`` beside ``const`` or ``enum``, which fix the value and with it the type."""
    if isinstance(node, dict):
        rewritten = {key: _drop_type_beside_a_fixed_value(value) for key, value in node.items()}
        if "type" in rewritten and ("const" in rewritten or "enum" in rewritten):
            del rewritten["type"]
        return rewritten
    if isinstance(node, list):
        return [_drop_type_beside_a_fixed_value(value) for value in node]
    return node


def _references(node: Any) -> Any:
    """Every exported model name the node points at, by ``$ref`` or discriminator mapping.

    A target outside ``#/schemas/`` is not a model of this export, so it is not yielded;
    the export test, not this resolver, is what refuses one.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref":
                targets = [value]
            elif key == "mapping" and isinstance(value, dict):
                targets = list(value.values())
            else:
                yield from _references(value)
                continue
            for target in targets:
                if isinstance(target, str) and target.startswith(_REFERENCE_PREFIX):
                    yield target.removeprefix(_REFERENCE_PREFIX)
    elif isinstance(node, list):
        for value in node:
            yield from _references(value)


def json_schema_closure(name: str) -> dict[str, Any] | None:
    """The export narrowed to one model and everything it reaches, in the same layout.

    ``None`` for a name the export does not hold. A caller that needs one request's shape
    reads 742 to 1,713 characters instead of the whole document's 47,558 at #787, and
    ApplyRequest with its twelve actions 14,197; the whole document stays the right read
    for the responses, whose closures together are larger than it.
    """
    document = json_schemas()
    schemas = document["schemas"]
    if name not in schemas:
        return None
    selected: set[str] = set()
    pending = [name]
    while pending:
        current = pending.pop()
        if current in selected or current not in schemas:
            continue
        selected.add(current)
        pending.extend(_references(schemas[current]))
    return {**{key: value for key, value in document.items() if key != "schemas"},
            "schemas": {key: value for key, value in schemas.items() if key in selected}}


def json_schemas() -> dict[str, Any]:
    """Export one closed definition per model, nested objects included (#787).

    ``schemas`` holds every model once, and a nested object is a sibling entry a
    ``#/schemas/<Name>`` reference points at, so the document as a whole is the unit a
    reader resolves against. A self-contained root per model repeated each nested
    definition in up to nine roots and cost the resource 204,893 characters against
    47,558 here at #787, enough for a client to spill the read to a file instead of handing it
    to the model. The four rewrites above carry it from 72,325 to that figure without
    changing what validates; ``Identifier`` and ``Text`` are definitions of their own
    here, which the models do not have.
    """
    models = (RegisterRequest, ReadRequest, ApplyRequest, EventEnvelope, Claim,
              Artifact, AgreementTerms, Agreement, ErrorResponse, RegisterResponse,
              ReadResponse, ApplyResponse, SendRequest, ReceiveRequest, AckRequest,
              Message, SendResponse, ReceiveResponse, AckResponse,
              RequestStatusRequest, RequestUpdateRequest, WaitRequest, TrackedRequest,
              MailboxNotification, RequestStatusResponse, WaitResponse, *ACTION_MODELS)
    _, definitions = models_json_schema([(model, "validation") for model in models],
                                        ref_template=SCHEMA_REF_TEMPLATE)
    schemas = _hoist_shared_scalars(_drop_titles(definitions["$defs"]))
    schemas = _drop_type_beside_a_fixed_value(_merge_null_branches(schemas))
    return {"protocol": PROTOCOL, "max_request_bytes": MAX_REQUEST_BYTES,
            "max_json_depth": MAX_JSON_DEPTH, "schemas": schemas}

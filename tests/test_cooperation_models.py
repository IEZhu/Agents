"""The public parser rejects malformed input before service side effects."""
import json
import re
import sys
from copy import deepcopy
from pathlib import Path
from typing import get_args, get_type_hints

import jsonschema
import pytest
from pydantic import ConfigDict, ValidationError, create_model

from src import request_diagnostics
from src.cooperation import models, shape
from src.cooperation.models import (ACTION_MODELS, MAX_DIAGNOSTICS, PROTOCOL, SCHEMA_REF_TEMPLATE,
                                    ApplyRequest, ApplyResponse, Artifact, ErrorResponse,
                                    EventEnvelope, InvalidRequest, ReadResponse,
                                    RegisterResponse, json_schemas,
                                    SnapshotCounts, SendResponse, ReceiveResponse, AckResponse,
                                    parse_apply, parse_read, parse_register, parse_send,
                                    parse_receive, parse_ack)


# A regression ceiling, not a client limit: shared definitions and the four rewrites of
# json_schemas() exported 47,558 characters at #787, the per-root copies with titles 204,893, and a
# figure near this one means some of that came back (#787).
SCHEMA_EXPORT_CEILING = 60_000
RESOURCE = {"resource_type": "physical_file", "resource_key": "checkout:src/a.py", "access": "write"}
CHECKPOINT = {"trigger": "One file is validated", "max_interval_seconds": 300}
CLAIM = {"claim_id": "claim-1", "expected_revision": 1}
DIGEST = "a" * 64


def proposal():
    return {
        "kind": "propose", "agreement_id": "agreement-1", "proposal_revision": 1,
        "pattern": "partition_join", "required_participants": ["p1", "p2"],
        "task_bindings": [{"participant_id": p, "task_id": f"task-{p}", "attempt_id": "1",
                           "generation": 1} for p in ("p1", "p2")],
        "terms": {"scope": "Two isolated edits", "resources": [{**RESOURCE, "owner": "p1"}],
                  "integrator": "p1", "checkpoint": CHECKPOINT,
                  "completion_conditions": ["Both results validated"]},
    }


def action_fixtures():
    return [
        {"kind": "declare_intent", "checkpoint": CHECKPOINT},
        proposal(),
        {"kind": "acknowledge", "agreement_id": "agreement-1", "proposal_revision": 1, "terms_digest": DIGEST},
        {"kind": "reject", "agreement_id": "agreement-1", "proposal_revision": 1, "reason": "Conflicting scope"},
        {"kind": "acquire", "resources": [RESOURCE], "work_unit_id": "unit-1", "checkpoint": CHECKPOINT},
        {"kind": "heartbeat"},
        {"kind": "checkpoint", "checkpoint_id": "checkpoint-1", "release_ready": True},
        {"kind": "release", "claims": [CLAIM], "reason": "Work unit done"},
        {"kind": "handoff", "claims": [CLAIM], "old_owner": "p1", "new_owner": "p2",
         "old_generation": 1, "new_generation": 1, "checkpoint_id": "checkpoint-1", "agreement_id": "agreement-1"},
        {"kind": "accept_artifact", "artifact_id": "artifact-1", "digest": DIGEST, "head_revision": "abc123",
         "producer_task_id": "task-p1", "producer_attempt_id": "1", "consumer_task_id": "task-p2", "consumer_attempt_id": "1"},
        {"kind": "cancel", "reason": "Owner cancelled"},
        {"kind": "recover", "service_epoch": 2, "previous_generation": 1,
         "execution_evidence": {"kind": "stopped", "reference": "host:execution/1", "execution_id": "exec-1"},
         "reconciliation": {"checkpoint_id": "checkpoint-1", "inspected": True, "summary": "Dirty state reviewed"}},
    ]


def request(action):
    return {"protocol": PROTOCOL, "repository_id": "repo-1", "participant_id": "p1",
            "capability": "private-capability", "operation_id": "op-1", "expected_revision": 0,
            "expected_generation": 1, "action": deepcopy(action)}


@pytest.mark.parametrize("action", action_fixtures(), ids=lambda action: action["kind"])
def test_each_action_round_trips_and_is_closed(action):
    model = parse_apply(request(action))
    assert isinstance(model, ApplyRequest)
    assert parse_apply(model.model_dump_json()) == model
    assert model.action.kind == action["kind"]
    bad = request(action)
    bad["action"]["arbitrary_database_field"] = "no"
    with pytest.raises(ValidationError):
        parse_apply(bad)


def _schema_titles(node):
    """Every ``title`` left in the export; Pydantic's are dropped on the way out (#787)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "title":
                yield value
            else:
                yield from _schema_titles(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_titles(value)


def _schema_refs(node):
    """Every reference the export carries: ``$ref`` and discriminator mappings alike.

    A mapping target is yielded whatever it is, so an absolute URI or a non-string
    cannot slip past the caller's prefix and lookup assertions (#788 review).
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value
            elif key == "mapping" and isinstance(value, dict):
                yield from value.values()
            else:
                yield from _schema_refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_refs(value)


def test_exact_action_set_and_exported_schemas():
    assert set(ApplyRequest.model_json_schema()["properties"]["action"]["discriminator"]["mapping"]) == {
        "declare_intent", "propose", "acknowledge", "reject", "acquire", "heartbeat",
        "checkpoint", "release", "handoff", "accept_artifact", "cancel", "recover",
    }
    assert len(ACTION_MODELS) == len(action_fixtures()) == 12
    stored = json.loads((Path(__file__).parents[1] / "docs/agent-cooperation/schemas.json").read_text())
    assert stored == json_schemas()
    assert not list(_schema_titles(stored["schemas"])), "titles are not exported (#787)"
    for name, schema in stored["schemas"].items():
        # One shared set of definitions: a root carrying its own copies is the #787 regression.
        assert "$defs" not in schema, name
        # Every object is closed. A shared scalar definition is not an object and has none.
        if schema.get("type") == "object" and "anyOf" not in schema:
            assert schema["additionalProperties"] is False, name
        if name in ("Identifier", "Text"):
            assert schema["type"] == "string" and schema["minLength"] == 1, name
    prefix = SCHEMA_REF_TEMPLATE.removesuffix("{model}")
    for ref in _schema_refs(stored["schemas"]):
        assert isinstance(ref, str), ref
        assert ref.startswith(prefix), ref
        assert ref.removeprefix(prefix) in stored["schemas"], ref
    assert len(json.dumps(stored, ensure_ascii=False, separators=(",", ":"))) < SCHEMA_EXPORT_CEILING


def _nullable_enums(schemas):
    """Every exported field that is an enum or a const beside a null branch."""
    for name, schema in schemas.items():
        for field, spec in schema.get("properties", {}).items():
            branches = spec.get("anyOf")
            if not isinstance(branches, list) or {"type": "null"} not in branches:
                continue
            fixed = [b for b in branches if isinstance(b, dict) and ("enum" in b or "const" in b)]
            if fixed:
                yield name, field, spec, fixed[0]


def test_a_nullable_enum_still_accepts_the_null_its_model_allows():
    """#791 review: merged into a type array, the enum would have rejected null.

    ``enum`` lists the accepted values and null is not among them, so a nullable enum has
    to keep its null branch however the type keyword is written around it.
    """
    stored = json.loads((Path(__file__).parents[1] / "docs/agent-cooperation/schemas.json").read_text())
    fields = list(_nullable_enums(stored["schemas"]))
    assert {name for name, _, _, _ in fields} >= {"ExternalQuotaObservation", "MailboxNotification"}
    for name, field, spec, fixed in fields:
        schema = {**spec, "schemas": stored["schemas"]}
        jsonschema.Draft202012Validator(schema).validate(None)
        member = fixed["const"] if "const" in fixed else fixed["enum"][0]
        jsonschema.Draft202012Validator(schema).validate(member)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator(schema).validate("not-a-member-of-this-enum")


def test_register_and_read_defaults_and_parent_binding():
    registration = {"protocol": PROTOCOL, "checkout_path": "/checkout", "root_task_id": "root",
                    "task_id": "task", "attempt_id": "1", "scope": [RESOURCE]}
    assert parse_register(registration).communication_mode == "mcp"
    for mode in ("mcp", "native", "parent_relay", "checkpoint"):
        assert parse_register({**registration, "communication_mode": mode}).communication_mode == mode
    with pytest.raises(ValidationError):
        parse_register({**registration, "scope": []})
    with pytest.raises(ValidationError):
        parse_register({**registration, "parent_id": "parent"})
    read = parse_read({"protocol": PROTOCOL, "repository_id": "repo"})
    assert read.limit == 50
    assert read.cursor is None
    assert read.offset == 0


def mailbox_request(**fields):
    return {"protocol": PROTOCOL, "repository_id": "repo", "participant_id": "sender",
            "capability": "private-capability", **fields}


def test_mailbox_request_defaults_and_private_representations():
    send = parse_send(mailbox_request(operation_id="send", recipient_id="recipient", body="private body"))
    assert send.kind == "notice" and send.subject_id is None
    assert send.reply_to is None and send.correlation_id is None
    assert "private-capability" not in repr(send) and "private body" not in repr(send)
    receive = parse_receive(mailbox_request())
    assert receive.after_cursor == 0 and receive.limit == 20 and receive.include_acknowledged is False
    ack = parse_ack(mailbox_request(operation_id="ack", message_ids=["m1", "m2"]))
    assert ack.message_ids == ["m1", "m2"]
    for model, parser in ((send, parse_send), (receive, parse_receive), (ack, parse_ack)):
        assert parser(model.model_dump_json()) == model
        for field in ("expected_revision", "expected_generation", "unknown"):
            with pytest.raises(ValidationError):
                parser({**model.model_dump(), field: 1})


@pytest.mark.parametrize("field,value", [
    ("body", ""), ("body", "  "), ("body", "x" * 4001), ("body", 1),
    ("recipient_id", "../recipient"), ("kind", "command"), ("reply_to", True),
    ("correlation_id", ""), ("capability", 42), ("operation_id", None),
])
def test_send_rejects_invalid_fields(field, value):
    with pytest.raises(ValidationError):
        parse_send(mailbox_request(operation_id="send", recipient_id="recipient", body="body") |
                   {field: value})


@pytest.mark.parametrize("fields", [
    {"after_cursor": True}, {"after_cursor": -1}, {"after_cursor": "1"}, {"after_cursor": 2**63},
    {"limit": True}, {"limit": 0}, {"limit": 51}, {"limit": "20"},
    {"include_acknowledged": "true"}, {"include_acknowledged": 1},
])
def test_receive_rejects_coerced_or_unbounded_fields(fields):
    with pytest.raises(ValidationError):
        parse_receive(mailbox_request(**fields))


@pytest.mark.parametrize("ids", [[], ["m1", "m1"], [f"m{i}" for i in range(51)],
                                  [True], "m1", ["invalid/id"]])
def test_ack_requires_unique_bounded_message_ids(ids):
    with pytest.raises(ValidationError):
        parse_ack(mailbox_request(operation_id="ack", message_ids=ids))


@pytest.mark.parametrize("parser,fields", [
    (parse_send, {"operation_id": "send", "recipient_id": "recipient", "body": "body"}),
    (parse_receive, {}),
    (parse_ack, {"operation_id": "ack", "message_ids": ["message"]}),
])
def test_mailbox_parsers_reject_duplicate_keys_versions_and_oversized_requests(parser, fields):
    encoded = json.dumps(mailbox_request(**fields))
    with pytest.raises(InvalidRequest, match="Duplicate"):
        parser(encoded[:-1] + ', "protocol": "' + PROTOCOL + '"}')
    with pytest.raises(InvalidRequest) as error:
        parser({**mailbox_request(**fields), "protocol": "unsupported"})
    assert error.value.code == "unsupported_version"
    with pytest.raises(InvalidRequest, match="bytes"):
        parser({**mailbox_request(**fields), "extra": "😀" * 9000})


def test_mailbox_responses_are_typed_closed_and_bounded():
    message = {"message_id": "m1", "cursor": 1, "repository_id": "repo", "sender_id": "sender",
               "recipient_id": "recipient", "actor_id": "sender", "kind": "request", "body": "private body",
               "reply_to": None, "correlation_id": "discussion", "created_at": 1.0,
               "acknowledged_at": None, "acknowledged_by": None}
    sent = {"protocol": PROTOCOL, "status": "ok", "repository_id": "repo", "message": message}
    received = {"protocol": PROTOCOL, "status": "ok", "repository_id": "repo", "participant_id": "recipient",
                "messages": [message], "next_cursor": 1, "has_more": False}
    acknowledged = {"protocol": PROTOCOL, "status": "ok", "repository_id": "repo", "participant_id": "recipient",
                    "message_ids": ["m1"], "acknowledged_at": 2.0}
    for model, response in ((SendResponse, sent), (ReceiveResponse, received), (AckResponse, acknowledged)):
        assert model.model_validate(response).model_dump(mode="json") == response
        with pytest.raises(ValidationError):
            model.model_validate({**response, "capability": "private-capability"})
        assert model.model_validate({"status": "error", "error": "mailbox_full", "message": "Inbox full"})
    with pytest.raises(ValidationError):
        SendResponse.model_validate({**sent, "message": {**message, "capability": "private-capability"}})
    with pytest.raises(ValidationError):
        ReceiveResponse.model_validate({**received, "messages": [message] * 51})


@pytest.mark.parametrize("offset", [True, -1, 1.0, "1"])
def test_snapshot_offset_is_strict_and_nonnegative(offset):
    with pytest.raises(ValidationError):
        parse_read({"protocol": PROTOCOL, "repository_id": "repo", "offset": offset})


def test_snapshot_pagination_counts_are_compatible_and_explicit():
    assert parse_read({"protocol": PROTOCOL, "repository_id": "repo", "offset": 50}).offset == 50
    counts = SnapshotCounts(participants=2, agreements=1)
    assert counts.model_dump() == {"participants": 2, "agreements": 1, "claims": 0,
                                   "artifacts": 0, "dependencies": 0, "ready": 0}
    assert SnapshotCounts(participants=2, agreements=1, claims=125).claims == 125
    with pytest.raises(ValidationError):
        SnapshotCounts(participants=2, agreements=1, claims=True)


@pytest.mark.parametrize("value", [True, -1.0, "1000", float("inf")])
def test_snapshot_time_rejects_invalid_timestamp(value):
    with pytest.raises((ValidationError, InvalidRequest)):
        parse_read({"protocol": PROTOCOL, "repository_id": "repo", "snapshot_time": value})


def test_coordinator_reconciliation_is_not_a_client_action():
    with pytest.raises(ValidationError):
        parse_apply(request({"kind": "reconcile", "reason": "heartbeat_overdue"}))


@pytest.mark.parametrize("field,value", [("expected_revision", True), ("expected_revision", "0"),
                                        ("expected_revision", 0.0), ("expected_generation", False),
                                        ("expected_generation", 0), ("capability", 42)])
def test_primitive_types_are_not_coerced(field, value):
    data = request({"kind": "heartbeat"})
    data[field] = value
    with pytest.raises(ValidationError):
        parse_apply(data)


@pytest.mark.parametrize("limit", [True, 101, 0, "50"])
def test_read_limit_is_strict_and_bounded(limit):
    with pytest.raises(ValidationError):
        parse_read({"protocol": PROTOCOL, "repository_id": "repo", "limit": limit})


@pytest.mark.parametrize("bad_json", [
    '{"protocol":"agents-core/cooperation/1","repository_id":"repo","limit":1,"limit":2}',
    '{"protocol":"agents-core/cooperation/1","repository_id":"repo","limit":NaN}',
    '{"protocol":"agents-core/cooperation/1","repository_id":"repo","limit":Infinity}',
    '{"protocol":"agents-core/cooperation/1","repository_id":"repo","limit":1e9999}',
    '{"protocol":"agents-core/cooperation/1","repository_id":"repo","x":{"secret":1,"secret":2}}',
])
def test_duplicate_and_nonfinite_json_is_rejected_without_echoing_values(bad_json):
    with pytest.raises(InvalidRequest) as error:
        parse_read(bad_json)
    assert "secret" not in str(error.value)


def test_depth_bytes_items_and_non_json_values():
    data = request({"kind": "heartbeat"})
    nested = {}
    data["extra"] = nested
    for _ in range(8):
        nested["x"] = {}
        nested = nested["x"]
    with pytest.raises(InvalidRequest, match="depth"):
        parse_apply(data)
    with pytest.raises(InvalidRequest, match="bytes"):
        parse_apply(request({"kind": "cancel", "reason": "😀" * 9000}))
    with pytest.raises(ValidationError):
        parse_apply(request({"kind": "acquire", "resources": [RESOURCE] * 51,
                             "work_unit_id": "unit", "checkpoint": CHECKPOINT}))
    with pytest.raises(InvalidRequest):
        parse_read({"protocol": PROTOCOL, "repository_id": "repo", "cursor": object()})
    with pytest.raises(InvalidRequest):
        parse_read({"protocol": PROTOCOL, "repository_id": "repo", "cursor": float("nan")})


def test_secret_is_not_in_repr_or_validation_error():
    data = request({"kind": "heartbeat"})
    assert "private-capability" not in repr(parse_apply(data))
    data["capability"] = "PRIVATE_SECRET" * 500
    with pytest.raises(ValidationError) as error:
        parse_apply(data)
    assert "PRIVATE_SECRET" not in str(error.value)


def test_unsupported_version_has_typed_error():
    with pytest.raises(InvalidRequest) as error:
        parse_read({"protocol": "agents-core/cooperation/2", "repository_id": "repo"})
    assert error.value.code == "unsupported_version"


@pytest.mark.parametrize("mutate", [
    lambda p: p["required_participants"].append("p1"),
    lambda p: p["terms"].update(integrator="outsider"),
    lambda p: p["task_bindings"].pop(),
    lambda p: p.update(proposal_revision=2),
    lambda p: p["terms"]["resources"][0].update(owner="outsider"),
])
def test_proposal_has_exact_participants_and_prior_revision(mutate):
    data = proposal()
    mutate(data)
    with pytest.raises(ValidationError):
        parse_apply(request(data))


def test_artifact_references_are_closed_but_never_fetched():
    artifact = {"artifact_id": "artifact", "producer_task_id": "producer", "producer_attempt_id": "1",
                "repository_id": "repo", "base_revision": "base", "head_revision": "head",
                "path": "src/not-present.py", "digest": DIGEST, "media_type": "text/plain", "summary": "Pinned output"}
    assert Artifact.model_validate(artifact).path == "src/not-present.py"
    for changed in ({"path": "../outside"}, {"path": "/outside"}, {"uri": "https://example.invalid"}):
        with pytest.raises(ValidationError):
            Artifact.model_validate({**artifact, **changed})


def test_event_has_exact_envelope_and_typed_payload():
    event = {"protocol": PROTOCOL, "event_id": "event", "operation_id": "op", "repository_id": "repo",
             "revision": 1, "actor_id": "p1", "subject_id": None, "task_id": "task", "attempt_id": "1",
             "generation": 1, "kind": "heartbeat", "agreement_id": None, "proposal_revision": None,
             "reply_to": None, "created_at": 1792065600.0, "payload": {"kind": "heartbeat"}}
    assert EventEnvelope.model_validate(event).payload.kind == "heartbeat"
    with pytest.raises(ValidationError):
        EventEnvelope.model_validate({**event, "kind": "cancel"})


@pytest.mark.parametrize("response_type", [RegisterResponse, ReadResponse, ApplyResponse])
def test_closed_response_schemas_include_bounded_declared_diagnostics(response_type):
    schema = response_type.model_json_schema()
    assert schema["type"] == "object"
    for nested in schema["$defs"].values():
        if nested.get("type") == "object":
            assert nested["additionalProperties"] is False
    error = {"protocol": PROTOCOL, "status": "error", "error": "claim_conflict", "message": "Resource held",
             "claim_ids": ["claim-1"], "owner": "other", "service_epoch": 2}
    assert isinstance(response_type.model_validate(error).root, ErrorResponse)
    with pytest.raises(ValidationError):
        response_type.model_validate({**error, "capability": "private"})


def test_apply_receipt_fields_match_the_event_action():
    event = {"protocol": PROTOCOL, "event_id": "event", "operation_id": "op", "repository_id": "repo",
             "revision": 1, "actor_id": "p1", "subject_id": None, "task_id": "task", "attempt_id": "1",
             "generation": 1, "kind": "heartbeat", "agreement_id": None, "proposal_revision": None,
             "reply_to": None, "created_at": 1792065600.0, "payload": {"kind": "heartbeat"}}
    response = {"protocol": PROTOCOL, "status": "ok", "revision": 1, "generation": 1,
                "service_epoch": 1, "cursor": 1, "event": event, "checkpoint_required": []}
    assert ApplyResponse.model_validate(response).root.event.kind == "heartbeat"
    response.pop("checkpoint_required")
    response["accepted"] = True
    with pytest.raises(ValidationError):
        ApplyResponse.model_validate(response)


def test_declared_queue_reports_strict_bounded_truncation_metadata():
    event = {"protocol": PROTOCOL, "event_id": "event", "operation_id": "op", "repository_id": "repo",
             "revision": 1, "actor_id": "p1", "subject_id": None, "task_id": "task", "attempt_id": "1",
             "generation": 1, "kind": "declare_intent", "agreement_id": None, "proposal_revision": None,
             "reply_to": None, "created_at": 1792065600.0,
             "payload": {"kind": "declare_intent", "checkpoint": CHECKPOINT}}
    response = {"protocol": PROTOCOL, "status": "ok", "revision": 1, "generation": 1,
                "service_epoch": 1, "cursor": 1, "event": event, "base_priority": 1,
                "priority_verified": False, "ready": []}
    parsed = ApplyResponse.model_validate(response).root
    assert parsed.ready_count == 0
    assert parsed.ready_truncated is False
    parsed = ApplyResponse.model_validate({**response, "ready_count": 125, "ready_truncated": True}).root
    assert parsed.ready_count == 125
    assert parsed.ready_truncated is True
    for fields in ({"ready_count": True}, {"ready_count": -1}, {"ready_truncated": 1}):
        with pytest.raises(ValidationError):
            ApplyResponse.model_validate({**response, **fields})


def test_read_dependency_cycles_are_closed_bounded_text_lists():
    response = {"protocol": PROTOCOL, "status": "ok", "repository_id": "repo", "revision": 1,
                "service_epoch": 1, "minimum_cursor": 0, "snapshot_cursor": 0, "snapshot_time": 1000.0, "next_cursor": 0,
                "has_more_events": False, "participants": [], "agreements": [],
                "snapshot_counts": {"participants": 0, "agreements": 0}, "snapshot_truncated": False,
                "claims": [], "artifacts": [], "dependencies": [], "ready": [], "events": [],
                "limitations": "Metadata only"}
    default = ReadResponse.model_validate(response).root
    assert default.dependency_cycles == []
    assert default.dependency_cycles_count == 0
    assert default.dependency_cycles_truncated is False
    cycle = ["producer/1", "consumer/1", "producer/1"]
    assert ReadResponse.model_validate({**response, "dependency_cycles": [cycle]}).root.dependency_cycles == [cycle]
    preview = ReadResponse.model_validate({**response, "dependency_cycles": [cycle],
                                          "dependency_cycles_count": 125,
                                          "dependency_cycles_truncated": True}).root
    assert preview.dependency_cycles_count == 125
    assert preview.dependency_cycles_truncated is True
    for fields in ({"dependency_cycles_count": True}, {"dependency_cycles_count": -1},
                   {"dependency_cycles_count": 1.0}, {"dependency_cycles_truncated": 1}):
        with pytest.raises(ValidationError):
            ReadResponse.model_validate({**response, **fields})
    for cycles in ([cycle] * 101, [["task/1"] * 51], [[True]], [["x" * 4001]]):
        with pytest.raises(ValidationError):
            ReadResponse.model_validate({**response, "dependency_cycles": cycles})


def test_dependency_cycle_error_preview_reports_truncation_without_expanding_bound():
    error = {"protocol": PROTOCOL, "status": "error", "error": "dependency_cycle",
             "message": "Dependency cycle requires reconciliation"}
    assert ErrorResponse.model_validate(error).cycle_truncated is False
    preview = [f"task-{index}/1" for index in range(50)]
    parsed = ErrorResponse.model_validate({**error, "cycle": preview, "cycle_truncated": True})
    assert parsed.cycle == preview
    assert parsed.cycle_truncated is True
    with pytest.raises(ValidationError):
        ErrorResponse.model_validate({**error, "cycle_truncated": 1})
    with pytest.raises(ValidationError):
        ErrorResponse.model_validate({**error, "cycle": preview + ["task-50/1"], "cycle_truncated": True})


def test_owner_cleanup_is_a_typed_offline_event_not_an_apply_action():
    event = {"protocol": PROTOCOL, "event_id": "event", "operation_id": "op", "repository_id": "repo",
             "revision": 1, "actor_id": "installation_owner", "subject_id": "p1", "task_id": "task",
             "attempt_id": "1", "generation": 2, "kind": "owner_cleanup", "agreement_id": None,
             "proposal_revision": None, "reply_to": None, "created_at": 1792065600.0,
             "payload": {"reason": "Owner authorized", "inspection": "Checkpoint inspected",
                         "execution_pid": 42, "checkpoint_id": None, "released_claims": []}}
    assert EventEnvelope.model_validate(event).kind == "owner_cleanup"
    with pytest.raises(ValidationError):
        parse_apply(request({"kind": "owner_cleanup", **event["payload"]}))
    event["payload"]["execution_pid"] = True
    with pytest.raises(ValidationError):
        EventEnvelope.model_validate(event)


def test_real_service_outputs_match_closed_projection_schemas(tmp_path):
    from src.cooperation.identity import CooperationIdentity
    from src.cooperation.service import CooperationService

    service = CooperationService(tmp_path / "state", clock=lambda: 1000.0)
    identity = CooperationIdentity("repo", "workspace", "checkout", str(tmp_path), "base", "dev", str(tmp_path))
    scope = [{"resource_type": "logical_intent", "resource_key": "api/orders", "access": "write"}]
    registration = {"protocol": PROTOCOL, "checkout_path": str(tmp_path), "root_task_id": "root",
                    "task_id": "task", "attempt_id": "1", "scope": scope}
    service.start()
    try:
        registered = service.register(parse_register(registration), identity)
        RegisterResponse.model_validate(registered)
        assert registered["status"] == "ok"
        participant = registered["participant_id"]
        revision = registered["revision"]
        actions = [{"kind": "heartbeat"}, {"kind": "declare_intent", "resources": scope, "checkpoint": CHECKPOINT},
                   {"kind": "propose", "agreement_id": "agreement", "pattern": "single_writer_reviewers",
                    "required_participants": [participant], "task_bindings": [{"participant_id": participant,
                        "task_id": "task", "attempt_id": "1", "generation": 1}],
                    "terms": {"scope": "Bounded work", "resources": [{**scope[0], "owner": participant}],
                              "integrator": participant, "checkpoint": CHECKPOINT,
                              "completion_conditions": ["Validated result"]}}]
        for index, action in enumerate(actions):
            data = {**request(action), "repository_id": "repo", "participant_id": participant,
                    "capability": registered["capability"], "operation_id": f"op-{index}",
                    "expected_revision": revision}
            response = service.apply(parse_apply(data), identity)
            ApplyResponse.model_validate(response)
            assert response["status"] == "ok"
            revision = response["revision"]
        snapshot = service.read(parse_read({"protocol": PROTOCOL, "repository_id": "repo"}), identity)
        ReadResponse.model_validate(snapshot)
        assert snapshot["status"] == "ok"
        assert len(snapshot["events"]) == 3
        assert "capability" not in json.dumps(snapshot)
    finally:
        service.close()


def test_the_acknowledgement_window_covers_a_turn_gap_and_stays_bounded():
    # A peer that acts only at its turn boundaries answers minutes or hours
    # later; the window still ends, so an unanswered proposal expires.
    action = proposal()
    assert parse_apply(request(action)).action.terms.acknowledgement_timeout_seconds == 3600
    action["terms"]["acknowledgement_timeout_seconds"] = 86400
    assert parse_apply(request(action)).action.terms.acknowledgement_timeout_seconds == 86400
    action["terms"]["acknowledgement_timeout_seconds"] = 86401
    with pytest.raises(ValidationError):
        parse_apply(request(action))


# What a refused shape tells its caller (#599): every case below is a mistake a session made
# and could not diagnose from "Invalid cooperation request." alone.
REGISTRATION = {"protocol": PROTOCOL, "checkout_path": "/checkout", "root_task_id": "root",
                "task_id": "task", "attempt_id": "1", "scope": [RESOURCE]}
READ = {"protocol": PROTOCOL, "repository_id": "repo"}
RECOVER = {"kind": "recover", "service_epoch": 2, "previous_generation": 1,
           "execution_evidence": {"kind": "stopped", "reference": "host:execution/1", "execution_id": "exec-1"},
           "reconciliation": {"checkpoint_id": None, "inspected": True, "summary": "Dirty state reviewed"}}


def refused(operation, value):
    """The error response the server sends for a request that operation's parser refuses."""
    try:
        getattr(models, "parse_" + operation)(value)
    except ValueError as error:
        response = shape.refusal(operation, error)
        # The closed response model accepts it, so the server never falls back to store_unavailable.
        assert ErrorResponse.model_validate(response).model_dump(mode="json")["diagnostics"] == (
            response["diagnostics"])
        return response
    raise AssertionError("the request was accepted")


def problems(response):
    return {item["path"]: item["code"] for item in response["diagnostics"]}


def messages(response):
    return {item["path"]: item["message"] for item in response["diagnostics"]}


def response_lines(response):
    return [(item["path"], item["code"], item["message"]) for item in response["diagnostics"]]


def test_an_unknown_resource_type_names_its_path_and_the_allowed_values():
    response = refused("register", {**REGISTRATION, "scope": [
        {"resource_type": "path", "resource_key": "src/a.py", "access": "rw"}]})
    assert response["error"] == "invalid_request"
    assert problems(response) == {"$.scope[0].resource_type": "not_one_of", "$.scope[0].access": "not_one_of"}
    told = messages(response)
    assert told["$.scope[0].resource_type"] == (
        "Must be one of physical_file, physical_subtree, logical_intent, integration_target, "
        "shared_git, heavy_execution, external_quota.")
    for value in get_args(models.ResourceType):
        assert value in told["$.scope[0].resource_type"]
    for value in get_args(models.Access):
        assert value in told["$.scope[0].access"]
    # The message alone settles the first problem and counts the rest.
    assert response["message"] == ("Invalid cooperation request. 2 problems, all in diagnostics; the first: "
                                   "$.scope[0].resource_type: " + told["$.scope[0].resource_type"])


@pytest.mark.parametrize("operation,value,expected", [
    ("apply", request({"kind": "acquire", "resources": [RESOURCE], "work_unit_id": "unit-1"}),
     {"$.action.checkpoint": "missing"}),
    ("apply", request({"kind": "acquire", "claims": [RESOURCE]}),
     {"$.action.resources": "missing", "$.action.work_unit_id": "missing",
      "$.action.checkpoint": "missing", "$.action.claims": "unknown_field"}),
    ("apply", request({"kind": "release", "claim_ids": ["claim-1"], "checkpoint_id": "checkpoint-1"}),
     {"$.action.claims": "missing", "$.action.reason": "missing",
      "$.action.claim_ids": "unknown_field", "$.action.checkpoint_id": "unknown_field"}),
    ("apply", request({"kind": "release", "claims": [{"claim_id": "claim-1", "revision": 676}], "reason": "Done"}),
     {"$.action.claims[0].expected_revision": "missing", "$.action.claims[0].revision": "unknown_field"}),
    ("apply", request({"kind": "release", "claims": [CLAIM]}), {"$.action.reason": "missing"}),
    ("apply", request({"kind": "checkpoint", "checkpoint_id": "checkpoint-1", "release_ready": True,
                       "checks": [{"name": "py_compile", "status": "pass", "detail": "clean"}]}),
     {"$.action.checks[0].status": "not_one_of", "$.action.checks[0].detail": "unknown_field"}),
    ("apply", request({**RECOVER, "reconciliation": {**RECOVER["reconciliation"], "inspected_note": None}}),
     {"$.action.reconciliation.inspected_note": "unknown_field"}),
    ("apply", request({**RECOVER, "reconciliation": {**RECOVER["reconciliation"], "claims": [CLAIM]}}),
     {"$.action.reconciliation.claims": "unknown_field"}),
    ("apply", request({"kind": "acquired"}), {"$.action.kind": "not_one_of"}),
    ("apply", request({"work_unit_id": "unit-1"}), {"$.action.kind": "missing"}),
    ("apply", {**request({}), "action": "heartbeat"}, {"$.action": "invalid_type"}),
    ("read", {**READ, "participant_id": "p1", "capability": "private-capability"},
     {"$.participant_id": "unknown_field", "$.capability": "unknown_field"}),
    ("read", {**READ, "limit": 101, "offset": -1, "cursor": "1", "repository_id": "re po",
              "task_ids": ["task"] * 51},
     {"$.limit": "out_of_range", "$.offset": "out_of_range", "$.cursor": "invalid_type",
      "$.repository_id": "invalid_format", "$.task_ids": "out_of_range"}),
    ("register", {key: value for key, value in REGISTRATION.items() if key != "scope"}, {"$.scope": "missing"}),
    ("send", {**READ, "participant_id": "p1", "capability": "private-capability"},
     {"$.operation_id": "missing", "$.recipient_id": "missing", "$.body": "missing"}),
])
def test_one_refusal_names_every_wrong_field_of_a_request(operation, value, expected):
    response = refused(operation, value)
    assert response["error"] == "invalid_request"
    assert problems(response) == expected
    first = response["diagnostics"][0]
    assert f"{first['path']}: {first['message']}" in response["message"]


def test_the_tag_that_selects_an_action_is_not_a_path_segment():
    """Pydantic's location reads action, acquire, checkpoint; the request has no key acquire."""
    with pytest.raises(ValidationError) as error:
        parse_apply(request({"kind": "acquire", "resources": [RESOURCE], "work_unit_id": "unit-1"}))
    assert error.value.errors()[0]["loc"] == ("action", "acquire", "checkpoint")
    # checkpoint is both an action kind and a field of two other actions.
    assert problems(refused("apply", request({"kind": "declare_intent"}))) == {"$.action.checkpoint": "missing"}
    assert problems(refused("apply", request({"kind": "checkpoint"}))) == {"$.action.checkpoint_id": "missing"}
    nested = refused("apply", request({"kind": "checkpoint", "checkpoint_id": "c", "checkpoint": CHECKPOINT}))
    assert problems(nested) == {"$.action.checkpoint": "unknown_field"}


def test_a_missing_field_says_what_it_has_to_be():
    told = messages(refused("apply", request({"kind": "acquire", "claims": [RESOURCE]})))
    assert told["$.action.checkpoint"] == "Required: an object with trigger."
    assert told["$.action.resources"] == "Required: a list of objects with resource_type, resource_key, access."
    assert told["$.action.work_unit_id"] == "Required: a string."
    assert told["$.action.claims"] == (
        "Unknown field. This object takes: kind, resources, work_unit_id, checkpoint, agreement_id.")
    release = messages(refused("apply", request({"kind": "release"})))
    assert release["$.action.claims"] == "Required: a list of objects with claim_id, expected_revision."
    scope = messages(refused("register", {**REGISTRATION, "scope": [{"resource_key": "src/a.py"}]}))
    assert scope["$.scope[0].access"] == "Required: one of snapshot_read, write, integrate."
    recover = messages(refused("apply", request({**RECOVER, "reconciliation": {"inspected": True}})))
    assert recover["$.action.reconciliation.checkpoint_id"] == "Required: a string or null."
    missing = messages(refused("apply", {key: value for key, value in request({}).items() if key != "action"}))
    assert missing["$.action"].startswith("Required: an object whose kind is one of ")
    for model in ACTION_MODELS:
        assert get_args(model.model_fields["kind"].annotation)[0] in missing["$.action"]
    kind = messages(refused("apply", request({"work_unit_id": "unit-1"})))
    assert kind["$.action.kind"] == missing["$.action"].replace("an object whose kind is ", "")


def test_unknown_fields_of_one_kind_of_object_list_its_fields_once():
    told = messages(refused("register", {**REGISTRATION, "scope": [
        {**RESOURCE, "mode": "write", "note": "first"}, {**RESOURCE, "mode": "write"}]}))
    assert told == {"$.scope[0].mode": "Unknown field. This object takes: resource_type, resource_key, access.",
                    "$.scope[0].note": "Unknown field.", "$.scope[1].mode": "Unknown field."}


def test_validator_rules_reach_the_caller_as_diagnostics():
    parent = refused("register", {**REGISTRATION, "parent_id": "parent"})
    assert response_lines(parent) == [("$", "invalid_value", "Parent identity and capability must be supplied together.")]
    blank = refused("apply", request({"kind": "cancel", "reason": "   "}))
    assert response_lines(blank) == [("$.action.reason", "invalid_value", "Text must not be blank.")]
    paused = refused("apply", request({"kind": "checkpoint", "checkpoint_id": "checkpoint-1", "external_quota": [
        {"resource_key": "github.com/owner:reviewer", "kind": "paused", "evidence": "limit response",
         "observed_at": 1.0}]}))
    assert response_lines(paused) == [("$.action.external_quota[0]", "invalid_value",
                                       "A paused allowance must publish its next free time and where the wait came from.")]


def test_malformed_and_unsupported_requests_say_what_is_wrong():
    duplicate = refused("read", '{"protocol":"agents-core/cooperation/1","repository_id":"repo","limit":1,"limit":2}')
    assert response_lines(duplicate) == [("$", "malformed_request", "Duplicate JSON object key.")]
    assert response_lines(refused("read", "{not json")) == [("$", "malformed_request", "Malformed JSON request.")]
    assert response_lines(refused("read", "[1]")) == [("$", "malformed_request", "Request must be a JSON object.")]
    for value in ({"repository_id": "repo"}, {**READ, "protocol": "agents-core/cooperation/2"}):
        unsupported = refused("read", value)
        assert unsupported["error"] == "unsupported_version"
        assert response_lines(unsupported) == [("$.protocol", "not_one_of", f"Must be {PROTOCOL}.")]
        assert unsupported["message"] == f"Unsupported cooperation protocol. $.protocol: Must be {PROTOCOL}."


SENTINEL = "DO-NOT-ECHO-7c1f"


@pytest.mark.parametrize("operation,value", [
    ("register", {**REGISTRATION, "checkout_path": 7, "root_task_id": f"{SENTINEL} root", "role": "  ",
                  "communication_mode": SENTINEL, "parent_id": SENTINEL, "parent_capability": SENTINEL * 400,
                  "scope": [{"resource_type": SENTINEL, "resource_key": "", "access": SENTINEL, "note": SENTINEL}]}),
    ("apply", {**request({"kind": SENTINEL, "reason": SENTINEL}), "capability": SENTINEL * 400}),
    ("apply", {**request({"kind": "release", "claims": [{"claim_id": f"{SENTINEL}/x", "revision": SENTINEL}],
                          "reason": SENTINEL * 400, "extra": {"nested": SENTINEL}}), "capability": [SENTINEL]}),
    ("apply", request({"kind": "checkpoint", "checkpoint_id": "c", "external_quota": [
        {"resource_key": SENTINEL, "kind": "paused", "evidence": SENTINEL, "observed_at": 1.0}],
        "checks": [{"name": SENTINEL, "status": SENTINEL}]})),
    ("send", {**READ, "participant_id": "p1", "capability": SENTINEL, "operation_id": "op",
              "recipient_id": f"../{SENTINEL}", "body": SENTINEL * 400, "kind": SENTINEL, "expires_at": SENTINEL}),
    ("read", {**READ, "quota_keys": [SENTINEL], "task_ids": [SENTINEL + "!"], "cursor": SENTINEL}),
    ("read", '{"protocol":"agents-core/cooperation/1","x":{"' + SENTINEL + '":1,"' + SENTINEL + '":2}}'),
    ("read", {**READ, "protocol": SENTINEL}),
])
def test_a_refusal_never_carries_a_value_of_the_request(operation, value):
    response = refused(operation, value)
    assert response["diagnostics"]
    assert SENTINEL not in json.dumps(response)


def test_a_request_no_parser_error_describes_is_still_a_shape_refusal():
    """A parser's other ValueError answers malformed_request, without that error's text."""
    response = shape.refusal("read", ValueError(f"private text {SENTINEL}"))
    assert ErrorResponse.model_validate(response).error == "invalid_request"
    assert response_lines(response) == [("$", "malformed_request", "The request could not be read.")]
    assert SENTINEL not in json.dumps(response)
    if 0 < sys.get_int_max_str_digits() < 5000:
        # json refuses to convert this number with a plain ValueError, which nothing wraps.
        huge = '{"protocol":"agents-core/cooperation/1","repository_id":"repo","limit":' + "9" * 5000 + "}"
        with pytest.raises(ValueError) as error:
            parse_read(huge)
        assert not isinstance(error.value, (ValidationError, InvalidRequest))
        assert response_lines(refused("read", huge)) == [
            ("$", "malformed_request", "The request could not be read.")]


def test_a_nullable_fixed_value_names_its_null():
    told = messages(refused("apply", request({"kind": "checkpoint", "checkpoint_id": "checkpoint-1", "external_quota": [
        {"resource_key": "github.com/owner:reviewer", "kind": "consumed", "evidence": "limit response",
         "observed_at": 1.0, "wait_source": "guessed"}]})))
    assert told == {"$.action.external_quota[0].wait_source": "Must be one of stated, rule, default or null."}


def test_the_label_of_a_plain_union_branch_is_not_a_path_segment():
    """No request model has such a union today; the helper serves any closed model."""
    either = create_model("Either", __config__=ConfigDict(extra="forbid", strict=True),
                          value=(int | list[int], ...), other=(dict[str, int] | int, 0))
    with pytest.raises(ValidationError) as error:
        either.model_validate({"value": ["x"], "other": {"key": "v"}})
    assert [item["loc"] for item in error.value.errors()] == [
        ("value", "int"), ("value", "list[int]", 0), ("other", "dict[str,int]", "key"), ("other", "int")]
    found, total = request_diagnostics.diagnostics(error.value, either, 10)
    assert total == 4 and [(item["path"], item["message"]) for item in found] == [
        ("$.value", "Must be an integer."), ("$.value[0]", "Must be an integer."),
        ("$.other.key", "Must be an integer."), ("$.other", "Must be an integer.")]
    # An object that states a rule of its own with oneOf is no union: its keys stay in the path.
    ruled = create_model(
        "Ruled", name=(str, ...), content=(str | None, None), source_path=(str | None, None),
        __config__=ConfigDict(extra="forbid", strict=True, json_schema_extra={
            "oneOf": [{"required": ["content"]}, {"required": ["source_path"]}]}))
    for model, value, prefix in ((ruled, {"name": 7, "zz": 1}, "$"),
                                 (create_model("Holder", __config__=ConfigDict(extra="forbid"), inner=(ruled, ...)),
                                  {"inner": {"name": 7, "zz": 1}}, "$.inner")):
        with pytest.raises(ValidationError) as error:
            model.model_validate(value)
        found, _ = request_diagnostics.diagnostics(error.value, model, 10)
        assert [(item["path"], item["message"]) for item in found] == [
            (f"{prefix}.name", "Must be a string."),
            (f"{prefix}.zz", "Unknown field. This object takes: name, content, source_path.")]


def test_an_unknown_field_name_is_shown_bounded_and_escaped():
    """The one caller-written text a diagnostic shows is the name of a field the model lacks."""
    hostile = 'ctl\x00\n"quote' * 400
    response = refused("read", {**READ, "secret-extra": 1, hostile: 2, "ключ": 3})
    paths = list(problems(response))
    assert paths[0] == '$["secret-extra"]'
    assert paths[2] == '$["\\u043a\\u043b\\u044e\\u0447"]'
    assert paths[1].startswith('$["ctl\\u0000\\n\\"quote') and paths[1].endswith('..."]')
    assert len(paths[1]) == len('$[""]') + request_diagnostics.KEY_MAX + len("...")
    assert all(path.isascii() and path.isprintable() for path in paths)
    assert len(json.dumps(response)) < 2000


def test_a_refusal_is_bounded_whatever_the_request_holds():
    wrong = {"resource_type": "path", "resource_key": "", "access": "rw", "x" * 3000: 1}
    response = refused("register", {**REGISTRATION, "scope": [wrong] * 10})
    assert len(response["diagnostics"]) == MAX_DIAGNOSTICS
    assert response["message"].startswith(
        f"Invalid cooperation request. 40 problems, the first {MAX_DIAGNOSTICS} in diagnostics; the first: ")
    for item in response["diagnostics"]:
        assert len(item["path"]) <= request_diagnostics.PATH_MAX
        assert len(item["message"]) <= request_diagnostics.MESSAGE_MAX
    # Too many diagnostics, an unlisted code, a value beside the three fields: all refused.
    error = {"protocol": PROTOCOL, "status": "error", "error": "invalid_request", "message": "Invalid"}
    entry = response["diagnostics"][0]
    assert ErrorResponse.model_validate(error).diagnostics == []
    for diagnostics in ([entry] * (MAX_DIAGNOSTICS + 1), [{**entry, "code": "other"}],
                        [{**entry, "value": "received"}], [{**entry, "path": "$" * 257}],
                        [{**entry, "message": ""}]):
        with pytest.raises(ValidationError):
            ErrorResponse.model_validate({**error, "diagnostics": diagnostics})


def test_a_path_and_a_message_are_cut_to_the_bounds_the_response_declares():
    """No request model reaches either bound today; one that did must still fit the closed response."""
    closed = ConfigDict(extra="forbid")
    wide = create_model("Wide", __config__=closed,
                        **{f"field_{index:02d}_{'x' * 20}": (int, 0) for index in range(20)})
    with pytest.raises(ValidationError) as error:
        wide.model_validate({"other": 1})
    [problem], total = request_diagnostics.diagnostics(error.value, wide, 5)
    assert total == 1 and problem["path"] == "$.other"
    assert problem["message"].startswith("Unknown field. This object takes: field_00_")
    assert len(problem["message"]) == request_diagnostics.MESSAGE_MAX
    key = "k" * 60
    deep = create_model("Level0", __config__=closed, **{key: (int, ...)})
    value: dict = {}
    for level in range(1, 6):
        deep = create_model(f"Level{level}", __config__=closed, **{key: (deep, ...)})
        value = {key: value}
    with pytest.raises(ValidationError) as error:
        deep.model_validate(value)
    [problem], _ = request_diagnostics.diagnostics(error.value, deep, 5)
    assert problem == {"path": ("$" + f".{key}" * 6)[:request_diagnostics.PATH_MAX], "code": "missing",
                       "message": "Required: an integer."}
    assert len(problem["path"]) == request_diagnostics.PATH_MAX


# What an error answer held before the diagnostics field existed.
ERROR_FIELDS_BEFORE_DIAGNOSTICS = {
    "protocol", "status", "error", "message", "revision", "generation", "minimum_cursor", "cycle",
    "cycle_truncated", "service_epoch", "claim_ids", "owner", "participant_id", "resource_key", "next_free_at"}


@pytest.mark.parametrize("response_type", [RegisterResponse, ReadResponse, ApplyResponse,
                                           SendResponse, ReceiveResponse, AckResponse])
def test_an_error_without_diagnostics_is_sent_as_it_was_before_the_field(response_type):
    """A client may still check answers against the closed schema it listed before #787.

    A key that schema does not name fails every answer that carries it, also a default (#628),
    so only a shape refusal may send the new one.
    """
    for error in ({"error": "stale_revision", "message": "Read again", "revision": 7},
                  {"error": "store_unavailable", "message": "No coordinator"},
                  {"error": "invalid_request", "message": "Snapshot time cannot be in the future", "diagnostics": []}):
        answer = response_type.model_validate({"protocol": PROTOCOL, "status": "error", **error})
        assert answer.root.diagnostics == []
        sent = answer.model_dump(mode="json", by_alias=True)
        assert set(sent) == ERROR_FIELDS_BEFORE_DIAGNOSTICS
        assert json.loads(answer.model_dump_json(by_alias=True)) == sent
    shaped = refused("register", {**REGISTRATION, "scope": []})
    sent = response_type.model_validate(shaped).model_dump(mode="json", by_alias=True)
    assert set(sent) == ERROR_FIELDS_BEFORE_DIAGNOSTICS | {"diagnostics"}
    assert sent["diagnostics"] == shaped["diagnostics"] and len(sent["diagnostics"]) == 1
    # The model still declares the field: the exported schema is what a caller validates against.
    assert "diagnostics" in json_schemas()["schemas"]["ErrorResponse"]["properties"]


def test_diagnostic_codes_and_request_models_cover_what_the_server_uses():
    assert set(get_args(models.DiagnosticCode)) == {
        *request_diagnostics.CODES, shape.MALFORMED_REQUEST, shape.UNKNOWN_ARGUMENT}
    parsers = {name.removeprefix("parse_") for name in dir(models) if name.startswith("parse_")}
    assert parsers == set(shape.REQUEST_MODELS)
    for operation, model in shape.REQUEST_MODELS.items():
        assert get_type_hints(getattr(models, "parse_" + operation))["return"] is model


def test_description_fragments_are_what_the_models_require():
    assert shape.RESOURCE_VALUES == (
        "resource_type (physical_file/physical_subtree/logical_intent/integration_target/shared_git/"
        "heavy_execution/external_quota), resource_key and access (snapshot_read/write/integrate)")
    assert shape.WORK_UNIT_ACTIONS == (
        "acquire{resources[{resource_type,resource_key,access}],work_unit_id,checkpoint{trigger}}, "
        "heartbeat{}, checkpoint{checkpoint_id}, release{claims[{claim_id,expected_revision}],reason}")
    fixtures = {action["kind"]: action for action in action_fixtures()}
    for model in (models.Acquire, models.Heartbeat, models.Checkpoint, models.Release):
        kind = get_args(model.model_fields["kind"].annotation)[0]
        shown = request_diagnostics.required_shape(model)
        assert f"{kind}{shown}" in shape.WORK_UNIT_ACTIONS.split(", ")
        # The top-level names, without the keys of their objects, are the model's required fields.
        named = [name for name in re.sub(r"\[?\{[^{}]*\}\]?", "", shown[1:-1]).split(",") if name]
        required = [name for name, field in model.model_fields.items()
                    if field.is_required() and name != "kind"]
        assert named == required, kind
        for field in required:
            without = {key: value for key, value in fixtures[kind].items() if key != field}
            assert problems(refused("apply", request(without))) == {f"$.action.{field}": "missing"}

"""Persistent, provider-neutral message delivery and its authorization boundary."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import sqlite3
import uuid

import pytest

from src.cooperation import mailbox
from src.cooperation.models import PROTOCOL, SendResponse, ReceiveResponse, AckResponse
from src.cooperation.models import parse_send, parse_receive, parse_ack
from src.cooperation.service import HEARTBEAT_DEADLINE_SECONDS, RECONNECT_WINDOW_SECONDS
from tests.test_cooperation_service import UNKNOWN_REVIEWER, WINDOW, Harness, _allowance, _pause
from tests.test_cooperation_service import LEASE_TTL_SECONDS, PROCESS, _pending_handoff, _renewed_until, _restart, _through

# Words that would steer a sender to pick a recipient by registration order (#633, PR 934).
RECENCY = ("newest", "newly registered", "latest", "most recent", "registered last", "last registered")


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.service.close()


def auth(actor, **extra):
    return {"protocol": PROTOCOL, "repository_id": actor["repository_id"],
            "participant_id": actor["participant_id"], "capability": actor["capability"], **extra}


def send_request(sender, recipient, **extra):
    return parse_send(auth(sender, operation_id=str(uuid.uuid4()), recipient_id=recipient["participant_id"],
                           body="Please inspect artifact A before integration.", **extra))


def send(h, sender, recipient, **extra):
    request = send_request(sender, recipient, **extra)
    result = h.service.send(request, sender["identity"])
    SendResponse.model_validate(result)
    return result


def receive(h, actor, **extra):
    result = h.service.receive(parse_receive(auth(actor, **extra)), actor["identity"])
    ReceiveResponse.model_validate(result)
    return result


def ack_request(actor, *messages, **extra):
    return parse_ack(auth(actor, operation_id=str(uuid.uuid4()), message_ids=[m["message_id"] for m in messages], **extra))


def ack(h, actor, *messages, **extra):
    result = h.service.ack(ack_request(actor, *messages, **extra), actor["identity"])
    AckResponse.model_validate(result)
    return result


def test_request_reply_ack_without_public_journal_or_permission_side_effect(h):
    a, b = h.register("provider-a"), h.register("provider-b")
    assert a["communication_mode"] == "mcp"
    before = h.read()
    request = send(h, a, b, kind="request", correlation_id="review-1")["message"]
    first = receive(h, b)
    assert first == receive(h, b)  # Reading does not consume mail.
    assert first["messages"] == [request]
    reply = send(h, b, a, kind="response", reply_to=request["message_id"], correlation_id="review-1")["message"]
    assert receive(h, a)["messages"] == [reply]
    assert ack(h, b, request)["status"] == "ok"
    assert receive(h, b)["messages"] == []
    assert receive(h, b, include_acknowledged=True)["messages"][0]["acknowledged_by"] == b["participant_id"]
    after = h.read()
    assert before == after
    assert request["body"] not in json.dumps(after)
    with h.service.store.transaction(write=False) as db:
        stored = json.dumps([tuple(row) for row in db.execute("SELECT * FROM messages")])
        stored += json.dumps([tuple(row) for row in db.execute("SELECT * FROM message_receipts")])
        assert a["capability"] not in stored and b["capability"] not in stored


def test_send_ack_receipts_survive_restart_without_claim_recovery(h):
    a, b = h.register("a"), h.register("b")
    assert h.acquire(a)["status"] == "ok"
    request = send_request(a, b)
    sent = h.service.send(request, h.identity)
    acknowledged = ack_request(b, sent["message"])
    receipt = h.service.ack(acknowledged, h.identity)
    h.service.close()
    h.service.start()
    # Neither party calls before its liveness window closes, so this read
    # suspects both, and mail ends no suspicion.
    h.now += WINDOW + 1
    h.read()
    assert h.service.send(request, h.identity) == sent
    assert h.service.ack(acknowledged, h.identity) == receipt
    assert receive(h, b)["messages"] == []
    assert len(receive(h, b, include_acknowledged=True)["messages"]) == 1
    assert send(h, b, a, kind="response", reply_to=sent["message"]["message_id"])["status"] == "ok"
    snapshot = h.read()
    assert all(p["status"] == "suspect" and p["generation"] == 1 for p in snapshot["participants"])
    assert snapshot["claims"][0]["quarantined"]
    assert h.acquire(b)["error"] == "stale_generation"


def test_operation_collision_and_concurrent_retry_are_atomic(h):
    a, b = h.register("a"), h.register("b")
    request = send_request(a, b)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: h.service.send(request, h.identity), range(6)))
    assert all(result == results[0] for result in results)
    assert len(receive(h, b)["messages"]) == 1
    changed = parse_send({**request.model_dump(), "body": "different"})
    assert h.service.send(changed, h.identity)["error"] == "idempotency_conflict"
    other_operation = parse_ack(auth(a, operation_id=request.operation_id, message_ids=[results[0]["message"]["message_id"]]))
    assert h.service.ack(other_operation, h.identity)["error"] == "idempotency_conflict"


def test_inbox_and_ack_require_recipient_auth_and_atomic_batch(h):
    a, b, c = [h.register(name) for name in ("a", "b", "c")]
    for_b = send(h, a, b)["message"]
    for_c = send(h, a, c)["message"]
    assert receive(h, a)["messages"] == []
    assert receive(h, b, capability=a["capability"])["error"] == "unauthorized_actor"
    assert receive(h, a, subject_id=b["participant_id"])["error"] == "unauthorized_actor"
    assert ack(h, a, for_b)["error"] == "scope_denied"
    assert ack(h, b, for_b, for_c)["error"] == "scope_denied"
    assert receive(h, b)["messages"] == [for_b]  # Valid first item was rolled back.
    assert send(h, c, a, reply_to=for_b["message_id"])["error"] == "scope_denied"
    assert send(h, b, c, reply_to=for_b["message_id"])["error"] == "scope_denied"


def test_foreign_repository_cannot_read_send_or_ack(h):
    a, b = h.register("a"), h.register("b")
    sent = send(h, a, b)["message"]
    foreign = replace(h.identity, repository_id="different_repository")
    assert h.service.send(send_request(a, b), foreign)["error"] == "workspace_invalid"
    assert h.service.receive(parse_receive(auth(b)), foreign)["error"] == "workspace_invalid"
    assert h.service.ack(ack_request(b, sent), foreign)["error"] == "workspace_invalid"
    external = h.register("other", identity=foreign)
    assert send(h, a, external)["error"] == "unauthorized_actor"
    assert receive(h, external)["messages"] == []


def test_unknown_recipient_refusal_names_the_roster_and_discloses_nothing(h):
    a, b = h.register("a"), h.register("b")
    elsewhere = h.register("other", identity=replace(h.identity, repository_id="different_repository"))
    unknown = {**b, "participant_id": "participant_never_registered"}
    refusals = [send(h, a, unknown), send(h, a, elsewhere)]
    for refusal in refusals:
        assert refusal["error"] == "unauthorized_actor"
        for phrase in ("cooperation_read", "recipient_id", "active or suspect but not cancelled",
                       "nothing was stored and the operation_id may be reused", "next_snapshot_offset",
                       "task_ids", "another installation", "refreshes your liveness",
                       "task_id, status and registration order only locate candidates",
                       "confirm the one you mean as cooperation_send describes"):
            assert phrase in refusal["message"], phrase
        for recency in RECENCY:
            assert recency not in refusal["message"], recency
    # A participant of another repository and an identifier nobody holds read alike.
    assert refusals[0]["message"] == refusals[1]["message"] == mailbox.UNKNOWN_RECIPIENT
    assert receive(h, b)["messages"] == [] and receive(h, elsewhere)["messages"] == []
    # The roster the refusal points to lists the candidate this test registered,
    # and a peer that only listens turns suspect there yet still receives mail.
    h.now += 121
    roster = {p["task_id"]: p for p in h.read()["participants"]}
    assert roster["b"]["status"] == "suspect"
    listed = {**b, "participant_id": roster["b"]["participant_id"]}
    assert send(h, a, listed)["status"] == "ok"
    assert len(receive(h, b)["messages"]) == 1


def test_a_refused_send_is_retried_under_its_operation_id_with_a_roster_recipient(h):
    a, b = h.register("a"), h.register("b")
    peers = [h.register(f"peer-{n}") for n in range(3)]
    operation_id = str(uuid.uuid4())

    def attempt(recipient_id):
        request = parse_send(auth(a, operation_id=operation_id, recipient_id=recipient_id,
                                  body="Please inspect artifact A before integration."))
        return h.service.send(request, a["identity"])

    assert attempt("participant_never_registered")["message"] == mailbox.UNKNOWN_RECIPIENT
    # One page of the roster does not settle absence: the refusal names the way to the
    # whole answer, following the snapshot offset, and task_ids, which only narrows it.
    first = h.read(limit=2)
    assert first["next_snapshot_offset"] is not None
    pages, offset = [first], first["next_snapshot_offset"]
    while offset is not None:
        pages.append(h.read(limit=2, offset=offset, snapshot_time=first["snapshot_time"]))
        offset = pages[-1]["next_snapshot_offset"]
    listed = {p["task_id"]: p["participant_id"] for page in pages for p in page["participants"]}
    assert set(listed) == {"a", "b"} | {peer["task"] for peer in peers}
    narrowed = h.read(task_ids=["peer-2"])["participants"]
    assert [p["participant_id"] for p in narrowed] == [listed["peer-2"]]
    # The refusal stored nothing, so the same operation_id carries the corrected recipient.
    sent = attempt(listed["peer-2"])
    assert sent["status"] == "ok" and attempt(listed["peer-2"]) == sent
    assert len(receive(h, peers[2])["messages"]) == 1


def test_a_task_ids_read_still_pages_through_the_attempts_of_one_task(h):
    """#934 review: task_ids narrows the roster but does not replace next_snapshot_offset."""
    h.register("other")
    attempts = [h.register("peer", attempt_id=str(n)) for n in range(1, 4)]
    first = h.read(task_ids=["peer"], limit=2)
    assert len(first["participants"]) == 2 and first["next_snapshot_offset"] is not None
    rest = h.read(task_ids=["peer"], limit=2, offset=first["next_snapshot_offset"],
                  snapshot_time=first["snapshot_time"])
    listed = [p["participant_id"] for page in (first, rest) for p in page["participants"]]
    assert sorted(listed) == sorted(a["participant_id"] for a in attempts)


def test_parent_relay_requires_direct_child_and_explicit_mode(h):
    parent, peer, other = [h.register(name) for name in ("parent", "peer", "other")]
    child = h.register("child", parent=parent, communication_mode="parent_relay")
    independent = h.register("independent", parent=parent)
    sent = send(h, peer, child)["message"]
    assert receive(h, parent, subject_id=child["participant_id"])["messages"] == [sent]
    assert receive(h, other, subject_id=child["participant_id"])["error"] == "unauthorized_actor"
    assert receive(h, parent, subject_id=independent["participant_id"])["error"] == "unauthorized_actor"
    response = send(h, parent, peer, subject_id=child["participant_id"], reply_to=sent["message_id"])["message"]
    assert response["sender_id"] == child["participant_id"] and response["actor_id"] == parent["participant_id"]
    assert ack(h, parent, sent, subject_id=child["participant_id"])["status"] == "ok"
    record = receive(h, child, include_acknowledged=True)["messages"][0]
    assert record["acknowledged_by"] == parent["participant_id"]
    assert h.apply(parent, {"kind": "cancel", "reason": "done"})["status"] == "ok"
    assert receive(h, parent, subject_id=child["participant_id"])["error"] == "unauthorized_actor"


def test_pagination_retries_only_pending_messages_without_skipping(h):
    a, b, c = [h.register(name) for name in ("a", "b", "c")]
    first = send(h, a, b)["message"]
    send(h, a, c)
    second = send(h, a, b)["message"]
    third = send(h, a, b)["message"]
    page = receive(h, b, limit=1)
    assert page["messages"] == [first] and page["has_more"]
    assert ack(h, b, second)["status"] == "ok"
    next_page = receive(h, b, limit=1, after_cursor=page["next_cursor"])
    assert next_page["messages"] == [third] and not next_page["has_more"]
    assert receive(h, b, after_cursor=next_page["next_cursor"])["next_cursor"] == third["cursor"]
    assert [m["message_id"] for m in receive(h, b)["messages"]] == [first["message_id"], third["message_id"]]
    assert len(receive(h, b, include_acknowledged=True)["messages"]) == 3


def test_pending_backpressure_is_atomic_and_ack_reopens_capacity(h, monkeypatch):
    monkeypatch.setattr(mailbox, "MAX_PENDING_MESSAGES", 2)
    a, b = h.register("a"), h.register("b")
    first = send(h, a, b)["message"]
    send(h, a, b)
    rejected = send_request(a, b)
    assert h.service.send(rejected, h.identity)["error"] == "mailbox_full"
    assert ack(h, b, first)["status"] == "ok"
    assert h.service.send(rejected, h.identity)["status"] == "ok"
    assert len(receive(h, b)["messages"]) == 2


def test_cancelled_identity_cannot_send_but_can_read_ack_and_retry(h):
    a, b = h.register("a"), h.register("b")
    request = send_request(a, b)
    original = h.service.send(request, h.identity)
    answer = send(h, b, a)["message"]
    assert h.apply(a, {"kind": "cancel", "reason": "done"})["status"] == "ok"
    assert h.service.send(request, h.identity) == original
    assert send(h, a, b)["error"] == "unauthorized_actor"
    assert send(h, b, a)["error"] == "scope_denied"
    assert receive(h, a)["messages"] == [answer]
    assert ack(h, a, answer)["status"] == "ok"
    with h.service.store.transaction() as db:
        db.execute("UPDATE participants SET verifier='' WHERE id=?", (a["participant_id"],))
    assert receive(h, a)["error"] == "unauthorized_actor"
    assert h.service.send(request, h.identity)["error"] == "unauthorized_actor"


def test_mail_protects_used_registrations_and_is_not_retention_collected(h):
    a, b, unused = [h.register(name) for name in ("a", "b", "unused")]
    request = send_request(a, b)
    sent = h.service.send(request, h.identity)
    h.now += 31 * 86400
    h.service.collect_terminal()
    assert receive(h, b)["messages"] == [sent["message"]]
    assert h.service.send(request, h.identity) == sent
    assert receive(h, unused)["error"] == "unauthorized_actor"
    assert ack(h, b, sent["message"])["status"] == "ok"
    h.now += 31 * 86400
    h.service.collect_terminal()
    assert len(receive(h, b, include_acknowledged=True)["messages"]) == 1


def test_model_authored_mail_keeps_a_corresponding_participant_live(h):
    a, b = h.register("a"), h.register("b")
    assert h.acquire(a)["status"] == "ok"
    before = h.read()
    # Past the claim's own window too, so only the mail can be what keeps a live.
    h.now += WINDOW + 1
    sent = send(h, a, b)["message"]
    assert ack(h, b, sent)["status"] == "ok"
    snapshot = h.read()
    states = {p["task_id"]: p for p in snapshot["participants"]}
    # Correspondence is an act of each participant's own model, so the service
    # keeps the honest timestamp it already has instead of declaring them stale.
    assert states["a"]["last_seen"] == h.now and states["b"]["last_seen"] == h.now
    assert all(p["status"] == "active" for p in snapshot["participants"])
    assert not snapshot["claims"][0]["quarantined"]
    # Liveness is not an ownership decision: no peer has to retry a revision.
    assert snapshot["revision"] == before["revision"]


def test_mail_never_clears_an_established_suspicion_or_quarantine(h):
    a, b = h.register("a"), h.register("b")
    assert h.acquire(a)["status"] == "ok"
    h.now += WINDOW + 1
    assert h.read()["claims"][0]["quarantined"]
    sent = send(h, a, b)["message"]
    assert ack(h, b, sent)["status"] == "ok"
    snapshot = h.read()
    states = {p["task_id"]: p for p in snapshot["participants"]}
    assert states["a"]["last_seen"] == h.now and states["b"]["last_seen"] == h.now
    assert all(p["status"] == "suspect" for p in snapshot["participants"])
    assert snapshot["claims"][0]["quarantined"]


def test_successful_empty_poll_protects_listener_without_renewing_heartbeat(h):
    listener, unused = h.register("listener"), h.register("unused")
    assert receive(h, listener)["messages"] == []
    assert receive(h, unused, capability="wrong")["error"] == "unauthorized_actor"
    h.now += 31 * 86400
    assert receive(h, listener)["messages"] == []
    h.service.collect_terminal()
    assert receive(h, listener)["messages"] == []
    assert receive(h, unused)["error"] == "unauthorized_actor"
    states = {p["task_id"]: p for p in h.read()["participants"]}
    assert states["listener"]["status"] == "suspect"
    assert states["listener"]["last_seen"] == 1000.0
    assert states["listener"]["generation"] == 1


def test_parent_relay_refreshes_the_relaying_parent_and_its_child(h):
    parent, peer = h.register("parent"), h.register("peer")
    child = h.register("child", parent=parent, communication_mode="parent_relay")
    h.now += 121
    relayed = send(h, parent, peer, subject_id=child["participant_id"])["message"]
    assert relayed["sender_id"] == child["participant_id"] and relayed["actor_id"] == parent["participant_id"]
    states = {p["task_id"]: p for p in h.read()["participants"]}
    # The parent's model authored the send, so the participant that can hold
    # claims must not be suspected; the child is refreshed with it because the
    # parent is its only channel in this mode.
    assert states["parent"]["last_seen"] == h.now and states["parent"]["status"] == "active"
    assert states["child"]["last_seen"] == h.now and states["child"]["status"] == "active"
    # The recipient did nothing and is treated accordingly.
    assert states["peer"]["last_seen"] < h.now and states["peer"]["status"] == "suspect"


def test_replayed_send_refreshes_liveness_and_returns_the_stored_receipt(h):
    a, b = h.register("a"), h.register("b")
    request = send_request(a, b)
    first = h.service.send(request, a["identity"])
    assert first["status"] == "ok"
    h.now += 121
    assert h.service.send(request, a["identity"]) == first
    states = {p["task_id"]: p for p in h.read()["participants"]}
    # A retry keeps its sender live as the original did, while the response stays
    # the byte-identical receipt of that send. It is no new act, so the time of
    # the last one stays as it is.
    assert states["a"]["last_seen"] == h.now - 121 and states["a"]["status"] == "active"
    assert states["b"]["status"] == "suspect"
    h.now += HEARTBEAT_DEADLINE_SECONDS
    assert {p["task_id"]: p for p in h.read()["participants"]}["a"]["status"] == "active"
    h.now += 1
    assert {p["task_id"]: p for p in h.read()["participants"]}["a"]["status"] == "suspect"


def test_a_refused_mail_action_refreshes_no_liveness(h):
    a, gone = h.register("a"), h.register("gone")
    assert h.apply(gone, {"kind": "cancel", "reason": "done"})["status"] == "ok"
    h.now += 121
    refusal = send(h, a, gone)
    assert refusal["error"] == "scope_denied"
    # Any session can register a new attempt under the cancelled task_id, so the refusal
    # names no attempt to use and points at confirming the recipient instead.
    assert refusal["message"] == mailbox.CANCELLED_RECIPIENT
    # Cancelling ends one participant, not its task.
    assert refusal["message"].startswith("Recipient participant is cancelled")
    assert "Recipient task" not in refusal["message"]
    assert "older or newer, is a different participant: confirm its participant_id" in refusal["message"]
    for recency in RECENCY:
        assert recency not in refusal["message"], recency
    states = {p["task_id"]: p for p in h.read()["participants"]}
    # The refresh runs inside the transaction that the refusal rolls back.
    assert states["a"]["last_seen"] < h.now and states["a"]["status"] == "suspect"


@pytest.mark.parametrize(("call", "refreshes"), [("heartbeat", True), ("send", True), ("replayed_send", True),
                                               ("replayed_ack", True), ("replayed_request_update", True),
                                               ("replayed_heartbeat", False), ("receive", False),
                                               ("request_status", False)])
def test_only_a_refreshing_call_keeps_an_allowance_holder_past_its_window(h, call, refreshes):
    """What the registration guidance tells an allowance holder (#539).

    Past its checkpoint_due a holder stays live only while its last refreshing
    call is under 120 seconds old, so the call has to land before that time.
    A heartbeat or an accepted send is such a call, and so is a retried send,
    acknowledgement or request update, which refreshes as the original did; an
    inbox poll, a request-status read or a heartbeat retried under its
    operation_id, which is answered from the stored receipt, is not.
    """
    from src.cooperation.models import parse_request_status, parse_request_update

    allowance = _allowance(UNKNOWN_REVIEWER)
    holder = h.register("holder", scope=[allowance])
    due = h.acquire(holder, allowance)["claims"][0]["checkpoint_due"]
    if call == "request_status":
        request = send(h, holder, h.register("peer"), kind="request")["message"]
    if call.startswith("replayed_"):
        # The original lands 130 seconds before checkpoint_due, so on its own
        # it keeps the holder live no longer than checkpoint_due itself.
        h.now = due - 130
        if call == "replayed_heartbeat":
            original = h.request(holder, {"kind": "heartbeat"})
            retry = h.service.apply
        elif call == "replayed_ack":
            original = ack_request(holder, send(h, h.register("peer"), holder)["message"])
            retry = h.service.ack
        elif call == "replayed_request_update":
            asked = send(h, h.register("peer"), holder, kind="request")["message"]
            original = parse_request_update(auth(holder, operation_id=str(uuid.uuid4()), message_id=asked["message_id"],
                                                 expected_revision=1, state="accepted"))
            retry = h.service.request_update
        else:
            original = send_request(holder, h.register("peer"))
            retry = h.service.send
        first = retry(original, holder["identity"])
        assert first["status"] == "ok"
    h.now = due - 60
    if call.startswith("replayed_"):
        assert retry(original, holder["identity"]) == first
        seen = {p["task_id"]: p for p in h.read()["participants"]}["holder"]["last_seen"]
        assert seen == due - 130  # the time of the last new act, whether the retry keeps the holder live or not
    elif call == "heartbeat":
        assert h.apply(holder, {"kind": "heartbeat"})["status"] == "ok"
    elif call == "send":
        assert send(h, holder, h.register("peer"))["status"] == "ok"
    elif call == "receive":
        assert receive(h, holder)["messages"] == []
    else:
        read = parse_request_status(auth(holder, message_id=request["message_id"]))
        assert h.service.request_status(read, holder["identity"])["request"]["state"] == "pending"
    h.now = due + 1
    other = h.register("other", scope=[allowance])
    if refreshes:
        assert h.acquire(other, allowance).get("error") == "claim_conflict"
        h.now = due + 61
    assert h.acquire(other, allowance)["status"] == "ok"


def test_a_late_ok_on_a_retried_heartbeat_does_not_keep_the_allowance(h):
    """Why the guidance says a late ok on a retried heartbeat proves nothing.

    The retry is answered from the stored receipt even after its holder has
    lapsed, so it says ok while another session already holds the allowance;
    only a snapshot shows the holder suspected.
    """
    allowance = _allowance(UNKNOWN_REVIEWER)
    holder = h.register("holder", scope=[allowance])
    due = h.acquire(holder, allowance)["claims"][0]["checkpoint_due"]
    h.now = due - 60
    original = h.request(holder, {"kind": "heartbeat"})
    first = h.service.apply(original, holder["identity"])
    assert first["status"] == "ok"
    # The response is lost, and the retry returns only after the 120 seconds
    # counted from the original have run out.
    h.now = due + 61
    other = h.register("other", scope=[allowance])
    assert h.acquire(other, allowance)["status"] == "ok"
    assert h.service.apply(original, holder["identity"]) == first
    state = {p["task_id"]: p for p in h.read()["participants"]}["holder"]
    assert (state["status"], state["reason"]) == ("suspect", "heartbeat_overdue")


def test_largest_supported_inbox_cursor_has_empty_page(h):
    listener = h.register("listener")
    response = receive(h, listener, after_cursor=2**63 - 1)
    assert response["messages"] == []
    assert response["next_cursor"] == 2**63 - 1
    assert not response["has_more"]


def test_failed_poll_projection_does_not_record_authenticated_activity(h, monkeypatch):
    listener = h.register("listener")
    def invalid(_):
        raise ValueError("bad projection")
    monkeypatch.setattr(ReceiveResponse, "model_validate", invalid)
    response = h.service.receive(parse_receive(auth(listener)), h.identity)
    assert response["error"] == "store_unavailable"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM participant_activity").fetchone()[0] == 0


def test_projection_failure_rolls_back_message_and_operation_receipt(h, monkeypatch):
    a, b = h.register("a"), h.register("b")
    def invalid(_):
        raise ValueError("bad projection")
    monkeypatch.setattr(SendResponse, "model_validate", invalid)
    result = h.service.send(send_request(a, b), h.identity)
    assert result["error"] == "store_unavailable"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM message_receipts").fetchone()[0] == 0


def test_a_send_inside_the_reconnection_window_confirms_its_sender_and_a_poll_confirms_nobody(h):
    """A coordinator start suspects nobody; the first refreshing call confirms its participant (#901)."""
    def state(actor):
        participant = [p for p in h.read()["participants"] if p["participant_id"] == actor["participant_id"]][0]
        return participant["status"], participant.get("reason"), participant["service_epoch"]

    a, b = h.register("a"), h.register("b")
    h.service.close()
    h.now += 3600
    h.service.start()
    epoch, deadline = h.service.epoch, h.now + RECONNECT_WINDOW_SECONDS
    h.now = deadline
    assert send(h, a, b)["status"] == "ok"
    assert len(receive(h, b)["messages"]) == 1
    assert state(a) == ("active", None, epoch)
    assert state(b) == ("active", None, epoch - 1)
    # The poll was no call of the recipient's own, so it missed the window.
    h.now = deadline + 1
    assert state(a) == ("active", None, epoch)
    assert state(b) == ("suspect", "coordinator_restart", epoch - 1)
    # Mail still ends no suspicion and confirms no suspect in the new epoch.
    assert send(h, b, a)["status"] == "ok"
    assert state(b) == ("suspect", "coordinator_restart", epoch - 1)
    # The sender's own silence after it reconnected is an ordinary lapse.
    h.now = deadline + HEARTBEAT_DEADLINE_SECONDS + 1
    assert state(a) == ("suspect", "heartbeat_overdue", epoch)


def test_a_late_send_that_no_reconciliation_preceded_still_confirms_its_sender(h):
    """The missed reconnection is recorded by a reconciliation, not by the clock, as a missed heartbeat is."""
    a, b = h.register("a"), h.register("b")
    h.service.close()
    h.service.start()
    h.now += RECONNECT_WINDOW_SECONDS + 1
    # Mail reconciles nothing, so this send finds its sender still active.
    assert send(h, a, b)["status"] == "ok"
    states = {p["participant_id"]: (p["status"], p.get("reason"), p["service_epoch"]) for p in h.read()["participants"]}
    assert states == {a["participant_id"]: ("active", None, h.service.epoch),
                      b["participant_id"]: ("suspect", "coordinator_restart", h.service.epoch - 1)}


def test_a_refused_late_call_records_nothing_so_a_later_send_still_confirms_its_sender(h):
    """A refusal rolls its own reconciliation back, as past the heartbeat deadline (runtime.md, #901)."""
    a, b = h.register("a"), h.register("b")
    h.service.close()
    h.service.start()
    # Prepared inside the window: a snapshot read past it would record the suspicion itself.
    heartbeat = h.request(a, {"kind": "heartbeat"})
    h.now += RECONNECT_WINDOW_SECONDS + 1
    refused = h.service.apply(heartbeat, h.identity)
    assert (refused["error"], refused["participant_id"]) == ("stale_generation", a["participant_id"]), refused
    assert "(coordinator_restart)" in refused["message"]
    assert send(h, a, b)["status"] == "ok"
    states = {p["participant_id"]: (p["status"], p.get("reason"), p["service_epoch"]) for p in h.read()["participants"]}
    assert states == {a["participant_id"]: ("active", None, h.service.epoch),
                      b["participant_id"]: ("suspect", "coordinator_restart", h.service.epoch - 1)}



@pytest.mark.parametrize("operation", ["send", "ack", "request_update"])
def test_a_mailbox_retry_after_a_restart_confirms_nobody_so_a_handoff_still_waits(h, operation):
    """A retry answered from its stored receipt keeps its sender live as the original did, but it is no new act (#901)."""
    from src.cooperation.models import parse_request_update

    old, new, handoff = _pending_handoff(h)
    if operation == "send":
        request, call = send_request(new, old), h.service.send
    elif operation == "ack":
        request, call = ack_request(new, send(h, old, new)["message"]), h.service.ack
    else:
        asked = send(h, old, new, kind="request")["message"]
        request = parse_request_update(auth(new, operation_id=str(uuid.uuid4()), message_id=asked["message_id"],
                                            expected_revision=1, state="accepted"))
        call = h.service.request_update
    original = call(request, h.identity)
    assert original["status"] == "ok", original
    called = h.now
    _restart(h, down=7200)
    assert call(request, h.identity) == original
    participant = [p for p in h.read()["participants"] if p["participant_id"] == new["participant_id"]][0]
    assert (participant["status"], participant["service_epoch"], participant["last_seen"]) == ("active", h.service.epoch - 1, called)
    refused = h.apply(old, handoff)
    assert (refused["error"], refused["participant_id"]) == ("stale_generation", new["participant_id"]), refused
    # A new act of the new owner's own confirms it, and the same handoff goes through.
    assert send(h, new, old)["status"] == "ok"
    assert h.apply(old, handoff)["status"] == "ok"


@pytest.mark.parametrize("retried_at", [-10, 10, 110], ids=["before the bound", "past it", "past the window as well"])
def test_a_mailbox_retry_does_not_move_the_hour_that_a_renewal_counts_from(h, retried_at):
    """The reviews of #1191: the retry moved that hour, so a handoff went to an owner that had made no new call since
    before the start, and its session process went on vouching for it."""
    with _through(h, PROCESS):
        old, new, handoff = _pending_handoff(h)
    request, start = send_request(new, old), h.now
    original = h.service.send(request, h.identity)
    assert original["status"] == "ok", original
    _renewed_until(h, start + LEASE_TTL_SECONDS - 30)
    h.now += 5
    deadline = _restart(h, down=5)
    assert h.service.renew_lease(PROCESS)["renewed"] == 2
    h.now = start + LEASE_TTL_SECONDS + min(retried_at, 50)
    assert h.apply(old, {"kind": "heartbeat"})["status"] == "ok"
    h.now = start + LEASE_TTL_SECONDS + retried_at
    assert (h.now > deadline) is (retried_at == 110)  # nobody has read the journal since, so the lapse is not recorded
    assert h.service.send(request, h.identity) == original
    h.now = max(h.now, start + LEASE_TTL_SECONDS)
    assert h.service.renew_lease(PROCESS)["renewed"] == 1  # the old owner's, which has called since
    participant = [p for p in h.read()["participants"] if p["participant_id"] == new["participant_id"]][0]
    assert (participant["status"], participant["last_seen"]) == ("active", start)
    refused = h.apply(old, handoff)
    assert (refused["error"], refused["participant_id"]) == ("stale_generation", new["participant_id"]), refused
    assert [claim["participant_id"] for claim in h.read()["claims"]] == [old["participant_id"]]
    assert h.apply(new, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(old, handoff)["status"] == "ok"


def test_a_new_owner_that_only_reads_and_polls_after_a_restart_stays_refused(h):
    """Only an accepted call that refreshes liveness clears the refusal, and its message says so (#901)."""
    from src.cooperation.models import parse_request_status, parse_wait

    old, new, handoff = _pending_handoff(h)
    asked = send(h, old, new, kind="request")["message"]
    _restart(h, down=600)
    for waits in (lambda: h.read(participant_ids=[new["participant_id"]]),
                  lambda: receive(h, new),
                  lambda: h.service.request_status(parse_request_status(auth(new, message_id=asked["message_id"])), h.identity),
                  lambda: mailbox.Mailbox(h.service).notifications(parse_wait(auth(new, timeout_seconds=0)), h.identity)[0]):
        assert waits()["status"] == "ok"
        refused = h.apply(old, handoff)
        assert (refused["error"], refused["participant_id"]) == ("stale_generation", new["participant_id"]), refused
    # It reached the coordinator through no session process, so the message names no renewal as a remedy.
    for said in ("Only a new accepted call that refreshes its liveness confirms it: no renewal of its lease does",
                 "A read, an inbox poll, a request-status read, a wait and a retry answered from its stored receipt do not count",
                 "its recover would void its acceptance"):
        assert said in refused["message"], refused["message"]
    assert h.apply(new, {"kind": "heartbeat"})["status"] == "ok"
    assert h.apply(old, handoff)["status"] == "ok"


def test_v2_migration_preserves_participants_claims_receipts_and_adds_mail(h):
    a, b = h.register("a"), h.register("b")
    acquired = h.acquire(a)
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("DROP TABLE mailbox_notifications")
        db.execute("DROP TABLE mailbox_requests")
        db.execute("DROP TABLE message_receipts")
        db.execute("DROP TABLE messages")
        db.execute("PRAGMA user_version=2")
    h.service.start()
    assert send(h, a, b)["status"] == "ok"
    snapshot = h.read()
    assert snapshot["claims"][0]["claim_id"] == acquired["claims"][0]["claim_id"]
    # The migrating start suspects nobody, like any other start.
    assert not snapshot["claims"][0]["quarantined"]
    with h.service.store.transaction(write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert db.execute("SELECT COUNT(*) FROM participants").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1


def test_disabled_admission_preserves_read_ack_and_receipts(h):
    a, b = h.register("a"), h.register("b")
    request = send_request(a, b)
    sent = h.service.send(request, h.identity)
    h.service.enabled = False
    assert h.service.send(request, h.identity) == sent
    assert send(h, a, b)["error"] == "store_unavailable"
    assert receive(h, b)["messages"] == [sent["message"]]
    assert ack(h, b, sent["message"])["status"] == "ok"


def test_v3_upgrade_preserves_legacy_send_receipt_and_backfills_request(h):
    from src.cooperation.models import parse_request_status

    a, b = h.register("a"), h.register("b")
    request = send_request(a, b, kind="request")
    sent = h.service.send(request, h.identity)
    with h.service.store.transaction(write=False) as db:
        receipt = tuple(db.execute("SELECT * FROM message_receipts").fetchone())
    h.service.close()
    with sqlite3.connect(h.service.store.path) as db:
        db.execute("DROP TABLE mailbox_notifications")
        db.execute("DROP TABLE mailbox_requests")
        db.execute("PRAGMA user_version=3")
    h.service.start()
    assert h.service.send(request, h.identity) == sent
    tracked = h.service.request_status(parse_request_status(auth(a, message_id=sent["message"]["message_id"])), h.identity)
    assert tracked["request"]["state"] == "pending"
    assert tracked["request"]["revision"] == 1
    with h.service.store.transaction(write=False) as db:
        assert tuple(db.execute("SELECT * FROM message_receipts").fetchone()) == receipt
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM mailbox_notifications").fetchone()[0] == 0


def test_a_mail_call_between_pages_of_an_allowance_read_neither_skips_nor_repeats(h):
    """#697, round 3 of #924: a send revives a suspected holder at an unchanged revision.

    Before, the read ordered holders of a live claim first, so a holder whose
    quarantined claim had lapsed came after the live one; its send between two
    pages made the claim exclude again and moved it ahead, and the second page,
    read with the first page's snapshot_time at the same revision, repeated the
    live holder and skipped the one with the pause. Now the claims come whole on
    every page with ``live``, and the participants are ordered without liveness.
    """
    rabbit = _allowance("coderabbitai[bot]")
    lapsed = h.register("lapsed", scope=[rabbit])
    short = {"trigger": "unit done", "max_interval_seconds": 60}
    assert h.acquire(lapsed, rabbit, checkpoint=short)["status"] == "ok"
    assert h.checkpoint(lapsed, external_quota=[_pause(h, "coderabbitai[bot]", wait=7200)])["status"] == "ok"
    h.service.close()
    h.service.start()
    h.now += 200
    holder = h.register("holder", scope=[rabbit])
    assert h.acquire(holder, rabbit)["status"] == "ok"
    keys = [rabbit["resource_key"]]
    first = h.read(quota_keys=keys, limit=1)
    assert [(c["participant_id"], c["live"]) for c in first["claims"]] == [
        (holder["participant_id"], True), (lapsed["participant_id"], False)]
    assert send(h, lapsed, holder)["status"] == "ok"
    second = h.read(quota_keys=keys, limit=1, offset=first["next_snapshot_offset"],
                    snapshot_time=first["snapshot_time"])
    # The documented restart signals do not see the send.
    assert (second["revision"], second["service_epoch"]) == (first["revision"], first["service_epoch"])
    assert second["next_snapshot_offset"] is None
    paged = [p["participant_id"] for p in first["participants"] + second["participants"]]
    assert paged == [lapsed["participant_id"], holder["participant_id"]]
    # Each page carries every claim; the send made the quarantined one exclude again.
    assert {(c["participant_id"], c["live"]) for c in second["claims"]} == {
        (holder["participant_id"], True), (lapsed["participant_id"], True)}
    assert first["snapshot_counts"]["claims"] == second["snapshot_counts"]["claims"] == 2

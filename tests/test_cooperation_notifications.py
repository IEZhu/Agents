"""Private durable notifications and bounded, cancellable asynchronous waits."""
import asyncio
from dataclasses import replace
import json
import time

import pytest

from src.cooperation.mailbox import Mailbox
from src.cooperation.models import WaitResponse, parse_wait
from tests.test_cooperation_mailbox import auth, ack, send, send_request
from tests.test_cooperation_requests import status, update, update_request
from tests.test_cooperation_service import Harness

#: The window of every wait in this module that waits for an event, in whole
#: seconds: the largest that ``WaitRequest.timeout_seconds`` allows. Its
#: deadline starts when the wait task is created, before the test registers its
#: listeners and performs the action the wait is for, so it has to outlast that
#: setup; at 2 seconds it expired on a slow runner and the tests then failed on
#: mismatched event lists, as if a notification had been lost (#796).
WAIT_WINDOW_SECONDS = 30
#: How long a test waits for anything in this module: for its listeners to
#: register, then for a waiter to answer after the action. It is the bound that
#: should fire on a slow runner, so both together stay below the window and the
#: test fails on its own timeout rather than inside the wait. The action between
#: them is a synchronous call that only the rest of the window covers; when that
#: is not enough, answered() says that the window closed. The store's admission
#: waits as long, so a slow store does not refuse a call first (see ``h``).
ANSWER_BUDGET_SECONDS = 10
#: The window of the one wait that is meant to expire: it closes well inside
#: the budget that waits for it.
EXPIRING_WINDOW_SECONDS = 1


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    # Admission to a journal transaction otherwise gives up after three tries
    # of one second each, and a test on a slow runner then fails on a ``busy``
    # answer long before its own budget or the window matters.
    harness.service.store.timeout = ANSWER_BUDGET_SECONDS
    yield harness
    harness.service.close()


def notifications(h, actor, **extra):
    result, _ = Mailbox(h.service).notifications(parse_wait(auth(actor, timeout_seconds=0, **extra)), actor["identity"])
    WaitResponse.model_validate(result)
    return result


def wait_request(actor, **extra):
    return parse_wait(auth(actor, timeout_seconds=WAIT_WINDOW_SECONDS, **extra))


def answered(response, window=WAIT_WINDOW_SECONDS):
    """The events of a wait, once it is shown to have answered before its window closed.

    An expired window also returns an empty page, which a comparison of event
    lists would report as a lost or mismatched notification.
    """
    assert response.get("status") == "ok", f"the wait answered with an error: {response}"
    if window == 0:
        assert not response["timed_out"], f"the zero-window read found no event: {response}"
    else:
        assert not response["timed_out"], (
            f"the wait window of {window} s closed before the awaited event arrived: {response}")
    return response["events"]


def accepted(response):
    """The answer to the action a wait is for, once it is shown to have succeeded.

    An error answer of a send has its own ``message`` key, so reading the sent
    message from it would hand the test a string and leave it waiting for an
    event that was never sent.
    """
    assert response.get("status") == "ok", f"the action the wait is for was refused: {response}"
    return response


async def listening(h, count=1):
    async def registered():
        while sum(map(len, h.service.mailbox_notifier._listeners.values())) != count:
            await asyncio.sleep(0.001)
    await asyncio.wait_for(registered(), ANSWER_BUDGET_SECONDS)


def test_the_wait_window_outlasts_both_budgets(h):
    """Listening and answering each get the budget, all inside one window.

    The expiring window closes inside the budget, and the store admits a call
    for as long as the test waits for it.
    """
    assert WAIT_WINDOW_SECONDS > 2 * ANSWER_BUDGET_SECONDS
    assert EXPIRING_WINDOW_SECONDS < ANSWER_BUDGET_SECONDS
    assert h.service.store.timeout >= ANSWER_BUDGET_SECONDS


def test_a_refused_action_says_so(h):
    actor = h.register("actor")
    refused = send(h, actor, {"participant_id": "unknown-recipient"})
    with pytest.raises(AssertionError, match="the action the wait is for was refused"):
        accepted(refused)


def test_a_zero_window_read_that_found_nothing_says_so():
    empty = {"status": "ok", "events": [], "timed_out": True}
    with pytest.raises(AssertionError, match="the zero-window read found no event"):
        answered(empty, window=0)


def test_notification_pages_are_private_and_non_destructive(h):
    sender, recipient, other = [h.register(name) for name in ("sender", "recipient", "other")]
    first = send(h, sender, recipient)["message"]
    unrelated = send(h, sender, other)["message"]
    second = send(h, sender, recipient)["message"]
    third = send(h, sender, recipient)["message"]
    page = notifications(h, recipient, limit=1)
    assert page == notifications(h, recipient, limit=1)
    assert [event["message_id"] for event in page["events"]] == [first["message_id"]]
    assert page["has_more"] and not page["timed_out"]
    page2 = notifications(h, recipient, after_cursor=page["next_cursor"], limit=1)
    assert [event["message_id"] for event in page2["events"]] == [second["message_id"]]
    assert page2["has_more"]
    page3 = notifications(h, recipient, after_cursor=page2["next_cursor"], limit=1)
    assert [event["message_id"] for event in page3["events"]] == [third["message_id"]]
    assert not page3["has_more"]
    empty = notifications(h, recipient, after_cursor=page3["next_cursor"])
    assert empty["events"] == [] and empty["next_cursor"] == page3["next_cursor"]
    assert notifications(h, sender)["events"] == []
    assert [event["message_id"] for event in notifications(h, other)["events"]] == [unrelated["message_id"]]
    encoded = json.dumps(page)
    assert unrelated["message_id"] not in encoded and first["body"] not in encoded
    assert sender["capability"] not in encoded and recipient["capability"] not in encoded
    assert h.read()["events"] == []


def test_send_ack_and_update_replays_do_not_duplicate_notification_events(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    request = send_request(sender, recipient, kind="request")
    sent = h.service.send(request, h.identity)
    assert h.service.send(request, h.identity) == sent
    assert len(notifications(h, recipient)["events"]) == 1
    assert len(notifications(h, sender)["events"]) == 1
    message = sent["message"]
    assert ack(h, recipient, message)["status"] == "ok"
    assert ack(h, recipient, message)["status"] == "ok"  # A different ack operation still has no new effect.
    request_update = update_request(recipient, message, "accepted")
    updated = h.service.request_update(request_update, h.identity)
    assert updated["status"] == "ok"
    assert h.service.request_update(request_update, h.identity) == updated
    sender_events = notifications(h, sender)["events"]
    assert [event["kind"] for event in sender_events] == ["request_updated", "message_acknowledged", "request_updated"]
    assert [event["request_revision"] for event in sender_events] == [1, None, 2]
    assert [event["kind"] for event in notifications(h, recipient)["events"]] == ["message_received", "request_updated"]


def test_notification_authority_checks_capability_repository_and_direct_child_relay(h):
    parent, peer, stranger = [h.register(name) for name in ("parent", "peer", "stranger")]
    child = h.register("child", parent=parent, communication_mode="parent_relay")
    independent = h.register("independent", parent=parent)
    grandchild = h.register("grandchild", parent=child, root_task_id=parent["task"], communication_mode="parent_relay")
    message = send(h, peer, child)["message"]
    relayed = notifications(h, parent, subject_id=child["participant_id"])
    assert relayed["participant_id"] == child["participant_id"]
    assert [event["message_id"] for event in relayed["events"]] == [message["message_id"]]
    assert notifications(h, parent)["events"] == []
    assert notifications(h, stranger, subject_id=child["participant_id"])["error"] == "unauthorized_actor"
    assert notifications(h, parent, subject_id=independent["participant_id"])["error"] == "unauthorized_actor"
    assert notifications(h, parent, subject_id=grandchild["participant_id"])["error"] == "unauthorized_actor"
    assert notifications(h, child, capability=parent["capability"])["error"] == "unauthorized_actor"
    foreign = replace(h.identity, repository_id="foreign_repository")
    response, _ = Mailbox(h.service).notifications(parse_wait(auth(child)), foreign)
    assert response["error"] == "workspace_invalid"
    assert h.apply(parent, {"kind": "cancel", "reason": "finished"})["status"] == "ok"
    assert notifications(h, parent, subject_id=child["participant_id"])["error"] == "unauthorized_actor"


@pytest.mark.asyncio
async def test_wait_returns_existing_events_immediately_and_zero_timeout_reports_empty(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    sent = send(h, sender, recipient)["message"]
    response = await asyncio.wait_for(h.service.wait(wait_request(recipient), h.identity), ANSWER_BUDGET_SECONDS)
    assert [event["message_id"] for event in answered(response)] == [sent["message_id"]]
    empty_request = parse_wait(auth(recipient, after_cursor=response["next_cursor"], timeout_seconds=0))
    empty = await asyncio.wait_for(h.service.wait(empty_request, h.identity), ANSWER_BUDGET_SECONDS)
    assert empty["status"] == "ok" and empty["events"] == [] and empty["timed_out"]
    assert empty["next_cursor"] == response["next_cursor"]
    assert not h.service.mailbox_notifier._listeners


@pytest.mark.asyncio
async def test_wait_wakes_for_new_message_and_all_concurrent_listeners(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    waits = [asyncio.create_task(h.service.wait(wait_request(recipient), h.identity)) for _ in range(3)]
    await listening(h, 3)
    message = accepted(send(h, sender, recipient))["message"]
    results = await asyncio.wait_for(asyncio.gather(*waits), ANSWER_BUDGET_SECONDS)
    for result in results:
        answered(result)
    assert all(result == results[0] for result in results)
    assert [event["message_id"] for event in results[0]["events"]] == [message["message_id"]]
    assert not h.service.mailbox_notifier._listeners


@pytest.mark.asyncio
async def test_message_arriving_after_empty_read_does_not_lose_wakeup(h, monkeypatch):
    sender, recipient = h.register("sender"), h.register("recipient")
    original = Mailbox.notifications
    sent = []
    def send_between_read_and_wait(mailbox, request, identity):
        response = original(mailbox, request, identity)
        if not sent:
            sent.append(accepted(send(h, sender, recipient))["message"])
        return response
    monkeypatch.setattr(Mailbox, "notifications", send_between_read_and_wait)
    response = await asyncio.wait_for(h.service.wait(wait_request(recipient), h.identity), ANSWER_BUDGET_SECONDS)
    assert len(sent) == 1
    assert [event["message_id"] for event in answered(response)] == [sent[0]["message_id"]]


@pytest.mark.asyncio
async def test_failed_wait_authentication_cleans_up_listener(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    request = wait_request(recipient, capability=sender["capability"])
    response = await asyncio.wait_for(h.service.wait(request, h.identity), ANSWER_BUDGET_SECONDS)
    assert response["error"] == "unauthorized_actor"
    assert not h.service.mailbox_notifier._listeners


@pytest.mark.asyncio
async def test_wait_does_not_return_another_participants_message(h):
    sender, recipient, other = [h.register(name) for name in ("sender", "recipient", "other")]
    pending = asyncio.create_task(h.service.wait(wait_request(recipient), h.identity))
    await listening(h)
    hidden = accepted(send(h, sender, other))["message"]
    await asyncio.sleep(0.02)
    assert not pending.done(), f"the waiter answered before its message was sent: {pending.result()}"
    visible = accepted(send(h, sender, recipient))["message"]
    response = await asyncio.wait_for(pending, ANSWER_BUDGET_SECONDS)
    assert [event["message_id"] for event in answered(response)] == [visible["message_id"]]
    assert hidden["message_id"] not in json.dumps(response)


@pytest.mark.asyncio
async def test_wait_wakes_sender_for_delivery_ack(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    message = send(h, sender, recipient)["message"]
    pending = asyncio.create_task(h.service.wait(wait_request(sender), h.identity))
    await listening(h)
    accepted(ack(h, recipient, message))
    response = await asyncio.wait_for(pending, ANSWER_BUDGET_SECONDS)
    assert [event["kind"] for event in answered(response)] == ["message_acknowledged"]
    assert response["events"][0]["message_id"] == message["message_id"]


@pytest.mark.asyncio
async def test_processing_change_wakes_both_parties_with_revision(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    message = send(h, sender, recipient, kind="request")["message"]
    cursors = {actor["participant_id"]: notifications(h, actor)["next_cursor"] for actor in (sender, recipient)}
    pending = [asyncio.create_task(h.service.wait(wait_request(actor, after_cursor=cursors[actor["participant_id"]]), h.identity))
               for actor in (sender, recipient)]
    await listening(h, 2)
    accepted(update(h, recipient, message, "input_required", reason="Need the artifact"))
    responses = await asyncio.wait_for(asyncio.gather(*pending), ANSWER_BUDGET_SECONDS)
    for response in responses:
        assert len(answered(response)) == 1
        event = response["events"][0]
        assert (event["kind"], event["request_state"], event["request_revision"]) == ("request_updated", "input_required", 2)
        assert event["message_id"] == message["message_id"]
        assert "Need the artifact" not in json.dumps(response)


@pytest.mark.asyncio
async def test_deadline_alone_wakes_wait_without_any_message_or_state_operation(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    # Setup must not consume the expiry event before the wait's baseline cursor.
    h.service.clock = lambda: h.now
    message = send(h, sender, recipient, kind="request", expires_at=h.now + 0.15)["message"]
    baseline = notifications(h, sender)
    assert [event["request_revision"] for event in baseline["events"]] == [1]
    cursor = baseline["next_cursor"]
    started = time.monotonic()
    h.service.clock = lambda: h.now + time.monotonic() - started
    response = await asyncio.wait_for(h.service.wait(wait_request(sender, after_cursor=cursor), h.identity),
                                      ANSWER_BUDGET_SECONDS)
    assert len(answered(response)) == 1
    event = response["events"][0]
    assert (event["kind"], event["request_state"], event["request_revision"]) == ("request_updated", "expired", 2)
    assert event["message_id"] == message["message_id"]
    assert status(h, recipient, message)["request"]["state"] == "expired"


@pytest.mark.asyncio
async def test_wait_timeout_preserves_cursor_and_unregisters_listener(h):
    actor = h.register("actor")
    request = parse_wait(auth(actor, after_cursor=17, timeout_seconds=EXPIRING_WINDOW_SECONDS))
    response = await asyncio.wait_for(h.service.wait(request, h.identity), ANSWER_BUDGET_SECONDS)
    assert response["events"] == [] and response["timed_out"]
    # A test waiting for an event says that the window closed, not that the lists differ.
    with pytest.raises(AssertionError, match=f"the wait window of {EXPIRING_WINDOW_SECONDS} s closed"):
        answered(response, window=EXPIRING_WINDOW_SECONDS)
    assert response["next_cursor"] == 17 and not response["has_more"]
    assert not h.service.mailbox_notifier._listeners


@pytest.mark.asyncio
async def test_cancelled_wait_unregisters_listener_and_later_wait_still_works(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    pending = asyncio.create_task(h.service.wait(wait_request(recipient), h.identity))
    await listening(h)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not h.service.mailbox_notifier._listeners
    sent = send(h, sender, recipient)["message"]
    response = await asyncio.wait_for(h.service.wait(wait_request(recipient), h.identity), ANSWER_BUDGET_SECONDS)
    assert answered(response)[0]["message_id"] == sent["message_id"]
    assert not h.service.mailbox_notifier._listeners


@pytest.mark.asyncio
async def test_shutdown_wakes_pending_wait_with_unavailable_and_cleans_listener(h):
    actor = h.register("actor")
    pending = asyncio.create_task(h.service.wait(wait_request(actor), h.identity))
    await listening(h)
    h.service.close()
    response = await asyncio.wait_for(pending, ANSWER_BUDGET_SECONDS)
    assert response["error"] == "store_unavailable"
    assert not h.service.mailbox_notifier._listeners


@pytest.mark.asyncio
async def test_notification_cursors_and_request_states_survive_coordinator_restart(h):
    sender, recipient = h.register("sender"), h.register("recipient")
    message = send(h, sender, recipient, kind="request")["message"]
    first = notifications(h, sender)
    assert update(h, recipient, message, "accepted")["status"] == "ok"
    h.service.close()
    h.service.start()
    request = parse_wait(auth(sender, after_cursor=first["next_cursor"], timeout_seconds=0))
    result = await asyncio.wait_for(h.service.wait(request, h.identity), ANSWER_BUDGET_SECONDS)
    events = answered(result, window=0)
    assert result["service_epoch"] == first["service_epoch"] + 1
    assert [(event["request_state"], event["request_revision"]) for event in events] == [("accepted", 2)]
    assert result["next_cursor"] > first["next_cursor"]
    assert status(h, sender, message)["request"]["state"] == "accepted"
    # The restart suspected nobody, and a wait or a status read confirms nobody
    # in the new epoch: both are still waiting to reconnect.
    assert all((participant["status"], participant["service_epoch"]) == ("active", first["service_epoch"])
               for participant in h.read()["participants"])


@pytest.mark.asyncio
@pytest.mark.parametrize("with_event", [False, True])
async def test_restart_while_scan_is_dispatched_ends_old_wait(h, monkeypatch, with_event):
    from src.cooperation import notifications as notification_module

    sender, recipient = h.register("sender"), h.register("recipient")
    if with_event:
        send(h, sender, recipient)
    dispatched, release = asyncio.Event(), asyncio.Event()
    original = asyncio.to_thread

    async def delayed_scan(function, *args, **kwargs):
        dispatched.set()
        await release.wait()
        return await original(function, *args, **kwargs)

    monkeypatch.setattr(notification_module.asyncio, "to_thread", delayed_scan)
    pending = asyncio.create_task(h.service.wait(parse_wait(auth(recipient, timeout_seconds=0)), h.identity))
    await asyncio.wait_for(dispatched.wait(), ANSWER_BUDGET_SECONDS)
    h.service.close()
    h.service.start()
    release.set()
    response = await asyncio.wait_for(pending, ANSWER_BUDGET_SECONDS)
    assert response["error"] == "store_unavailable"
    assert not h.service.mailbox_notifier._listeners


def test_failed_notification_projection_rolls_back_deadline_and_activity(h, monkeypatch):
    sender, recipient = h.register("sender"), h.register("recipient")
    message = send(h, sender, recipient, kind="request", expires_at=h.now + 1)["message"]
    with h.service.store.transaction(write=False) as db:
        count = db.execute("SELECT COUNT(*) FROM mailbox_notifications").fetchone()[0]
    h.now += 1
    def invalid(_):
        raise ValueError("bad projection")
    with monkeypatch.context() as patch:
        patch.setattr(WaitResponse, "model_validate", invalid)
        result, _ = Mailbox(h.service).notifications(parse_wait(auth(sender)), h.identity)
        assert result["error"] == "store_unavailable"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT state FROM mailbox_requests WHERE message_id=?", (message["message_id"],)).fetchone()[0] == "pending"
        assert db.execute("SELECT COUNT(*) FROM mailbox_notifications").fetchone()[0] == count
    assert notifications(h, sender)["events"][-1]["request_state"] == "expired"


def test_failed_empty_notification_projection_does_not_record_listener_activity(h, monkeypatch):
    actor = h.register("actor")
    def invalid(_):
        raise ValueError("bad projection")
    monkeypatch.setattr(WaitResponse, "model_validate", invalid)
    result, _ = Mailbox(h.service).notifications(parse_wait(auth(actor)), h.identity)
    assert result["error"] == "store_unavailable"
    with h.service.store.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM participant_activity").fetchone()[0] == 0


@pytest.mark.parametrize("timeout", [-1, 31, True, 1.0, "1", None])
def test_wait_timeout_is_a_bounded_integer(h, timeout):
    actor = h.register("actor")
    with pytest.raises(ValueError):
        parse_wait(auth(actor, timeout_seconds=timeout))


@pytest.mark.parametrize("fields", [{"limit": 0}, {"limit": 51}, {"after_cursor": -1}, {"after_cursor": 2**63}])
def test_wait_rejects_invalid_page_boundaries(h, fields):
    actor = h.register("actor")
    with pytest.raises(ValueError):
        parse_wait(auth(actor, **fields))
